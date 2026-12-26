"""Tests for final PR #31 watcher fixes.

1. Internal asyncio.CancelledError (e.g. Telethon cancelling an in-flight RPC on
   disconnect) does not kill the per-account queue consumer; genuine consumer
   task cancellation still exits cleanly without hanging.
2. When the DB is unavailable/read-only during recording and set_status,
   watcher_recording_failed is logged BEFORE set_status, set_status failure is
   caught and logged, safety incidents still log and emit alerts despite DB
   failures, and unexpected exceptions in _consume_account_queue are logged
   rather than silently swallowed.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from telethon.tl import types

from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import AppConfig
from telegram_assistant.observability.alerts import AlertEmitter, AlertEvent, AlertSink
from telegram_assistant.observability.logging import configure_logging
from telegram_assistant.telegram_client.errors import AccountFrozenError
from telegram_assistant.watcher import WatcherSupervisor


@contextmanager
def _capture_json_logs(level: str = "INFO"):
    """Capture structlog JSON lines into a StringIO buffer and restore logging afterwards."""
    root = logging.getLogger()
    prev_handlers = list(root.handlers)
    prev_level = root.level
    buf = io.StringIO()
    configure_logging(level=level, stream=buf, force=True)
    try:
        yield buf
    finally:
        configure_logging(level="INFO", force=True)
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in prev_handlers:
            root.addHandler(h)
        root.setLevel(prev_level)


def _parse_json_logs(buf: io.StringIO) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in buf.getvalue().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _make_config(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    account_names: tuple[str, ...] = ("acc1",),
    watcher_overrides: dict[str, Any] | None = None,
) -> AppConfig:
    base = load_config_from_text(minimal_config_yaml)
    profile = base.telegram.model_dump()
    accounts: dict[str, Any] = {
        name: {
            **profile,
            "session_path": str(tmp_path / name / "session.session"),
        }
        for name in account_names
    }
    watcher_cfg = {
        "enabled": True,
        "role": "watcher",
        "poll_interval_seconds": 0.02,
        "silence_probe_seconds": 600.0,
        **(watcher_overrides or {}),
    }
    return AppConfig.model_validate(
        {
            **base.model_dump(),
            "accounts": accounts,
            "roles": {"watcher": list(account_names)},
            "watcher": watcher_cfg,
        }
    )


class _FakeTelethonClient:
    def __init__(self, *, self_id: int = 9001) -> None:
        self.handlers: list[tuple[Any, Any]] = []
        self.connected = True
        self.authorized = True
        self._self_id = self_id

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        return self.authorized

    def add_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.append((callback, builder))

    def remove_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.remove((callback, builder))

    async def catch_up(self) -> None:
        pass

    async def dispatch_raw(self, update: Any) -> None:
        callback = self.handlers[0][0]
        await callback(update)

    async def disconnect(self) -> None:
        self.connected = False


class _FakeRuntime:
    def __init__(
        self,
        config: AppConfig,
        clients: dict[str, _FakeTelethonClient],
        *,
        fail_quarantine: bool = False,
    ) -> None:
        self.config = config
        self.clients = clients
        self.managers: dict[str, Any] = {}
        self._restart_required = False
        self.registry = self._build_registry(fail_quarantine=fail_quarantine)

    def _build_registry(self, *, fail_quarantine: bool) -> Any:
        runtime = self

        class _Registry:
            def resolve(self, key: str):
                return key, runtime.config.model_copy(
                    update={"telegram": runtime.config.accounts[key]}
                )

            def is_quarantined(
                self, account_id: str, *, database_path: Path | None = None
            ) -> bool:
                return False

            def record_quarantine(
                self,
                account_id: str,
                code: str,
                until_ts: float | None,
                *,
                database_path: Path | None = None,
            ) -> None:
                if fail_quarantine:
                    raise sqlite3.OperationalError(
                        "attempt to write a readonly database"
                    )

        return _Registry()

    def _check_available(self) -> None:
        if self._restart_required:
            raise RuntimeError("restart required")

    def get_manager(self, key: str) -> Any:
        if key not in self.managers:
            clients = self.clients
            session_path = str(self.config.accounts[key].session_path)

            class _Manager:
                def __init__(self) -> None:
                    self.hook = None
                    self.session_path = session_path

                def configure_watcher(self, hook: Any) -> None:
                    self.hook = hook

                async def get_client(self, **kwargs: Any) -> Any:
                    client = clients[key]
                    if self.hook and not client.handlers:
                        await self.hook(client)
                    return client

                async def disconnect(self) -> None:
                    await clients[key].disconnect()

            self.managers[key] = _Manager()
        return self.managers[key]

    async def resolve_role(self, role: str, **kwargs: Any) -> str:
        for key in self.config.roles[role]:
            if self.clients[key].connected:
                return key
        raise RuntimeError("No healthy watcher account")


class _RecordingAlertSink(AlertSink):
    def __init__(self) -> None:
        self.events: list[AlertEvent] = []

    async def emit(self, event: AlertEvent) -> None:
        self.events.append(event)


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def _dm_new(msg_id: int, user_id: int, text: str) -> types.UpdateNewMessage:
    return types.UpdateNewMessage(
        message=types.Message(
            id=msg_id,
            peer_id=types.PeerUser(user_id=user_id),
            date=datetime.now(UTC),
            message=text,
        ),
        pts=msg_id,
        pts_count=1,
    )


# =============================================================================
# 1. Internal CancelledError vs genuine consumer task cancellation
# =============================================================================


@pytest.mark.asyncio
async def test_internal_cancelled_error_logs_and_keeps_consumer_alive(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled Telethon RPC future inside authorizer.allows must not kill the consumer."""
    config = _make_config(minimal_config_yaml, tmp_path)
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "cancel_internal.db")

    with _capture_json_logs("INFO") as log_buf:
        await supervisor.start()
        try:
            await _wait_until(lambda: len(client.handlers) >= 1)
            assert supervisor.store is not None

            # Intercept authorizer.allows so the first call awaits a cancelled Future
            # (simulating Telethon cancelling pending RPCs on disconnect while the
            # consumer task itself is NOT cancelled).
            auth = next(iter(supervisor._authorizers.values()))
            calls = 0

            async def _flaky_allows(chat_id: int, level: Any) -> bool:
                nonlocal calls
                calls += 1
                if calls == 1:
                    fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                    fut.cancel()
                    return await fut
                return True

            monkeypatch.setattr(auth, "allows", _flaky_allows)

            consumer_before = supervisor._account_consumers["acc1"]

            await client.dispatch_raw(_dm_new(101, 5001, "cancelled-rpc"))
            await client.dispatch_raw(_dm_new(102, 5001, "survived-1"))
            await client.dispatch_raw(_dm_new(103, 5001, "survived-2"))

            assert await supervisor.drain("acc1", timeout=5.0) is True

            consumer_after = supervisor._account_consumers["acc1"]
            assert consumer_after is consumer_before
            assert not consumer_after.done()

            rows = supervisor.store.events(account_id="acc1", limit=20)["events"]
            assert [int(r["message_id"]) for r in rows] == [102, 103]
        finally:
            await supervisor.stop()

    logs = _parse_json_logs(log_buf)
    cancel_logs = [r for r in logs if r.get("event") == "watcher_queue_item_cancelled"]
    assert len(cancel_logs) == 1
    assert cancel_logs[0]["account_id"] == "acc1"
    assert cancel_logs[0]["level"] == "warning"


@pytest.mark.asyncio
async def test_direct_consumer_task_cancellation_exits_cleanly(
    tmp_path: Path, minimal_config_yaml: str
) -> None:
    """Cancelling the consumer task itself must propagate CancelledError and exit promptly."""
    config = _make_config(minimal_config_yaml, tmp_path)
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "cancel_task.db")

    started = asyncio.Event()
    never = asyncio.Event()

    async def _blocking_item() -> None:
        started.set()
        await never.wait()

    with _capture_json_logs("INFO") as log_buf:
        queue = supervisor._ensure_account_consumer("acc1")
        consumer = supervisor._account_consumers["acc1"]
        queue.put_nowait(_blocking_item)

        await asyncio.wait_for(started.wait(), timeout=2.0)
        consumer.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, timeout=2.0)

        assert consumer.cancelled()
        # task_done() in finally ensures queue.join() does not hang.
        await asyncio.wait_for(queue.join(), timeout=2.0)

    logs = _parse_json_logs(log_buf)
    assert not [r for r in logs if r.get("event") == "watcher_queue_item_cancelled"]


@pytest.mark.asyncio
async def test_stop_cancels_stalled_consumer_without_hanging(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop() timeout cancellation of a stalled consumer exits cleanly within bounded time."""
    config = _make_config(minimal_config_yaml, tmp_path)
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(
        config,
        runtime,
        tmp_path / "cancel_stop.db",
        shutdown_drain_timeout_seconds=0.05,
    )

    started = asyncio.Event()
    blocker = asyncio.Event()

    await supervisor.start()
    await _wait_until(lambda: len(client.handlers) >= 1)
    auth = next(iter(supervisor._authorizers.values()))

    async def _stalled_allows(chat_id: int, level: Any) -> bool:
        started.set()
        await blocker.wait()
        return True

    monkeypatch.setattr(auth, "allows", _stalled_allows)

    await client.dispatch_raw(_dm_new(201, 5002, "stalled"))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await asyncio.wait_for(supervisor.stop(), timeout=3.0)
    assert supervisor._drain_timed_out is True
    assert not supervisor._account_consumers


# =============================================================================
# 2. DB failure logging order, set_status resilience, and consumer error logging
# =============================================================================


@pytest.mark.asyncio
async def test_db_write_failure_logs_recording_failed_before_set_status(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When both event recording and set_status fail (read-only DB),
    watcher_recording_failed MUST be logged before set_status is attempted,
    watcher_status_update_failed is logged, and the consumer stays alive.
    """
    config = _make_config(minimal_config_yaml, tmp_path)
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "readonly_db.db")

    timeline: list[str] = []

    with _capture_json_logs("INFO") as log_buf:
        await supervisor.start()
        try:
            await _wait_until(lambda: len(client.handlers) >= 1)
            assert supervisor.store is not None

            real_append = supervisor.store.append_event
            real_set_status = supervisor.store.set_status
            db_broken = True

            def _failing_append(*args: Any, **kwargs: Any) -> Any:
                if db_broken:
                    raise sqlite3.OperationalError(
                        "attempt to write a readonly database"
                    )
                return real_append(*args, **kwargs)

            def _failing_set_status(*args: Any, **kwargs: Any) -> Any:
                if db_broken:
                    # Check whether watcher_recording_failed has ALREADY been flushed to log_buf
                    existing = _parse_json_logs(log_buf)
                    if any(
                        r.get("event") == "watcher_recording_failed" for r in existing
                    ):
                        timeline.append("logged_before_set_status")
                    else:
                        timeline.append("set_status_before_log")
                    raise sqlite3.OperationalError(
                        "attempt to write a readonly database"
                    )
                return real_set_status(*args, **kwargs)

            monkeypatch.setattr(supervisor.store, "append_event", _failing_append)
            monkeypatch.setattr(supervisor.store, "set_status", _failing_set_status)

            await client.dispatch_raw(_dm_new(301, 6001, "lost-on-ro-db"))
            assert await supervisor.drain("acc1", timeout=5.0) is True

            # Consumer must still be alive and record events once DB recovers.
            db_broken = False
            await client.dispatch_raw(_dm_new(302, 6001, "recovered"))
            assert await supervisor.drain("acc1", timeout=5.0) is True

            rows = supervisor.store.events(account_id="acc1", limit=20)["events"]
            assert [int(r["message_id"]) for r in rows] == [302]
        finally:
            await supervisor.stop()

    assert "logged_before_set_status" in timeline
    assert "set_status_before_log" not in timeline

    logs = _parse_json_logs(log_buf)
    recording_failed = [
        r for r in logs if r.get("event") == "watcher_recording_failed"
    ]
    status_failed = [
        r for r in logs if r.get("event") == "watcher_status_update_failed"
    ]
    assert len(recording_failed) == 1
    assert recording_failed[0]["account_id"] == "acc1"
    assert recording_failed[0]["error_type"] == "OperationalError"
    assert len(status_failed) >= 1
    assert status_failed[0]["account_id"] == "acc1"
    assert status_failed[0]["error_type"] == "OperationalError"
    # Verify exact ordering in the log stream too.
    rec_idx = logs.index(recording_failed[0])
    status_idx = logs.index(status_failed[0])
    assert rec_idx < status_idx


@pytest.mark.asyncio
async def test_safety_incident_logs_and_emits_alert_even_when_db_unwritable(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_handle_safety_incident must log before set_status and emit alerts even if all DB writes fail."""
    config = _make_config(minimal_config_yaml, tmp_path)
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client}, fail_quarantine=True)
    sink = _RecordingAlertSink()
    supervisor = WatcherSupervisor(
        config,
        runtime,
        tmp_path / "safety_ro_db.db",
        alert_emitter=AlertEmitter([sink]),
    )

    logged_before_status = False

    with _capture_json_logs("INFO") as log_buf:
        await supervisor.start()
        try:
            await _wait_until(lambda: len(client.handlers) >= 1)
            assert supervisor.store is not None

            auth = next(iter(supervisor._authorizers.values()))

            async def _frozen_allows(chat_id: int, level: Any) -> bool:
                raise AccountFrozenError("account frozen", account_id="acc1")

            monkeypatch.setattr(auth, "allows", _frozen_allows)

            real_set_status = supervisor.store.set_status
            db_broken = True

            def _failing_set_status(*args: Any, **kwargs: Any) -> Any:
                nonlocal logged_before_status
                if not db_broken:
                    return real_set_status(*args, **kwargs)
                existing = _parse_json_logs(log_buf)
                if any(r.get("event") == "watcher_safety_incident" for r in existing):
                    logged_before_status = True
                raise sqlite3.OperationalError("attempt to write a readonly database")

            def _failing_append(*args: Any, **kwargs: Any) -> Any:
                raise sqlite3.OperationalError("attempt to write a readonly database")

            monkeypatch.setattr(supervisor.store, "set_status", _failing_set_status)
            monkeypatch.setattr(supervisor.store, "append_event", _failing_append)

            await client.dispatch_raw(_dm_new(401, 6002, "triggers-frozen"))
            assert await supervisor.drain("acc1", timeout=5.0) is True
        finally:
            db_broken = False
            await supervisor.stop()

    assert logged_before_status is True
    assert len(sink.events) == 1
    assert sink.events[0].context["account_id"] == "acc1"
    assert sink.events[0].context["health_state"] == "frozen"

    logs = _parse_json_logs(log_buf)
    event_names = [r.get("event") for r in logs]
    assert "watcher_recording_failed" in event_names
    assert "watcher_safety_incident" in event_names
    assert "watcher_status_update_failed" in event_names
    assert "watcher_health_event_record_failed" in event_names
    assert event_names.index("watcher_safety_incident") < event_names.index(
        "watcher_status_update_failed"
    )


@pytest.mark.asyncio
async def test_consume_account_queue_logs_unexpected_exceptions(
    tmp_path: Path, minimal_config_yaml: str
) -> None:
    """Unexpected exceptions escaping a queue item must be logged, not silently swallowed."""
    config = _make_config(minimal_config_yaml, tmp_path)
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "queue_exc.db")

    ran_after = asyncio.Event()

    async def _boom() -> None:
        raise RuntimeError("unexpected queue failure")

    async def _after() -> None:
        ran_after.set()

    with _capture_json_logs("INFO") as log_buf:
        queue = supervisor._ensure_account_consumer("acc1")
        queue.put_nowait(_boom)
        queue.put_nowait(_after)

        await asyncio.wait_for(ran_after.wait(), timeout=2.0)
        assert await supervisor.drain("acc1", timeout=2.0) is True
        await supervisor._drain_and_close_consumers(timeout=2.0)

    logs = _parse_json_logs(log_buf)
    failed_logs = [r for r in logs if r.get("event") == "watcher_queue_item_failed"]
    assert len(failed_logs) == 1
    assert failed_logs[0]["account_id"] == "acc1"
    assert failed_logs[0]["error_type"] == "RuntimeError"
    assert failed_logs[0]["level"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_event"),
    [
        ("multi_active", "watcher_worker_unavailable"),
        ("failover", "watcher_unavailable"),
    ],
)
async def test_supervisor_loop_logs_unavailable_before_set_status_and_survives_db_failure(
    tmp_path: Path,
    minimal_config_yaml: str,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    expected_event: str,
) -> None:
    """When set_status fails inside the supervisor/worker error handler,
    watcher_worker_unavailable / watcher_unavailable must be logged BEFORE
    set_status, watcher_status_update_failed must be logged, and the loop
    must stay alive instead of crashing.
    """
    overrides: dict[str, Any] = {"mode": mode}
    if mode == "multi_active":
        overrides["accounts"] = ["acc1"]
    config = _make_config(
        minimal_config_yaml,
        tmp_path,
        watcher_overrides=overrides,
    )
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / f"loop_ro_{mode}.db")

    db_broken = False
    timeline: list[str] = []
    status_failure_seen = asyncio.Event()
    loop = asyncio.get_running_loop()

    with _capture_json_logs("INFO") as log_buf:
        await supervisor.start()
        try:
            await _wait_until(lambda: len(client.handlers) >= 1)
            assert supervisor.store is not None

            real_set_status = supervisor.store.set_status

            def _flaky_set_status(*args: Any, **kwargs: Any) -> Any:
                if not db_broken:
                    return real_set_status(*args, **kwargs)
                status = args[2] if len(args) > 2 else kwargs.get("status")
                if status == "unavailable":
                    existing = _parse_json_logs(log_buf)
                    if any(r.get("event") == expected_event for r in existing):
                        timeline.append("logged_before_set_status")
                    else:
                        timeline.append("set_status_before_log")
                    loop.call_soon_threadsafe(status_failure_seen.set)
                raise sqlite3.OperationalError("attempt to write a readonly database")

            monkeypatch.setattr(supervisor.store, "set_status", _flaky_set_status)
            db_broken = True

            await asyncio.wait_for(status_failure_seen.wait(), timeout=3.0)
            # Give the error branch a tick to log watcher_status_update_failed and continue.
            await asyncio.sleep(0.05)
            assert supervisor.is_running is True

            # Once DB recovers, the loop must re-attach and resume running.
            db_broken = False
            await _wait_until(lambda: len(client.handlers) >= 1, timeout=3.0)
        finally:
            db_broken = False
            await supervisor.stop()

    assert "logged_before_set_status" in timeline
    assert "set_status_before_log" not in timeline

    logs = _parse_json_logs(log_buf)
    unavailable_logs = [r for r in logs if r.get("event") == expected_event]
    status_failed_logs = [
        r for r in logs if r.get("event") == "watcher_status_update_failed"
    ]
    assert len(unavailable_logs) >= 1
    assert unavailable_logs[0]["error_type"] == "OperationalError"
    assert len(status_failed_logs) >= 1
    assert status_failed_logs[0]["error_type"] == "OperationalError"
    assert logs.index(unavailable_logs[0]) < logs.index(status_failed_logs[0])

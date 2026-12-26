"""Tests for PR #31 re-review watcher items 8, 9, and 10.

Item 8: Per-account ordered FIFO queue + dedicated single-thread DB executor
        (strict causal ordering, zero lost DM deletes, no default thread pool starvation).
Item 9: Graceful bounded shutdown drain before Telethon disconnect
        (zero lost queued events on normal stop, bounded timeout on stalled handler).
Item 10: Serialized UpdateDialogFilter cache updates
         (concurrent folder updates never overwrite each other).
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from telethon.tl import types

from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import AppConfig
from telegram_assistant.persistence.folder_cache import FolderMembershipCache
from telegram_assistant.watcher import WatcherSupervisor


def _make_config(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    account_names: list[str] = ("acc1",),
    access_by_account: dict[str, dict[str, Any] | None] | None = None,
    watcher_overrides: dict[str, Any] | None = None,
) -> AppConfig:
    base = load_config_from_text(minimal_config_yaml)
    profile = base.telegram.model_dump()
    access_by_account = access_by_account or {}
    accounts: dict[str, Any] = {}
    for name in account_names:
        acc_data = {
            **profile,
            "session_path": str(tmp_path / name / "session.session"),
        }
        if name in access_by_account:
            acc_data["access"] = access_by_account[name]
        accounts[name] = acc_data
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
    """Fake client mirroring Telethon's concurrent task dispatch & disconnect cancellation."""

    def __init__(self, *, self_id: int = 9001) -> None:
        self.handlers: list[tuple[Any, Any]] = []
        self.connected = True
        self.authorized = True
        self._self_id = self_id
        self._event_handler_tasks: set[asyncio.Task[Any]] = set()
        self.disconnected = False
        self.cancelled_on_disconnect = 0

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

    def dispatch_raw_concurrent(self, update: Any) -> asyncio.Task[Any]:
        """Mirror Telethon's UpdateMethods._update_loop non-sequential dispatch."""
        callback = self.handlers[0][0]
        task = asyncio.create_task(callback(update))
        self._event_handler_tasks.add(task)
        task.add_done_callback(self._event_handler_tasks.discard)
        return task

    async def disconnect(self) -> None:
        self.connected = False
        self.disconnected = True
        if self._event_handler_tasks:
            for task in list(self._event_handler_tasks):
                if not task.done():
                    self.cancelled_on_disconnect += 1
                    task.cancel()
            await asyncio.gather(*list(self._event_handler_tasks), return_exceptions=True)
            self._event_handler_tasks.clear()


class _FakeRuntime:
    def __init__(
        self,
        config: AppConfig,
        clients: dict[str, _FakeTelethonClient],
        *,
        on_disconnect: Any | None = None,
    ) -> None:
        self.config = config
        self.clients = clients
        self.managers: dict[str, Any] = {}
        self.on_disconnect = on_disconnect
        self._restart_required = False
        self.registry = self._build_registry()

    def _build_registry(self) -> Any:
        runtime = self

        class _Registry:
            def resolve(self, key: str):
                return key, runtime.config.model_copy(
                    update={"telegram": runtime.config.accounts[key]}
                )

            def is_quarantined(self, account_id: str, *, database_path: Path | None = None) -> bool:
                return False

        return _Registry()

    def _check_available(self) -> None:
        if self._restart_required:
            raise RuntimeError("restart required")

    def get_manager(self, key: str) -> Any:
        if key not in self.managers:
            clients = self.clients
            on_disconnect = self.on_disconnect
            session_path = str(self.config.accounts[key].session_path)

            class _Manager:
                def __init__(self) -> None:
                    self.hook = None
                    self.session_path = session_path
                    self.disconnect_calls = 0

                def configure_watcher(self, hook: Any) -> None:
                    self.hook = hook

                async def get_client(self, **kwargs: Any) -> Any:
                    c = clients[key]
                    if self.hook and not c.handlers:
                        await self.hook(c)
                    return c

                async def disconnect(self) -> None:
                    self.disconnect_calls += 1
                    if callable(on_disconnect):
                        on_disconnect(key, clients[key])
                    await clients[key].disconnect()

            self.managers[key] = _Manager()
        return self.managers[key]

    async def resolve_role(self, role: str, **kwargs: Any) -> str:
        for key in self.config.roles[role]:
            if self.clients[key].connected:
                return key
        raise RuntimeError("No healthy watcher account")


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


def _dm_edit(msg_id: int, user_id: int, text: str) -> types.UpdateEditMessage:
    now = datetime.now(UTC)
    return types.UpdateEditMessage(
        message=types.Message(
            id=msg_id,
            peer_id=types.PeerUser(user_id=user_id),
            date=now,
            edit_date=now,
            message=text,
        ),
        pts=msg_id,
        pts_count=1,
    )


def _dm_delete(msg_id: int) -> types.UpdateDeleteMessages:
    return types.UpdateDeleteMessages(messages=[msg_id], pts=msg_id, pts_count=1)


# =============================================================================
# Item 8 — Strict FIFO causal ordering & zero lost DM deletes under burst
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["failover", "multi_active"])
async def test_burst_preserves_causal_order_and_zero_lost_dm_deletes(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    account_names = ["acc1", "acc2"] if mode == "multi_active" else ["acc1"]
    overrides: dict[str, Any] = {"mode": mode}
    if mode == "multi_active":
        overrides["accounts"] = account_names
    config = _make_config(
        minimal_config_yaml,
        tmp_path,
        account_names=account_names,
        watcher_overrides=overrides,
    )
    clients = {acc: _FakeTelethonClient(self_id=9000 + i) for i, acc in enumerate(account_names)}
    runtime = _FakeRuntime(config, clients)
    supervisor = WatcherSupervisor(config, runtime, tmp_path / f"burst_{mode}.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: all(len(c.handlers) >= 1 for c in clients.values()))
        assert supervisor.store is not None

        # Artificially slow message.new indexing/appending relative to edits and deletes.
        # Without a per-account FIFO queue, edits overtake new and DM deletes miss the index.
        real_index = supervisor.store.index_message
        real_append = supervisor.store.append_event

        def _slow_index(*args: Any, **kwargs: Any) -> Any:
            time.sleep(0.002)
            return real_index(*args, **kwargs)

        def _jittered_append(*args: Any, **kwargs: Any) -> Any:
            kind = args[4] if len(args) > 4 else kwargs.get("kind")
            if kind == "message.new":
                time.sleep(0.002)
            return real_append(*args, **kwargs)

        monkeypatch.setattr(supervisor.store, "index_message", _slow_index)
        monkeypatch.setattr(supervisor.store, "append_event", _jittered_append)

        burst_per_account = 40
        dispatch_tasks: list[asyncio.Task[Any]] = []
        enqueue_start = time.monotonic()
        for acc_idx, acc in enumerate(account_names):
            client = clients[acc]
            user_id = 4000 + acc_idx
            for i in range(1, burst_per_account + 1):
                msg_id = acc_idx * 1000 + i
                dispatch_tasks.append(client.dispatch_raw_concurrent(_dm_new(msg_id, user_id, f"v1-{i}")))
                dispatch_tasks.append(client.dispatch_raw_concurrent(_dm_edit(msg_id, user_id, f"v2-{i}")))
                dispatch_tasks.append(client.dispatch_raw_concurrent(_dm_delete(msg_id)))

        # Telethon handler tasks MUST return immediately after enqueueing (non-blocking).
        await asyncio.gather(*dispatch_tasks)
        enqueue_elapsed = time.monotonic() - enqueue_start
        assert enqueue_elapsed < 0.25, f"raw handler blocked on DB I/O ({enqueue_elapsed:.3f}s)"

        assert await supervisor.drain(timeout=10.0) is True

        for acc_idx, acc in enumerate(account_names):
            user_id = 4000 + acc_idx
            rows = supervisor.store.events(account_id=acc, limit=500)["events"]
            assert len(rows) == burst_per_account * 3

            by_msg: dict[int, list[dict[str, Any]]] = {}
            for row in rows:
                by_msg.setdefault(int(row["message_id"]), []).append(row)

            for i in range(1, burst_per_account + 1):
                msg_id = acc_idx * 1000 + i
                lifecycle = by_msg[msg_id]
                assert [r["kind"] for r in lifecycle] == [
                    "message.new",
                    "message.edited",
                    "message.deleted",
                ]
                assert lifecycle[0]["id"] < lifecycle[1]["id"] < lifecycle[2]["id"]
                assert lifecycle[2]["chat_id"] == user_id
                assert lifecycle[2]["payload"].get("resolved_from_index") is True
    finally:
        await supervisor.stop()


# =============================================================================
# Item 8 — Default asyncio.to_thread executor is never starved by watcher DB I/O
# =============================================================================


@pytest.mark.asyncio
async def test_slow_watcher_db_burst_does_not_starve_default_thread_pool(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "pool.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        assert supervisor.store is not None

        db_thread_names: set[str] = set()
        first_write_started = threading.Event()
        real_append = supervisor.store.append_event

        def _slow_append(*args: Any, **kwargs: Any) -> Any:
            db_thread_names.add(threading.current_thread().name)
            first_write_started.set()
            time.sleep(0.02)
            return real_append(*args, **kwargs)

        monkeypatch.setattr(supervisor.store, "append_event", _slow_append)

        # Enqueue 30 slow updates (~0.6s total DB time on watcher's dedicated 1-thread pool).
        tasks = [
            client.dispatch_raw_concurrent(_dm_new(i, 5000, f"slow-{i}"))
            for i in range(1, 31)
        ]
        await asyncio.gather(*tasks)

        # Wait until watcher DB worker is actively busy in _slow_append.
        await _wait_until(first_write_started.is_set, timeout=2.0)

        # Run unrelated work on Python's default asyncio.to_thread executor while burst is active.
        default_pool_threads: set[str] = set()

        def _unrelated_work(idx: int) -> int:
            default_pool_threads.add(threading.current_thread().name)
            return idx * 2

        t0 = time.monotonic()
        results = await asyncio.gather(*(asyncio.to_thread(_unrelated_work, i) for i in range(8)))
        default_pool_elapsed = time.monotonic() - t0

        assert results == [i * 2 for i in range(8)]
        assert default_pool_elapsed < 0.15, (
            f"default asyncio.to_thread pool starved ({default_pool_elapsed:.3f}s)"
        )

        # Drain and confirm all 30 writes ran strictly on the dedicated single watcher-db thread.
        assert await supervisor.drain(timeout=10.0) is True
        assert len(db_thread_names) == 1
        assert next(iter(db_thread_names)).startswith("watcher-db")
        assert db_thread_names.isdisjoint(default_pool_threads)
        assert len(supervisor.store.events(limit=100)["events"]) == 30
    finally:
        await supervisor.stop()
    assert supervisor._db_executor is None


# =============================================================================
# Item 9 — Graceful shutdown drains 300 queued updates BEFORE Telethon disconnect
# =============================================================================


@pytest.mark.asyncio
async def test_graceful_shutdown_drains_300_updates_before_disconnect(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeTelethonClient()
    events_at_disconnect: list[int] = []
    executor_at_disconnect: list[Any] = []
    supervisor_ref: list[WatcherSupervisor] = []

    def _on_disconnect(_acc: str, _c: _FakeTelethonClient) -> None:
        sup = supervisor_ref[0]
        assert sup.store is not None
        events_at_disconnect.append(len(sup.store.events(limit=500)["events"]))
        executor_at_disconnect.append(sup._db_executor)

    runtime = _FakeRuntime(config, {"acc1": client}, on_disconnect=_on_disconnect)
    supervisor = WatcherSupervisor(
        config, runtime, tmp_path / "drain300.db", shutdown_drain_timeout_seconds=10.0
    )
    supervisor_ref.append(supervisor)
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        assert supervisor.store is not None

        # Slight delay on early writes so hundreds of events are genuinely still queued when stop()
        # starts without multiplying Windows 15.6ms timer ticks across all 300 iterations.
        real_append = supervisor.store.append_event
        append_calls = 0

        def _slightly_slow_append(*args: Any, **kwargs: Any) -> Any:
            nonlocal append_calls
            append_calls += 1
            if append_calls <= 15:
                time.sleep(0.002)
            return real_append(*args, **kwargs)

        monkeypatch.setattr(supervisor.store, "append_event", _slightly_slow_append)

        # Fire 300 concurrent Telethon update tasks and IMMEDIATELY call stop()!
        for i in range(1, 301):
            client.dispatch_raw_concurrent(_dm_new(i, 6000, f"msg-{i}"))

        await supervisor.stop()
    finally:
        if supervisor.is_running:
            await supervisor.stop()

    assert client.disconnected is True
    assert client.cancelled_on_disconnect == 0
    assert events_at_disconnect == [300]
    assert executor_at_disconnect == [None]
    assert supervisor.store is not None
    persisted = supervisor.store.events(limit=500)["events"]
    assert len(persisted) == 300
    assert [e["message_id"] for e in persisted] == list(range(1, 301))
    assert supervisor.store.status()["watchers"][0]["status"] == "stopped"
    assert supervisor._db_executor is None
    assert supervisor._account_consumers == {}
    supervisor.store.close()
    supervisor_ref.clear()


@pytest.mark.asyncio
async def test_shutdown_drain_timeout_prevents_hang_on_stalled_handler(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(
        config,
        runtime,
        tmp_path / "stall.db",
        shutdown_drain_timeout_seconds=0.2,
    )
    await supervisor.start()

    entered_stall = threading.Event()
    release_stall = threading.Event()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        assert supervisor.store is not None

        real_append = supervisor.store.append_event

        def _stalled_append(*args: Any, **kwargs: Any) -> Any:
            entered_stall.set()
            release_stall.wait(timeout=10.0)
            return real_append(*args, **kwargs)

        monkeypatch.setattr(supervisor.store, "append_event", _stalled_append)

        client.dispatch_raw_concurrent(_dm_new(1, 7000, "stalled"))
        client.dispatch_raw_concurrent(_dm_new(2, 7000, "queued-behind"))
        await _wait_until(entered_stall.is_set, timeout=2.0)

        t0 = time.monotonic()
        await supervisor.stop()
        elapsed = time.monotonic() - t0

        assert elapsed < 1.0, f"stop() hung on stalled handler ({elapsed:.2f}s)"
        assert client.disconnected is True
        assert supervisor._drain_timed_out is True
        assert supervisor._db_executor is None
        assert supervisor._account_consumers == {}
    finally:
        release_stall.set()


# =============================================================================
# Item 10 — Concurrent UpdateDialogFilter updates never overwrite each other
# =============================================================================


@pytest.mark.asyncio
async def test_concurrent_dialog_filter_updates_same_folder_second_wins(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.watcher as watcher_mod

    db_path = tmp_path / "folder_race_same.db"
    config = _make_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        access_by_account={
            "acc1": {
                "rules": [{"folder": "Clients", "permission": "read"}],
                "folder_cache_ttl": 3600,
            }
        },
    )
    cache = FolderMembershipCache(db_path, account_id="acc1")
    cache.save({2: ("Clients", {1001, 2002})}, time.time())

    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, db_path)
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)

        # Make the FIRST UpdateDialogFilter (which keeps 2002 and adds 3003) much slower
        # than the SECOND UpdateDialogFilter (which removes 2002).
        # Without serialization, the first update's save() completes last and resurrects 2002!
        real_apply = watcher_mod._apply_dialog_filter_to_cache
        call_num = 0

        def _delayed_first_apply(*args: Any, **kwargs: Any) -> Any:
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                time.sleep(0.06)
            return real_apply(*args, **kwargs)

        monkeypatch.setattr(watcher_mod, "_apply_dialog_filter_to_cache", _delayed_first_apply)

        upd_first = types.UpdateDialogFilter(
            id=2,
            filter=types.DialogFilter(
                id=2,
                title=types.TextWithEntities(text="Clients", entities=[]),
                pinned_peers=[],
                include_peers=[
                    types.InputPeerChannel(channel_id=1001, access_hash=0),
                    types.InputPeerChannel(channel_id=2002, access_hash=0),
                    types.InputPeerChannel(channel_id=3003, access_hash=0),
                ],
                exclude_peers=[],
            ),
        )
        upd_second = types.UpdateDialogFilter(
            id=2,
            filter=types.DialogFilter(
                id=2,
                title=types.TextWithEntities(text="Clients", entities=[]),
                pinned_peers=[],
                include_peers=[
                    types.InputPeerChannel(channel_id=1001, access_hash=0),
                ],
                exclude_peers=[],
            ),
        )
        msg_removed_chat = types.UpdateNewChannelMessage(
            message=types.Message(
                id=10,
                peer_id=types.PeerChannel(channel_id=2002),
                date=datetime.now(UTC),
                message="must be denied after removal",
            ),
            pts=10,
            pts_count=1,
        )

        # Fire all three concurrently as separate Telethon tasks in arrival order.
        tasks = [
            client.dispatch_raw_concurrent(upd_first),
            client.dispatch_raw_concurrent(upd_second),
            client.dispatch_raw_concurrent(msg_removed_chat),
        ]
        await asyncio.gather(*tasks)
        assert await supervisor.drain(timeout=5.0) is True

        loaded = cache.load()
        assert loaded is not None
        assert loaded[0][2] == ("Clients", {1001})

        # Removed chat 2002 must NOT remain accessible via folder: Clients!
        msg_events = supervisor.store.events(kinds=["message.new"])["events"]
        assert msg_events == []
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_concurrent_dialog_filter_updates_different_folders_do_not_clobber(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.watcher as watcher_mod

    db_path = tmp_path / "folder_race_cross.db"
    config = _make_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        access_by_account={
            "acc1": {
                "rules": [{"folder": "VIP", "permission": "read"}],
                "folder_cache_ttl": 3600,
            }
        },
    )
    cache = FolderMembershipCache(db_path, account_id="acc1")
    cache.save({2: ("Clients", {1001}), 3: ("VIP", {4004})}, time.time())

    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, db_path)
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)

        real_apply = watcher_mod._apply_dialog_filter_to_cache

        def _slow_folder_2(c: Any, upd: Any, **kwargs: Any) -> Any:
            if getattr(upd, "id", None) == 2:
                time.sleep(0.06)
            return real_apply(c, upd, **kwargs)

        monkeypatch.setattr(watcher_mod, "_apply_dialog_filter_to_cache", _slow_folder_2)

        upd_folder2 = types.UpdateDialogFilter(
            id=2,
            filter=types.DialogFilter(
                id=2,
                title=types.TextWithEntities(text="Clients", entities=[]),
                pinned_peers=[],
                include_peers=[
                    types.InputPeerChannel(channel_id=1001, access_hash=0),
                    types.InputPeerChannel(channel_id=2002, access_hash=0),
                ],
                exclude_peers=[],
            ),
        )
        upd_folder3 = types.UpdateDialogFilter(
            id=3,
            filter=types.DialogFilter(
                id=3,
                title=types.TextWithEntities(text="VIP", entities=[]),
                pinned_peers=[],
                include_peers=[],
                exclude_peers=[],
            ),
        )
        msg_removed_vip = types.UpdateNewChannelMessage(
            message=types.Message(
                id=20,
                peer_id=types.PeerChannel(channel_id=4004),
                date=datetime.now(UTC),
                message="removed from VIP",
            ),
            pts=20,
            pts_count=1,
        )

        tasks = [
            client.dispatch_raw_concurrent(upd_folder2),
            client.dispatch_raw_concurrent(upd_folder3),
            client.dispatch_raw_concurrent(msg_removed_vip),
        ]
        await asyncio.gather(*tasks)
        assert await supervisor.drain(timeout=5.0) is True

        loaded = cache.load()
        assert loaded is not None
        assert loaded[0][2] == ("Clients", {1001, 2002})
        assert loaded[0][3] == ("VIP", set())
        assert supervisor.store.events(kinds=["message.new"])["events"] == []
    finally:
        await supervisor.stop()


# =============================================================================
# Consumer resilience — single bad update never kills per-account consumer
# =============================================================================


@pytest.mark.asyncio
async def test_consumer_survives_single_update_error_and_processes_subsequent_events(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _make_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeTelethonClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "resilience.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        assert supervisor.store is not None

        real_append = supervisor.store.append_event
        calls = 0

        def _flaky_append(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient sqlite failure")
            return real_append(*args, **kwargs)

        monkeypatch.setattr(supervisor.store, "append_event", _flaky_append)

        tasks = [
            client.dispatch_raw_concurrent(_dm_new(1, 8000, "fails")),
            client.dispatch_raw_concurrent(_dm_new(2, 8000, "succeeds-2")),
            client.dispatch_raw_concurrent(_dm_new(3, 8000, "succeeds-3")),
        ]
        await asyncio.gather(*tasks)
        assert await supervisor.drain(timeout=5.0) is True

        persisted = supervisor.store.events(kinds=["message.new"])["events"]
        assert [e["message_id"] for e in persisted] == [2, 3]
    finally:
        await supervisor.stop()


# =============================================================================
# Failover switch race — outgoing account errors must not clobber active status
# =============================================================================


@pytest.mark.asyncio
async def test_failover_outgoing_account_queued_errors_do_not_clobber_active_status(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_assistant.observability.alerts import AlertEmitter
    from telegram_assistant.persistence.rate_gate import RateGateStore

    class _FrozenRpcError(RuntimeError):
        message = "FROZEN_METHOD_INVALID"

    alerts: list[Any] = []

    class _Sink:
        async def emit(self, event: Any) -> None:
            alerts.append(event)

    db_path = tmp_path / "failover_status_race.db"
    config = _make_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1", "acc2"],
        watcher_overrides={"mode": "failover", "poll_interval_seconds": 0.02},
    )
    clients = {
        "acc1": _FakeTelethonClient(self_id=9101),
        "acc2": _FakeTelethonClient(self_id=9102),
    }
    runtime = _FakeRuntime(config, clients)
    supervisor = WatcherSupervisor(
        config,
        runtime,
        db_path,
        alert_emitter=AlertEmitter([_Sink()]),
    )
    await supervisor.start()
    try:
        await _wait_until(
            lambda: supervisor._account == "acc1" and len(clients["acc1"].handlers) >= 1
        )
        assert supervisor.store is not None

        # Pause acc1's queued processing in async authorizer.allows() so acc1 fails over
        # to acc2 while 2 events remain in acc1's queue: one triggers a regular recording
        # error, and one triggers a safety incident (frozen account).
        release_acc1 = asyncio.Event()
        acc1_entered_first = asyncio.Event()
        acc1_auth_calls = 0

        acc1_authorizer = next(
            auth for key, auth in supervisor._authorizers.items() if key[0] == "acc1"
        )

        async def _gated_allows(_chat_id: int, _level: Any) -> bool:
            nonlocal acc1_auth_calls
            acc1_auth_calls += 1
            if acc1_auth_calls == 1:
                acc1_entered_first.set()
                await release_acc1.wait()
                raise RuntimeError("stale client1 recording error")
            if acc1_auth_calls == 2:
                raise _FrozenRpcError("420 FROZEN_METHOD_INVALID")
            return True

        monkeypatch.setattr(acc1_authorizer, "allows", _gated_allows)

        clients["acc1"].dispatch_raw_concurrent(_dm_new(1, 8100, "err-normal"))
        clients["acc1"].dispatch_raw_concurrent(_dm_new(2, 8100, "err-frozen"))
        await asyncio.wait_for(acc1_entered_first.wait(), timeout=2.0)

        # Drop acc1 -> failover attaches acc2 and marks shared status_key running for acc2.
        clients["acc1"].connected = False
        await _wait_until(
            lambda: (
                supervisor._account == "acc2"
                and len(clients["acc2"].handlers) >= 1
                and any(
                    w["account_id"] == "acc2" and w["status"] == "running"
                    for w in supervisor.store.status()["watchers"]
                )
            ),
            timeout=3.0,
        )

        # Now let acc1's queued failing events complete.
        release_acc1.set()
        assert await supervisor.drain("acc1", timeout=5.0) is True

        # Shared failover watcher_status row MUST still belong to active healthy acc2!
        watchers = supervisor.store.status()["watchers"]
        assert len(watchers) == 1
        assert watchers[0]["account_id"] == "acc2"
        assert watchers[0]["status"] == "running"
        assert watchers[0]["health_state"] == "healthy"

        # Meanwhile, acc1's quarantine, account.health event, and alert were still recorded!
        assert RateGateStore(db_path, account_id="default").is_quarantined("acc1")
        health_events = supervisor.store.events(kinds=["account.health"])["events"]
        assert len(health_events) == 1
        assert health_events[0]["account_id"] == "acc1"
        assert health_events[0]["payload"]["health_state"] == "frozen"
        assert any(a.type.value == "account_frozen" for a in alerts)
    finally:
        release_acc1.set()
        await supervisor.stop()

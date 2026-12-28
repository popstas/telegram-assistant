"""Regression tests for all 12 Part 3 Watcher fixes (PR #31)."""

from __future__ import annotations

import asyncio
import gc
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from filelock import FileLock

from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import AppConfig, TelegramAccountConfig
from telegram_assistant.http_api import create_app
from telegram_assistant.http_api import watcher as http_watcher_mod
from telegram_assistant.http_api.mcp.watcher_tools import _store_from_state
from telegram_assistant.persistence.folder_cache import FolderMembershipCache
from telegram_assistant.telegram_client.accounts import AccountRegistry
from telegram_assistant.watcher import (
    SPAMBOT_USER_ID,
    TELEGRAM_SERVICE_CHAT_ID,
    WatcherEventBus,
    WatcherStore,
    WatcherSupervisor,
    WatcherWebhookDispatcher,
    _apply_dialog_filter_to_cache,
    _extract_filter_chat_ids,
    _extract_raw_events,
    _resolve_folder_chat_ids,
    _uses_windowed_dedup,
    access_fingerprint,
    compute_webhook_signature,
    ensure_account_read_authorizer,
)

AUTH = {"Authorization": "Bearer secret_token"}


def _multi_config(
    minimal_config_yaml: str,
    tmp_path: Path,
    account_names: list[str] | None = None,
    *,
    watcher_overrides: dict[str, Any] | None = None,
    access: dict[str, Any] | None = None,
) -> AppConfig:
    base = load_config_from_text(minimal_config_yaml)
    tg = base.telegram.model_dump()
    names = account_names or ["acc1", "acc2"]
    accounts: dict[str, Any] = {}
    for name in names:
        profile = {
            **tg,
            "session_path": str(tmp_path / name / "session.session"),
        }
        if access is not None:
            profile["access"] = access
        accounts[name] = TelegramAccountConfig.model_validate(profile).model_dump()
    watcher_cfg: dict[str, Any] = {
        "enabled": True,
        "role": "watcher",
        "poll_interval_seconds": 0.02,
    }
    if watcher_overrides:
        watcher_cfg.update(watcher_overrides)
    return AppConfig.model_validate(
        {
            **base.model_dump(),
            "accounts": accounts,
            "roles": {"watcher": names},
            "watcher": watcher_cfg,
        }
    )


class _FakeSmartClient:
    def __init__(self, *, self_id: int | None = 999) -> None:
        self.handlers: list[tuple[Any, Any]] = []
        self.connected = True
        self.authorized = True
        self._self_id = self_id
        self.catch_up_calls = 0

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        return self.authorized

    def add_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.append((callback, builder))

    def remove_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.remove((callback, builder))

    async def catch_up(self) -> None:
        self.catch_up_calls += 1


async def _wait_until(predicate: Any, timeout: float = 4.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# Fix #1: SSE silent event loss on queue overflow
# ---------------------------------------------------------------------------


def test_event_bus_tracks_and_consumes_overflow() -> None:
    bus = WatcherEventBus(max_queue_size=2)
    q = bus.subscribe()
    assert isinstance(q, asyncio.Queue)
    assert bus.consume_overflow(q) is False

    bus.publish({"id": 1})
    bus.publish({"id": 2})
    assert bus.consume_overflow(q) is False

    bus.publish({"id": 3})
    assert bus.consume_overflow(q) is True
    assert bus.consume_overflow(q) is False

    bus.publish({"id": 4})
    bus.unsubscribe(q)
    assert bus.consume_overflow(q) is False


@pytest.mark.asyncio
async def test_sse_stream_recovers_from_bus_overflow_without_event_loss(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "sse_overflow.db"
    config = load_config_from_text(minimal_config_yaml)
    app = create_app(config, session_manager=None, database_path=db_path)

    # Replace event bus with a tiny queue to deterministically force overflow.
    small_bus = WatcherEventBus(max_queue_size=3)
    app.state.watcher.event_bus = small_bus
    store = WatcherStore(db_path)
    fp = access_fingerprint(config.telegram.access)

    # Seed event 1 so initial replay yields event 1.
    store.append_event(
        "default", "watcher", -10010, 1, "message.new", {"text": "m1"}, policy_fingerprint=fp
    )

    stream_route = next(
        r
        for r in http_watcher_mod.build_router().routes
        if getattr(r, "path", None) == "/watcher/stream"
    )
    fake_request = SimpleNamespace(
        app=app, is_disconnected=lambda: asyncio.sleep(0, result=False)
    )
    resp = await stream_route.endpoint(
        request=fake_request,
        after=0,
        consumer_id=None,
        account_id=None,
        chat_id=None,
        topic_id=None,
        folder=None,
        kinds=None,
        include_duplicates=False,
        heartbeat_seconds=5.0,
        max_events=13,
        last_event_id=None,
    )

    received_ids: list[int] = []
    it = resp.body_iterator

    # Consume event 1 from initial replay.
    first_chunk = await asyncio.wait_for(anext(it), timeout=2.0)
    assert first_chunk.startswith("id: 1\n")
    received_ids.append(1)

    # Burst 12 events (> max_queue_size=3) to overflow the subscriber queue before live loop catches up.
    for i in range(2, 14):
        _eid, _dup, persisted = store.append_event(
            "default",
            "watcher",
            -10010,
            i,
            "message.new",
            {"text": f"m{i}"},
            policy_fingerprint=fp,
        )
        assert persisted is not None
        small_bus.publish(persisted)

    assert len(small_bus._overflowed) == 1

    async with asyncio.timeout(3.0):
        async for chunk in it:
            for line in chunk.splitlines():
                if line.startswith("id: "):
                    received_ids.append(int(line.split(": ", 1)[1]))

    assert received_ids == list(range(1, 14))
    assert len(small_bus._subscribers) == 0


# ---------------------------------------------------------------------------
# Fix #2: Cross-process SQLite polling + filelock.Timeout on API startup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_lifespan_handles_watcher_filelock_timeout_and_polls_sqlite(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "cross_proc.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        watcher_overrides={"mode": "failover", "poll_interval_seconds": 0.05},
    )

    # Pre-acquire the watcher role lease to simulate another process owning the watcher.
    lock_path = str(db_path.resolve()) + ".watcher-watcher.lock"
    external_lock = FileLock(lock_path, timeout=0, preserve_lock_file=True, fallback_to_soft=False)
    external_lock.acquire()
    try:
        app = create_app(config, session_manager=None, database_path=db_path)
        async with app.router.lifespan_context(app):
            assert app.state.watcher.is_running is False
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/watcher/status", headers=AUTH)
                assert resp.status_code == 200

            # Write events directly from an "external" store (never publishing to app's event_bus).
            ext_store = WatcherStore(db_path)
            fp = access_fingerprint(config.accounts["acc1"].access)

            async def _external_writer() -> None:
                await asyncio.sleep(0.15)
                ext_store.append_event(
                    "acc1",
                    "watcher",
                    -10020,
                    101,
                    "message.new",
                    {"text": "from external process"},
                    policy_fingerprint=fp,
                )

            writer_task = asyncio.create_task(_external_writer())
            received_ids: list[int] = []
            heartbeats = 0
            try:
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://test"
                ) as client:
                    async with client.stream(
                        "GET",
                        "/watcher/stream",
                        params={"after": 0, "max_events": 1, "heartbeat_seconds": 10.0},
                        headers=AUTH,
                    ) as stream_resp:
                        assert stream_resp.status_code == 200
                        async with asyncio.timeout(4.0):
                            async for line in stream_resp.aiter_lines():
                                if line == ": heartbeat":
                                    heartbeats += 1
                                elif line.startswith("id: "):
                                    received_ids.append(int(line.split(": ", 1)[1]))
            finally:
                await writer_task

            assert len(received_ids) == 1
            assert heartbeats == 0
    finally:
        external_lock.release()


# ---------------------------------------------------------------------------
# Fix #3: Cross-account dedup without 60s cutoff for deterministic channel events
# ---------------------------------------------------------------------------


def test_cross_account_dedup_window_policy(tmp_path: Path) -> None:
    # Deterministic kinds -> False (no 60s cutoff).
    for kind, payload in [
        ("message.new", {"text": "hi"}),
        ("message.deleted", {}),
        ("message.edited", {"text": "v2", "edit_date": "2026-01-01T00:00:00+00:00"}),
        ("message.edited", {"text": "v2", "date": "2026-01-01T00:00:00+00:00"}),
        ("member.added", {"users": [1]}),
        ("group.title_changed", {"title": "New"}),
        ("topic.created", {"title": "General"}),
        ("message.pinned_service", {"pinned_msg_id": 5}),
        ("channel.gap", {"channel_id": 10, "pts": 99}),
    ]:
        assert _uses_windowed_dedup(kind, payload) is False, kind

    # Windowed kinds -> True (keep 60s cutoff).
    for kind, payload in [
        ("participant.updated", {"user_id": 5}),
        ("join_request.pending", {"recent_requesters": [5]}),
        ("message.reactions", {"results": []}),
        ("message.pinned", {"pinned": True, "messages": [5]}),
        ("message.edited", {"text": "no timestamp"}),
    ]:
        assert _uses_windowed_dedup(kind, payload) is True, kind

    db_path = tmp_path / "dedup.db"
    store = WatcherStore(db_path, dedup_window_seconds=1.0)
    old_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()

    # 1. Deterministic channel event: message.new backdated 2 hours ago still dedups acc2!
    eid1, dup1, _ = store.append_event(
        "acc1", "watcher", -100555, 42, "message.new", {"text": "hello"}
    )
    assert dup1 is False
    with store._connection() as db:
        db.execute("UPDATE watcher_events SET received_at=? WHERE id=?", (old_ts, eid1))

    _eid2, dup2, _ = store.append_event(
        "acc2", "watcher", -100555, 42, "message.new", {"text": "hello"}
    )
    assert dup2 is True
    ev = store.events(chat_id=-100555)["events"][0]
    assert set(ev["seen_by_accounts"]) == {"acc1", "acc2"}

    # 2. Windowed channel event: message.reactions backdated 2 hours ago does NOT dedup acc2.
    rid1, rdup1, _ = store.append_event(
        "acc1",
        "watcher",
        -100555,
        42,
        "message.reactions",
        {"results": [{"reaction": "ok", "count": 1}]},
    )
    assert rdup1 is False
    with store._connection() as db:
        db.execute("UPDATE watcher_events SET received_at=? WHERE id=?", (old_ts, rid1))

    _rid2, rdup2, _ = store.append_event(
        "acc2",
        "watcher",
        -100555,
        42,
        "message.reactions",
        {"results": [{"reaction": "ok", "count": 1}]},
    )
    assert rdup2 is False


# ---------------------------------------------------------------------------
# Fix #4: Failover leader must NOT be hijacked by before_connect on non-leader
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failover_leader_not_hijacked_by_standby_before_connect(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1", "acc2"],
        watcher_overrides={"mode": "failover", "poll_interval_seconds": 0.02},
    )
    clients = {"acc1": _FakeSmartClient(), "acc2": _FakeSmartClient()}

    class _Runtime:
        def __init__(self) -> None:
            self.managers: dict[str, Any] = {}
            self.registry = AccountRegistry(config)

        def _check_available(self) -> None:
            return None

        def get_manager(self, key: str) -> Any:
            if key not in self.managers:

                class _Mgr:
                    def __init__(self) -> None:
                        self.hook = None
                        self.session_path = str(config.accounts[key].session_path)

                    def configure_watcher(self, hook: Any) -> None:
                        self.hook = hook

                    async def get_client(self, **_kwargs: Any) -> Any:
                        c = clients[key]
                        if self.hook:
                            await self.hook(c)
                        return c

                    async def disconnect(self) -> None:
                        pass

                self.managers[key] = _Mgr()
            return self.managers[key]

        async def resolve_role(self, role: str, **_kwargs: Any) -> str:
            for key in config.roles[role]:
                if clients[key].connected:
                    return key
            raise RuntimeError("none")

    runtime = _Runtime()
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "failover.db")
    await supervisor.start()
    try:
        assert supervisor.is_running is True
        await _wait_until(lambda: supervisor._account == "acc1" and len(clients["acc1"].handlers) > 0)

        # Simulate another API endpoint opening standby acc2's client (firing acc2's before_connect).
        await runtime.get_manager("acc2").get_client(quiet=True)

        assert supervisor._account == "acc1"
        assert supervisor._failover_target == "acc1"
        assert len(clients["acc1"].handlers) == 3
        assert clients["acc2"].handlers == []

        # Now acc1 drops -> failover cleanly elects and attaches acc2.
        clients["acc1"].connected = False
        await _wait_until(lambda: supervisor._account == "acc2" and len(clients["acc2"].handlers) > 0)
        assert clients["acc1"].handlers == []
        assert supervisor._failover_target == "acc2"
    finally:
        await supervisor.stop()
    assert supervisor.is_running is False


# ---------------------------------------------------------------------------
# Fix #5: multi_active worker sleeps through expiring quarantine then resumes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_active_worker_sleeps_through_expiring_quarantine_and_resumes(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "quarantine_resume.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        watcher_overrides={"mode": "multi_active", "poll_interval_seconds": 0.02},
    )
    client = _FakeSmartClient()
    registry = AccountRegistry(config)
    get_client_calls = 0

    class _Mgr:
        def __init__(self) -> None:
            self.hook = None
            self.session_path = str(config.accounts["acc1"].session_path)

        def configure_watcher(self, hook: Any) -> None:
            self.hook = hook

        async def get_client(self, **_kwargs: Any) -> Any:
            nonlocal get_client_calls
            get_client_calls += 1
            if self.hook and not client.handlers:
                await self.hook(client)
            return client

        async def disconnect(self) -> None:
            pass

    mgr = _Mgr()
    runtime = SimpleNamespace(
        registry=registry,
        _check_available=lambda: None,
        get_manager=lambda _k: mgr,
    )

    # Pre-initialize SQLite schema and record an expiring quarantine with enough
    # margin for slower Windows CI startup so the quarantined state is observed reliably.
    WatcherStore(db_path)
    until_ts = time.time() + 1.2
    registry.record_quarantine("acc1", "peer_flood", until_ts, database_path=db_path)

    supervisor = WatcherSupervisor(config, runtime, db_path)
    await supervisor.start()
    try:
        # While quarantined, status becomes quarantined/degraded, task stays alive, 0 Telegram calls.
        await _wait_until(
            lambda: any(
                w["status"] == "quarantined" and w["health_state"] == "degraded"
                for w in supervisor.store.status()["watchers"]
            ),
            timeout=6.0,
        )
        assert not supervisor._worker_tasks["acc1"].done()
        assert get_client_calls == 0

        # Once quarantine expires, worker automatically resumes and resets health_state to healthy.
        await _wait_until(
            lambda: any(
                w["status"] == "running" and w["health_state"] == "healthy"
                for w in supervisor.store.status()["watchers"]
            ),
            timeout=6.0,
        )
        assert get_client_calls >= 1
        assert len(client.handlers) == 3
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_multi_active_indefinite_quarantine_does_not_overwrite_with_stopped(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "quarantine_perm.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        watcher_overrides={"mode": "multi_active", "poll_interval_seconds": 0.02},
    )
    registry = AccountRegistry(config)
    registry.record_quarantine("acc1", "manual_indefinite", None, database_path=db_path)

    mgr = SimpleNamespace(
        configure_watcher=lambda _h: None,
        disconnect=lambda: asyncio.sleep(0),
        get_client=lambda **_k: (_ for _ in ()).throw(AssertionError("must not connect")),
    )
    runtime = SimpleNamespace(
        registry=registry,
        _check_available=lambda: None,
        get_manager=lambda _k: mgr,
    )

    supervisor = WatcherSupervisor(config, runtime, db_path)
    await supervisor.start()
    try:
        await _wait_until(lambda: supervisor._worker_tasks["acc1"].done())
        rows = supervisor.store.status()["watchers"]
        assert rows[0]["status"] == "quarantined"
    finally:
        await supervisor.stop()


# ---------------------------------------------------------------------------
# Fix #6: Whitelist message update classes instead of hasattr(update, "message")
# ---------------------------------------------------------------------------


def test_non_whitelisted_message_updates_are_ignored_and_not_indexed(tmp_path: Path) -> None:
    store = WatcherStore(tmp_path / "whitelist.db")
    peer = SimpleNamespace(user_id=777)
    msg = SimpleNamespace(
        id=55,
        peer_id=peer,
        from_id=peer,
        message="scheduled or quick reply",
        date=datetime.now(UTC),
        edit_date=None,
        out=True,
        media=None,
        action=None,
    )

    for cls_name in (
        "UpdateNewScheduledMessage",
        "UpdateQuickReplyMessage",
        "UpdateBotNewBusinessMessage",
        "UpdateBotEditBusinessMessage",
    ):
        cls = type(cls_name, (), {})
        upd = cls()
        upd.message = msg
        extracted, side_effects = _extract_raw_events(upd, account_id="acc1", store=store)
        assert extracted == [], cls_name
        assert side_effects == [], cls_name

    # None of those should have been written to watcher_msg_index.
    assert store.lookup_messages("acc1", [55]) == {}

    # Whitelisted UpdateNewMessage DOES extract and index.
    UpdateNewMessage = type("UpdateNewMessage", (), {})
    good = UpdateNewMessage()
    good.message = msg
    extracted, _ = _extract_raw_events(good, account_id="acc1", store=store)
    assert len(extracted) == 1
    assert extracted[0]["kind"] == "message.new"
    assert store.lookup_messages("acc1", [55]) == {55: (777, None)}


# ---------------------------------------------------------------------------
# Fix #7: Stat-cached _check_config, lazy folder map, shared WatcherStore,
#         authorizer cache check before FolderMembershipCache, thread-safe lock
# ---------------------------------------------------------------------------


def test_check_config_uses_stat_cache(
    tmp_path: Path, minimal_config_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.config as cfg_mod

    path = tmp_path / "config.yml"
    path.write_text(minimal_config_yaml)
    config = load_config_from_text(minimal_config_yaml)
    calls = 0
    real_load = cfg_mod.load_config

    def _counting_load(p: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_load(p)

    monkeypatch.setattr(cfg_mod, "load_config", _counting_load)

    runtime = SimpleNamespace(invalidate=lambda _c: None, _restart_required=False)
    sup = WatcherSupervisor(config, runtime, tmp_path / "j.db", config_path=path)

    assert sup._check_config() is True
    assert sup._check_config() is True
    assert sup._check_config() is True
    assert calls == 1

    # Modify file with valid YAML change -> re-reads and invalidates.
    invalidated: list[Any] = []
    runtime.invalidate = invalidated.append
    data = yaml.safe_load(minimal_config_yaml)
    data["telegram"]["access"] = {"rules": []}
    path.write_text(yaml.safe_dump(data))
    assert sup._check_config() is False
    assert calls == 2
    assert len(invalidated) == 1


@pytest.mark.asyncio
async def test_shared_watcher_store_and_authorizer_cache_avoid_rebuilds(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.watcher as watcher_mod

    db_path = tmp_path / "shared.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        access={"rules": [{"chat": 10, "permission": "read"}]},
    )
    app = create_app(config, session_manager=None, database_path=db_path)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.get("/watcher/status", headers=AUTH)
        assert r1.status_code == 200
        s1 = app.state.watcher_store
        assert isinstance(s1, WatcherStore)

        r2 = await client.get("/watcher/consumers", headers=AUTH)
        assert r2.status_code == 200
        assert app.state.watcher_store is s1

        # MCP helper reuses the exact same cached store.
        assert _store_from_state(app.state) is s1

    # ensure_account_read_authorizer checks cached_authorizers BEFORE FolderMembershipCache.
    client_obj = object()
    manager = SimpleNamespace(
        is_connected=True,
        _client=client_obj,
        cached_state=lambda **_k: asyncio.sleep(0, result=SimpleNamespace(authorized=True)),
    )
    runtime = SimpleNamespace(
        registry=AccountRegistry(config),
        get_manager=lambda _acc: manager,
    )
    cached_auths: dict[Any, Any] = {}
    auth1 = await ensure_account_read_authorizer(
        store=s1,
        config=config,
        runtime=runtime,
        account_id="acc1",
        cached_authorizers=cached_auths,
    )
    assert auth1 is not None

    # After first call, even if FolderMembershipCache construction would blow up, cache hit succeeds.
    def _forbidden_cache(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("FolderMembershipCache must not be constructed on cache hit")

    monkeypatch.setattr(watcher_mod, "FolderMembershipCache", _forbidden_cache)
    auth2 = await ensure_account_read_authorizer(
        store=s1,
        config=config,
        runtime=runtime,
        account_id="acc1",
        cached_authorizers=cached_auths,
    )
    assert auth2 is auth1

    # _resolve_folder_chat_ids reuses store.folder_cache without calling FolderMembershipCache() again.
    assert _resolve_folder_chat_ids(s1, config, "Missing", account_id="acc1") == set()


@pytest.mark.asyncio
async def test_lazy_folder_map_not_loaded_when_webhooks_have_no_folders(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.watcher as watcher_mod

    db_path = tmp_path / "lazy_folder.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        watcher_overrides={
            "mode": "failover",
            "webhooks": [{"id": "wh1", "url": "https://example.test/h", "kinds": ["message.*"]}],
        },
    )
    folder_map_calls = 0
    real_fn = watcher_mod._folder_map_by_name

    def _spy(cache: Any) -> dict[str, set[int]]:
        nonlocal folder_map_calls
        folder_map_calls += 1
        return real_fn(cache)

    monkeypatch.setattr(watcher_mod, "_folder_map_by_name", _spy)

    client = _FakeSmartClient()
    runtime = SimpleNamespace(
        registry=AccountRegistry(config),
        _check_available=lambda: None,
        get_manager=lambda _k: SimpleNamespace(
            configure_watcher=lambda _h: None,
            get_client=lambda **_kw: asyncio.sleep(0, result=client),
            disconnect=lambda: asyncio.sleep(0),
            session_path=str(config.accounts["acc1"].session_path),
        ),
        resolve_role=lambda _r, **_kw: asyncio.sleep(0, result="acc1"),
    )
    sup = WatcherSupervisor(config, runtime, db_path)
    sup.store = WatcherStore(db_path)
    await sup._attach("acc1", client, recover=False)
    raw_handler = client.handlers[0][0]

    UpdateNewMessage = type("UpdateNewMessage", (), {})
    upd = UpdateNewMessage()
    upd.message = SimpleNamespace(
        id=1,
        peer_id=SimpleNamespace(channel_id=100),
        from_id=None,
        message="hi",
        date=datetime.now(UTC),
        edit_date=None,
        out=False,
        media=None,
        action=None,
    )
    await raw_handler(upd)
    assert folder_map_calls == 0


def test_watcher_store_write_lock_handles_concurrent_threads(tmp_path: Path) -> None:
    store = WatcherStore(tmp_path / "threaded.db", retain=1000)
    errors: list[BaseException] = []

    def _worker(tid: int) -> None:
        try:
            for i in range(15):
                store.append_event(
                    "default",
                    "watcher",
                    -10010,
                    tid * 100 + i,
                    "message.new",
                    {"text": f"t{tid}-{i}"},
                )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(t,)) for t in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(store.events(limit=100)["events"]) == 60


# ---------------------------------------------------------------------------
# Fix #8: Prune watcher_webhook_deliveries in _prune_in_tx
# ---------------------------------------------------------------------------


def test_prune_cleans_terminal_webhook_deliveries_and_preserves_active(tmp_path: Path) -> None:
    store = WatcherStore(
        tmp_path / "prune_wh.db",
        retain=3,
        retain_days=10,
        retention_batch_size=1000,
    )
    wh = SimpleNamespace(id="wh1", url="https://example.test/hook", max_retries=3)

    event_ids: list[int] = []
    for i in range(1, 8):
        eid = store.append(
            "default", "watcher", -10010, i, "message.new", {"text": f"m{i}"}, webhooks=[wh]
        )
        event_ids.append(eid)

    # Set statuses on deliveries for events 1..7:
    # Events 1..4 will be pruned by retain=3 (only events 5,6,7 kept).
    # 1: delivered (pruned by event_id)
    # 2: dead_letter (pruned by event_id)
    # 3: pending (MUST survive!)
    # 4: in_flight (MUST survive!)
    # 5: delivered + old updated_at > 10d (pruned by retain_days!)
    # 6: retry + old updated_at > 10d (MUST survive!)
    # 7: delivered + fresh (survives!)
    old_iso = (datetime.now(UTC) - timedelta(days=20)).isoformat()
    with store._connection() as db:
        db.execute("UPDATE watcher_webhook_deliveries SET status='delivered' WHERE event_id=?", (event_ids[0],))
        db.execute("UPDATE watcher_webhook_deliveries SET status='dead_letter' WHERE event_id=?", (event_ids[1],))
        db.execute("UPDATE watcher_webhook_deliveries SET status='pending' WHERE event_id=?", (event_ids[2],))
        db.execute("UPDATE watcher_webhook_deliveries SET status='in_flight' WHERE event_id=?", (event_ids[3],))
        db.execute(
            "UPDATE watcher_webhook_deliveries SET status='delivered', updated_at=? WHERE event_id=?",
            (old_iso, event_ids[4]),
        )
        db.execute(
            "UPDATE watcher_webhook_deliveries SET status='retry', updated_at=? WHERE event_id=?",
            (old_iso, event_ids[5]),
        )
        db.execute("UPDATE watcher_webhook_deliveries SET status='delivered' WHERE event_id=?", (event_ids[6],))

    pruned_events = store.prune()
    assert pruned_events == 4  # Return value strictly counts pruned watcher_events.

    remaining = {d["event_id"]: d["status"] for d in store.list_webhook_deliveries(limit=50)}
    assert event_ids[0] not in remaining
    assert event_ids[1] not in remaining
    assert event_ids[4] not in remaining
    assert remaining[event_ids[2]] == "pending"
    assert remaining[event_ids[3]] == "in_flight"
    assert remaining[event_ids[5]] == "retry"
    assert remaining[event_ids[6]] == "delivered"

    # Also test (3): terminal deliveries exceeding self.retain=3 pruned even when 0 events pruned!
    now_iso = datetime.now(UTC).isoformat()
    with store._connection() as db:
        for wh_idx in range(2, 7):
            db.execute(
                """
                INSERT INTO watcher_webhook_deliveries(
                    webhook_id, event_id, url, payload_json, status, attempts,
                    max_retries, next_attempt_at, created_at, updated_at
                ) VALUES(?,?,?,?,'delivered',1,3,0,?,?)
                """,
                (f"wh{wh_idx}", event_ids[6], "https://example.test/h", "{}", now_iso, now_iso),
            )

    assert store.prune() == 0
    terminal_after = [
        d
        for d in store.list_webhook_deliveries(limit=50)
        if d["status"] in {"delivered", "dead_letter"}
    ]
    assert len(terminal_after) == 3
    active_after = {
        d["event_id"]: d["status"]
        for d in store.list_webhook_deliveries(limit=50)
        if d["status"] in {"pending", "retry", "in_flight"}
    }
    assert active_after == {
        event_ids[2]: "pending",
        event_ids[3]: "in_flight",
        event_ids[5]: "retry",
    }


# ---------------------------------------------------------------------------
# Fix #9: SSE subscription leak on CancelledError during initial replay & GC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sse_unsubscribes_on_cancelled_error_during_initial_replay(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sse_cancel.db"
    config = load_config_from_text(minimal_config_yaml)
    app = create_app(config, session_manager=None, database_path=db_path)
    bus = app.state.watcher.event_bus
    assert len(bus._subscribers) == 0

    async def _raise_cancel(*_a: Any, **_k: Any) -> Any:
        raise asyncio.CancelledError()

    monkeypatch.setattr(http_watcher_mod, "read_authorized_events", _raise_cancel)

    # Find stream_events endpoint directly so CancelledError propagates cleanly.
    stream_route = next(
        r
        for r in http_watcher_mod.build_router().routes
        if getattr(r, "path", None) == "/watcher/stream"
    )
    fake_request = SimpleNamespace(app=app)
    with pytest.raises(asyncio.CancelledError):
        await stream_route.endpoint(
            request=fake_request,
            after=0,
            consumer_id=None,
            account_id=None,
            chat_id=None,
            topic_id=None,
            folder=None,
            kinds=None,
            include_duplicates=False,
            heartbeat_seconds=5.0,
            max_events=None,
            last_event_id=None,
        )
    assert len(bus._subscribers) == 0


@pytest.mark.asyncio
async def test_sse_uniterated_generator_unsubscribes_on_gc(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "sse_gc.db"
    config = load_config_from_text(minimal_config_yaml)
    app = create_app(config, session_manager=None, database_path=db_path)
    bus = app.state.watcher.event_bus
    assert len(bus._subscribers) == 0

    stream_route = next(
        r
        for r in http_watcher_mod.build_router().routes
        if getattr(r, "path", None) == "/watcher/stream"
    )
    fake_request = SimpleNamespace(app=app, is_disconnected=lambda: asyncio.sleep(0, result=False))
    resp = await stream_route.endpoint(
        request=fake_request,
        after=0,
        consumer_id=None,
        account_id=None,
        chat_id=None,
        topic_id=None,
        folder=None,
        kinds=None,
        include_duplicates=False,
        heartbeat_seconds=5.0,
        max_events=None,
        last_event_id=None,
    )
    assert len(bus._subscribers) == 1
    del resp
    gc.collect()
    assert len(bus._subscribers) == 0


# ---------------------------------------------------------------------------
# Fix #10: Fix q search when toggling enable_fts
# ---------------------------------------------------------------------------


def test_fts_toggle_marks_stale_uses_like_and_backfills_on_reenable(tmp_path: Path) -> None:
    db_path = tmp_path / "fts_toggle.db"

    # 1. Start with enable_fts=True.
    s_on = WatcherStore(db_path, enable_fts=True)
    e1 = s_on.append("default", "watcher", -10010, 1, "message.new", {"text": "alpha invoice"})
    assert [e["id"] for e in s_on.events(q="alpha")["events"]] == [e1]
    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            "SELECT value FROM schema_meta WHERE key='watcher_fts_state'"
        ).fetchone()[0]
    assert state == "synced"

    # 2. Toggle enable_fts=False, insert new event + service notice.
    s_off = WatcherStore(db_path, enable_fts=False)
    e2 = s_off.append("default", "watcher", -10010, 2, "message.new", {"text": "beta receipt"})
    s_off.append(
        "default",
        "watcher",
        TELEGRAM_SERVICE_CHAT_ID,
        3,
        "message.new",
        {"text": "secret login code", "service_notice": True},
    )
    s_off.append(
        "default",
        "watcher",
        SPAMBOT_USER_ID,
        4,
        "message.new",
        {"text": "spambot text", "service_notice": True},
    )
    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            "SELECT value FROM schema_meta WHERE key='watcher_fts_state'"
        ).fetchone()[0]
    assert state == "stale"

    # Searching with enable_fts=False must use LIKE and find BOTH alpha and beta!
    assert [e["id"] for e in s_off.events(q="beta")["events"]] == [e2]
    assert [e["id"] for e in s_off.events(q="alpha")["events"]] == [e1]
    assert s_off.events(q="secret")["events"] == []

    # 3. Toggle back to enable_fts=True -> rebuilds/backfills FTS and marks synced.
    s_on2 = WatcherStore(db_path, enable_fts=True)
    with sqlite3.connect(db_path) as conn:
        state = conn.execute(
            "SELECT value FROM schema_meta WHERE key='watcher_fts_state'"
        ).fetchone()[0]
        fts_rows = conn.execute("SELECT rowid, text FROM watcher_events_fts").fetchall()
    assert state == "synced"
    assert sorted(r[0] for r in fts_rows) == [e1, e2]
    assert [e["id"] for e in s_on2.events(q="beta")["events"]] == [e2]
    assert s_on2.events(q="secret")["events"] == []


# ---------------------------------------------------------------------------
# Fix #11: Fresh webhook HMAC timestamp & backoff + isolate slow webhooks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_fresh_hmac_timestamp_and_post_http_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.watcher as watcher_mod

    db_path = tmp_path / "wh_ts.db"
    store = WatcherStore(db_path)
    wh = SimpleNamespace(
        id="wh1",
        url="https://example.test/hook",
        secret="topsecret",
        batch_size=10,
        timeout_seconds=10.0,
        max_retries=3,
    )
    store.append("default", "watcher", -10010, 1, "message.new", {"text": "first"}, webhooks=[wh])
    store.append("default", "watcher", -10010, 2, "message.new", {"text": "second"}, webhooks=[wh])

    fake_now = [2000.0]
    monkeypatch.setattr(watcher_mod.time, "time", lambda: fake_now[0])
    # Ensure both pending rows are due at fake_now=2000.0
    with store._connection() as db:
        db.execute("UPDATE watcher_webhook_deliveries SET next_attempt_at=1000.0")

    captured: list[tuple[str, str, bytes]] = []

    class _SlowClockHttp:
        async def post(self, _url: str, *, content: bytes, headers: dict[str, str]) -> Any:
            captured.append(
                (
                    headers["X-Telegram-Assistant-Timestamp"],
                    headers["X-Signature-256"],
                    content,
                )
            )
            # Simulate 7 seconds elapsing during HTTP POST!
            fake_now[0] += 7.0
            return SimpleNamespace(status_code=500)

    dispatcher = WatcherWebhookDispatcher(store, [wh], http_client=_SlowClockHttp())
    processed = await dispatcher.dispatch_once(now=None)
    assert processed == 2

    # Delivery #1 signed at 2000, finished at 2007 -> next_attempt_at = 2007 + 2 = 2009.
    # Delivery #2 signed at 2007 (fresh!), finished at 2014 -> next_attempt_at = 2014 + 2 = 2016.
    assert captured[0][0] == "2000"
    assert captured[0][1] == compute_webhook_signature("topsecret", "2000", captured[0][2])
    assert captured[1][0] == "2007"
    assert captured[1][1] == compute_webhook_signature("topsecret", "2007", captured[1][2])

    deliveries = sorted(store.list_webhook_deliveries(limit=10), key=lambda d: d["id"])
    assert deliveries[0]["next_attempt_at"] == pytest.approx(2009.0)
    assert deliveries[1]["next_attempt_at"] == pytest.approx(2016.0)


@pytest.mark.asyncio
async def test_webhook_slow_endpoint_does_not_block_fast_endpoint_and_rolls_back_on_cancel(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wh_isolate.db"
    store = WatcherStore(db_path)
    wh_slow = SimpleNamespace(
        id="slow", url="https://slow.test/h", secret=None, batch_size=5, timeout_seconds=10.0, max_retries=3
    )
    wh_fast = SimpleNamespace(
        id="fast", url="https://fast.test/h", secret=None, batch_size=5, timeout_seconds=10.0, max_retries=3
    )
    store.append(
        "default", "watcher", -10010, 1, "message.new", {"text": "e1"}, webhooks=[wh_slow, wh_fast]
    )
    store.append(
        "default", "watcher", -10010, 2, "message.new", {"text": "e2"}, webhooks=[wh_slow, wh_fast]
    )

    unblock_slow = asyncio.Event()
    fast_done = asyncio.Event()
    fast_order: list[str] = []

    class _MixedHttp:
        async def post(self, url: str, *, content: bytes, headers: dict[str, str]) -> Any:
            if "slow.test" in url:
                await unblock_slow.wait()
                return SimpleNamespace(status_code=200)
            fast_order.append(headers["X-Telegram-Assistant-Event-Id"])
            if len(fast_order) == 2:
                fast_done.set()
            return SimpleNamespace(status_code=200)

    dispatcher = WatcherWebhookDispatcher(store, [wh_slow, wh_fast], http_client=_MixedHttp())
    task = asyncio.create_task(dispatcher.dispatch_once(now=time.time() + 1.0))

    # Fast webhook completes BOTH events in FIFO order while slow webhook is still blocked!
    await asyncio.wait_for(fast_done.wait(), timeout=2.0)
    await _wait_until(
        lambda: (
            len(rows := store.list_webhook_deliveries(webhook_id="fast", limit=10)) == 2
            and all(r["status"] == "delivered" for r in rows)
        ),
        timeout=4.0,
    )
    assert not task.done()
    assert len(fast_order) == 2
    assert int(fast_order[0]) < int(fast_order[1])

    # Now cancel dispatch_once while slow webhook is still blocked -> slow rows must roll back to retry!
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    slow_rows = store.list_webhook_deliveries(webhook_id="slow", limit=10)
    assert all(r["status"] == "retry" for r in slow_rows)
    fast_rows = store.list_webhook_deliveries(webhook_id="fast", limit=10)
    assert all(r["status"] == "delivered" for r in fast_rows)


# ---------------------------------------------------------------------------
# Fix #12: Resolve InputPeerSelf (Saved Messages) on UpdateDialogFilter
# ---------------------------------------------------------------------------


def test_dialog_filter_resolves_input_peer_self_or_invalidates_cache(tmp_path: Path) -> None:
    InputPeerSelf = type("InputPeerSelf", (), {})
    flt_include = SimpleNamespace(
        title="Saved",
        include_peers=[InputPeerSelf(), SimpleNamespace(channel_id=100)],
        pinned_peers=[],
        exclude_peers=[],
    )

    # Resolved when self_user_id is known.
    chat_ids, unresolved = _extract_filter_chat_ids(flt_include, self_user_id=4242)
    assert unresolved is False
    assert chat_ids == {4242, 100}

    # Unresolved when self_user_id is None.
    chat_ids_unknown, unresolved_unknown = _extract_filter_chat_ids(flt_include, self_user_id=None)
    assert unresolved_unknown is True
    assert chat_ids_unknown == {100}

    cache = FolderMembershipCache(tmp_path / "fmc.db", account_id="acc1")
    cache.save({1: ("Existing", {500})}, time.time())

    upd = SimpleNamespace(id=2, filter=flt_include)
    _apply_dialog_filter_to_cache(cache, upd, self_user_id=4242)
    loaded = cache.load()
    assert loaded is not None
    assert loaded[0][2] == ("Saved", {100, 4242})

    # When self_user_id is None and InputPeerSelf is present -> clear cache instead of partial map.
    _apply_dialog_filter_to_cache(cache, upd, self_user_id=None)
    assert cache.load() is None


@pytest.mark.asyncio
async def test_webhook_dispatcher_start_runs_independent_tasks_per_webhook(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wh_bg.db"
    store = WatcherStore(db_path)
    wh_slow = SimpleNamespace(
        id="slow", url="https://slow.test/h", secret=None, batch_size=5, timeout_seconds=10.0, max_retries=3
    )
    wh_fast = SimpleNamespace(
        id="fast", url="https://fast.test/h", secret=None, batch_size=5, timeout_seconds=10.0, max_retries=3
    )
    store.append(
        "default", "watcher", -10010, 1, "message.new", {"text": "e1"}, webhooks=[wh_slow, wh_fast]
    )

    unblock_slow = asyncio.Event()
    fast_delivered = asyncio.Event()

    class _BgHttp:
        async def post(self, url: str, **_kwargs: Any) -> Any:
            if "slow.test" in url:
                await unblock_slow.wait()
                return SimpleNamespace(status_code=200)
            fast_delivered.set()
            return SimpleNamespace(status_code=200)

    dispatcher = WatcherWebhookDispatcher(
        store, [wh_slow, wh_fast], http_client=_BgHttp(), poll_interval_seconds=0.02
    )
    dispatcher.start()
    try:
        assert set(dispatcher._tasks) == {"slow", "fast"}
        await asyncio.wait_for(fast_delivered.wait(), timeout=2.0)
        await _wait_until(
            lambda: all(
                r["status"] == "delivered"
                for r in store.list_webhook_deliveries(webhook_id="fast", limit=10)
            )
        )
        # Slow webhook is still blocked, didn't stall fast webhook!
        assert not unblock_slow.is_set()
    finally:
        await dispatcher.stop()
    assert dispatcher._tasks == {}

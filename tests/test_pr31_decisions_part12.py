"""Tests for PR #31 review decisions #1, #2, #3, #4, and #5."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

from telegram_assistant.account_management import add_account
from telegram_assistant.config import load_config, load_config_from_text
from telegram_assistant.config.models import PlanfixPluginConfig, TelegramAccountConfig
from telegram_assistant.folders import FolderSnapshot
from telegram_assistant.groups.service import (
    GroupCreateNeedsReview,
    GroupCreateRequest,
    create_group,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.messages.pacing import PacedFloodWaitError, Pacer
from telegram_assistant.messages.service import (
    MessageSendNeedsReview,
    SendMessageRequest,
    send_message,
)
from telegram_assistant.persistence.models import OperationStatus
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.plugins.planfix import PlanfixPlugin
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    collect_sibling_protected_accounts,
)
from telegram_assistant.telegram_client.session import TelethonSessionManager
from telegram_assistant.worker.queue import FloodWaitError


class _FakeFolderBackend:
    def __init__(self) -> None:
        self.added: list[tuple[int, int]] = []

    async def list_folders(self) -> list[FolderSnapshot]:
        return [FolderSnapshot(folder_id=2, folder_name="Planfix clients", chats=[])]

    async def add_chat_to_folder(self, folder_id: int, chat_id: int) -> None:
        self.added.append((folder_id, chat_id))


class _FakeGroupBackend:
    def __init__(
        self,
        *,
        create_error: BaseException | None = None,
        post_create_error: BaseException | None = None,
    ) -> None:
        self._create_error = create_error
        self._post_create_error = post_create_error
        self.created: list[str] = []

    async def create_supergroup(
        self, *, title: str, about: str | None, enable_topics: bool
    ) -> int:
        if self._create_error is not None:
            raise self._create_error
        self.created.append(title)
        return -100777

    async def add_member(self, *, chat_id: int, user: str) -> None:
        return None

    async def import_contact(
        self, *, phone: str, first_name: str, last_name: str = ""
    ) -> int | None:
        return None

    async def promote_admin(self, *, chat_id: int, user: str, **_kw: Any) -> None:
        return None

    async def create_invite_link(self, *, chat_id: int) -> str:
        return "https://t.me/+test"

    async def send_message(self, *, chat_id: int, text: str) -> int:
        return 1

    async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
        return None

    async def set_title(self, *, chat_id: int, title: str) -> None:
        return None

    async def get_topics_layout(self, *, chat_id: int) -> bool:
        return False

    async def chat_exists(self, *, chat_id: int) -> bool:
        return True

    async def set_default_permissions(
        self, *, chat_id: int, allow_create_topics: bool, allow_pin_messages: bool
    ) -> None:
        if self._post_create_error is not None:
            raise self._post_create_error
        return None

    async def get_recent_messages(
        self, *, chat_id: int, limit: int
    ) -> list[dict[str, Any]]:
        return []

    async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
        return None


# ---------------------------------------------------------------------------
# Decision #1: Pacer max_inline_wait_seconds & POST /groups 429 + Retry-After
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pacer_max_inline_wait_raises_immediately_without_advancing_gate(
    tmp_path: Path,
) -> None:
    gate = RateGateStore(tmp_path / "gate.db")
    sleeps: list[float] = []
    now = 1000.0

    async def fake_sleep(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=300.0,
        max_inline_wait_seconds=10.0,
        sleep=fake_sleep,
        clock=lambda: now,
    )

    # First call reserves the 300s interval and runs immediately.
    assert await pacer.run("group_create:acc1", lambda: asyncio.sleep(0, result="first")) == "first"
    assert gate.peek("group_create:acc1") == pytest.approx(1300.0)

    # Call 1s later sees 299s wait (> 10s inline cap): raises PacedFloodWaitError(attempts=0)
    # without sleeping and WITHOUT pushing gate past 1300.0.
    now = 1001.0
    ran = False

    async def never_runs() -> str:
        nonlocal ran
        ran = True
        return "nope"

    with pytest.raises(PacedFloodWaitError) as exc_info:
        await pacer.run("group_create:acc1", never_runs)

    assert ran is False
    assert sleeps == []
    assert exc_info.value.attempts == 0
    assert exc_info.value.scope == "group_create:acc1"
    assert exc_info.value.retry_after_seconds == pytest.approx(299.0)
    assert gate.peek("group_create:acc1") == pytest.approx(1300.0)

    # A wait <= 10.0s (e.g. 5s left) DOES sleep inline and succeeds.
    now = 1295.0
    assert await pacer.run("group_create:acc1", lambda: asyncio.sleep(0, result="ok")) == "ok"
    assert sleeps == [pytest.approx(5.0)]


@pytest.mark.asyncio
async def test_http_create_group_inline_wait_cap_returns_429_and_cleans_pending_row(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["group_create_min_interval_seconds"] = 300.0
    raw["plugins"]["planfix"]["enabled"] = False
    cfg = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "groups.db"
    store = OperationStore(db_path)
    backend = _FakeGroupBackend()
    app = create_app(
        cfg,
        database_path=db_path,
        operation_store=store,
        group_backend_factory=lambda _r: backend,
        folder_backend_factory=lambda _r: _FakeFolderBackend(),
    )

    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r1 = await client.post(
            "/telegram/groups",
            headers=headers,
            json={"title": "Group One", "external_ref": 1001, "skip_reserve": True},
        )
        assert r1.status_code == 200, r1.text

        # Second create hits the 300s interval (> 10s inline cap) -> immediate 429
        r2 = await client.post(
            "/telegram/groups",
            headers=headers,
            json={"title": "Group Two", "external_ref": 1002, "skip_reserve": True},
        )
        assert r2.status_code == 429, r2.text
        assert int(r2.headers["Retry-After"]) >= 290
        detail = r2.json()["detail"]
        assert detail["error"] == "rate_limited"
        assert detail["retry_after_seconds"] >= 290
        assert "detail" in detail

        # Pending row for external_ref=1002 MUST have been deleted so retry is unblocked
        assert store.find_by_idempotency_key("group_create:external_ref=1002") is None


def test_example_templates_have_lower_step_delay_and_opt_in_cleanup() -> None:
    root = Path(__file__).resolve().parent.parent / "docs"
    for name in ("config.safe-2account.example.yml", "config.safe-multiaccount.example.yml"):
        cfg = load_config(root / name)
        assert cfg.telegram.group_create_step_delay_seconds == 1.0
        assert cfg.plugins.planfix.cleanup_messages is False


# ---------------------------------------------------------------------------
# Decision #2: flood_sleep_threshold, OperationStore.delete_operation, pre-side-effect 429
# ---------------------------------------------------------------------------


def test_operation_store_delete_operation_returns_bool(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "ops.db")
    assert store.delete_operation("nonexistent") is False
    begin = store.begin_operation(
        operation_type="group_create",
        idempotency_key="k1",
        request_payload={"title": "A"},
    )
    assert store.delete_operation(begin.operation.id) is True
    assert store.delete_operation(begin.operation.id) is False


@pytest.mark.asyncio
async def test_session_manager_wires_flood_sleep_threshold_to_factory(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telegram_assistant.telegram_client import session as session_mod
    from telegram_assistant.telegram_client import session_import

    captured: list[dict[str, Any]] = []

    class _DummyClient:
        def is_connected(self) -> bool:
            return True

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    def _fake_create_session_client(
        session_path: str, api_id: int, api_hash: str, **kwargs: Any
    ) -> _DummyClient:
        captured.append({"session_path": session_path, "api_id": api_id, **kwargs})
        return _DummyClient()

    monkeypatch.setattr(session_import, "create_session_client", _fake_create_session_client)

    cfg = load_config_from_text(minimal_config_yaml)
    assert cfg.telegram.flood_sleep_threshold == 10

    s1 = tmp_path / "s1.session"
    mgr1 = TelethonSessionManager(
        cfg.telegram.model_copy(update={"session_path": str(s1)}),
        client_factory=session_mod._REAL_DEFAULT_FACTORY,
    )
    await mgr1.get_client()
    await mgr1.disconnect()
    assert captured[-1]["flood_sleep_threshold"] == 10

    s2 = tmp_path / "s2.session"
    mgr2 = TelethonSessionManager(
        cfg.telegram.model_copy(
            update={"session_path": str(s2), "flood_sleep_threshold": 0}
        ),
        client_factory=session_mod._REAL_DEFAULT_FACTORY,
    )
    await mgr2.get_client()
    await mgr2.disconnect()
    assert captured[-1]["flood_sleep_threshold"] == 0


@pytest.mark.asyncio
async def test_create_group_pre_vs_post_side_effect_flood_wait(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "state.db")
    gate = RateGateStore(tmp_path / "gate.db")
    gate.block_until("group_create:acc1", 5000.0)

    pacer = Pacer(
        gate,
        min_interval_seconds=1.0,
        max_inline_wait_seconds=10.0,
        clock=lambda: 1000.0,
    )
    backend = _FakeGroupBackend()

    # Pre-side-effect PacedFloodWaitError (attempts == 0) deletes op & re-raises FloodWaitError
    with pytest.raises(PacedFloodWaitError):
        await create_group(
            backend=backend,
            folder_backend=_FakeFolderBackend(),
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(title="Blocked", external_ref=2001),
            pacer=pacer,
            account_id="acc1",
        )
    assert store.find_by_idempotency_key("group_create:external_ref=2001") is None
    assert backend.created == []

    # FloodWaitError from create_supergroup itself (nothing created) deletes op & raises FloodWaitError
    flood_backend = _FakeGroupBackend(create_error=FloodWaitError(25.0))
    with pytest.raises(FloodWaitError):
        await create_group(
            backend=flood_backend,
            folder_backend=_FakeFolderBackend(),
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(title="RpcFlood", external_ref=2002),
        )
    assert store.find_by_idempotency_key("group_create:external_ref=2002") is None

    # Post-create FloodWaitError (after CreateChannel succeeded) -> marks needs_review with chat_id saved
    post_flood_backend = _FakeGroupBackend(post_create_error=FloodWaitError(25.0))
    with pytest.raises(GroupCreateNeedsReview):
        await create_group(
            backend=post_flood_backend,
            folder_backend=_FakeFolderBackend(),
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(title="PostRpcFlood", external_ref=2003),
        )
    op = store.find_by_idempotency_key("group_create:external_ref=2003")
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW
    assert op.result_payload == {"telegram_chat_id": -100777, "partial": True}


@pytest.mark.asyncio
async def test_send_message_pre_side_effect_flood_wait_deletes_row_and_returns_429(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "msg.db"
    store = OperationStore(db_path)

    async def _flood_downloader(_url: str) -> str:
        raise FloodWaitError(17.0)

    class _NeverSendBackend:
        async def send_message(self, **_kw: Any) -> int:
            raise AssertionError("send_message should not run")

    with pytest.raises(FloodWaitError):
        await send_message(
            backend=_NeverSendBackend(),
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="hello",
                file_urls=("https://example.test/a.png",),
                operation_id="op-pre-fw",
            ),
            downloader=_flood_downloader,
        )
    assert store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-pre-fw") is None

    # HTTP route maps pre-side-effect FloodWaitError (e.g. during topic_name lookup) to 429
    class _FloodingTopicBackend:
        async def list_topics(self, *, chat_id: int) -> list[Any]:
            raise FloodWaitError(17.0)

    app = create_app(
        cfg,
        database_path=db_path,
        operation_store=store,
        message_backend_factory=lambda _r: _NeverSendBackend(),
        topic_backend_factory=lambda _r: _FloodingTopicBackend(),
    )

    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/telegram/messages",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "topic_name": "General",
                "text": "hello",
                "operation_id": "op-http-pre-fw",
            },
        )
        assert resp.status_code == 429, resp.text
        assert resp.headers["Retry-After"] == "17"
        assert resp.json()["detail"]["error"] == "rate_limited"
        assert (
            store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-http-pre-fw")
            is None
        )

    # FloodWaitError on backend.send_message itself (nothing sent) deletes op & re-raises FloodWaitError
    class _SendRpcFloodBackend:
        async def send_message(self, **_kw: Any) -> int:
            raise FloodWaitError(9.0)

    with pytest.raises(FloodWaitError):
        await send_message(
            backend=_SendRpcFloodBackend(),
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="hello",
                operation_id="op-rpc-fw",
            ),
        )
    assert (
        store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-rpc-fw")
        is None
    )

    # Partial multi-chunk FloodWaitError (after earlier chunk sent) still marks needs_review
    class _PartialPostRpcFloodBackend:
        async def send_message(self, **_kw: Any) -> int:
            err = FloodWaitError(9.0)
            err.partial_sent_ids = [401, 402]  # type: ignore[attr-defined]
            raise err

    with pytest.raises(MessageSendNeedsReview):
        await send_message(
            backend=_PartialPostRpcFloodBackend(),
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="hello",
                operation_id="op-post-fw",
            ),
        )
    op = store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-post-fw")
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW


# ---------------------------------------------------------------------------
# Decision #3: Planfix background cleanup in HTTP/MCP + shutdown drain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_planfix_background_cleanup_non_blocking_and_drained(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    sleep_started = asyncio.Event()
    release_sleep = asyncio.Event()
    deleted_ids: list[int] = []

    async def _gated_sleep(_sec: float) -> None:
        sleep_started.set()
        await release_sleep.wait()

    class _Backend:
        async def send_message(
            self, *, chat_id: int, text: str, topic_id: int | None = None
        ) -> int:
            return 50

        async def get_recent_messages(
            self, *, chat_id: int, limit: int, topic_id: int | None = None
        ) -> list[dict[str, Any]]:
            return [
                {"id": 49, "sender_username": "planfix_bot", "reply_to_msg_id": None, "text": "hi"},
                {"id": 50, "sender_username": "me", "reply_to_msg_id": None, "text": "/task 7"},
                {"id": 51, "sender_username": "planfix_bot", "reply_to_msg_id": 50, "text": "ok"},
            ]

        async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
            deleted_ids.extend(int(m) for m in message_ids)

    bg_tasks: set[asyncio.Task[Any]] = set()
    plugin = PlanfixPlugin(
        PlanfixPluginConfig(
            enabled=True,
            cleanup_messages=True,
            task_reply_wait_seconds=0,
            cleanup_delay_seconds=30.0,
        ),
        sleep=_gated_sleep,
        background_tasks=bg_tasks,
    )

    skipped: list[dict[str, Any]] = []
    sent = await asyncio.wait_for(
        plugin.after_group_create(
            backend=_Backend(),
            chat_id=-1001,
            external_ref=7,
            members_added=["@planfix_bot"],
            skipped=skipped,
        ),
        timeout=0.5,
    )
    assert sent is True
    assert len(bg_tasks) == 1
    assert deleted_ids == []

    await asyncio.wait_for(sleep_started.wait(), timeout=0.5)
    release_sleep.set()
    await asyncio.gather(*list(bg_tasks))
    assert set(deleted_ids) == {49, 50, 51}
    assert bg_tasks == set()

    # Also verify failing background task logs and cleans itself out of bg_tasks
    class _FailingBackend(_Backend):
        async def get_recent_messages(
            self, *, chat_id: int, limit: int, topic_id: int | None = None
        ) -> list[dict[str, Any]]:
            raise RuntimeError("boom")

        async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
            raise RuntimeError("delete boom")

    plugin_topic = PlanfixPlugin(
        PlanfixPluginConfig(
            enabled=True,
            cleanup_messages=True,
            task_reply_wait_seconds=0,
            cleanup_delay_seconds=5.0,
        ),
        sleep=lambda _s: asyncio.sleep(0),
        background_tasks=bg_tasks,
    )
    await plugin_topic.after_topic_create(
        backend=_FailingBackend(),
        chat_id=-1001,
        topic_id=9,
        external_ref=8,
        skipped=[],
    )
    await asyncio.gather(*list(bg_tasks), return_exceptions=True)
    assert bg_tasks == set()


@pytest.mark.asyncio
async def test_http_app_lifespan_tracks_and_cancels_planfix_cleanup_tasks(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["plugins"]["planfix"]["enabled"] = True
    raw["plugins"]["planfix"]["cleanup_messages"] = True
    raw["plugins"]["planfix"]["cleanup_delay_seconds"] = 120.0
    cfg = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "bg.db"

    backend = _FakeGroupBackend()
    app = create_app(
        cfg,
        database_path=db_path,
        operation_store=OperationStore(db_path),
        group_backend_factory=lambda _r: backend,
        folder_backend_factory=lambda _r: _FakeFolderBackend(),
    )

    # Inject a sleeping cleanup sleep via PlanfixPlugin._sleep so POST returns immediately
    # and the tracked task remains pending until lifespan shutdown cancels it cleanly.
    planfix_plugin = app.state.plugin_registry.active[0]
    assert isinstance(planfix_plugin, PlanfixPlugin)
    started = asyncio.Event()

    async def _slow_sleep(_s: float) -> None:
        started.set()
        await asyncio.sleep(60.0)

    planfix_plugin._sleep = _slow_sleep

    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await asyncio.wait_for(
                client.post(
                    "/telegram/groups",
                    headers=headers,
                    json={
                        "title": "Fast Return",
                        "external_ref": 3001,
                        "members": ["@planfix_bot"],
                        "skip_reserve": True,
                    },
                ),
                timeout=1.0,
            )
            assert resp.status_code == 200, resp.text
            assert len(app.state.background_tasks) == 1
            await asyncio.wait_for(started.wait(), timeout=1.0)

    # Lifespan shutdown cancelled and cleared all tracked background tasks.
    assert app.state.background_tasks == set()


# ---------------------------------------------------------------------------
# Decision #4: account_identities cache & sibling protected accounts propagation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_identities_cache_and_child_app_propagation(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "identities.db"
    rate_gate = RateGateStore(db_path)

    # 1. RateGateStore CRUD + COALESCE preservation
    rate_gate.record_account_identity("creator", user_id=10001, username=None, now=10.0)
    rate_gate.record_account_identity("creator", user_id=None, username="@Creator_Handle", now=20.0)
    rows = rate_gate.list_account_identities()
    assert len(rows) == 1
    assert rows[0]["account_id"] == "creator"
    assert rows[0]["user_id"] == 10001
    assert rows[0]["username"] == "Creator_Handle"

    # 2. SessionManager.state() resolves get_me() and persists into account_identities
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["reserve_admins"] = ["@PrimaryReserve"]
    raw["telegram"]["reserve_members"] = ["@planfix_bot"]
    raw["accounts"] = {
        "creator": {
            **raw["telegram"],
            "session_path": str(tmp_path / "creator" / "session.session"),
            "username": "CreatorCfg",
            "user_id": 10001,
            "reserve_admins": ["@SiblingAdmin"],
        },
        "worker": {
            **raw["telegram"],
            "session_path": str(tmp_path / "worker" / "session.session"),
            "reserve_members": ["@SiblingMember"],
        },
    }
    raw["default_account"] = "worker"
    cfg = load_config_from_text(yaml.safe_dump(raw))

    class _IdentityClient:
        def __init__(self, _path: str, *_a: Any, **_kw: Any) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            return SimpleNamespace(id=20002, username="WorkerLive")

        async def disconnect(self) -> None:
            self._connected = False

    registry = AccountRegistry(cfg, client_factory=_IdentityClient, database_path=db_path)
    worker_mgr = registry.get_manager("worker")
    state = await worker_mgr.state()
    assert state.authorized is True
    await worker_mgr.disconnect()

    by_id = {row["account_id"]: row for row in rate_gate.list_account_identities()}
    assert by_id["worker"]["user_id"] == 20002
    assert by_id["worker"]["username"] == "WorkerLive"

    # 3. add_account with --source records imported sidecar identity
    from telethon.crypto import AuthKey
    from telethon.sessions import SQLiteSession

    cfg_path = tmp_path / "config.yml"
    raw["telegram"]["session_path"] = str(tmp_path / "state_anchor" / "session.session")
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    src_session = tmp_path / "import_src.session"
    s = SQLiteSession(str(src_session))
    s.set_dc(2, "149.154.167.51", 443)
    s.auth_key = AuthKey(b"a" * 256)
    s.save()
    s.close()
    src_session.with_suffix(".json").write_text(
        json.dumps({"id": 30003, "username": "ImportedBot"}), encoding="utf-8"
    )
    await add_account(
        "imported",
        config=cfg_path,
        accounts_dir=tmp_path / "accounts",
        source=src_session,
    )
    saved_cfg = load_config(cfg_path)
    imported_db = tmp_path / "state_anchor" / "state.db"
    imported_rows = {
        row["account_id"]: row
        for row in RateGateStore(imported_db).list_account_identities()
    }
    assert imported_rows["imported"]["user_id"] == 30003
    assert imported_rows["imported"]["username"] == "ImportedBot"
    assert isinstance(saved_cfg.accounts["creator"], TelegramAccountConfig)

    # 4. collect_sibling_protected_accounts + parent/child propagation
    sibling_set = collect_sibling_protected_accounts(cfg, db_path)
    assert {
        "@creatorcfg",
        "10001",
        "@workerlive",
        "20002",
        "@primaryreserve",
        "@planfix_bot",
        "@siblingadmin",
        "@siblingmember",
    } <= sibling_set

    app = create_app(cfg, database_path=db_path)
    app.state.account_runtime.registry = AccountRegistry(
        cfg, client_factory=_IdentityClient, database_path=db_path
    )
    try:
        assert app.state.extra_protected_accounts == sibling_set
        child_app = await app.state.account_runtime.get_app("worker")
        assert child_app.state.extra_protected_accounts == sibling_set
    finally:
        await app.state.account_runtime.disconnect()

    from telegram_assistant.cli import main as cli_main
    from telegram_assistant.members.service import protected_user_set

    raw_single = dict(raw)
    raw_single["accounts"] = {}
    single_view_cfg = load_config_from_text(yaml.safe_dump(raw_single))
    cli_set = cli_main._cli_protected_users(single_view_cfg, cfg_path, protected_user_set)
    assert {"@creatorcfg", "10001", "@siblingadmin", "@siblingmember"} <= cli_set

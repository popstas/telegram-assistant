"""Regression tests for PR #31 service-layer fixes.

Covers:
1. Quarantine handling with ``dry_run=True`` vs ``dry_run=False`` across
   ``messages`` (domain + HTTP ``POST /telegram/messages`` targeted and mass)
   and sibling services (``bots``, ``groups``, ``invites``, ``members``,
   ``topics``).
2. Clean English wording (no dangling prepositions) in protected-account
   warnings and errors from ``members.service.check_protected_member`` across
   ``promote_member``, ``set_member_rank``, ``demote_member``,
   ``restrict_member``, and ``remove``.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.bots.service import add_bot_to_chat, bind_bot_command
from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.folders.service import FolderChat, FolderSnapshot
from telegram_assistant.groups.service import (
    BackfillReserveAdminsRequest,
    BackfillReserveBotsRequest,
    backfill_reserve_admins,
    backfill_reserve_bots,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.invites.service import join_by_invite_link
from telegram_assistant.members.service import (
    ProtectedAccountError,
    check_protected_member,
    demote_member,
    promote_member,
    restrict_member,
    set_member_rank,
    unban_member,
)
from telegram_assistant.messages.service import (
    MassSendRequest,
    SendMessageRequest,
    mass_send_message,
    send_message,
)
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.errors import AccountSafetyError
from telegram_assistant.topics.service import (
    TopicSummary,
    delete_topic,
    edit_topic,
    pin_topic,
    set_general_topic_hidden,
)


class _NeverMutateBackend:
    """Backend stub that fails the test if any mutating method is called."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        async def _boom(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            raise AssertionError(f"unexpected backend call: {name}")

        return _boom


# ---------------------------------------------------------------------------
# 1. Messages domain + HTTP dry_run & quarantine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_message_dry_run_skips_quarantine_and_writes(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "state.db")
    gate = RateGateStore(tmp_path / "gate.db")
    gate.record_quarantine("acc1", "account_peer_flood", until_ts=time.time() + 3600)
    backend = _NeverMutateBackend()
    download_calls: list[str] = []

    async def _downloader(url: str) -> str:
        download_calls.append(url)
        raise AssertionError("downloader must not run during dry_run")

    # Quarantined + dry_run=True -> succeeds with preview, no DB/Telegram writes
    result, op = await send_message(
        backend=backend,
        store=store,
        request=SendMessageRequest(
            telegram_chat_id=-1001,
            text="preview hello",
            operation_id="op-dry-1",
            file_urls=("https://example.test/a.png",),
            dry_run=True,
        ),
        downloader=_downloader,
        rate_gate=gate,
        account_id="acc1",
    )
    assert op is None
    assert result.dry_run is True
    assert result.telegram_chat_id == -1001
    assert result.telegram_message_id is None
    assert result.to_dict()["dry_run"] is True
    assert backend.calls == []
    assert download_calls == []
    assert (
        store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-dry-1")
        is None
    )

    # Non-quarantined + dry_run=True -> also must NEVER send or write to store
    gate.clear_quarantine("acc1")
    result_open, op_open = await send_message(
        backend=backend,
        store=store,
        request=SendMessageRequest(
            telegram_chat_id=-1001,
            text="preview while healthy",
            operation_id="op-dry-2",
            dry_run=True,
        ),
        rate_gate=gate,
        account_id="acc1",
    )
    assert op_open is None
    assert result_open.dry_run is True
    assert backend.calls == []
    assert (
        store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-dry-2")
        is None
    )

    # Quarantined + dry_run=False -> fails immediately with account_quarantined
    gate.record_quarantine("acc1", "account_peer_flood", until_ts=time.time() + 3600)
    with pytest.raises(AccountSafetyError) as exc_info:
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="live send",
                operation_id="op-live-1",
                dry_run=False,
            ),
            rate_gate=gate,
            account_id="acc1",
        )
    assert exc_info.value.code == "account_quarantined"
    assert backend.calls == []
    assert (
        store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-live-1")
        is None
    )


@pytest.mark.asyncio
async def test_send_message_dry_run_still_enforces_validation_and_access(
    tmp_path: Path,
) -> None:
    store = OperationStore(tmp_path / "state.db")
    gate = RateGateStore(tmp_path / "gate.db")
    gate.record_quarantine("acc1", "account_frozen", until_ts=time.time() + 3600)
    backend = _NeverMutateBackend()

    # Empty text/attachments still fails validation even on dry_run=True
    with pytest.raises(ValueError, match="non-empty text"):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(telegram_chat_id=-1001, text="   ", dry_run=True),
            rate_gate=gate,
            account_id="acc1",
        )

    # WRITE access policy still enforced on dry_run=True
    policy = AccessConfig(rules=[AccessRule(all=True, permission="read")])
    authorizer = Authorizer(policy)
    with pytest.raises(AccessDenied):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="denied preview", dry_run=True
            ),
            authorizer=authorizer,
            rate_gate=gate,
            account_id="acc1",
        )


@pytest.mark.asyncio
async def test_mass_send_message_dry_run_vs_live_quarantine(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "state.db")
    gate = RateGateStore(tmp_path / "gate.db")
    gate.record_quarantine("acc1", "account_peer_flood", until_ts=time.time() + 3600)
    msg_backend = _NeverMutateBackend()

    class _FakeFolderBackend:
        async def list_folders(self) -> list[FolderSnapshot]:
            return [
                FolderSnapshot(
                    folder_id=7,
                    folder_name="Ops",
                    chats=[
                        FolderChat(chat_id=-1001, title="Alpha"),
                        FolderChat(chat_id=-1002, title="Beta"),
                    ],
                )
            ]

    class _FakeTopicBackend:
        async def list_topics(self, *, chat_id: int) -> list[TopicSummary]:
            if chat_id == -1001:
                return [TopicSummary(topic_id=42, title="Updates")]
            return []

    # Quarantined + dry_run=True -> succeeds with would_send preview, 0 live sends
    res = await mass_send_message(
        message_backend=msg_backend,
        topic_backend=_FakeTopicBackend(),  # type: ignore[arg-type]
        folder_backend=_FakeFolderBackend(),  # type: ignore[arg-type]
        store=store,
        request=MassSendRequest(
            folder_name="Ops",
            topic_name="Updates",
            text="hello team",
            operation_id="mass-dry-1",
            dry_run=True,
        ),
        rate_gate=gate,
        account_id="acc1",
    )
    assert res.dry_run is True
    assert res.sent == 0
    assert res.existed == 0
    assert res.skipped == 1
    assert res.failed == 0
    assert [it.status for it in res.items] == ["would_send", "skipped"]
    assert res.items[0].telegram_chat_id == -1001
    assert res.items[0].telegram_topic_id == 42
    assert res.items[0].telegram_message_id is None
    assert res.to_dict()["dry_run"] is True
    assert msg_backend.calls == []

    # Quarantined + dry_run=False -> fails immediately before touching backends
    with pytest.raises(AccountSafetyError) as exc_info:
        await mass_send_message(
            message_backend=msg_backend,
            topic_backend=_NeverMutateBackend(),  # type: ignore[arg-type]
            folder_backend=_NeverMutateBackend(),  # type: ignore[arg-type]
            store=store,
            request=MassSendRequest(
                folder_name="Ops",
                topic_name="Updates",
                text="hello team",
                dry_run=False,
            ),
            rate_gate=gate,
            account_id="acc1",
        )
    assert exc_info.value.code == "account_quarantined"


@pytest.mark.asyncio
async def test_http_post_messages_dry_run_allowed_while_quarantined_and_never_sends(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "http_msg.db"
    sent_calls: list[dict[str, Any]] = []

    class _RecordingMessageBackend:
        async def send_message(self, **kwargs: Any) -> int:
            sent_calls.append(kwargs)
            return 999

    class _FakeFolderBackend:
        async def list_folders(self) -> list[FolderSnapshot]:
            return [
                FolderSnapshot(
                    folder_id=1,
                    folder_name="Work",
                    chats=[FolderChat(chat_id=-1001, title="Chat One")],
                )
            ]

    class _FakeTopicBackend:
        async def list_topics(self, *, chat_id: int) -> list[TopicSummary]:
            return [TopicSummary(topic_id=10, title="General")]

    fake_client = SimpleNamespace(
        is_user_authorized=lambda: asyncio.sleep(0, result=True),
    )

    class _Mgr:
        is_connected = True

        async def get_client(self) -> Any:
            return fake_client

        def record_authorized(self, _ok: bool) -> None:
            return None

    app = create_app(
        cfg,
        session_manager=_Mgr(),  # type: ignore[arg-type]
        database_path=db_path,
        message_backend_factory=lambda _r: _RecordingMessageBackend(),
        folder_backend_factory=lambda _r: _FakeFolderBackend(),
        topic_backend_factory=lambda _r: _FakeTopicBackend(),
    )
    app.state.rate_gate_store.record_quarantine(
        "default", "account_frozen", time.time() + 600
    )

    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Quarantined + dry_run: true (targeted) -> 200 preview, no send
        r_dry = await client.post(
            "/telegram/messages",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "text": "preview msg",
                "operation_id": "http-dry-1",
                "dry_run": True,
            },
        )
        assert r_dry.status_code == 200, r_dry.text
        body_dry = r_dry.json()
        assert body_dry["dry_run"] is True
        assert body_dry["mode"] == "targeted"
        assert body_dry["operation_id"] is None
        assert body_dry["operation_status"] == "dry_run"
        assert body_dry["telegram_message_id"] is None
        assert sent_calls == []
        assert (
            app.state.operation_store.find_by_idempotency_key(
                "message_send:chat=-1001:topic=-:id=http-dry-1"
            )
            is None
        )

        # 2. Quarantined + dry_run: true (mass) -> 200 preview, no send
        r_mass_dry = await client.post(
            "/telegram/messages",
            headers=headers,
            json={
                "folder_name": "Work",
                "topic_name": "General",
                "text": "mass preview",
                "dry_run": True,
            },
        )
        assert r_mass_dry.status_code == 200, r_mass_dry.text
        mass_body = r_mass_dry.json()
        assert mass_body["dry_run"] is True
        assert mass_body["mode"] == "mass"
        assert mass_body["sent"] == 0
        assert mass_body["items"][0]["status"] == "would_send"
        assert sent_calls == []

        # 3. Quarantined + dry_run: false -> 503 account_quarantined
        r_live = await client.post(
            "/telegram/messages",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "text": "live blocked",
                "dry_run": False,
            },
        )
        assert r_live.status_code == 503, r_live.text
        assert r_live.json()["error"] == "account_quarantined"
        assert sent_calls == []

        # 4. Quarantined + omitted dry_run -> 503 account_quarantined
        r_default = await client.post(
            "/telegram/messages",
            headers=headers,
            json={"telegram_chat_id": -1001, "text": "live blocked default"},
        )
        assert r_default.status_code == 503, r_default.text
        assert r_default.json()["error"] == "account_quarantined"
        assert sent_calls == []

        # 5. Non-quarantined + dry_run: true -> 200 preview, MUST NOT SEND LIVE
        app.state.rate_gate_store.clear_quarantine("default")
        r_healthy_dry = await client.post(
            "/telegram/messages",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "text": "must not send",
                "operation_id": "http-dry-2",
                "dry_run": True,
            },
        )
        assert r_healthy_dry.status_code == 200, r_healthy_dry.text
        assert r_healthy_dry.json()["dry_run"] is True
        assert sent_calls == []


@pytest.mark.asyncio
async def test_http_post_messages_multiaccount_quarantine_dry_run_vs_live(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        "sales": {**raw["telegram"], "session_path": str(tmp_path / "sales.session")},
        "ops": {**raw["telegram"], "session_path": str(tmp_path / "ops.session")},
    }
    raw["default_account"] = "sales"
    cfg = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "multi_msg.db"

    sent_calls: list[dict[str, Any]] = []

    class _RecordingMessageBackend:
        async def send_message(self, **kwargs: Any) -> int:
            sent_calls.append(kwargs)
            return 888

    fake_client = SimpleNamespace(
        is_user_authorized=lambda: asyncio.sleep(0, result=True),
    )

    class _Mgr:
        is_connected = True

        async def get_client(self) -> Any:
            return fake_client

        def record_authorized(self, _ok: bool, **_kwargs: Any) -> None:
            return None

        async def ensure_identity_recorded(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    app = create_app(cfg, database_path=db_path)
    runtime = app.state.account_runtime
    runtime.registry._managers["sales"] = _Mgr()
    child = await runtime.get_app("sales", connect=False)
    child.state.message_backend_factory = lambda _r: _RecordingMessageBackend()
    runtime.registry.record_quarantine(
        "sales", "account_frozen", until_ts=time.time() + 600, database_path=db_path
    )

    headers = {
        "Authorization": f"Bearer {cfg.http.bearer_token}",
        "X-Telegram-Account": "sales",
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Multi-account quarantined + dry_run: true -> 200 preview
            r_dry = await client.post(
                "/telegram/messages",
                headers=headers,
                json={
                    "telegram_chat_id": -1001,
                    "text": "multi preview",
                    "dry_run": True,
                },
            )
            assert r_dry.status_code == 200, r_dry.text
            assert r_dry.json()["dry_run"] is True
            assert sent_calls == []

            # Multi-account quarantined + dry_run: false -> 503 account_quarantined
            r_live = await client.post(
                "/telegram/messages",
                headers=headers,
                json={
                    "telegram_chat_id": -1001,
                    "text": "multi live",
                    "dry_run": False,
                },
            )
            assert r_live.status_code == 503, r_live.text
            assert r_live.json()["error"] == "account_quarantined"
            assert sent_calls == []
    finally:
        await runtime.disconnect()


# ---------------------------------------------------------------------------
# 2. Sibling services quarantine parity: dry_run=True allowed, dry_run=False blocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sibling_services_dry_run_allowed_and_live_blocked_when_quarantined(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    gate = RateGateStore(tmp_path / "sibling_gate.db")
    gate.record_quarantine("acc1", "account_peer_flood", until_ts=time.time() + 3600)
    backend = _NeverMutateBackend()

    # bots: add_bot_to_chat & bind_bot_command
    res_bot_add = await add_bot_to_chat(
        -1001,
        "@helper_bot",
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        rate_gate=gate,
        account_id="acc1",
    )
    assert isinstance(res_bot_add, dict) and res_bot_add["dry_run"] is True
    with pytest.raises(AccountSafetyError) as e_ba:
        await add_bot_to_chat(
            -1001,
            "@helper_bot",
            backend=backend,  # type: ignore[arg-type]
            dry_run=False,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_ba.value.code == "account_quarantined"

    res_bot_bind = await bind_bot_command(
        -1001,
        "/start",
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        rate_gate=gate,
        account_id="acc1",
    )
    assert isinstance(res_bot_bind, dict) and res_bot_bind["dry_run"] is True
    with pytest.raises(AccountSafetyError) as e_bb:
        await bind_bot_command(
            -1001,
            "/start",
            backend=backend,  # type: ignore[arg-type]
            dry_run=False,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_bb.value.code == "account_quarantined"

    # invites: join_by_invite_link
    res_join = await join_by_invite_link(
        "https://t.me/+abcdefghij",
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        rate_gate=gate,
        account_id="acc1",
    )
    assert isinstance(res_join, dict) and res_join["dry_run"] is True
    with pytest.raises(AccountSafetyError) as e_join:
        await join_by_invite_link(
            "https://t.me/+abcdefghij",
            backend=backend,  # type: ignore[arg-type]
            dry_run=False,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_join.value.code == "account_quarantined"

    # topics: pin_topic, delete_topic, set_general_topic_hidden, edit_topic
    res_pin = await pin_topic(
        -1001,
        5,
        backend=backend,  # type: ignore[arg-type]
        pinned=True,
        dry_run=True,
        rate_gate=gate,
        account_id="acc1",
    )
    assert isinstance(res_pin, dict) and res_pin["dry_run"] is True
    with pytest.raises(AccountSafetyError) as e_pin:
        await pin_topic(
            -1001,
            5,
            backend=backend,  # type: ignore[arg-type]
            pinned=True,
            dry_run=False,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_pin.value.code == "account_quarantined"

    res_del = await delete_topic(
        -1001,
        5,
        force=True,
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        rate_gate=gate,
        account_id="acc1",
    )
    assert isinstance(res_del, dict) and res_del["dry_run"] is True
    with pytest.raises(AccountSafetyError) as e_del:
        await delete_topic(
            -1001,
            5,
            force=True,
            backend=backend,  # type: ignore[arg-type]
            dry_run=False,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_del.value.code == "account_quarantined"

    res_gen = await set_general_topic_hidden(
        -1001,
        backend=backend,  # type: ignore[arg-type]
        hidden=True,
        dry_run=True,
        rate_gate=gate,
        account_id="acc1",
    )
    assert isinstance(res_gen, dict) and res_gen["dry_run"] is True
    with pytest.raises(AccountSafetyError) as e_gen:
        await set_general_topic_hidden(
            -1001,
            backend=backend,  # type: ignore[arg-type]
            hidden=True,
            dry_run=False,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_gen.value.code == "account_quarantined"

    res_edit = await edit_topic(
        -1001,
        5,
        backend=backend,  # type: ignore[arg-type]
        title="New Title",
        dry_run=True,
        rate_gate=gate,
        account_id="acc1",
    )
    assert isinstance(res_edit, dict) and res_edit["dry_run"] is True
    with pytest.raises(AccountSafetyError) as e_edit:
        await edit_topic(
            -1001,
            5,
            backend=backend,  # type: ignore[arg-type]
            title="New Title",
            dry_run=False,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_edit.value.code == "account_quarantined"

    # groups: backfill_reserve_admins & backfill_reserve_bots
    class _ReadOnlyBackfillBackend(_NeverMutateBackend):
        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

        async def get_participant(self, *, chat_id: int, user: str) -> Any:
            return None

    bf_backend = _ReadOnlyBackfillBackend()
    res_bf_a = await backfill_reserve_admins(
        backend=bf_backend,  # type: ignore[arg-type]
        config=cfg.telegram,
        request=BackfillReserveAdminsRequest(
            chat_ids=(-1001,), reserve_admins=("@reserve1",), dry_run=True
        ),
        rate_gate=gate,
        account_id="acc1",
    )
    assert res_bf_a.dry_run is True
    assert bf_backend.calls == []
    with pytest.raises(AccountSafetyError) as e_bfa:
        await backfill_reserve_admins(
            backend=backend,  # type: ignore[arg-type]
            config=cfg.telegram,
            request=BackfillReserveAdminsRequest(
                chat_ids=(-1001,), reserve_admins=("@reserve1",), dry_run=False
            ),
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_bfa.value.code == "account_quarantined"

    res_bf_b = await backfill_reserve_bots(
        backend=bf_backend,  # type: ignore[arg-type]
        config=cfg.telegram,
        request=BackfillReserveBotsRequest(
            chat_ids=(-1001,), reserve_bots=("@bot1",), dry_run=True
        ),
        rate_gate=gate,
        account_id="acc1",
    )
    assert res_bf_b.dry_run is True
    assert bf_backend.calls == []
    with pytest.raises(AccountSafetyError) as e_bfb:
        await backfill_reserve_bots(
            backend=backend,  # type: ignore[arg-type]
            config=cfg.telegram,
            request=BackfillReserveBotsRequest(
                chat_ids=(-1001,), reserve_bots=("@bot1",), dry_run=False
            ),
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_bfb.value.code == "account_quarantined"

    # members: promote, demote, restrict, unban, set_member_rank
    for fn, kwargs in (
        (promote_member, {"backend": backend, "chat_id": -1001, "user": "@u1"}),
        (demote_member, {"backend": backend, "chat_id": -1001, "user": "@u1"}),
        (restrict_member, {"backend": backend, "chat_id": -1001, "user": "@u1"}),
        (unban_member, {"backend": backend, "chat_id": -1001, "user": "@u1"}),
        (
            set_member_rank,
            {"backend": backend, "chat_id": -1001, "user": "@u1", "rank": "lead"},
        ),
    ):
        dry_res = await fn(dry_run=True, rate_gate=gate, account_id="acc1", **kwargs)
        assert dry_res.dry_run is True
        with pytest.raises(AccountSafetyError) as e_mem:
            await fn(dry_run=False, rate_gate=gate, account_id="acc1", **kwargs)
        assert e_mem.value.code == "account_quarantined"

    assert backend.calls == []


# ---------------------------------------------------------------------------
# 3. Protected-account warning/error wording (no dangling prepositions)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_protected_account_warnings_and_errors_have_clean_wording() -> None:
    backend = _NeverMutateBackend()
    protected = {"@operatorzeroex"}

    # promote_member dry_run warning (previously ended in dangling "for")
    dry_promote = await promote_member(
        backend=backend,
        chat_id=-1001,
        user="@operatorzeroex",
        protected_users=protected,
        dry_run=True,
    )
    assert dry_promote.details["warnings"] == [
        "@operatorzeroex is a protected account; "
        "force=True is required to modify admin rights for this account"
    ]

    # set_member_rank dry_run warning (previously ended in dangling "on")
    dry_rank = await set_member_rank(
        backend=backend,
        chat_id=-1001,
        user="@operatorzeroex",
        rank="lead",
        protected_users=protected,
        dry_run=True,
    )
    assert dry_rank.details["warnings"] == [
        "@operatorzeroex is a protected account; "
        "force=True is required to set rank on this account"
    ]

    # demote_member, restrict_member, and remove callers stay natural English
    dry_demote = await demote_member(
        backend=backend,
        chat_id=-1001,
        user="@operatorzeroex",
        protected_users=protected,
        dry_run=True,
    )
    assert dry_demote.details["warnings"] == [
        "@operatorzeroex is a protected account; "
        "force=True is required to demote this account"
    ]

    dry_restrict = await restrict_member(
        backend=backend,
        chat_id=-1001,
        user="@operatorzeroex",
        protected_users=protected,
        dry_run=True,
    )
    assert dry_restrict.details["warnings"] == [
        "@operatorzeroex is a protected account; "
        "force=True is required to restrict this account"
    ]

    dry_remove = await check_protected_member(
        "@operatorzeroex",
        protected,
        force=False,
        action="remove",
        dry_run=True,
    )
    assert dry_remove == [
        "@operatorzeroex is a protected account; "
        "force=True is required to remove this account"
    ]

    # Live errors remain grammatical and natural
    with pytest.raises(
        ProtectedAccountError,
        match=r"^refusing to modify admin rights for protected account @operatorzeroex without force=True$",
    ):
        await promote_member(
            backend=backend,
            chat_id=-1001,
            user="@operatorzeroex",
            protected_users=protected,
            dry_run=False,
        )

    with pytest.raises(
        ProtectedAccountError,
        match=r"^refusing to set rank on protected account @operatorzeroex without force=True$",
    ):
        await set_member_rank(
            backend=backend,
            chat_id=-1001,
            user="@operatorzeroex",
            rank="lead",
            protected_users=protected,
            dry_run=False,
        )


@pytest.mark.asyncio
async def test_protected_account_unverified_messages_have_no_dangling_preposition() -> None:
    class _FailingTargetBackend:
        async def resolve_user_id(self, user: str) -> int | None:
            if user == "@target":
                return None
            return 12345

    class _FailingProtectedEntryBackend:
        async def resolve_user_id(self, user: str) -> int | None:
            if user == "@target":
                return 99999
            raise ConnectionError("network glitch")

    # Target unverified (dry_run=True and dry_run=False)
    w_target = await check_protected_member(
        "@target",
        {"@operatorzeroex"},
        force=False,
        action="modify admin rights for",
        dry_run=True,
        backend=_FailingTargetBackend(),
    )
    assert len(w_target) == 1
    assert "refusing to modify admin rights for this account without force=True" in w_target[0]
    assert "for without" not in w_target[0]

    with pytest.raises(
        ProtectedAccountError,
        match="refusing to set rank on this account without force=True",
    ):
        await check_protected_member(
            "@target",
            {"@operatorzeroex"},
            force=False,
            action="set rank on",
            dry_run=False,
            backend=_FailingTargetBackend(),
        )

    # Protected entry unverified (dry_run=True and dry_run=False)
    w_entry = await check_protected_member(
        "@target",
        {"@operatorzeroex"},
        force=False,
        action="set rank on",
        dry_run=True,
        backend=_FailingProtectedEntryBackend(),
    )
    assert len(w_entry) == 1
    assert "refusing to set rank on this account without force=True" in w_entry[0]
    assert "on without" not in w_entry[0]

    with pytest.raises(
        ProtectedAccountError,
        match="refusing to modify admin rights for this account without force=True",
    ):
        await check_protected_member(
            "@target",
            {"@operatorzeroex"},
            force=False,
            action="modify admin rights for",
            dry_run=False,
            backend=_FailingProtectedEntryBackend(),
        )

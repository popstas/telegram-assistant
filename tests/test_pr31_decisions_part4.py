"""Tests for PR #31 review decisions #6, #7, #8, #9, #10 plus #2/#4 hooks."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import FastMCP
from typer.testing import CliRunner

from telegram_assistant.access import Authorizer
from telegram_assistant.chats import (
    ChatInfo,
    leave_chat,
    migrate_chat_to_supergroup,
    transfer_chat_ownership,
)
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.cli import main as cli_main
from telegram_assistant.config.loader import load_config_from_text
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.mcp.tools import register_telegram_tools
from telegram_assistant.http_api.members import MemberRestrictBody
from telegram_assistant.invites import JoinByInviteResult, join_by_invite_link
from telegram_assistant.members import protected_user_set
from telegram_assistant.messages.pacing import PacedFloodWaitError, Pacer
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    PeerFloodAccountError,
)
from telegram_assistant.topics import (
    TopicCreateNeedsReview,
    TopicCreateRequest,
    create_topic,
    delete_topic,
)
from tests.test_dry_run_contract import assert_dry_run_envelope

EXPECTED_RESTRICT_FIELDS = (
    "restrict_send_messages",
    "restrict_send_media",
    "restrict_send_stickers",
    "restrict_send_gifs",
    "restrict_send_games",
    "restrict_send_inline",
    "restrict_embed_links",
    "restrict_send_polls",
    "restrict_change_info",
    "restrict_invite_users",
    "restrict_pin_messages",
    "restrict_manage_topics",
    "restrict_send_photos",
    "restrict_send_videos",
    "restrict_send_roundvideos",
    "restrict_send_audios",
    "restrict_send_voices",
    "restrict_send_docs",
    "restrict_send_plain",
    "restrict_edit_rank",
    "restrict_send_reactions",
    "restrict_manage_linked_peers",
)

OLD_RESTRICT_FIELDS = tuple(
    name.removeprefix("restrict_") for name in EXPECTED_RESTRICT_FIELDS
)


class _AttrProxy:
    def __init__(self, wrapped: Any, **overrides: Any) -> None:
        self._wrapped = wrapped
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._wrapped, name)


def _mcp_for_app(app: Any) -> FastMCP:
    mcp = FastMCP("test")
    register_telegram_tools(mcp, lambda: app.state)
    return mcp


def _auth(permissions: list[str]) -> Authorizer:
    return Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=permissions)])
    )


class _DummyMgr:
    async def disconnect(self) -> None:
        return None


class _FakeResolver:
    async def resolve(self, ref: str | int) -> ResolvedEntity:
        cid = int(ref) if str(ref).lstrip("-").isdigit() else -100500
        return ResolvedEntity(chat_id=cid, title=str(ref), kind="supergroup")


# ---------------------------------------------------------------------------
# Decision #6: transfer-ownership DELETE gate + migrate-to-supergroup force
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decision6_transfer_ownership_requires_delete_on_http_and_service(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    import yaml

    class _Backend:
        async def transfer_ownership(
            self, *, chat_id: int, user_ref: str | int, password: str
        ) -> dict[str, Any]:
            return {"user_id": 42, "username": "new_owner"}

    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["access"] = {
        "rules": [{"chat": -100500, "permissions": ["read", "write"]}]
    }
    cfg_write = load_config_from_text(yaml.safe_dump(raw))
    app = create_app(
        cfg_write,
        database_path=tmp_path / "d6.db",
        chat_manage_backend_factory=lambda _req: _Backend(),
        resolver_factory=lambda _req: _FakeResolver(),
    )
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg_write.http.bearer_token}"}

    r_forbidden = client.post(
        "/telegram/chats/transfer-ownership",
        json={
            "chat_id": -100500,
            "user": "@new_owner",
            "password": "pw",
            "force": True,
        },
        headers=hdr,
    )
    assert r_forbidden.status_code == 403

    # Service directly with DELETE grant succeeds
    res = await transfer_chat_ownership(
        -100500,
        "@new_owner",
        password="pw",
        force=True,
        backend=_Backend(),  # type: ignore[arg-type]
        authorizer=_auth(["delete"]),
    )
    assert not isinstance(res, dict)
    assert res.transferred is True


@pytest.mark.asyncio
async def test_decision6_migrate_dry_run_warnings_and_force_gate() -> None:
    class _MigrateBackend:
        def __init__(self) -> None:
            self.calls: list[int] = []

        async def migrate_to_supergroup(self, *, chat_id: int) -> int:
            self.calls.append(chat_id)
            return -100999888

    backend = _MigrateBackend()
    dry = await migrate_chat_to_supergroup(
        -4200,
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        authorizer=_auth(["write"]),
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(dry, command="chats.migrate_to_supergroup")
    joined_warnings = " ".join(dry["warnings"]).lower()
    assert "irreversible" in joined_warnings
    assert "chat_id" in joined_warnings
    assert "force=true" in joined_warnings
    assert backend.calls == []

    with pytest.raises(ValueError, match="force=True"):
        await migrate_chat_to_supergroup(
            -4200,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["write"]),
        )
    assert backend.calls == []


# ---------------------------------------------------------------------------
# Decision #7: chats leave creator check + force=True + transfer warning
# ---------------------------------------------------------------------------


def test_decision7_leave_chat_creator_checks_across_backend_shapes(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CreatorInspectAndFutureBackend:
        def __init__(self, *, is_creator: Any = True) -> None:
            self.is_creator = is_creator
            self.left_calls: list[int] = []
            self.future_calls: list[int] = []

        async def inspect_chat(self, *, chat_id: int, raw: bool = False) -> Any:
            if isinstance(self.is_creator, dict):
                return self.is_creator
            return ChatInfo(chat_id=chat_id, kind="supergroup", is_creator=bool(self.is_creator))

        async def get_future_creator_after_leave(
            self, *, chat_id: int
        ) -> dict[str, Any] | None:
            self.future_calls.append(chat_id)
            return {
                "user_id": 777001,
                "username": "reserve_admin",
                "first_name": "Reserve",
                "last_name": "Admin",
                "is_bot": False,
            }

        async def leave_chat(self, *, chat_id: int) -> None:
            self.left_calls.append(chat_id)

    creator_be = _CreatorInspectAndFutureBackend(is_creator=True)
    non_creator_be = _CreatorInspectAndFutureBackend(is_creator=False)

    class _StatusCreatorOnly:
        def __init__(self) -> None:
            self.left_calls: list[int] = []

        async def inspect_chat(self, *, chat_id: int) -> dict[str, Any]:
            return {"status": "creator"}

        async def leave_chat(self, *, chat_id: int) -> None:
            self.left_calls.append(chat_id)

    status_be = _StatusCreatorOnly()

    class _FutureOnlyBackend:
        def __init__(self) -> None:
            self.left_calls: list[int] = []

        async def get_future_creator_after_leave(
            self, *, chat_id: int
        ) -> dict[str, Any] | None:
            return {"user_id": 888, "username": "successor"}

        async def leave_chat(self, *, chat_id: int) -> None:
            self.left_calls.append(chat_id)

    fc_be = _FutureOnlyBackend()

    async def _run_service_checks() -> None:
        # 1) Creator via ChatInfo.is_creator + candidate
        dry = await leave_chat(
            -100500,
            backend=creator_be,  # type: ignore[arg-type]
            dry_run=True,
            authorizer=_auth(["write"]),
        )
        assert isinstance(dry, dict)
        warnings_text = " ".join(dry["warnings"])
        assert "@reserve_admin" in warnings_text
        assert "chats transfer-ownership" in warnings_text
        assert "force=True" in warnings_text
        assert creator_be.left_calls == []

        with pytest.raises(ValueError, match="chats transfer-ownership"):
            await leave_chat(
                -100500,
                backend=creator_be,  # type: ignore[arg-type]
                authorizer=_auth(["write"]),
            )
        assert creator_be.left_calls == []

        res = await leave_chat(
            -100500,
            force=True,
            backend=creator_be,  # type: ignore[arg-type]
            authorizer=_auth(["write"]),
        )
        assert not isinstance(res, dict)
        assert res.left is True
        assert creator_be.left_calls == [-100500]

        # 2) Creator via status == "creator" dict without get_future_creator_after_leave
        with pytest.raises(ValueError, match="force=True"):
            await leave_chat(-100500, backend=status_be)  # type: ignore[arg-type]
        await leave_chat(-100500, force=True, backend=status_be)  # type: ignore[arg-type]
        assert status_be.left_calls == [-100500]

        # 3) Non-creator does NOT require force=True and skips get_future_creator_after_leave
        res_non = await leave_chat(-100500, backend=non_creator_be)  # type: ignore[arg-type]
        assert not isinstance(res_non, dict)
        assert res_non.left is True
        assert non_creator_be.future_calls == []

        # 4) Future-creator-only fake without inspect_chat
        with pytest.raises(ValueError, match="@successor"):
            await leave_chat(-100500, backend=fc_be)  # type: ignore[arg-type]
        await leave_chat(-100500, force=True, backend=fc_be)  # type: ignore[arg-type]
        assert fc_be.left_calls == [-100500]

    asyncio.run(_run_service_checks())

    # 5) HTTP, MCP, and CLI wire force=True
    cfg = load_config_from_text(minimal_config_yaml)
    app = create_app(
        cfg,
        database_path=tmp_path / "leave.db",
        chat_manage_backend_factory=lambda _req: creator_be,
    )
    http_client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    r_400 = http_client.post(
        "/telegram/chats/leave", json={"chat_id": -100500}, headers=hdr
    )
    assert r_400.status_code == 400
    assert "chats transfer-ownership" in r_400.json()["detail"]

    r_200 = http_client.post(
        "/telegram/chats/leave",
        json={"chat_id": -100500, "force": True},
        headers=hdr,
    )
    assert r_200.status_code == 200
    assert r_200.json()["left"] is True

    fastmcp = _mcp_for_app(app)

    async def _run_mcp() -> None:
        with pytest.raises(Exception, match="force=True"):
            await fastmcp.call_tool("telegram_chats_leave", {"chat_id": -100500})
        await fastmcp.call_tool(
            "telegram_chats_leave", {"chat_id": -100500, "force": True}
        )

    asyncio.run(_run_mcp())

    async def _open_chats() -> tuple[Any, Any, Any]:
        return creator_be, None, _FakeResolver()

    monkeypatch.setattr(
        cli_main,
        "_build_chat_manage_backends",
        lambda _p: (cfg, _DummyMgr(), _open_chats),
    )
    runner = CliRunner()
    assert (
        runner.invoke(
            cli_main.app, ["chats", "leave", "--chat-id", "-100500"]
        ).exit_code
        == 2
    )
    res_cli = runner.invoke(
        cli_main.app, ["chats", "leave", "--chat-id", "-100500", "--force"]
    )
    assert res_cli.exit_code == 0, res_cli.output
    assert json.loads(res_cli.output)["left"] is True

    # 6) TelethonChatManageBackend exposes inspect_chat
    assert hasattr(TelethonChatManageBackend, "inspect_chat")


# ---------------------------------------------------------------------------
# Decision #8: invites join MCP admin scope + HTTP opt-in + pacer/quarantine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decision8_invites_join_quarantine_pacer_http_optin_and_mcp_scope(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = RateGateStore(tmp_path / "gate.db")

    class _FakeInviteJoinBackend:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.raise_err: Exception | None = None

        async def join_by_invite_link(self, *, invite_hash: str) -> JoinByInviteResult:
            self.calls.append(invite_hash)
            if self.raise_err is not None:
                raise self.raise_err
            return JoinByInviteResult(status="joined", chat_id=-1001, title="Joined")

    be = _FakeInviteJoinBackend()

    # 1) Active quarantine blocks before touching backend
    gate.record_quarantine("acct1", "account_peer_flood", time.time() + 3600)
    with pytest.raises(AccountSafetyError) as exc_info:
        await join_by_invite_link(
            "https://t.me/+AbCdEf123",
            backend=be,  # type: ignore[arg-type]
            rate_gate=gate,
            account_id="acct1",
        )
    assert exc_info.value.code == "account_quarantined"
    assert be.calls == []
    gate.clear_quarantine("acct1")

    # 2) PeerFloodAccountError during join records quarantine in rate_gate
    be.raise_err = PeerFloodAccountError(
        "PEER_FLOOD", account_id="acct1", quarantine_seconds=1200
    )
    with pytest.raises(PeerFloodAccountError):
        await join_by_invite_link(
            "https://t.me/+AbCdEf123",
            backend=be,  # type: ignore[arg-type]
            rate_gate=gate,
            account_id="acct1",
        )
    assert gate.get_quarantine("acct1") is not None
    gate.clear_quarantine("acct1")
    be.raise_err = None

    # 3) Pacer wraps backend.join_by_invite_link
    pacer_keys: list[str] = []

    async def _recording_run(self: Pacer, key: str, op: Any) -> Any:
        pacer_keys.append(key)
        return await op()

    monkeypatch.setattr(Pacer, "run", _recording_run)
    pacer = Pacer(gate, min_interval_seconds=1.0)
    joined = await join_by_invite_link(
        "https://t.me/+AbCdEf123",
        backend=be,  # type: ignore[arg-type]
        pacer=pacer,
        rate_gate=gate,
        account_id="acct1",
    )
    assert not isinstance(joined, dict)
    assert joined.status == "joined"
    assert pacer_keys == ["invites_join:acct1"]

    # 4) HTTP POST /telegram/invites/join: 403 by default, 200 when allow_remote_invite_join=True,
    #    and enforces quarantine + pacer
    cfg = load_config_from_text(minimal_config_yaml)
    app = create_app(
        cfg,
        database_path=tmp_path / "inv_http.db",
        invite_backend_factory=lambda _req: be,
    )
    http_client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    r_disabled = http_client.post(
        "/telegram/invites/join",
        json={"link_or_hash": "https://t.me/+AbCdEf123"},
        headers=hdr,
    )
    assert r_disabled.status_code == 403
    assert "allow_remote_invite_join" in r_disabled.json()["detail"]

    orig_cfg = app.state.config
    app.state.config = _AttrProxy(
        orig_cfg,
        account_id="acct_http",
        telegram=_AttrProxy(
            orig_cfg.telegram,
            allow_remote_invite_join=True,
            invite_min_interval_seconds=1.5,
            invite_daily_limit=10,
            pacing_jitter_ratio=0.0,
        ),
    )
    pacer_keys.clear()
    r_ok = http_client.post(
        "/telegram/invites/join",
        json={"link_or_hash": "https://t.me/+AbCdEf123"},
        headers=hdr,
    )
    assert r_ok.status_code == 200, r_ok.text
    assert pacer_keys == ["invites_join:acct_http"]

    # Quarantine blocks HTTP /invites/join with 503
    app.state.rate_gate_store.record_quarantine(
        "acct_http", "account_quarantined", time.time() + 600
    )
    r_q = http_client.post(
        "/telegram/invites/join",
        json={"link_or_hash": "https://t.me/+AbCdEf123"},
        headers=hdr,
    )
    assert r_q.status_code == 503
    app.state.rate_gate_store.clear_quarantine("acct_http")

    # 5) MCP telegram_invites_join requires telegram:admin scope and enforces pacer + quarantine
    fastmcp = _mcp_for_app(app)

    non_admin = AuthenticatedUser(
        AccessToken(token="t", client_id="c", scopes=["telegram:read", "telegram:write"])
    )
    admin = AuthenticatedUser(
        AccessToken(token="t", client_id="c", scopes=["telegram:admin"])
    )

    tok = auth_context_var.set(non_admin)
    try:
        with pytest.raises(Exception, match="insufficient_scope"):
            await fastmcp.call_tool(
                "telegram_invites_join", {"link_or_hash": "https://t.me/+AbCdEf123"}
            )
    finally:
        auth_context_var.reset(tok)

    pacer_keys.clear()
    tok = auth_context_var.set(admin)
    try:
        await fastmcp.call_tool(
            "telegram_invites_join", {"link_or_hash": "https://t.me/+AbCdEf123"}
        )
        assert pacer_keys == ["invites_join:acct_http"]
    finally:
        auth_context_var.reset(tok)


# ---------------------------------------------------------------------------
# Decision #9 (topics delete force=True) + Decision #2 (create_topic FloodWait)
# ---------------------------------------------------------------------------


def test_decision9_topics_delete_force_and_decision2_create_topic_flood_wait(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _TopicBackend:
        def __init__(self) -> None:
            self.deleted: list[tuple[int, int]] = []
            self.created: list[str] = []
            self.raise_on_create: Exception | None = None
            self.raise_on_send: Exception | None = None

        async def delete_topic(self, *, chat_id: int, topic_id: int) -> None:
            self.deleted.append((chat_id, topic_id))

        async def create_topic(self, *, chat_id: int, name: str) -> int:
            if self.raise_on_create is not None:
                raise self.raise_on_create
            self.created.append(name)
            return 101

        async def send_message(
            self, *, chat_id: int, text: str, topic_id: int | None = None
        ) -> int:
            if self.raise_on_send is not None:
                raise self.raise_on_send
            return 202

    be = _TopicBackend()
    store = OperationStore(tmp_path / "topics.db")

    async def _run_delete_checks() -> None:
        dry = await delete_topic(-1001, 10, backend=be, dry_run=True)  # type: ignore[arg-type]
        assert isinstance(dry, dict)
        assert any("permanently erases all topic history" in w for w in dry["warnings"])
        assert any("force=true" in w.lower() for w in dry["warnings"])

        with pytest.raises(
            ValueError,
            match="delete_topic permanently erases all topic history; pass force=True to proceed",
        ):
            await delete_topic(-1001, 10, backend=be)  # type: ignore[arg-type]
        assert be.deleted == []

    asyncio.run(_run_delete_checks())

    cfg = load_config_from_text(minimal_config_yaml)
    app = create_app(
        cfg,
        database_path=tmp_path / "topics.db",
        operation_store=store,
        topic_backend_factory=lambda _req: be,
    )
    http_client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    assert (
        http_client.delete("/telegram/topics/10?chat_id=-1001", headers=hdr).status_code
        == 400
    )
    r_q = http_client.delete(
        "/telegram/topics/10?chat_id=-1001&force=true", headers=hdr
    )
    assert r_q.status_code == 200
    assert r_q.json()["deleted"] is True

    fastmcp = _mcp_for_app(app)

    async def _run_mcp_delete() -> None:
        with pytest.raises(Exception, match="force=True"):
            await fastmcp.call_tool(
                "telegram_topics_delete", {"chat_id": -1001, "topic_id": 10}
            )
        await fastmcp.call_tool(
            "telegram_topics_delete", {"chat_id": -1001, "topic_id": 10, "force": True}
        )

    asyncio.run(_run_mcp_delete())

    async def _open_topics() -> tuple[Any, Any]:
        return be, None

    monkeypatch.setattr(
        cli_main,
        "_build_topic_backends",
        lambda _p: (cfg, _DummyMgr(), store, _open_topics),
    )
    runner = CliRunner()
    assert (
        runner.invoke(
            cli_main.app,
            ["topics", "delete", "--chat-id", "-1001", "--topic-id", "10"],
        ).exit_code
        == 2
    )
    res_cli = runner.invoke(
        cli_main.app,
        ["topics", "delete", "--chat-id", "-1001", "--topic-id", "10", "--force"],
    )
    assert res_cli.exit_code == 0, res_cli.output
    assert json.loads(res_cli.output)["deleted"] is True

    # Decision #2: pre-side-effect PacedFloodWaitError (e.g. during entity resolution)
    # leaves no operation row & returns HTTP 429 + Retry-After, so retry succeeds.
    class _FloodResolver:
        def __init__(self, exc: Exception | None = None) -> None:
            self.exc = exc

        async def resolve(self, ref: Any) -> Any:
            if self.exc is not None:
                raise self.exc
            return SimpleNamespace(chat_id=-1001)

    flood_resolver = _FloodResolver(
        PacedFloodWaitError(
            18.0, retry_after_seconds=22.0, retry_at=time.time() + 22.0, attempts=0
        )
    )
    app.state.resolver_factory = lambda _r: flood_resolver
    r_429 = http_client.post(
        "/telegram/topics",
        json={"entity": "@client_chat", "topic_name": "Retryable", "external_ref": "ext-2"},
        headers=hdr,
    )
    assert r_429.status_code == 429
    assert r_429.headers["Retry-After"] == "22"
    assert r_429.json()["detail"]["error"] == "flood_wait"
    assert store.find_by_idempotency_key("topic_create:external_ref=ext-2") is None

    # No operation row was left behind, so retrying with same external_ref succeeds!
    flood_resolver.exc = None
    r_ok = http_client.post(
        "/telegram/topics",
        json={"entity": "@client_chat", "topic_name": "Retryable", "external_ref": "ext-2"},
        headers=hdr,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["telegram_topic_id"] == 101

    # PacedFloodWaitError on create_topic itself deletes op & re-raises so caller gets 429
    be.raise_on_create = PacedFloodWaitError(
        9.0, retry_after_seconds=14.0, retry_at=time.time() + 14.0, attempts=0
    )

    async def _run_pre_create_fw() -> None:
        with pytest.raises(PacedFloodWaitError):
            await create_topic(
                backend=be,  # type: ignore[arg-type]
                store=store,
                request=TopicCreateRequest(
                    telegram_chat_id=-1001, topic_name="PreCreate", external_ref="ext-3"
                ),
            )

    asyncio.run(_run_pre_create_fw())
    assert store.find_by_idempotency_key("topic_create:external_ref=ext-3") is None

    # Whereas any FloodWaitError (even attempts==0) AFTER create_topic succeeds marks needs_review
    be.raise_on_create = None
    be.raise_on_send = PacedFloodWaitError(
        9.0, retry_after_seconds=14.0, retry_at=time.time() + 14.0, attempts=0
    )

    async def _run_needs_review() -> None:
        with pytest.raises(TopicCreateNeedsReview):
            await create_topic(
                backend=be,  # type: ignore[arg-type]
                store=store,
                request=TopicCreateRequest(
                    telegram_chat_id=-1001, topic_name="AfterCreate", external_ref="ext-4"
                ),
            )

    asyncio.run(_run_needs_review())
    op_after = store.find_by_idempotency_key("topic_create:external_ref=ext-4")
    assert op_after is not None
    assert op_after.status.value == "needs_review"


# ---------------------------------------------------------------------------
# Decision #10 (restrict_* flags) + Decision #4 hook (extra_protected_accounts)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decision10_restrict_fields_and_decision4_extra_protected(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    recorded_restrict: list[dict[str, Any]] = []

    class _FakeMemberBackend:
        async def promote_admin(self, **kwargs: Any) -> None:
            return None

        async def demote_admin(self, **kwargs: Any) -> None:
            return None

        async def restrict_member(self, **kwargs: Any) -> None:
            recorded_restrict.append(kwargs)

        async def unban_member(self, **kwargs: Any) -> None:
            return None

        async def set_member_rank(self, **kwargs: Any) -> None:
            return None

        async def remove_member(self, **kwargs: Any) -> None:
            return None

    cfg = load_config_from_text(minimal_config_yaml)
    app = create_app(
        cfg,
        database_path=tmp_path / "d10.db",
        member_backend_factory=lambda _req: _FakeMemberBackend(),
    )

    # All 22 restrict_* fields present and old unprefixed names absent on HTTP & MCP
    assert set(EXPECTED_RESTRICT_FIELDS) <= set(MemberRestrictBody.model_fields)
    for old_name in OLD_RESTRICT_FIELDS:
        assert old_name not in MemberRestrictBody.model_fields

    fastmcp = _mcp_for_app(app)
    tools = {t.name: t for t in await fastmcp.list_tools()}
    mcp_props = tools["telegram_members_restrict"].inputSchema["properties"]
    assert set(EXPECTED_RESTRICT_FIELDS) <= set(mcp_props)
    for old_name in OLD_RESTRICT_FIELDS:
        assert old_name not in mcp_props

    http_client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    r = http_client.post(
        "/telegram/members/restrict",
        json={
            "chat_id": -1001,
            "user": "@member_one",
            "restrict_send_messages": False,
            "restrict_embed_links": False,
            "restrict_send_reactions": True,
        },
        headers=hdr,
    )
    assert r.status_code == 200
    assert recorded_restrict[-1]["send_messages"] is False
    assert recorded_restrict[-1]["embed_links"] is False
    assert recorded_restrict[-1]["send_reactions"] is True

    await fastmcp.call_tool(
        "telegram_members_restrict",
        {
            "chat_id": -1001,
            "user": "@member_one",
            "restrict_send_polls": False,
            "restrict_edit_rank": True,
        },
    )
    assert recorded_restrict[-1]["send_polls"] is False
    assert recorded_restrict[-1]["edit_rank"] is True

    # Decision #4 hook: protected_user_set(..., extra_protected=...) + app.state.extra_protected_accounts
    prot = protected_user_set(
        config=cfg.telegram, extra_protected=["@ExtraBot", "999111"]
    )
    assert "@extrabot" in prot
    assert "999111" in prot

    app.state.extra_protected_accounts = {"@runtime_protected"}

    for endpoint, payload in (
        (
            "/telegram/groups/-1001/members/bulk-remove",
            {"items": [{"user": "@Runtime_Protected"}]},
        ),
        (
            "/telegram/members/demote",
            {"chat_id": -1001, "user": "@Runtime_Protected"},
        ),
        (
            "/telegram/members/restrict",
            {"chat_id": -1001, "user": "@Runtime_Protected"},
        ),
        (
            "/telegram/members/set-rank",
            {"chat_id": -1001, "user": "@Runtime_Protected", "rank": "vip"},
        ),
    ):
        resp = http_client.post(endpoint, json=payload, headers=hdr)
        assert resp.status_code == 409, f"{endpoint} returned {resp.status_code}: {resp.text}"
        assert resp.json()["detail"]["error"] == "protected_accounts"

    for tool_name, args in (
        (
            "telegram_members_remove",
            {"chat_id": -1001, "items": [{"user": "@Runtime_Protected"}]},
        ),
        (
            "telegram_members_demote",
            {"chat_id": -1001, "user": "@Runtime_Protected"},
        ),
        (
            "telegram_members_restrict",
            {"chat_id": -1001, "user": "@Runtime_Protected"},
        ),
        (
            "telegram_members_set_rank",
            {"chat_id": -1001, "user": "@Runtime_Protected", "rank": "vip"},
        ),
    ):
        with pytest.raises(Exception, match="protected_accounts"):
            await fastmcp.call_tool(tool_name, args)

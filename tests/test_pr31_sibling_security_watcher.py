"""Regression tests for PR #31 sibling audit fixes (security, MCP parity, watcher)."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from telegram_assistant.access import AccessLevel, Authorizer
from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import AccessConfig, WatcherWebhookConfig
from telegram_assistant.contacts import ContactInfo
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.mcp import configure_mcp_tools
from telegram_assistant.http_api.mcp.watcher_tools import register_watcher_mcp_tools
from telegram_assistant.invites import InvitePreview
from telegram_assistant.persistence.folder_cache import FolderMembershipCache
from telegram_assistant.stories import TelethonStoriesBackend
from telegram_assistant.telegram_client.accounts import AccountRegistry
from telegram_assistant.telegram_client.errors import PeerFloodAccountError
from telegram_assistant.telegram_client.session import SessionLockError
from telegram_assistant.watcher import (
    WatcherStore,
    WatcherSupervisor,
    access_fingerprint,
    read_authorized_events,
)

_AUTH_HDR = {"Authorization": "Bearer test-token-123456"}
_B64_JPG = base64.b64encode(b"\xff\xd8\xff\xe0avatar").decode("ascii")


def _make_config(
    tmp_path: Path,
    *,
    access: dict[str, Any] | None = None,
    user_id: int | None = None,
    allow_remote_invite_join: bool = False,
    reserve_admins: list[str] | None = None,
    accounts: dict[str, dict[str, Any]] | None = None,
    roles: dict[str, list[str]] | None = None,
    include_mcp: bool = True,
) -> Any:
    tg: dict[str, Any] = {
        "api_id": 12345,
        "api_hash": "test-api-hash",
        "session_path": (tmp_path / "test.session").as_posix(),
        "default_chat_folder": {"folder_name": "Clients"},
        "allow_remote_invite_join": allow_remote_invite_join,
    }
    if access is not None:
        tg["access"] = access
    if user_id is not None:
        tg["user_id"] = user_id
    if reserve_admins is not None:
        tg["reserve_admins"] = reserve_admins
    raw: dict[str, Any] = {
        "telegram": tg,
        "http": {
            "host": "127.0.0.1",
            "port": 8000,
            "bearer_token": "test-token-123456",
        },
    }
    if accounts is not None:
        raw["accounts"] = {
            name: {
                "default_chat_folder": {"folder_name": "Clients"},
                **acc_cfg,
            }
            for name, acc_cfg in accounts.items()
        }
    if roles is not None:
        raw["roles"] = roles
    if include_mcp:
        raw["mcp"] = {
            "enabled": True,
            "server_url": "https://mcp.example.test/mcp",
            "issuer_url": "https://mcp.example.test",
            "google_client_id": "cid",
            "google_client_secret": "csec",
            "allowed_emails": ["owner@example.test"],
            "allowed_redirect_hosts": ["client.example"],
            "signing_secret": "local-token-signing-secret-with-32-chars",
        }
    return load_config_from_text(yaml.safe_dump(raw))


class _FakeResolver:
    def __init__(self, mapping: dict[str, int] | None = None) -> None:
        self._mapping = mapping or {}

    @staticmethod
    def _bare(raw_id: int) -> int:
        text = str(raw_id)
        if text.startswith("-100") and text[4:].isdigit():
            return int(text[4:])
        return abs(raw_id)

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        key = str(ref).strip()
        if key in self._mapping:
            cid = self._mapping[key]
            return ResolvedEntity(chat_id=self._bare(cid), title=key, kind="user" if cid > 0 else "channel")
        cid = int(key)
        return ResolvedEntity(chat_id=self._bare(cid), title=key, kind="user" if cid > 0 else "channel")


class _FakeProfileClient:
    def __init__(self, *, user_id: int = 555001, fail_get_me: bool = False) -> None:
        self.user_id = user_id
        self.fail_get_me = fail_get_me
        self.get_me_calls = 0
        self.rpc_calls: list[Any] = []
        self.user = SimpleNamespace(
            id=user_id,
            username="tester",
            first_name="Test",
            last_name="User",
            phone=None,
            premium=False,
        )

    async def is_user_authorized(self) -> bool:
        return True

    async def get_me(self) -> Any:
        self.get_me_calls += 1
        if self.fail_get_me:
            raise RuntimeError("get_me should not be called")
        return self.user

    async def get_input_entity(self, peer: Any) -> Any:
        return peer

    async def upload_file(self, path: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(id=1)

    async def __call__(self, req: Any) -> Any:
        self.rpc_calls.append(req)
        name = type(req).__name__
        if name == "CheckUsernameRequest":
            return True
        if name == "GetFullUserRequest":
            return SimpleNamespace(full_user=SimpleNamespace(about="bio"))
        if name == "GetUserPhotosRequest":
            return SimpleNamespace(photos=[SimpleNamespace(id=1, access_hash=2, file_reference=b"")])
        if name == "GetPeerStoriesRequest":
            return SimpleNamespace(stories=SimpleNamespace(stories=[]))
        if name == "DeleteStoriesRequest":
            return list(getattr(req, "id", [1]))
        if name == "UploadProfilePhotoRequest":
            return SimpleNamespace(photo=SimpleNamespace(id=777))
        if name == "DeletePhotosRequest":
            return [1]
        return SimpleNamespace(updates=[SimpleNamespace(story=SimpleNamespace(id=88))])


class _FakeManager:
    def __init__(self, client: Any = None, *, raise_on_get_client: Exception | None = None) -> None:
        self._client = client
        self._raise = raise_on_get_client

    async def get_client(self, **kwargs: Any) -> Any:
        if self._raise is not None:
            raise self._raise
        return self._client


class _FakeContactsBackend:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def list_contacts(self) -> list[ContactInfo]:
        self.calls.append("list")
        return [ContactInfo(user_id=101, username="alice", first_name="Alice", last_name="")]

    async def add_contact(self, user_ref: str | int, **kwargs: Any) -> ContactInfo:
        self.calls.append("add")
        return ContactInfo(user_id=202, username="bob", first_name="Bob", last_name="")

    async def delete_contacts(self, user_refs: list[str | int]) -> list[ContactInfo]:
        self.calls.append("delete")
        return [ContactInfo(user_id=202, username="bob", first_name="Bob", last_name="")]


class _FakeInviteBackend:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def check_invite_link(self, invite_hash: str) -> InvitePreview:
        self.calls.append("check")
        return InvitePreview(
            invite_hash=invite_hash,
            already_member=False,
            title="Secret Chat",
            chat_id=None,
            participants_count=5,
            request_needed=False,
            is_channel=False,
            is_broadcast=False,
        )

    async def join_by_invite_link(self, invite_hash: str) -> dict[str, Any]:
        self.calls.append("join")
        return {"status": "joined", "invite_hash": invite_hash}


# ---------------------------------------------------------------------------
# 1. #31 MED #6: _resolve_self_user_id reads shared "default" DB for non-default accounts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_self_user_id_uses_shared_db_for_non_default_account(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "multi_identities.db"
    acc1_cfg = {
        "api_id": 12345,
        "api_hash": "hash",
        "session_path": (tmp_path / "acc1.session").as_posix(),
    }
    acc2_cfg = {
        "api_id": 12345,
        "api_hash": "hash",
        "session_path": (tmp_path / "acc2.session").as_posix(),
        "access": {
            "rules": [{"chat": 777002, "permissions": ["read", "write", "delete"]}]
        },
    }
    cfg = _make_config(
        tmp_path,
        accounts={"acc1": acc1_cfg, "acc2": acc2_cfg},
    )
    registry = AccountRegistry(cfg, database_path=db_path)
    registry.record_account_identity("acc2", user_id=777002, username="acc2_user")

    # Build an account-scoped config/app for acc2 whose rate_gate_store is account-scoped
    # (does NOT contain the shared account_identities table rows) and client.get_me fails.
    _, eff_acc2 = registry.resolve("acc2")
    client = _FakeProfileClient(user_id=777002, fail_get_me=True)
    app = create_app(
        eff_acc2,
        database_path=db_path,
        session_manager=_FakeManager(client),  # type: ignore[arg-type]
        resolver_factory=lambda _r: _FakeResolver({"777002": 777002}),
        _account_child=True,
    )
    app.state.stories_backend = TelethonStoriesBackend(client)
    # Confirm account-scoped rate_gate_store indeed lacks the shared row
    assert app.state.rate_gate_store.list_account_identities() == []

    # HTTP GET /telegram/stories resolves 777002 from shared DB without calling get_me()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        r = await http.get("/telegram/stories", headers=_AUTH_HDR)
        assert r.status_code == 200, r.text
    assert client.get_me_calls == 0

    # MCP telegram_stories_send targeting explicit self UID 777002 must detect self via shared DB
    # and require telegram:admin scope without calling get_me().
    class _FakeAccRuntime:
        def __init__(self) -> None:
            self.registry = registry
            self.database_path = db_path

        async def get_state(self, acc: str, **kwargs: Any) -> Any:
            assert acc == "acc2"
            return app.state

    app.state.account_runtime = _FakeAccRuntime()
    server = FastMCP("stories-shared-db")
    configure_mcp_tools(server, lambda: app.state, [])
    send_tool = server._tool_manager.get_tool("telegram_stories_send")
    assert send_tool is not None
    non_admin = auth_context_var.set(
        AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=["telegram:write"]))
    )
    try:
        with pytest.raises(ToolError, match="insufficient_scope"):
            await send_tool.run(
                {
                    "file_base64": _B64_JPG,
                    "filename": "s.jpg",
                    "telegram_chat_id": 777002,
                    "account_id": "acc2",
                }
            )
    finally:
        auth_context_var.reset(non_admin)
    assert client.get_me_calls == 0


# ---------------------------------------------------------------------------
# 2. #32 HIGH #1, #2 + MED #6: Account-level Authorizer & scope parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_profile_contacts_invites_authorizer_and_mcp_scope_parity(
    tmp_path: Path,
) -> None:
    profile_client = _FakeProfileClient(user_id=555001)
    contacts_backend = _FakeContactsBackend()
    invite_backend = _FakeInviteBackend()
    cfg_deny = _make_config(
        tmp_path,
        access={"rules": []},
        allow_remote_invite_join=True,
    )
    app_deny = create_app(
        cfg_deny,
        database_path=tmp_path / "deny.db",
        session_manager=_FakeManager(profile_client),  # type: ignore[arg-type]
        contacts_backend_factory=lambda _r: contacts_backend,
        invite_backend_factory=lambda _r: invite_backend,
    )

    # HTTP under access: {rules: []} -> all account-level endpoints return 403
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_deny), base_url="http://test"
    ) as http:
        assert (await http.get("/telegram/profile", headers=_AUTH_HDR)).status_code == 403
        assert (
            await http.post(
                "/telegram/profile/username", json={"username": "newname"}, headers=_AUTH_HDR
            )
        ).status_code == 403
        assert (
            await http.post(
                "/telegram/profile/update", json={"first_name": "New"}, headers=_AUTH_HDR
            )
        ).status_code == 403
        assert (
            await http.post(
                "/telegram/profile/photo",
                json={"file_base64": _B64_JPG, "filename": "a.jpg"},
                headers=_AUTH_HDR,
            )
        ).status_code == 403
        assert (await http.delete("/telegram/profile/photo", headers=_AUTH_HDR)).status_code == 403
        assert (await http.get("/telegram/contacts", headers=_AUTH_HDR)).status_code == 403
        assert (
            await http.post(
                "/telegram/contacts/add", json={"user_ref": "@bob"}, headers=_AUTH_HDR
            )
        ).status_code == 403
        assert (
            await http.post(
                "/telegram/contacts/delete", json={"user_refs": ["@bob"]}, headers=_AUTH_HDR
            )
        ).status_code == 403
        assert (
            await http.post(
                "/telegram/invites/check",
                json={"link_or_hash": "https://t.me/+Secret123"},
                headers=_AUTH_HDR,
            )
        ).status_code == 403
        assert (
            await http.post(
                "/telegram/invites/join",
                json={"link_or_hash": "https://t.me/+Secret123"},
                headers=_AUTH_HDR,
            )
        ).status_code == 403

    assert profile_client.rpc_calls == []
    assert contacts_backend.calls == []
    assert invite_backend.calls == []

    # MCP under access: {rules: []} -> denied even with telegram:admin scope!
    server = FastMCP("deny-mcp")
    configure_mcp_tools(server, lambda: app_deny.state, [])

    async def _call(name: str, args: dict[str, Any] | None = None) -> Any:
        tool = server._tool_manager.get_tool(name)
        assert tool is not None
        return await tool.run(args or {})

    admin_tok = auth_context_var.set(
        AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=["telegram:admin"]))
    )
    try:
        for tool_name, args in (
            ("telegram_profile_get", {}),
            ("telegram_profile_set_username", {"username": "newname"}),
            ("telegram_profile_update", {"first_name": "New"}),
            ("telegram_profile_set_photo", {"file_base64": _B64_JPG}),
            ("telegram_profile_delete_photo", {}),
            ("telegram_contacts_list", {}),
            ("telegram_contacts_add", {"user_ref": "@bob"}),
            ("telegram_contacts_delete", {"user_refs": ["@bob"]}),
            ("telegram_invites_check", {"link_or_hash": "https://t.me/+Secret123"}),
            ("telegram_invites_join", {"link_or_hash": "https://t.me/+Secret123"}),
        ):
            with pytest.raises(ToolError, match="access_denied"):
                await _call(tool_name, args)
    finally:
        auth_context_var.reset(admin_tok)

    # Read-only wildcard allows GET/check/list, blocks mutations
    cfg_ro = _make_config(
        tmp_path,
        access={"rules": [{"all": True, "permissions": ["read"]}]},
        allow_remote_invite_join=True,
    )
    app_ro = create_app(
        cfg_ro,
        database_path=tmp_path / "ro.db",
        session_manager=_FakeManager(profile_client),  # type: ignore[arg-type]
        contacts_backend_factory=lambda _r: contacts_backend,
        invite_backend_factory=lambda _r: invite_backend,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_ro), base_url="http://test"
    ) as http:
        assert (await http.get("/telegram/profile", headers=_AUTH_HDR)).status_code == 200
        assert (await http.get("/telegram/contacts", headers=_AUTH_HDR)).status_code == 200
        assert (
            await http.post(
                "/telegram/invites/check",
                json={"link_or_hash": "https://t.me/+Secret123"},
                headers=_AUTH_HDR,
            )
        ).status_code == 200
        assert (
            await http.post(
                "/telegram/profile/update", json={"first_name": "New"}, headers=_AUTH_HDR
            )
        ).status_code == 403
        assert (
            await http.post(
                "/telegram/contacts/add", json={"user_ref": "@bob"}, headers=_AUTH_HDR
            )
        ).status_code == 403
        assert (
            await http.post(
                "/telegram/invites/join",
                json={"link_or_hash": "https://t.me/+Secret123"},
                headers=_AUTH_HDR,
            )
        ).status_code == 403

    # MCP telegram_invites_join enforces telegram.allow_remote_invite_join even with allow-all + admin
    cfg_all = _make_config(tmp_path, access=None, allow_remote_invite_join=False)
    app_all = create_app(
        cfg_all,
        database_path=tmp_path / "all.db",
        invite_backend_factory=lambda _r: invite_backend,
    )
    server_all = FastMCP("all-mcp")
    configure_mcp_tools(server_all, lambda: app_all.state, [])
    join_tool = server_all._tool_manager.get_tool("telegram_invites_join")
    assert join_tool is not None
    admin_tok = auth_context_var.set(
        AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=["telegram:admin"]))
    )
    try:
        with pytest.raises(ToolError, match="allow_remote_invite_join"):
            await join_tool.run({"link_or_hash": "https://t.me/+Secret123"})
    finally:
        auth_context_var.reset(admin_tok)


# ---------------------------------------------------------------------------
# 3. #31 MED #5 & #7 + #30 LOW #10 + #32 LOW #11
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_lock_error_returns_503_on_http_and_mcp(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, access=None)
    locked_mgr = _FakeManager(raise_on_get_client=SessionLockError("session busy"))
    app = create_app(
        cfg,
        database_path=tmp_path / "lock.db",
        session_manager=locked_mgr,  # type: ignore[arg-type]
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        r = await http.get("/telegram/profile", headers=_AUTH_HDR)
        assert r.status_code == 503
        assert r.json()["detail"]["error"] == "session_locked"
        assert "session busy" in r.json()["detail"]["message"]

    server = FastMCP("lock-mcp")
    configure_mcp_tools(server, lambda: app.state, [])
    prof_tool = server._tool_manager.get_tool("telegram_profile_get")
    assert prof_tool is not None
    with pytest.raises(ToolError) as exc_info:
        await prof_tool.run({})
    payload = json.loads(str(exc_info.value)[str(exc_info.value).find("{") :])
    assert payload["status"] == 503
    assert payload["error"] == "session_locked"


@pytest.mark.asyncio
async def test_four_mcp_topic_tools_record_quarantine_on_safety_error(
    tmp_path: Path,
) -> None:
    class _PeerFloodTopicBackend:
        async def rename_topic(self, *, chat_id: int, topic_id: int, title: str) -> None:
            raise PeerFloodAccountError(account_id="default", quarantine_seconds=300.0)

        async def pin_topic(self, chat_id: int, topic_id: int, *, pinned: bool = True) -> None:
            raise PeerFloodAccountError(account_id="default", quarantine_seconds=300.0)

        async def set_general_topic_hidden(self, chat_id: int, *, hidden: bool) -> None:
            raise PeerFloodAccountError(account_id="default", quarantine_seconds=300.0)

        async def edit_topic(self, chat_id: int, topic_id: int, **kwargs: Any) -> None:
            raise PeerFloodAccountError(account_id="default", quarantine_seconds=300.0)

    cfg = _make_config(tmp_path, access=None)
    db_path = tmp_path / "topic_q.db"
    app = create_app(
        cfg,
        database_path=db_path,
        topic_backend_factory=lambda _r: _PeerFloodTopicBackend(),
    )
    server = FastMCP("topic-q-mcp")
    configure_mcp_tools(server, lambda: app.state, [])

    cases = [
        ("telegram_topics_rename", {"telegram_chat_id": -1001, "topic_id": 5, "new_title": "X"}),
        ("telegram_topics_pin", {"chat_id": -1001, "topic_id": 5, "pinned": True}),
        ("telegram_topics_toggle_general", {"chat_id": -1001, "hidden": True}),
        ("telegram_topics_edit", {"chat_id": -1001, "topic_id": 5, "title": "Y"}),
    ]
    for tool_name, args in cases:
        app.state.rate_gate_store.clear_quarantine("default")
        tool = server._tool_manager.get_tool(tool_name)
        assert tool is not None
        with pytest.raises(ToolError, match="peer_flood"):
            await tool.run(args)
        record = app.state.rate_gate_store.get_quarantine("default")
        assert record is not None, f"{tool_name} failed to record quarantine"
        assert record["reason"] == "account_peer_flood"


@pytest.mark.asyncio
async def test_mcp_members_remove_checks_write_before_protected_member_rpc(
    tmp_path: Path,
) -> None:
    resolve_calls: list[str] = []

    class _RecordingMemberBackend:
        async def resolve_user_id(self, user: str) -> int:
            resolve_calls.append(user)
            return 999

        async def remove_member(self, **kwargs: Any) -> None:
            raise AssertionError("remove_member must not run")

    cfg = _make_config(
        tmp_path,
        access={"rules": []},
        reserve_admins=["@boss"],
    )
    app = create_app(
        cfg,
        database_path=tmp_path / "bulk_rm_auth.db",
        member_remove_backend_factory=lambda _r: _RecordingMemberBackend(),
    )
    server = FastMCP("bulk-rm-mcp")
    configure_mcp_tools(server, lambda: app.state, [])
    tool = server._tool_manager.get_tool("telegram_members_remove")
    assert tool is not None
    with pytest.raises(ToolError, match="access_denied"):
        await tool.run({"chat_id": -1001, "items": [{"user": "@boss"}]})
    assert resolve_calls == []


@pytest.mark.asyncio
async def test_mcp_admin_tools_reject_missing_scope_before_role_resolution(
    tmp_path: Path,
) -> None:
    role_calls: list[tuple[Any, ...]] = []
    state_calls: list[tuple[Any, ...]] = []

    class _RecordingRuntime:
        registry = SimpleNamespace(config=None)

        async def resolve_role(self, *args: Any, **kwargs: Any) -> str:
            role_calls.append((args, kwargs))
            return "acc1"

        async def get_state(self, *args: Any, **kwargs: Any) -> Any:
            state_calls.append((args, kwargs))
            raise AssertionError("get_state must not run before scope check")

    cfg = _make_config(
        tmp_path,
        accounts={
            "acc1": {
                "api_id": 12345,
                "api_hash": "hash",
                "session_path": (tmp_path / "acc1.session").as_posix(),
            }
        },
        roles={"ops": ["acc1"]},
    )
    rt = _RecordingRuntime()
    rt.registry.config = cfg
    root_state = SimpleNamespace(config=cfg, account_runtime=rt)
    server = FastMCP("admin-precheck")
    configure_mcp_tools(server, lambda: root_state, [])

    non_admin = auth_context_var.set(
        AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=["telegram:write"]))
    )
    try:
        for tool_name, args in (
            ("telegram_profile_update", {"first_name": "X", "role": "ops", "request_id": "r1"}),
            ("telegram_profile_set_photo", {"file_base64": _B64_JPG, "role": "ops", "request_id": "r2"}),
            ("telegram_profile_delete_photo", {"role": "ops", "request_id": "r3"}),
            ("telegram_invites_join", {"link_or_hash": "https://t.me/+Abc", "role": "ops", "request_id": "r4"}),
            ("telegram_contacts_add", {"user_ref": "@u1", "role": "ops", "request_id": "r5"}),
            ("telegram_contacts_delete", {"user_refs": ["@u1"], "role": "ops", "request_id": "r6"}),
        ):
            tool = server._tool_manager.get_tool(tool_name)
            assert tool is not None
            with pytest.raises(ToolError, match="insufficient_scope"):
                await tool.run(args)
    finally:
        auth_context_var.reset(non_admin)
    assert role_calls == []
    assert state_calls == []


# ---------------------------------------------------------------------------
# 4. #32 MED #7 & #8: extra="forbid" parity on HTTP & MCP tools
# ---------------------------------------------------------------------------


def test_http_and_mcp_extra_forbid_parity(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, access=None)
    app = create_app(cfg, database_path=tmp_path / "extra_forbid.db")

    # HTTP bodies reject unknown / legacy / opposite-polarity keys with 422
    with TestClient(app) as http:
        r_rights = http.post(
            "/telegram/chats/default-rights",
            json={"chat_id": -1001, "allow_send_polls": True, "send_messages": False},
            headers=_AUTH_HDR,
        )
        assert r_rights.status_code == 422

        r_settings = http.post(
            "/telegram/chats/settings",
            json={"chat_id": -1001, "slowmode_seconds": 10, "unknown_setting": True},
            headers=_AUTH_HDR,
        )
        assert r_settings.status_code == 422

        r_bot = http.post(
            "/telegram/bots/add",
            json={"chat_id": -1001, "bot": "@mybot", "allow_ban_users": False},
            headers=_AUTH_HDR,
        )
        assert r_bot.status_code == 422

    # MCP schemas advertise additionalProperties=False and reject unknown flags
    strict_tools = [
        "telegram_chats_default_rights",
        "telegram_chats_settings",
        "telegram_members_promote",
        "telegram_bots_add",
        "telegram_messages_transcribe",
        "telegram_messages_scheduled_list",
        "telegram_messages_scheduled_delete",
        "telegram_messages_mark_read",
        "telegram_messages_send_poll",
        "telegram_messages_send_location",
        "telegram_messages_send_contact",
        "telegram_messages_send_sticker",
        "telegram_profile_update",
        "telegram_profile_set_photo",
        "telegram_profile_delete_photo",
        "telegram_stories_list",
        "telegram_stories_send",
        "telegram_stories_delete",
        "telegram_profile_get",
        "telegram_profile_set_username",
        "telegram_dialogs_recent",
        "telegram_watcher_status",
        "telegram_watcher_events",
        "telegram_watcher_ack",
    ]
    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None

    async def _check_mcp() -> None:
        tools = {t.name: t for t in await fastmcp.list_tools()}
        for name in strict_tools:
            assert name in tools, f"missing MCP tool {name}"
            assert tools[name].inputSchema.get("additionalProperties") is False, (
                f"{name} missing additionalProperties=False"
            )

        with pytest.raises(Exception, match="send_messages|Extra inputs are not permitted"):
            await fastmcp.call_tool(
                "telegram_chats_default_rights",
                {"chat_id": -1001, "send_messages": False},
            )
        with pytest.raises(Exception, match="allow_ban_users|Extra inputs are not permitted"):
            await fastmcp.call_tool(
                "telegram_members_promote",
                {"chat_id": -1001, "user": "@u1", "allow_ban_users": False},
            )
        with pytest.raises(Exception, match="multiple|Extra inputs are not permitted"):
            await fastmcp.call_tool(
                "telegram_messages_send_poll",
                {"telegram_chat_id": -1001, "question": "Q?", "options": ["A", "B"], "multiple": True},
            )
        with pytest.raises(Exception, match="bio|Extra inputs are not permitted"):
            await fastmcp.call_tool("telegram_profile_update", {"bio": "hi"})
        with pytest.raises(Exception, match="bogus|Extra inputs are not permitted"):
            await fastmcp.call_tool(
                "telegram_watcher_ack",
                {"consumer_id": "c1", "last_event_id": 1, "bogus": True},
            )

    asyncio.run(_check_mcp())

    # Standalone watcher MCP registration also enforces extra="forbid"
    standalone = FastMCP("watcher-strict")
    register_watcher_mcp_tools(standalone, lambda: app.state)
    for name in ("telegram_watcher_status", "telegram_watcher_events", "telegram_watcher_ack"):
        tool_obj = standalone._tool_manager.get_tool(name)
        assert tool_obj is not None
        assert tool_obj.parameters.get("additionalProperties") is False


# ---------------------------------------------------------------------------
# 5. #32 HIGH #4, #5 + MED #9 + LOW #12 + WatcherStore WAL connection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watcher_webhook_deliveries_and_replay_enforce_authorizer_and_fingerprint(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wh_auth.db"
    wh = WatcherWebhookConfig(
        id="hook1",
        url="https://hooks.example.test/tg",
        kinds=["message.*"],
    )
    store = WatcherStore(db_path)

    # Record one event under allow-all policy, then tighten policy to access: []
    fp_open = access_fingerprint(None)
    store.append(
        "default",
        "watcher",
        -10010,
        1,
        "message.new",
        {"text": "secret-from-before-tightening"},
        policy_fingerprint=fp_open,
        webhooks=[wh],
    )
    d_old = store.list_webhook_deliveries()[0]
    with store._connection() as db:
        db.execute("UPDATE watcher_webhook_deliveries SET status='dead_letter' WHERE id=?", (d_old["id"],))

    cfg_deny = _make_config(tmp_path, access={"rules": []})
    app_deny = create_app(cfg_deny, database_path=db_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_deny), base_url="http://test"
    ) as http:
        r_list = await http.get("/watcher/webhooks/deliveries", headers=_AUTH_HDR)
        assert r_list.status_code == 200
        assert r_list.json()["deliveries"] == []

        r_replay = await http.post(
            f"/watcher/webhooks/deliveries/{d_old['id']}/replay", headers=_AUTH_HDR
        )
        assert r_replay.status_code == 403
        assert r_replay.json()["detail"]["error"] == "access_denied"

    # Status must remain dead_letter (not mutated to pending)
    assert store.list_webhook_deliveries()[0]["status"] == "dead_letter"

    # Now configure explicit chat rule allowing -10010 only; record deliveries for -10010 (allowed)
    # and -10020 (denied) under the matching policy fingerprint.
    cfg_chat = _make_config(
        tmp_path,
        access={"rules": [{"chat": -10010, "permissions": ["read"]}]},
    )
    fp_chat = access_fingerprint(cfg_chat.telegram.access)
    store.append(
        "default",
        "watcher",
        -10010,
        2,
        "message.new",
        {"text": "allowed-chat-msg"},
        policy_fingerprint=fp_chat,
        webhooks=[wh],
    )
    store.append(
        "default",
        "watcher",
        -10020,
        3,
        "message.new",
        {"text": "denied-chat-msg"},
        policy_fingerprint=fp_chat,
        webhooks=[wh],
    )
    all_deliv = store.list_webhook_deliveries()
    allowed_d = next(d for d in all_deliv if "allowed-chat-msg" in d["payload_json"])
    denied_d = next(d for d in all_deliv if "denied-chat-msg" in d["payload_json"])
    with store._connection() as db:
        db.execute(
            "UPDATE watcher_webhook_deliveries SET status='dead_letter' WHERE id IN (?,?)",
            (allowed_d["id"], denied_d["id"]),
        )

    app_chat = create_app(cfg_chat, database_path=db_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_chat), base_url="http://test"
    ) as http:
        r_list = await http.get("/watcher/webhooks/deliveries", headers=_AUTH_HDR)
        assert r_list.status_code == 200
        ids = [d["id"] for d in r_list.json()["deliveries"]]
        assert ids == [allowed_d["id"]]

        # Denied chat delivery replay -> 403
        r_den = await http.post(
            f"/watcher/webhooks/deliveries/{denied_d['id']}/replay", headers=_AUTH_HDR
        )
        assert r_den.status_code == 403

        # Allowed chat delivery replay -> 200
        r_ok = await http.post(
            f"/watcher/webhooks/deliveries/{allowed_d['id']}/replay", headers=_AUTH_HDR
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "pending"

        # Nonexistent delivery -> 404
        r_404 = await http.post(
            "/watcher/webhooks/deliveries/999999/replay", headers=_AUTH_HDR
        )
        assert r_404.status_code == 404
    store.close()


@pytest.mark.asyncio
async def test_sse_replay_does_not_drop_events_past_20_filtered_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.http_api.watcher as http_watcher_mod

    db_path = tmp_path / "sse_pages.db"
    cfg = _make_config(
        tmp_path,
        access={"rules": [{"chat": -100999, "permissions": ["read"]}]},
    )
    fp = access_fingerprint(cfg.telegram.access)
    store = WatcherStore(db_path)

    # Insert 25 unauthorized rows followed by 1 authorized row.
    # Use a small page limit (1) in read_authorized_events so max_pages=20 stops at id=20
    # with events=[], next_cursor=20, has_more=True — reproducing >20,000 filtered rows cleanly!
    for i in range(1, 26):
        store.append("default", "watcher", -100111, i, "message.new", {"text": f"denied-{i}"}, policy_fingerprint=fp)
    auth_id = store.append(
        "default", "watcher", -100999, 26, "message.new", {"text": "visible-after-25"}, policy_fingerprint=fp
    )

    page1 = await read_authorized_events(store, cfg, None, local_only=True, after=0, limit=1)
    assert page1["events"] == []
    assert page1["next_cursor"] == 20
    assert page1["has_more"] is True

    page2 = await read_authorized_events(store, cfg, None, local_only=True, after=20, limit=1)
    assert [e["id"] for e in page2["events"]] == [auth_id]
    assert page2["has_more"] is True
    page3 = await read_authorized_events(store, cfg, None, local_only=True, after=auth_id, limit=1)
    assert page3["events"] == []
    assert page3["has_more"] is False

    # Drive SSE /watcher/stream with limit=1 per call via monkeypatched read_authorized_events
    real_read = http_watcher_mod.read_authorized_events
    seen_afters: list[int | None] = []

    async def _small_page_read(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen_afters.append(kwargs.get("after"))
        kwargs["limit"] = 1
        return await real_read(*args, **kwargs)

    monkeypatch.setattr(http_watcher_mod, "read_authorized_events", _small_page_read)

    app = create_app(cfg, database_path=db_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        r = await http.get(
            "/watcher/stream",
            params={"after": 0, "max_events": 1},
            headers=_AUTH_HDR,
        )
        assert r.status_code == 200
        assert "visible-after-25" in r.text
        assert f"id: {auth_id}" in r.text
    # Initial call at after=0 returned has_more=True, next_cursor=20 -> second call advanced to after=20!
    assert seen_afters == [0, 20]
    store.close()


@pytest.mark.asyncio
async def test_authorizer_resolve_memberships_offloads_cache_io_to_thread(
    tmp_path: Path,
) -> None:
    main_thread_id = threading.get_ident()
    load_threads: list[int] = []
    save_threads: list[int] = []

    real_cache = FolderMembershipCache(tmp_path / "fmc.db", account_id="default")

    class _TrackingCache:
        def load(self) -> Any:
            load_threads.append(threading.get_ident())
            return real_cache.load()

        def save(self, mapping: Any, fetched_at: float, *, not_after: float | None = None) -> None:
            save_threads.append(threading.get_ident())
            real_cache.save(mapping, fetched_at, not_after=not_after)

        def clear(self) -> None:
            real_cache.clear()

    class _FakeFolderBackend:
        async def list_folder_chat_ids(self) -> list[Any]:
            return [SimpleNamespace(folder_id=2, folder_name="VIP", chat_ids=[1001])]

    access_cfg = AccessConfig.model_validate(
        {"rules": [{"folder": "VIP", "permissions": ["read"]}], "folder_cache_ttl": 60}
    )
    auth = Authorizer(
        access_cfg,
        folder_backend=_FakeFolderBackend(),  # type: ignore[arg-type]
        cache=_TrackingCache(),  # type: ignore[arg-type]
    )
    assert await auth.allows(1001, AccessLevel.READ) is True
    assert load_threads and all(tid != main_thread_id for tid in load_threads)
    assert save_threads and all(tid != main_thread_id for tid in save_threads)


@pytest.mark.asyncio
async def test_run_multi_worker_does_not_overwrite_fatal_quarantine_after_liveness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_config(
        tmp_path,
        accounts={
            "acc1": {
                "api_id": 12345,
                "api_hash": "hash",
                "session_path": (tmp_path / "acc1.session").as_posix(),
            }
        },
        roles={"watcher": ["acc1"]},
        include_mcp=False,
    )
    cfg = cfg.model_copy(
        update={
            "watcher": cfg.watcher.model_copy(
                update={
                    "enabled": True,
                    "mode": "multi_active",
                    "accounts": ["acc1"],
                    "poll_interval_seconds": 0.02,
                }
            )
        }
    )
    db_path = tmp_path / "multi_race.db"
    fake_client = SimpleNamespace(is_connected=lambda: True)

    class _FakeRt:
        def __init__(self) -> None:
            self.registry = AccountRegistry(cfg, database_path=db_path)

        def _check_available(self) -> None:
            return None

        def get_manager(self, acc: str) -> Any:
            return SimpleNamespace(get_client=lambda **kw: fake_client)

    sup = WatcherSupervisor(cfg, _FakeRt(), db_path)
    sup.store = WatcherStore(db_path)
    sup._worker_clients["acc1"] = fake_client
    sup._health_states["acc1"] = "healthy"
    status_key = f"{cfg.watcher.role}:acc1"

    # Simulate run_guarded marking acc1 banned + writing status="quarantined" WHILE
    # _check_liveness is awaited and returns True.
    async def _fake_liveness(acc: str, mgr: Any, client: Any) -> bool:
        sup._health_states[acc] = "banned"
        sup.store.set_status(status_key, acc, "quarantined", health_state="banned", mode="multi_active")
        return True

    monkeypatch.setattr(sup, "_check_liveness", _fake_liveness)
    await sup._run_multi_worker("acc1")

    statuses = {w["account_id"]: w for w in sup.store.status()["watchers"]}
    assert statuses["acc1"]["status"] == "quarantined"
    assert statuses["acc1"]["health_state"] == "banned"
    sup.store.close()


def test_watcher_store_uses_normal_synchronous_and_reopens_after_close(tmp_path: Path) -> None:
    store = WatcherStore(tmp_path / "wal_perf.db")
    with store._connection() as db:
        sync_mode = db.execute("PRAGMA synchronous").fetchone()[0]
        # SQLite synchronous=NORMAL is 1 (FULL is 2)
        assert sync_mode == 1
    ev_id = store.append("default", "watcher", -1001, 1, "message.new", {"text": "hi"})
    store.close()
    assert store._conn_holder[0] is None
    # Subsequent read lazily reopens the connection cleanly
    events = store.events(limit=10)["events"]
    assert [e["id"] for e in events] == [ev_id]
    store.close()


# ---------------------------------------------------------------------------
# 6. Review #47/#48 follow-up regressions
# ---------------------------------------------------------------------------


def test_watcher_store_recovers_from_externally_closed_handle_and_closes_on_pragma_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.watcher as watcher_mod

    store = WatcherStore(tmp_path / "ext_close.db")
    ev_id = store.append("default", "watcher", -1001, 1, "message.new", {"text": "ok"})
    # Simulate an external caller closing the underlying handle directly
    raw_conn = store._conn_holder[0]
    assert raw_conn is not None
    raw_conn.close()

    # Subsequent reads/writes detect the closed handle and reopen cleanly
    assert [e["id"] for e in store.events(limit=10)["events"]] == [ev_id]

    # Closing inside a failing block must not raise ProgrammingError during rollback check
    with pytest.raises(RuntimeError, match="boom"):
        with store._connection() as db:
            db.close()
            raise RuntimeError("boom")
    assert store._conn_holder[0] is None
    assert [e["id"] for e in store.events(limit=10)["events"]] == [ev_id]
    store.close()

    # PRAGMA error in _open_connection must close the freshly opened handle
    closed_flag = False

    class _BadPragmaConn:
        def execute(self, sql: str) -> Any:
            raise RuntimeError("pragma failed")

        def close(self) -> None:
            nonlocal closed_flag
            closed_flag = True

    monkeypatch.setattr(watcher_mod, "connect", lambda _p: _BadPragmaConn())
    with pytest.raises(RuntimeError, match="pragma failed"):
        store._open_connection()
    assert closed_flag is True


def test_watcher_store_closed_on_fastapi_shutdown_and_hot_reload_swap(
    tmp_path: Path,
) -> None:
    from telegram_assistant.http_api.watcher import get_shared_watcher_store

    db_path = tmp_path / "lifecycle_ws.db"
    cfg = _make_config(tmp_path, access=None, include_mcp=False)
    app = create_app(cfg, database_path=db_path)

    with TestClient(app) as http:
        r = http.get("/watcher/events", headers=_AUTH_HDR)
        assert r.status_code == 200
        created_store = app.state.watcher_store
        assert isinstance(created_store, WatcherStore)
        assert created_store._conn_holder[0] is not None

    # Lifespan shutdown closes app.state.watcher_store cleanly
    assert app.state.watcher_store is None
    assert created_store._conn_holder[0] is None

    # Config-reload swap closes replaced old_store when distinct from watcher.store
    state = SimpleNamespace(config=cfg, database_path=db_path, watcher=None, watcher_store=None)
    s1 = get_shared_watcher_store(state)
    assert s1._conn_holder[0] is not None
    state.config = cfg.model_copy(
        update={"watcher": cfg.watcher.model_copy(update={"retain_event_count": 5000})}
    )
    s2 = get_shared_watcher_store(state)
    assert s2 is not s1
    assert s1._conn_holder[0] is None
    s2.close()


@pytest.mark.asyncio
async def test_resolve_self_user_id_runs_off_event_loop_without_filelock_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.http_api.stories as stories_mod
    import telegram_assistant.persistence.schema as schema_mod

    db_path = tmp_path / "ro_identity.db"
    cfg = _make_config(
        tmp_path,
        accounts={
            "acc1": {"api_id": 12345, "api_hash": "hash", "session_path": (tmp_path / "a1.session").as_posix()},
            "acc2": {
                "api_id": 12345,
                "api_hash": "hash",
                "session_path": (tmp_path / "a2.session").as_posix(),
                "access": {"rules": [{"chat": 888002, "permissions": ["read"]}]},
            },
        },
        include_mcp=False,
    )
    registry = AccountRegistry(cfg, database_path=db_path)
    registry.record_account_identity("acc2", user_id=888002, username="acc2")
    _, eff_acc2 = registry.resolve("acc2")

    app = create_app(
        eff_acc2,
        database_path=db_path,
        _account_child=True,
    )

    main_tid = threading.get_ident()
    lookup_threads: list[int] = []
    real_lookup = stories_mod._lookup_cached_self_user_id

    def _tracking_lookup(*args: Any, **kwargs: Any) -> int | None:
        lookup_threads.append(threading.get_ident())
        return real_lookup(*args, **kwargs)

    def _forbid_bootstrap(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("bootstrap() / FileLock must not be called on read lookup")

    monkeypatch.setattr(stories_mod, "_lookup_cached_self_user_id", _tracking_lookup)
    monkeypatch.setattr(schema_mod, "bootstrap", _forbid_bootstrap)

    req = SimpleNamespace(app=app)
    uid = await stories_mod._resolve_self_user_id(req)  # type: ignore[arg-type]
    assert uid == 888002
    assert lookup_threads and all(tid != main_tid for tid in lookup_threads)


@pytest.mark.asyncio
async def test_mcp_backfill_tools_enforce_bound_backfill_delays_without_pacer(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, access=None)
    # Pacing disabled -> _build_member_pacer returns None; http_max_inline_wait_seconds=10.0
    app = create_app(
        cfg,
        database_path=tmp_path / "mcp_backfill_cap.db",
        group_backend_factory=lambda _r: SimpleNamespace(),
        folder_backend_factory=lambda _r: SimpleNamespace(),
    )
    server = FastMCP("backfill-cap")
    configure_mcp_tools(server, lambda: app.state, [])

    for tool_name in ("telegram_groups_backfill_admins", "telegram_groups_backfill_bots"):
        tool = server._tool_manager.get_tool(tool_name)
        assert tool is not None
        with pytest.raises(ToolError, match="http_max_inline_wait_seconds") as exc_info:
            await tool.run({"chat_ids": [-1001], "group_delay_seconds": 300.0})
        payload = json.loads(str(exc_info.value)[str(exc_info.value).find("{") :])
        assert payload["status"] == 400


@pytest.mark.asyncio
async def test_mcp_folder_add_remove_chat_enforce_pre_auth_fence_on_chat_name(
    tmp_path: Path,
) -> None:
    from telegram_assistant.folders.service import FolderChat, FolderSnapshot

    class _FakeFolderBackend:
        async def list_folders(self) -> list[FolderSnapshot]:
            return [
                FolderSnapshot(
                    folder_id=5,
                    folder_name="Secret",
                    chats=(
                        FolderChat(chat_id=1001, title="Victim Alpha"),
                        FolderChat(chat_id=1002, title="Victim Beta"),
                    ),
                )
            ]

    cfg = _make_config(tmp_path, access={"rules": []})
    app = create_app(
        cfg,
        database_path=tmp_path / "mcp_folder_fence.db",
        folder_backend_factory=lambda _r: _FakeFolderBackend(),  # type: ignore[arg-type]
    )
    server = FastMCP("folder-fence")
    configure_mcp_tools(server, lambda: app.state, [])

    for tool_name in ("telegram_folders_add_chat", "telegram_folders_remove_chat"):
        tool = server._tool_manager.get_tool(tool_name)
        assert tool is not None
        # Nonexistent folder -> 403 access_denied (NOT 404 not_found)
        with pytest.raises(ToolError, match="access_denied") as exc1:
            await tool.run({"folder_name": "Nonexistent", "chat_name": "Anything"})
        assert json.loads(str(exc1.value)[str(exc1.value).find("{") :])["status"] == 403

        # Missing chat in existing folder -> 403 access_denied (NOT 404 not_found)
        with pytest.raises(ToolError, match="access_denied") as exc2:
            await tool.run({"folder_name": "Secret", "chat_name": "DoesNotExist"})
        assert json.loads(str(exc2.value)[str(exc2.value).find("{") :])["status"] == 403

        # Ambiguous chat in existing folder -> 403 access_denied (NOT 409 ambiguous_chat_name)
        with pytest.raises(ToolError, match="access_denied") as exc3:
            await tool.run({"folder_name": "Secret", "chat_name": "Victim"})
        assert json.loads(str(exc3.value)[str(exc3.value).find("{") :])["status"] == 403

"""Offline unit & surface tests for:
- Participant admin_rights, banned_rights, rank in members list
- members set-rank (EditChatParticipantRankRequest)
- Extended chats settings: signatures_enabled, profiles_enabled, discussion_group, unlink_discussion_group
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.chats import set_chat_settings
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.members import (
    Participant,
    ProtectedAccountError,
    set_member_rank,
)
from telegram_assistant.members.telethon_backend import (
    TelethonMemberBackend,
    TelethonMemberListBackend,
)
from telegram_assistant.persistence import OperationStore
from tests.test_dry_run_contract import assert_dry_run_envelope


def _auth(permissions: list[str]) -> Authorizer:
    return Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=permissions)])
    )


class _FakeResolver:
    def __init__(self, mapping: dict[str, int]) -> None:
        self._mapping = mapping

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        key = str(ref)
        if key not in self._mapping:
            raise ValueError(f"unknown entity {ref}")
        return ResolvedEntity(chat_id=self._mapping[key], title=key, kind="supergroup")


# ---------------------------------------------------------------------------
# 1. members list: admin_rights, banned_rights, rank
# ---------------------------------------------------------------------------


def test_participant_to_dict_omits_none_optional_fields_and_includes_present_ones() -> None:
    plain = Participant(
        user_id=1,
        username="plain_user",
        first_name="Plain",
        last_name=None,
        is_bot=False,
        role="member",
    )
    plain_dict = plain.to_dict()
    assert "admin_rights" not in plain_dict
    assert "banned_rights" not in plain_dict
    assert "rank" not in plain_dict

    admin = Participant(
        user_id=2,
        username="admin_user",
        first_name="Admin",
        last_name=None,
        is_bot=False,
        role="admin",
        admin_rights={"ban_users": True, "add_admins": False},
        rank="Lead",
    )
    admin_dict = admin.to_dict()
    assert admin_dict["admin_rights"] == {"ban_users": True, "add_admins": False}
    assert admin_dict["rank"] == "Lead"
    assert "banned_rights" not in admin_dict

    restricted = Participant(
        user_id=3,
        username="muted_user",
        first_name="Muted",
        last_name=None,
        is_bot=False,
        role="restricted",
        banned_rights={"send_messages": True, "send_media": True},
    )
    restricted_dict = restricted.to_dict()
    assert restricted_dict["banned_rights"] == {"send_messages": True, "send_media": True}
    assert "admin_rights" not in restricted_dict
    assert "rank" not in restricted_dict


@pytest.mark.asyncio
async def test_telethon_member_list_backend_extracts_rights_and_rank() -> None:
    from telethon.tl import types

    admin_raw = types.ChannelParticipantAdmin(
        user_id=10,
        promoted_by=1,
        date=None,
        admin_rights=types.ChatAdminRights(ban_users=True, manage_topics=True),
        rank="Moderator",
    )
    banned_raw = types.ChannelParticipantBanned(
        peer=types.PeerUser(user_id=20),
        kicked_by=1,
        date=None,
        banned_rights=types.ChatBannedRights(until_date=None, send_messages=True),
        left=False,
        rank="MutedTag",
    )
    member_raw = types.ChannelParticipant(
        user_id=30,
        date=None,
        rank="VIP",
    )
    plain_raw = types.ChannelParticipant(
        user_id=40,
        date=None,
        rank=None,
    )
    users = [
        SimpleNamespace(id=10, username="mod", first_name="Mod", last_name=None, bot=False),
        SimpleNamespace(id=20, username="muted", first_name="Muted", last_name=None, bot=False),
        SimpleNamespace(id=30, username="vip", first_name="Vip", last_name=None, bot=False),
        SimpleNamespace(id=40, username="plain", first_name="Plain", last_name=None, bot=False),
    ]
    page = SimpleNamespace(
        participants=[admin_raw, banned_raw, member_raw, plain_raw],
        users=users,
        count=4,
    )

    class _Client:
        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=100, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            return page

    backend = TelethonMemberListBackend(_Client())
    result = await backend.list_participants(
        chat_id=-100100, limit=50, query=None, filter="all"
    )
    by_id = {p.user_id: p for p in result.participants}

    assert by_id[10].rank == "Moderator"
    assert by_id[10].admin_rights is not None
    assert by_id[10].admin_rights["ban_users"] is True
    assert by_id[10].admin_rights["manage_topics"] is True
    assert by_id[10].admin_rights["add_admins"] is False
    assert by_id[10].banned_rights is None

    assert by_id[20].rank == "MutedTag"
    assert by_id[20].banned_rights is not None
    assert by_id[20].banned_rights["send_messages"] is True
    assert "until_date" not in by_id[20].banned_rights
    assert "_" not in by_id[20].banned_rights
    assert by_id[20].admin_rights is None

    assert by_id[30].rank == "VIP"
    assert by_id[30].admin_rights is None
    assert by_id[30].banned_rights is None

    assert by_id[40].rank is None
    assert "rank" not in by_id[40].to_dict()


# ---------------------------------------------------------------------------
# 2. members set-rank (service, Telethon backend, HTTP, MCP, CLI)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_member_rank_service_access_protected_dry_run_and_apply() -> None:
    calls: list[dict[str, Any]] = []

    class _FakeBackend:
        async def set_member_rank(self, *, chat_id: int, user: str, rank: str) -> None:
            calls.append({"chat_id": chat_id, "user": user, "rank": rank})

    be = _FakeBackend()

    with pytest.raises(AccessDenied):
        await set_member_rank(
            backend=be,
            chat_id=-100500,
            user="@member_one",
            rank="Lead",
            authorizer=_auth(["read"]),
        )

    dry_protected = await set_member_rank(
        backend=be,
        chat_id=-100500,
        user="@planfix_bot",
        rank="Bot",
        dry_run=True,
        protected_users={"@planfix_bot"},
        authorizer=_auth(["write"]),
    )
    assert dry_protected.dry_run is True
    assert dry_protected.action == "would_set_rank"
    assert dry_protected.details["rank"] == "Bot"
    assert dry_protected.details["warnings"]
    assert calls == []

    with pytest.raises(ProtectedAccountError):
        await set_member_rank(
            backend=be,
            chat_id=-100500,
            user="@planfix_bot",
            rank="Bot",
            protected_users={"@planfix_bot"},
            authorizer=_auth(["write"]),
        )

    res = await set_member_rank(
        backend=be,
        chat_id=-100500,
        user="@member_one",
        rank="Moderator",
        authorizer=_auth(["write"]),
    )
    assert res.action == "rank_updated"
    assert res.details["rank"] == "Moderator"
    assert calls == [{"chat_id": -100500, "user": "@member_one", "rank": "Moderator"}]


@pytest.mark.asyncio
async def test_telethon_backend_set_member_rank_sends_edit_chat_participant_rank_request() -> None:
    from telethon.tl import functions, types

    sent: list[Any] = []
    chat_peer = types.InputPeerChannel(channel_id=500, access_hash=11)
    user_peer = types.InputPeerUser(user_id=99, access_hash=22)

    class _Client:
        async def get_input_entity(self, ref: Any) -> Any:
            return chat_peer if ref == -100500 else user_peer

        async def __call__(self, req: Any) -> Any:
            sent.append(req)
            return True

    backend = TelethonMemberBackend(_Client())
    await backend.set_member_rank(chat_id=-100500, user="@member_one", rank="Specialist")

    assert len(sent) == 1
    assert isinstance(sent[0], functions.messages.EditChatParticipantRankRequest)
    assert sent[0].peer == chat_peer
    assert sent[0].participant == user_peer
    assert sent[0].rank == "Specialist"


def test_http_mcp_cli_members_set_rank(
    monkeypatch: pytest.MonkeyPatch, minimal_config_yaml: str, tmp_path: Path
) -> None:
    from mcp.server.fastmcp import FastMCP

    from telegram_assistant.cli import main as cli_main
    from telegram_assistant.config.loader import load_config_from_text
    from telegram_assistant.http_api.app import create_app
    from telegram_assistant.http_api.mcp.tools import register_telegram_tools

    calls: list[dict[str, Any]] = []

    class _FakeMemberBackend:
        async def set_member_rank(self, *, chat_id: int, user: str, rank: str) -> None:
            calls.append({"chat_id": chat_id, "user": user, "rank": rank})

    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "ops.db")
    be = _FakeMemberBackend()
    app = create_app(
        cfg,
        database_path=tmp_path / "ops.db",
        operation_store=store,
        member_backend_factory=lambda _req: be,
    )
    http_client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    # HTTP dry-run + live
    r_dry = http_client.post(
        "/telegram/members/set-rank",
        json={"chat_id": -100500, "user": "@member_one", "rank": "Lead", "dry_run": True},
        headers=hdr,
    )
    assert r_dry.status_code == 200, r_dry.text
    assert r_dry.json()["action"] == "would_set_rank"

    r_live = http_client.post(
        "/telegram/members/set-rank",
        json={"chat_id": -100500, "user": "@member_one", "rank": "Lead"},
        headers=hdr,
    )
    assert r_live.status_code == 200, r_live.text
    assert r_live.json()["action"] == "rank_updated"
    assert calls[-1] == {"chat_id": -100500, "user": "@member_one", "rank": "Lead"}

    # MCP
    mcp = FastMCP("test")
    register_telegram_tools(mcp, lambda: app.state)

    async def _run_mcp() -> dict[str, Any]:
        _c, structured = await mcp.call_tool(
            "telegram_members_set_rank",
            {"chat_id": -100500, "user": "@member_one", "rank": "Captain"},
        )
        return dict(structured)

    mcp_res = asyncio.run(_run_mcp())
    assert mcp_res["action"] == "rank_updated"
    assert calls[-1]["rank"] == "Captain"

    # CLI
    class _DummyMgr:
        async def disconnect(self) -> None:
            return None

    async def _open() -> tuple[Any, Any]:
        return be, None

    monkeypatch.setattr(
        cli_main,
        "_build_member_backends",
        lambda _p: (cfg, _DummyMgr(), store, _open),
    )
    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        [
            "members",
            "set-rank",
            "--chat-id",
            "-100500",
            "--user",
            "@member_one",
            "--rank",
            "Coordinator",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["action"] == "rank_updated"
    assert calls[-1]["rank"] == "Coordinator"


# ---------------------------------------------------------------------------
# 3. Extended chats settings: signatures_enabled, profiles_enabled, discussion_group
# ---------------------------------------------------------------------------


class _FakeChannelSettingsBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def set_signatures(
        self,
        *,
        chat_id: int,
        signatures_enabled: bool | None = None,
        profiles_enabled: bool | None = None,
    ) -> None:
        self.calls.append(
            (
                "set_signatures",
                {
                    "chat_id": chat_id,
                    "signatures_enabled": signatures_enabled,
                    "profiles_enabled": profiles_enabled,
                },
            )
        )

    async def set_discussion_group(
        self, *, chat_id: int, group_ref: str | int | None
    ) -> None:
        self.calls.append(
            ("set_discussion_group", {"chat_id": chat_id, "group_ref": group_ref})
        )


@pytest.mark.asyncio
async def test_chats_settings_signatures_and_discussion_group_service() -> None:
    backend = _FakeChannelSettingsBackend()

    # Mutually exclusive discussion_group and unlink_discussion_group
    with pytest.raises(ValueError, match="mutually exclusive"):
        await set_chat_settings(
            -100500,
            backend=backend,  # type: ignore[arg-type]
            discussion_group=-100999,
            unlink_discussion_group=True,
        )

    # Dry-run
    dry = await set_chat_settings(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        signatures_enabled=True,
        profiles_enabled=True,
        discussion_group="@disc_group",
        dry_run=True,
        authorizer=_auth(["write"]),
        resolver=_FakeResolver({"@disc_group": -100999}),  # type: ignore[arg-type]
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(dry, command="chats.set_settings")
    assert dry["resolved"]["signatures_enabled"] is True
    assert dry["resolved"]["profiles_enabled"] is True
    assert dry["resolved"]["discussion_group"] == -100999
    assert backend.calls == []

    # Live link + signatures
    res = await set_chat_settings(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        signatures_enabled=True,
        profiles_enabled=False,
        discussion_group=-100999,
        authorizer=_auth(["write"]),
    )
    assert not isinstance(res, dict)
    assert res.signatures_enabled is True
    assert res.profiles_enabled is False
    assert res.discussion_group == -100999
    assert "signatures_enabled" in res.applied
    assert "profiles_enabled" in res.applied
    assert "discussion_group" in res.applied
    assert backend.calls == [
        (
            "set_signatures",
            {"chat_id": -100500, "signatures_enabled": True, "profiles_enabled": False},
        ),
        ("set_discussion_group", {"chat_id": -100500, "group_ref": -100999}),
    ]

    # Live unlink
    res_unlink = await set_chat_settings(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        unlink_discussion_group=True,
        authorizer=_auth(["write"]),
    )
    assert not isinstance(res_unlink, dict)
    assert res_unlink.unlink_discussion_group is True
    assert "unlink_discussion_group" in res_unlink.applied
    assert backend.calls[-1] == (
        "set_discussion_group",
        {"chat_id": -100500, "group_ref": None},
    )


@pytest.mark.asyncio
async def test_telethon_backend_signatures_and_discussion_group() -> None:
    from telethon.tl import functions, types

    broadcast_peer = types.InputPeerChannel(channel_id=500, access_hash=11)
    group_peer = types.InputPeerChannel(channel_id=999, access_hash=22)
    basic_peer = types.InputPeerChat(chat_id=4200)
    sent: list[Any] = []

    class _Client:
        async def get_input_entity(self, ref: Any) -> Any:
            if ref == -100500:
                return broadcast_peer
            if ref in {-100999, "@disc_group"}:
                return group_peer
            if ref == -4200:
                return basic_peer
            raise ValueError(f"unexpected ref {ref!r}")

        async def __call__(self, req: Any) -> Any:
            sent.append(req)
            if isinstance(req, functions.channels.GetFullChannelRequest):
                return SimpleNamespace(
                    full_chat=SimpleNamespace(id=500),
                    chats=[
                        SimpleNamespace(
                            id=500, signatures=True, signature_profiles=False
                        )
                    ],
                )
            return True

    backend = TelethonChatManageBackend(_Client())

    # Toggle signatures with only profiles_enabled specified -> reads current signatures=True
    await backend.set_signatures(chat_id=-100500, profiles_enabled=True)
    sig_req = sent[-1]
    assert isinstance(sig_req, functions.channels.ToggleSignaturesRequest)
    assert sig_req.channel == broadcast_peer
    assert sig_req.signatures_enabled is True
    assert sig_req.profiles_enabled is True

    # Toggle both explicitly -> no extra GetFullChannel needed
    count_before = len(sent)
    await backend.set_signatures(
        chat_id=-100500, signatures_enabled=False, profiles_enabled=False
    )
    assert len(sent) == count_before + 1
    assert isinstance(sent[-1], functions.channels.ToggleSignaturesRequest)
    assert sent[-1].signatures_enabled is False
    assert sent[-1].profiles_enabled is False

    # Link discussion group
    await backend.set_discussion_group(chat_id=-100500, group_ref="@disc_group")
    assert isinstance(sent[-1], functions.channels.SetDiscussionGroupRequest)
    assert sent[-1].broadcast == broadcast_peer
    assert sent[-1].group == group_peer

    # Unlink discussion group -> InputChannelEmpty
    await backend.set_discussion_group(chat_id=-100500, group_ref=None)
    assert isinstance(sent[-1], functions.channels.SetDiscussionGroupRequest)
    assert sent[-1].broadcast == broadcast_peer
    assert isinstance(sent[-1].group, types.InputChannelEmpty)

    # Reject basic group for signatures & discussion group
    with pytest.raises(ValueError, match="supergroup|channel"):
        await backend.set_signatures(chat_id=-4200, signatures_enabled=True)
    with pytest.raises(ValueError, match="migrate-to-supergroup"):
        await backend.set_discussion_group(chat_id=-100500, group_ref=-4200)


def test_http_mcp_cli_chats_settings_signatures_and_discussion_group(
    monkeypatch: pytest.MonkeyPatch, minimal_config_yaml: str, tmp_path: Path
) -> None:
    from mcp.server.fastmcp import FastMCP

    from telegram_assistant.cli import main as cli_main
    from telegram_assistant.config.loader import load_config_from_text
    from telegram_assistant.http_api.app import create_app
    from telegram_assistant.http_api.mcp.tools import register_telegram_tools

    backend = _FakeChannelSettingsBackend()
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "ops.db")
    app = create_app(
        cfg,
        database_path=tmp_path / "ops.db",
        operation_store=store,
        chat_manage_backend_factory=lambda _req: backend,
    )
    http_client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    # HTTP
    r = http_client.post(
        "/telegram/chats/settings",
        json={
            "chat_id": -100500,
            "signatures_enabled": True,
            "profiles_enabled": True,
            "discussion_group": -100999,
        },
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert r.json()["signatures_enabled"] is True
    assert r.json()["profiles_enabled"] is True
    assert r.json()["discussion_group"] == -100999

    # MCP
    mcp = FastMCP("test")
    register_telegram_tools(mcp, lambda: app.state)

    async def _run_mcp() -> dict[str, Any]:
        _c, structured = await mcp.call_tool(
            "telegram_chats_settings",
            {"chat_id": -100500, "unlink_discussion_group": True},
        )
        return dict(structured)

    mcp_res = asyncio.run(_run_mcp())
    assert mcp_res["unlink_discussion_group"] is True

    # CLI
    class _DummyMgr:
        async def disconnect(self) -> None:
            return None

    class _DummyResolver:
        async def resolve(self, ref: str | int) -> ResolvedEntity:
            return ResolvedEntity(chat_id=-100500, title=str(ref), kind="channel")

    async def _open() -> tuple[Any, Any, Any]:
        return backend, None, _DummyResolver()

    monkeypatch.setattr(
        cli_main,
        "_build_chat_manage_backends",
        lambda _p: (cfg, _DummyMgr(), _open),
    )
    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        [
            "chats",
            "settings",
            "--chat-id",
            "-100500",
            "--signatures",
            "--signature-profiles",
            "--discussion-group",
            "-100999",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["signatures_enabled"] is True
    assert data["profiles_enabled"] is True
    assert data["discussion_group"] == -100999

    res_unlink = runner.invoke(
        cli_main.app,
        ["chats", "settings", "--chat-id", "-100500", "--unlink-discussion-group"],
    )
    assert res_unlink.exit_code == 0, res_unlink.output
    assert json.loads(res_unlink.output)["unlink_discussion_group"] is True

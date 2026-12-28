"""Offline unit & surface tests for modern Telethon 1.46.0 (layer 228+) flags:
- 7 new ChatAdminRights flags on members promote & bots add (default False)
- 14 new ChatBannedRights flags on members restrict (7 Layer 152+ granular flags
  inherit send_messages/send_media when None; 7 other flags default False)
- 3 new flags on chats default-rights (send_reactions, edit_rank, manage_linked_peers)
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from telegram_assistant.bots import BotInfo, add_bot_to_chat
from telegram_assistant.bots.telethon_backend import TelethonBotBackend
from telegram_assistant.chats import (
    DEFAULT_BANNED_RIGHT_FIELDS,
    set_default_banned_rights,
)
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.members import promote_member, restrict_member
from telegram_assistant.members.telethon_backend import TelethonMemberBackend
from telegram_assistant.persistence import OperationStore

NEW_ADMIN_RIGHTS = (
    "post_stories",
    "edit_stories",
    "delete_stories",
    "manage_direct_messages",
    "manage_ranks",
    "manage_linked_peers",
    "manage_welcome_messages",
)

ORIGINAL_RESTRICT_FLAGS = (
    "send_messages",
    "send_media",
    "send_stickers",
    "send_gifs",
    "send_games",
    "send_inline",
    "embed_links",
    "send_polls",
)

INHERITED_RESTRICT_FLAGS = (
    "send_photos",
    "send_videos",
    "send_roundvideos",
    "send_audios",
    "send_voices",
    "send_docs",
    "send_plain",
)

DEFAULT_FALSE_RESTRICT_FLAGS = (
    "change_info",
    "invite_users",
    "pin_messages",
    "manage_topics",
    "edit_rank",
    "send_reactions",
    "manage_linked_peers",
)

NEW_RESTRICT_FLAGS = DEFAULT_FALSE_RESTRICT_FLAGS + INHERITED_RESTRICT_FLAGS

NEW_DEFAULT_RIGHT_FLAGS = (
    "send_reactions",
    "edit_rank",
    "manage_linked_peers",
)


class _RecordingTelethonClient:
    def __init__(self, *, full_response: Any = None) -> None:
        self._full_response = full_response
        self.requests: list[Any] = []

    async def get_entity(self, ref: Any) -> Any:
        return SimpleNamespace(id=555, username="helper_bot", first_name="Helper", bot=True)

    async def get_input_entity(self, ref: Any) -> Any:
        from telethon.tl import types

        if isinstance(ref, int) and ref < 0:
            return types.InputPeerChannel(channel_id=abs(ref), access_hash=111)
        return types.InputPeerUser(user_id=555, access_hash=222)

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        if type(request).__name__ == "GetFullChannelRequest":
            return self._full_response
        return SimpleNamespace(missing_invitees=[])


# ---------------------------------------------------------------------------
# 1. ChatAdminRights (7 new flags on members promote & bots add)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_members_promote_new_admin_rights_default_false_and_forward_to_telethon() -> None:
    from telethon.tl import functions

    client = _RecordingTelethonClient()
    backend = TelethonMemberBackend(client)

    # Defaults: all 7 new flags are False
    res_default = await promote_member(
        backend=backend, chat_id=-100500, user="@member_one"
    )
    req_default = client.requests[-1]
    assert isinstance(req_default, functions.channels.EditAdminRequest)
    for flag in NEW_ADMIN_RIGHTS:
        assert res_default.details[flag] is False
        assert getattr(req_default.admin_rights, flag) is False

    # Explicit True on all 7 new flags
    res_all = await promote_member(
        backend=backend,
        chat_id=-100500,
        user="@member_one",
        post_stories=True,
        edit_stories=True,
        delete_stories=True,
        manage_direct_messages=True,
        manage_ranks=True,
        manage_linked_peers=True,
        manage_welcome_messages=True,
    )
    req_all = client.requests[-1]
    assert isinstance(req_all, functions.channels.EditAdminRequest)
    for flag in NEW_ADMIN_RIGHTS:
        assert res_all.details[flag] is True
        assert getattr(req_all.admin_rights, flag) is True


@pytest.mark.asyncio
async def test_bots_add_new_admin_rights_default_false_and_forward_to_telethon() -> None:
    from telethon.tl import functions

    client = _RecordingTelethonClient()
    backend = TelethonBotBackend(client)

    res_default = await add_bot_to_chat(
        -100500, "@helper_bot", backend=backend, as_admin=True
    )
    assert not isinstance(res_default, dict)
    edit_req = client.requests[-1]
    assert isinstance(edit_req, functions.channels.EditAdminRequest)
    for flag in NEW_ADMIN_RIGHTS:
        assert res_default.rights[flag] is False
        assert getattr(edit_req.admin_rights, flag) is False

    res_custom = await add_bot_to_chat(
        -100500,
        "@helper_bot",
        backend=backend,
        as_admin=True,
        post_stories=True,
        manage_ranks=True,
        manage_welcome_messages=True,
    )
    assert not isinstance(res_custom, dict)
    edit_req2 = client.requests[-1]
    assert isinstance(edit_req2, functions.channels.EditAdminRequest)
    assert edit_req2.admin_rights.post_stories is True
    assert edit_req2.admin_rights.manage_ranks is True
    assert edit_req2.admin_rights.manage_welcome_messages is True
    assert edit_req2.admin_rights.delete_stories is False


# ---------------------------------------------------------------------------
# 2. ChatBannedRights (14 new flags on members restrict)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_members_restrict_preserves_original_8_defaults_and_supports_14_new_flags() -> None:
    from telethon.tl import functions

    client = _RecordingTelethonClient()
    backend = TelethonMemberBackend(client)

    # Default call: original 8 are True, 7 granular Layer 152+ flags inherit True,
    # and the remaining 7 non-media/non-plain flags default to False.
    res_default = await restrict_member(
        backend=backend, chat_id=-100500, user="@member_one"
    )
    req_default = client.requests[-1]
    assert isinstance(req_default, functions.channels.EditBannedRequest)
    assert req_default.banned_rights.view_messages is False
    for flag in ORIGINAL_RESTRICT_FLAGS:
        assert res_default.details[flag] is True
        assert getattr(req_default.banned_rights, flag) is True
    for flag in INHERITED_RESTRICT_FLAGS:
        assert res_default.details[flag] is True
        assert getattr(req_default.banned_rights, flag) is True
    for flag in DEFAULT_FALSE_RESTRICT_FLAGS:
        assert res_default.details[flag] is False
        assert getattr(req_default.banned_rights, flag) is False

    # Explicit True on new flags
    res_new = await restrict_member(
        backend=backend,
        chat_id=-100500,
        user="@member_one",
        send_messages=False,
        send_photos=True,
        send_videos=True,
        send_reactions=True,
        edit_rank=True,
        manage_linked_peers=True,
        manage_topics=True,
    )
    req_new = client.requests[-1]
    assert isinstance(req_new, functions.channels.EditBannedRequest)
    assert req_new.banned_rights.send_messages is False
    assert req_new.banned_rights.send_photos is True
    assert req_new.banned_rights.send_videos is True
    assert req_new.banned_rights.send_reactions is True
    assert req_new.banned_rights.edit_rank is True
    assert req_new.banned_rights.manage_linked_peers is True
    assert req_new.banned_rights.manage_topics is True
    assert res_new.details["send_reactions"] is True
    assert res_new.details["edit_rank"] is True


@pytest.mark.asyncio
async def test_restrict_member_backwards_compatible_with_legacy_8_flag_fake() -> None:
    calls: list[dict[str, Any]] = []

    class _LegacyRestrictBackend:
        async def restrict_member(
            self,
            *,
            chat_id: int,
            user: str,
            until_date: Any = None,
            send_messages: bool = True,
            send_media: bool = True,
            send_stickers: bool = True,
            send_gifs: bool = True,
            send_games: bool = True,
            send_inline: bool = True,
            embed_links: bool = True,
            send_polls: bool = True,
        ) -> None:
            calls.append({"chat_id": chat_id, "user": user, "send_messages": send_messages})

    res = await restrict_member(
        backend=_LegacyRestrictBackend(), chat_id=-100500, user="@member_one"
    )
    assert res.action == "restricted"
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 3. chats default-rights (3 new flags: send_reactions, edit_rank, manage_linked_peers)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_banned_rights_includes_three_new_flags_with_patch_semantics() -> None:
    from telethon.tl import functions, types

    for flag in NEW_DEFAULT_RIGHT_FLAGS:
        assert flag in DEFAULT_BANNED_RIGHT_FIELDS

    existing = types.ChatBannedRights(
        until_date=None,
        pin_messages=True,
        send_reactions=False,
        edit_rank=True,
        manage_linked_peers=False,
    )
    full_response = SimpleNamespace(
        full_chat=SimpleNamespace(id=500),
        chats=[SimpleNamespace(id=500, default_banned_rights=existing)],
    )
    client = _RecordingTelethonClient(full_response=full_response)
    backend = TelethonChatManageBackend(client)

    res = await set_default_banned_rights(
        -100500,
        backend=backend,
        allow_send_reactions=False,
        allow_edit_rank=True,
        allow_manage_linked_peers=False,
    )
    assert not isinstance(res, dict)
    assert set(res.applied) == {"send_reactions", "edit_rank", "manage_linked_peers"}
    edit_req = client.requests[-1]
    assert isinstance(edit_req, functions.messages.EditChatDefaultBannedRightsRequest)
    # Existing pin_messages=True preserved
    assert edit_req.banned_rights.pin_messages is True
    # New flags inverted from allow_* -> banned_*
    assert edit_req.banned_rights.send_reactions is True
    assert edit_req.banned_rights.edit_rank is False
    assert edit_req.banned_rights.manage_linked_peers is True


# ---------------------------------------------------------------------------
# 4. HTTP, MCP, and CLI surfaces for modern flags
# ---------------------------------------------------------------------------


def test_http_mcp_cli_surfaces_forward_modern_flags(
    monkeypatch: pytest.MonkeyPatch, minimal_config_yaml: str, tmp_path: Path
) -> None:
    from mcp.server.fastmcp import FastMCP

    from telegram_assistant.cli import main as cli_main
    from telegram_assistant.config.loader import load_config_from_text
    from telegram_assistant.http_api.app import create_app
    from telegram_assistant.http_api.mcp.tools import register_telegram_tools

    recorded: dict[str, list[dict[str, Any]]] = {
        "promote": [],
        "restrict": [],
        "bot_promote": [],
        "default_rights": [],
    }

    class _FakeMemberBackend:
        async def promote_admin(self, **kwargs: Any) -> None:
            recorded["promote"].append(kwargs)

        async def restrict_member(self, **kwargs: Any) -> None:
            recorded["restrict"].append(kwargs)

    class _FakeBotBackend:
        async def resolve_bot_info(self, bot_ref: str | int) -> BotInfo:
            return BotInfo(user_id=777, username="helper_bot", is_bot=True)

        async def add_bot(self, **kwargs: Any) -> None:
            return None

        async def promote_admin(self, **kwargs: Any) -> None:
            recorded["bot_promote"].append(kwargs)

    class _FakeChatManageBackend:
        async def set_default_banned_rights(
            self, *, chat_id: int, allowed: Mapping[str, bool]
        ) -> dict[str, Any]:
            recorded["default_rights"].append({"chat_id": chat_id, "allowed": dict(allowed)})
            return {k: not v for k, v in allowed.items()}

    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "ops.db")
    member_be = _FakeMemberBackend()
    bot_be = _FakeBotBackend()
    chat_be = _FakeChatManageBackend()

    app = create_app(
        cfg,
        database_path=tmp_path / "ops.db",
        operation_store=store,
        member_backend_factory=lambda _req: member_be,
        bot_backend_factory=lambda _req: bot_be,
        chat_manage_backend_factory=lambda _req: chat_be,
    )
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    # HTTP members/promote
    r = client.post(
        "/telegram/members/promote",
        json={
            "chat_id": -100500,
            "user": "@member_one",
            "post_stories": True,
            "manage_ranks": True,
            "manage_welcome_messages": True,
        },
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert recorded["promote"][-1]["post_stories"] is True
    assert recorded["promote"][-1]["manage_ranks"] is True
    assert recorded["promote"][-1]["manage_welcome_messages"] is True

    # HTTP members/restrict
    r = client.post(
        "/telegram/members/restrict",
        json={
            "chat_id": -100500,
            "user": "@member_one",
            "restrict_send_photos": True,
            "restrict_send_reactions": True,
            "restrict_edit_rank": True,
            "restrict_manage_linked_peers": True,
        },
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert recorded["restrict"][-1]["send_photos"] is True
    assert recorded["restrict"][-1]["send_reactions"] is True
    assert recorded["restrict"][-1]["edit_rank"] is True
    assert recorded["restrict"][-1]["manage_linked_peers"] is True

    # HTTP bots/add
    r = client.post(
        "/telegram/bots/add",
        json={
            "chat_id": -100500,
            "bot": "@helper_bot",
            "as_admin": True,
            "manage_direct_messages": True,
            "manage_linked_peers": True,
        },
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert recorded["bot_promote"][-1]["manage_direct_messages"] is True
    assert recorded["bot_promote"][-1]["manage_linked_peers"] is True

    # HTTP chats/default-rights
    r = client.post(
        "/telegram/chats/default-rights",
        json={
            "chat_id": -100500,
            "allow_send_reactions": False,
            "allow_edit_rank": False,
            "allow_manage_linked_peers": True,
        },
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert recorded["default_rights"][-1]["allowed"] == {
        "send_reactions": False,
        "edit_rank": False,
        "manage_linked_peers": True,
    }

    # MCP checks
    mcp = FastMCP("test")
    register_telegram_tools(mcp, lambda: app.state)

    async def _run_mcp() -> None:
        await mcp.call_tool(
            "telegram_members_promote",
            {"chat_id": -100500, "user": "@member_one", "edit_stories": True},
        )
        await mcp.call_tool(
            "telegram_members_restrict",
            {
                "chat_id": -100500,
                "user": "@member_one",
                "restrict_send_voices": True,
                "restrict_send_reactions": True,
            },
        )
        await mcp.call_tool(
            "telegram_bots_add",
            {"chat_id": -100500, "bot": "@helper_bot", "as_admin": True, "delete_stories": True},
        )
        await mcp.call_tool(
            "telegram_chats_default_rights",
            {"chat_id": -100500, "allow_send_reactions": False, "allow_edit_rank": True},
        )

    asyncio.run(_run_mcp())
    assert recorded["promote"][-1]["edit_stories"] is True
    assert recorded["restrict"][-1]["send_voices"] is True
    assert recorded["restrict"][-1]["send_reactions"] is True
    assert recorded["bot_promote"][-1]["delete_stories"] is True
    assert recorded["default_rights"][-1]["allowed"] == {
        "send_reactions": False,
        "edit_rank": True,
    }

    # CLI checks
    class _DummyMgr:
        async def disconnect(self) -> None:
            return None

    class _DummyResolver:
        async def resolve(self, ref: str | int) -> ResolvedEntity:
            return ResolvedEntity(chat_id=-100500, title=str(ref), kind="supergroup")

    async def _open_members() -> tuple[Any, Any]:
        return member_be, None

    async def _open_bots() -> tuple[Any, Any, Any, Any]:
        return bot_be, None, _DummyResolver(), None

    async def _open_chats() -> tuple[Any, Any, Any]:
        return chat_be, None, _DummyResolver()

    monkeypatch.setattr(
        cli_main,
        "_build_member_backends",
        lambda _p: (cfg, _DummyMgr(), store, _open_members),
    )
    monkeypatch.setattr(
        cli_main,
        "_build_bot_backends",
        lambda _p: (cfg, _DummyMgr(), _open_bots),
    )
    monkeypatch.setattr(
        cli_main,
        "_build_chat_manage_backends",
        lambda _p: (cfg, _DummyMgr(), _open_chats),
    )

    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        [
            "members",
            "promote",
            "--chat-id",
            "-100500",
            "--user",
            "@member_one",
            "--post-stories",
            "--manage-ranks",
        ],
    )
    assert res.exit_code == 0, res.output
    assert recorded["promote"][-1]["post_stories"] is True
    assert recorded["promote"][-1]["manage_ranks"] is True

    res = runner.invoke(
        cli_main.app,
        [
            "members",
            "restrict",
            "--chat-id",
            "-100500",
            "--user",
            "@member_one",
            "--restrict-photos",
            "--restrict-reactions",
            "--restrict-edit-rank",
        ],
    )
    assert res.exit_code == 0, res.output
    assert recorded["restrict"][-1]["send_photos"] is True
    assert recorded["restrict"][-1]["send_reactions"] is True
    assert recorded["restrict"][-1]["edit_rank"] is True

    res = runner.invoke(
        cli_main.app,
        [
            "bots",
            "add",
            "--chat-id",
            "-100500",
            "--bot",
            "@helper_bot",
            "--as-admin",
            "--manage-welcome-messages",
        ],
    )
    assert res.exit_code == 0, res.output
    assert recorded["bot_promote"][-1]["manage_welcome_messages"] is True

    res = runner.invoke(
        cli_main.app,
        [
            "chats",
            "default-rights",
            "--chat-id",
            "-100500",
            "--block-send-reactions",
            "--allow-edit-rank",
            "--block-manage-linked-peers",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["allow"] == {
        "send_reactions": False,
        "edit_rank": True,
        "manage_linked_peers": False,
    }

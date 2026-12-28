"""Offline unit & surface tests for basic group (InputPeerChat) fallbacks and
``chats migrate-to-supergroup``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.bots.telethon_backend import TelethonBotBackend
from telegram_assistant.chats import (
    MigrateChatResult,
    migrate_chat_to_supergroup,
)
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.groups.telethon_backend import TelethonGroupBackend
from telegram_assistant.members import (
    BulkMemberRemoveItem,
    BulkMemberRemoveRequest,
    bulk_remove_members,
)
from telegram_assistant.members.telethon_backend import TelethonMemberBackend
from telegram_assistant.persistence import OperationStatus, OperationStore
from telegram_assistant.worker import WorkerQueue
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
        return ResolvedEntity(chat_id=self._mapping[key], title=key, kind="basic_group")


class _BasicGroupTelethonClient:
    """Fake Telethon client returning InputPeerChat / InputPeerChannel / InputPeerUser."""

    def __init__(
        self,
        *,
        peers: dict[Any, Any],
        responses: dict[str, Any] | None = None,
    ) -> None:
        self._peers = peers
        self._responses = responses or {}
        self.requests: list[Any] = []

    async def get_input_entity(self, ref: Any) -> Any:
        if ref in self._peers:
            return self._peers[ref]
        raise ValueError(f"unexpected entity ref {ref!r}")

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        name = type(request).__name__
        if name in self._responses:
            return self._responses[name]
        return SimpleNamespace(missing_invitees=[])


# ---------------------------------------------------------------------------
# 1. Basic group (InputPeerChat) Telethon backend fallbacks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_members_backend_basic_group_promote_demote_add_remove_and_reject_restrict_unban() -> None:
    from telethon.tl import functions, types

    basic_peer = types.InputPeerChat(chat_id=4200)
    user_peer = types.InputPeerUser(user_id=9001, access_hash=12345)
    client = _BasicGroupTelethonClient(
        peers={-4200: basic_peer, "@member_one": user_peer}
    )
    backend = TelethonMemberBackend(client)

    # promote -> EditChatAdminRequest(is_admin=True)
    await backend.promote_admin(chat_id=-4200, user="@member_one")
    assert isinstance(client.requests[-1], functions.messages.EditChatAdminRequest)
    assert client.requests[-1].chat_id == 4200
    assert client.requests[-1].user_id == user_peer
    assert client.requests[-1].is_admin is True

    # demote -> EditChatAdminRequest(is_admin=False)
    await backend.demote_admin(chat_id=-4200, user="@member_one")
    assert isinstance(client.requests[-1], functions.messages.EditChatAdminRequest)
    assert client.requests[-1].chat_id == 4200
    assert client.requests[-1].user_id == user_peer
    assert client.requests[-1].is_admin is False

    # add_member -> AddChatUserRequest(fwd_limit=50)
    await backend.add_member(chat_id=-4200, user="@member_one")
    assert isinstance(client.requests[-1], functions.messages.AddChatUserRequest)
    assert client.requests[-1].chat_id == 4200
    assert client.requests[-1].user_id == user_peer
    assert client.requests[-1].fwd_limit == 50

    # ban_member -> DeleteChatUserRequest(revoke_history=False by default)
    await backend.ban_member(chat_id=-4200, user="@member_one")
    assert isinstance(client.requests[-1], functions.messages.DeleteChatUserRequest)
    assert client.requests[-1].chat_id == 4200
    assert client.requests[-1].user_id == user_peer
    assert client.requests[-1].revoke_history is False

    # ban_member with revoke_history=True
    await backend.ban_member(chat_id=-4200, user="@member_one", revoke_history=True)
    assert isinstance(client.requests[-1], functions.messages.DeleteChatUserRequest)
    assert client.requests[-1].revoke_history is True

    # restrict_member -> clear ValueError advising migrate-to-supergroup
    with pytest.raises(ValueError, match="migrate-to-supergroup"):
        await backend.restrict_member(chat_id=-4200, user="@member_one")

    # unban_member -> clear ValueError advising migrate-to-supergroup
    with pytest.raises(ValueError, match="migrate-to-supergroup"):
        await backend.unban_member(chat_id=-4200, user="@member_one")


@pytest.mark.asyncio
async def test_bulk_remove_members_ban_unban_succeeds_on_basic_group(
    tmp_path: Path,
) -> None:
    from telethon.tl import functions, types

    basic_peer = types.InputPeerChat(chat_id=4201)
    user_peer = types.InputPeerUser(user_id=9002, access_hash=54321)
    client = _BasicGroupTelethonClient(
        peers={-4201: basic_peer, "@member_two": user_peer}
    )
    backend = TelethonMemberBackend(client)
    store = OperationStore(tmp_path / "ops.db")

    async def _no_sleep(_seconds: float) -> None:
        return None

    queue = WorkerQueue(store, max_parallel=1, sleep=_no_sleep)
    req = BulkMemberRemoveRequest(
        telegram_chat_id=-4201,
        items=(BulkMemberRemoveItem(user="@member_two"),),
        mode="ban_unban",
        operation_id="op-basic-remove",
    )

    result, op = await bulk_remove_members(
        backend=backend, store=store, queue=queue, request=req
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.removed == 1
    assert result.failed == 0
    assert len(client.requests) == 1
    assert isinstance(client.requests[0], functions.messages.DeleteChatUserRequest)
    assert client.requests[0].chat_id == 4201


@pytest.mark.asyncio
async def test_bots_and_groups_backends_basic_group_fallbacks() -> None:
    from telethon.tl import functions, types

    basic_peer = types.InputPeerChat(chat_id=4300)
    bot_peer = types.InputPeerUser(user_id=8800, access_hash=999)
    client = _BasicGroupTelethonClient(
        peers={-4300: basic_peer, "@helper_bot": bot_peer}
    )

    bot_backend = TelethonBotBackend(client)
    await bot_backend.add_bot(chat_id=-4300, bot_ref="@helper_bot")
    assert isinstance(client.requests[-1], functions.messages.AddChatUserRequest)
    assert client.requests[-1].chat_id == 4300
    assert client.requests[-1].user_id == bot_peer
    assert client.requests[-1].fwd_limit == 50

    await bot_backend.promote_admin(chat_id=-4300, user="@helper_bot")
    assert isinstance(client.requests[-1], functions.messages.EditChatAdminRequest)
    assert client.requests[-1].chat_id == 4300
    assert client.requests[-1].is_admin is True

    group_backend = TelethonGroupBackend(client)
    await group_backend.set_title(chat_id=-4300, title="Renamed Basic Group")
    assert isinstance(client.requests[-1], functions.messages.EditChatTitleRequest)
    assert client.requests[-1].chat_id == 4300
    assert client.requests[-1].title == "Renamed Basic Group"

    await group_backend.add_member(chat_id=-4300, user="@helper_bot")
    assert isinstance(client.requests[-1], functions.messages.AddChatUserRequest)
    assert client.requests[-1].fwd_limit == 50

    await group_backend.promote_admin(chat_id=-4300, user="@helper_bot")
    assert isinstance(client.requests[-1], functions.messages.EditChatAdminRequest)
    assert client.requests[-1].is_admin is True

    await group_backend.demote_admin(chat_id=-4300, user="@helper_bot")
    assert isinstance(client.requests[-1], functions.messages.EditChatAdminRequest)
    assert client.requests[-1].is_admin is False


# ---------------------------------------------------------------------------
# 2. chats migrate-to-supergroup (service, Telethon backend, HTTP, CLI, MCP)
# ---------------------------------------------------------------------------


class _FakeMigrateBackend:
    def __init__(self, new_chat_id: int = -100777888999) -> None:
        self.new_chat_id = new_chat_id
        self.calls: list[int] = []

    async def migrate_to_supergroup(self, *, chat_id: int) -> int:
        self.calls.append(chat_id)
        return self.new_chat_id


@pytest.mark.asyncio
async def test_migrate_chat_to_supergroup_service_access_dry_run_and_apply() -> None:
    backend = _FakeMigrateBackend(new_chat_id=-100555444)

    with pytest.raises(AccessDenied):
        await migrate_chat_to_supergroup(
            -4200,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["read"]),
        )

    dry = await migrate_chat_to_supergroup(
        -4200,
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        authorizer=_auth(["write"]),
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(dry, command="chats.migrate_to_supergroup")
    assert dry["resolved"]["chat_id"] == -4200
    assert dry["resolved"]["force"] is False
    assert any("irreversible" in w.lower() for w in dry["warnings"])
    assert any("force=true" in w.lower() for w in dry["warnings"])
    assert backend.calls == []

    with pytest.raises(ValueError, match="force=True"):
        await migrate_chat_to_supergroup(
            -4200,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["write"]),
        )
    assert backend.calls == []

    res = await migrate_chat_to_supergroup(
        -4200,
        force=True,
        backend=backend,  # type: ignore[arg-type]
        authorizer=_auth(["write"]),
    )
    assert isinstance(res, MigrateChatResult)
    assert res.chat_id == -4200
    assert res.new_chat_id == -100555444
    assert res.migrated is True
    assert res.status == "migrated"
    assert backend.calls == [-4200]


@pytest.mark.asyncio
async def test_telethon_backend_migrate_to_supergroup_extracts_channel_and_rejects_non_basic() -> None:
    from telethon.tl import functions, types

    old_chat = SimpleNamespace(id=4200, deactivated=True, title="Legacy")
    new_channel = types.Channel(
        id=987654321,
        title="Legacy",
        photo=types.ChatPhotoEmpty(),
        date=None,
        megagroup=True,
        access_hash=111,
    )
    updates = SimpleNamespace(chats=[old_chat, new_channel])

    client = _BasicGroupTelethonClient(
        peers={
            -4200: types.InputPeerChat(chat_id=4200),
            -100987654321: types.InputPeerChannel(channel_id=987654321, access_hash=111),
            777: types.InputPeerUser(user_id=777, access_hash=222),
        },
        responses={"MigrateChatRequest": updates},
    )
    backend = TelethonChatManageBackend(client)

    new_id = await backend.migrate_to_supergroup(chat_id=-4200)
    assert new_id == -100987654321
    assert isinstance(client.requests[-1], functions.messages.MigrateChatRequest)
    assert client.requests[-1].chat_id == 4200

    with pytest.raises(ValueError, match="already a supergroup"):
        await backend.migrate_to_supergroup(chat_id=-100987654321)

    with pytest.raises(ValueError, match="basic group"):
        await backend.migrate_to_supergroup(chat_id=777)


def test_http_and_cli_and_mcp_migrate_to_supergroup(
    monkeypatch: pytest.MonkeyPatch, minimal_config_yaml: str, tmp_path: Path
) -> None:
    import asyncio

    from mcp.server.fastmcp import FastMCP

    from telegram_assistant.cli import main as cli_main
    from telegram_assistant.config.loader import load_config_from_text
    from telegram_assistant.http_api.app import create_app
    from telegram_assistant.http_api.mcp.tools import register_telegram_tools

    backend = _FakeMigrateBackend(new_chat_id=-100333222111)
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

    # HTTP dry-run + missing force -> 400 + live with force=True
    r_dry = http_client.post(
        "/telegram/chats/migrate-to-supergroup",
        json={"chat_id": -4200, "dry_run": True},
        headers=hdr,
    )
    assert r_dry.status_code == 200, r_dry.text
    assert r_dry.json()["dry_run"] is True

    r_no_force = http_client.post(
        "/telegram/chats/migrate-to-supergroup",
        json={"chat_id": -4200},
        headers=hdr,
    )
    assert r_no_force.status_code == 400, r_no_force.text

    r_live = http_client.post(
        "/telegram/chats/migrate-to-supergroup",
        json={"chat_id": -4200, "force": True},
        headers=hdr,
    )
    assert r_live.status_code == 200, r_live.text
    assert r_live.json()["new_chat_id"] == -100333222111
    assert r_live.json()["migrated"] is True

    # MCP tool: fails without force=True, succeeds with force=True
    mcp = FastMCP("test")
    register_telegram_tools(mcp, lambda: app.state)

    async def _run_mcp_no_force() -> dict[str, Any]:
        _content, structured = await mcp.call_tool(
            "telegram_chats_migrate_to_supergroup", {"chat_id": -4200}
        )
        return dict(structured)

    with pytest.raises(Exception, match="force=True"):
        asyncio.run(_run_mcp_no_force())

    async def _run_mcp() -> dict[str, Any]:
        _content, structured = await mcp.call_tool(
            "telegram_chats_migrate_to_supergroup", {"chat_id": -4200, "force": True}
        )
        return dict(structured)

    mcp_res = asyncio.run(_run_mcp())
    assert mcp_res["new_chat_id"] == -100333222111

    # CLI command
    class _DummyMgr:
        async def disconnect(self) -> None:
            return None

    async def _open() -> tuple[Any, Any, Any]:
        return backend, None, _FakeResolver({"Legacy": -4200})

    monkeypatch.setattr(
        cli_main,
        "_build_chat_manage_backends",
        lambda _cfg_path: (cfg, _DummyMgr(), _open),
    )

    runner = CliRunner()
    res_dry = runner.invoke(
        cli_main.app,
        ["chats", "migrate-to-supergroup", "--chat-id", "-4200", "--dry-run"],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert json.loads(res_dry.output)["dry_run"] is True

    res_no_force = runner.invoke(
        cli_main.app,
        ["chats", "migrate-to-supergroup", "--chat-id", "-4200"],
    )
    assert res_no_force.exit_code == 2

    res_live = runner.invoke(
        cli_main.app,
        ["chats", "migrate-to-supergroup", "--chat-id", "-4200", "--force"],
    )
    assert res_live.exit_code == 0, res_live.output
    assert json.loads(res_live.output)["new_chat_id"] == -100333222111

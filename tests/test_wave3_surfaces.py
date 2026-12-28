"""Offline integration tests for Wave 3 CLI, HTTP, --role, and MCP surfaces."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from typer.testing import CliRunner

import telegram_assistant.cli.main as cli_main
from telegram_assistant.bots import BotInfo
from telegram_assistant.chats import AdminLogEntry
from telegram_assistant.cli.main import app as cli_app
from telegram_assistant.config import load_config_from_text
from telegram_assistant.http_api import create_app
from telegram_assistant.http_api.mcp.tools import register_telegram_tools
from telegram_assistant.invites import (
    DeleteRevokedInvitesResult,
    HandleAllJoinRequestsResult,
    InviteImporterInfo,
    InviteLinkInfo,
)
from telegram_assistant.members import Participant
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.accounts import AccountRegistry
from telegram_assistant.telegram_client.errors import (
    AccountFrozenError,
    BudgetExceededError,
)
from telegram_assistant.topics import TopicSummary

AUTH = {"Authorization": "Bearer secret_token"}


# ---------------------------------------------------------------------------
# Offline fakes
# ---------------------------------------------------------------------------


class FakeBotBackend:
    def __init__(self) -> None:
        self.infos: dict[str, BotInfo] = {
            "@planfix_bot": BotInfo(
                user_id=9001, username="planfix_bot", first_name="Planfix", is_bot=True
            ),
            "@human_user": BotInfo(
                user_id=9002, username="human_user", first_name="Human", is_bot=False
            ),
        }
        self.added: list[dict[str, Any]] = []
        self.promoted: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []
        self.deleted: list[dict[str, Any]] = []
        self.reply_text = "Task #123 linked successfully"
        self.raise_on_add: Exception | None = None

    async def resolve_bot_info(self, bot_ref: str | int) -> BotInfo:
        key = str(bot_ref).lower()
        if not key.startswith("@") and not key.lstrip("-").isdigit():
            key = f"@{key}"
        return self.infos.get(
            key,
            BotInfo(user_id=9999, username=key.lstrip("@"), first_name="Bot", is_bot=True),
        )

    async def add_bot(
        self,
        *,
        chat_id: int,
        bot_ref: str | int,
        start_param: str | None = None,
    ) -> None:
        if self.raise_on_add is not None:
            raise self.raise_on_add
        self.added.append(
            {"chat_id": chat_id, "bot_ref": bot_ref, "start_param": start_param}
        )

    async def promote_admin(self, **kwargs: Any) -> None:
        self.promoted.append(dict(kwargs))

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        topic_id: int | None = None,
    ) -> int:
        msg_id = 100 + len(self.sent) + 1
        self.sent.append(
            {"id": msg_id, "chat_id": chat_id, "text": text, "topic_id": topic_id}
        )
        return msg_id

    async def get_recent_messages(
        self,
        *,
        chat_id: int,
        limit: int = 20,
        topic_id: int | None = None,
    ) -> list[dict[str, Any]]:
        if not self.sent:
            return []
        last = self.sent[-1]
        return [
            {
                "id": last["id"] + 1,
                "sender_username": "planfix_bot",
                "reply_to_msg_id": last["id"],
                "text": self.reply_text,
            }
        ]

    async def delete_messages(
        self,
        *,
        chat_id: int,
        message_ids: list[int] | tuple[int, ...],
    ) -> None:
        self.deleted.append({"chat_id": chat_id, "message_ids": list(message_ids)})


class FakeMemberBackend:
    def __init__(self) -> None:
        self.promoted: list[dict[str, Any]] = []

    async def promote_admin(self, **kwargs: Any) -> None:
        self.promoted.append(dict(kwargs))

    async def demote_admin(self, **kwargs: Any) -> None:
        pass

    async def restrict_member(self, **kwargs: Any) -> None:
        pass

    async def unban_member(self, **kwargs: Any) -> None:
        pass

    async def add_member(self, **kwargs: Any) -> None:
        pass


class FakeGroupBackend:
    def __init__(self) -> None:
        self.added: list[tuple[int, str]] = []
        self.promoted: list[dict[str, Any]] = []

    async def chat_exists(self, *, chat_id: int) -> bool:
        return True

    async def add_member(self, *, chat_id: int, user: str) -> None:
        self.added.append((chat_id, user))

    async def promote_admin(self, **kwargs: Any) -> None:
        self.promoted.append(dict(kwargs))

    async def get_participant(self, *, chat_id: int, user: str) -> Participant | None:
        return None


class FakeChatManageBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get_chat_about(self, *, chat_id: int) -> str | None:
        return "old"

    async def edit_chat_about(self, *, chat_id: int, about: str) -> None:
        self.calls.append(("edit_chat_about", {"chat_id": chat_id, "about": about}))

    async def leave_chat(self, *, chat_id: int) -> None:
        self.calls.append(("leave_chat", {"chat_id": chat_id}))

    async def set_slowmode(self, *, chat_id: int, seconds: int) -> None:
        self.calls.append(("set_slowmode", {"chat_id": chat_id, "seconds": seconds}))

    async def set_noforwards(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_noforwards", {"chat_id": chat_id, "enabled": enabled}))

    async def set_hidden_prehistory(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_hidden_prehistory", {"chat_id": chat_id, "enabled": enabled})
        )

    async def set_participants_hidden(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_participants_hidden", {"chat_id": chat_id, "enabled": enabled})
        )

    async def set_antispam(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_antispam", {"chat_id": chat_id, "enabled": enabled}))

    async def set_join_to_send(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_join_to_send", {"chat_id": chat_id, "enabled": enabled})
        )

    async def set_join_request(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_join_request", {"chat_id": chat_id, "enabled": enabled})
        )

    async def set_forum_enabled(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_forum_enabled", {"chat_id": chat_id, "enabled": enabled})
        )

    async def set_default_banned_rights(
        self, *, chat_id: int, allowed: dict[str, bool]
    ) -> dict[str, bool]:
        self.calls.append(
            (
                "set_default_banned_rights",
                {"chat_id": chat_id, "allowed": dict(allowed)},
            )
        )
        return dict(allowed)

    async def set_chat_archived(self, *, chat_id: int, archived: bool) -> None:
        self.calls.append(
            ("set_chat_archived", {"chat_id": chat_id, "archived": archived})
        )

    async def get_admin_log(
        self, *, chat_id: int, query: str = "", limit: int = 50
    ) -> list[AdminLogEntry]:
        self.calls.append(
            ("get_admin_log", {"chat_id": chat_id, "query": query, "limit": limit})
        )
        return [
            AdminLogEntry(
                id=77,
                date=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
                user_id=501,
                username="boss",
                action_type="ChannelAdminLogEventActionChangeTitle",
                summary="Title changed",
            )
        ]


class FakeTopicBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_topics(
        self, *, chat_id: int, query: str | None = None, limit: int = 100
    ) -> list[TopicSummary]:
        return [
            TopicSummary(topic_id=10, title="Support"),
            TopicSummary(topic_id=20, title="Billing"),
        ]

    async def set_general_topic_hidden(self, *, chat_id: int, hidden: bool) -> None:
        self.calls.append(
            ("set_general_topic_hidden", {"chat_id": chat_id, "hidden": hidden})
        )

    async def edit_topic(
        self,
        *,
        chat_id: int,
        topic_id: int,
        title: str | None = None,
        icon_emoji_id: int | None = None,
        closed: bool | None = None,
        hidden: bool | None = None,
    ) -> None:
        self.calls.append(
            (
                "edit_topic",
                {
                    "chat_id": chat_id,
                    "topic_id": topic_id,
                    "title": title,
                    "icon_emoji_id": icon_emoji_id,
                    "closed": closed,
                    "hidden": hidden,
                },
            )
        )


class FakeInviteBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get_primary_invite_link(self, *, chat_id: int) -> InviteLinkInfo:
        self.calls.append(("get_primary_invite_link", {"chat_id": chat_id}))
        return InviteLinkInfo(
            link="https://t.me/+PRIMARY123",
            permanent=True,
            revoked=False,
            usage=3,
        )

    async def list_invite_links(
        self,
        *,
        chat_id: int,
        revoked: bool = False,
        limit: int = 50,
        admin_ref: str | int | None = None,
        all_admins: bool = False,
    ) -> list[InviteLinkInfo]:
        self.calls.append(
            (
                "list_invite_links",
                {
                    "chat_id": chat_id,
                    "revoked": revoked,
                    "limit": limit,
                    "admin_ref": admin_ref,
                    "all_admins": all_admins,
                },
            )
        )
        return [
            InviteLinkInfo(
                link="https://t.me/+LINK1",
                title="Admin Link",
                revoked=revoked,
                admin_id=501,
            )
        ]

    async def list_invite_importers(
        self,
        *,
        chat_id: int,
        link: str | None = None,
        limit: int = 50,
    ) -> list[InviteImporterInfo]:
        self.calls.append(
            (
                "list_invite_importers",
                {"chat_id": chat_id, "link": link, "limit": limit},
            )
        )
        return [
            InviteImporterInfo(
                user_id=701,
                username="joined_user",
                first_name="Joined",
                date=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
                requested=False,
                approved_by=501,
            )
        ]

    async def delete_revoked_invite_links(
        self,
        *,
        chat_id: int,
        admin_ref: str | int | None = None,
    ) -> DeleteRevokedInvitesResult:
        self.calls.append(
            (
                "delete_revoked_invite_links",
                {"chat_id": chat_id, "admin_ref": admin_ref},
            )
        )
        return DeleteRevokedInvitesResult(
            chat_id=chat_id,
            admin_ref=admin_ref,
            deleted=True,
        )

    async def handle_all_join_requests(
        self,
        *,
        chat_id: int,
        approved: bool,
        link: str | None = None,
    ) -> HandleAllJoinRequestsResult:
        self.calls.append(
            (
                "handle_all_join_requests",
                {"chat_id": chat_id, "approved": approved, "link": link},
            )
        )
        return HandleAllJoinRequestsResult(
            chat_id=chat_id,
            approved=approved,
            status="approved" if approved else "declined",
            link=link,
        )


class _DummyManager:
    _client = None

    async def disconnect(self) -> None:
        pass


class _DummyResolver:
    async def resolve(self, ref: str | int):
        from telegram_assistant.entities import ResolvedEntity

        return ResolvedEntity(chat_id=-100999, kind="supergroup", title=str(ref))


# ---------------------------------------------------------------------------
# HTTP tests
# ---------------------------------------------------------------------------


def _build_wave3_app(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    extra_telegram: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    raw = yaml.safe_load(minimal_config_yaml)
    if extra_telegram:
        raw["telegram"].update(extra_telegram)
    config = load_config_from_text(yaml.safe_dump(raw))
    bot_backend = FakeBotBackend()
    member_backend = FakeMemberBackend()
    group_backend = FakeGroupBackend()
    chat_backend = FakeChatManageBackend()
    topic_backend = FakeTopicBackend()
    invite_backend = FakeInviteBackend()
    store = OperationStore(tmp_path / "ops.db")

    app = create_app(
        config,
        database_path=tmp_path / "ops.db",
        operation_store=store,
        bot_backend_factory=lambda _req: bot_backend,
        member_backend_factory=lambda _req: member_backend,
        group_backend_factory=lambda _req: group_backend,
        chat_manage_backend_factory=lambda _req: chat_backend,
        topic_backend_factory=lambda _req: topic_backend,
        invite_backend_factory=lambda _req: invite_backend,
    )
    return app, {
        "bot": bot_backend,
        "member": member_backend,
        "group": group_backend,
        "chat": chat_backend,
        "topic": topic_backend,
        "invite": invite_backend,
        "store": store,
    }


def test_http_bots_add_bind_and_error_mapping(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    app, fakes = _build_wave3_app(
        minimal_config_yaml, tmp_path, extra_telegram={"invite_only": True}
    )
    client = TestClient(app)

    # Dry-run bots add
    resp = client.post(
        "/telegram/bots/add",
        headers=AUTH,
        json={
            "chat_id": -100500,
            "bot": "@planfix_bot",
            "start_param": "init",
            "as_admin": True,
            "add_admins": True,
            "rank": "helper",
            "dry_run": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "dry_run"
    assert fakes["bot"].added == []

    # Live bots add with start_param + as_admin
    resp = client.post(
        "/telegram/bots/add",
        headers=AUTH,
        json={
            "chat_id": -100500,
            "bot": "@planfix_bot",
            "start_param": "init",
            "as_admin": True,
            "delete_messages": False,
            "rank": "helper",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["added"] is True
    assert data["promoted"] is True
    assert data["rank"] == "helper"
    assert fakes["bot"].added[0]["start_param"] == "init"
    assert fakes["bot"].promoted[0]["delete_messages"] is False

    # invite_only rejects non-bot human -> 422
    resp = client.post(
        "/telegram/bots/add",
        headers=AUTH,
        json={"chat_id": -100500, "bot": "@human_user"},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "invite_only_violation"

    # BudgetExceededError -> 429
    fakes["bot"].raise_on_add = BudgetExceededError(
        scope="bots", window="daily", limit=5, retry_after_seconds=120.0
    )
    resp = client.post(
        "/telegram/bots/add",
        headers=AUTH,
        json={"chat_id": -100500, "bot": "@planfix_bot"},
    )
    assert resp.status_code == 429
    assert resp.json()["detail"]["error"] == "budget_exceeded"

    # AccountSafetyError -> 503 and records quarantine
    fakes["bot"].raise_on_add = AccountFrozenError("FROZEN_METHOD_INVALID")
    resp = client.post(
        "/telegram/bots/add",
        headers=AUTH,
        json={"chat_id": -100500, "bot": "@planfix_bot"},
    )
    assert resp.status_code == 503
    assert resp.json()["detail"]["error"] == "account_frozen"
    fakes["bot"].raise_on_add = None

    # Active quarantine blocks subsequent mutating calls until cleared
    blocked = client.post(
        "/telegram/bots/bind",
        headers=AUTH,
        json={"chat_id": -100500, "command": "/task 123"},
    )
    assert blocked.status_code == 503
    assert blocked.json()["error"] == "account_quarantined"
    if getattr(app.state, "rate_gate_store", None) is not None:
        app.state.rate_gate_store.clear_quarantine("default")
    app.state.account_runtime.registry.clear_quarantine("default")

    # Live bots bind with topic_name + cleanup
    resp = client.post(
        "/telegram/bots/bind",
        headers=AUTH,
        json={
            "chat_id": -100500,
            "command": "/task 123",
            "topic_name": "Support",
            "bot": "@planfix_bot",
            "wait_seconds": 0.1,
            "cleanup": True,
        },
    )
    assert resp.status_code == 200, resp.text
    bind_data = resp.json()
    assert bind_data["topic_id"] == 10
    assert bind_data["reply_received"] is True
    assert bind_data["cleaned_up"] is True


def test_http_members_promote_and_groups_backfill_bots(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    app, fakes = _build_wave3_app(
        minimal_config_yaml,
        tmp_path,
        extra_telegram={"reserve_members": ["@planfix_bot"]},
    )
    client = TestClient(app)

    resp = client.post(
        "/telegram/members/promote",
        headers=AUTH,
        json={
            "chat_id": -100500,
            "user": "@lead_user",
            "add_admins": True,
            "delete_messages": False,
            "rank": "Lead",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["action"] == "promoted"
    assert fakes["member"].promoted[0]["add_admins"] is True
    assert fakes["member"].promoted[0]["delete_messages"] is False
    assert fakes["member"].promoted[0]["rank"] == "Lead"

    resp = client.post(
        "/telegram/groups/backfill-bots",
        headers=AUTH,
        json={"chat_ids": [-100500], "as_admin": True, "dry_run": False},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["chats_checked"] == 1
    assert payload["added_and_promoted"] == 1
    assert fakes["group"].added == [(-100500, "@planfix_bot")]


def test_http_chats_topics_and_invites_wave3_routes(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    app, fakes = _build_wave3_app(minimal_config_yaml, tmp_path)
    client = TestClient(app)

    # Extended chats/settings
    resp = client.post(
        "/telegram/chats/settings",
        headers=AUTH,
        json={
            "chat_id": -100500,
            "participants_hidden": True,
            "antispam": True,
            "join_to_send": True,
            "join_request": False,
            "forum_enabled": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert set(resp.json()["applied"]) == {
        "participants_hidden",
        "antispam",
        "join_to_send",
        "join_request",
        "forum_enabled",
    }

    # chats/default-rights
    resp = client.post(
        "/telegram/chats/default-rights",
        headers=AUTH,
        json={
            "chat_id": -100500,
            "allow_send_messages": True,
            "allow_send_media": False,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["allow"] == {
        "send_messages": True,
        "send_media": False,
    }

    # chats/archive
    resp = client.post(
        "/telegram/chats/archive",
        headers=AUTH,
        json={"chat_id": -100500, "archived": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["archived"] is True

    # chats/admin-log
    resp = client.get(
        "/telegram/chats/admin-log",
        headers=AUTH,
        params={"chat_id": -100500, "query": "title", "limit": 10},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["count"] == 1
    assert resp.json()["events"][0]["id"] == 77

    # topics/toggle-general & topics/edit
    resp = client.post(
        "/telegram/topics/toggle-general",
        headers=AUTH,
        json={"chat_id": -100500, "hidden": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["hidden"] is True

    resp = client.post(
        "/telegram/topics/edit",
        headers=AUTH,
        json={"chat_id": -100500, "topic_id": 10, "title": "Desk", "icon_emoji_id": 555},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["icon_emoji_id"] == 555

    # invites/primary, invites/list with admin & all_admins, importers, delete-revoked, handle-all
    resp = client.get(
        "/telegram/invites/primary", headers=AUTH, params={"chat_id": -100500}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["link"] == "https://t.me/+PRIMARY123"

    resp = client.get(
        "/telegram/invites/list",
        headers=AUTH,
        params={"chat_id": -100500, "all_admins": True},
    )
    assert resp.status_code == 200, resp.text
    assert fakes["invite"].calls[-1][1]["all_admins"] is True

    resp = client.get(
        "/telegram/invites/list",
        headers=AUTH,
        params={"chat_id": -100500, "admin": "@boss", "all_admins": True},
    )
    assert resp.status_code == 400

    resp = client.get(
        "/telegram/invites/importers",
        headers=AUTH,
        params={"chat_id": -100500, "limit": 20},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["count"] == 1
    assert resp.json()["importers"][0]["user_id"] == 701

    resp = client.post(
        "/telegram/invites/delete-revoked",
        headers=AUTH,
        json={"chat_id": -100500, "admin": "@boss", "dry_run": False},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] is True

    resp = client.post(
        "/telegram/invites/requests/handle-all",
        headers=AUTH,
        json={"chat_id": -100500, "approved": True, "dry_run": False},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["approved"] is True


@pytest.mark.asyncio
async def test_http_bots_account_runtime_dispatch(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        aid: {**raw["telegram"], "session_path": str(tmp_path / aid / "session")}
        for aid in ("primary", "reserve")
    }
    raw["roles"] = {"worker": ["primary", "reserve"]}
    config = load_config_from_text(yaml.safe_dump(raw))
    application = create_app(config, database_path=tmp_path / "shared.db")

    class Client:
        def __init__(self, path, *args, **kwargs):
            self.path = path

        async def connect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def disconnect(self):
            pass

    runtime = application.state.account_runtime
    runtime.registry = AccountRegistry(config, client_factory=Client)
    primary_state = await runtime.get_state("primary", connect=False)
    fake_bot = FakeBotBackend()
    primary_state.bot_backend_factory = lambda _req: fake_bot

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/telegram/bots/add",
            headers={
                **AUTH,
                "X-Telegram-Role": "worker",
                "X-Telegram-Request-ID": "bot-add-1",
            },
            json={"chat_id": -100500, "bot": "@planfix_bot", "dry_run": True},
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["X-Telegram-Account"] == "primary"
        assert resp.json()["status"] == "dry_run"
    await runtime.disconnect()


# ---------------------------------------------------------------------------
# CLI + --role tests
# ---------------------------------------------------------------------------


def test_cli_wave3_commands(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.yml"
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["reserve_members"] = ["@planfix_bot"]
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    config = load_config_from_text(cfg_path.read_text(encoding="utf-8"))

    bot_backend = FakeBotBackend()
    member_backend = FakeMemberBackend()
    group_backend = FakeGroupBackend()
    chat_backend = FakeChatManageBackend()
    topic_backend = FakeTopicBackend()
    invite_backend = FakeInviteBackend()
    store = OperationStore(tmp_path / "cli_ops.db")

    async def _open_bot():
        return bot_backend, None, _DummyResolver(), topic_backend

    async def _open_member():
        return member_backend, None

    async def _open_group():
        return group_backend, None

    async def _open_chat():
        return chat_backend, None, _DummyResolver()

    async def _open_topic():
        return topic_backend, None

    async def _open_invite():
        return invite_backend, None, _DummyResolver()

    monkeypatch.setattr(
        cli_main, "_build_bot_backends", lambda _p: (config, _DummyManager(), _open_bot)
    )
    monkeypatch.setattr(
        cli_main,
        "_build_member_backends",
        lambda _p: (config, _DummyManager(), store, _open_member),
    )
    monkeypatch.setattr(
        cli_main,
        "_build_group_backends",
        lambda _p: (config, _DummyManager(), store, _open_group),
    )
    monkeypatch.setattr(
        cli_main,
        "_build_chat_manage_backends",
        lambda _p: (config, _DummyManager(), _open_chat),
    )
    monkeypatch.setattr(
        cli_main,
        "_build_topic_backends",
        lambda _p: (config, _DummyManager(), store, _open_topic),
    )
    monkeypatch.setattr(
        cli_main,
        "_build_invite_backends",
        lambda _p: (config, _DummyManager(), _open_invite),
    )

    runner = CliRunner()
    cases: list[tuple[list[str], str, Any]] = [
        (
            [
                "bots",
                "add",
                "--chat-id",
                "-100500",
                "--bot",
                "@planfix_bot",
                "--as-admin",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "bots.add",
        ),
        (
            [
                "bots",
                "bind",
                "--chat-id",
                "-100500",
                "--command",
                "/task 123",
                "--bot",
                "@planfix_bot",
                "--wait-seconds",
                "0.1",
                "--cleanup",
                "--config",
                str(cfg_path),
            ],
            "cleaned_up",
            True,
        ),
        (
            [
                "members",
                "promote",
                "--chat-id",
                "-100500",
                "--user",
                "@lead_user",
                "--add-admins",
                "--rank",
                "Lead",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "action",
            "would_promote",
        ),
        (
            [
                "groups",
                "backfill-bots",
                "--chat-id",
                "-100500",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "would_change",
            1,
        ),
        (
            [
                "chats",
                "settings",
                "--chat-id",
                "-100500",
                "--antispam",
                "--forum",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "chats.set_settings",
        ),
        (
            [
                "chats",
                "default-rights",
                "--chat-id",
                "-100500",
                "--allow-send-messages",
                "--block-send-media",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "chats.set_default_banned_rights",
        ),
        (
            [
                "chats",
                "archive",
                "--chat-id",
                "-100500",
                "--unarchive",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "chats.set_archived",
        ),
        (
            [
                "chats",
                "admin-log",
                "--chat-id",
                "-100500",
                "--limit",
                "5",
                "--config",
                str(cfg_path),
            ],
            "count",
            1,
        ),
        (
            [
                "topics",
                "toggle-general",
                "--chat-id",
                "-100500",
                "--hidden",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "topics.set_general_hidden",
        ),
        (
            [
                "topics",
                "edit",
                "--chat-id",
                "-100500",
                "--topic-id",
                "10",
                "--icon-emoji-id",
                "555",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "topics.edit",
        ),
        (
            ["invites", "primary", "--chat-id", "-100500", "--config", str(cfg_path)],
            "link",
            "https://t.me/+PRIMARY123",
        ),
        (
            [
                "invites",
                "list",
                "--chat-id",
                "-100500",
                "--all-admins",
                "--config",
                str(cfg_path),
            ],
            "count",
            1,
        ),
        (
            ["invites", "importers", "--chat-id", "-100500", "--config", str(cfg_path)],
            "count",
            1,
        ),
        (
            [
                "invites",
                "delete-revoked",
                "--chat-id",
                "-100500",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "invites.delete_revoked",
        ),
        (
            [
                "invites",
                "handle-all-requests",
                "--chat-id",
                "-100500",
                "--approve",
                "--dry-run",
                "--config",
                str(cfg_path),
            ],
            "command",
            "invites.handle_all_join_requests",
        ),
    ]

    for argv, key, expected in cases:
        result = runner.invoke(cli_app, argv)
        assert result.exit_code == 0, f"argv={argv} output={result.output}"
        parsed = json.loads(result.stdout)
        assert parsed[key] == expected, f"argv={argv} parsed={parsed}"


def test_cli_role_read_write_classification_for_wave3(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        aid: {**raw["telegram"], "session_path": str(tmp_path / aid / "session")}
        for aid in ("primary", "reserve")
    }
    raw["roles"] = {"worker": ["primary", "reserve"]}
    cfg_path = tmp_path / "role_config.yml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    # Mutating Wave 3 command without --request-id must fail before connecting.
    result = CliRunner().invoke(
        cli_app,
        [
            "--role",
            "worker",
            "bots",
            "add",
            "--chat-id",
            "-100500",
            "--bot",
            "@planfix_bot",
            "--config",
            str(cfg_path),
        ],
    )
    assert result.exit_code == 2
    assert "request" in result.output.lower()

    # Read commands are registered in _ROLE_READ_COMMANDS.
    assert ("chats", "admin-log") in cli_main._ROLE_READ_COMMANDS
    assert ("invites", "primary") in cli_main._ROLE_READ_COMMANDS
    assert ("invites", "importers") in cli_main._ROLE_READ_COMMANDS


# ---------------------------------------------------------------------------
# MCP tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_wave3_tools_end_to_end(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    app, _fakes = _build_wave3_app(
        minimal_config_yaml,
        tmp_path,
        extra_telegram={"reserve_members": ["@planfix_bot"]},
    )
    server = FastMCP("test-wave3")
    register_telegram_tools(server, lambda: app.state)

    async def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool = server._tool_manager.get_tool(name)
        assert tool is not None, f"missing MCP tool {name}"
        return await tool.run(args)

    res = await _call(
        "telegram_bots_add",
        {"chat_id": -100500, "bot": "@planfix_bot", "as_admin": True, "rank": "helper"},
    )
    assert res["added"] is True
    assert res["promoted"] is True

    res = await _call(
        "telegram_bots_bind",
        {
            "chat_id": -100500,
            "command": "/task 123",
            "bot": "@planfix_bot",
            "wait_seconds": 0.1,
            "cleanup": True,
        },
    )
    assert res["reply_received"] is True
    assert res["cleaned_up"] is True

    res = await _call(
        "telegram_members_promote",
        {"chat_id": -100500, "user": "@lead_user", "add_admins": True, "rank": "Lead"},
    )
    assert res["action"] == "promoted"

    res = await _call(
        "telegram_groups_backfill_bots",
        {"chat_ids": [-100500], "as_admin": True},
    )
    assert res["added_and_promoted"] == 1

    res = await _call(
        "telegram_chats_settings",
        {"chat_id": -100500, "antispam": True, "forum_enabled": True},
    )
    assert set(res["applied"]) == {"antispam", "forum_enabled"}

    res = await _call(
        "telegram_chats_default_rights",
        {"chat_id": -100500, "allow_send_messages": True, "allow_send_media": False},
    )
    assert res["allow"]["send_media"] is False

    res = await _call("telegram_chats_archive", {"chat_id": -100500, "archived": True})
    assert res["archived"] is True

    res = await _call("telegram_chats_admin_log", {"chat_id": -100500, "limit": 5})
    assert res["count"] == 1

    res = await _call(
        "telegram_topics_toggle_general", {"chat_id": -100500, "hidden": True}
    )
    assert res["hidden"] is True

    res = await _call(
        "telegram_topics_edit",
        {"chat_id": -100500, "topic_id": 10, "icon_emoji_id": 555},
    )
    assert res["icon_emoji_id"] == 555

    res = await _call("telegram_invites_primary", {"chat_id": -100500})
    assert res["link"] == "https://t.me/+PRIMARY123"

    res = await _call(
        "telegram_invites_list", {"chat_id": -100500, "all_admins": True}
    )
    assert res["count"] == 1

    res = await _call("telegram_invites_importers", {"chat_id": -100500})
    assert res["count"] == 1

    res = await _call(
        "telegram_invites_delete_revoked", {"chat_id": -100500, "admin": "@boss"}
    )
    assert res["deleted"] is True

    res = await _call(
        "telegram_invites_handle_all_requests",
        {"chat_id": -100500, "approved": True},
    )
    assert res["approved"] is True

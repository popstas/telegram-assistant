"""Regression tests for surfaces, HTTP/MCP/CLI, multi-account, and watcher runtime audit fixes (items 1-13)."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from telethon.tl import types
from typer.testing import CliRunner

from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import TelegramAccountConfig
from telegram_assistant.entities import AmbiguousEntityError, EntityNotFoundError
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.mcp import configure_mcp_tools
from telegram_assistant.http_api.mcp.tools import McpToolError, _raise_from_exception
from telegram_assistant.members import MemberNotPresentError, MemberPrivacyError
from telegram_assistant.observability.logging import configure_logging
from telegram_assistant.persistence.folder_cache import FolderMembershipCache
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    AccountSelectionError,
)
from telegram_assistant.telegram_client.errors import AccountSafetyError, BudgetExceededError
from telegram_assistant.telegram_client.session import SessionLockError
from telegram_assistant.watcher import (
    WatcherStore,
    WatcherSupervisor,
    WatcherWebhookDispatcher,
    access_fingerprint,
    ensure_account_read_authorizer,
    read_authorized_events,
)
from telegram_assistant.worker.queue import FloodWaitError

AUTH = {"Authorization": "Bearer secret_token"}


# ---------------------------------------------------------------------------
# 1. Unredacted PII / invite links in POST /telegram/groups log
# ---------------------------------------------------------------------------


def test_group_create_uses_structlog_and_omits_pii_and_invite_links(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    class _FakeGroupBackend:
        async def create_supergroup(
            self, *, title: str, about: str | None, enable_topics: bool
        ) -> int:
            return -100999001

        async def add_member(self, *, chat_id: int, user: str) -> None:
            return None

        async def promote_admin(self, *, chat_id: int, user: str) -> None:
            return None

        async def import_contact(
            self, *, phone: str, first_name: str, last_name: str = ""
        ) -> int | None:
            return 777001

        async def create_invite_link(self, *, chat_id: int) -> str:
            return "https://t.me/+CreatedLinkSecret"

        async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
            return None

        async def set_default_permissions(
            self, *, chat_id: int, allow_pin: bool, allow_change_info: bool
        ) -> None:
            return None

        async def send_message(self, *, chat_id: int, text: str) -> int:
            return 1

        async def get_recent_messages(self, *, chat_id: int, limit: int) -> list[dict[str, Any]]:
            return []

        async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
            return None

    config = load_config_from_text(minimal_config_yaml)
    app = create_app(
        config,
        session_manager=None,
        group_backend_factory=lambda _r: _FakeGroupBackend(),
        folder_backend_factory=lambda _r: None,
        operation_store=OperationStore(tmp_path / "ops.db"),
        database_path=tmp_path / "ops.db",
    )

    stream = io.StringIO()
    configure_logging(level="INFO", stream=stream, force=True)
    try:
        client = TestClient(app)
        resp = client.post(
            "/telegram/groups",
            json={
                "title": "Sensitive Client Group",
                "about": "Join via https://t.me/+TopSecretInviteHash999",
                "external_ref": 42,
                "admins": ["@admin_user"],
                "members": ["@member_user"],
                "contacts": [{"phone": "+15550001234", "name": "Secret Contact Name"}],
                "skip_folder": True,
                "skip_reserve": True,
            },
            headers=AUTH,
        )
    finally:
        configure_logging(level="INFO", force=True)

    assert resp.status_code == 200, resp.text
    output = stream.getvalue()
    # Must be emitted through structlog as JSON, not raw stdlib args=...
    assert "args=" not in output

    json_lines = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("{"):
            json_lines.append(json.loads(line))
    group_logs = [rec for rec in json_lines if rec.get("event") == "group_create_request"]
    assert len(group_logs) == 1, f"expected group_create_request structlog entry, got: {output}"
    rec = group_logs[0]
    rendered_rec = json.dumps(rec)
    assert "+15550001234" not in rendered_rec
    assert "Secret Contact Name" not in rendered_rec
    assert "TopSecretInviteHash999" not in rendered_rec
    assert "@member_user" not in rendered_rec
    assert "Sensitive Client Group" not in rendered_rec
    assert rec["path"] == "/telegram/groups"
    assert rec["contacts_count"] == 1
    assert rec["has_about"] is True
    assert rec["skip_folder"] is True


# ---------------------------------------------------------------------------
# 2. Stale/dead TelegramClient & permanently cached offline Authorizer
# ---------------------------------------------------------------------------


def _multi_watcher_config(minimal_config_yaml: str, tmp_path: Path) -> Any:
    from telegram_assistant.config.models import WatcherConfig

    config = load_config_from_text(minimal_config_yaml)
    tg = config.telegram.model_dump()
    tg["session_path"] = str(tmp_path / "acc1.session")
    tg["access"] = {
        "rules": [{"folder": "VIP", "permission": "read"}],
        "folder_cache_ttl": 3600,
    }
    return config.model_copy(
        update={
            "accounts": {"acc1": TelegramAccountConfig.model_validate(tg)},
            "roles": {"watcher": ["acc1"]},
            "watcher": WatcherConfig.model_validate(
                {
                    "enabled": True,
                    "role": "watcher",
                    "mode": "failover",
                    "poll_interval_seconds": 0.05,
                }
            ),
        }
    )


def test_watcher_supervisor_get_authorizer_evicts_on_client_change(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_watcher_config(minimal_config_yaml, tmp_path)
    runtime = SimpleNamespace(registry=AccountRegistry(config))
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    _, effective = runtime.registry.resolve("acc1")

    client_v1 = object()
    client_v2 = object()

    auth1 = supervisor._get_authorizer("acc1", effective, client_v1)
    auth1_again = supervisor._get_authorizer("acc1", effective, client_v1)
    assert auth1 is auth1_again
    assert len(supervisor._authorizers) == 1

    # Reconnect produces a new client object -> must evict old authorizer and rebuild.
    auth2 = supervisor._get_authorizer("acc1", effective, client_v2)
    assert auth2 is not auth1
    assert len(supervisor._authorizers) == 1

    # Resetting memberships must work cleanly with the updated cache key shape.
    supervisor._reset_authorizer_memberships("acc1")


@pytest.mark.asyncio
async def test_ensure_account_read_authorizer_transitions_offline_to_online_and_reconnect(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "journal.db"
    config = _multi_watcher_config(minimal_config_yaml, tmp_path)
    FolderMembershipCache(db_path, account_id="acc1").save({5: ("VIP", {777})}, time.time())
    store = WatcherStore(db_path)

    class _ToggleManager:
        def __init__(self) -> None:
            self.is_connected = False
            self._client: Any = None

        async def cached_state(self, **kwargs: Any) -> Any:
            return SimpleNamespace(authorized=True)

    manager = _ToggleManager()
    runtime = SimpleNamespace(
        registry=AccountRegistry(config),
        get_manager=lambda _acc: manager,
    )
    cached: dict[Any, Any] = {}

    # 1. Offline: gets offline authorizer
    auth_offline = await ensure_account_read_authorizer(
        store=store,
        config=config,
        runtime=runtime,
        account_id="acc1",
        cached_authorizers=cached,
    )
    assert auth_offline is not None
    assert len(cached) == 1

    # 2. Transitions online with client_1: must evict offline entry and return online authorizer
    client_1 = object()
    manager.is_connected = True
    manager._client = client_1
    auth_online_1 = await ensure_account_read_authorizer(
        store=store,
        config=config,
        runtime=runtime,
        account_id="acc1",
        cached_authorizers=cached,
    )
    assert auth_online_1 is not None
    assert auth_online_1 is not auth_offline
    assert len(cached) == 1

    # 3. Same client_1 -> cache hit
    auth_online_1_again = await ensure_account_read_authorizer(
        store=store,
        config=config,
        runtime=runtime,
        account_id="acc1",
        cached_authorizers=cached,
    )
    assert auth_online_1_again is auth_online_1
    assert len(cached) == 1

    # 4. Reconnect with client_2 -> evicts client_1 entry and creates fresh authorizer
    client_2 = object()
    manager._client = client_2
    auth_online_2 = await ensure_account_read_authorizer(
        store=store,
        config=config,
        runtime=runtime,
        account_id="acc1",
        cached_authorizers=cached,
    )
    assert auth_online_2 is not None
    assert auth_online_2 is not auth_online_1
    assert len(cached) == 1


# ---------------------------------------------------------------------------
# 3. Role failover crashes with unhandled SessionLockError (HTTP 500)
# ---------------------------------------------------------------------------


def _two_account_role_config(minimal_config_yaml: str, tmp_path: Path) -> Any:
    config = load_config_from_text(minimal_config_yaml)
    tg = config.telegram.model_dump()
    profiles = {
        name: TelegramAccountConfig.model_validate(
            {**tg, "session_path": str(tmp_path / name / "session.session")}
        )
        for name in ("acc1", "acc2")
    }
    return config.model_copy(
        update={
            "accounts": profiles,
            "roles": {"ops": ["acc1", "acc2"]},
        }
    )


@pytest.mark.asyncio
async def test_role_failover_skips_session_locked_candidate_and_uses_next(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _two_account_role_config(minimal_config_yaml, tmp_path)
    registry = AccountRegistry(config)

    async def probe(account_id: str) -> bool:
        if account_id == "acc1":
            raise SessionLockError("Session is locked by another process")
        return True

    selected = await registry.resolve_role(
        "ops", write=False, database_path=tmp_path / "roles.db", probe=probe
    )
    assert selected == "acc2"


def test_account_dispatch_middleware_handles_session_lock_error_as_503(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _two_account_role_config(minimal_config_yaml, tmp_path)
    app = create_app(config, database_path=tmp_path / "state.db")

    # Case A: All role candidates raise SessionLockError -> role failover returns 503
    async def locked_probe(_account_id: str) -> bool:
        raise SessionLockError("Session lock held by another worker")

    app.state.account_runtime._probe = locked_probe
    client = TestClient(app, raise_server_exceptions=False)
    resp_role = client.get(
        "/telegram/members/list",
        params={"chat_id": -100123},
        headers={**AUTH, "X-Telegram-Role": "ops"},
    )
    assert resp_role.status_code == 503, resp_role.text

    # Case B: Direct SessionLockError bubbling into AccountDispatchMiddleware -> 503 structured error
    async def raise_session_lock(*_args: Any, **_kwargs: Any) -> Any:
        raise SessionLockError("Direct lock error")

    app.state.account_runtime.get_app = raise_session_lock
    resp_direct = client.get(
        "/telegram/members/list",
        params={"chat_id": -100123},
        headers={**AUTH, "X-Telegram-Account": "acc1"},
    )
    assert resp_direct.status_code == 503, resp_direct.text
    detail = resp_direct.json()["detail"]
    assert detail["error"] == "session_locked"


# ---------------------------------------------------------------------------
# 4. Unmapped domain, entity, and rate/safety errors returning HTTP/MCP 500
# ---------------------------------------------------------------------------


def test_chats_settings_maps_entity_not_found_404_and_ambiguous_409(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    class _FakeManageBackend:
        async def set_linked_chat(self, chat_id: int, linked_chat_id: int | None) -> None:
            return None

    class _ErrorResolver:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def resolve(self, _ref: str | int) -> ResolvedEntity:
            raise self._exc

    config = load_config_from_text(minimal_config_yaml)

    app_404 = create_app(
        config,
        session_manager=None,
        chat_manage_backend_factory=lambda _r: _FakeManageBackend(),
        resolver_factory=lambda _r: _ErrorResolver(EntityNotFoundError("no such group")),
        database_path=tmp_path / "s1.db",
    )
    c404 = TestClient(app_404, raise_server_exceptions=False)
    r404 = c404.post(
        "/telegram/chats/settings",
        json={"chat_id": -100123, "discussion_group": "@missing_group"},
        headers=AUTH,
    )
    assert r404.status_code == 404, r404.text

    app_409 = create_app(
        config,
        session_manager=None,
        chat_manage_backend_factory=lambda _r: _FakeManageBackend(),
        resolver_factory=lambda _r: _ErrorResolver(
            AmbiguousEntityError(ref="dup", matches=[1, 2])
        ),
        database_path=tmp_path / "s2.db",
    )
    c409 = TestClient(app_409, raise_server_exceptions=False)
    r409 = c409.post(
        "/telegram/chats/settings",
        json={"chat_id": -100123, "discussion_group": "dup"},
        headers=AUTH,
    )
    assert r409.status_code == 409, r409.text
    assert r409.json()["detail"]["error"] == "ambiguous_entity"


def test_members_bots_and_mcp_map_member_not_present_404_and_privacy_403(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    class _FailingMemberBackend:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def promote_admin(self, **_kwargs: Any) -> None:
            raise self._exc

        async def demote_member(self, **_kwargs: Any) -> None:
            raise self._exc

        async def restrict_member(self, **_kwargs: Any) -> None:
            raise self._exc

        async def unban_member(self, **_kwargs: Any) -> None:
            raise self._exc

        async def set_member_rank(self, **_kwargs: Any) -> None:
            raise self._exc

    class _FailingBotBackend:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def resolve_bot_info(self, _bot: str | int) -> Any:
            from telegram_assistant.bots.service import BotInfo

            return BotInfo(user_id=777, username="helper_bot", first_name="Helper", is_bot=True)

        async def add_bot(self, **_kwargs: Any) -> None:
            raise self._exc

        async def promote_admin(self, **_kwargs: Any) -> None:
            raise self._exc

    config = load_config_from_text(minimal_config_yaml)

    # Members HTTP routes -> 404 for MemberNotPresentError, 403 for MemberPrivacyError
    for exc, expected_status in (
        (MemberNotPresentError("user not in chat"), 404),
        (MemberPrivacyError("user privacy restricted"), 403),
    ):
        app = create_app(
            config,
            session_manager=None,
            member_backend_factory=lambda _r, e=exc: _FailingMemberBackend(e),
            member_remove_backend_factory=lambda _r, e=exc: _FailingMemberBackend(e),
            bot_backend_factory=lambda _r, e=exc: _FailingBotBackend(e),
            database_path=tmp_path / f"mem_{expected_status}.db",
        )
        client = TestClient(app, raise_server_exceptions=False)
        for path, body in (
            ("/telegram/members/promote", {"chat_id": -1001, "user": "@target"}),
            ("/telegram/members/demote", {"chat_id": -1001, "user": "@target"}),
            ("/telegram/members/restrict", {"chat_id": -1001, "user": "@target"}),
            ("/telegram/members/unban", {"chat_id": -1001, "user": "@target"}),
            ("/telegram/members/set-rank", {"chat_id": -1001, "user": "@target", "rank": "lead"}),
            ("/telegram/bots/add", {"chat_id": -1001, "bot": "@helper_bot"}),
        ):
            resp = client.post(path, json=body, headers=AUTH)
            assert resp.status_code == expected_status, (
                f"{path} with {type(exc).__name__} returned {resp.status_code}: {resp.text}"
            )

    # MCP error mapper -> 404 / 403
    with pytest.raises(McpToolError) as exc_404:
        _raise_from_exception(MemberNotPresentError("gone"))
    assert json.loads(str(exc_404.value))["status"] == 404

    with pytest.raises(McpToolError) as exc_403:
        _raise_from_exception(MemberPrivacyError("privacy"))
    assert json.loads(str(exc_403.value))["status"] == 403


def test_members_list_and_groups_rename_map_flood_wait_budget_and_safety(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    class _FailingListBackend:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def list_participants(self, **_kwargs: Any) -> Any:
            raise self._exc

    class _FailingRenameBackend:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def set_title(self, *, chat_id: int, title: str) -> None:
            raise self._exc

    config = load_config_from_text(minimal_config_yaml)

    # GET /telegram/members/list: FloodWaitError -> 429, AccountSafetyError -> 503
    app_fw = create_app(
        config,
        session_manager=None,
        member_list_backend_factory=lambda _r: _FailingListBackend(FloodWaitError(18.0)),
        database_path=tmp_path / "ml_fw.db",
    )
    r_fw = TestClient(app_fw, raise_server_exceptions=False).get(
        "/telegram/members/list", params={"chat_id": -1001}, headers=AUTH
    )
    assert r_fw.status_code == 429, r_fw.text
    assert r_fw.headers.get("Retry-After") == "18"

    app_safety = create_app(
        config,
        session_manager=None,
        member_list_backend_factory=lambda _r: _FailingListBackend(
            AccountSafetyError("frozen", code="account_frozen", account_id="default")
        ),
        database_path=tmp_path / "ml_safety.db",
    )
    r_safety = TestClient(app_safety, raise_server_exceptions=False).get(
        "/telegram/members/list", params={"chat_id": -1001}, headers=AUTH
    )
    assert r_safety.status_code == 503, r_safety.text

    # POST /telegram/groups/rename: BudgetExceededError -> 429, AccountSafetyError -> 503
    app_budget = create_app(
        config,
        session_manager=None,
        group_backend_factory=lambda _r: _FailingRenameBackend(
            BudgetExceededError(
                "hourly budget hit",
                scope="group_rename",
                window="hour",
                limit=5,
                retry_after_seconds=45.0,
            )
        ),
        operation_store=OperationStore(tmp_path / "gr_b.db"),
        database_path=tmp_path / "gr_b.db",
    )
    r_budget = TestClient(app_budget, raise_server_exceptions=False).post(
        "/telegram/groups/rename",
        json={"chat_id": -1001, "new_title": "New Title"},
        headers=AUTH,
    )
    assert r_budget.status_code == 429, r_budget.text

    app_gs = create_app(
        config,
        session_manager=None,
        group_backend_factory=lambda _r: _FailingRenameBackend(
            AccountSafetyError("banned", code="account_banned", account_id="default")
        ),
        operation_store=OperationStore(tmp_path / "gr_s.db"),
        database_path=tmp_path / "gr_s.db",
    )
    r_gs = TestClient(app_gs, raise_server_exceptions=False).post(
        "/telegram/groups/rename",
        json={"chat_id": -1001, "new_title": "New Title"},
        headers=AUTH,
    )
    assert r_gs.status_code == 503, r_gs.text


def test_chat_target_resolution_translates_flood_wait_429_and_safety_503(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    class _ErrorResolver:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def resolve(self, _ref: str | int) -> ResolvedEntity:
            raise self._exc

    class _ErrorFolderBackend:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def list_folders(self) -> list[Any]:
            raise self._exc

    config = load_config_from_text(minimal_config_yaml)

    for exc, expected in (
        (FloodWaitError(12.0), 429),
        (AccountSafetyError("frozen", code="account_frozen", account_id="default"), 503),
    ):
        app = create_app(
            config,
            session_manager=None,
            chat_manage_backend_factory=lambda _r: object(),
            member_backend_factory=lambda _r: object(),
            bot_backend_factory=lambda _r: object(),
            topic_backend_factory=lambda _r: object(),
            group_backend_factory=lambda _r: object(),
            folder_backend_factory=lambda _r, e=exc: _ErrorFolderBackend(e),
            resolver_factory=lambda _r, e=exc: _ErrorResolver(e),
            operation_store=OperationStore(tmp_path / f"res_{expected}.db"),
            database_path=tmp_path / f"res_{expected}.db",
        )
        client = TestClient(app, raise_server_exceptions=False)
        # Entity resolution path
        for path, body in (
            ("/telegram/chats/about", {"entity": "@somechat", "about": "hi"}),
            ("/telegram/members/promote", {"entity": "@somechat", "user": "@u"}),
            ("/telegram/bots/add", {"entity": "@somechat", "bot": "@b"}),
            ("/telegram/topics/pin", {"entity": "@somechat", "topic_id": 2}),
            ("/telegram/groups/rename", {"entity": "@somechat", "new_title": "X"}),
        ):
            r = client.post(path, json=body, headers=AUTH)
            assert r.status_code == expected, (
                f"entity resolve on {path} with {type(exc).__name__} returned {r.status_code}: {r.text}"
            )
        # chat_name + folder_name resolution path
        for path, body in (
            ("/telegram/chats/about", {"chat_name": "C", "folder_name": "F", "about": "hi"}),
            ("/telegram/groups/rename", {"chat_name": "C", "folder_name": "F", "new_title": "X"}),
        ):
            r = client.post(path, json=body, headers=AUTH)
            assert r.status_code == expected, (
                f"folder resolve on {path} with {type(exc).__name__} returned {r.status_code}: {r.text}"
            )


@pytest.mark.asyncio
async def test_watcher_events_and_stream_return_400_for_unknown_account_and_value_error(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "watcher_err.db"
    config = _multi_watcher_config(minimal_config_yaml, tmp_path)
    WatcherStore(db_path)

    # Direct read_authorized_events must re-raise AccountSelectionError (not wrap in WatcherAccessUnavailable)
    with pytest.raises(AccountSelectionError):
        await read_authorized_events(
            WatcherStore(db_path),
            config,
            None,
            account_id="nonexistent_account",
        )

    app = create_app(config, database_path=db_path)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_events = await client.get(
            "/watcher/events",
            params={"account_id": "nonexistent_account"},
            headers=AUTH,
        )
        assert r_events.status_code == 400, r_events.text

        r_stream = await client.get(
            "/watcher/stream",
            params={"account_id": "nonexistent_account"},
            headers=AUTH,
        )
        assert r_stream.status_code == 400, r_stream.text


# ---------------------------------------------------------------------------
# 5. InviteOnlyViolationError in POST /telegram/groups/{chat_id}/members/bulk-add
# ---------------------------------------------------------------------------


def test_bulk_add_members_invite_only_violation_returns_422(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = load_config_from_text(minimal_config_yaml)
    app = create_app(
        config,
        session_manager=None,
        member_backend_factory=lambda _r: object(),
        operation_store=OperationStore(tmp_path / "bulk.db"),
        database_path=tmp_path / "bulk.db",
    )
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.post(
        "/telegram/groups/-100123456/members/bulk-add",
        json={
            "items": [{"user": "@human_member", "role": "member"}],
            "invite_only": True,
        },
        headers=AUTH,
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["error"] == "invite_only_violation"


# ---------------------------------------------------------------------------
# 6. CLI chats future-creator missing from _ROLE_READ_COMMANDS
# ---------------------------------------------------------------------------


def test_cli_chats_future_creator_is_in_role_read_commands(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    from telegram_assistant.cli import main as cli_main

    assert ("chats", "future-creator") in cli_main._ROLE_READ_COMMANDS

    # Verify running `--role ops chats future-creator --chat-id -100123` executes with write=False
    cfg_data = yaml.safe_load(minimal_config_yaml)
    tg = dict(cfg_data["telegram"])
    tg["session_path"] = str(tmp_path / "acc1.session")
    cfg_data["accounts"] = {"acc1": tg}
    cfg_data["roles"] = {"ops": ["acc1"]}
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(yaml.safe_dump(cfg_data))

    observed_write_flags: list[bool] = []

    async def fake_resolve_role(self, role, request_id=None, *, write=False, **_kwargs):
        observed_write_flags.append(write)
        return "acc1"

    class _FakeManager:
        is_connected = False

        async def disconnect(self) -> None:
            return None

    class _FakeManageBackend:
        async def get_future_creator_after_leave(self, *, chat_id: int) -> dict[str, Any]:
            return {
                "user_id": 555,
                "username": "next_owner",
                "first_name": "Next",
                "last_name": None,
                "is_bot": False,
            }

    monkeypatch.setattr(AccountRegistry, "resolve_role", fake_resolve_role)

    def fake_build_chat_manage_backends(config_path):
        config = cli_main._effective_config(config_path)

        async def _open():
            return _FakeManageBackend(), None, None

        return config, _FakeManager(), _open

    monkeypatch.setattr(cli_main, "_build_chat_manage_backends", fake_build_chat_manage_backends)

    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        [
            "--role",
            "ops",
            "chats",
            "future-creator",
            "--chat-id",
            "-100123",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert observed_write_flags == [False]


# ---------------------------------------------------------------------------
# 7. Five MCP tools skipping _validate_chat_ref
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_five_mcp_tools_validate_chat_ref_before_resolution(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    from mcp.server.fastmcp import FastMCP

    config = load_config_from_text(minimal_config_yaml)
    app = create_app(
        config,
        session_manager=None,
        group_backend_factory=lambda _r: object(),
        topic_backend_factory=lambda _r: object(),
        member_backend_factory=lambda _r: object(),
        member_remove_backend_factory=lambda _r: object(),
        folder_backend_factory=lambda _r: None,
        resolver_factory=lambda _r: None,
        operation_store=OperationStore(tmp_path / "mcp.db"),
        database_path=tmp_path / "mcp.db",
    )
    mcp = FastMCP("test")
    configure_mcp_tools(mcp, lambda: app.state, disabled_tools=())
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}

    # Missing chat ref AND conflicting refs (both telegram_chat_id and entity) must return 400
    cases = [
        ("telegram_groups_rename", {"new_title": "X"}),
        ("telegram_groups_rename", {"new_title": "X", "telegram_chat_id": -1001, "entity": "@a"}),
        ("telegram_topics_bulk_create", {"items": [{"topic_name": "T1"}]}),
        (
            "telegram_topics_bulk_create",
            {"items": [{"topic_name": "T1"}], "telegram_chat_id": -1001, "entity": "@a"},
        ),
        ("telegram_topics_rename", {"new_title": "Y", "topic_id": 2}),
        (
            "telegram_topics_rename",
            {"new_title": "Y", "topic_id": 2, "telegram_chat_id": -1001, "entity": "@a"},
        ),
        ("telegram_members_add", {"items": [{"user": "@u"}]}),
        (
            "telegram_members_add",
            {"items": [{"user": "@u"}], "telegram_chat_id": -1001, "entity": "@a"},
        ),
        ("telegram_members_remove", {"items": [{"user": "@u"}]}),
        (
            "telegram_members_remove",
            {"items": [{"user": "@u"}], "telegram_chat_id": -1001, "entity": "@a"},
        ),
    ]
    for name, kwargs in cases:
        with pytest.raises(McpToolError) as exc_info:
            await tools[name].fn(**kwargs)
        err = json.loads(str(exc_info.value))
        assert err["status"] == 400, f"{name}({kwargs}) returned {err}, expected 400"


# ---------------------------------------------------------------------------
# 8. app.state.rate_gate_store when pin_min_interval_seconds == 0 + CLI cmds
# ---------------------------------------------------------------------------


def test_app_initializes_rate_gate_store_even_when_all_intervals_zero(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = load_config_from_text(minimal_config_yaml)
    config = config.model_copy(
        update={
            "telegram": config.telegram.model_copy(
                update={
                    "pin_min_interval_seconds": 0.0,
                    "ttl_min_interval_seconds": 0.0,
                    "group_create_min_interval_seconds": 0.0,
                    "group_create_hourly_limit": 0,
                    "group_create_daily_limit": 0,
                    "invite_min_interval_seconds": 0.0,
                    "invite_daily_limit": 0,
                }
            )
        }
    )
    assert float(config.telegram.pin_min_interval_seconds) == 0.0
    app = create_app(config, session_manager=None, database_path=tmp_path / "rg.db")
    assert isinstance(app.state.rate_gate_store, RateGateStore)


def test_cli_moderation_and_bot_commands_pass_rate_gate(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import telegram_assistant.bots as bots_pkg
    import telegram_assistant.members as members_pkg
    import telegram_assistant.members.service as members_service
    from telegram_assistant.cli import main as cli_main

    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(minimal_config_yaml)
    config = load_config_from_text(minimal_config_yaml)

    class _DummyManager:
        async def disconnect(self) -> None:
            return None

    class _DummyResult:
        def to_dict(self) -> dict[str, Any]:
            return {"ok": True}

    seen_rate_gates: dict[str, Any] = {}

    def _capture(name: str):
        async def _fn(*_args: Any, **kwargs: Any) -> Any:
            seen_rate_gates[name] = kwargs.get("rate_gate")
            return _DummyResult()

        return _fn

    async def _fake_resolve(**_kwargs: Any) -> tuple[int, Any]:
        return -100123, None

    def _fake_member_backends(_cfg_path: Any):
        async def _open():
            return object(), None

        return config, _DummyManager(), None, _open

    def _fake_bot_backends(_cfg_path: Any):
        async def _open():
            return object(), None, None, None

        return config, _DummyManager(), _open

    monkeypatch.setattr(cli_main, "_build_member_backends", _fake_member_backends)
    monkeypatch.setattr(cli_main, "_build_bot_backends", _fake_bot_backends)
    monkeypatch.setattr(cli_main, "_cli_resolve_chat_and_authorizer", _fake_resolve)
    monkeypatch.setattr(members_service, "demote_member", _capture("demote"))
    monkeypatch.setattr(members_service, "restrict_member", _capture("restrict"))
    monkeypatch.setattr(members_service, "unban_member", _capture("unban"))
    monkeypatch.setattr(members_pkg, "promote_member", _capture("promote"))
    monkeypatch.setattr(members_pkg, "set_member_rank", _capture("set-rank"))
    monkeypatch.setattr(bots_pkg, "add_bot_to_chat", _capture("bots-add"))
    monkeypatch.setattr(bots_pkg, "bind_bot_command", _capture("bots-bind"))

    runner = CliRunner()
    invocations = [
        (["members", "demote", "--user", "@u", "--chat-id", "-100123", "-c", str(cfg_path)], "demote"),
        (["members", "restrict", "--user", "@u", "--chat-id", "-100123", "-c", str(cfg_path)], "restrict"),
        (["members", "unban", "--user", "@u", "--chat-id", "-100123", "-c", str(cfg_path)], "unban"),
        (["members", "promote", "--user", "@u", "--chat-id", "-100123", "-c", str(cfg_path)], "promote"),
        (["members", "set-rank", "--user", "@u", "--rank", "mod", "--chat-id", "-100123", "-c", str(cfg_path)], "set-rank"),
        (["bots", "add", "--bot", "@helper_bot", "--chat-id", "-100123", "-c", str(cfg_path)], "bots-add"),
        (["bots", "bind", "--command", "/ping", "--chat-id", "-100123", "-c", str(cfg_path)], "bots-bind"),
    ]
    for args, key in invocations:
        res = runner.invoke(cli_main.app, args)
        assert res.exit_code == 0, f"{key} failed: {res.output}"
        assert isinstance(seen_rate_gates.get(key), RateGateStore), (
            f"{key} did not receive RateGateStore: {seen_rate_gates.get(key)!r}"
        )


# ---------------------------------------------------------------------------
# 9. Watcher Tier-1 join-request enrichment (offset_user & recorded results)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watcher_tier1_enrichment_uses_input_user_empty_and_records_results(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    from telethon.tl.functions.channels import GetAdminLogRequest
    from telethon.tl.functions.messages import GetChatInviteImportersRequest

    config = _multi_watcher_config(minimal_config_yaml, tmp_path)
    config = config.model_copy(
        update={
            "watcher": config.watcher.model_copy(
                update={"enrich_join_requests": True, "enrich_invite_links": True}
            )
        }
    )
    runtime = SimpleNamespace(registry=AccountRegistry(config))
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "enrich.db")

    calls: list[Any] = []

    async def fake_client(req: Any) -> Any:
        calls.append(req)
        if isinstance(req, GetChatInviteImportersRequest):
            # Must serialize cleanly in Telethon (fails if offset_user=None!)
            assert isinstance(req.offset_user, types.InputUserEmpty)
            assert req.offset_date == 0
            raw_bytes = bytes(req)
            assert len(raw_bytes) > 0
            return SimpleNamespace(
                count=2,
                importers=[SimpleNamespace(user_id=101), SimpleNamespace(user_id=202)],
            )
        if isinstance(req, GetAdminLogRequest):
            return SimpleNamespace(
                events=[SimpleNamespace(id=9001, action=SimpleNamespace())]
            )
        raise AssertionError(f"Unexpected RPC: {req!r}")

    class _AllowAllAuth:
        async def allows(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

    peer = types.InputPeerChannel(channel_id=6000, access_hash=12345)
    await supervisor._run_tier1_side_effects(
        "acc1",
        fake_client,
        _AllowAllAuth(),  # type: ignore[arg-type]
        [
            ("enrich_join_request", (-1006000, peer)),
            ("enrich_invite_link", (-1006000, 10)),
        ],
    )
    if supervisor._bg_tasks:
        await asyncio.gather(*list(supervisor._bg_tasks))

    assert len(calls) == 2
    assert hasattr(supervisor, "_last_enrichments")
    jr_meta = supervisor._last_enrichments.get(("acc1", "join_request", -1006000))
    inv_meta = supervisor._last_enrichments.get(("acc1", "invite_link", -1006000))
    assert jr_meta is not None and jr_meta["count"] == 2
    assert jr_meta["importer_user_ids"] == [101, 202]
    assert inv_meta is not None and inv_meta["events_count"] == 1


# ---------------------------------------------------------------------------
# 10. SQLite SQLITE_MAX_VARIABLE_NUMBER in WatcherStore.events & _prune_in_tx
# ---------------------------------------------------------------------------


def test_watcher_store_fts_subquery_and_chunked_prune_stay_under_variable_limit(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "bulk_fts.db"
    store = WatcherStore(db_path, retain=2000, retain_days=30, enable_fts=True, retention_batch_size=5000)

    # Bulk-insert 1200 events + FTS entries directly for speed.
    now_iso = datetime.now(UTC).isoformat()
    with store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for i in range(1, 1201):
            body = json.dumps({"text": f"invoice needle item {i}"})
            db.execute(
                """
                INSERT INTO watcher_events(
                    event_key, canonical_key, account_id, role, chat_id, topic_id,
                    message_id, actor_id, kind, payload, occurred_at, received_at,
                    policy_fingerprint, seen_by_accounts, is_duplicate
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    f"ek-{i}",
                    f"ck-{i}",
                    "default",
                    "watcher",
                    -10010,
                    None,
                    i,
                    1,
                    "message.new",
                    body,
                    now_iso,
                    now_iso,
                    None,
                    '["default"]',
                    0,
                ),
            )
            db.execute(
                "INSERT INTO watcher_events_fts(rowid, text) VALUES(?, ?)",
                (i, f"invoice needle item {i}"),
            )
        db.execute("COMMIT")

    # Track SQL statements executed during FTS search and prune to ensure <= 500 bind vars.
    orig_connect = store._connection
    executed_sql: list[str] = []

    class _TracingConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
            executed_sql.append(sql)
            assert sql.count("?") <= 500, f"SQL exceeded 500 placeholders ({sql.count('?')}): {sql[:120]}"
            return self._inner.execute(sql, params)

        def __getattr__(self, item: str) -> Any:
            return getattr(self._inner, item)

    from contextlib import contextmanager

    @contextmanager
    def _traced_connection():
        with orig_connect() as raw:
            yield _TracingConn(raw)

    store._connection = _traced_connection  # type: ignore[method-assign]

    # 1. FTS query matching all 1200 rows must use subquery (never id IN (?,?,...))
    res = store.events(q="needle", limit=25)
    assert len(res["events"]) == 25
    assert any("SELECT rowid FROM watcher_events_fts" in s and "id IN (" in s for s in executed_sql)

    # Invalid FTS5 syntax must still safely fall back to quoted search
    res_special = store.events(q='invoice-needle "unmatched', limit=10)
    assert isinstance(res_special["events"], list)

    # 2. Prune deleting 1190 rows must chunk DELETEs into <= 500 placeholders
    executed_sql.clear()
    store.retain = 10
    removed = store.prune()
    assert removed == 1190
    assert len(store.events(limit=50)["events"]) == 10
    with orig_connect() as db:
        fts_left = db.execute("SELECT COUNT(*) FROM watcher_events_fts").fetchone()[0]
    assert fts_left == 10


# ---------------------------------------------------------------------------
# 11. Webhook batch cancellation stranding remaining claimed rows in_flight
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_dispatch_cancellation_resets_all_remaining_in_flight_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wh_cancel.db"
    store = WatcherStore(db_path)
    wh = SimpleNamespace(
        id="wh1",
        url="https://example.test/hook",
        secret="s3cr3t",
        kinds=None,
        chat_ids=None,
        folder_names=None,
        batch_size=10,
        timeout_seconds=5.0,
        max_retries=3,
    )
    for i in range(1, 5):
        store.append(
            "default",
            "watcher",
            -10010,
            i,
            "message.new",
            {"text": f"msg {i}"},
            webhooks=[wh],
        )

    post_count = 0

    class _CancellingHttpClient:
        async def post(self, _url: str, **_kwargs: Any) -> Any:
            nonlocal post_count
            post_count += 1
            if post_count == 1:
                return SimpleNamespace(status_code=200, text="ok")
            raise asyncio.CancelledError()

    dispatcher = WatcherWebhookDispatcher(store, [wh], http_client=_CancellingHttpClient())
    with pytest.raises(asyncio.CancelledError):
        await dispatcher.dispatch_once(now=time.time() + 1.0)

    deliveries = store.list_webhook_deliveries(limit=10)
    statuses = [d["status"] for d in sorted(deliveries, key=lambda d: d["id"])]
    assert statuses == ["delivered", "retry", "retry", "retry"], statuses


# ---------------------------------------------------------------------------
# 12. GET /watcher/stream initial replay dropping events when backlog > 1000
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watcher_stream_replays_full_backlog_over_1000_events(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "stream_backlog.db"
    config = load_config_from_text(minimal_config_yaml)
    store = WatcherStore(db_path, retain=2000)

    now_iso = datetime.now(UTC).isoformat()
    fp = access_fingerprint(config.telegram.access)
    with store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for i in range(1, 1206):
            db.execute(
                """
                INSERT INTO watcher_events(
                    event_key, canonical_key, account_id, role, chat_id, topic_id,
                    message_id, actor_id, kind, payload, occurred_at, received_at,
                    policy_fingerprint, seen_by_accounts, is_duplicate
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    f"ek-{i}",
                    f"ck-{i}",
                    "default",
                    "watcher",
                    -10010,
                    None,
                    i,
                    1,
                    "message.new",
                    json.dumps({"text": f"evt {i}"}),
                    now_iso,
                    now_iso,
                    fp,
                    '["default"]',
                    0,
                ),
            )
        db.execute("COMMIT")

    app = create_app(config, session_manager=None, database_path=db_path)
    transport = httpx.ASGITransport(app=app)
    received_ids: list[int] = []

    async def _consume() -> None:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with client.stream(
                "GET",
                "/watcher/stream",
                params={"after": 0, "max_events": 1205, "heartbeat_seconds": 1.0},
                headers=AUTH,
            ) as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if line.startswith("id: "):
                        received_ids.append(int(line.split(": ", 1)[1]))

    await asyncio.wait_for(_consume(), timeout=5.0)
    assert received_ids == list(range(1, 1206))


# ---------------------------------------------------------------------------
# 13. Unhandled AccountSelectionError inside _run_multi_worker exception handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_multi_worker_guards_account_selection_error_in_exception_handler(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "multi_worker_err.db"
    config = _multi_watcher_config(minimal_config_yaml, tmp_path)
    config = config.model_copy(
        update={"watcher": config.watcher.model_copy(update={"mode": "multi_active"})}
    )

    class _DisabledRuntime:
        def __init__(self) -> None:
            self.registry = SimpleNamespace(
                is_quarantined=lambda *_a, **_k: False,
                resolve=self._raise_disabled,
            )

        def _check_available(self) -> None:
            return None

        def _raise_disabled(self, account_id: str) -> Any:
            raise AccountSelectionError(f"Account is disabled: {account_id}")

        def get_manager(self, account_id: str) -> Any:
            raise AccountSelectionError(f"Account is disabled: {account_id}")

    supervisor = WatcherSupervisor(config, _DisabledRuntime(), db_path)
    supervisor.store = WatcherStore(db_path)

    observed_statuses: list[tuple[str, str | None]] = []
    orig_set_status = supervisor.store.set_status

    def _spy_set_status(role: str, account_id: str | None, status: str, error_type: str | None = None, **kwargs: Any) -> None:
        observed_statuses.append((status, error_type))
        orig_set_status(role, account_id, status, error_type, **kwargs)
        if status == "unavailable":
            supervisor._stop.set()

    supervisor.store.set_status = _spy_set_status  # type: ignore[method-assign]

    # Must NOT raise AccountSelectionError!
    await asyncio.wait_for(supervisor._run_multi_worker("acc1"), timeout=5.0)
    assert ("unavailable", "AccountSelectionError") in observed_statuses

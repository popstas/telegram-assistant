"""Regression tests for PR #31 Slice A fixes (Parts 1, 2, and 4)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import typer
import yaml
from typer.testing import CliRunner

from telegram_assistant.account_management import add_account
from telegram_assistant.bots.service import BotInfo, add_bot_to_chat
from telegram_assistant.bots.telethon_backend import TelethonBotBackend
from telegram_assistant.cli import accounts as cli_accounts
from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config_from_text
from telegram_assistant.groups.service import (
    GroupCreateNeedsReview,
    GroupCreateRequest,
    create_group,
)
from telegram_assistant.groups.telethon_backend import TelethonGroupBackend
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.bots import BotAddBody
from telegram_assistant.messages.pacing import Pacer
from telegram_assistant.messages.service import SendMessageRequest, send_message
from telegram_assistant.persistence.models import OperationStatus
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.accounts import AccountRegistry
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    PeerFloodAccountError,
    raise_if_quarantined,
)
from telegram_assistant.telegram_client.session import SessionLockError
from telegram_assistant.topics.service import (
    TopicCloseRequest,
    TopicCreateRequest,
    TopicOpenRequest,
    close_topic,
    create_topic,
    open_topic,
)

# ---------------------------------------------------------------------------
# 1. Part 1 #2 — No duplicate CreateChannelRequest on ToggleForumRequest FloodWait
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_toggle_forum_flood_wait_does_not_retry_create_channel(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "state.db")
    rate_gate = RateGateStore(tmp_path / "gate.db")

    rpc_names: list[str] = []
    fw_cls = type("FloodWaitError", (Exception,), {"seconds": 3})

    class _Client:
        async def get_input_entity(self, chat_id: int) -> Any:
            return SimpleNamespace(id=chat_id)

        async def __call__(self, req: Any) -> Any:
            name = type(req).__name__
            rpc_names.append(name)
            if name == "CreateChannelRequest":
                return SimpleNamespace(chats=[SimpleNamespace(id=999888)])
            if name == "ToggleForumRequest":
                raise fw_cls("FLOOD_WAIT_3")
            return SimpleNamespace()

    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    backend = TelethonGroupBackend(_Client(), account_id="acc1")
    pacer = Pacer(
        rate_gate,
        min_interval_seconds=0.0,
        max_flood_wait_seconds=60.0,
        max_flood_wait_retries=3,
        sleep=_fake_sleep,
    )

    with pytest.raises(GroupCreateNeedsReview):
        await create_group(
            backend=backend,
            folder_backend=None,
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(
                title="Forum Once",
                external_ref=777,
                enable_topics=True,
                skip_folder=True,
            ),
            pacer=pacer,
            rate_gate=rate_gate,
            account_id="acc1",
            sleep=_fake_sleep,
        )

    assert rpc_names.count("CreateChannelRequest") == 1
    assert rpc_names.count("ToggleForumRequest") == 1
    op = store.find_by_idempotency_key("group_create:external_ref=777")
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW


# ---------------------------------------------------------------------------
# 2. Part 1 #3 — Quarantine enforcement (domain + middleware) & topics/messages wiring
# ---------------------------------------------------------------------------


def test_raise_if_quarantined_helper(tmp_path: Path) -> None:
    gate = RateGateStore(tmp_path / "gate.db")
    # No-op when not quarantined or when rate_gate is None.
    raise_if_quarantined(None, "acc1")
    raise_if_quarantined(gate, "acc1")

    # Finite active quarantine raises AccountSafetyError with remaining seconds.
    gate.record_quarantine("acc1", "account_peer_flood", until_ts=2000.0, now=1000.0)
    with pytest.raises(AccountSafetyError) as exc_info:
        raise_if_quarantined(gate, "acc1", now=1500.0)
    assert exc_info.value.code == "account_quarantined"
    assert exc_info.value.account_id == "acc1"
    assert exc_info.value.quarantine_seconds == 500

    # Expired quarantine is ignored.
    raise_if_quarantined(gate, "acc1", now=2001.0)

    # Indefinite quarantine raises with quarantine_seconds=None.
    gate.record_quarantine("acc2", "account_frozen", until_ts=None, now=1000.0)
    with pytest.raises(AccountSafetyError) as exc_info2:
        raise_if_quarantined(gate, "acc2", now=1500.0)
    assert exc_info2.value.code == "account_quarantined"
    assert exc_info2.value.quarantine_seconds is None


@pytest.mark.asyncio
async def test_domain_mutators_reject_quarantined_account_before_pending_rows(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "state.db")
    gate = RateGateStore(tmp_path / "gate.db")
    gate.record_quarantine("acc1", "account_peer_flood", until_ts=time.time() + 3600)

    called = False

    class _NeverCalledBackend:
        def __getattr__(self, name: str) -> Any:
            async def _boom(*args: Any, **kwargs: Any) -> Any:
                nonlocal called
                called = True
                raise AssertionError(f"backend.{name} should never be called")

            return _boom

    backend = _NeverCalledBackend()

    with pytest.raises(AccountSafetyError) as e_group:
        await create_group(
            backend=backend,
            folder_backend=None,
            store=store,
            config=cfg.telegram,
            request=GroupCreateRequest(title="Blocked", external_ref=10, skip_folder=True),
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_group.value.code == "account_quarantined"
    assert store.find_by_idempotency_key("group_create:external_ref=10") is None

    with pytest.raises(AccountSafetyError) as e_bot:
        await add_bot_to_chat(
            -1001,
            "@some_bot",
            backend=backend,
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_bot.value.code == "account_quarantined"

    with pytest.raises(AccountSafetyError) as e_tc:
        await create_topic(
            backend=backend,
            store=store,
            request=TopicCreateRequest(telegram_chat_id=-1001, topic_name="T", external_ref=11),
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_tc.value.code == "account_quarantined"
    assert store.find_by_idempotency_key("topic_create:external_ref=11") is None

    with pytest.raises(AccountSafetyError) as e_close:
        await close_topic(
            backend=backend,
            store=store,
            request=TopicCloseRequest(telegram_chat_id=-1001, telegram_topic_id=5),
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_close.value.code == "account_quarantined"

    with pytest.raises(AccountSafetyError) as e_open:
        await open_topic(
            backend=backend,
            store=store,
            request=TopicOpenRequest(telegram_chat_id=-1001, telegram_topic_id=5),
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_open.value.code == "account_quarantined"

    with pytest.raises(AccountSafetyError) as e_msg:
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="hello", operation_id="op-q-1"
            ),
            rate_gate=gate,
            account_id="acc1",
        )
    assert e_msg.value.code == "account_quarantined"
    assert store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-q-1") is None
    assert called is False


@pytest.mark.asyncio
async def test_topics_and_messages_record_quarantine_on_safety_error_and_http_translates(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "state.db"
    app = create_app(cfg, database_path=db_path)
    gate = RateGateStore(db_path)
    app.state.rate_gate_store = gate
    app.state.operation_store = OperationStore(db_path)

    class _SafetyTopicBackend:
        async def close_topic(self, *, chat_id: int, topic_id: int) -> None:
            raise PeerFloodAccountError("PEER_FLOOD", account_id="default", quarantine_seconds=600)

        async def open_topic(self, *, chat_id: int, topic_id: int) -> None:
            raise PeerFloodAccountError("PEER_FLOOD", account_id="default", quarantine_seconds=600)

    class _SafetyMessageBackend:
        async def send_message(self, **kwargs: Any) -> int:
            raise PeerFloodAccountError("PEER_FLOOD", account_id="default", quarantine_seconds=600)

    app.state.topic_backend_factory = lambda _req: _SafetyTopicBackend()
    app.state.message_backend_factory = lambda _req: _SafetyMessageBackend()

    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. close_topic triggers PeerFloodAccountError -> 429 + records quarantine
        r_close = await client.post(
            "/telegram/topics/5/close",
            headers=headers,
            json={"telegram_chat_id": -1001},
        )
        assert r_close.status_code == 429
        assert gate.is_quarantined("default") is True

        # 2. Subsequent mutating HTTP request on quarantined legacy account -> 503 from middleware
        r_blocked = await client.post(
            "/telegram/topics/5/open",
            headers=headers,
            json={"telegram_chat_id": -1001},
        )
        assert r_blocked.status_code == 503
        body = r_blocked.json()
        assert body["error"] == "account_quarantined"
        assert body["account_id"] == "default"
        assert isinstance(body["retry_after_seconds"], int)
        assert body["retry_after_seconds"] >= 1

        # 3. Unauthenticated request on quarantined legacy account still returns 401
        r_unauth = await client.post(
            "/telegram/topics/5/open",
            json={"telegram_chat_id": -1001},
        )
        assert r_unauth.status_code == 401

        # 4. Clear quarantine, then verify POST /telegram/messages records quarantine
        #    and deletes the pre-side-effect pending row so retry after quarantine works.
        gate.clear_quarantine("default")
        r_msg = await client.post(
            "/telegram/messages",
            headers=headers,
            json={"telegram_chat_id": -1001, "text": "hi", "operation_id": "msg-pf-1"},
        )
        assert r_msg.status_code == 429
        assert gate.is_quarantined("default") is True
        op = app.state.operation_store.find_by_idempotency_key(
            "message_send:chat=-1001:topic=-:id=msg-pf-1"
        )
        assert op is None


@pytest.mark.asyncio
async def test_middleware_enforces_quarantine_for_explicit_account_header(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        "sales": {**raw["telegram"], "session_path": str(tmp_path / "sales.session")},
        "ops": {**raw["telegram"], "session_path": str(tmp_path / "ops.session")},
    }
    raw["default_account"] = "sales"
    cfg = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "multi.db"
    app = create_app(cfg, database_path=db_path)
    app.state.account_runtime.registry.record_quarantine(
        "sales", "account_frozen", until_ts=None, database_path=db_path
    )

    headers = {
        "Authorization": f"Bearer {cfg.http.bearer_token}",
        "X-Telegram-Account": "sales",
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/telegram/messages",
                headers=headers,
                json={"telegram_chat_id": -1001, "text": "hello"},
            )
            assert resp.status_code == 503
            body = resp.json()
            assert body["error"] == "account_quarantined"
            assert body["account_id"] == "sales"
            assert body["retry_after_seconds"] is None
    finally:
        await app.state.account_runtime.disconnect()


# ---------------------------------------------------------------------------
# 3. Part 1 #6 — Catch SessionLockError cleanly in CLI
# ---------------------------------------------------------------------------


def test_cli_catches_session_lock_error_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    async def _locked() -> None:
        raise SessionLockError("session busy: /data/session.session.lock")

    with pytest.raises(typer.Exit) as exit_info:
        cli_main._run_cli_async(_locked())
    assert exit_info.value.exit_code == 1
    captured = capsys.readouterr()
    assert "session locked" in captured.err.lower()
    assert ".session" in captured.err

    with pytest.raises(typer.Exit) as exit_info2:
        cli_main._raise_for_access_or_entity_error(
            SessionLockError("session busy: /data/session.session.lock")
        )
    assert exit_info2.value.exit_code == 1
    captured2 = capsys.readouterr()
    assert "session locked" in captured2.err.lower()


def test_cli_profile_get_handles_session_lock_error_without_traceback(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(minimal_config_yaml, encoding="utf-8")

    class _LockedManager:
        async def get_client(self, **_kw: Any) -> Any:
            raise SessionLockError("lock held by HTTP service")

        async def disconnect(self) -> None:
            pass

    monkeypatch.setattr(
        cli_main, "_build_session_manager", lambda *_a, **_kw: _LockedManager()
    )
    result = CliRunner().invoke(cli_main.app, ["profile", "get", "--config", str(cfg_path)])
    assert result.exit_code == 1
    assert "session locked" in result.output.lower()
    assert "Traceback" not in result.output


# ---------------------------------------------------------------------------
# 4. Part 1 #7 — Minimal defaults on /bots/add & bots add
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bots_add_minimal_default_admin_rights() -> None:
    # HTTP schema defaults
    body = BotAddBody(chat_id=-1001, bot="@helper_bot", as_admin=True)
    assert body.delete_messages is False
    assert body.change_info is False
    assert body.manage_call is False
    assert body.other is False
    assert body.ban_users is True
    assert body.invite_users is True
    assert body.pin_messages is True
    assert body.manage_topics is True

    # Domain service defaults
    captured_promote: list[dict[str, Any]] = []

    class _FakeBotBackend:
        async def resolve_bot_info(self, bot_ref: str | int) -> BotInfo:
            return BotInfo(user_id=123, username="helper_bot", is_bot=True)

        async def add_bot(self, **kwargs: Any) -> None:
            return None

        async def promote_admin(self, **kwargs: Any) -> None:
            captured_promote.append(kwargs)

    res = await add_bot_to_chat(-1001, "@helper_bot", backend=_FakeBotBackend(), as_admin=True)
    assert not isinstance(res, dict)
    for flag in ("delete_messages", "change_info", "manage_call", "other"):
        assert res.rights[flag] is False
        assert captured_promote[0][flag] is False

    # TelethonBotBackend.promote_admin defaults match
    calls: list[Any] = []

    class _FakeClient:
        async def get_input_entity(self, ref: Any) -> Any:
            return SimpleNamespace(ref=ref)

        async def __call__(self, req: Any) -> Any:
            calls.append(req)

    await TelethonBotBackend(_FakeClient()).promote_admin(chat_id=-1001, user="@helper_bot")
    rights = calls[0].admin_rights
    assert rights.delete_messages is False
    assert rights.change_info is False
    assert rights.manage_call is False
    assert rights.other is False


def test_cli_bots_add_minimal_defaults_in_dry_run(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(minimal_config_yaml, encoding="utf-8")
    cfg = load_config_from_text(minimal_config_yaml)

    class _DummyMgr:
        async def disconnect(self) -> None:
            pass

    async def _open() -> tuple[Any, Any, Any, Any]:
        return SimpleNamespace(), None, SimpleNamespace(), None

    monkeypatch.setattr(cli_main, "_build_bot_backends", lambda _p: (cfg, _DummyMgr(), _open))
    res = CliRunner().invoke(
        cli_main.app,
        [
            "bots",
            "add",
            "--bot",
            "@helper_bot",
            "--chat-id",
            "-1001",
            "--as-admin",
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    rights = payload["resolved"]["rights"]
    assert rights["delete_messages"] is False
    assert rights["change_info"] is False
    assert rights["manage_call"] is False
    assert rights["other"] is False
    assert rights["manage_topics"] is True


# ---------------------------------------------------------------------------
# 5. Part 2 #1 — Role probe AuthKeyUnregisteredError & clear-quarantine flows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_role_probe_auth_key_unregistered_does_not_quarantine(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        "fresh": {**raw["telegram"], "session_path": str(tmp_path / "fresh.session")},
        "ready": {**raw["telegram"], "session_path": str(tmp_path / "ready.session")},
    }
    raw["roles"] = {"worker": ["fresh", "ready"]}
    cfg = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "roles.db"
    registry = AccountRegistry(cfg)

    unreg_cls = type("AuthKeyUnregisteredError", (Exception,), {})

    async def _probe(account_id: str) -> bool:
        if account_id == "fresh":
            raise unreg_cls("AUTH_KEY_UNREGISTERED")
        return True

    selected = await registry.resolve_role("worker", database_path=db_path, probe=_probe)
    assert selected == "ready"
    assert registry.is_quarantined("fresh", database_path=db_path) is False


def test_accounts_clear_quarantine_cli_and_import_clears_quarantine(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["session_path"] = str(tmp_path / "default" / "session.session")
    raw["accounts"] = {
        "worker": {**raw["telegram"], "session_path": str(tmp_path / "worker" / "session.session")},
    }
    raw["default_account"] = "worker"
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    cfg = load_config_from_text(cfg_path.read_text(encoding="utf-8"))
    db_path = tmp_path / "default" / "state.db"
    registry = AccountRegistry(cfg)
    registry.record_quarantine("worker", "account_peer_flood", until_ts=None, database_path=db_path)
    assert registry.is_quarantined("worker", database_path=db_path) is True

    # Dry-run does NOT clear quarantine.
    dry = CliRunner().invoke(
        cli_accounts.accounts_app,
        ["clear-quarantine", "--id", "worker", "--dry-run", "--config", str(cfg_path)],
    )
    assert dry.exit_code == 0, dry.output
    dry_data = json.loads(dry.output)
    assert dry_data["dry_run"] is True
    assert dry_data["resolved"]["quarantined"] is True
    assert registry.is_quarantined("worker", database_path=db_path) is True

    # Live run clears quarantine.
    live = CliRunner().invoke(
        cli_accounts.accounts_app,
        ["clear-quarantine", "--id", "worker", "--config", str(cfg_path)],
    )
    assert live.exit_code == 0, live.output
    live_data = json.loads(live.output)
    assert live_data["status"] == "cleared"
    assert live_data["was_quarantined"] is True
    assert registry.is_quarantined("worker", database_path=db_path) is False

    # Re-quarantine an account ID and confirm add_account with --source clears it.
    registry.record_quarantine("imported_acc", "account_banned", until_ts=None, database_path=db_path)
    assert registry.is_quarantined("imported_acc", database_path=db_path) is True

    from telegram_assistant.telegram_client import session_import

    src = tmp_path / "src.session"
    src.write_bytes(b"fake")

    async def _fake_import(source: Any, dest: Path, **_kw: Any) -> dict[str, Any]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"imported")
        return {}

    monkeypatch.setattr(session_import, "import_session", _fake_import)
    asyncio.run(
        add_account(
            "imported_acc",
            config=cfg_path,
            source=src,
            accounts_dir=tmp_path / "accounts",
        )
    )
    assert registry.is_quarantined("imported_acc", database_path=db_path) is False

    # Re-quarantine worker with account_frozen and confirm `auth --method session`
    # does NOT clear non-banned quarantines (only account_banned is auto-cleared).
    cli_db_path = cli_main.default_database_path(cfg)
    registry.record_quarantine("worker", "account_frozen", until_ts=None, database_path=cli_db_path)
    assert registry.is_quarantined("worker", database_path=cli_db_path) is True
    auth_res = CliRunner().invoke(
        cli_main.app,
        [
            "auth",
            "--account",
            "worker",
            "--method",
            "session",
            "--source",
            str(src),
            "--config",
            str(cfg_path),
        ],
    )
    assert auth_res.exit_code == 0, auth_res.output
    assert registry.is_quarantined("worker", database_path=cli_db_path) is True

    # Replacing with account_banned IS automatically cleared by `auth --method session`.
    registry.clear_quarantine("worker", database_path=cli_db_path)
    registry.record_quarantine("worker", "account_banned", until_ts=None, database_path=cli_db_path)
    auth_banned_res = CliRunner().invoke(
        cli_main.app,
        [
            "auth",
            "--account",
            "worker",
            "--method",
            "session",
            "--source",
            str(src),
            "--config",
            str(cfg_path),
        ],
    )
    assert auth_banned_res.exit_code == 0, auth_banned_res.output
    assert registry.is_quarantined("worker", database_path=cli_db_path) is False


# ---------------------------------------------------------------------------
# 6. Part 4 #9 — CLI single-member moderation passes _cli_member_pacer(config)
# ---------------------------------------------------------------------------


def test_cli_single_member_commands_pass_member_pacer(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["invite_min_interval_seconds"] = 3.5
    raw["telegram"]["invite_daily_limit"] = 20
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    cfg = load_config_from_text(yaml.safe_dump(raw))

    pacer = cli_main._cli_member_pacer(cfg)
    assert pacer is not None

    seen_pacers: dict[str, Any] = {}

    class _DummyMgr:
        async def disconnect(self) -> None:
            pass

    async def _open() -> tuple[Any, Any]:
        return SimpleNamespace(), None

    async def _resolve_chat_and_auth(**_kw: Any) -> tuple[int, None]:
        return -1001, None

    monkeypatch.setattr(
        cli_main, "_build_member_backends", lambda _p: (cfg, _DummyMgr(), None, _open)
    )
    monkeypatch.setattr(cli_main, "_cli_resolve_chat_and_authorizer", _resolve_chat_and_auth)

    from telegram_assistant import members as members_pkg
    from telegram_assistant.members import service as members_service

    def _make_stub(name: str):
        async def _stub(**kwargs: Any) -> Any:
            seen_pacers[name] = kwargs.get("pacer")
            return SimpleNamespace(to_dict=lambda: {"action": name, "ok": True})

        return _stub

    monkeypatch.setattr(members_service, "demote_member", _make_stub("demote"))
    monkeypatch.setattr(members_service, "restrict_member", _make_stub("restrict"))
    monkeypatch.setattr(members_service, "unban_member", _make_stub("unban"))
    monkeypatch.setattr(members_pkg, "promote_member", _make_stub("promote"))
    monkeypatch.setattr(members_pkg, "set_member_rank", _make_stub("set-rank"))

    runner = CliRunner()
    cases = [
        (["members", "demote", "--user", "@u", "--chat-id", "-1001", "-c", str(cfg_path)], "demote"),
        (["members", "restrict", "--user", "@u", "--chat-id", "-1001", "-c", str(cfg_path)], "restrict"),
        (["members", "unban", "--user", "@u", "--chat-id", "-1001", "-c", str(cfg_path)], "unban"),
        (["members", "promote", "--user", "@u", "--chat-id", "-1001", "-c", str(cfg_path)], "promote"),
        (
            ["members", "set-rank", "--user", "@u", "--rank", "mod", "--chat-id", "-1001", "-c", str(cfg_path)],
            "set-rank",
        ),
    ]
    for args, key in cases:
        res = runner.invoke(cli_main.app, args)
        assert res.exit_code == 0, f"{key} failed: {res.output}"
        assert isinstance(seen_pacers[key], Pacer), f"{key} did not receive Pacer"


def test_accounts_health_requires_bearer_and_includes_accounts(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw.setdefault("http", {})["bearer_token"] = "health-secret-token"
    raw["accounts"] = {
        "worker": {**raw["telegram"], "session_path": str(tmp_path / "worker.session")},
    }
    raw["default_account"] = "worker"
    cfg = load_config_from_text(yaml.safe_dump(raw))
    app = create_app(cfg, database_path=tmp_path / "health.db")

    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        public_res = client.get("/health")
        assert public_res.status_code == 200
        assert "accounts" not in public_res.json()

        unauth_res = client.get("/accounts/health")
        assert unauth_res.status_code == 401

        auth_res = client.get(
            "/accounts/health",
            headers={"Authorization": "Bearer health-secret-token"},
        )
        assert auth_res.status_code == 200
        body = auth_res.json()
        assert "accounts" in body
        assert "worker" in body["accounts"]

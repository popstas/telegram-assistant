"""Regression tests for PR #31 sibling-audit auth/CLI findings."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config
from telegram_assistant.health import default_database_path
from telegram_assistant.persistence.account_scope import account_cache_path
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.telegram_client.accounts import AccountRegistry
from telegram_assistant.telegram_client.errors import AccountSafetyError
from telegram_assistant.telegram_client.session import (
    _reset_shared_for_tests,
    configure_shared_manager,
)


def _multi_account_config(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    extra_telegram: dict[str, Any] | None = None,
) -> Path:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["session_path"] = str(tmp_path / "default" / "session.session")
    if extra_telegram:
        raw["telegram"].update(extra_telegram)
    raw["accounts"] = {
        "w1": {**raw["telegram"], "session_path": str(tmp_path / "w1" / "session.session")},
        "w2": {**raw["telegram"], "session_path": str(tmp_path / "w2" / "session.session")},
    }
    raw["default_account"] = "w1"
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return cfg_path


class _StubClient:
    def __init__(self, *, user_id: int = 888002, username: str = "shared_w2"):
        self.user_id = user_id
        self.username = username

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    def is_connected(self) -> bool:
        return True

    async def is_user_authorized(self) -> bool:
        return True

    async def get_me(self) -> Any:
        return SimpleNamespace(id=self.user_id, username=self.username, first_name="Shared")


def _quarantine(cfg_path: Path, account_id: str, scope: str = "shared") -> None:
    cfg = load_config(cfg_path)
    db_path = cli_main.default_database_path(cfg)
    if scope == "shared":
        AccountRegistry(cfg, database_path=db_path).record_quarantine(
            account_id, "account_peer_flood", until_ts=None, database_path=db_path
        )
    else:
        RateGateStore(db_path, account_id=account_id).record_quarantine(
            account_id, "account_frozen", until_ts=None
        )


def _dummy_mgr(opened_flag: list[bool] | None = None):
    class _DummyMgr:
        _client = None

        async def get_client(self) -> Any:
            if opened_flag is not None:
                opened_flag.append(True)
            raise AssertionError("Telegram client must not be opened when quarantined")

        async def disconnect(self) -> None:
            pass

    return _DummyMgr()


# ---------------------------------------------------------------------------
# Finding #1: shared _require_cli_not_quarantined helper (DB scope split)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scope", ["shared", "account"])
def test_require_cli_not_quarantined_catches_both_db_scopes_and_skips_dry_run(
    minimal_config_yaml: str, tmp_path: Path, scope: str
) -> None:
    cfg_path = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")

    # Missing DB must pass without creating DB files.
    cli_main._require_cli_not_quarantined(effective)
    db_path = cli_main.default_database_path(cfg)
    assert not db_path.exists()
    assert not account_cache_path(db_path, "w2").exists()

    _quarantine(cfg_path, "w2", scope=scope)
    with pytest.raises(AccountSafetyError) as exc_info:
        cli_main._require_cli_not_quarantined(effective)
    assert exc_info.value.code == "account_quarantined"

    # dry_run skips check.
    cli_main._require_cli_not_quarantined(effective, dry_run=True)


# ---------------------------------------------------------------------------
# Finding #2: members bulk-add passes pacer, rate_gate, account_id & blocks quarantine
# ---------------------------------------------------------------------------


def test_cli_members_bulk_add_passes_pacer_rate_gate_and_account_id(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _multi_account_config(
        minimal_config_yaml,
        tmp_path,
        extra_telegram={"invite_min_interval_seconds": 3.0, "invite_daily_limit": 10},
    )
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    captured: dict[str, Any] = {}

    async def _open() -> tuple[Any, Any]:
        return object(), object()

    async def _resolve_chat(**_kw: Any) -> tuple[int, Any]:
        return -100123, None

    async def _fake_bulk_add(**kwargs: Any) -> tuple[Any, Any]:
        captured.update(kwargs)
        result = SimpleNamespace(to_dict=lambda: {"status": "completed", "items": []})
        op = SimpleNamespace(status=SimpleNamespace(value="completed"))
        return result, op

    import telegram_assistant.members as members_pkg

    monkeypatch.setattr(
        cli_main, "_build_member_backends", lambda _p: (effective, _dummy_mgr(), None, _open)
    )
    monkeypatch.setattr(cli_main, "_cli_resolve_chat_and_authorizer", _resolve_chat)
    monkeypatch.setattr(members_pkg, "bulk_add_members", _fake_bulk_add)

    res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "members",
            "bulk-add",
            "--chat-id",
            "-100123",
            "--user",
            "@alice",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured["pacer"] is not None
    assert captured["rate_gate"] is not None
    assert captured["account_id"] == "w2"


@pytest.mark.parametrize("scope", ["shared", "account"])
def test_cli_members_bulk_add_blocks_quarantined_before_connect(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
) -> None:
    cfg_path = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    _quarantine(cfg_path, "w2", scope=scope)
    opened: list[bool] = []

    async def _open() -> tuple[Any, Any]:
        opened.append(True)
        return object(), object()

    monkeypatch.setattr(
        cli_main,
        "_build_member_backends",
        lambda _p: (effective, _dummy_mgr(opened), None, _open),
    )

    res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "members",
            "bulk-add",
            "--chat-id",
            "-100123",
            "--user",
            "@alice",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 1
    assert "account safety error" in res.output
    assert not opened

    dry_res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "members",
            "bulk-add",
            "--chat-id",
            "-100123",
            "--user",
            "@alice",
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert dry_res.exit_code == 0, dry_res.output
    assert json.loads(dry_res.output)["dry_run"] is True


# ---------------------------------------------------------------------------
# Finding #3: groups create passes rate_gate unconditionally (limits == 0)
# ---------------------------------------------------------------------------


def test_cli_groups_create_passes_rate_gate_even_with_zero_limits(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _multi_account_config(
        minimal_config_yaml,
        tmp_path,
        extra_telegram={
            "group_create_min_interval_seconds": 0.0,
            "group_create_hourly_limit": 0,
            "group_create_daily_limit": 0,
        },
    )
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    captured: dict[str, Any] = {}

    async def _open() -> tuple[Any, Any]:
        return object(), object()

    async def _fake_create_group(**kwargs: Any) -> tuple[Any, Any]:
        captured.update(kwargs)
        result = SimpleNamespace(to_dict=lambda: {"status": "created", "telegram_chat_id": -1001})
        op = SimpleNamespace(id="op-1", status=SimpleNamespace(value="completed"))
        return result, op

    import telegram_assistant.groups as groups_pkg

    monkeypatch.setattr(
        cli_main, "_build_group_backends", lambda _p: (effective, _dummy_mgr(), None, _open)
    )
    monkeypatch.setattr(groups_pkg, "create_group", _fake_create_group)

    res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "groups",
            "create",
            "--title",
            "Test Group",
            "--folder-name",
            "Work",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured["rate_gate"] is not None
    assert captured["account_id"] == "w2"
    assert captured["pacer"] is None


# ---------------------------------------------------------------------------
# Finding #4: groups backfill-admins and backfill-bots pass pacer + block quarantine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subcmd,target_fn", [
    ("backfill-admins", "backfill_reserve_admins"),
    ("backfill-bots", "backfill_reserve_bots"),
])
def test_cli_groups_backfill_passes_pacer_and_blocks_shared_quarantine(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subcmd: str,
    target_fn: str,
) -> None:
    cfg_path = _multi_account_config(
        minimal_config_yaml,
        tmp_path,
        extra_telegram={
            "invite_min_interval_seconds": 2.0,
            "invite_daily_limit": 5,
            "reserve_admins": ["@admin_bot"],
            "reserve_members": ["@member_bot"],
        },
    )
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    captured: dict[str, Any] = {}

    async def _open() -> tuple[Any, Any]:
        return object(), object()

    async def _fake_backfill(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(to_dict=lambda: {"status": "ok"})

    import telegram_assistant.groups as groups_pkg
    import telegram_assistant.groups.service as groups_service

    monkeypatch.setattr(
        cli_main, "_build_group_backends", lambda _p: (effective, _dummy_mgr(), None, _open)
    )
    monkeypatch.setattr(groups_pkg, target_fn, _fake_backfill, raising=False)
    monkeypatch.setattr(groups_service, target_fn, _fake_backfill, raising=False)

    res = CliRunner().invoke(
        cli_main.app,
        ["--account", "w2", "groups", subcmd, "--chat-id", "-1001", "--config", str(cfg_path)],
    )
    assert res.exit_code == 0, res.output
    assert captured["pacer"] is not None
    assert captured["rate_gate"] is not None
    assert captured["account_id"] == "w2"

    # Shared-DB quarantine on non-default account must block before open_backends().
    _quarantine(cfg_path, "w2", scope="shared")
    opened: list[bool] = []

    async def _open_blocked() -> tuple[Any, Any]:
        opened.append(True)
        return object(), object()

    monkeypatch.setattr(
        cli_main,
        "_build_group_backends",
        lambda _p: (effective, _dummy_mgr(opened), None, _open_blocked),
    )
    qres = CliRunner().invoke(
        cli_main.app,
        ["--account", "w2", "groups", subcmd, "--chat-id", "-1001", "--config", str(cfg_path)],
    )
    assert qres.exit_code == 1
    assert "account safety error" in qres.output
    assert not opened


@pytest.mark.parametrize("subcmd,target_fn", [
    ("backfill-admins", "backfill_reserve_admins"),
    ("backfill-bots", "backfill_reserve_bots"),
])
def test_cli_groups_backfill_dry_run_skips_pacer_and_rate_gate_creation(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subcmd: str,
    target_fn: str,
) -> None:
    cfg_path = _multi_account_config(
        minimal_config_yaml,
        tmp_path,
        extra_telegram={
            "invite_min_interval_seconds": 2.0,
            "invite_daily_limit": 5,
            "reserve_admins": ["@admin_bot"],
            "reserve_members": ["@member_bot"],
        },
    )
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    captured: dict[str, Any] = {}

    async def _open() -> tuple[Any, Any]:
        return object(), object()

    async def _fake_backfill(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(to_dict=lambda: {"status": "dry_run"})

    def _forbid_rate_gate(_config: Any) -> Any:
        raise AssertionError("RateGateStore must not be opened during --dry-run")

    import telegram_assistant.groups as groups_pkg
    import telegram_assistant.groups.service as groups_service

    monkeypatch.setattr(
        cli_main, "_build_group_backends", lambda _p: (effective, _dummy_mgr(), None, _open)
    )
    monkeypatch.setattr(cli_main, "_cli_rate_gate_optional", _forbid_rate_gate)
    monkeypatch.setattr(groups_pkg, target_fn, _fake_backfill, raising=False)
    monkeypatch.setattr(groups_service, target_fn, _fake_backfill, raising=False)

    res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "groups",
            subcmd,
            "--chat-id",
            "-1001",
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured["pacer"] is None
    assert captured["rate_gate"] is None


# ---------------------------------------------------------------------------
# Finding #3: messages send & topics mutations pass rate_gate + account_id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mass", [False, True])
def test_cli_messages_send_passes_rate_gate_and_account_id(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mass: bool,
) -> None:
    cfg_path = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    captured: dict[str, Any] = {}

    async def _open() -> tuple[Any, Any, Any]:
        return object(), object(), object()

    async def _fake_send(**kwargs: Any) -> Any:
        captured.update(kwargs)
        result = SimpleNamespace(to_dict=lambda: {"status": "sent"})
        if mass:
            return result
        return result, SimpleNamespace(id="op-m", status=SimpleNamespace(value="completed"))

    import telegram_assistant.messages as messages_pkg

    monkeypatch.setattr(
        cli_main, "_build_message_backends", lambda _p: (effective, _dummy_mgr(), None, _open)
    )
    monkeypatch.setattr(
        messages_pkg, "mass_send_message" if mass else "send_message", _fake_send
    )

    args = ["--account", "w2", "messages", "send", "--text", "hello", "--config", str(cfg_path)]
    if mass:
        args.extend(["--mass", "--folder-name", "Work", "--topic-name", "General"])
    else:
        args.extend(["--chat-id", "-100123"])

    res = CliRunner().invoke(cli_main.app, args)
    assert res.exit_code == 0, res.output
    assert captured["rate_gate"] is not None
    assert captured["account_id"] == "w2"


@pytest.mark.parametrize(
    "args,svc_name",
    [
        (["topics", "create", "--chat-id", "-1001", "--topic-name", "T1"], "create_topic"),
        (
            ["topics", "bulk-create", "--chat-id", "-1001", "--file", "__ITEMS_JSON__"],
            "bulk_create_topics",
        ),
        (["topics", "close", "--chat-id", "-1001", "--topic-id", "5"], "close_topic"),
        (["topics", "open", "--chat-id", "-1001", "--topic-id", "5"], "open_topic"),
        (
            ["topics", "rename", "--chat-id", "-1001", "--topic-id", "5", "--new-title", "N"],
            "rename_topic",
        ),
        (["topics", "pin", "--chat-id", "-1001", "--topic-id", "5"], "pin_topic"),
        (
            ["topics", "delete", "--chat-id", "-1001", "--topic-id", "5", "--force"],
            "delete_topic",
        ),
        (
            ["topics", "toggle-general", "--chat-id", "-1001", "--hidden"],
            "set_general_topic_hidden",
        ),
        (
            ["topics", "edit", "--chat-id", "-1001", "--topic-id", "5", "--title", "E"],
            "edit_topic",
        ),
    ],
)
def test_cli_topics_mutations_pass_rate_gate_and_account_id(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    svc_name: str,
) -> None:
    cfg_path = _multi_account_config(minimal_config_yaml, tmp_path)
    if "__ITEMS_JSON__" in args:
        items_path = tmp_path / "topics.json"
        items_path.write_text(json.dumps([{"topic_name": "T1"}]), encoding="utf-8")
        args = [str(items_path) if a == "__ITEMS_JSON__" else a for a in args]
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    captured: dict[str, Any] = {}

    async def _open() -> tuple[Any, Any]:
        return object(), object()

    async def _resolve_chat(**_kw: Any) -> tuple[int, Any]:
        return -1001, None

    async def _fake_svc(*_a: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        result = SimpleNamespace(to_dict=lambda: {"status": "ok"})
        if svc_name in {
            "create_topic",
            "bulk_create_topics",
            "close_topic",
            "open_topic",
            "rename_topic",
        }:
            return result, SimpleNamespace(id="op-t", status=SimpleNamespace(value="completed"))
        return result

    import telegram_assistant.topics as topics_pkg

    monkeypatch.setattr(
        cli_main, "_build_topic_backends", lambda _p: (effective, _dummy_mgr(), None, _open)
    )
    monkeypatch.setattr(cli_main, "_cli_resolve_chat_and_authorizer", _resolve_chat)
    monkeypatch.setattr(topics_pkg, svc_name, _fake_svc)

    res = CliRunner().invoke(
        cli_main.app, ["--account", "w2", *args, "--config", str(cfg_path)]
    )
    assert res.exit_code == 0, res.output
    assert captured["rate_gate"] is not None
    assert captured["account_id"] == "w2"


# ---------------------------------------------------------------------------
# Finding #3: profile_dialogs, stories, and messages_extras block quarantine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["profile", "set-username", "--username", "validname"],
        ["profile", "update", "--first-name", "Alice"],
        ["profile", "set-photo", "--file", "avatar.jpg"],
        ["profile", "delete-photo"],
        ["stories", "send", "--file", "story.jpg"],
        ["stories", "delete", "--story-id", "1"],
        ["messages", "scheduled-delete", "--chat-id", "-1001", "--message-id", "1"],
        ["messages", "mark-read", "--chat-id", "-1001"],
        ["messages", "send-poll", "--chat-id", "-1001", "--question", "Q?", "--option", "A", "--option", "B"],
        ["messages", "send-location", "--chat-id", "-1001", "--lat", "1.0", "--lon", "2.0"],
        ["messages", "send-contact", "--chat-id", "-1001", "--phone", "+15550001", "--first-name", "Bob"],
        ["messages", "send-sticker", "--chat-id", "-1001", "--sticker-set", "pack"],
        ["contacts", "add", "--user", "@bob", "--first-name", "Bob"],
        ["contacts", "delete", "--user", "@bob"],
        ["bots", "add", "--chat-id", "-1001", "--bot", "@mybot"],
        ["bots", "bind", "--chat-id", "-1001", "--bot", "@mybot", "--command", "/start"],
        ["invites", "create", "--chat-id", "-1001"],
        ["invites", "approve", "--chat-id", "-1001", "--user", "@bob"],
        ["invites", "decline", "--chat-id", "-1001", "--user", "@bob"],
        ["invites", "handle-all-requests", "--chat-id", "-1001", "--approve"],
        ["invites", "join", "--link", "https://t.me/+abcdef"],
        ["notifications", "mute", "--chat-id", "-1001"],
        ["notifications", "unmute", "--chat-id", "-1001"],
        ["folders", "add-chat", "--chat-id", "-1001", "--folder-name", "Work"],
        ["folders", "remove-chat", "--chat-id", "-1001", "--folder-name", "Work"],
        ["groups", "set-layout", "--chat-id", "-1001", "--layout", "tabs"],
        ["groups", "rename", "--chat-id", "-1001", "--new-title", "New"],
        ["chats", "set-ttl", "--chat-id", "-1001", "--ttl", "86400"],
        ["chats", "leave", "--chat-id", "-1001"],
        ["chats", "archive", "--chat-id", "-1001"],
        ["messages", "react", "--chat-id", "-1001", "--message-id", "1", "--emoji", "ok"],
        ["messages", "pin", "--chat-id", "-1001", "--message-id", "1"],
        ["messages", "unpin", "--chat-id", "-1001", "--message-id", "1"],
    ],
)
def test_mutating_cli_commands_block_shared_quarantine_before_connect(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> None:
    cfg_path = _multi_account_config(minimal_config_yaml, tmp_path)
    _quarantine(cfg_path, "w2", scope="shared")
    opened: list[bool] = []
    monkeypatch.setattr(cli_main, "_build_session_manager", lambda *_a, **_kw: _dummy_mgr(opened))

    res = CliRunner().invoke(
        cli_main.app, ["--account", "w2", *args, "--config", str(cfg_path)]
    )
    assert res.exit_code == 1, f"{args}: exit={res.exit_code}, output={res.output}"
    assert "account safety error" in res.output, f"{args}: output={res.output}"
    assert not opened, f"{args} connected to Telegram despite quarantine"


# ---------------------------------------------------------------------------
# AST guard coverage check across CLI modules
# ---------------------------------------------------------------------------


def test_all_mutating_cli_commands_and_no_readonly_commands_call_quarantine_guard() -> None:
    read_only = {
        ("chats_app", "inspect"),
        ("chats_app", "admin-log"),
        ("chats_app", "future-creator"),
        ("contacts_app", "list"),
        ("folders_app", "inspect"),
        ("folders_app", "unread"),
        ("groups_app", "get-layout"),
        ("invites_app", "check"),
        ("invites_app", "importers"),
        ("invites_app", "list"),
        ("invites_app", "primary"),
        ("invites_app", "requests"),
        ("members_app", "list"),
        ("messages_app", "download"),
        ("messages_app", "lookup"),
        ("messages_app", "recent"),
        ("messages_app", "scheduled-list"),
        ("messages_app", "search"),
        ("messages_app", "transcribe"),
        ("profile_app", "get"),
        ("stories_app", "list"),
        ("topics_app", "list"),
    }
    delegated_mutating = {("invites_app", "approve"), ("invites_app", "decline")}
    checked_groups = {
        "groups_app",
        "topics_app",
        "members_app",
        "bots_app",
        "chats_app",
        "messages_app",
        "notifications_app",
        "folders_app",
        "invites_app",
        "contacts_app",
        "profile_app",
        "stories_app",
    }
    base = Path(__file__).resolve().parents[1] / "src" / "telegram_assistant" / "cli"
    for fname in ("main.py", "messages_extras.py", "profile_dialogs.py", "stories.py"):
        src = (base / fname).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "command"
                ):
                    grp = dec.func.value.id if isinstance(dec.func.value, ast.Name) else "?"
                    cmd = (
                        dec.args[0].value
                        if dec.args and isinstance(dec.args[0], ast.Constant)
                        else node.name
                    )
                    if grp not in checked_groups or (grp, cmd) in delegated_mutating:
                        continue
                    body = ast.get_source_segment(src, node) or ""
                    has_guard = (
                        "_require_cli_not_quarantined" in body or "check_quarantine=True" in body
                    )
                    if (grp, cmd) in read_only:
                        assert not has_guard, f"read-only {grp}.{cmd} has quarantine guard"
                    else:
                        assert has_guard, f"mutating {grp}.{cmd} missing quarantine guard"


# ---------------------------------------------------------------------------
# Finding #8: configure_shared_manager sets account_id and database_path
# ---------------------------------------------------------------------------


def test_configure_shared_manager_sets_account_id_and_database_path(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg_path = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")

    try:
        mgr = configure_shared_manager(
            effective, client_factory=lambda *_a, **_kw: _StubClient()
        )
        assert mgr._account_id == "w2"
        assert mgr._database_path == default_database_path(effective)
        asyncio.run(mgr.state())
        rows = {
            r["account_id"]: r
            for r in RateGateStore(default_database_path(effective)).list_account_identities()
        }
        assert rows["w2"]["user_id"] == 888002
        assert rows["w2"]["username"] == "shared_w2"
    finally:
        _reset_shared_for_tests()

"""Regression tests for PR #31 re-review items 4, 6, 14, 16, and 18."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from telegram_assistant import account_management
from telegram_assistant.account_management import add_account, append_access_rule
from telegram_assistant.cli import accounts as cli_accounts
from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import ConfigError, load_config, load_config_from_text
from telegram_assistant.health import default_database_path
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.telegram_client.accounts import (
    AUTO_CLEAR_QUARANTINE_REASONS,
    AccountRegistry,
    collect_sibling_protected_accounts,
)
from telegram_assistant.telegram_client.session import (
    DEFAULT_CLI_SESSION_LOCK_TIMEOUT_SECONDS,
    DEFAULT_SESSION_LOCK_TIMEOUT_SECONDS,
    SessionLockError,
    TelethonSessionManager,
)


def _multi_account_config(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    extra_telegram: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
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
    return cfg_path, raw


class _StubClient:
    def __init__(self, *, authorized: bool = True, user_id: int = 222001, username: str = "w2_bot"):
        self.authorized = authorized
        self.user_id = user_id
        self.username = username

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    def is_connected(self) -> bool:
        return True

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def get_me(self) -> Any:
        return SimpleNamespace(id=self.user_id, username=self.username, first_name="W2")

    async def send_code_request(self, _phone: str) -> None:
        pass

    async def sign_in(self, **_kwargs: Any) -> None:
        self.authorized = True


# ---------------------------------------------------------------------------
# Item 4: account_identities persisted when database_path is omitted / in CLI auth
# ---------------------------------------------------------------------------


def test_registry_without_database_path_persists_identities_to_default_db(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    registry = AccountRegistry(
        cfg,
        client_factory=lambda *_a, **_kw: _StubClient(user_id=900202, username="worker_two"),
    )
    assert registry._database_path is None

    # Direct record/list without database_path must fall back to default_database_path(cfg).
    registry.record_account_identity("w1", user_id=900101, username="worker_one")
    rows = {r["account_id"]: r for r in registry.list_account_identities()}
    assert rows["w1"]["user_id"] == 900101
    assert rows["w1"]["username"] == "worker_one"

    # Session manager built by get_manager() also receives default_database_path(cfg).
    mgr = registry.get_manager("w2")
    assert mgr._database_path == default_database_path(cfg)
    assert mgr._account_id == "w2"
    asyncio.run(mgr.state())

    protected = collect_sibling_protected_accounts(cfg)
    assert "900202" in protected
    assert "@worker_two" in protected
    assert "900101" in protected


def test_cli_build_session_manager_sets_account_id_and_db_and_auth_records_identity(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)

    token = cli_main._account_selection.set("w2")
    try:
        mgr = cli_main._build_session_manager(cfg_path)
    finally:
        cli_main._account_selection.reset(token)

    assert mgr._account_id == "w2"
    assert mgr._database_path == cli_main.default_database_path(cfg)

    real_build = cli_main._build_session_manager

    def _patched(path: Path | None, **kwargs: Any) -> TelethonSessionManager:
        manager = real_build(path, **kwargs)
        manager._factory = lambda *_a, **_kw: _StubClient(
            authorized=True, user_id=777002, username="cli_w2"
        )
        return manager

    monkeypatch.setattr(cli_main, "_build_session_manager", _patched)
    res = CliRunner().invoke(
        cli_main.app, ["auth", "--account", "w2", "--config", str(cfg_path)]
    )
    assert res.exit_code == 0, res.output

    protected = collect_sibling_protected_accounts(cfg, cli_main.default_database_path(cfg))
    assert "777002" in protected
    assert "@cli_w2" in protected


# ---------------------------------------------------------------------------
# Item 6: Only account_banned is auto-cleared on auth / session import
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["account_peer_flood", "account_frozen"])
def test_rate_gate_and_registry_clear_quarantine_reason_filter(
    minimal_config_yaml: str, tmp_path: Path, reason: str
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    db_path = default_database_path(cfg)
    store = RateGateStore(db_path)

    store.record_quarantine("w2", reason, until_ts=None)
    assert store.clear_quarantine("w2", only_reasons=AUTO_CLEAR_QUARANTINE_REASONS) is False
    assert store.is_quarantined("w2") is True

    # Empty only_reasons deletes nothing.
    assert store.clear_quarantine("w2", only_reasons=()) is False
    assert store.is_quarantined("w2") is True

    # Explicit clear (only_reasons=None) removes any reason.
    registry = AccountRegistry(cfg)
    assert registry.clear_quarantine("w2", database_path=db_path) is True
    assert store.is_quarantined("w2") is False

    # account_banned IS cleared by AUTO_CLEAR_QUARANTINE_REASONS.
    store.record_quarantine("w2", "account_banned", until_ts=None)
    assert registry.clear_quarantine(
        "w2", database_path=db_path, only_reasons=AUTO_CLEAR_QUARANTINE_REASONS
    ) is True
    assert store.is_quarantined("w2") is False


@pytest.mark.parametrize("already_authorized", [True, False])
@pytest.mark.parametrize("reason,should_clear", [
    ("account_peer_flood", False),
    ("account_frozen", False),
    ("account_banned", True),
])
def test_cli_auth_code_only_clears_account_banned(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    already_authorized: bool,
    reason: str,
    should_clear: bool,
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    db_path = cli_main.default_database_path(cfg)
    registry = AccountRegistry(cfg)
    registry.record_quarantine("w2", reason, until_ts=None, database_path=db_path)

    real_build = cli_main._build_session_manager

    def _patched(path: Path | None, **kwargs: Any) -> TelethonSessionManager:
        manager = real_build(path, **kwargs)
        manager._factory = lambda *_a, **_kw: _StubClient(
            authorized=already_authorized, user_id=555002, username="auth_w2"
        )
        return manager

    monkeypatch.setattr(cli_main, "_build_session_manager", _patched)
    res = CliRunner().invoke(
        cli_main.app,
        ["auth", "--account", "w2", "--config", str(cfg_path)],
        input="+15550000002\n12345\n" if not already_authorized else None,
    )
    assert res.exit_code == 0, res.output
    assert registry.is_quarantined("w2", database_path=db_path) is (not should_clear)


@pytest.mark.parametrize("reason,should_clear", [
    ("account_peer_flood", False),
    ("account_frozen", False),
    ("account_banned", True),
])
def test_add_account_import_only_clears_account_banned(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    should_clear: bool,
) -> None:
    from telegram_assistant.telegram_client import session_import

    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    db_path = default_database_path(cfg)
    registry = AccountRegistry(cfg)
    registry.record_quarantine("new_acc", reason, until_ts=None, database_path=db_path)

    src = tmp_path / "src.session"
    src.write_bytes(b"fake")

    async def _fake_import(_source: Any, dest: Path, **_kw: Any) -> dict[str, Any]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"imported")
        return {}

    monkeypatch.setattr(session_import, "import_session", _fake_import)
    asyncio.run(
        add_account(
            "new_acc",
            config=cfg_path,
            source=src,
            accounts_dir=tmp_path / "accounts",
        )
    )
    assert registry.is_quarantined("new_acc", database_path=db_path) is (not should_clear)

    # Explicit operator command still clears any remaining quarantine.
    if not should_clear:
        res = CliRunner().invoke(
            cli_accounts.accounts_app,
            ["clear-quarantine", "--id", "new_acc", "--config", str(cfg_path)],
        )
        assert res.exit_code == 0, res.output
        assert registry.is_quarantined("new_acc", database_path=db_path) is False


# ---------------------------------------------------------------------------
# Item 14: YAML 1.1 safe quoting and load_config_from_text validation on write
# ---------------------------------------------------------------------------


def test_account_management_quotes_yaml11_scalars_for_keys_and_values(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)

    # Adding an account whose ID is YAML 1.1 boolean "no" must stay a string key.
    asyncio.run(
        add_account("no", config=cfg_path, accounts_dir=tmp_path / "accounts")
    )
    reloaded = load_config(cfg_path)
    assert "no" in reloaded.accounts

    # Adding access rules with YAML 1.1 boolean/sexagesimal folder names must stay strings.
    append_access_rule({"folder": "On", "permission": "read"}, account_id="no", config=cfg_path)
    append_access_rule({"folder": "Off", "permission": "read"}, account_id="no", config=cfg_path)
    append_access_rule({"folder": "1:30", "permission": "read"}, account_id="no", config=cfg_path)
    reloaded_after = load_config(cfg_path)
    rules = reloaded_after.accounts["no"].access.rules
    assert [r.folder for r in rules] == ["On", "Off", "1:30"]


def test_account_management_write_validates_yaml_text_before_replace(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    original_bytes = cfg_path.read_bytes()
    data = account_management._read(cfg_path)

    def _boom(_text: str, *, source: str = "<string>") -> Any:
        raise ConfigError(f"YAML 1.1 rejected {source}")

    monkeypatch.setattr(account_management, "load_config_from_text", _boom)
    with pytest.raises(ConfigError, match="YAML 1.1 rejected"):
        account_management._write(cfg_path, data)

    assert cfg_path.read_bytes() == original_bytes


# ---------------------------------------------------------------------------
# Item 16: CLI members bulk-remove passes pacer and checks quarantine
# ---------------------------------------------------------------------------


def test_cli_members_bulk_remove_passes_pacer_rate_gate_and_account_id(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, _ = _multi_account_config(
        minimal_config_yaml,
        tmp_path,
        extra_telegram={"invite_min_interval_seconds": 3.0, "invite_daily_limit": 10},
    )
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")

    captured: dict[str, Any] = {}

    class _DummyMgr:
        async def disconnect(self) -> None:
            pass

    async def _open() -> tuple[Any, Any]:
        return object(), object()

    async def _resolve_chat(**_kw: Any) -> tuple[int, Any]:
        return -100123456, None

    async def _fake_bulk_remove(**kwargs: Any) -> tuple[Any, Any]:
        captured.update(kwargs)
        result = SimpleNamespace(to_dict=lambda: {"status": "completed", "items": []})
        op = SimpleNamespace(status=SimpleNamespace(value="completed"))
        return result, op

    import telegram_assistant.members as members_pkg

    monkeypatch.setattr(cli_main, "_build_member_backends", lambda _p: (effective, _DummyMgr(), None, _open))
    monkeypatch.setattr(cli_main, "_cli_resolve_chat_and_authorizer", _resolve_chat)
    monkeypatch.setattr(members_pkg, "bulk_remove_members", _fake_bulk_remove)

    res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "members",
            "bulk-remove",
            "--chat-id",
            "-100123456",
            "--user",
            "@target_user",
            "--yes",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured["pacer"] is not None
    assert captured["rate_gate"] is not None
    assert captured["account_id"] == "w2"


@pytest.mark.parametrize("scope", ["shared", "account"])
def test_cli_members_bulk_remove_blocks_quarantined_account_before_connect(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    _, effective = AccountRegistry(cfg).resolve("w2")
    db_path = cli_main.default_database_path(cfg)

    if scope == "shared":
        AccountRegistry(cfg).record_quarantine("w2", "account_peer_flood", until_ts=None, database_path=db_path)
    else:
        RateGateStore(db_path, account_id="w2").record_quarantine("w2", "account_frozen", until_ts=None)

    opened = False

    class _DummyMgr:
        async def disconnect(self) -> None:
            pass

    async def _open() -> tuple[Any, Any]:
        nonlocal opened
        opened = True
        return object(), object()

    monkeypatch.setattr(cli_main, "_build_member_backends", lambda _p: (effective, _DummyMgr(), None, _open))

    res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "members",
            "bulk-remove",
            "--chat-id",
            "-100123456",
            "--user",
            "@target_user",
            "--yes",
            "--config",
            str(cfg_path),
        ],
    )
    assert res.exit_code == 1
    assert "account safety error" in res.output
    assert opened is False

    # --dry-run must NOT be blocked by quarantine.
    dry_res = CliRunner().invoke(
        cli_main.app,
        [
            "--account",
            "w2",
            "members",
            "bulk-remove",
            "--chat-id",
            "-100123456",
            "--user",
            "@target_user",
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert dry_res.exit_code == 0, dry_res.output
    assert json.loads(dry_res.output)["dry_run"] is True


# ---------------------------------------------------------------------------
# Item 18: Configurable session_lock_timeout_seconds (CLI default 30s, server 0.2s)
# ---------------------------------------------------------------------------


def test_session_lock_timeout_defaults_and_yaml_override(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    assert cfg.telegram.session_lock_timeout_seconds is None

    # Non-CLI manager keeps fast 0.2s default.
    server_mgr = TelethonSessionManager(cfg.telegram)
    assert server_mgr._lock_timeout == pytest.approx(DEFAULT_SESSION_LOCK_TIMEOUT_SECONDS)

    # CLI manager defaults to 30.0s when unset in YAML.
    cli_mgr = cli_main._build_session_manager(cfg_path)
    assert cli_mgr._lock_timeout == pytest.approx(DEFAULT_CLI_SESSION_LOCK_TIMEOUT_SECONDS)

    # Explicit YAML setting overrides both server and CLI managers.
    override_path, _ = _multi_account_config(
        minimal_config_yaml, tmp_path / "ov", extra_telegram={"session_lock_timeout_seconds": 4.5}
    )
    override_cfg = load_config(override_path)
    assert TelethonSessionManager(override_cfg.telegram)._lock_timeout == pytest.approx(4.5)
    assert cli_main._build_session_manager(override_path)._lock_timeout == pytest.approx(4.5)

    # Negative values are rejected by schema validation.
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["session_lock_timeout_seconds"] = -0.5
    with pytest.raises((ConfigError, ValidationError)):
        load_config_from_text(yaml.safe_dump(raw))


def test_parallel_cli_managers_serialize_instead_of_failing_at_0_2s(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg_path, _ = _multi_account_config(minimal_config_yaml, tmp_path)
    cfg = load_config(cfg_path)
    session_file = Path(cfg.telegram.session_path)

    # Server default (0.2s) fails fast while lock is held for 0.45s.
    holder = TelethonSessionManager(
        cfg.telegram,
        client_factory=lambda *_a, **_kw: _StubClient(),
        lock_session=True,
        lock_timeout_seconds=DEFAULT_CLI_SESSION_LOCK_TIMEOUT_SECONDS,
    )
    holder._acquire_session_file_lock(session_file)
    fast = TelethonSessionManager(
        cfg.telegram,
        client_factory=lambda *_a, **_kw: _StubClient(),
        lock_session=True,
    )
    with pytest.raises(SessionLockError):
        fast._acquire_session_file_lock(session_file)

    # Release holder after 0.45s; a CLI-timeout waiter must acquire cleanly.
    def _release_later() -> None:
        time.sleep(0.45)
        holder._release_session_file_lock()

    t = threading.Thread(target=_release_later)
    t.start()
    waiter = cli_main._build_session_manager(cfg_path)
    waiter._lock_session = True
    try:
        started = time.monotonic()
        waiter._acquire_session_file_lock(session_file)
        elapsed = time.monotonic() - started
        assert elapsed >= 0.35
    finally:
        waiter._release_session_file_lock()
        t.join(timeout=5.0)

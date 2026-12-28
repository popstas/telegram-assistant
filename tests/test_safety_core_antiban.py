"""Comprehensive tests for Track A Core Safety & Anti-Ban Infrastructure."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml

from telegram_assistant.config import ConfigError, load_config, load_config_from_text
from telegram_assistant.config.models import (
    PlanfixConfig,
    PlanfixPluginConfig,
    WatcherWebhookConfig,
)
from telegram_assistant.health import (
    SESSION_AUTHORIZED,
    SESSION_DISCONNECTED,
    collect_health,
)
from telegram_assistant.messages.pacing import Pacer, sleep_step
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    RoleAssignmentUnavailable,
    RoleUnavailable,
)
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    BudgetExceededError,
    PeerFloodAccountError,
    classify_account_safety_error,
)
from telegram_assistant.telegram_client.session import (
    SessionLockError,
    TelethonSessionManager,
)
from telegram_assistant.telegram_client.session_import import (
    create_session_client,
    ensure_code_login_profile,
    generate_device_model,
    import_tdata,
    load_session_profile,
)
from telegram_assistant.worker.queue import FloodWaitError

# ---------------------------------------------------------------------------
# 1. telegram_client/errors.py
# ---------------------------------------------------------------------------


def test_account_safety_error_hierarchy_and_defaults() -> None:
    pf = PeerFloodAccountError(account_id="acc1")
    assert isinstance(pf, AccountSafetyError)
    assert isinstance(pf, RuntimeError)
    assert pf.code == "account_peer_flood"
    assert pf.account_id == "acc1"
    assert pf.quarantine_seconds == 86400

    frozen = AccountFrozenError(account_id="acc2")
    assert isinstance(frozen, AccountSafetyError)
    assert frozen.code == "account_frozen"
    assert frozen.account_id == "acc2"
    assert frozen.quarantine_seconds is None

    banned = AccountBannedError(account_id="acc3")
    assert isinstance(banned, AccountSafetyError)
    assert banned.code == "account_banned"
    assert banned.account_id == "acc3"

    budget = BudgetExceededError(
        scope="group_create", window="hourly", limit=3, retry_after_seconds=120.5
    )
    assert isinstance(budget, RuntimeError)
    assert budget.scope == "group_create"
    assert budget.window == "hourly"
    assert budget.limit == 3
    assert budget.retry_after_seconds == pytest.approx(120.5)
    assert "group_create" in str(budget)


def test_classify_account_safety_error_detects_all_telethon_incidents() -> None:
    class PeerFloodError(Exception):
        pass

    class UserDeactivatedBanError(Exception):
        pass

    class AuthKeyUnregisteredError(Exception):
        pass

    class SessionRevokedError(Exception):
        pass

    class AuthKeyDuplicatedError(Exception):
        pass

    class RPCError(Exception):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.message = message

    pf = classify_account_safety_error(
        PeerFloodError("Too many requests"), account_id="a1", quarantine_seconds=3600
    )
    assert isinstance(pf, PeerFloodAccountError)
    assert pf.account_id == "a1"
    assert pf.quarantine_seconds == 3600

    for exc in (
        UserDeactivatedBanError("banned"),
        AuthKeyUnregisteredError("unregistered"),
        SessionRevokedError("revoked"),
        AuthKeyDuplicatedError("duplicated"),
    ):
        classified = classify_account_safety_error(exc, account_id="a2")
        assert isinstance(classified, AccountBannedError)
        assert classified.code == "account_banned"
        assert classified.account_id == "a2"

    for frozen_msg in ("FROZEN_METHOD_INVALID", "FROZEN_PARTICIPANT_MISSING"):
        classified = classify_account_safety_error(RPCError(frozen_msg), account_id="a3")
        assert isinstance(classified, AccountFrozenError)
        assert classified.code == "account_frozen"
        assert classified.account_id == "a3"

    # Existing AccountSafetyError enriches missing account_id and passes through
    already = PeerFloodAccountError("already classified")
    enriched = classify_account_safety_error(already, account_id="a4")
    assert isinstance(enriched, PeerFloodAccountError)
    assert enriched.account_id == "a4"

    # Unrelated errors return None
    assert classify_account_safety_error(ValueError("bad input")) is None
    assert classify_account_safety_error(FloodWaitError(15.0)) is None


# ---------------------------------------------------------------------------
# 2. config/models.py
# ---------------------------------------------------------------------------


def test_config_safety_and_watcher_defaults_are_non_breaking(minimal_config_yaml: str) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    tg = cfg.telegram
    assert tg.invite_only is False
    assert tg.pacing_jitter_ratio == 0.0
    assert tg.group_create_step_delay_seconds == 0.0
    assert tg.group_create_min_interval_seconds == 0.0
    assert tg.group_create_hourly_limit == 0
    assert tg.group_create_daily_limit == 0
    assert tg.invite_min_interval_seconds == 0.0
    assert tg.invite_daily_limit == 0
    assert tg.peer_flood_quarantine_seconds == 86400
    assert tg.flood_sleep_threshold == 10
    assert tg.allow_remote_invite_join is False
    assert tg.auto_post_login is True
    assert tg.tz_offset is None

    assert PlanfixConfig is PlanfixPluginConfig
    assert cfg.plugins.planfix.cleanup_delay_seconds == 0.0
    assert cfg.plugins.planfix.cleanup_jitter_ratio == 0.0

    w = cfg.watcher
    assert w.silence_probe_seconds == 600.0
    assert w.enable_fts is False
    assert w.retain_days == 30
    assert w.mode == "failover"
    assert w.accounts == []
    assert w.enrich_join_requests is False
    assert w.enrich_invite_links is False
    assert w.webhooks == []


def test_config_watcher_track_b_and_webhook_validation(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        "w1": {**raw["telegram"], "session_path": str(tmp_path / "w1.session")},
        "w2": {**raw["telegram"], "session_path": str(tmp_path / "w2.session")},
    }
    raw["watcher"] = {
        "enabled": True,
        "mode": "multi_active",
        "accounts": ["w1", "w2"],
        "silence_probe_seconds": 300.0,
        "enable_fts": True,
        "retain_days": 14,
        "enrich_join_requests": True,
        "enrich_invite_links": True,
        "webhooks": [
            {
                "id": "crm",
                "url": "https://example.test/hook",
                "secret": "s3cr3t",
                "kinds": ["message"],
                "folders": ["Clients"],
                "chat_ids": [-100123],
                "max_retries": 3,
                "timeout_seconds": 5.0,
                "batch_size": 10,
            }
        ],
    }
    cfg = load_config_from_text(yaml.safe_dump(raw))
    assert cfg.watcher.mode == "multi_active"
    assert cfg.watcher.accounts == ["w1", "w2"]
    assert cfg.watcher.enable_fts is True
    assert len(cfg.watcher.webhooks) == 1
    assert isinstance(cfg.watcher.webhooks[0], WatcherWebhookConfig)
    assert cfg.watcher.webhooks[0].id == "crm"

    # Unknown watcher account in multi_active mode fails validation
    raw["watcher"]["accounts"] = ["w1", "ghost"]
    with pytest.raises(ConfigError, match="unregistered accounts"):
        load_config_from_text(yaml.safe_dump(raw))


def test_shared_proxy_warnings_reports_only_enabled_shared_proxies(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        "a1": {
            **raw["telegram"],
            "session_path": str(tmp_path / "a1.session"),
            "proxy_url": "socks5://user1:secret1@proxy.local:1080",
        },
        "a2": {
            **raw["telegram"],
            "session_path": str(tmp_path / "a2.session"),
            "proxy_url": "socks5://user2:secret2@proxy.local:1080",
        },
        "a3": {
            **raw["telegram"],
            "session_path": str(tmp_path / "a3.session"),
            "proxy_url": "socks5://proxy2.local:1080",
        },
        "disabled_dup": {
            **raw["telegram"],
            "session_path": str(tmp_path / "a4.session"),
            "proxy_url": "socks5://proxy2.local:1080",
            "enabled": False,
        },
        "no_proxy": {
            **raw["telegram"],
            "session_path": str(tmp_path / "a5.session"),
        },
    }
    cfg = load_config_from_text(yaml.safe_dump(raw))
    warnings = cfg.shared_proxy_warnings()
    assert len(warnings) == 1
    assert "a1, a2" in warnings[0]
    assert "socks5://proxy.local:1080" in warnings[0]
    # Credentials must never leak into warning text
    assert "secret1" not in warnings[0]
    assert "secret2" not in warnings[0]


# ---------------------------------------------------------------------------
# 3. persistence/rate_gate.py & messages/pacing.py
# ---------------------------------------------------------------------------


def test_rate_gate_quarantine_lifecycle(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    store = RateGateStore(db)
    assert store.is_quarantined("acc1", now=1000.0) is False
    assert store.get_quarantine("acc1", now=1000.0) is None

    # Timed quarantine
    store.record_quarantine("acc1", "account_peer_flood", until_ts=2000.0, now=1000.0)
    assert store.is_quarantined("acc1", now=1500.0) is True
    rec = store.get_quarantine("acc1", now=1500.0)
    assert rec is not None
    assert rec["reason"] == "account_peer_flood"
    assert rec["until_ts"] == 2000.0

    # Cross-instance persistence
    store2 = RateGateStore(db)
    assert store2.is_quarantined("acc1", now=1999.0) is True
    # Expired at until_ts
    assert store2.is_quarantined("acc1", now=2000.0) is False
    assert store2.get_quarantine("acc1", now=2000.0) is None

    # Indefinite quarantine (until_ts=None)
    store.record_quarantine("acc2", "account_frozen", until_ts=None, now=1000.0)
    assert store.is_quarantined("acc2", now=999_999_999.0) is True

    store.clear_quarantine("acc2")
    assert store.is_quarantined("acc2", now=1000.0) is False


def test_rate_gate_operation_budgets_hourly_and_daily(tmp_path: Path) -> None:
    store = RateGateStore(tmp_path / "state.db")

    # Zero limits are a no-op
    for _ in range(5):
        store.check_and_consume_budget("group_create", hourly_limit=0, daily_limit=0, now=1000.0)

    # Hourly limit = 2, daily limit = 3
    store.check_and_consume_budget("group_create", hourly_limit=2, daily_limit=3, now=1000.0)
    store.check_and_consume_budget("group_create", hourly_limit=2, daily_limit=3, now=1100.0)
    with pytest.raises(BudgetExceededError) as exc_info:
        store.check_and_consume_budget("group_create", hourly_limit=2, daily_limit=3, now=1200.0)
    assert exc_info.value.scope == "group_create"
    assert exc_info.value.window == "hourly"
    assert exc_info.value.limit == 2
    assert exc_info.value.retry_after_seconds == pytest.approx(3400.0)

    # After 1 hour passes (> 1000 + 3600), hourly window frees up, 3rd daily call succeeds
    store.check_and_consume_budget("group_create", hourly_limit=2, daily_limit=3, now=4700.0)

    # 4th call within 24h trips daily limit
    with pytest.raises(BudgetExceededError) as daily_exc:
        store.check_and_consume_budget("group_create", hourly_limit=2, daily_limit=3, now=9000.0)
    assert daily_exc.value.window == "daily"
    assert daily_exc.value.limit == 3

    # After 24h (> 1000 + 86400), daily window opens again
    store.check_and_consume_budget("group_create", hourly_limit=2, daily_limit=3, now=87500.0)


@pytest.mark.asyncio
async def test_pacer_jitter_budgets_and_sleep_step(tmp_path: Path) -> None:
    store = RateGateStore(tmp_path / "state.db")
    sleeps: list[float] = []
    now = 1000.0

    async def fake_sleep(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    pacer = Pacer(
        store,
        min_interval_seconds=10.0,
        jitter_ratio=0.3,
        hourly_limit=2,
        sleep=fake_sleep,
        clock=lambda: now,
        # Deterministic upper jitter factor (1.3 -> interval = 13.0s)
        rand_uniform=lambda lo, hi: hi,
    )

    calls = 0

    async def flaky_once() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise FloodWaitError(2.0)
        return "ok"

    # First run hits a FLOOD_WAIT once and retries; budget must only be consumed ONCE!
    assert await pacer.run("create:acc1", flaky_once) == "ok"
    assert calls == 2

    # Second run succeeds (consumes 2nd hourly budget slot)
    async def ok_op() -> str:
        return "second"

    assert await pacer.run("create:acc1", ok_op) == "second"
    assert any(s > 0 for s in sleeps)

    # Third run within the same hour raises BudgetExceededError before calling op
    with pytest.raises(BudgetExceededError) as exc_info:
        await pacer.run("create:acc1", ok_op)
    assert exc_info.value.window == "hourly"

    # Verify sleep_step helper
    step_sleeps: list[float] = []

    async def rec_sleep(sec: float) -> None:
        step_sleeps.append(sec)

    assert await sleep_step(0.0, 0.5, sleep=rec_sleep) == 0.0
    assert step_sleeps == []

    slept = await sleep_step(4.0, 0.25, sleep=rec_sleep, rand_uniform=lambda lo, hi: lo)
    assert slept == pytest.approx(3.0)
    assert step_sleeps == [pytest.approx(3.0)]


# ---------------------------------------------------------------------------
# 4. observability/alerts.py
# ---------------------------------------------------------------------------


def test_account_safety_alert_types() -> None:
    assert AlertType.ACCOUNT_FROZEN.value == "account_frozen"
    assert AlertType.ACCOUNT_BANNED.value == "account_banned"
    assert AlertType.ACCOUNT_PEER_FLOOD.value == "account_peer_flood"

    event = AlertEvent(
        type=AlertType.ACCOUNT_PEER_FLOOD,
        message="Account quarantined due to PEER_FLOOD",
        severity="error",
        context={"account_id": "sales"},
    )
    payload = event.to_dict()
    assert payload["type"] == "account_peer_flood"
    assert payload["context"]["account_id"] == "sales"


# ---------------------------------------------------------------------------
# 5. telegram_client/session_import.py
# ---------------------------------------------------------------------------


def _make_telethon_session(path: Path, key: bytes = b"x" * 256) -> None:
    from telethon.crypto import AuthKey
    from telethon.sessions import SQLiteSession

    session = SQLiteSession(str(path))
    session.set_dc(2, "149.154.167.51", 443)
    session.auth_key = AuthKey(key)
    session.save()
    session.close()


def test_create_session_client_sets_flood_sleep_threshold_zero_and_tz_offset(
    tmp_path: Path,
) -> None:
    session = tmp_path / "plain.session"
    client = create_session_client(str(session), 12345, "hash123", tz_offset=10800)
    try:
        assert client.flood_sleep_threshold == 10
        params = client._init_request.params
        assert params is not None
        assert params.value[0].key == "tz_offset"
        assert params.value[0].value.value == 10800
    finally:
        client.session.close()

    # Explicit 0 override disables Telethon's internal flood sleep
    client_zero = create_session_client(
        str(tmp_path / "plain_zero.session"), 12345, "hash123", flood_sleep_threshold=0
    )
    try:
        assert client_zero.flood_sleep_threshold == 0
    finally:
        client_zero.session.close()

    # Explicit non-default override still works
    client2 = create_session_client(
        str(tmp_path / "plain2.session"), 12345, "hash123", flood_sleep_threshold=30
    )
    try:
        assert client2.flood_sleep_threshold == 30
    finally:
        client2.session.close()


def test_create_session_client_opentele2_auto_post_login_and_tz_offset(tmp_path: Path) -> None:
    pytest.importorskip("opentele2")
    session = tmp_path / "tdesk.session"
    session.with_suffix(".json").write_text(
        json.dumps(
            {
                "api_id": 2040,
                "api_hash": "abc",
                "device_model": "ThinkPad X1 Carbon 1234",
                "system_version": "Windows 11 x64",
                "app_version": "7.3.1 x64",
                "lang_pack": "tdesktop",
                "lang_code": "en",
                "system_lang_code": "en-US",
                "tz_offset": 18000,
            }
        ),
        encoding="utf-8",
    )
    client = create_session_client(
        str(session), 100, "fallback", auto_post_login=False
    )
    try:
        assert client.flood_sleep_threshold == 10
        assert client._auto_post_login is False
        assert client._init_request.params.value[0].key == "tz_offset"
        assert client._init_request.params.value[0].value.value == 18000
    finally:
        client.session.close()

    client_zero = create_session_client(
        str(session), 100, "fallback", auto_post_login=False, flood_sleep_threshold=0
    )
    try:
        assert client_zero.flood_sleep_threshold == 0
    finally:
        client_zero.session.close()


def test_ensure_code_login_profile_creates_realistic_stable_profile_and_preserves_existing(
    tmp_path: Path,
) -> None:
    s1 = tmp_path / "acc1.session"
    s2 = tmp_path / "acc2.session"
    p1 = ensure_code_login_profile(s1, 11111, "hash_a", tz_offset=10800)
    p2 = ensure_code_login_profile(s2, 11111, "hash_a")

    assert s1.with_suffix(".json").exists()
    assert p1["device_model"] != "arm64"
    assert p1["app_version"] != "1.46.0"
    assert p1["tz_offset"] == 10800
    # Distinct session paths receive distinct realistic device models
    assert p1["device_model"] != p2["device_model"]
    # Calling again does NOT overwrite existing sidecar
    p1_again = ensure_code_login_profile(s1, 99999, "different", device_model="ShouldNotOverwrite")
    assert p1_again == load_session_profile(s1)
    assert p1_again["api_id"] == 11111
    assert p1_again["device_model"] == p1["device_model"]


@pytest.mark.asyncio
async def test_import_tdata_assigns_unique_device_model_and_preserves_explicit(
    tmp_path: Path,
) -> None:
    pytest.importorskip("opentele2")
    from opentele2.api import API, UseCurrentSession
    from opentele2.tl import TelegramClient

    src1 = tmp_path / "src1.session"
    _make_telethon_session(src1)
    c1 = TelegramClient(str(src1), api=API.TelegramDesktop)
    c1.UserId = 10001
    td1 = await c1.ToTDesktop(UseCurrentSession)
    c1.session.close()
    tdata1 = tmp_path / "tdata1"
    assert td1.SaveTData(str(tdata1))

    src2 = tmp_path / "src2.session"
    _make_telethon_session(src2)
    c2 = TelegramClient(str(src2), api=API.TelegramDesktop)
    c2.UserId = 20002
    td2 = await c2.ToTDesktop(UseCurrentSession)
    c2.session.close()
    tdata2 = tmp_path / "tdata2"
    assert td2.SaveTData(str(tdata2))

    dest1 = tmp_path / "out1.session"
    dest2 = tmp_path / "out2.session"
    dest3 = tmp_path / "out3.session"

    await import_tdata(tdata1, dest1)
    await import_tdata(tdata2, dest2)
    await import_tdata(tdata1, dest3, device_model="Custom Workstation Pro")

    prof1 = load_session_profile(dest1)
    prof2 = load_session_profile(dest2)
    prof3 = load_session_profile(dest3)

    assert prof1["device_model"] != "Desktop"
    assert prof2["device_model"] != "Desktop"
    assert prof1["device_model"] != prof2["device_model"]
    assert prof1["device_model"] == generate_device_model(10001)
    assert prof3["device_model"] == "Custom Workstation Pro"


# ---------------------------------------------------------------------------
# 6. telegram_client/session.py & telegram_client/accounts.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_manager_file_lock_prevents_concurrent_open_and_releases_on_disconnect(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    session_file = tmp_path / "locked.session"
    session_file.write_bytes(b"placeholder")
    tg_cfg = cfg.telegram.model_copy(update={"session_path": str(session_file)})

    class DummyClient:
        def __init__(self, *args: Any, fail_connect: bool = False, **kwargs: Any) -> None:
            self.connected = False
            self.fail_connect = fail_connect

        def is_connected(self) -> bool:
            return self.connected

        async def connect(self) -> None:
            if self.fail_connect:
                raise OSError("network failed")
            self.connected = True

        async def disconnect(self) -> None:
            self.connected = False

    m1 = TelethonSessionManager(
        tg_cfg, client_factory=DummyClient, lock_session=True, lock_timeout_seconds=0.05
    )
    m2 = TelethonSessionManager(
        tg_cfg, client_factory=DummyClient, lock_session=True, lock_timeout_seconds=0.05
    )

    await m1.get_client()
    assert (tmp_path / "locked.session.lock").exists()

    with pytest.raises(SessionLockError, match="AUTH_KEY_DUPLICATED"):
        await m2.get_client()

    await m1.disconnect()

    # After m1 disconnects, m2 can acquire the lock cleanly
    await m2.get_client()
    await m2.disconnect()

    # Failed connect() must also release the file lock cleanly
    m_fail = TelethonSessionManager(
        tg_cfg,
        client_factory=lambda *a, **kw: DummyClient(*a, fail_connect=True, **kw),
        lock_session=True,
        lock_timeout_seconds=0.05,
    )
    with pytest.raises(OSError, match="network failed"):
        await m_fail.get_client()

    await m1.get_client()
    await m1.disconnect()


@pytest.fixture
def multi_role_config(minimal_config_yaml: str, tmp_path: Path):
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        name: {
            **raw["telegram"],
            "session_path": str(tmp_path / name / "session.session"),
        }
        for name in ("primary", "reserve")
    }
    raw["roles"] = {"worker": ["primary", "reserve"]}
    return load_config_from_text(yaml.safe_dump(raw))


@pytest.mark.asyncio
async def test_account_registry_skips_quarantined_and_never_cascades_bound_write(
    multi_role_config, tmp_path: Path
) -> None:
    db = tmp_path / "state.db"
    rate_gate = RateGateStore(db)
    rate_gate.record_quarantine("primary", "account_peer_flood", until_ts=None)

    registry = AccountRegistry(multi_role_config, rate_gate=rate_gate)
    probed: list[str] = []

    async def probe(account_id: str) -> bool:
        probed.append(account_id)
        return True

    # New read skips quarantined primary without probing it
    selected = await registry.resolve_role("worker", database_path=db, probe=probe)
    assert selected == "reserve"
    assert probed == ["reserve"]

    # Bind a write request to reserve
    probed.clear()
    selected_write = await registry.resolve_role(
        "worker", "req-write-1", write=True, fingerprint="fp1", database_path=db, probe=probe
    )
    assert selected_write == "reserve"

    # Now quarantine reserve and unquarantine primary:
    # retrying the already-bound write MUST fail with RoleAssignmentUnavailable
    # and MUST NOT cascade-retry to primary!
    rate_gate.clear_quarantine("primary")
    rate_gate.record_quarantine("reserve", "account_frozen", until_ts=None)
    probed.clear()
    with pytest.raises(RoleAssignmentUnavailable, match="quarantined"):
        await registry.resolve_role(
            "worker", "req-write-1", write=True, fingerprint="fp1", database_path=db, probe=probe
        )
    assert probed == []

    # When ALL candidates are quarantined, emit clear RoleUnavailable mentioning quarantined accounts
    rate_gate.record_quarantine("primary", "account_banned", until_ts=None)
    with pytest.raises(RoleUnavailable, match="quarantined"):
        await registry.resolve_role("worker", database_path=db, probe=probe)
    assert probed == []


@pytest.mark.asyncio
async def test_account_registry_quarantines_candidate_on_frozen_probe_error(
    multi_role_config, tmp_path: Path
) -> None:
    db = tmp_path / "state.db"
    registry = AccountRegistry(multi_role_config)
    probed: list[str] = []

    class FakeFrozenError(Exception):
        message = "FROZEN_METHOD_INVALID"

    async def probe(account_id: str) -> bool:
        probed.append(account_id)
        if account_id == "primary":
            raise FakeFrozenError("FROZEN_METHOD_INVALID")
        return True

    selected = await registry.resolve_role("worker", database_path=db, probe=probe)
    assert selected == "reserve"
    assert probed == ["primary", "reserve"]
    assert registry.is_quarantined("primary", database_path=db) is True

    # Subsequent selection skips primary without probing it again
    probed.clear()
    assert await registry.resolve_role("worker", database_path=db, probe=probe) == "reserve"
    assert probed == ["reserve"]


@pytest.mark.asyncio
async def test_account_registry_reads_account_scoped_rate_gate_quarantine(
    multi_role_config, tmp_path: Path
) -> None:
    db = tmp_path / "state.db"
    # Quarantine recorded on account-private store (as a child HTTP app would write)
    per_account_gate = RateGateStore(db, account_id="primary")
    per_account_gate.record_quarantine("primary", "account_peer_flood", until_ts=None)

    registry = AccountRegistry(multi_role_config)
    probed: list[str] = []

    async def probe(account_id: str) -> bool:
        probed.append(account_id)
        return True

    selected = await registry.resolve_role("worker", database_path=db, probe=probe)
    assert selected == "reserve"
    assert probed == ["reserve"]


# ---------------------------------------------------------------------------
# 7. health.py & http_api/accounts.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiaccount_health_is_passive_and_caches_auth_without_get_me(
    account_app,
) -> None:
    app, config, _ = account_app
    events: list[tuple[str, str]] = []

    class CountingClient:
        def __init__(self, path: str, *args: Any, **kwargs: Any) -> None:
            self.path = path
            self.connected = False

        def is_connected(self) -> bool:
            return self.connected

        async def connect(self) -> None:
            self.connected = True
            events.append(("connect", self.path))

        async def is_user_authorized(self) -> bool:
            events.append(("is_user_authorized", self.path))
            return True

        async def get_me(self) -> Any:
            events.append(("get_me", self.path))
            return SimpleNamespace(id=123)

        async def disconnect(self) -> None:
            self.connected = False

    app.state.account_runtime.registry = AccountRegistry(
        config, client_factory=CountingClient
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Repeated /health while accounts are sleeping must do ZERO connects and ZERO get_me
            for _ in range(3):
                resp = await client.get("/health")
                assert resp.status_code == 200
                body = resp.json()
                assert body["telegram_session"] == SESSION_DISCONNECTED
                assert body["connected_accounts"] == 0
                assert body["authorized_accounts"] == 0
            assert events == []

            # Connect one account via normal usage
            await app.state.account_runtime.get_state("sales")
            events.clear()

            # Repeated /health calls use TTL-cached authorization (0 RPCs, 0 get_me)
            # and omit per-account details on the public unauthenticated endpoint.
            for _ in range(3):
                resp = await client.get("/health")
                assert resp.status_code == 200
                body = resp.json()
                assert body["telegram_session"] == "partial"
                assert body["account_count"] == 2
                assert body["connected_accounts"] == 1
                assert body["authorized_accounts"] == 1
                assert body["quarantined_accounts"] == 0
                assert "accounts" not in body
            assert events == []

            detailed = await app.state.account_runtime.health(include_accounts=True)
            assert detailed["accounts"]["sales"]["connected"] is True
            assert detailed["accounts"]["sales"]["telegram_session"] == SESSION_AUTHORIZED
            assert detailed["accounts"]["finance"]["connected"] is False
            assert detailed["accounts"]["finance"]["telegram_session"] == SESSION_DISCONNECTED

            # Explicit active_probe=True still probes all enabled accounts when requested
            active = await app.state.account_runtime.health(active_probe=True)
            assert active["telegram_session"] == SESSION_AUTHORIZED
            assert active["authorized_accounts"] == 2
            assert "accounts" not in active
            assert any(op == "connect" and "finance" in path for op, path in events)
    finally:
        await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_collect_health_passive_mode_does_not_connect(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    tg = cfg.telegram.model_copy(update={"session_path": str(tmp_path / "s.session")})
    connects = 0

    class Client:
        async def connect(self) -> None:
            nonlocal connects
            connects += 1

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            return SimpleNamespace(id=1)

        async def disconnect(self) -> None:
            pass

    manager = TelethonSessionManager(tg, client_factory=lambda *a, **kw: Client())
    passive = await collect_health(
        cfg,
        session_manager=manager,
        database_path=tmp_path / "state.db",
        active_probe=False,
    )
    assert passive.telegram_session == SESSION_DISCONNECTED
    assert connects == 0

    # Active probe (default, used by CLI health) still connects and checks state
    active = await collect_health(
        cfg,
        session_manager=manager,
        database_path=tmp_path / "state.db",
        active_probe=True,
    )
    assert active.telegram_session == SESSION_AUTHORIZED
    assert connects == 1
    await manager.disconnect()


def test_record_quarantine_never_shortens_active_or_indefinite(tmp_path: Path) -> None:
    store = RateGateStore(tmp_path / "quarantine_monotonic.db")

    # 1. Active indefinite quarantine must NOT be shortened by a finite one.
    store.record_quarantine("acc1", "account_frozen", until_ts=None, now=1000.0)
    store.record_quarantine("acc1", "account_peer_flood", until_ts=5000.0, now=1010.0)
    rec = store.get_quarantine("acc1", now=1020.0)
    assert rec is not None
    assert rec["until_ts"] is None
    assert rec["reason"] == "account_frozen"

    # 2. Active longer finite quarantine must NOT be shortened by a shorter finite one.
    store.record_quarantine("acc2", "long_peer_flood", until_ts=5000.0, now=1000.0)
    store.record_quarantine("acc2", "short_peer_flood", until_ts=2000.0, now=1010.0)
    rec2 = store.get_quarantine("acc2", now=1020.0)
    assert rec2 is not None
    assert rec2["until_ts"] == pytest.approx(5000.0)
    assert rec2["reason"] == "long_peer_flood"

    # 3. Active finite quarantine CAN be extended by a longer finite one.
    store.record_quarantine("acc2", "longer_peer_flood", until_ts=9000.0, now=1030.0)
    rec2_ext = store.get_quarantine("acc2", now=1040.0)
    assert rec2_ext is not None
    assert rec2_ext["until_ts"] == pytest.approx(9000.0)
    assert rec2_ext["reason"] == "longer_peer_flood"

    # 4. Active finite quarantine CAN be escalated to indefinite.
    store.record_quarantine("acc2", "account_banned", until_ts=None, now=1050.0)
    rec2_indef = store.get_quarantine("acc2", now=1060.0)
    assert rec2_indef is not None
    assert rec2_indef["until_ts"] is None
    assert rec2_indef["reason"] == "account_banned"

    # 5. Expired finite quarantine IS replaced cleanly.
    store.record_quarantine("acc3", "old_reason", until_ts=1500.0, now=1000.0)
    assert store.get_quarantine("acc3", now=1600.0) is None
    store.record_quarantine("acc3", "new_reason", until_ts=2000.0, now=1600.0)
    rec3 = store.get_quarantine("acc3", now=1650.0)
    assert rec3 is not None
    assert rec3["until_ts"] == pytest.approx(2000.0)
    assert rec3["reason"] == "new_reason"


def test_session_import_wal_safety_smoke(tmp_path: Path) -> None:
    """Ensure SQLite sessions written by helper stay valid."""
    s = tmp_path / "check.session"
    _make_telethon_session(s)
    with closing(sqlite3.connect(s)) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_safe_multiaccount_example_config_validates() -> None:
    """docs/config.safe-multiaccount.example.yml must validate under AppConfig."""
    template_path = (
        Path(__file__).resolve().parent.parent
        / "docs"
        / "config.safe-multiaccount.example.yml"
    )
    cfg = load_config(template_path)
    assert cfg.telegram.invite_only is True
    assert cfg.shared_proxy_warnings() == []
    assert cfg.watcher.enabled is True
    assert cfg.watcher.mode == "multi_active"
    assert set(cfg.roles) >= {"creator", "worker", "watcher"}
    assert cfg.plugins.planfix.cleanup_delay_seconds > 0
    watcher_rules = cfg.accounts["watcher_primary"].access
    assert watcher_rules is not None
    assert all(rule.effective_permissions == ["read"] for rule in watcher_rules.rules)


def test_safe_2account_example_config_validates() -> None:
    """docs/config.safe-2account.example.yml must validate under AppConfig."""
    template_path = (
        Path(__file__).resolve().parent.parent
        / "docs"
        / "config.safe-2account.example.yml"
    )
    cfg = load_config(template_path)
    assert set(cfg.accounts) == {"creator_primary", "worker_primary"}
    assert cfg.shared_proxy_warnings() == []
    assert cfg.telegram.invite_only is True
    assert cfg.roles["creator"] == ["creator_primary", "worker_primary"]
    assert cfg.roles["worker"] == ["worker_primary", "creator_primary"]
    assert cfg.accounts["creator_primary"].reserve_admins == ["@ops_worker_admin"]
    assert cfg.accounts["worker_primary"].reserve_admins == ["@ops_creator_admin"]
    assert cfg.watcher.enabled is True
    assert cfg.watcher.mode == "multi_active"
    assert cfg.watcher.accounts == ["worker_primary", "creator_primary"]
    assert cfg.plugins.planfix.cleanup_delay_seconds > 0

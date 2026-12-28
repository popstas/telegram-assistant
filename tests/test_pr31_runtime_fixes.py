"""Regression tests for PR #31 runtime fixes.

Covers:
1. HTTP/MCP multi-account ``SessionLockError`` returns ``503 session_locked``
   instead of being shadowed by ``account_unavailable``.
2. ``account_identities`` is populated once on normal CLI ``get_client()``,
   HTTP ``AccountRuntime.get_app()``, and ``X-Telegram-Role`` /
   ``probe_role_manager()`` without spamming ``get_me()``, immediately enabling
   numeric ``user_id`` sibling-account protection.
3. Health probes use a realistic default timeout (>= 10s), distinguish
   ``timeout`` from ``unauthorized``, and report ``status == "degraded"`` on
   timeout or database error.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel
from telethon import TelegramClient
from telethon.errors import FloodWaitError as TelethonFloodWaitError
from telethon.tl.functions.updates import GetStateRequest
from typer.testing import CliRunner

from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config_from_text
from telegram_assistant.health import (
    DATABASE_OK,
    DEFAULT_TELEGRAM_PROBE_TIMEOUT_SECONDS,
    FOLDER_NOT_CHECKED,
    SESSION_AUTHORIZED,
    SESSION_TIMEOUT,
    SESSION_UNAUTHORIZED,
    STATUS_DEGRADED,
    STATUS_OK,
    collect_health,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.telegram_client.accounts import (
    ROLE_PROBE_TIMEOUT_SECONDS,
    AccountRegistry,
    collect_sibling_protected_accounts,
    probe_role_manager,
)
from telegram_assistant.telegram_client.session import (
    SessionLockError,
    TelethonSessionManager,
)
from telegram_assistant.worker.queue import FloodWaitError
from tests.test_mcp_accounts import make_server


def _multi_account_config(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    roles: dict[str, list[str]] | None = None,
):
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["session_path"] = str(tmp_path / "anchor" / "session.session")
    raw["accounts"] = {
        "sales": {
            **raw["telegram"],
            "session_path": str(tmp_path / "sales" / "session.session"),
        },
        "finance": {
            **raw["telegram"],
            "session_path": str(tmp_path / "finance" / "session.session"),
        },
    }
    if roles is not None:
        raw["roles"] = roles
    return load_config_from_text(yaml.safe_dump(raw))


# ---------------------------------------------------------------------------
# Bug 1: HTTP / MCP SessionLockError -> 503 session_locked (not account_unavailable)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiaccount_http_session_lock_returns_session_locked(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    app = create_app(config, database_path=db_path)

    class _LockedClient:
        async def connect(self) -> None:
            raise SessionLockError("session file busy by worker")

        async def disconnect(self) -> None:
            pass

    app.state.account_runtime.registry = AccountRegistry(
        config,
        client_factory=lambda *_a, **_kw: _LockedClient(),
        database_path=db_path,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.get(
                "/telegram/whoami",
                headers={
                    "Authorization": f"Bearer {config.http.bearer_token}",
                    "X-Telegram-Account": "sales",
                },
            )
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert detail["error"] == "session_locked"
        assert "session file busy by worker" in detail["message"]
    finally:
        await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_multiaccount_mcp_session_lock_returns_session_locked(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_assistant.http_api.mcp import tools

    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    app = create_app(config, database_path=db_path)
    monkeypatch.setattr(tools, "_require_mcp_scope", lambda _scope: None)

    class _LockedClient:
        async def connect(self) -> None:
            raise SessionLockError("session busy in cli")

        async def disconnect(self) -> None:
            pass

    app.state.account_runtime.registry = AccountRegistry(
        config,
        client_factory=lambda *_a, **_kw: _LockedClient(),
        database_path=db_path,
    )
    server = make_server(config, account_runtime=app.state.account_runtime)
    try:
        with pytest.raises(ToolError) as exc_info:
            await server._tool_manager.get_tool("telegram_profile_get").run(
                {"account_id": "sales"}
            )
        raw = str(exc_info.value)
        payload = json.loads(raw[raw.find("{") :])
        assert payload["status"] == 503
        assert payload["error"] == "session_locked"
        assert "session busy in cli" in payload["message"]
    finally:
        await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_multiaccount_http_non_lock_error_still_returns_account_unavailable(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    app = create_app(config, database_path=db_path)

    class _BrokenClient:
        async def connect(self) -> None:
            raise OSError("network down")

        async def disconnect(self) -> None:
            pass

    app.state.account_runtime.registry = AccountRegistry(
        config,
        client_factory=lambda *_a, **_kw: _BrokenClient(),
        database_path=db_path,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            resp = await client.get(
                "/telegram/whoami",
                headers={
                    "Authorization": f"Bearer {config.http.bearer_token}",
                    "X-Telegram-Account": "sales",
                },
            )
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert detail["error"] == "account_unavailable"
        assert detail["account_id"] == "sales"
        assert "network down" not in resp.text
    finally:
        await app.state.account_runtime.disconnect()


# ---------------------------------------------------------------------------
# Bug 2: account_identities populated across CLI, HTTP, and X-Telegram-Role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_client_populates_account_identities_once_and_reuses_db_cache(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    get_me_calls = 0

    class _Client:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            nonlocal get_me_calls
            get_me_calls += 1
            return SimpleNamespace(id=550001, username="sales_bot")

        async def disconnect(self) -> None:
            self._connected = False

    # First process / manager connects via normal get_client() (CLI path)
    mgr1 = TelethonSessionManager(
        config.accounts["sales"],
        client_factory=_Client,
        account_id="sales",
        database_path=db_path,
    )
    await mgr1.get_client()
    await mgr1.get_client()
    await mgr1.disconnect()
    assert get_me_calls == 1

    rows = {
        r["account_id"]: r for r in RateGateStore(db_path).list_account_identities()
    }
    assert rows["sales"]["user_id"] == 550001
    assert rows["sales"]["username"] == "sales_bot"
    assert "550001" in collect_sibling_protected_accounts(config, db_path)

    # Fresh manager (simulating a second CLI process) sees DB row -> 0 get_me() calls
    mgr2 = TelethonSessionManager(
        config.accounts["sales"],
        client_factory=_Client,
        account_id="sales",
        database_path=db_path,
    )
    await mgr2.get_client()
    await mgr2.disconnect()
    assert get_me_calls == 1


@pytest.mark.asyncio
async def test_http_get_app_populates_numeric_user_id_and_refreshes_sibling_protection(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    app = create_app(config, database_path=db_path)
    get_me_counts = {"sales": 0, "finance": 0}

    class _Client:
        def __init__(self, path: str, *_a: Any, **_kw: Any) -> None:
            self._name = "sales" if "sales" in path else "finance"
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            get_me_counts[self._name] += 1
            if self._name == "sales":
                # Account with numeric user_id only (no username)
                return SimpleNamespace(id=660001, username=None)
            return SimpleNamespace(id=660002, username="finance_acc")

        async def disconnect(self) -> None:
            self._connected = False

    app.state.account_runtime.registry = AccountRegistry(
        config, client_factory=_Client, database_path=db_path
    )
    try:
        headers = {"Authorization": f"Bearer {config.http.bearer_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # First request on sales populates sales numeric user_id
            r1 = await client.get(
                "/telegram/whoami", headers={**headers, "X-Telegram-Account": "sales"}
            )
            assert r1.status_code == 200
            # Repeated requests on sales must NOT spam get_me()
            r2 = await client.get(
                "/telegram/whoami", headers={**headers, "X-Telegram-Account": "sales"}
            )
            assert r2.status_code == 200
            assert get_me_counts["sales"] == 1

            # First request on finance populates finance user_id and refreshes sales child app
            r3 = await client.get(
                "/telegram/whoami", headers={**headers, "X-Telegram-Account": "finance"}
            )
            assert r3.status_code == 200
            assert get_me_counts["finance"] == 1

        protected = collect_sibling_protected_accounts(config, db_path)
        assert {"660001", "660002", "@finance_acc"} <= protected
        sales_child = app.state.account_runtime._apps["sales"]
        finance_child = app.state.account_runtime._apps["finance"]
        assert {"660001", "660002", "@finance_acc"} <= sales_child.state.extra_protected_accounts
        assert {"660001", "660002", "@finance_acc"} <= finance_child.state.extra_protected_accounts
    finally:
        await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_role_dispatch_probe_populates_account_identities_once(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(
        minimal_config_yaml,
        tmp_path,
        roles={"worker": ["sales", "finance"]},
    )
    db_path = tmp_path / "shared.db"
    get_me_calls = 0
    get_state_calls = 0

    class _RealLikeClient(TelegramClient):
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def disconnect(self) -> None:
            self._connected = False

        async def __call__(self, request: Any, *, flood_sleep_threshold: int | None = None) -> Any:
            nonlocal get_state_calls
            assert isinstance(request, GetStateRequest)
            assert flood_sleep_threshold == 0
            get_state_calls += 1
            return SimpleNamespace(pts=1)

        async def get_me(self) -> Any:
            nonlocal get_me_calls
            get_me_calls += 1
            return SimpleNamespace(id=770001, username="role_sales")

    app = create_app(config, database_path=db_path)
    app.state.account_runtime.registry = AccountRegistry(
        config, client_factory=_RealLikeClient, database_path=db_path
    )
    try:
        headers = {
            "Authorization": f"Bearer {config.http.bearer_token}",
            "X-Telegram-Role": "worker",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = await client.get("/telegram/whoami", headers=headers)
            assert r1.status_code == 200
            assert r1.headers["X-Telegram-Account"] == "sales"
            r2 = await client.get("/telegram/whoami", headers=headers)
            assert r2.status_code == 200
            assert r2.headers["X-Telegram-Account"] == "sales"

        assert get_state_calls == 2
        assert get_me_calls == 1
        rows = {
            r["account_id"]: r for r in RateGateStore(db_path).list_account_identities()
        }
        assert rows["sales"]["user_id"] == 770001
        assert rows["sales"]["username"] == "role_sales"
        assert "770001" in collect_sibling_protected_accounts(config, db_path)
    finally:
        await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_probe_role_manager_preserves_flood_wait_before_get_me(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(
        minimal_config_yaml, tmp_path, roles={"worker": ["sales"]}
    )
    db_path = tmp_path / "shared.db"
    auth_calls = 0
    get_me_calls = 0

    class _FloodClient(TelegramClient):
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def disconnect(self) -> None:
            self._connected = False

        async def is_user_authorized(self) -> bool:
            nonlocal auth_calls
            auth_calls += 1
            return False

        async def __call__(self, request: Any, *, flood_sleep_threshold: int | None = None) -> Any:
            assert isinstance(request, GetStateRequest)
            raise TelethonFloodWaitError(request, capture=17)

        async def get_me(self) -> Any:
            nonlocal get_me_calls
            get_me_calls += 1
            return SimpleNamespace(id=770099)

    registry = AccountRegistry(
        config, client_factory=_FloodClient, database_path=db_path
    )
    try:
        with pytest.raises(FloodWaitError) as exc_info:
            await registry.resolve_role("worker", database_path=db_path)
        assert exc_info.value.seconds == 17
        assert auth_calls == 0
        assert get_me_calls == 0
    finally:
        await registry.disconnect()


@pytest.mark.asyncio
async def test_transient_get_me_failure_does_not_break_connect_and_retries_later(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    fail_once = True

    class _FlakyMeClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise RuntimeError("transient RPC failure")
            return SimpleNamespace(id=880001, username="recovered_user")

        async def disconnect(self) -> None:
            self._connected = False

    registry = AccountRegistry(
        config, client_factory=_FlakyMeClient, database_path=db_path
    )
    mgr = registry.get_manager("sales")
    try:
        # Initial connect succeeds even though get_me() failed transiently.
        client = await mgr.get_client()
        assert client is not None
        assert registry.list_account_identities() == []

        # A subsequent role probe retries get_me() and persists identity.
        assert await probe_role_manager(mgr) is True
        rows = {r["account_id"]: r for r in registry.list_account_identities()}
        assert rows["sales"]["user_id"] == 880001
        assert rows["sales"]["username"] == "recovered_user"
    finally:
        await registry.disconnect()


# ---------------------------------------------------------------------------
# Bug 3: Health timeout vs unauthorized & degraded status
# ---------------------------------------------------------------------------


def test_health_default_timeout_is_realistic() -> None:
    assert DEFAULT_TELEGRAM_PROBE_TIMEOUT_SECONDS >= 10.0
    assert ROLE_PROBE_TIMEOUT_SECONDS >= 15.0


@pytest.mark.asyncio
async def test_health_distinguishes_timeout_from_unauthorized_and_marks_degraded(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "state.db"

    class _HangingManager:
        async def state(self, *, quiet: bool = False) -> Any:
            await asyncio.sleep(10)

    timed_out = await collect_health(
        config,
        session_manager=_HangingManager(),  # type: ignore[arg-type]
        database_path=db_path,
        telegram_probe_timeout_seconds=0.01,
    )
    assert timed_out.status == STATUS_DEGRADED
    assert timed_out.telegram_session == SESSION_TIMEOUT
    assert timed_out.database == DATABASE_OK
    assert timed_out.default_folder == FOLDER_NOT_CHECKED

    class _UnauthorizedManager:
        async def state(self, *, quiet: bool = False) -> Any:
            from telegram_assistant.telegram_client.session import SessionState

            return SessionState(
                authorized=False,
                account_label="test",
                session_path="/tmp/test.session",
                me=None,
            )

    unauth = await collect_health(
        config,
        session_manager=_UnauthorizedManager(),  # type: ignore[arg-type]
        database_path=db_path,
        telegram_probe_timeout_seconds=0.5,
    )
    assert unauth.status == STATUS_OK
    assert unauth.telegram_session == SESSION_UNAUTHORIZED
    assert unauth.database == DATABASE_OK


def test_cli_health_reports_timeout_and_degraded_status(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = tmp_path / "config.yml"
    config_file.write_text(minimal_config_yaml, encoding="utf-8")
    db_path = tmp_path / "state.db"

    class _HangingManager:
        async def state(self, *, quiet: bool = False) -> Any:
            await asyncio.sleep(10)

        async def disconnect(self) -> None:
            return None

    from telegram_assistant import health as health_mod

    monkeypatch.setattr(
        cli_main,
        "TelethonSessionManager",
        lambda *_a, **_kw: _HangingManager(),
    )
    monkeypatch.setattr(health_mod, "default_database_path", lambda _cfg: db_path)
    monkeypatch.setattr(health_mod, "DEFAULT_TELEGRAM_PROBE_TIMEOUT_SECONDS", 0.01)

    orig_collect = health_mod.collect_health

    async def _fast_timeout_collect(cfg: Any, **kwargs: Any):
        kwargs.setdefault("telegram_probe_timeout_seconds", 0.01)
        return await orig_collect(cfg, **kwargs)

    monkeypatch.setattr(cli_main, "collect_health", _fast_timeout_collect)

    result = CliRunner().invoke(cli_main.app, ["health", "--config", str(config_file)])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["status"] == STATUS_DEGRADED
    assert payload["telegram_session"] == SESSION_TIMEOUT
    assert payload["database"] == DATABASE_OK


@pytest.mark.asyncio
async def test_multiaccount_active_health_reports_timeout_and_degraded(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_assistant import health as health_mod

    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    app = create_app(config, database_path=db_path)

    class _HangingClient:
        async def connect(self) -> None:
            await asyncio.sleep(10)

        async def disconnect(self) -> None:
            pass

    app.state.account_runtime.registry = AccountRegistry(
        config,
        client_factory=lambda *_a, **_kw: _HangingClient(),
        database_path=db_path,
    )
    orig_collect = health_mod.collect_health

    async def _fast_timeout_collect(cfg: Any, **kwargs: Any):
        kwargs.setdefault("telegram_probe_timeout_seconds", 0.01)
        return await orig_collect(cfg, **kwargs)

    monkeypatch.setattr(health_mod, "collect_health", _fast_timeout_collect)
    try:
        payload = await app.state.account_runtime.health(
            active_probe=True, include_accounts=True
        )
        assert payload["status"] == STATUS_DEGRADED
        assert payload["telegram_session"] == SESSION_TIMEOUT
        assert payload["accounts"]["sales"]["telegram_session"] == SESSION_TIMEOUT
        assert payload["accounts"]["finance"]["telegram_session"] == SESSION_TIMEOUT
    finally:
        await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_health_succeeds_for_slow_connect_within_new_timeout(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "state.db"

    class _SlowAuthorizedManager:
        async def state(self, *, quiet: bool = False) -> Any:
            from telegram_assistant.telegram_client.session import SessionState

            await asyncio.sleep(0.05)
            return SessionState(
                authorized=True,
                account_label="test",
                session_path="/tmp/test.session",
                me=SimpleNamespace(id=12345, username="cold_user"),
            )

    report = await collect_health(
        config,
        session_manager=_SlowAuthorizedManager(),  # type: ignore[arg-type]
        database_path=db_path,
    )
    assert report.status == STATUS_OK
    assert report.telegram_session == SESSION_AUTHORIZED
    assert report.database == DATABASE_OK


# ---------------------------------------------------------------------------
# Follow-up hardening: quarantine dry_run exemption requires route support
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_quarantine_exempts_dry_run_only_for_routes_declaring_dry_run(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(minimal_config_yaml, tmp_path)
    db_path = tmp_path / "shared.db"
    app = create_app(config, database_path=db_path)

    class _AuthorizedClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            return SimpleNamespace(id=990001, username="quarantined_sales")

        async def disconnect(self) -> None:
            self._connected = False

    registry = AccountRegistry(
        config, client_factory=_AuthorizedClient, database_path=db_path
    )
    registry.record_quarantine("sales", "account_peer_flood", until_ts=None)
    app.state.account_runtime.registry = registry

    headers = {
        "Authorization": f"Bearer {config.http.bearer_token}",
        "X-Telegram-Account": "sales",
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 1. POST /telegram/messages declares dry_run in MessageSendBody -> 200 preview
            ok_resp = await client.post(
                "/telegram/messages",
                headers=headers,
                json={"telegram_chat_id": -100123, "text": "preview", "dry_run": True},
            )
            assert ok_resp.status_code == 200, ok_resp.text
            ok_body = ok_resp.json()
            assert ok_body["dry_run"] is True
            assert ok_body["operation_status"] == "dry_run"
            assert ok_body["telegram_message_id"] is None

            # 2. POST /telegram/messages/reactions does NOT declare dry_run -> 503 account_quarantined
            react_resp = await client.post(
                "/telegram/messages/reactions",
                headers=headers,
                json={
                    "telegram_chat_id": -100123,
                    "message_id": 42,
                    "emoji": "ok",
                    "dry_run": True,
                },
            )
            assert react_resp.status_code == 503, react_resp.text
            assert react_resp.json()["error"] == "account_quarantined"

            # 3. POST /telegram/messages/forward does NOT declare dry_run -> 503 account_quarantined
            fwd_resp = await client.post(
                "/telegram/messages/forward",
                headers=headers,
                json={
                    "from_chat_id": -100123,
                    "to_chat_id": -100456,
                    "message_ids": [42],
                    "dry_run": True,
                },
            )
            assert fwd_resp.status_code == 503, fwd_resp.text
            assert fwd_resp.json()["error"] == "account_quarantined"

            # 4. Query-only ?dry_run=true on POST /telegram/messages (body-only dry_run) -> 503
            query_only_resp = await client.post(
                "/telegram/messages?dry_run=true",
                headers=headers,
                json={"telegram_chat_id": -100123, "text": "live attempt"},
            )
            assert query_only_resp.status_code == 503, query_only_resp.text
            assert query_only_resp.json()["error"] == "account_quarantined"
    finally:
        await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_legacy_quarantine_blocks_injected_dry_run_on_non_dry_run_route(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "legacy.db"
    RateGateStore(db_path).record_quarantine(
        "default", "account_peer_flood", until_ts=None
    )

    class _AuthorizedClient:
        _connected = True

        def is_connected(self) -> bool:
            return True

    class _DummyMgr:
        _client = _AuthorizedClient()

    app = create_app(
        config,
        session_manager=_DummyMgr(),  # type: ignore[arg-type]
        database_path=db_path,
    )
    headers = {"Authorization": f"Bearer {config.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ok_resp = await client.post(
            "/telegram/messages",
            headers=headers,
            json={"telegram_chat_id": -100123, "text": "preview", "dry_run": True},
        )
        assert ok_resp.status_code == 200, ok_resp.text
        assert ok_resp.json()["dry_run"] is True

        blocked = await client.post(
            "/telegram/messages/reactions",
            headers=headers,
            json={
                "telegram_chat_id": -100123,
                "message_id": 42,
                "emoji": "ok",
                "dry_run": True,
            },
        )
        assert blocked.status_code == 503, blocked.text
        assert blocked.json()["error"] == "account_quarantined"


@pytest.mark.asyncio
async def test_repeated_http_requests_and_role_probes_write_identity_once_and_refresh_auth_ts(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    config = _multi_account_config(
        minimal_config_yaml, tmp_path, roles={"worker": ["sales"]}
    )
    db_path = tmp_path / "shared.db"
    app = create_app(config, database_path=db_path)
    get_me_calls = 0

    class _Client:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            nonlocal get_me_calls
            get_me_calls += 1
            return SimpleNamespace(id=551234, username="sales_once")

        async def disconnect(self) -> None:
            self._connected = False

    record_calls = 0
    registry = AccountRegistry(config, client_factory=_Client, database_path=db_path)
    orig_record = registry.record_account_identity

    def _counting_record(*args: Any, **kwargs: Any) -> None:
        nonlocal record_calls
        record_calls += 1
        return orig_record(*args, **kwargs)

    registry.record_account_identity = _counting_record  # type: ignore[method-assign]
    app.state.account_runtime.registry = registry

    headers = {
        "Authorization": f"Bearer {config.http.bearer_token}",
        "X-Telegram-Account": "sales",
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for _ in range(5):
                resp = await client.get("/telegram/whoami", headers=headers)
                assert resp.status_code == 200

        assert get_me_calls == 1
        assert record_calls == 1

        mgr = registry.get_manager("sales")
        mgr._last_auth_checked_at = 1.0
        assert await probe_role_manager(mgr) is True
        assert mgr._last_auth_checked_at > 1.0
        assert get_me_calls == 1
        assert record_calls == 1
    finally:
        await app.state.account_runtime.disconnect()


class _MountDryRunPayload(BaseModel):
    dry_run: bool = False


def test_route_dry_run_modes_handles_prefix_mounts_and_ignores_unrelated_mounts() -> None:
    from fastapi import FastAPI

    from telegram_assistant.http_api.accounts import _route_dry_run_modes

    parent = FastAPI()
    mounted_tg = FastAPI()
    unrelated = FastAPI()

    @mounted_tg.post("/action")
    async def _mounted_action(body: _MountDryRunPayload):
        return {"dry_run": body.dry_run}

    @unrelated.post("/telegram/action")
    async def _unrelated_action(body: _MountDryRunPayload):
        return {"dry_run": body.dry_run}

    parent.mount("/telegram/sub", mounted_tg)
    parent.mount("/other", unrelated)

    assert _route_dry_run_modes(
        parent, {"type": "http", "method": "POST", "path": "/telegram/sub/action"}
    ) == (False, True)
    assert _route_dry_run_modes(
        parent, {"type": "http", "method": "POST", "path": "/telegram/action"}
    ) == (False, False)
    assert _route_dry_run_modes(
        parent, {"type": "http", "method": "POST", "path": "/other/telegram/action"}
    ) == (False, True)


@pytest.mark.asyncio
async def test_health_database_error_keeps_liveness_ok_while_timeout_is_degraded(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_assistant import health as health_mod
    from telegram_assistant.health import DATABASE_ERROR
    from telegram_assistant.telegram_client.session import SessionState

    config = load_config_from_text(minimal_config_yaml)

    async def _db_error(_path: Path) -> str:
        return DATABASE_ERROR

    monkeypatch.setattr(health_mod, "probe_database", _db_error)

    class _UnauthManager:
        async def state(self, *, quiet: bool = False) -> Any:
            return SessionState(
                authorized=False,
                account_label="test",
                session_path="/tmp/test.session",
                me=None,
            )

    app_db_err = create_app(
        config,
        session_manager=_UnauthManager(),  # type: ignore[arg-type]
        database_path=tmp_path / "state.db",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_db_err), base_url="http://test"
    ) as client:
        resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == STATUS_OK
    assert body["database"] == DATABASE_ERROR
    assert body["telegram_session"] == SESSION_UNAUTHORIZED

    class _HangingManager:
        async def state(self, *, quiet: bool = False) -> Any:
            await asyncio.sleep(10)

    timed_out = await collect_health(
        config,
        session_manager=_HangingManager(),  # type: ignore[arg-type]
        database_path=tmp_path / "state.db",
        telegram_probe_timeout_seconds=0.01,
    )
    assert timed_out.status == STATUS_DEGRADED
    assert timed_out.telegram_session == SESSION_TIMEOUT
    assert timed_out.database == DATABASE_ERROR


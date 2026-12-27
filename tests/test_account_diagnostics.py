from types import SimpleNamespace

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from telegram_assistant.persistence import IdempotencyConflictError, OperationStore
from telegram_assistant.telegram_client.accounts import AccountRegistry
from tests.test_mcp_accounts import make_server


async def test_mcp_operations_status_is_available_without_connection(
    account_app, tmp_path, monkeypatch
):
    from telegram_assistant.http_api.mcp import tools

    app, config, calls = account_app
    store = OperationStore(tmp_path / "shared.db", account_id="sales")
    op = store.begin_operation(
        operation_type="topic_create", idempotency_key="saved", request_payload={}
    ).operation
    monkeypatch.setattr(tools, "_require_mcp_scope", lambda scope: None)

    def unexpected(*args, **kwargs):
        raise AssertionError("Local operation status connected to Telegram")

    app.state.account_runtime.registry = AccountRegistry(config, client_factory=unexpected)
    server = make_server(config, account_runtime=app.state.account_runtime)
    try:
        result = await server._tool_manager.get_tool("telegram_operations_status").run(
            {"operation_id": op.id, "account_id": "sales"}
        )
        assert result["id"] == op.id
        assert result["account_id"] == "sales"
    finally:
        await app.state.account_runtime.disconnect()


async def test_mcp_health_reports_unauthorized_account(account_app):
    app, config, calls = account_app

    class Client:
        async def connect(self):
            pass

        async def is_user_authorized(self):
            return False

        async def disconnect(self):
            pass

    app.state.account_runtime.registry = AccountRegistry(
        config,
        client_factory=lambda *args, **kwargs: Client(),
        database_path=app.state.account_runtime.database_path,
    )
    server = make_server(config, account_runtime=app.state.account_runtime)
    try:
        result = await server._tool_manager.get_tool("telegram_health").run({"account_id": "sales"})
        assert result["telegram_session"] == "unauthorized"
    finally:
        await app.state.account_runtime.disconnect()


async def test_http_health_reports_connected_profiles(account_app):
    app, config, calls = account_app

    class Client:
        async def connect(self):
            calls.append("connect")

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            calls.append("get_me")
            return SimpleNamespace(id=123)

        async def disconnect(self):
            pass

    app.state.account_runtime.registry = AccountRegistry(
        config,
        client_factory=lambda *args, **kwargs: Client(),
        database_path=app.state.account_runtime.database_path,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Before any account connects, /health must NOT wake sleeping accounts.
            idle = await client.get("/health")
            assert idle.status_code == 200
            assert idle.json()["telegram_session"] == "disconnected"
            assert idle.json()["connected_accounts"] == 0
            assert idle.json()["authorized_accounts"] == 0
            assert calls == []

            # First connect populates account_identities once per account;
            # subsequent /health calls report cached authorization without calling get_me().
            await app.state.account_runtime.get_state("sales")
            await app.state.account_runtime.get_state("finance")
            assert calls.count("get_me") == 2
            calls.clear()
            result = await client.get("/health")
        assert result.status_code == 200
        assert result.json()["telegram_session"] == "authorized"
        assert result.json()["connected_accounts"] == 2
        assert result.json()["authorized_accounts"] == 2
        assert "get_me" not in calls
    finally:
        await app.state.account_runtime.disconnect()


async def test_connection_failure_returns_503_with_safe_account_context(account_app):
    app, config, calls = account_app

    class Client:
        async def connect(self):
            raise OSError("private-auth-key-details")

        async def disconnect(self):
            pass

    app.state.account_runtime.registry = AccountRegistry(
        config,
        client_factory=lambda *args, **kwargs: Client(),
        database_path=app.state.account_runtime.database_path,
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            result = await client.get(
                "/telegram/whoami",
                headers={
                    "Authorization": f"Bearer {config.http.bearer_token}",
                    "X-Telegram-Account": "sales",
                },
            )
        assert result.status_code == 503
        assert result.json()["detail"]["account_id"] == "sales"
        assert "private-auth-key-details" not in result.text
    finally:
        await app.state.account_runtime.disconnect()


async def test_http_operation_account_conflict_is_409(account_app):
    app, config, calls = account_app
    child = await app.state.account_runtime.get_app("sales")

    @child.get("/telegram/test-conflict")
    async def conflict():
        raise IdempotencyConflictError("Operation belongs to another account")

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            result = await client.get(
                "/telegram/test-conflict",
                headers={
                    "Authorization": f"Bearer {config.http.bearer_token}",
                    "X-Telegram-Account": "sales",
                },
            )
        assert result.status_code == 409
        assert result.json()["detail"]["error"] == "idempotency_conflict"
    finally:
        await app.state.account_runtime.disconnect()


async def test_mcp_account_conflict_is_409(account_app, tmp_path, monkeypatch):
    from telegram_assistant.http_api.mcp import tools

    app, config, calls = account_app
    op = (
        OperationStore(tmp_path / "shared.db", account_id="sales")
        .begin_operation(operation_type="test", idempotency_key="conflict", request_payload={})
        .operation
    )
    monkeypatch.setattr(tools, "_require_mcp_scope", lambda scope: None)
    server = make_server(config, account_runtime=app.state.account_runtime)
    try:
        with pytest.raises(ToolError, match='"status": 409'):
            await server._tool_manager.get_tool("telegram_operations_status").run(
                {"operation_id": op.id, "account_id": "finance"}
            )
    finally:
        await app.state.account_runtime.disconnect()

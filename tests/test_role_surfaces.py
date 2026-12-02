import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from telegram_assistant.cli.main import app as cli_app
from telegram_assistant.config import load_config_from_text
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.mcp import tools as mcp_tools
from telegram_assistant.http_api.mcp.tools import register_telegram_tools
from telegram_assistant.messages import MessageSendUnconfirmed
from telegram_assistant.telegram_client.accounts import AccountRegistry


@pytest.fixture
def configured_roles(minimal_config_yaml, tmp_path):
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        account_id: {**raw["telegram"], "session_path": str(tmp_path / account_id / "session")}
        for account_id in ("primary", "reserve")
    }
    raw["roles"] = {"worker": ["primary", "reserve"]}
    return yaml.safe_dump(raw)


class UnavailablePrimaryClient:
    calls = []

    def __init__(self, path, *args, **kwargs):
        self.account = Path(path).parent.name

    async def connect(self):
        self.calls.append(self.account)
        if self.account == "primary":
            raise ConnectionError("primary unavailable")

    async def is_user_authorized(self):
        return True

    async def disconnect(self):
        pass


@pytest.fixture
def role_app(configured_roles, tmp_path):
    config = load_config_from_text(configured_roles)
    application = create_app(config, database_path=tmp_path / "shared.db")
    UnavailablePrimaryClient.calls.clear()
    application.state.account_runtime.registry = AccountRegistry(
        config, client_factory=UnavailablePrimaryClient
    )
    return application, config


@pytest.mark.asyncio
async def test_http_accepts_role_only_after_authentication_and_falls_back(role_app):
    application, config = role_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        headers = {"X-Telegram-Role": "worker"}
        response = await client.get("/telegram/whoami", headers=headers)
        assert response.status_code == 401
        assert UnavailablePrimaryClient.calls == []

        headers["Authorization"] = f"Bearer {config.http.bearer_token}"
        response = await client.get(
            "/telegram/whoami", headers={**headers, "X-Telegram-Account": "primary"}
        )
        assert response.status_code == 400
        assert UnavailablePrimaryClient.calls == []

        response = await client.get("/telegram/whoami", headers=headers)
        assert response.status_code == 200
        assert response.headers["X-Telegram-Account"] == "reserve"
        assert UnavailablePrimaryClient.calls == ["primary", "reserve"]
    await application.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_http_role_mutation_requires_id_and_rejects_reuse_for_different_body(role_app):
    application, config = role_app
    headers = {
        "Authorization": f"Bearer {config.http.bearer_token}",
        "X-Telegram-Role": "worker",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post("/telegram/messages", headers=headers, json={})
        assert response.status_code == 400
        assert UnavailablePrimaryClient.calls == []
        headers["X-Telegram-Request-ID"] = "send-1"
        response = await client.post("/telegram/messages", headers=headers, json={})
        assert response.status_code == 422
        assert response.headers["X-Telegram-Account"] == "reserve"
        response = await client.post("/telegram/messages", headers=headers, json={"text": "new"})
        assert response.status_code == 409
        assert response.json()["detail"]["error"] == "role_assignment_conflict"
    await application.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_http_ambiguous_dispatch_keeps_original_executor_after_account_loss(role_app):
    application, config = role_app
    runtime = application.state.account_runtime
    probes = []
    sends = []
    primary_authorized = True

    class Client(UnavailablePrimaryClient):
        async def connect(self):
            pass

        async def is_user_authorized(self):
            probes.append(self.account)
            return self.account == "reserve" or primary_authorized

    class Backend:
        async def send_message(self, **kwargs):
            sends.append(kwargs)
            raise MessageSendUnconfirmed("response lost after dispatch")

    runtime.registry = AccountRegistry(config, client_factory=Client)
    primary = await runtime.get_state("primary", connect=False)
    primary.message_backend_factory = lambda _: Backend()

    headers = {
        "Authorization": f"Bearer {config.http.bearer_token}",
        "X-Telegram-Role": "worker",
        "X-Telegram-Request-ID": "ambiguous-send",
    }
    payload = {"telegram_chat_id": 42, "text": "hello", "operation_id": "send-once"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test"
    ) as client:
        result = await client.post("/telegram/messages", headers=headers, json=payload)
        assert result.status_code == 502, result.text
        assert result.headers["X-Telegram-Account"] == "primary"
        assert result.json()["detail"]["error"] == "needs_review"

        primary_authorized = False
        result = await client.post("/telegram/messages", headers=headers, json=payload)
        assert result.status_code == 503
        assert result.json()["detail"]["error"] == "role_assignment_needs_review"
        assert result.json()["detail"]["account_id"] == "primary"
    assert probes == ["primary", "primary"]
    assert len(sends) == 1
    await runtime.disconnect()


@pytest.mark.asyncio
async def test_mcp_role_inputs_are_schema_checked_and_writes_need_request_id(role_app):
    application, _ = role_app
    server = FastMCP("test")
    register_telegram_tools(server, lambda: application.state)
    tools = await server.list_tools()
    schema = next(tool.inputSchema for tool in tools if tool.name == "telegram_messages_send")
    assert {"role", "request_id", "account_id"} <= schema["properties"].keys()

    tool = server._tool_manager.get_tool("telegram_messages_send")
    with pytest.raises(ToolError, match="request_id"):
        await tool.run({"telegram_chat_id": 1, "text": "hello", "role": "worker"})
    assert UnavailablePrimaryClient.calls == []


@pytest.mark.asyncio
async def test_mcp_admin_role_mutation_does_not_probe_before_scope_gate(role_app):
    application, _ = role_app
    server = FastMCP("test")
    register_telegram_tools(server, lambda: application.state)
    tool = server._tool_manager.get_tool("telegram_profile_set_username")
    assert tool is not None
    with pytest.raises(ToolError, match="insufficient_scope"):
        await tool.run({"username": "worker_one", "role": "worker", "request_id": "rename-1"})
    assert UnavailablePrimaryClient.calls == []


@pytest.mark.asyncio
async def test_mcp_operation_status_follows_binding_without_connecting(role_app, monkeypatch):
    application, _ = role_app
    runtime = application.state.account_runtime
    selected = await runtime.resolve_role("worker", "bound-operation", write=True)
    state = await runtime.get_state(selected, connect=False)
    operation = state.operation_store.begin_operation(
        operation_type="message_send", idempotency_key="test-key", request_payload={}
    ).operation
    UnavailablePrimaryClient.calls.clear()
    monkeypatch.setattr(
        mcp_tools, "get_access_token", lambda: SimpleNamespace(scopes=["telegram:admin"])
    )
    server = FastMCP("test")
    register_telegram_tools(server, lambda: application.state)
    tool = server._tool_manager.get_tool("telegram_operations_status")
    result = await tool.run({"operation_id": operation.id, "request_id": "bound-operation"})
    assert result["account_id"] == "reserve"
    assert result["id"] == operation.id
    assert UnavailablePrimaryClient.calls == []
    await runtime.disconnect()


def test_cli_role_mutation_requires_id_and_root_options_are_exclusive(configured_roles, tmp_path):
    path = tmp_path / "config.yml"
    path.write_text(configured_roles)
    runner = CliRunner()
    result = runner.invoke(
        cli_app,
        [
            "--role",
            "worker",
            "profile",
            "set-username",
            "--username",
            "new_name",
            "--config",
            str(path),
        ],
    )
    assert result.exit_code == 2, result.output
    assert "request-id" in result.output
    result = runner.invoke(
        cli_app, ["--account", "primary", "--role", "worker", "health", "--config", str(path)]
    )
    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_cli_role_read_selects_before_domain_work(configured_roles, tmp_path, monkeypatch):
    from telegram_assistant.telegram_client import accounts

    async def probe(manager):
        return Path(manager.session_path).parent.name == "reserve"

    async def collect_health(config, **kwargs):
        class Health:
            def to_dict(self):
                return {"selected": config.account_id}

        return Health()

    import telegram_assistant.cli.main as main

    monkeypatch.setattr(accounts, "probe_role_manager", probe, raising=False)
    monkeypatch.setattr(main, "collect_health", collect_health)
    path = tmp_path / "config.yml"
    path.write_text(configured_roles)
    result = CliRunner().invoke(cli_app, ["--role", "worker", "health", "--config", str(path)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["selected"] == "reserve"

def test_role_bulk_file_is_frozen_and_digest_tracks_contents(tmp_path):
    from types import SimpleNamespace

    from telegram_assistant.cli.main import _role_selection, _snapshot_role_input
    cleanups=[]
    context=SimpleNamespace(meta={},call_on_close=cleanups.append)
    source=tmp_path/'input.csv'
    source.write_text('title\nOriginal\n')
    token=_role_selection.set(('worker','request'))
    try:
        snapshot=_snapshot_role_input(context,SimpleNamespace(name='file'),source)
        first=context.meta['telegram_role_inputs']['file']['sha256']
        source.write_text('title\nChanged\n')
        assert snapshot.read_text()=='title\nOriginal\n'
        _snapshot_role_input(context,SimpleNamespace(name='file'),source)
        assert context.meta['telegram_role_inputs']['file']['sha256'] != first
    finally:
        _role_selection.reset(token)
        for cleanup in cleanups:
            cleanup()

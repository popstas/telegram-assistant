import asyncio
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from telegram_assistant.config import load_config_from_text
from telegram_assistant.http_api.mcp.tools import register_telegram_tools


def make_server(config, **state_fields):
    state = SimpleNamespace(config=config, **state_fields)
    server = FastMCP("test")
    register_telegram_tools(server, lambda: state)
    return server


@pytest.mark.asyncio
async def test_every_operation_exposes_account_schema(minimal_config_yaml):
    server = make_server(load_config_from_text(minimal_config_yaml))
    tools = await server.list_tools()
    for tool in tools:
        if tool.name not in {"telegram_accounts_list", "telegram_watcher_ack"}:
            assert "account_id" in tool.inputSchema["properties"], tool.name


@pytest.mark.asyncio
async def test_accounts_catalog_is_local_and_safe(minimal_config_yaml):
    server = make_server(load_config_from_text(minimal_config_yaml))
    tool = server._tool_manager.get_tool("telegram_accounts_list")
    assert tool is not None
    result = await tool.fn()
    assert result["accounts"][0]["account_id"] == "default"
    assert "api_hash" not in str(result)
    assert "session_path" not in str(result)


@pytest.mark.asyncio
async def test_parallel_tools_use_independent_account_states(minimal_config_yaml):
    from telegram_assistant.telegram_client.accounts import resolve_account

    base = load_config_from_text(minimal_config_yaml)
    config = base.model_copy(
        update={
            "accounts": {
                "work": base.telegram.model_copy(update={"session_path": "data/work/session"}),
                "personal": base.telegram.model_copy(
                    update={"session_path": "data/personal/session"}
                ),
            }
        }
    )
    observed = []

    class Backend:
        def __init__(self, account):
            self.account = account

        async def get_recent_messages(self, *, chat_id, limit):
            await asyncio.sleep(0)
            observed.append((self.account, chat_id))
            return []

    class Runtime:
        async def get_state(self, selected):
            await asyncio.sleep(0)
            effective = resolve_account(config, selected)[1]
            return SimpleNamespace(
                config=effective, message_read_backend_factory=lambda request: Backend(selected)
            )

    server = make_server(config, account_runtime=Runtime())
    tool = server._tool_manager.get_tool("telegram_messages_recent")
    results = await asyncio.gather(
        tool.run({"chat_id": 11, "account_id": "work"}),
        tool.run({"chat_id": 22, "account_id": "personal"}),
    )
    assert [item["account_id"] for item in results] == ["work", "personal"]
    assert sorted(observed) == [("personal", 22), ("work", 11)]


@pytest.mark.asyncio
async def test_unknown_account_error_contains_selection_without_backend_call(minimal_config_yaml):
    server = make_server(load_config_from_text(minimal_config_yaml))
    tool = server._tool_manager.get_tool("telegram_messages_recent")
    with pytest.raises(RuntimeError, match='"account_id": "missing"'):
        await tool.fn(chat_id=1, account_id="missing")


@pytest.mark.asyncio
async def test_multiaccount_mutation_needs_explicit_selection_before_runtime(minimal_config_yaml):
    base = load_config_from_text(minimal_config_yaml)
    config = base.model_copy(
        update={
            "default_account": "work",
            "accounts": {
                "work": base.telegram.model_copy(update={"session_path": "data/work/session"}),
                "personal": base.telegram.model_copy(
                    update={"session_path": "data/personal/session"}
                ),
            },
        }
    )

    class Runtime:
        async def get_state(self, account):
            raise AssertionError("Ambiguous mutation connected to an account")

    server = make_server(config, account_runtime=Runtime())
    tool = server._tool_manager.get_tool("telegram_messages_send")
    with pytest.raises(ToolError, match="Specify account_id explicitly"):
        await tool.run({"telegram_chat_id": 12, "text": "hello"})


@pytest.mark.asyncio
async def test_legacy_injected_state_never_starts_account_runtime(minimal_config_yaml):
    class Runtime:
        async def get_state(self, account):
            raise AssertionError("Legacy fake was replaced")

    class Backend:
        async def get_recent_messages(self, **kwargs):
            return []

    server = make_server(
        load_config_from_text(minimal_config_yaml),
        account_runtime=Runtime(),
        message_read_backend_factory=lambda request: Backend(),
    )
    result = await server._tool_manager.get_tool("telegram_messages_recent").run({"chat_id": 12})
    assert result["account_id"] == "default"


@pytest.mark.asyncio
async def test_removed_profiles_cannot_bypass_invalidated_runtime(minimal_config_yaml):
    from telegram_assistant.http_api.accounts import AccountRuntime

    base = load_config_from_text(minimal_config_yaml)
    configured = base.model_copy(update={"accounts": {"work": base.telegram}})
    runtime = AccountRuntime(configured)
    runtime.invalidate(base)

    class Backend:
        async def get_recent_messages(self, **kwargs):
            return []

    server = make_server(
        base, account_runtime=runtime, message_read_backend_factory=lambda request: Backend()
    )
    with pytest.raises(ToolError, match="account_config_restart_required"):
        await server._tool_manager.get_tool("telegram_messages_recent").run({"chat_id": 12})

"""MCP bindings for the shared account profile and dialog operations."""

from typing import Any

from telegram_assistant.http_api.profile_dialogs import account_action


def register_account_tools(server, provider, account_tool):
    from telegram_assistant.http_api.mcp.tools import (
        MCP_ADMIN_SCOPE,
        READ_TELEGRAM,
        WRITE_IDEMPOTENT,
        _raise_from_exception,
        _request,
        _require_mcp_scope,
    )

    @account_tool(
        name="telegram_profile_get",
        annotations=READ_TELEGRAM,
        structured_output=True,
        extra_args="forbid",
    )
    async def profile_get() -> dict[str, Any]:
        """Read the selected account's authenticated profile."""
        try:
            return await account_action(_request(provider), "get")
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_profile_set_username",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def profile_set_username(username: str, dry_run: bool = False) -> dict[str, Any]:
        """Set or preview the account username. Requires telegram:admin scope."""
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            return await account_action(
                _request(provider), "username", username=username, dry_run=dry_run
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_dialogs_recent",
        annotations=READ_TELEGRAM,
        structured_output=True,
        extra_args="forbid",
    )
    async def dialogs_recent(limit: int = 10, messages: int = 3) -> dict[str, Any]:
        """Read allowed dialogs in Telegram order while preserving unread state."""
        try:
            return await account_action(
                _request(provider), "dialogs", limit=limit, messages=messages
            )
        except Exception as exc:
            _raise_from_exception(exc)

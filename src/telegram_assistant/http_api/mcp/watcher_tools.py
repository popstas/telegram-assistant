"""Standalone FastMCP tools for inspecting and acknowledging the local watcher journal."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import HTTPException
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from telegram_assistant.health import default_database_path
from telegram_assistant.watcher import (
    WatcherAccessUnavailable,
    WatcherStore,
    read_authorized_events,
)

AppStateProvider = Callable[[], Any]

WRITE_LOCAL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _store_from_state(state: Any) -> WatcherStore:
    config = state.config
    path = getattr(state, "database_path", None) or default_database_path(config)
    watcher_cfg = config.watcher
    return WatcherStore(
        path,
        retain=watcher_cfg.retain_event_count,
        retain_days=getattr(watcher_cfg, "retain_days", 30),
        enable_fts=getattr(watcher_cfg, "enable_fts", False),
    )


def register_watcher_mcp_tools(
    server: FastMCP[Any],
    provider: AppStateProvider,
) -> None:
    """Register local watcher MCP tools on ``server`` without opening Telegram sessions."""
    from telegram_assistant.http_api.mcp.tools import READ_LOCAL, _raise_from_exception

    @server.tool(
        name="telegram_watcher_status",
        annotations=READ_LOCAL,
        structured_output=True,
    )
    async def telegram_watcher_status(
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """Read persisted watcher status and health state from the local SQLite journal."""
        try:
            state = provider()
            result = _store_from_state(state).status()
            if account_id is not None:
                result["watchers"] = [
                    item
                    for item in result["watchers"]
                    if item.get("account_id") == account_id
                ]
            return result
        except Exception as exc:
            _raise_from_exception(exc)

    @server.tool(
        name="telegram_watcher_events",
        annotations=READ_LOCAL,
        structured_output=True,
    )
    async def telegram_watcher_events(
        after: int | None = None,
        limit: int = 100,
        consumer_id: str | None = None,
        account_id: str | None = None,
        chat_id: int | None = None,
        topic_id: int | None = None,
        folder: str | None = None,
        kinds: list[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        include_duplicates: bool = False,
        q: str | None = None,
    ) -> dict[str, Any]:
        """Read access-filtered watcher events by cursor, consumer_id, chat, topic, folder, kinds, time range, or FTS query."""
        try:
            state = provider()
            store = _store_from_state(state)
            runtime = getattr(state, "account_runtime", None)
            return await read_authorized_events(
                store,
                state.config,
                runtime,
                local_only=runtime is None,
                after=after,
                limit=limit,
                consumer_id=consumer_id,
                account_id=account_id,
                chat_id=chat_id,
                topic_id=topic_id,
                folder=folder,
                kinds=kinds,
                since=since,
                until=until,
                include_duplicates=include_duplicates,
                q=q,
            )
        except WatcherAccessUnavailable as exc:
            _raise_from_exception(
                HTTPException(
                    503,
                    detail={"error": "watcher_access_unavailable", "message": str(exc)},
                )
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @server.tool(
        name="telegram_watcher_ack",
        annotations=WRITE_LOCAL,
        structured_output=True,
    )
    async def telegram_watcher_ack(
        consumer_id: str,
        last_event_id: int,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Acknowledge a named watcher consumer cursor up to ``last_event_id`` in SQLite."""
        try:
            state = provider()
            return _store_from_state(state).ack_consumer(
                consumer_id,
                last_event_id,
                filters=filters,
            )
        except Exception as exc:
            _raise_from_exception(exc)


__all__ = ["register_watcher_mcp_tools"]

"""Shared account profile and dialog operations for CLI, HTTP and MCP."""

from __future__ import annotations

import re
from typing import Any

from telethon.tl.functions.account import CheckUsernameRequest, UpdateUsernameRequest

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.messages import get_recent_messages
from telegram_assistant.messages.telethon_backend import TelethonMessageReadBackend


def profile_payload(user: Any) -> dict[str, Any]:
    return {key: getattr(user, key, None) for key in ("id", "username", "first_name", "last_name")}


def validate_username(username: str) -> str:
    normalized = username.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", normalized):
        raise ValueError(
            "Username must be 5-32 ASCII letters, digits or underscores, starting with a letter."
        )
    return normalized


async def get_profile(client: Any) -> dict[str, Any]:
    return profile_payload(await client.get_me())


async def set_username(client: Any, username: str, *, dry_run: bool = False) -> dict[str, Any]:
    username = validate_username(username)
    current = await client.get_me()
    unchanged = (getattr(current, "username", None) or "").casefold() == username.casefold()
    if dry_run:
        if not unchanged and not await client(CheckUsernameRequest(username=username)):
            raise ValueError("Username is unavailable.")
        return {
            "status": "dry_run",
            "dry_run": True,
            "command": "profile.set_username",
            "would": "Keep the current username" if unchanged else "Update the username",
            "resolved": {"username": username, "current_username": current.username},
            "planned_actions": [] if unchanged else ["Update username"],
            "warnings": [],
        }
    if unchanged:
        return profile_payload(current)
    user = await client(UpdateUsernameRequest(username=username))
    if (getattr(user, "username", None) or "").casefold() != username.casefold():
        raise RuntimeError("Telegram did not confirm the requested username.")
    return profile_payload(user)


async def recent_dialogs(
    client: Any, authorizer: Any, *, limit: int = 10, messages: int = 3
) -> dict[str, Any]:
    if not 1 <= limit <= 100 or not 0 <= messages <= 20:
        raise ValueError("Dialog limit must be 1-100 and messages must be 0-20.")
    backend = TelethonMessageReadBackend(client)
    dialogs = []
    scanned = 0
    async for dialog in client.iter_dialogs(limit=limit):
        scanned += 1
        if not await authorizer.allows(dialog.id, AccessLevel.READ):
            continue
        service = dialog.id == 777000
        rows = []
        try:
            if messages and not service:
                rows = await get_recent_messages(
                    backend=backend, chat_id=dialog.id, limit=messages, authorizer=authorizer
                )
        except AccessDenied:
            continue
        item = {
            "id": dialog.id,
            "name": dialog.name,
            "unread_count": dialog.unread_count,
            "messages": [row.to_dict() for row in rows],
        }
        if service:
            item["service_notifications"] = True
        dialogs.append(item)
    return {
        "dialogs": dialogs,
        "scanned": scanned,
        "returned": len(dialogs),
        "truncated": scanned == limit,
    }

"""``messages lookup``: who a message would reach and what it would reply to.

A human approves a message by what this answers, so the chat reported here must
be the one ``messages send --entity=<chat_id>`` reaches.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from telegram_assistant.access import AccessDenied, AccessLevel, Authorizer
from telegram_assistant.entities import CachingEntityResolver, EntityNotFoundError
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    translate_rpc_error,
)
from telegram_assistant.worker.queue import FloodWaitError

MAX_LOOKUP_ITEMS = 20
MAX_MESSAGE_ID = 2**31 - 1  # Telegram's message ids are int32

_ID_RE = re.compile(r"-?[1-9][0-9]{0,18}")
# Only a login: a title has namesakes, and an invite or message link names no person.
_LOGIN_RE = re.compile(r"(?:@|(?:https://)?t\.me/)([A-Za-z][A-Za-z0-9_]{2,31})")


@dataclass(frozen=True)
class LookupItem:
    chat_id: int | None = None
    login: str | None = None
    message_id: int | None = None


@dataclass(frozen=True)
class LookedUpMessage:
    """The message a reply would quote."""

    id: int
    date: str | None
    author: str | None
    text: str
    media: str | None
    topic_id: int | None


def parse_lookup_items(payload: Any) -> list[LookupItem]:
    """Validate the whole input before anything touches Telegram."""
    if not isinstance(payload, list) or not 1 <= len(payload) <= MAX_LOOKUP_ITEMS:
        raise ValueError(f"expected a JSON list of 1 to {MAX_LOOKUP_ITEMS} items")
    return [_parse_item(raw) for raw in payload]


def _parse_item(raw: Any) -> LookupItem:
    # An unknown key is refused: a misspelt message_id would skip the reply check.
    if not isinstance(raw, dict) or not set(raw) <= {"entity", "message_id"}:
        raise ValueError(f"an item is {{entity, message_id}}, got {raw!r}")
    message_id = raw.get("message_id")
    if message_id is not None and not (
        type(message_id) is int and 0 < message_id <= MAX_MESSAGE_ID
    ):
        raise ValueError(f"message_id must be a positive integer or null, got {message_id!r}")
    entity = str(raw.get("entity"))
    if _ID_RE.fullmatch(entity):
        return LookupItem(chat_id=int(entity), message_id=message_id)
    if match := _LOGIN_RE.fullmatch(entity):
        return LookupItem(login=match[1], message_id=message_id)
    raise ValueError(f"entity must be @login, a t.me link or a numeric id, got {entity!r}")


def has_login(login: str, usernames: Sequence[str | None]) -> bool:
    return login.lower() in {name.lower() for name in usernames if name}


async def lookup_messages(
    *,
    backend: Any,
    resolver: CachingEntityResolver,
    items: Sequence[LookupItem],
    authorizer: Authorizer | None = None,
) -> list[dict[str, Any]]:
    """Answer every item in order, one at a time: they share one Telegram session."""
    answers = [await _lookup_one(backend, resolver, item, authorizer) for item in items]
    # Asked after the whole list: a later item may teach the session a second peer
    # under an earlier item's id, and a send by number may then reach that one.
    return [
        _refusal("failed", "ambiguous id")
        if answer["ok"] and await backend.shares_id(answer["chat"]["chat_id"])
        else answer
        for answer in answers
    ]


def _refusal(error: str, why: object) -> dict[str, Any]:
    return {"ok": False, "error": error, "why": str(why) or type(why).__name__}


async def _lookup_one(
    backend: Any,
    resolver: CachingEntityResolver,
    item: LookupItem,
    authorizer: Authorizer | None,
) -> dict[str, Any]:
    try:
        ref = item.chat_id
        if item.login is not None:
            ref = await backend.resolve_login(item.login)
            if ref is None:
                return _refusal("not_found", f"nobody has the login @{item.login}")
        # The number is resolved the way ``send --entity=<id>`` will resolve it.
        chat_id = (await resolver.resolve(ref)).chat_id
        if authorizer is not None:
            await authorizer.require(chat_id, AccessLevel.READ)
        info = await backend.inspect_chat(chat_id=chat_id, raw=False)
        # A user and a channel may hold one bare id, and then the number sends
        # to whichever Telethon meets first, not to the login that was named.
        names = (info.username, *info.usernames)
        if item.login is not None and not has_login(item.login, names):
            return _refusal("failed", "ambiguous id")
        message = None
        if item.message_id is not None:
            found = await backend.get_message(chat_id=chat_id, message_id=item.message_id)
            if found is None:
                why = f"no message {item.message_id} in this chat"
                return _refusal("message_not_found", why)
            message = asdict(found)
        return {
            "ok": True,
            "chat": {
                "chat_id": info.chat_id,
                "kind": info.kind,
                "title": info.title,
                "username": info.username,
                "participants_count": info.participants_count,
            },
            "message": message,
        }
    except EntityNotFoundError as exc:
        return _refusal("not_found", exc)
    except AccessDenied as exc:
        return _refusal("denied", exc)
    except Exception as exc:
        # A flood wait or a dead account fails the session, not this item; the
        # resolver can let either out as the raw Telethon error.
        translated = translate_rpc_error(exc)
        if isinstance(translated, (FloodWaitError, AccountSafetyError)):
            raise translated from exc
        return _refusal("failed", exc)

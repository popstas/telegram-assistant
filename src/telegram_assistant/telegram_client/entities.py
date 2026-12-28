"""Helpers for resolving bare numeric chat IDs against Telethon entity caches."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from telegram_assistant.telegram_client.errors import translate_rpc_error

_NOT_FOUND_ERROR_NAMES = frozenset(
    {
        "BroadcastIdInvalidError",
        "ChannelIdInvalidError",
        "ChannelInvalidError",
        "ChannelPrivateError",
        "ChatForbiddenError",
        "ChatIdEmptyError",
        "ChatIdInvalidError",
        "ChatInvalidError",
        "InputUserDeactivatedError",
        "MegagroupIdInvalidError",
        "PeerIdInvalidError",
        "UserIdInvalidError",
        "UserInvalidError",
        "UsernameInvalidError",
        "UsernameNotOccupiedError",
    }
)


def _is_entity_not_found_error(exc: BaseException) -> bool:
    """Return True only for definite entity-not-found / invalid-peer errors.

    Transient network, timeout, OS, and unexpected RPC/runtime errors must
    return False so callers propagate them instead of masquerading as a
    missing chat (which would make ``chat_exists`` return ``False``).
    """
    if isinstance(exc, ValueError):
        return True
    return any(cls.__name__ in _NOT_FOUND_ERROR_NAMES for cls in type(exc).__mro__)


async def resolve_chat_input_entity(client: Any, chat_id: int | str) -> Any:
    """Resolve *chat_id* to a Telethon input peer, probing channel/dialogs/chat on bare IDs.

    When a fresh ``.session`` has not cached a supergroup/basic-group yet and the
    caller supplies its bare positive ``chat_id`` (without ``-100``), Telethon's
    ``get_input_entity(chat_id)`` assumes ``PeerUser`` and raises ``ValueError``.

    On that cache miss, we probe ``PeerChannel(chat_id)`` first, then scan
    ``iter_dialogs()`` BEFORE considering ``PeerChat(chat_id)``: in Telethon,
    ``get_input_entity(PeerChat(x))`` locally fabricates ``InputPeerChat(x)``
    without any cache or network check, so probing ``PeerChat`` before dialogs
    would misclassify an uncached supergroup as a basic group. When dialogs do
    not contain *chat_id* and *client* can execute RPCs, ``PeerChat(chat_id)``
    is verified via ``GetFullChatRequest`` before returning an ``InputPeerChat``.

    Only definite "not found" errors fall through to the next candidate or
    re-raise the original ``ValueError``; transient network/OS/timeout and
    unexpected RPC/runtime errors propagate directly so callers like
    ``chat_exists`` never misreport a live chat as deleted.
    """
    try:
        return await client.get_input_entity(chat_id)
    except ValueError as original_exc:
        if not (
            isinstance(chat_id, int)
            and not isinstance(chat_id, bool)
            and chat_id > 0
        ):
            raise
        try:
            from telethon.tl.functions.messages import GetFullChatRequest
            from telethon.tl.types import PeerChannel, PeerChat
        except ImportError:  # pragma: no cover - Telethon absent in minimal env
            raise original_exc from None

        try:
            return await client.get_input_entity(PeerChannel(chat_id))
        except Exception as exc:
            translated = translate_rpc_error(exc)
            if translated is not exc:
                raise translated from exc
            if not _is_entity_not_found_error(exc):
                raise

        iter_dialogs = getattr(client, "iter_dialogs", None)
        if callable(iter_dialogs):
            try:
                user_fallback: Any = None
                async for dialog in iter_dialogs():
                    entity = getattr(dialog, "entity", None)
                    if entity is None:
                        continue
                    raw_id = getattr(entity, "id", None)
                    if raw_id is not None and int(raw_id) == chat_id:
                        if type(entity).__name__ == "User":
                            user_fallback = entity
                            continue
                        return await client.get_input_entity(entity)
                if user_fallback is not None:
                    return await client.get_input_entity(user_fallback)
            except Exception as exc:
                translated = translate_rpc_error(exc)
                if translated is not exc:
                    raise translated from exc
                if not _is_entity_not_found_error(exc):
                    raise

        # Only accept PeerChat when either verified on Telegram via
        # GetFullChatRequest (real/callable client) or in minimal non-callable
        # test doubles that lack iter_dialogs. Never fabricate an unverified
        # InputPeerChat for an unknown bare positive ID.
        if callable(client):
            try:
                await client(GetFullChatRequest(chat_id=chat_id))
            except Exception as exc:
                translated = translate_rpc_error(exc)
                if translated is not exc:
                    raise translated from exc
                if _is_entity_not_found_error(exc):
                    raise original_exc from None
                raise
            try:
                return await client.get_input_entity(PeerChat(chat_id))
            except Exception as exc:
                translated = translate_rpc_error(exc)
                if translated is not exc:
                    raise translated from exc
                if _is_entity_not_found_error(exc):
                    raise original_exc from None
                raise
        elif not callable(iter_dialogs):
            try:
                return await client.get_input_entity(PeerChat(chat_id))
            except Exception as exc:
                translated = translate_rpc_error(exc)
                if translated is not exc:
                    raise translated from exc
                if not _is_entity_not_found_error(exc):
                    raise

        raise original_exc


async def call_with_chat_peer_fallback[T](
    client: Any,
    chat_id: int | str,
    sender: Callable[[Any], Awaitable[T]],
) -> T:
    """Call *sender(chat_id)* and fall back to a probed peer on uncached positive IDs.

    Preserves passing raw *chat_id* first for compatibility with unit-test
    doubles that only implement ``send_message`` / ``send_file``, retrying once
    with :func:`resolve_chat_input_entity` if Telethon rejects an uncached bare
    positive ID as ``PeerUser``.
    """
    try:
        return await sender(chat_id)
    except ValueError as exc:
        if (
            isinstance(chat_id, int)
            and not isinstance(chat_id, bool)
            and chat_id > 0
            and "Could not find the input entity" in str(exc)
        ):
            peer = await resolve_chat_input_entity(client, chat_id)
            return await sender(peer)
        raise

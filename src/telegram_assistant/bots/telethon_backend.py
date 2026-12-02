"""Telethon-backed :class:`BotBackend` implementation.

Kept separate from :mod:`service` so the domain layer stays free of Telethon
imports. Wraps RPC calls with :func:`classify_account_safety_error` and
:func:`translate_rpc_error` without leaking secrets.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from typing import Any

from telegram_assistant.bots.service import BotInfo
from telegram_assistant.members.service import (
    MemberAlreadyPresentError,
    MemberPrivacyError,
    coerce_user_ref,
)
from telegram_assistant.telegram_client.errors import (
    classify_account_safety_error,
    translate_rpc_error,
)
from telegram_assistant.topics.service import TopicSummary
from telegram_assistant.topics.telethon_backend import TelethonTopicBackend

_PRIVACY_RPC_ERRORS = frozenset(
    {
        "UserPrivacyRestrictedError",
        "UserNotMutualContactError",
        "UserChannelsTooMuchError",
    }
)
_ALREADY_PRESENT_RPC_ERRORS = frozenset({"UserAlreadyParticipantError"})


def _check_missing_invitees(result: Any, *, user: str) -> None:
    """Raise :class:`MemberPrivacyError` when Telegram returns ``missing_invitees``."""
    missing = getattr(result, "missing_invitees", None)
    if (
        isinstance(missing, Sequence)
        and not isinstance(missing, (str, bytes))
        and len(missing) > 0
    ):
        entry = missing[0]
        uid = getattr(entry, "user_id", None)
        premium_hint = (
            " (premium_would_allow_invite=True)"
            if getattr(entry, "premium_would_allow_invite", False)
            else ""
        )
        raise MemberPrivacyError(
            f"user {user} (id={uid}) was not invited by Telegram "
            f"(missing_invitees){premium_hint}"
        )


class TelethonBotBackend:
    """Adapter from Telethon ``TelegramClient`` to :class:`BotBackend`."""

    def __init__(
        self,
        client: Any,
        *,
        account_id: str | None = None,
        peer_flood_quarantine_seconds: int = 86400,
    ) -> None:
        self._client = client
        self._account_id = account_id
        self._peer_flood_quarantine_seconds = int(peer_flood_quarantine_seconds)

    def _translate_error(self, exc: Exception) -> BaseException:
        safety = classify_account_safety_error(
            exc,
            account_id=self._account_id,
            quarantine_seconds=self._peer_flood_quarantine_seconds,
        )
        if safety is not None:
            return safety
        translated = translate_rpc_error(exc, account_id=self._account_id)
        if translated is not exc:
            return translated
        name = type(exc).__name__
        if name in _PRIVACY_RPC_ERRORS:
            return MemberPrivacyError(str(exc) or name)
        if name in _ALREADY_PRESENT_RPC_ERRORS:
            return MemberAlreadyPresentError(str(exc) or name)
        return exc

    async def resolve_bot_info(self, bot_ref: str | int) -> BotInfo:
        ref = coerce_user_ref(str(bot_ref))
        try:
            entity = await self._client.get_entity(ref)
        except Exception as exc:
            raise self._translate_error(exc) from exc
        if isinstance(entity, list):
            entity = entity[0] if entity else None
        if entity is None:
            raise ValueError(f"could not resolve bot entity for {bot_ref!r}")
        return BotInfo(
            user_id=int(getattr(entity, "id", 0)),
            username=getattr(entity, "username", None),
            first_name=getattr(entity, "first_name", None),
            is_bot=bool(getattr(entity, "bot", False)),
        )

    async def add_bot(
        self,
        *,
        chat_id: int,
        bot_ref: str | int,
        start_param: str | None = None,
    ) -> None:
        from telethon.tl import functions

        ref = coerce_user_ref(str(bot_ref))
        try:
            chat_peer = await self._client.get_input_entity(chat_id)
            bot_peer = await self._client.get_input_entity(ref)
            if start_param is not None and start_param != "":
                await self._client(
                    functions.messages.StartBotRequest(
                        bot=bot_peer,
                        peer=chat_peer,
                        random_id=secrets.randbits(63),
                        start_param=start_param,
                    )
                )
                return
            result = await self._client(
                functions.channels.InviteToChannelRequest(
                    channel=chat_peer,
                    users=[bot_peer],
                )
            )
        except Exception as exc:
            raise self._translate_error(exc) from exc
        _check_missing_invitees(result, user=str(bot_ref))

    async def promote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        add_admins: bool = False,
        rank: str = "bot",
        change_info: bool = True,
        post_messages: bool = False,
        edit_messages: bool = False,
        delete_messages: bool = True,
        ban_users: bool = True,
        invite_users: bool = True,
        pin_messages: bool = True,
        manage_topics: bool = True,
        manage_call: bool = True,
        anonymous: bool = False,
        other: bool = True,
    ) -> None:
        from telethon.tl.functions.channels import EditAdminRequest
        from telethon.tl.types import ChatAdminRights

        try:
            channel = await self._client.get_input_entity(chat_id)
            member = await self._client.get_input_entity(coerce_user_ref(user))
        except Exception as exc:
            raise self._translate_error(exc) from exc

        rights = ChatAdminRights(
            change_info=change_info,
            post_messages=post_messages,
            edit_messages=edit_messages,
            delete_messages=delete_messages,
            ban_users=ban_users,
            invite_users=invite_users,
            pin_messages=pin_messages,
            add_admins=add_admins,
            anonymous=anonymous,
            manage_call=manage_call,
            other=other,
            manage_topics=manage_topics,
        )
        try:
            await self._client(
                EditAdminRequest(
                    channel=channel,
                    user_id=member,
                    admin_rights=rights,
                    rank=rank,
                )
            )
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        topic_id: int | None = None,
    ) -> int:
        kwargs: dict[str, Any] = {}
        if topic_id is not None:
            kwargs["reply_to"] = topic_id
        try:
            sent = await self._client.send_message(chat_id, text, **kwargs)
        except Exception as exc:
            raise self._translate_error(exc) from exc
        return int(getattr(sent, "id", 0))

    async def get_recent_messages(
        self,
        *,
        chat_id: int,
        limit: int = 20,
        topic_id: int | None = None,
    ) -> list[dict[str, Any]]:
        try:
            channel = await self._client.get_input_entity(chat_id)
            kwargs: dict[str, Any] = {"limit": limit}
            if topic_id is not None:
                kwargs["reply_to"] = topic_id
            out: list[dict[str, Any]] = []
            async for msg in self._client.iter_messages(channel, **kwargs):
                sender = getattr(msg, "sender", None)
                username = (
                    getattr(sender, "username", None) if sender is not None else None
                )
                reply_to = getattr(msg, "reply_to_msg_id", None)
                out.append(
                    {
                        "id": int(getattr(msg, "id", 0)),
                        "sender_username": username,
                        "reply_to_msg_id": int(reply_to) if reply_to else None,
                        "text": getattr(msg, "message", "") or "",
                    }
                )
        except Exception as exc:
            raise self._translate_error(exc) from exc
        return out

    async def delete_messages(
        self,
        *,
        chat_id: int,
        message_ids: Sequence[int],
    ) -> None:
        ids = [int(m) for m in message_ids]
        if not ids:
            return
        try:
            channel = await self._client.get_input_entity(chat_id)
            await self._client.delete_messages(channel, ids)
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def list_topics(self, *, chat_id: int) -> list[TopicSummary]:
        topic_backend = TelethonTopicBackend(self._client)
        try:
            return await topic_backend.list_topics(chat_id=chat_id)
        except Exception as exc:
            raise self._translate_error(exc) from exc


__all__ = ["TelethonBotBackend"]

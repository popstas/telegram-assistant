"""Telethon-backed :class:`GroupBackend` implementation.

Kept separate from :mod:`service` so the domain layer stays free of Telethon
imports. Each method translates a domain verb (``create_supergroup``,
``add_member``, ``promote_admin``, ``create_invite_link``, ``send_message``)
into the corresponding Telethon call.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from typing import Any

from telegram_assistant.members.service import (
    MemberAlreadyPresentError,
    MemberPrivacyError,
    coerce_user_ref,
)
from telegram_assistant.messages.pacing import SleepFn, sleep_step
from telegram_assistant.telegram_client.entities import (
    call_with_chat_peer_fallback,
    resolve_chat_input_entity,
)
from telegram_assistant.telegram_client.errors import (
    classify_account_safety_error,
    translate_flood_wait,
)
from telegram_assistant.telegram_client.rights import build_rights


def _check_missing_invitees(result: Any, *, user: str) -> None:
    """Raise :class:`MemberPrivacyError` if Telegram silently skipped the invitee.

    ``channels.InviteToChannelRequest`` returns ``messages.InvitedUsers`` which
    carries ``missing_invitees`` when Telegram declines to add a user due to
    privacy or Premium-only settings without raising an RPC error.
    """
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


class TelethonGroupBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`GroupBackend`."""

    def __init__(
        self,
        client: Any,
        *,
        invite_only: bool = False,
        account_id: str | None = None,
        peer_flood_quarantine_seconds: int = 86400,
        step_delay_seconds: float = 0.0,
        jitter_ratio: float = 0.0,
        sleep: SleepFn | None = None,
    ) -> None:
        self._client = client
        self._invite_only = bool(invite_only)
        self._account_id = account_id
        self._peer_flood_quarantine_seconds = int(peer_flood_quarantine_seconds)
        self._step_delay_seconds = max(float(step_delay_seconds), 0.0)
        self._jitter_ratio = float(jitter_ratio)
        self._sleep = sleep

    def _translate_error(self, exc: BaseException) -> BaseException:
        safety = classify_account_safety_error(
            exc,
            account_id=self._account_id,
            quarantine_seconds=self._peer_flood_quarantine_seconds,
        )
        if safety is not None:
            return safety
        if type(exc).__name__ == "UserAlreadyParticipantError":
            return MemberAlreadyPresentError(str(exc) or "UserAlreadyParticipantError")
        return translate_flood_wait(exc)

    async def _toggle_forum(self, channel: Any) -> None:
        from telethon.tl.functions.channels import ToggleForumRequest

        # Inspect ToggleForumRequest signature so layer-228 builds (which
        # require `tabs` and `sidebar`) and older builds both work cleanly.
        params = inspect.signature(ToggleForumRequest.__init__).parameters
        toggle_kwargs: dict[str, Any] = {"channel": channel, "enabled": True}
        if "tabs" in params:
            toggle_kwargs["tabs"] = True
        if "sidebar" in params:
            toggle_kwargs["sidebar"] = False
        try:
            toggle_req = ToggleForumRequest(**toggle_kwargs)
        except TypeError:
            toggle_req = ToggleForumRequest(channel=channel, enabled=True)
        try:
            await self._client(toggle_req)
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def enable_forum(self, *, chat_id: int) -> None:
        """Enable forum topics on an already-created supergroup."""
        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
        except Exception as exc:
            raise self._translate_error(exc) from exc
        await self._toggle_forum(channel)

    async def create_supergroup(
        self,
        *,
        title: str,
        about: str | None,
        enable_topics: bool,
    ) -> int:
        from telethon.tl.functions.channels import CreateChannelRequest

        try:
            result = await self._client(
                CreateChannelRequest(
                    title=title,
                    about=about or "",
                    megagroup=True,
                )
            )
        except Exception as exc:
            raise self._translate_error(exc) from exc
        # CreateChannelRequest returns Updates; the new channel sits in `.chats`.
        chats = getattr(result, "chats", None) or []
        if not chats:
            raise RuntimeError(
                "Telegram did not return a chat for the created supergroup"
            )
        channel = chats[0]
        chat_id = int(getattr(channel, "id", 0))
        if enable_topics:
            if self._step_delay_seconds > 0.0:
                await sleep_step(
                    self._step_delay_seconds,
                    self._jitter_ratio,
                    sleep=self._sleep,
                )
            await self._toggle_forum(channel)
        return chat_id

    async def add_member(self, *, chat_id: int, user: str) -> None:
        from telethon.tl.functions.channels import InviteToChannelRequest
        from telethon.tl.functions.messages import AddChatUserRequest

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            member = await self._client.get_input_entity(coerce_user_ref(user))
            if type(channel).__name__ == "InputPeerChat":
                result = await self._client(
                    AddChatUserRequest(
                        chat_id=channel.chat_id,
                        user_id=member,
                        fwd_limit=50,
                    )
                )
            else:
                result = await self._client(
                    InviteToChannelRequest(channel=channel, users=[member])
                )
        except Exception as exc:
            raise self._translate_error(exc) from exc
        _check_missing_invitees(result, user=user)

    async def invite_user(self, *, chat_id: int, user: str) -> None:
        """Alias for :meth:`add_member`."""
        await self.add_member(chat_id=chat_id, user=user)

    async def import_contact(
        self, *, phone: str, first_name: str, last_name: str = ""
    ) -> int | None:
        if self._invite_only:
            raise ValueError(
                "contacts.ImportContacts is disabled in invite_only mode"
            )
        from telethon.tl.functions.contacts import ImportContactsRequest
        from telethon.tl.types import InputPhoneContact

        try:
            result = await self._client(
                ImportContactsRequest(
                    contacts=[
                        InputPhoneContact(
                            client_id=0,
                            phone=phone,
                            first_name=first_name,
                            last_name=last_name,
                        )
                    ]
                )
            )
        except Exception as exc:
            raise self._translate_error(exc) from exc
        users = getattr(result, "users", None) or []
        if not users:
            # The phone is not registered on Telegram (or hides its number);
            # there is no user to add.
            return None
        return int(users[0].id)

    async def promote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        add_admins: bool = False,
        rank: str = "admin",
        change_info: bool = True,
        post_messages: bool = False,
        edit_messages: bool = False,
        delete_messages: bool = True,
        ban_users: bool = True,
        invite_users: bool = True,
        pin_messages: bool = True,
        anonymous: bool = False,
        manage_call: bool = True,
        other: bool = True,
        manage_topics: bool = True,
        post_stories: bool = False,
        edit_stories: bool = False,
        delete_stories: bool = False,
        manage_direct_messages: bool = False,
        manage_ranks: bool = False,
        manage_linked_peers: bool = False,
        manage_welcome_messages: bool = False,
    ) -> None:
        from telethon.tl.functions.channels import EditAdminRequest
        from telethon.tl.functions.messages import EditChatAdminRequest
        from telethon.tl.types import ChatAdminRights

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            member = await self._client.get_input_entity(coerce_user_ref(user))
        except Exception as exc:
            raise self._translate_error(exc) from exc
        if type(channel).__name__ == "InputPeerChat":
            try:
                await self._client(
                    EditChatAdminRequest(
                        chat_id=channel.chat_id,
                        user_id=member,
                        is_admin=True,
                    )
                )
            except Exception as exc:
                raise self._translate_error(exc) from exc
            return
        rights = build_rights(
            ChatAdminRights,
            {
                "change_info": change_info,
                "post_messages": post_messages,
                "edit_messages": edit_messages,
                "delete_messages": delete_messages,
                "ban_users": ban_users,
                "invite_users": invite_users,
                "pin_messages": pin_messages,
                "add_admins": add_admins,
                "anonymous": anonymous,
                "manage_call": manage_call,
                "other": other,
                "manage_topics": manage_topics,
                "post_stories": post_stories,
                "edit_stories": edit_stories,
                "delete_stories": delete_stories,
                "manage_direct_messages": manage_direct_messages,
                "manage_ranks": manage_ranks,
                "manage_linked_peers": manage_linked_peers,
                "manage_welcome_messages": manage_welcome_messages,
            },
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

    async def demote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        rank: str = "",
    ) -> None:
        """Revoke all admin rights for ``user`` in ``chat_id``."""
        from telethon.tl.functions.channels import EditAdminRequest
        from telethon.tl.functions.messages import EditChatAdminRequest
        from telethon.tl.types import ChatAdminRights

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            member = await self._client.get_input_entity(coerce_user_ref(user))
        except Exception as exc:
            raise self._translate_error(exc) from exc
        if type(channel).__name__ == "InputPeerChat":
            try:
                await self._client(
                    EditChatAdminRequest(
                        chat_id=channel.chat_id,
                        user_id=member,
                        is_admin=False,
                    )
                )
            except Exception as exc:
                raise self._translate_error(exc) from exc
            return
        rights = build_rights(
            ChatAdminRights,
            {
                "change_info": False,
                "post_messages": False,
                "edit_messages": False,
                "delete_messages": False,
                "ban_users": False,
                "invite_users": False,
                "pin_messages": False,
                "add_admins": False,
                "anonymous": False,
                "manage_call": False,
                "other": False,
                "manage_topics": False,
                "post_stories": False,
                "edit_stories": False,
                "delete_stories": False,
                "manage_direct_messages": False,
                "manage_ranks": False,
                "manage_linked_peers": False,
                "manage_welcome_messages": False,
            },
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

    async def create_invite_link(self, *, chat_id: int) -> str:
        from telethon.tl.functions.messages import ExportChatInviteRequest

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            result = await self._client(ExportChatInviteRequest(peer=channel))
        except Exception as exc:
            raise self._translate_error(exc) from exc
        link = getattr(result, "link", None)
        if not link:
            raise RuntimeError(
                f"Telegram did not return an invite link for chat {chat_id}"
            )
        return str(link)

    async def send_message(self, *, chat_id: int, text: str) -> int:
        try:
            sent = await call_with_chat_peer_fallback(
                self._client,
                chat_id,
                lambda target: self._client.send_message(target, text),
            )
        except Exception as exc:
            raise self._translate_error(exc) from exc
        message_id = getattr(sent, "id", 0)
        return int(message_id)

    async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
        from telethon.tl.functions.channels import ToggleForumRequest

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
        except Exception as exc:
            raise self._translate_error(exc) from exc
        # The constructor drifts across layers: `tabs` is absent before forum
        # tabs existed, and telethon 1.46 (layer 228) made it a *required*
        # Bool next to a new required `sidebar`. Pick the arguments from the
        # signature up front rather than catching `TypeError` around the call,
        # which would also swallow a TypeError raised by the RPC itself.
        # Only *building* the request may fall back on a TypeError (a build that
        # rejects `tabs=` at runtime); the RPC's own errors are never retried.
        unsupported = RuntimeError(
            "Telethon build does not support the `tabs` argument to "
            "ToggleForumRequest; cannot switch a forum to list layout"
        )
        params = inspect.signature(ToggleForumRequest.__init__).parameters
        kwargs: dict[str, Any] = {"channel": channel, "enabled": True}
        if "tabs" in params:
            kwargs["tabs"] = tabs
        if "sidebar" in params:
            # The sidebar layout is not something this service chooses.
            kwargs["sidebar"] = False
        if "tabs" not in kwargs and not tabs:
            raise unsupported
        try:
            request = ToggleForumRequest(**kwargs)
        except TypeError:
            if not tabs:
                raise unsupported from None
            # Tabs is Telegram's default for a forum: plain enable still works.
            request = ToggleForumRequest(channel=channel, enabled=True)
        try:
            await self._client(request)
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def set_title(self, *, chat_id: int, title: str) -> None:
        from telethon.tl.functions.channels import EditTitleRequest
        from telethon.tl.functions.messages import EditChatTitleRequest

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            if type(channel).__name__ == "InputPeerChat":
                await self._client(
                    EditChatTitleRequest(chat_id=channel.chat_id, title=title)
                )
            else:
                await self._client(EditTitleRequest(channel=channel, title=title))
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def set_default_permissions(
        self,
        *,
        chat_id: int,
        allow_create_topics: bool,
        allow_pin_messages: bool,
    ) -> None:
        from telethon.tl.functions.channels import GetFullChannelRequest
        from telethon.tl.functions.messages import (
            EditChatDefaultBannedRightsRequest,
            GetFullChatRequest,
        )
        from telethon.tl.types import ChatBannedRights

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            if type(channel).__name__ == "InputPeerChat":
                fetched = await self._client(
                    GetFullChatRequest(chat_id=channel.chat_id)
                )
            else:
                fetched = await self._client(
                    GetFullChannelRequest(channel=channel)
                )
        except Exception as exc:
            raise self._translate_error(exc) from exc

        chats = list(getattr(fetched, "chats", None) or ())
        full_chat = getattr(fetched, "full_chat", None)
        target_id = (
            int(getattr(full_chat, "id", 0) or 0) if full_chat is not None else 0
        )
        entity = next(
            (c for c in chats if int(getattr(c, "id", 0) or 0) == target_id),
            None,
        )
        if entity is None and len(chats) == 1:
            entity = chats[0]
        current_rights = getattr(entity, "default_banned_rights", None)

        params = inspect.signature(ChatBannedRights.__init__).parameters
        has_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        explicit_flags = [
            name for name in params if name not in {"self", "until_date", "kwargs"}
        ]
        rights_kwargs: dict[str, Any] = {
            "until_date": getattr(current_rights, "until_date", None),
        }
        if current_rights is not None:
            if explicit_flags and not has_var_kw:
                source_flags = explicit_flags
            else:
                to_dict = getattr(current_rights, "to_dict", None)
                if callable(to_dict):
                    raw_map = to_dict()
                    source_flags = [
                        str(k)
                        for k in (raw_map if isinstance(raw_map, dict) else {})
                        if not str(k).startswith("_") and str(k) != "until_date"
                    ]
                else:
                    source_flags = [
                        k
                        for k in vars(current_rights)
                        if not k.startswith("_") and k != "until_date"
                    ]
            for flag in source_flags:
                if hasattr(current_rights, flag):
                    val = getattr(current_rights, flag)
                    if val is not None:
                        rights_kwargs[flag] = val
        else:
            # Newly created supergroups forbid ordinary members from changing
            # chat info; preserve that default if GetFullChannel returned None.
            rights_kwargs["change_info"] = True

        # An allowed action maps to a *cleared* banned-rights flag. Patch only
        # the two flags managed here while preserving all other default rights.
        rights_kwargs["manage_topics"] = not allow_create_topics
        rights_kwargs["pin_messages"] = not allow_pin_messages
        rights = build_rights(
            ChatBannedRights,
            rights_kwargs,
            required_flags=("manage_topics", "pin_messages"),
        )
        try:
            await self._client(
                EditChatDefaultBannedRightsRequest(peer=channel, banned_rights=rights)
            )
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def get_recent_messages(
        self, *, chat_id: int, limit: int
    ) -> list[dict[str, Any]]:
        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            out: list[dict[str, Any]] = []
            async for msg in self._client.iter_messages(channel, limit=limit):
                sender = getattr(msg, "sender", None)
                username = (
                    getattr(sender, "username", None) if sender is not None else None
                )
                raw_sender_id = getattr(msg, "sender_id", None)
                if raw_sender_id is None and sender is not None:
                    raw_sender_id = getattr(sender, "id", None)
                sender_id = (
                    int(raw_sender_id)
                    if isinstance(raw_sender_id, int)
                    and not isinstance(raw_sender_id, bool)
                    else None
                )
                reply_to = getattr(msg, "reply_to_msg_id", None)
                out.append(
                    {
                        "id": int(getattr(msg, "id", 0)),
                        "sender_id": sender_id,
                        "sender_username": username,
                        "reply_to_msg_id": int(reply_to) if reply_to else None,
                        "text": getattr(msg, "message", "") or "",
                    }
                )
        except Exception as exc:
            raise self._translate_error(exc) from exc
        return out

    async def delete_messages(
        self, *, chat_id: int, message_ids: Sequence[int]
    ) -> None:
        ids = [int(m) for m in message_ids]
        if not ids:
            return
        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            await self._client.delete_messages(channel, ids)
        except Exception as exc:
            raise self._translate_error(exc) from exc

    async def chat_exists(self, *, chat_id: int) -> bool:
        """Return whether ``chat_id`` still resolves to a live channel.

        Used to guard the group_create replay path: a chat deleted out-of-band
        must be re-created, not replayed. A FLOOD_WAIT or account safety error
        is re-raised (translated) so the caller can promote it to
        ``needs_review`` or quarantine; a "not found"-style error resolves to
        ``False``. Any other error propagates unchanged.
        """
        from telethon.errors import (
            ChannelInvalidError,
            ChannelPrivateError,
            ChatForbiddenError,
            ChatIdInvalidError,
            PeerIdInvalidError,
        )
        from telethon.tl.functions.channels import GetFullChannelRequest
        from telethon.tl.functions.messages import GetFullChatRequest

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            if type(channel).__name__ == "InputPeerChat":
                await self._client(GetFullChatRequest(chat_id=channel.chat_id))
            else:
                await self._client(GetFullChannelRequest(channel=channel))
        except Exception as exc:
            translated = self._translate_error(exc)
            if translated is not exc:
                # A FLOOD_WAIT or account safety error was translated — re-raise it.
                raise translated from exc
            # The chat is gone when Telegram reports the channel/peer is
            # invalid, private, forbidden, or unknown, or when entity resolution
            # can't find it (``get_input_entity`` raises ``ValueError``). Match
            # concrete exception types rather than sniffing message strings,
            # which drift across Telethon versions and locales. Anything else
            # is unexpected and propagates unchanged.
            if isinstance(
                exc,
                (
                    ChannelInvalidError,
                    ChannelPrivateError,
                    ChatForbiddenError,
                    ChatIdInvalidError,
                    PeerIdInvalidError,
                    ValueError,
                ),
            ):
                return False
            raise
        return True

    async def get_topics_layout(self, *, chat_id: int) -> bool:
        from telethon.tl.functions.channels import GetFullChannelRequest

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            full = await self._client(GetFullChannelRequest(channel=channel))
        except Exception as exc:
            raise self._translate_error(exc) from exc
        # `forum_tabs` is a flag on the Channel constructor (flags2.19), not
        # on ChannelFull. Telegram returns the matching Channel in
        # `messages.ChatFull.chats`; resolve it by id from `full_chat.id` and
        # fall back to the first chat if Telegram only returned one.
        chats = list(getattr(full, "chats", None) or [])
        full_chat = getattr(full, "full_chat", None)
        target_id = int(getattr(full_chat, "id", 0)) if full_chat is not None else 0
        target = next(
            (c for c in chats if int(getattr(c, "id", 0)) == target_id),
            None,
        )
        if target is None and chats:
            target = chats[0]
        return bool(getattr(target, "forum_tabs", False))

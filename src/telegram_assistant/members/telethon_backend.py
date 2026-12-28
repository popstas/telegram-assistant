"""Telethon-backed :class:`MemberAddBackend` implementation.

Kept separate from :mod:`service` so the domain layer stays Telethon-free.
The adapter translates the two domain verbs (``add_member``,
``promote_admin``) into the corresponding Telethon RPCs and maps known
Telegram error strings into our :class:`MemberPrivacyError` /
:class:`MemberAlreadyPresentError` so the bulk loop can categorise the
outcome.

:class:`TelethonMemberListBackend` at the bottom of this module is the read
counterpart, backing :func:`telegram_assistant.members.listing.list_members`.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from telegram_assistant.members.listing import MemberListResult, Participant
from telegram_assistant.members.service import (
    BasicGroupUnsupportedError,
    MemberAlreadyPresentError,
    MemberNotPresentError,
    MemberPrivacyError,
    ProtectedUserNotFoundError,
    coerce_user_ref,
    is_definite_user_not_found,
    is_invalid_username_ref,
    normalize_user_ref,
)
from telegram_assistant.telegram_client.entities import resolve_chat_input_entity
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    classify_account_safety_error,
    translate_rpc_error,
)
from telegram_assistant.telegram_client.rights import build_rights
from telegram_assistant.worker.queue import FloodWaitError

# Telegram's RPC error class names that map to our domain errors. We match by
# class name so we don't have to import telethon at module load — the import
# happens lazily inside the methods.
#
# CRITICAL ANTI-BAN INVARIANT: ``PeerFloodError`` MUST NEVER be in this set!
# ``PEER_FLOOD`` is an account-level spam signal from Telegram; treating it as
# per-user privacy caused bulk loops to keep hammering Telegram on subsequent
# users and get accounts banned. It is classified into ``PeerFloodAccountError``
# via ``classify_account_safety_error`` instead.
_PRIVACY_RPC_ERRORS = {
    "UserPrivacyRestrictedError",
    "UserNotMutualContactError",
    "UserChannelsTooMuchError",
    "BotGroupsBlockedError",
}

_ALREADY_PRESENT_RPC_ERRORS = {
    "UserAlreadyParticipantError",
}

_NOT_PRESENT_RPC_ERRORS = {
    "UserNotParticipantError",
    "ParticipantIdInvalidError",
}


def _classify_rpc_error(
    exc: Exception,
    *,
    account_id: str | None = None,
    quarantine_seconds: int = 86400,
) -> Exception:
    safety = classify_account_safety_error(
        exc,
        account_id=account_id,
        quarantine_seconds=quarantine_seconds,
    )
    if safety is not None:
        return safety
    translated = translate_rpc_error(exc, account_id=account_id)
    if translated is not exc and isinstance(translated, Exception):
        return translated
    if isinstance(exc, FloodWaitError):
        return exc
    name = type(exc).__name__
    if name in _PRIVACY_RPC_ERRORS or (
        "BOT_ACCESS_RESTRICTED" in str(exc)
        or getattr(exc, "message", "") == "BOT_ACCESS_RESTRICTED"
    ):
        return MemberPrivacyError(str(exc) or name)
    if name == "UserIdInvalidError":
        return ValueError(str(exc) or name)
    if name in _ALREADY_PRESENT_RPC_ERRORS:
        return MemberAlreadyPresentError(str(exc) or name)
    if name in _NOT_PRESENT_RPC_ERRORS:
        return MemberNotPresentError(str(exc) or name)
    return exc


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


class TelethonMemberBackend:
    """Adapter from the Telethon ``TelegramClient`` to ``MemberAddBackend``."""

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
        self._resolved_user_ids: dict[str, int | None] = {}
        self._not_found_users: dict[str, str] = {}

    def _classify(self, exc: Exception) -> Exception:
        return _classify_rpc_error(
            exc,
            account_id=self._account_id,
            quarantine_seconds=self._peer_flood_quarantine_seconds,
        )

    async def resolve_user_id(self, user: str) -> int | None:
        """Resolve a user reference (``@username``, phone, or numeric id) to a numeric user id.

        Distinguishes definite username-not-found errors (including
        syntactically invalid usernames rejected by
        ``telethon.utils.parse_username``, cached per backend instance and
        re-raised as :class:`ProtectedUserNotFoundError`) from phone lookup
        misses, session-cache misses, and transient/network/RPC errors, which
        propagate uncached so fail-closed safety checks refuse actions when an
        identity cannot be verified.
        """
        raw_text = str(user).strip()
        norm = normalize_user_ref(user)
        is_self_alias = raw_text.lower() in ("me", "self")
        key = f"alias:{raw_text.lower()}" if is_self_alias else norm.value
        if key in self._resolved_user_ids:
            return self._resolved_user_ids[key]
        if key in self._not_found_users:
            raise ProtectedUserNotFoundError(self._not_found_users[key])
        coerced = coerce_user_ref(user)
        if isinstance(coerced, int):
            self._resolved_user_ids[key] = coerced
            return coerced
        if is_invalid_username_ref(user):
            reason = f"invalid Telegram username format: {key}"
            self._not_found_users[key] = reason
            raise ProtectedUserNotFoundError(reason)
        try:
            entity = await self._client.get_entity(coerced)
        except Exception as exc:
            mapped = self._classify(exc)
            if isinstance(mapped, (AccountSafetyError, FloodWaitError)):
                raise mapped from exc
            if (
                norm.kind == "username"
                and not is_self_alias
                and (
                    is_definite_user_not_found(exc, user=user)
                    or is_definite_user_not_found(mapped, user=user)
                )
            ):
                reason = str(exc) or type(exc).__name__
                self._not_found_users[key] = reason
                raise ProtectedUserNotFoundError(reason) from exc
            raise mapped from exc
        raw_id = getattr(entity, "id", None)
        if raw_id is None:
            raise ValueError(f"resolved entity for {user!r} has no numeric id")
        uid = int(raw_id)
        self._resolved_user_ids[key] = uid
        return uid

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
            raise self._classify(exc) from exc
        _check_missing_invitees(result, user=user)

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
            raise self._classify(exc) from exc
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
                raise self._classify(exc) from exc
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
            raise self._classify(exc) from exc

    async def demote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        rank: str = "",
    ) -> None:
        """Revoke all admin rights for ``user`` without removing them."""
        from telethon.tl.functions.channels import EditAdminRequest
        from telethon.tl.functions.messages import EditChatAdminRequest
        from telethon.tl.types import ChatAdminRights

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            member = await self._client.get_input_entity(coerce_user_ref(user))
        except Exception as exc:
            raise self._classify(exc) from exc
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
                raise self._classify(exc) from exc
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
            raise self._classify(exc) from exc

    async def demote_member(
        self,
        *,
        chat_id: int,
        user: str,
        rank: str = "",
    ) -> None:
        """Alias for :meth:`demote_admin`."""
        await self.demote_admin(chat_id=chat_id, user=user, rank=rank)

    async def restrict_member(
        self,
        *,
        chat_id: int,
        user: str,
        until_date: datetime | int | None = None,
        send_messages: bool = True,
        send_media: bool = True,
        send_stickers: bool = True,
        send_gifs: bool = True,
        send_games: bool = True,
        send_inline: bool = True,
        embed_links: bool = True,
        send_polls: bool = True,
        change_info: bool = False,
        invite_users: bool = False,
        pin_messages: bool = False,
        manage_topics: bool = False,
        send_photos: bool | None = None,
        send_videos: bool | None = None,
        send_roundvideos: bool | None = None,
        send_audios: bool | None = None,
        send_voices: bool | None = None,
        send_docs: bool | None = None,
        send_plain: bool | None = None,
        edit_rank: bool = False,
        send_reactions: bool = False,
        manage_linked_peers: bool = False,
    ) -> None:
        """Mute / set read-only restrictions on ``user`` without kicking them."""
        from telethon.tl.functions.channels import EditBannedRequest
        from telethon.tl.types import ChatBannedRights

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            if type(channel).__name__ == "InputPeerChat":
                raise BasicGroupUnsupportedError(
                    "Telegram basic groups do not support per-user restrict/unban; "
                    "run `chats migrate-to-supergroup` first"
                )
            member = await self._client.get_input_entity(coerce_user_ref(user))
        except BasicGroupUnsupportedError:
            raise
        except Exception as exc:
            raise self._classify(exc) from exc

        granular_raw: dict[str, tuple[bool | None, bool]] = {
            "send_photos": (send_photos, send_media),
            "send_videos": (send_videos, send_media),
            "send_roundvideos": (send_roundvideos, send_media),
            "send_audios": (send_audios, send_media),
            "send_voices": (send_voices, send_media),
            "send_docs": (send_docs, send_media),
            "send_plain": (send_plain, send_messages),
        }
        inherited_optional = [k for k, (val, _) in granular_raw.items() if val is None]
        granular_eff = {
            k: (bool(fallback) if val is None else bool(val))
            for k, (val, fallback) in granular_raw.items()
        }

        restricted = build_rights(
            ChatBannedRights,
            {
                "until_date": until_date,
                "view_messages": False,
                "send_messages": send_messages,
                "send_media": send_media,
                "send_stickers": send_stickers,
                "send_gifs": send_gifs,
                "send_games": send_games,
                "send_inline": send_inline,
                "embed_links": embed_links,
                "send_polls": send_polls,
                "change_info": change_info,
                "invite_users": invite_users,
                "pin_messages": pin_messages,
                "manage_topics": manage_topics,
                **granular_eff,
                "edit_rank": edit_rank,
                "send_reactions": send_reactions,
                "manage_linked_peers": manage_linked_peers,
            },
            optional_flags=inherited_optional,
        )
        try:
            await self._client(
                EditBannedRequest(
                    channel=channel,
                    participant=member,
                    banned_rights=restricted,
                )
            )
        except Exception as exc:
            raise self._classify(exc) from exc

    async def ban_member(
        self, *, chat_id: int, user: str, revoke_history: bool = False
    ) -> None:
        from telethon.tl.functions.channels import EditBannedRequest
        from telethon.tl.functions.messages import DeleteChatUserRequest
        from telethon.tl.types import ChatBannedRights

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            member = await self._client.get_input_entity(coerce_user_ref(user))
        except Exception as exc:
            raise self._classify(exc) from exc
        if type(channel).__name__ == "InputPeerChat":
            try:
                await self._client(
                    DeleteChatUserRequest(
                        chat_id=channel.chat_id,
                        user_id=member,
                        revoke_history=revoke_history,
                    )
                )
            except Exception as exc:
                raise self._classify(exc) from exc
            return
        banned = build_rights(
            ChatBannedRights,
            {
                "until_date": None,
                "view_messages": True,
                "send_messages": True,
                "send_media": True,
                "send_stickers": True,
                "send_gifs": True,
                "send_games": True,
                "send_inline": True,
                "embed_links": True,
            },
        )
        try:
            await self._client(
                EditBannedRequest(channel=channel, participant=member, banned_rights=banned)
            )
        except Exception as exc:
            raise self._classify(exc) from exc

    async def unban_member(self, *, chat_id: int, user: str) -> None:
        from telethon.tl.functions.channels import EditBannedRequest
        from telethon.tl.types import ChatBannedRights

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            if type(channel).__name__ == "InputPeerChat":
                raise BasicGroupUnsupportedError(
                    "Telegram basic groups do not support per-user restrict/unban; "
                    "run `chats migrate-to-supergroup` first"
                )
            member = await self._client.get_input_entity(coerce_user_ref(user))
        except BasicGroupUnsupportedError:
            raise
        except Exception as exc:
            raise self._classify(exc) from exc
        cleared = ChatBannedRights(until_date=None)
        try:
            await self._client(
                EditBannedRequest(channel=channel, participant=member, banned_rights=cleared)
            )
        except Exception as exc:
            raise self._classify(exc) from exc

    async def set_member_rank(
        self, *, chat_id: int, user: str, rank: str
    ) -> None:
        from telethon.tl.functions.messages import EditChatParticipantRankRequest

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            participant = await self._client.get_input_entity(coerce_user_ref(user))
            await self._client(
                EditChatParticipantRankRequest(
                    peer=peer,
                    participant=participant,
                    rank=rank,
                )
            )
        except Exception as exc:
            raise self._classify(exc) from exc

    async def create_invite_link(self, *, chat_id: int) -> str:
        from telethon.tl.functions.messages import ExportChatInviteRequest

        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            result = await self._client(ExportChatInviteRequest(peer=channel))
        except Exception as exc:
            raise self._classify(exc) from exc
        link = getattr(result, "link", None)
        if not link:
            raise RuntimeError(
                f"Telegram did not return an invite link for chat {chat_id}"
            )
        return str(link)


# ---------------------------------------------------------------------------
# Read side: participants listing
# ---------------------------------------------------------------------------

#: Telegram serves participants 200 at a time; a wider page is silently clamped.
_PARTICIPANTS_PAGE_SIZE = 200

#: Legacy basic groups top out around 200 members — one GetFullChat is enough.
_BASIC_CHAT_ROSTER_CAP = 1000


def _participant_user_id(raw: Any) -> int | None:
    """Read a participant's user id.

    Telegram spells it ``user_id`` on the plain/admin/creator classes and
    ``peer`` (a ``PeerUser``) on the left/banned ones.
    """
    user_id = getattr(raw, "user_id", None)
    if user_id is not None:
        return int(user_id)
    peer = getattr(raw, "peer", None)
    peer_id = getattr(peer, "user_id", None)
    return int(peer_id) if peer_id is not None else None


def _channel_role(raw: Any) -> str:
    name = type(raw).__name__
    if name == "ChannelParticipantCreator":
        return "creator"
    if name == "ChannelParticipantAdmin":
        return "admin"
    if name == "ChannelParticipantBanned":
        # ``left`` means kicked out; otherwise the user is still in the chat
        # under restrictions.
        return "banned" if getattr(raw, "left", False) else "restricted"
    if name == "ChannelParticipantLeft":
        return "left"
    return "member"


def _chat_role(raw: Any) -> str:
    name = type(raw).__name__
    if name == "ChatParticipantCreator":
        return "creator"
    if name == "ChatParticipantAdmin":
        return "admin"
    return "member"


def _extract_rights_dict(raw_rights: Any) -> dict[str, bool] | None:
    """Convert Telethon ChatAdminRights / ChatBannedRights to ``dict[str, bool]``."""
    if raw_rights is None:
        return None
    if isinstance(raw_rights, dict):
        items = raw_rights.items()
    else:
        to_dict = getattr(raw_rights, "to_dict", None)
        if callable(to_dict):
            raw_map = to_dict()
            items = raw_map.items() if isinstance(raw_map, dict) else ()
        else:
            items = vars(raw_rights).items()
    result = {
        str(k): bool(v)
        for k, v in items
        if not str(k).startswith("_") and str(k) != "until_date"
    }
    return result or None


def _to_participant(raw: Any, users: dict[int, Any], role: str) -> Participant | None:
    user_id = _participant_user_id(raw)
    if user_id is None:
        return None
    user = users.get(user_id)
    raw_rank = getattr(raw, "rank", None)
    rank = str(raw_rank) if raw_rank else None
    return Participant(
        user_id=user_id,
        username=getattr(user, "username", None),
        first_name=getattr(user, "first_name", None),
        last_name=getattr(user, "last_name", None),
        is_bot=bool(getattr(user, "bot", False)),
        role=role,
        admin_rights=_extract_rights_dict(getattr(raw, "admin_rights", None)),
        banned_rights=_extract_rights_dict(getattr(raw, "banned_rights", None)),
        rank=rank,
    )


def _matches_query(participant: Participant, query: str | None) -> bool:
    if not query:
        return True
    needle = query.casefold()
    haystack = " ".join(
        part
        for part in (
            participant.username,
            participant.first_name,
            participant.last_name,
        )
        if part
    )
    return needle in haystack.casefold()


def _matches_filter(participant: Participant, filter: str) -> bool:
    if filter == "admins":
        return participant.role in {"creator", "admin"}
    if filter == "bots":
        return participant.is_bot
    return True


class TelethonMemberListBackend:
    """Adapter from the Telethon ``TelegramClient`` to ``MemberListBackend``.

    Supergroups/channels go through ``channels.GetParticipants`` /
    ``channels.GetParticipant``; legacy basic groups have neither, so they fall
    back to a single ``messages.GetFullChat`` whose roster is filtered locally.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def list_participants(
        self, *, chat_id: int, limit: int, query: str | None, filter: str
    ) -> MemberListResult:
        peer = await self._input_peer(chat_id)
        kind = type(peer).__name__
        if kind == "InputPeerChannel":
            return await self._channel_participants(
                peer, limit=limit, query=query, filter=filter
            )
        if kind == "InputPeerChat":
            return await self._chat_participants(
                peer, limit=limit, query=query, filter=filter
            )
        raise ValueError(f"chat {chat_id} has no participants (resolved to {kind})")

    async def get_participant(self, *, chat_id: int, user: str) -> Participant | None:
        peer = await self._input_peer(chat_id)
        kind = type(peer).__name__
        member = await self._input_peer_for_user(user)
        if kind == "InputPeerChannel":
            from telethon.tl import functions

            try:
                result = await self._client(
                    functions.channels.GetParticipantRequest(
                        channel=peer, participant=member
                    )
                )
            except Exception as exc:
                mapped = _classify_rpc_error(exc)
                if isinstance(mapped, MemberNotPresentError):
                    # A normal negative answer, not a failure.
                    return None
                raise mapped from exc
            users = {u.id: u for u in getattr(result, "users", ()) or ()}
            raw = getattr(result, "participant", None)
            if raw is None:
                return None
            return _to_participant(raw, users, _channel_role(raw))
        if kind == "InputPeerChat":
            if type(member).__name__ == "InputPeerSelf":
                try:
                    me = await self._client.get_me()
                except Exception as exc:
                    raise _classify_rpc_error(exc) from exc
                raw_me_id = getattr(me, "id", None)
                target_id = int(raw_me_id) if raw_me_id is not None else None
            else:
                target_id = getattr(member, "user_id", None)
            roster = await self._chat_participants(
                peer, limit=_BASIC_CHAT_ROSTER_CAP, query=None, filter="all"
            )
            for participant in roster.participants:
                if participant.user_id == target_id:
                    return participant
            return None
        raise ValueError(f"chat {chat_id} has no participants (resolved to {kind})")

    # -- internals ---------------------------------------------------------

    async def _input_peer(self, chat_id: int) -> Any:
        try:
            return await resolve_chat_input_entity(self._client, chat_id)
        except Exception as exc:
            raise _classify_rpc_error(exc) from exc

    async def _input_peer_for_user(self, user: str) -> Any:
        try:
            return await self._client.get_input_entity(coerce_user_ref(user))
        except Exception as exc:
            raise _classify_rpc_error(exc) from exc

    def _channel_filter(self, filter: str, query: str | None) -> Any:
        from telethon.tl import types

        if filter == "admins":
            return types.ChannelParticipantsAdmins()
        if filter == "bots":
            return types.ChannelParticipantsBots()
        # Search — not ``Recent``, which caps out near 200 and does not page.
        # Telethon's own iter_participants uses Search("") for full walks.
        return types.ChannelParticipantsSearch(query or "")

    async def _channel_participants(
        self, peer: Any, *, limit: int, query: str | None, filter: str
    ) -> MemberListResult:
        from telethon.tl import functions

        participants_filter = self._channel_filter(filter, query)
        # ``admins``/``bots`` have no server-side search, so the query is
        # re-applied locally for them.
        local_query = query if filter in {"admins", "bots"} else None

        collected: list[Participant] = []
        seen: set[int] = set()
        total: int | None = None
        offset = 0
        exhausted = False

        while len(collected) < limit:
            page_size = min(_PARTICIPANTS_PAGE_SIZE, limit - len(collected))
            try:
                page = await self._client(
                    functions.channels.GetParticipantsRequest(
                        channel=peer,
                        filter=participants_filter,
                        offset=offset,
                        limit=page_size,
                        hash=0,
                    )
                )
            except Exception as exc:
                raise _classify_rpc_error(exc) from exc

            count = getattr(page, "count", None)
            if count is not None:
                total = int(count)
            raw_participants = list(getattr(page, "participants", ()) or ())
            if not raw_participants:
                exhausted = total is None or offset >= total
                break
            users = {u.id: u for u in getattr(page, "users", ()) or ()}

            for raw in raw_participants:
                mapped = _to_participant(raw, users, _channel_role(raw))
                if mapped is None or mapped.user_id in seen:
                    continue
                if not _matches_query(mapped, local_query):
                    continue
                seen.add(mapped.user_id)
                collected.append(mapped)
                if len(collected) >= limit:
                    break

            offset += len(raw_participants)
            if total is not None and offset >= total:
                exhausted = True
                break

        return MemberListResult(
            participants=tuple(collected),
            participants_count=total,
            truncated=not exhausted,
        )

    async def _chat_participants(
        self, peer: Any, *, limit: int, query: str | None, filter: str
    ) -> MemberListResult:
        from telethon.tl import functions

        try:
            result = await self._client(
                functions.messages.GetFullChatRequest(chat_id=peer.chat_id)
            )
        except Exception as exc:
            raise _classify_rpc_error(exc) from exc

        full_chat = getattr(result, "full_chat", None)
        container = getattr(full_chat, "participants", None)
        raw_participants = list(getattr(container, "participants", ()) or ())
        users = {u.id: u for u in getattr(result, "users", ()) or ()}

        mapped: list[Participant] = []
        for raw in raw_participants:
            participant = _to_participant(raw, users, _chat_role(raw))
            if participant is not None:
                mapped.append(participant)

        selected = [
            p for p in mapped if _matches_filter(p, filter) and _matches_query(p, query)
        ]
        return MemberListResult(
            participants=tuple(selected[:limit]),
            participants_count=len(mapped),
            truncated=len(selected) > limit,
        )

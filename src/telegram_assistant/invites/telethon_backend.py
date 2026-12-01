"""Telethon adapter for :class:`telegram_assistant.invites.service.InviteBackend`."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from telegram_assistant.invites.service import (
    HandleJoinRequestResult,
    InviteLinkInfo,
    InviteLinkRevokeResult,
    InvitePreview,
    JoinByInviteResult,
    JoinRequestInfo,
)
from telegram_assistant.telegram_client.errors import translate_rpc_error


def _raise_translated(exc: Exception) -> None:
    translated = translate_rpc_error(exc)
    if translated is not exc:
        raise translated from exc
    raise exc


def _to_invite_info(raw: Any) -> InviteLinkInfo:
    invite = getattr(raw, "invite", raw)
    return InviteLinkInfo(
        link=str(getattr(invite, "link", "")),
        title=getattr(invite, "title", None),
        admin_id=getattr(invite, "admin_id", None),
        date=getattr(invite, "date", None),
        expire_date=getattr(invite, "expire_date", None),
        usage_limit=getattr(invite, "usage_limit", None),
        usage=int(getattr(invite, "usage", 0) or 0),
        requested=int(getattr(invite, "requested", 0) or 0),
        revoked=bool(getattr(invite, "revoked", False)),
        permanent=bool(getattr(invite, "permanent", False)),
        request_needed=bool(getattr(invite, "request_needed", False)),
    )


def _is_already_member_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in {"UserAlreadyParticipantError", "ChatInviteAlready"}:
        return True
    msg = str(getattr(exc, "message", "") or exc)
    return "USER_ALREADY_PARTICIPANT" in msg


def _is_join_request_sent_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name == "InviteRequestSentError":
        return True
    msg = str(getattr(exc, "message", "") or exc)
    return "INVITE_REQUEST_SENT" in msg


class TelethonInviteBackend:
    """Adapter from Telethon ``TelegramClient`` to :class:`InviteBackend`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def create_invite_link(
        self,
        *,
        chat_id: int,
        title: str | None = None,
        expire_date: datetime | None = None,
        usage_limit: int | None = None,
        request_needed: bool = False,
        revoke_permanent: bool = False,
    ) -> InviteLinkInfo:
        from telethon.tl import functions

        try:
            peer = await self._client.get_input_entity(chat_id)
            result = await self._client(
                functions.messages.ExportChatInviteRequest(
                    peer=peer,
                    legacy_revoke_permanent=revoke_permanent or None,
                    request_needed=request_needed or None,
                    expire_date=expire_date,
                    usage_limit=usage_limit,
                    title=title,
                )
            )
        except Exception as exc:
            _raise_translated(exc)
        return _to_invite_info(result)

    async def list_invite_links(
        self,
        *,
        chat_id: int,
        revoked: bool = False,
        limit: int = 50,
    ) -> list[InviteLinkInfo]:
        from telethon.tl import functions, types

        try:
            peer = await self._client.get_input_entity(chat_id)
            result = await self._client(
                functions.messages.GetExportedChatInvitesRequest(
                    peer=peer,
                    admin_id=types.InputUserSelf(),
                    limit=limit,
                    revoked=revoked,
                )
            )
        except Exception as exc:
            _raise_translated(exc)
        invites = getattr(result, "invites", None) or []
        return [_to_invite_info(inv) for inv in invites]

    async def edit_invite_link(
        self,
        *,
        chat_id: int,
        link: str,
        title: str | None = None,
        expire_date: datetime | None = None,
        usage_limit: int | None = None,
        request_needed: bool | None = None,
    ) -> InviteLinkInfo:
        from telethon.tl import functions

        try:
            peer = await self._client.get_input_entity(chat_id)
            result = await self._client(
                functions.messages.EditExportedChatInviteRequest(
                    peer=peer,
                    link=link,
                    expire_date=expire_date,
                    usage_limit=usage_limit,
                    request_needed=request_needed,
                    title=title,
                )
            )
        except Exception as exc:
            _raise_translated(exc)
        return _to_invite_info(result)

    async def revoke_invite_link(
        self,
        *,
        chat_id: int,
        link: str,
        delete: bool = False,
    ) -> InviteLinkRevokeResult:
        from telethon.tl import functions

        try:
            peer = await self._client.get_input_entity(chat_id)
            result = await self._client(
                functions.messages.EditExportedChatInviteRequest(
                    peer=peer,
                    link=link,
                    revoked=True,
                )
            )
            info = _to_invite_info(result)
            deleted = False
            if delete:
                await self._client(
                    functions.messages.DeleteExportedChatInviteRequest(
                        peer=peer,
                        link=link,
                    )
                )
                deleted = True
        except Exception as exc:
            _raise_translated(exc)

        return InviteLinkRevokeResult(
            chat_id=chat_id,
            link=info.link or link,
            revoked=True,
            deleted=deleted,
            invite=info,
        )

    async def check_invite_link(
        self,
        *,
        invite_hash: str,
    ) -> InvitePreview:
        from telethon.tl import functions

        try:
            result = await self._client(
                functions.messages.CheckChatInviteRequest(hash=invite_hash)
            )
        except Exception as exc:
            _raise_translated(exc)

        kind = type(result).__name__
        if kind == "ChatInviteAlready":
            chat = getattr(result, "chat", None)
            return InvitePreview(
                invite_hash=invite_hash,
                title=getattr(chat, "title", None),
                participants_count=getattr(chat, "participants_count", None),
                already_member=True,
                request_needed=False,
                chat_id=int(chat.id) if getattr(chat, "id", None) is not None else None,
                channel=bool(getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False)),
                broadcast=bool(getattr(chat, "broadcast", False)),
                megagroup=bool(getattr(chat, "megagroup", False)),
            )

        if kind == "ChatInvitePeek":
            chat = getattr(result, "chat", None)
            return InvitePreview(
                invite_hash=invite_hash,
                title=getattr(chat, "title", None),
                participants_count=getattr(chat, "participants_count", None),
                already_member=False,
                request_needed=False,
                chat_id=int(chat.id) if getattr(chat, "id", None) is not None else None,
                channel=bool(getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False)),
                broadcast=bool(getattr(chat, "broadcast", False)),
                megagroup=bool(getattr(chat, "megagroup", False)),
            )

        return InvitePreview(
            invite_hash=invite_hash,
            title=getattr(result, "title", None),
            about=getattr(result, "about", None),
            participants_count=getattr(result, "participants_count", None),
            already_member=False,
            request_needed=bool(getattr(result, "request_needed", False)),
            chat_id=None,
            channel=bool(getattr(result, "channel", False)),
            broadcast=bool(getattr(result, "broadcast", False)),
            megagroup=bool(getattr(result, "megagroup", False)),
        )

    async def join_by_invite_link(
        self,
        *,
        invite_hash: str,
    ) -> JoinByInviteResult:
        from telethon.tl import functions

        try:
            result = await self._client(
                functions.messages.ImportChatInviteRequest(hash=invite_hash)
            )
        except Exception as exc:
            if _is_already_member_error(exc):
                chat = getattr(exc, "chat", None)
                chat_id = (
                    int(chat.id) if getattr(chat, "id", None) is not None else None
                )
                title = getattr(chat, "title", None)
                if chat_id is None:
                    try:
                        preview = await self.check_invite_link(invite_hash=invite_hash)
                        chat_id = preview.chat_id
                        title = title or preview.title
                    except Exception:
                        pass
                return JoinByInviteResult(
                    status="already_member",
                    already_member=True,
                    chat_id=chat_id,
                    title=title,
                )
            if _is_join_request_sent_error(exc):
                return JoinByInviteResult(
                    status="join_request_sent",
                    already_member=False,
                    request_needed=True,
                )
            _raise_translated(exc)

        if type(result).__name__ == "ChatInviteAlready":
            chat = getattr(result, "chat", None)
            return JoinByInviteResult(
                status="already_member",
                already_member=True,
                chat_id=int(chat.id) if getattr(chat, "id", None) is not None else None,
                title=getattr(chat, "title", None),
            )

        chats = list(getattr(result, "chats", None) or [])
        chat = chats[0] if chats else None
        return JoinByInviteResult(
            status="joined",
            already_member=False,
            chat_id=int(chat.id) if getattr(chat, "id", None) is not None else None,
            title=getattr(chat, "title", None),
        )

    async def list_join_requests(
        self,
        *,
        chat_id: int,
        link: str | None = None,
        limit: int = 50,
    ) -> list[JoinRequestInfo]:
        from telethon.tl import functions, types

        try:
            peer = await self._client.get_input_entity(chat_id)
            result = await self._client(
                functions.messages.GetChatInviteImportersRequest(
                    peer=peer,
                    offset_date=None,
                    offset_user=types.InputUserEmpty(),
                    limit=limit,
                    requested=True,
                    link=link,
                )
            )
        except Exception as exc:
            _raise_translated(exc)

        users_by_id = {
            int(u.id): u
            for u in (getattr(result, "users", None) or [])
            if getattr(u, "id", None) is not None
        }
        out: list[JoinRequestInfo] = []
        for imp in getattr(result, "importers", None) or []:
            uid = int(getattr(imp, "user_id", 0))
            user = users_by_id.get(uid)
            out.append(
                JoinRequestInfo(
                    user_id=uid,
                    username=getattr(user, "username", None) if user else None,
                    first_name=getattr(user, "first_name", None) if user else None,
                    last_name=getattr(user, "last_name", None) if user else None,
                    date=getattr(imp, "date", None),
                    about=getattr(imp, "about", None),
                    via_chatlist=bool(getattr(imp, "via_chatlist", False)),
                )
            )
        return out

    async def handle_join_request(
        self,
        *,
        chat_id: int,
        user_ref: str | int,
        approved: bool,
    ) -> HandleJoinRequestResult:
        from telethon.tl import functions

        try:
            peer = await self._client.get_input_entity(chat_id)
            user_peer = await self._client.get_input_entity(user_ref)
            await self._client(
                functions.messages.HideChatJoinRequestRequest(
                    peer=peer,
                    user_id=user_peer,
                    approved=approved,
                )
            )
        except Exception as exc:
            _raise_translated(exc)

        return HandleJoinRequestResult(
            chat_id=chat_id,
            user_ref=user_ref,
            approved=approved,
            status="approved" if approved else "declined",
        )


__all__ = ["TelethonInviteBackend"]

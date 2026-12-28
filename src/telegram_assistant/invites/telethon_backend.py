"""Telethon adapter for :class:`telegram_assistant.invites.service.InviteBackend`."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from telegram_assistant.invites.service import (
    DeleteRevokedInvitesResult,
    HandleAllJoinRequestsResult,
    HandleJoinRequestResult,
    InviteImporterInfo,
    InviteLinkInfo,
    InviteLinkRevokeResult,
    InvitePreview,
    JoinByInviteResult,
    JoinRequestInfo,
)
from telegram_assistant.members.service import coerce_user_ref
from telegram_assistant.telegram_client.entities import resolve_chat_input_entity
from telegram_assistant.telegram_client.errors import (
    classify_account_safety_error,
    translate_rpc_error,
)

_INVITE_HASH_ERROR_NAMES = frozenset(
    {
        "InviteHashExpiredError",
        "InviteHashInvalidError",
        "InviteHashEmptyError",
    }
)
_INVITE_HASH_ERROR_MARKERS = (
    "INVITE_HASH_EXPIRED",
    "INVITE_HASH_INVALID",
    "INVITE_HASH_EMPTY",
)


def _is_invite_hash_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in _INVITE_HASH_ERROR_NAMES:
        return True
    upper = str(exc).upper()
    return any(marker in upper for marker in _INVITE_HASH_ERROR_MARKERS)


def _raise_translated(exc: Exception) -> None:
    safety = classify_account_safety_error(exc)
    if safety is not None:
        raise safety from exc
    translated = translate_rpc_error(exc)
    if translated is not exc:
        raise translated from exc
    if _is_invite_hash_error(exc):
        raise ValueError(f"invite link is invalid or expired: {exc}") from exc
    raise exc


def _coerce_ref(ref: str | int) -> str | int:
    return ref if isinstance(ref, int) else coerce_user_ref(ref)


def _marked_peer_id(chat: Any) -> int | None:
    """Return Telegram's marked peer id (``-100<id>`` for channels, ``-<id>`` for basic chats)."""
    if chat is None:
        return None
    from telethon import utils
    from telethon.tl import types

    try:
        return int(utils.get_peer_id(chat))
    except (TypeError, ValueError):
        pass
    raw_id = getattr(chat, "id", None)
    if raw_id is None:
        return None
    cid = int(raw_id)
    if cid < 0:
        return cid
    cls_name = type(chat).__name__
    if (
        cls_name in {"Channel", "ChannelForbidden"}
        or getattr(chat, "megagroup", False)
        or getattr(chat, "broadcast", False)
    ):
        return int(utils.get_peer_id(types.PeerChannel(cid)))
    if cls_name in {"Chat", "ChatForbidden"}:
        return int(utils.get_peer_id(types.PeerChat(cid)))
    return cid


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
            peer = await resolve_chat_input_entity(self._client, chat_id)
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
        admin_ref: str | int | None = None,
        all_admins: bool = False,
    ) -> list[InviteLinkInfo]:
        if limit <= 0:
            raise ValueError("limit must be a positive integer")
        if admin_ref is not None and all_admins:
            raise ValueError("admin_ref and all_admins are mutually exclusive")

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            admin_inputs = await self._resolve_admin_inputs(
                peer=peer,
                admin_ref=admin_ref,
                all_admins=all_admins,
            )
            if not admin_inputs:
                return []

            collected: list[InviteLinkInfo] = []
            seen_links: set[str] = set()
            for admin_input in admin_inputs:
                if len(collected) >= limit:
                    break
                await self._paginate_admin_invites(
                    peer=peer,
                    admin_input=admin_input,
                    revoked=revoked,
                    limit=limit,
                    collected=collected,
                    seen_links=seen_links,
                )
        except Exception as exc:
            _raise_translated(exc)
        return collected

    async def _resolve_admin_inputs(
        self,
        *,
        peer: Any,
        admin_ref: str | int | None,
        all_admins: bool,
    ) -> list[Any]:
        from telethon.tl import functions, types

        if all_admins:
            admins_res = await self._client(
                functions.messages.GetAdminsWithInvitesRequest(peer=peer)
            )
            admins_list = list(getattr(admins_res, "admins", None) or [])
            if not admins_list:
                return []
            users_by_id = {
                int(u.id): u
                for u in (getattr(admins_res, "users", None) or [])
                if getattr(u, "id", None) is not None
            }
            resolved: list[Any] = []
            for entry in admins_list:
                aid = getattr(entry, "admin_id", None)
                if aid is None:
                    continue
                aid_int = int(aid)
                user_obj = users_by_id.get(aid_int)
                access_hash = (
                    getattr(user_obj, "access_hash", None)
                    if user_obj is not None
                    else None
                )
                if access_hash is not None:
                    resolved.append(
                        types.InputUser(user_id=aid_int, access_hash=int(access_hash))
                    )
                else:
                    resolved.append(
                        await self._client.get_input_entity(_coerce_ref(aid_int))
                    )
            return resolved

        if admin_ref is not None:
            return [await self._client.get_input_entity(_coerce_ref(admin_ref))]

        return [types.InputUserSelf()]

    async def _paginate_admin_invites(
        self,
        *,
        peer: Any,
        admin_input: Any,
        revoked: bool,
        limit: int,
        collected: list[InviteLinkInfo],
        seen_links: set[str],
    ) -> None:
        from telethon.tl import functions

        offset_date: datetime | None = None
        offset_link: str | None = None
        while len(collected) < limit:
            batch_limit = min(100, limit - len(collected))
            req_kwargs: dict[str, Any] = {
                "peer": peer,
                "admin_id": admin_input,
                "limit": batch_limit,
                "revoked": revoked,
            }
            if offset_date is not None:
                req_kwargs["offset_date"] = offset_date
            if offset_link is not None:
                req_kwargs["offset_link"] = offset_link

            result = await self._client(
                functions.messages.GetExportedChatInvitesRequest(**req_kwargs)
            )
            raw_invites = list(getattr(result, "invites", None) or [])
            if not raw_invites:
                break

            added = 0
            for raw_inv in raw_invites:
                info = _to_invite_info(raw_inv)
                if info.link and info.link in seen_links:
                    continue
                if info.link:
                    seen_links.add(info.link)
                collected.append(info)
                added += 1
                if len(collected) >= limit:
                    break

            if len(raw_invites) < batch_limit or added == 0:
                break

            last_inv = raw_invites[-1]
            next_date = getattr(last_inv, "date", None)
            next_link = getattr(last_inv, "link", None)
            if (next_date is None and not next_link) or (
                next_date,
                next_link,
            ) == (offset_date, offset_link):
                break
            offset_date = next_date
            offset_link = next_link

    async def get_primary_invite_link(
        self,
        *,
        chat_id: int,
    ) -> InviteLinkInfo:
        from telethon.tl import functions

        links = await self.list_invite_links(
            chat_id=chat_id,
            revoked=False,
            limit=100,
        )
        for inv in links:
            if inv.permanent and not inv.revoked and inv.link:
                return inv

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            kind = type(peer).__name__
            full_res: Any = None
            if kind == "InputPeerChannel":
                full_res = await self._client(
                    functions.channels.GetFullChannelRequest(channel=peer)
                )
            elif kind == "InputPeerChat":
                full_res = await self._client(
                    functions.messages.GetFullChatRequest(chat_id=peer.chat_id)
                )
        except Exception as exc:
            _raise_translated(exc)

        full_chat = getattr(full_res, "full_chat", None)
        exported = getattr(full_chat, "exported_invite", None)
        if exported is not None and getattr(exported, "link", None):
            info = _to_invite_info(exported)
            if info.link and not info.revoked:
                return info

        raise ValueError(f"no active primary invite link found for chat {chat_id}")

    async def edit_invite_link(
        self,
        *,
        chat_id: int,
        link: str,
        title: str | None = None,
        expire_date: datetime | int | None = None,
        usage_limit: int | None = None,
        request_needed: bool | None = None,
    ) -> InviteLinkInfo:
        from telethon.tl import functions

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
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
            peer = await resolve_chat_input_entity(self._client, chat_id)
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

    async def delete_revoked_invite_links(
        self,
        *,
        chat_id: int,
        admin_ref: str | int | None = None,
    ) -> DeleteRevokedInvitesResult:
        from telethon.tl import functions, types

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            admin_id = (
                types.InputUserSelf()
                if admin_ref is None
                else await self._client.get_input_entity(_coerce_ref(admin_ref))
            )
            result = await self._client(
                functions.messages.DeleteRevokedExportedChatInvitesRequest(
                    peer=peer,
                    admin_id=admin_id,
                )
            )
        except Exception as exc:
            _raise_translated(exc)

        return DeleteRevokedInvitesResult(
            chat_id=chat_id,
            admin_ref=admin_ref,
            deleted=bool(result) if result is not None else True,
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
                chat_id=_marked_peer_id(chat),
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
                chat_id=_marked_peer_id(chat),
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
                chat_id = _marked_peer_id(chat)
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
                chat_id=_marked_peer_id(chat),
                title=getattr(chat, "title", None),
            )

        chats = list(getattr(result, "chats", None) or [])
        chat = chats[0] if chats else None
        return JoinByInviteResult(
            status="joined",
            already_member=False,
            chat_id=_marked_peer_id(chat),
            title=getattr(chat, "title", None),
        )

    async def _fetch_invite_importers(
        self,
        *,
        chat_id: int,
        requested: bool,
        link: str | None = None,
        limit: int = 50,
    ) -> list[Any]:
        from telethon.tl import functions, types

        if limit <= 0:
            raise ValueError("limit must be a positive integer")

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            collected: list[Any] = []
            seen_users: set[int] = set()
            offset_date: datetime | None = None
            offset_user: Any = types.InputUserEmpty()

            while len(collected) < limit:
                batch_limit = min(100, limit - len(collected))
                result = await self._client(
                    functions.messages.GetChatInviteImportersRequest(
                        peer=peer,
                        offset_date=offset_date,
                        offset_user=offset_user,
                        limit=batch_limit,
                        requested=requested,
                        link=link,
                    )
                )
                importers = list(getattr(result, "importers", None) or [])
                if not importers:
                    break

                users_by_id = {
                    int(u.id): u
                    for u in (getattr(result, "users", None) or [])
                    if getattr(u, "id", None) is not None
                }
                added = 0
                for imp in importers:
                    uid = int(getattr(imp, "user_id", 0))
                    if uid in seen_users:
                        continue
                    seen_users.add(uid)
                    user = users_by_id.get(uid)
                    common_kwargs: dict[str, Any] = {
                        "user_id": uid,
                        "username": getattr(user, "username", None) if user else None,
                        "first_name": getattr(user, "first_name", None) if user else None,
                        "last_name": getattr(user, "last_name", None) if user else None,
                        "date": getattr(imp, "date", None),
                        "about": getattr(imp, "about", None),
                        "via_chatlist": bool(getattr(imp, "via_chatlist", False)),
                    }
                    if requested:
                        collected.append(JoinRequestInfo(**common_kwargs))
                    else:
                        raw_approved_by = getattr(imp, "approved_by", None)
                        collected.append(
                            InviteImporterInfo(
                                **common_kwargs,
                                requested=bool(getattr(imp, "requested", False)),
                                approved_by=(
                                    int(raw_approved_by)
                                    if raw_approved_by is not None
                                    else None
                                ),
                            )
                        )
                    added += 1
                    if len(collected) >= limit:
                        break

                if len(importers) < batch_limit or added == 0:
                    break

                last_imp = importers[-1]
                last_uid = int(getattr(last_imp, "user_id", 0))
                next_date = getattr(last_imp, "date", None)
                if next_date is None and last_uid <= 0:
                    break
                last_user = users_by_id.get(last_uid)
                access_hash = (
                    getattr(last_user, "access_hash", None)
                    if last_user is not None
                    else None
                )
                if access_hash is not None:
                    offset_user = types.InputUser(
                        user_id=last_uid, access_hash=int(access_hash)
                    )
                elif last_uid > 0:
                    offset_user = await self._client.get_input_entity(last_uid)
                else:
                    break
                offset_date = next_date
        except Exception as exc:
            _raise_translated(exc)

        return collected

    async def list_join_requests(
        self,
        *,
        chat_id: int,
        link: str | None = None,
        limit: int = 50,
    ) -> list[JoinRequestInfo]:
        return await self._fetch_invite_importers(
            chat_id=chat_id,
            requested=True,
            link=link,
            limit=limit,
        )

    async def list_invite_importers(
        self,
        *,
        chat_id: int,
        link: str | None = None,
        limit: int = 50,
    ) -> list[InviteImporterInfo]:
        try:
            return await self._fetch_invite_importers(
                chat_id=chat_id,
                requested=False,
                link=link,
                limit=limit,
            )
        except ValueError as exc:
            if link is None and (
                _is_invite_hash_error(exc.__cause__ or exc)
                or "invite link is invalid or expired" in str(exc)
            ):
                primary = await self.get_primary_invite_link(chat_id=chat_id)
                if primary is not None and primary.link:
                    return await self._fetch_invite_importers(
                        chat_id=chat_id,
                        requested=False,
                        link=primary.link,
                        limit=limit,
                    )
                raise ValueError(
                    "link is required to list invite importers when the chat has "
                    "no active primary invite link"
                ) from exc
            raise

    async def handle_join_request(
        self,
        *,
        chat_id: int,
        user_ref: str | int,
        approved: bool,
    ) -> HandleJoinRequestResult:
        from telethon.tl import functions

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            user_peer = await self._client.get_input_entity(_coerce_ref(user_ref))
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

    async def handle_all_join_requests(
        self,
        *,
        chat_id: int,
        approved: bool,
        link: str | None = None,
    ) -> HandleAllJoinRequestsResult:
        from telethon.tl import functions

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            await self._client(
                functions.messages.HideAllChatJoinRequestsRequest(
                    peer=peer,
                    approved=approved,
                    link=link,
                )
            )
        except Exception as exc:
            _raise_translated(exc)

        return HandleAllJoinRequestsResult(
            chat_id=chat_id,
            approved=approved,
            status="approved" if approved else "declined",
            link=link,
        )


__all__ = ["TelethonInviteBackend"]

"""Telethon adapter for :class:`telegram_assistant.contacts.service.ContactsBackend`.

Uses only ``GetContactsRequest``, ``AddContactRequest``, and
``DeleteContactsRequest`` — NEVER ``ImportContactsRequest``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from telegram_assistant.contacts.service import (
    ContactAddResult,
    ContactDeleteResult,
    ContactInfo,
)
from telegram_assistant.telegram_client.errors import translate_rpc_error


def _raise_translated(exc: Exception) -> None:
    translated = translate_rpc_error(exc)
    if translated is not exc:
        raise translated from exc
    raise exc


def _extract_input_user_id(peer: Any) -> int | None:
    uid = getattr(peer, "user_id", None)
    if uid is None:
        uid = getattr(peer, "id", None)
    return int(uid) if uid is not None else None


class TelethonContactsBackend:
    """Adapter from Telethon ``TelegramClient`` to :class:`ContactsBackend`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def list_contacts(self) -> list[ContactInfo]:
        from telethon.tl import functions

        try:
            result = await self._client(functions.contacts.GetContactsRequest(hash=0))
        except Exception as exc:
            _raise_translated(exc)

        mutual_by_id: dict[int, bool] = {}
        for entry in getattr(result, "contacts", None) or []:
            uid = getattr(entry, "user_id", None)
            if uid is not None:
                mutual_by_id[int(uid)] = bool(getattr(entry, "mutual", False))

        out: list[ContactInfo] = []
        for user in getattr(result, "users", None) or []:
            uid = getattr(user, "id", None)
            if uid is None:
                continue
            uid_int = int(uid)
            mutual = mutual_by_id.get(
                uid_int, bool(getattr(user, "mutual_contact", False))
            )
            out.append(
                ContactInfo(
                    user_id=uid_int,
                    username=getattr(user, "username", None),
                    first_name=getattr(user, "first_name", None),
                    last_name=getattr(user, "last_name", None),
                    mutual=mutual,
                )
            )
        return out

    async def add_contact(
        self,
        *,
        user_ref: str | int,
        first_name: str | None = None,
        last_name: str = "",
        add_phone_privacy_exception: bool = False,
    ) -> ContactAddResult:
        from telethon.tl import functions

        try:
            entity = await self._client.get_entity(user_ref)
            input_user = await self._client.get_input_entity(entity)
        except Exception as exc:
            _raise_translated(exc)

        kind = type(input_user).__name__
        if kind not in {"InputPeerUser", "InputUser", "InputPeerSelf", "InputUserSelf"}:
            raise ValueError(
                f"user_ref {user_ref!r} did not resolve to a Telegram user (got {kind})"
            )

        uid = int(getattr(entity, "id", None) or getattr(input_user, "user_id", 0))
        username = getattr(entity, "username", None)
        effective_first = (
            (first_name or "").strip()
            or (getattr(entity, "first_name", None) or "").strip()
            or (username or "").strip()
            or str(uid)
        )
        effective_last = (last_name or "").strip()

        try:
            result = await self._client(
                functions.contacts.AddContactRequest(
                    id=input_user,
                    first_name=effective_first,
                    last_name=effective_last,
                    phone="",
                    add_phone_privacy_exception=add_phone_privacy_exception,
                )
            )
        except Exception as exc:
            _raise_translated(exc)

        mutual = bool(getattr(entity, "mutual_contact", False))
        for user in getattr(result, "users", None) or []:
            if getattr(user, "id", None) == uid:
                mutual = bool(getattr(user, "mutual_contact", mutual))
                if username is None:
                    username = getattr(user, "username", None)
                break

        return ContactAddResult(
            user_id=uid,
            username=username,
            first_name=effective_first,
            last_name=effective_last,
            mutual=mutual,
            added=True,
        )

    async def delete_contacts(
        self,
        *,
        user_refs: Sequence[str | int],
    ) -> ContactDeleteResult:
        from telethon.tl import functions

        input_users: list[Any] = []
        deleted_ids: list[int] = []
        try:
            for ref in user_refs:
                peer = await self._client.get_input_entity(ref)
                kind = type(peer).__name__
                if kind not in {
                    "InputPeerUser",
                    "InputUser",
                    "InputPeerSelf",
                    "InputUserSelf",
                }:
                    raise ValueError(
                        f"user_ref {ref!r} did not resolve to a Telegram user (got {kind})"
                    )
                input_users.append(peer)
                uid = _extract_input_user_id(peer)
                if uid is not None:
                    deleted_ids.append(uid)

            await self._client(
                functions.contacts.DeleteContactsRequest(id=input_users)
            )
        except Exception as exc:
            _raise_translated(exc)

        return ContactDeleteResult(
            deleted_user_ids=deleted_ids,
            requested_count=len(user_refs),
            deleted_count=len(deleted_ids),
        )


__all__ = ["TelethonContactsBackend"]

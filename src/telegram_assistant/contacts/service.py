"""Safe Telegram contact management for pool accounts.

Intentionally restricts contact additions to existing Telegram users resolved by
``@username`` or numeric ``user_id`` via ``contacts.AddContactRequest`` — bulk
phone-number scraping via ``contacts.ImportContactsRequest`` is explicitly
forbidden to prevent account bans and privacy abuse.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel

#: Rejects phone-number-shaped inputs (e.g. ``+79991234567`` or ``+1 555-0100``).
_PHONE_LIKE_RE = re.compile(r"^\+[\d\s().-]+$")
#: Rejects phone-formatted inputs without leading ``+`` (e.g. ``8 (999) 123-45-67``).
_NON_PLUS_PHONE_RE = re.compile(r"^(?=.*[\s().-])[\d\s().-]+$")

#: Valid Telegram username (5..32 chars, letters/digits/underscores, optional leading @).
_USERNAME_RE = re.compile(r"^@?[A-Za-z][A-Za-z0-9_]{3,31}$")


def normalize_contact_user_ref(user_ref: str | int) -> str | int:
    """Validate and normalize a user reference to a positive ``int`` or ``@username``.

    Phone numbers are explicitly rejected: contacts must only be added for
    existing Telegram users by ``@username`` or numeric ``user_id``.
    """
    if isinstance(user_ref, bool):
        raise ValueError("user_ref must be a @username or positive integer user_id")
    if isinstance(user_ref, int):
        if user_ref <= 0:
            raise ValueError("user_ref must be a positive integer user_id")
        return user_ref

    raw = str(user_ref).strip()
    if not raw:
        raise ValueError("user_ref must not be empty")
    if _PHONE_LIKE_RE.match(raw) or _NON_PLUS_PHONE_RE.match(raw):
        raise ValueError(
            "phone numbers are not allowed for contacts operations; "
            "use @username or numeric user_id (bulk phone import is forbidden)"
        )
    if raw.isdigit():
        if raw.startswith("0"):
            raise ValueError(
                "phone numbers are not allowed for contacts operations; "
                "use @username or numeric user_id (bulk phone import is forbidden)"
            )
        uid = int(raw)
        if uid <= 0:
            raise ValueError("user_ref must be a positive integer user_id")
        return uid
    if raw.startswith("-") and raw[1:].isdigit():
        raise ValueError("user_ref must be a positive integer user_id, not a negative chat id")
    if _USERNAME_RE.match(raw):
        return raw if raw.startswith("@") else f"@{raw}"
    raise ValueError(
        f"invalid user_ref {user_ref!r}; expected @username or positive numeric user_id"
    )


def _dry_run_envelope(
    *,
    command: str,
    would: str,
    resolved: dict[str, Any],
    planned_actions: list[str],
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "status": "dry_run",
        "dry_run": True,
        "command": command,
        "would": would,
        "resolved": resolved,
        "planned_actions": planned_actions,
        "warnings": list(warnings or []),
    }


class ContactInfo(BaseModel):
    """Safe contact summary (intentionally omits raw phone numbers)."""

    user_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    mutual: bool = False

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ContactAddResult(BaseModel):
    """Outcome of :func:`add_contact`."""

    user_id: int
    username: str | None = None
    first_name: str
    last_name: str = ""
    mutual: bool = False
    added: bool = True

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ContactDeleteResult(BaseModel):
    """Outcome of :func:`delete_contacts`."""

    deleted_user_ids: list[int]
    requested_count: int
    deleted_count: int

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ContactsBackend(Protocol):
    """Telethon-facing surface for safe contact management."""

    async def list_contacts(self) -> list[ContactInfo]: ...

    async def add_contact(
        self,
        *,
        user_ref: str | int,
        first_name: str | None = None,
        last_name: str = "",
        add_phone_privacy_exception: bool = False,
    ) -> ContactAddResult: ...

    async def delete_contacts(
        self,
        *,
        user_refs: Sequence[str | int],
    ) -> ContactDeleteResult: ...


async def list_contacts(
    *,
    backend: ContactsBackend,
) -> list[ContactInfo]:
    """Return the account's safe contact list (no phone numbers)."""
    return await backend.list_contacts()


async def add_contact(
    user_ref: str | int,
    *,
    backend: ContactsBackend,
    first_name: str | None = None,
    last_name: str = "",
    add_phone_privacy_exception: bool = False,
    dry_run: bool = False,
) -> ContactAddResult | dict[str, Any]:
    """Add an existing Telegram user by ``@username`` or ``user_id`` as a contact."""
    normalized = normalize_contact_user_ref(user_ref)
    cleaned_first = first_name.strip() if first_name is not None else None
    if cleaned_first == "":
        cleaned_first = None
    cleaned_last = (last_name or "").strip()

    if dry_run:
        return _dry_run_envelope(
            command="contacts.add",
            would="Add existing Telegram user to contacts via AddContactRequest",
            resolved={
                "user_ref": normalized,
                "first_name": cleaned_first,
                "last_name": cleaned_last,
                "add_phone_privacy_exception": add_phone_privacy_exception,
            },
            planned_actions=[
                "resolve existing Telegram user and call contacts.AddContactRequest"
            ],
        )

    return await backend.add_contact(
        user_ref=normalized,
        first_name=cleaned_first,
        last_name=cleaned_last,
        add_phone_privacy_exception=add_phone_privacy_exception,
    )


async def delete_contacts(
    user_refs: Sequence[str | int],
    *,
    backend: ContactsBackend,
    dry_run: bool = False,
) -> ContactDeleteResult | dict[str, Any]:
    """Remove one or more contacts by ``@username`` or ``user_id``."""
    if not user_refs:
        raise ValueError("delete_contacts requires at least one user_ref")

    normalized: list[str | int] = []
    seen: set[str] = set()
    for ref in user_refs:
        norm = normalize_contact_user_ref(ref)
        key = str(norm).lower()
        if key not in seen:
            seen.add(key)
            normalized.append(norm)

    if dry_run:
        return _dry_run_envelope(
            command="contacts.delete",
            would=f"Delete {len(normalized)} contact(s) via DeleteContactsRequest",
            resolved={
                "user_refs": normalized,
                "count": len(normalized),
            },
            planned_actions=[
                f"delete {len(normalized)} contact(s) via contacts.DeleteContactsRequest"
            ],
        )

    return await backend.delete_contacts(user_refs=normalized)


__all__ = [
    "ContactAddResult",
    "ContactDeleteResult",
    "ContactInfo",
    "ContactsBackend",
    "add_contact",
    "delete_contacts",
    "list_contacts",
    "normalize_contact_user_ref",
]

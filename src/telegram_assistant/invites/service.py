"""Invite link lifecycle, safe join-by-link, and join-request management.

Follows the codebase's pure-service + Protocol-backend architecture:

* :class:`InviteBackend` isolates Telethon RPC calls so domain orchestration and
  tests stay completely offline.
* Every chat-scoped operation checks :class:`Authorizer` (READ for listing,
  WRITE for creating/editing/revoking/handling join requests) before touching
  Telegram.
* Mutating operations accept ``dry_run=True`` and return the shared dry-run
  envelope documented in ``docs/dry-run-contract.md`` without invoking Telegram.
* :func:`join_by_invite_link` handles ``ChatInviteAlready`` /
  ``UserAlreadyParticipantError`` idempotently as ``already_member`` so pool
  accounts can safely enter groups via invite links instead of force-adding.
"""

from __future__ import annotations

import inspect
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlparse

from pydantic import BaseModel

from telegram_assistant.access.service import AccessLevel, Authorizer
from telegram_assistant.entities.service import EntityResolver
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.observability.logging import get_logger
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    PeerFloodAccountError,
    raise_if_quarantined,
)

logger = get_logger(__name__)

_UNSET: Any = object()

#: Matches raw invite hashes (Telegram hashes are URL-safe base64/alphanumeric).
_RAW_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")

#: Known Telegram hosts that serve invite links.
_INVITE_HOSTS = frozenset({"t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog"})


def parse_invite_hash(link_or_hash: str) -> str:
    """Extract the bare invite hash from a Telegram invite link or raw hash.

    Supported forms:
    * ``https://t.me/+HASH`` / ``t.me/+HASH`` / ``telegram.me/+HASH``
    * ``https://t.me/joinchat/HASH`` / ``t.me/joinchat/HASH``
    * ``tg://join?invite=HASH``
    * ``+HASH`` or bare ``HASH``
    """
    raw = (link_or_hash or "").strip()
    if not raw:
        raise ValueError("invite link or hash must not be empty")

    # tg://join?invite=HASH
    if raw.lower().startswith("tg://"):
        parsed = urlparse(raw)
        if parsed.netloc.lower() == "join":
            invite_vals = parse_qs(parsed.query).get("invite", [])
            if invite_vals and _RAW_HASH_RE.match(invite_vals[0].strip()):
                return invite_vals[0].strip()
        raise ValueError(f"invalid tg:// invite link: {link_or_hash!r}")

    # URL with or without scheme: https://t.me/+HASH, t.me/joinchat/HASH, etc.
    candidate = raw
    if not re.match(r"^https?://", candidate, flags=re.IGNORECASE):
        lower = candidate.lower()
        if any(lower.startswith(f"{host}/") for host in _INVITE_HOSTS):
            candidate = f"https://{candidate}"

    if re.match(r"^https?://", candidate, flags=re.IGNORECASE):
        parsed = urlparse(candidate)
        host = parsed.netloc.lower()
        if host not in _INVITE_HOSTS:
            raise ValueError(f"unsupported invite link host: {parsed.netloc!r}")
        path = parsed.path.strip("/")
        if path.startswith("+"):
            invite_hash = path[1:]
        elif path.lower().startswith("joinchat/"):
            invite_hash = path.split("/", 1)[1].strip("/")
        else:
            raise ValueError(
                f"URL is not a Telegram invite link (expected /+HASH or /joinchat/HASH): {link_or_hash!r}"
            )
        if not _RAW_HASH_RE.match(invite_hash):
            raise ValueError(f"invalid invite hash in link: {link_or_hash!r}")
        return invite_hash

    # Raw "+HASH" or "HASH"
    bare = raw[1:] if raw.startswith("+") else raw
    if not _RAW_HASH_RE.match(bare):
        raise ValueError(f"invalid invite hash: {link_or_hash!r}")
    return bare


def _dry_run_envelope(
    *,
    command: str,
    would: str,
    resolved: dict[str, Any],
    planned_actions: list[str],
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Build the shared ``--dry-run`` payload (``docs/dry-run-contract.md``)."""
    return {
        "status": "dry_run",
        "dry_run": True,
        "command": command,
        "would": would,
        "resolved": resolved,
        "planned_actions": planned_actions,
        "warnings": list(warnings or []),
    }


async def _resolve_chat_id(
    chat_ref: int | str,
    resolver: EntityResolver | None,
) -> int:
    """Turn a numeric id or string entity reference into a numeric ``chat_id``."""
    if isinstance(chat_ref, bool):
        raise ValueError("chat_ref must be an integer chat_id or non-empty string")
    if isinstance(chat_ref, int):
        return chat_ref
    text = str(chat_ref).strip()
    if not text:
        raise ValueError("chat_ref must not be empty")
    if text.lstrip("-").isdigit():
        return int(text)
    if resolver is None:
        raise ValueError(
            f"cannot resolve non-numeric chat_ref {chat_ref!r} without an EntityResolver"
        )
    resolved = await resolver.resolve(text)
    return resolved.chat_id


def _normalize_user_ref(user_ref: str | int, *, param_name: str = "user_ref") -> str | int:
    """Validate and normalize a username or positive integer user ID."""
    if isinstance(user_ref, bool):
        raise ValueError(f"{param_name} must be a username or positive user_id")
    if isinstance(user_ref, int):
        if user_ref <= 0:
            raise ValueError(f"{param_name} must be a positive integer")
        return user_ref
    text = str(user_ref).strip()
    if not text:
        raise ValueError(f"{param_name} must not be empty")
    if text.lstrip("-").isdigit():
        uid = int(text)
        if uid <= 0:
            raise ValueError(f"{param_name} must be a positive integer")
        return uid
    return text


class InviteLinkInfo(BaseModel):
    """Metadata for an exported Telegram chat invite link."""

    link: str
    title: str | None = None
    admin_id: int | None = None
    date: datetime | None = None
    expire_date: datetime | None = None
    usage_limit: int | None = None
    usage: int = 0
    requested: int = 0
    revoked: bool = False
    permanent: bool = False
    request_needed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class InviteLinkRevokeResult(BaseModel):
    """Outcome of revoking (and optionally deleting) an invite link."""

    chat_id: int
    link: str
    revoked: bool = True
    deleted: bool = False
    invite: InviteLinkInfo | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class InvitePreview(BaseModel):
    """Read-only preview returned by :func:`check_invite_link`."""

    invite_hash: str
    title: str | None = None
    about: str | None = None
    participants_count: int | None = None
    already_member: bool = False
    request_needed: bool = False
    chat_id: int | None = None
    channel: bool = False
    broadcast: bool = False
    megagroup: bool = False

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class JoinByInviteResult(BaseModel):
    """Outcome of :func:`join_by_invite_link`."""

    status: Literal["joined", "already_member", "join_request_sent"]
    already_member: bool = False
    request_needed: bool = False
    chat_id: int | None = None
    title: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class JoinRequestInfo(BaseModel):
    """One pending join request surfaced by :func:`list_join_requests`."""

    user_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    date: datetime | None = None
    about: str | None = None
    via_chatlist: bool = False

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class InviteImporterInfo(JoinRequestInfo):
    """One user who joined via an invite link surfaced by :func:`list_invite_importers`."""

    requested: bool = False
    approved_by: int | None = None


class HandleJoinRequestResult(BaseModel):
    """Outcome of approving or declining a pending join request."""

    chat_id: int
    user_ref: str | int
    approved: bool
    status: Literal["approved", "declined"]

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class DeleteRevokedInvitesResult(BaseModel):
    """Outcome of deleting all revoked invite links for an admin."""

    chat_id: int
    admin_ref: str | int | None = None
    deleted: bool = True

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class HandleAllJoinRequestsResult(BaseModel):
    """Outcome of approving or declining all pending join requests."""

    chat_id: int
    approved: bool
    status: Literal["approved", "declined"]
    link: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class InviteBackend(Protocol):
    """Telethon-facing surface for invite-link and join-request operations."""

    async def create_invite_link(
        self,
        *,
        chat_id: int,
        title: str | None = None,
        expire_date: datetime | None = None,
        usage_limit: int | None = None,
        request_needed: bool = False,
        revoke_permanent: bool = False,
    ) -> InviteLinkInfo: ...

    async def list_invite_links(
        self,
        *,
        chat_id: int,
        revoked: bool = False,
        limit: int = 50,
        admin_ref: str | int | None = None,
        all_admins: bool = False,
    ) -> list[InviteLinkInfo]: ...

    async def get_primary_invite_link(
        self,
        *,
        chat_id: int,
    ) -> InviteLinkInfo: ...

    async def edit_invite_link(
        self,
        *,
        chat_id: int,
        link: str,
        title: str | None = None,
        expire_date: datetime | int | None = None,
        usage_limit: int | None = None,
        request_needed: bool | None = None,
    ) -> InviteLinkInfo: ...

    async def revoke_invite_link(
        self,
        *,
        chat_id: int,
        link: str,
        delete: bool = False,
    ) -> InviteLinkRevokeResult: ...

    async def delete_revoked_invite_links(
        self,
        *,
        chat_id: int,
        admin_ref: str | int | None = None,
    ) -> DeleteRevokedInvitesResult: ...

    async def check_invite_link(
        self,
        *,
        invite_hash: str,
    ) -> InvitePreview: ...

    async def join_by_invite_link(
        self,
        *,
        invite_hash: str,
    ) -> JoinByInviteResult: ...

    async def list_join_requests(
        self,
        *,
        chat_id: int,
        link: str | None = None,
        limit: int = 50,
    ) -> list[JoinRequestInfo]: ...

    async def list_invite_importers(
        self,
        *,
        chat_id: int,
        link: str | None = None,
        limit: int = 50,
    ) -> list[InviteImporterInfo]: ...

    async def handle_join_request(
        self,
        *,
        chat_id: int,
        user_ref: str | int,
        approved: bool,
    ) -> HandleJoinRequestResult: ...

    async def handle_all_join_requests(
        self,
        *,
        chat_id: int,
        approved: bool,
        link: str | None = None,
    ) -> HandleAllJoinRequestsResult: ...


async def create_invite_link(
    chat_ref: int | str,
    *,
    backend: InviteBackend,
    title: str | None = None,
    expire_seconds: int | None = None,
    usage_limit: int | None = None,
    request_needed: bool = False,
    revoke_permanent: bool = False,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> InviteLinkInfo | dict[str, Any]:
    """Create a new invite link for ``chat_ref`` (WRITE-gated)."""
    if expire_seconds is not None and expire_seconds <= 0:
        raise ValueError("expire_seconds must be a positive integer")
    if usage_limit is not None and usage_limit <= 0:
        raise ValueError("usage_limit must be a positive integer")

    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        warnings: list[str] = []
        if request_needed and usage_limit is not None:
            warnings.append(
                "Telegram does not allow combining request_needed=True with usage_limit"
            )
        if revoke_permanent:
            warnings.append(
                "revoke_permanent=True will revoke the existing primary invite link"
            )
        planned = [f"export new invite link for chat {chat_id}"]
        if revoke_permanent:
            planned.append(f"revoke previous permanent invite link for chat {chat_id}")
        return _dry_run_envelope(
            command="invites.create",
            would=f"Create invite link for chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "title": title,
                "expire_seconds": expire_seconds,
                "usage_limit": usage_limit,
                "request_needed": request_needed,
                "revoke_permanent": revoke_permanent,
            },
            planned_actions=planned,
            warnings=warnings,
        )

    expire_date = (
        datetime.now(UTC) + timedelta(seconds=expire_seconds)
        if expire_seconds is not None
        else None
    )
    return await backend.create_invite_link(
        chat_id=chat_id,
        title=title,
        expire_date=expire_date,
        usage_limit=usage_limit,
        request_needed=request_needed,
        revoke_permanent=revoke_permanent,
    )


async def list_invite_links(
    chat_ref: int | str,
    *,
    backend: InviteBackend,
    revoked: bool = False,
    limit: int = 50,
    admin_ref: str | int | None = None,
    all_admins: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> list[InviteLinkInfo]:
    """List exported invite links for ``chat_ref`` (READ-gated)."""
    if limit <= 0:
        raise ValueError("limit must be a positive integer")
    normalized_admin = (
        _normalize_user_ref(admin_ref, param_name="admin_ref")
        if admin_ref is not None
        else None
    )
    if normalized_admin is not None and all_admins:
        raise ValueError("admin_ref and all_admins are mutually exclusive")

    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)

    if normalized_admin is None and not all_admins:
        return await backend.list_invite_links(
            chat_id=chat_id,
            revoked=revoked,
            limit=limit,
        )

    params = inspect.signature(backend.list_invite_links).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if not accepts_varkw:
        if normalized_admin is not None and "admin_ref" not in params:
            raise NotImplementedError("backend does not support admin_ref filtering")
        if all_admins and "all_admins" not in params:
            raise NotImplementedError("backend does not support all_admins listing")

    kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "revoked": revoked,
        "limit": limit,
    }
    if accepts_varkw or "admin_ref" in params:
        kwargs["admin_ref"] = normalized_admin
    if accepts_varkw or "all_admins" in params:
        kwargs["all_admins"] = all_admins
    return await backend.list_invite_links(**kwargs)


async def get_primary_invite_link(
    chat_ref: int | str,
    *,
    backend: InviteBackend,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> InviteLinkInfo:
    """Return the active permanent/primary invite link for ``chat_ref`` (READ-gated)."""
    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)

    get_primary_fn = getattr(backend, "get_primary_invite_link", None)
    if get_primary_fn is not None:
        primary = await get_primary_fn(chat_id=chat_id)
        if primary is None or not getattr(primary, "link", "") or getattr(primary, "revoked", False):
            raise ValueError(f"no active primary invite link found for chat {chat_id}")
        return primary

    links = await backend.list_invite_links(chat_id=chat_id, revoked=False, limit=100)
    for inv in links:
        if inv.permanent and not inv.revoked and inv.link:
            return inv
    raise ValueError(f"no active primary invite link found for chat {chat_id}")


async def edit_invite_link(
    chat_ref: int | str,
    link: str,
    *,
    backend: InviteBackend,
    title: str | None = _UNSET,
    expire_seconds: int | None = _UNSET,
    usage_limit: int | None = _UNSET,
    request_needed: bool | None = _UNSET,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> InviteLinkInfo | dict[str, Any]:
    """Edit metadata on an existing invite link (WRITE-gated)."""
    cleaned_link = (link or "").strip()
    if not cleaned_link:
        raise ValueError("link must not be empty")

    if all(
        val is _UNSET
        for val in (title, expire_seconds, usage_limit, request_needed)
    ):
        raise ValueError(
            "edit_invite_link requires at least one of title, expire_seconds, "
            "usage_limit, or request_needed"
        )

    if expire_seconds is not _UNSET and expire_seconds is not None and expire_seconds <= 0:
        raise ValueError("expire_seconds must be a positive integer")
    if usage_limit is not _UNSET and usage_limit is not None and usage_limit <= 0:
        raise ValueError("usage_limit must be a positive integer")
    if request_needed is not _UNSET and request_needed is None:
        raise ValueError("request_needed cannot be null; pass true or false")

    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    changes: dict[str, Any] = {}
    if title is not _UNSET:
        changes["title"] = title
    if expire_seconds is not _UNSET:
        changes["expire_seconds"] = expire_seconds
    if usage_limit is not _UNSET:
        changes["usage_limit"] = usage_limit
    if request_needed is not _UNSET:
        changes["request_needed"] = request_needed

    if dry_run:
        return _dry_run_envelope(
            command="invites.edit",
            would=f"Edit invite link in chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "changes": changes,
            },
            planned_actions=[
                f"update invite link fields ({', '.join(sorted(changes))}) in chat {chat_id}"
            ],
        )

    expire_date: datetime | int | None
    if expire_seconds is _UNSET:
        expire_date = None
    elif expire_seconds is None:
        expire_date = 0
    else:
        expire_date = datetime.now(UTC) + timedelta(seconds=expire_seconds)

    if usage_limit is _UNSET:
        effective_usage_limit: int | None = None
    elif usage_limit is None:
        effective_usage_limit = 0
    else:
        effective_usage_limit = usage_limit

    if title is _UNSET:
        effective_title: str | None = None
    elif title is None:
        effective_title = ""
    else:
        effective_title = title

    return await backend.edit_invite_link(
        chat_id=chat_id,
        link=cleaned_link,
        title=effective_title,
        expire_date=expire_date,
        usage_limit=effective_usage_limit,
        request_needed=None if request_needed is _UNSET else request_needed,
    )


async def revoke_invite_link(
    chat_ref: int | str,
    link: str,
    *,
    backend: InviteBackend,
    delete: bool = False,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> InviteLinkRevokeResult | dict[str, Any]:
    """Revoke (and optionally delete) an exported invite link (WRITE-gated)."""
    cleaned_link = (link or "").strip()
    if not cleaned_link:
        raise ValueError("link must not be empty")

    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        actions = [f"revoke invite link in chat {chat_id}"]
        if delete:
            actions.append(f"delete revoked invite link record in chat {chat_id}")
        return _dry_run_envelope(
            command="invites.revoke",
            would=f"Revoke{' and delete' if delete else ''} invite link in chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "delete": delete,
            },
            planned_actions=actions,
        )

    return await backend.revoke_invite_link(
        chat_id=chat_id,
        link=cleaned_link,
        delete=delete,
    )


async def delete_revoked_invite_links(
    chat_ref: int | str,
    *,
    backend: InviteBackend,
    admin_ref: str | int | None = None,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> DeleteRevokedInvitesResult | dict[str, Any]:
    """Delete all revoked invite links for an admin in ``chat_ref`` (WRITE-gated)."""
    normalized_admin = (
        _normalize_user_ref(admin_ref, param_name="admin_ref")
        if admin_ref is not None
        else None
    )

    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        scope_desc = (
            "for specified admin" if normalized_admin is not None else "for current account"
        )
        return _dry_run_envelope(
            command="invites.delete_revoked",
            would=f"Delete all revoked invite links in chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "admin_ref": normalized_admin,
            },
            planned_actions=[
                f"delete all revoked invite links in chat {chat_id} {scope_desc}"
            ],
        )

    delete_fn = getattr(backend, "delete_revoked_invite_links", None)
    if delete_fn is None:
        raise NotImplementedError("backend does not support delete_revoked_invite_links")

    return await delete_fn(chat_id=chat_id, admin_ref=normalized_admin)


async def check_invite_link(
    link_or_hash: str,
    *,
    backend: InviteBackend,
) -> InvitePreview:
    """Read-only preview of an invite link or hash."""
    invite_hash = parse_invite_hash(link_or_hash)
    return await backend.check_invite_link(invite_hash=invite_hash)


def _alert_type_for_safety_error(exc: AccountSafetyError) -> AlertType:
    if isinstance(exc, PeerFloodAccountError):
        return AlertType.ACCOUNT_PEER_FLOOD
    if isinstance(exc, AccountFrozenError):
        return AlertType.ACCOUNT_FROZEN
    if isinstance(exc, AccountBannedError):
        return AlertType.ACCOUNT_BANNED
    return AlertType.ACCOUNT_FROZEN


async def _record_safety_incident(
    exc: AccountSafetyError,
    *,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    operation: str = "invites",
) -> None:
    """Record account quarantine in ``rate_gate`` and emit alert to ``alert_sink``."""
    acct = exc.account_id or account_id or "default"
    if rate_gate is not None:
        record_fn = getattr(rate_gate, "record_quarantine", None)
        if record_fn is not None:
            until_ts = (
                time.time() + float(exc.quarantine_seconds)
                if exc.quarantine_seconds is not None
                else None
            )
            try:
                record_fn(acct, exc.code, until_ts)
            except Exception:
                logger.warning(
                    "failed to record quarantine",
                    account_id=acct,
                    reason=exc.code,
                )
    if alert_sink is not None:
        emit_fn = getattr(alert_sink, "emit", None)
        if emit_fn is not None:
            event = AlertEvent(
                type=_alert_type_for_safety_error(exc),
                message=f"Account safety incident ({exc.code}) on account={acct}: {exc}",
                severity="error",
                context={
                    "account_id": acct,
                    "code": exc.code,
                    "quarantine_seconds": exc.quarantine_seconds,
                    "operation": operation,
                },
            )
            try:
                await emit_fn(event)
            except Exception:
                logger.warning(
                    "failed to emit safety alert",
                    account_id=acct,
                    code=exc.code,
                )


async def join_by_invite_link(
    link_or_hash: str,
    *,
    backend: InviteBackend,
    dry_run: bool = False,
    pacer: Any | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> JoinByInviteResult | dict[str, Any]:
    """Safely join a chat via invite link or hash.

    Handles ``ChatInviteAlready`` / ``UserAlreadyParticipantError`` idempotently
    as ``status="already_member"`` without raising an error.
    """
    invite_hash = parse_invite_hash(link_or_hash)
    if dry_run:
        return _dry_run_envelope(
            command="invites.join",
            would="Join Telegram chat using invite link",
            resolved={
                "link_valid": True,
                "hash_length": len(invite_hash),
            },
            planned_actions=["join target chat via parsed invite hash"],
        )
    if rate_gate is not None:
        raise_if_quarantined(rate_gate, account_id)

    async def _do() -> JoinByInviteResult:
        return await backend.join_by_invite_link(invite_hash=invite_hash)

    try:
        if pacer is not None:
            return await pacer.run(f"invites_join:{account_id or 'default'}", _do)
        return await _do()
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            operation="join_by_invite_link",
        )
        raise


async def list_join_requests(
    chat_ref: int | str,
    *,
    backend: InviteBackend,
    link: str | None = None,
    limit: int = 50,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> list[JoinRequestInfo]:
    """List pending join requests for ``chat_ref`` (READ-gated)."""
    if limit <= 0:
        raise ValueError("limit must be a positive integer")
    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)
    cleaned_link = link.strip() if link is not None and link.strip() else None
    return await backend.list_join_requests(
        chat_id=chat_id,
        link=cleaned_link,
        limit=limit,
    )


async def list_invite_importers(
    chat_ref: int | str,
    *,
    backend: InviteBackend,
    link: str | None = None,
    limit: int = 50,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> list[InviteImporterInfo]:
    """List users who already joined ``chat_ref`` via invite links (READ-gated)."""
    if limit <= 0:
        raise ValueError("limit must be a positive integer")
    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)
    cleaned_link = link.strip() if link is not None and link.strip() else None
    importers_fn = getattr(backend, "list_invite_importers", None)
    if importers_fn is None:
        raise NotImplementedError("backend does not support list_invite_importers")
    return await importers_fn(
        chat_id=chat_id,
        link=cleaned_link,
        limit=limit,
    )


async def handle_join_request(
    chat_ref: int | str,
    user_ref: str | int,
    *,
    backend: InviteBackend,
    approved: bool,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> HandleJoinRequestResult | dict[str, Any]:
    """Approve or decline a pending join request for ``user_ref`` (WRITE-gated)."""
    normalized_user = _normalize_user_ref(user_ref, param_name="user_ref")

    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    action = "approve" if approved else "decline"
    if dry_run:
        return _dry_run_envelope(
            command="invites.handle_join_request",
            would=f"{action.capitalize()} join request in chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "user_ref": normalized_user,
                "approved": approved,
            },
            planned_actions=[f"{action} pending join request in chat {chat_id}"],
        )

    return await backend.handle_join_request(
        chat_id=chat_id,
        user_ref=normalized_user,
        approved=approved,
    )


async def handle_all_join_requests(
    chat_ref: int | str,
    *,
    backend: InviteBackend,
    approved: bool,
    link: str | None = None,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> HandleAllJoinRequestsResult | dict[str, Any]:
    """Approve or decline all pending join requests for ``chat_ref`` (WRITE-gated)."""
    cleaned_link = link.strip() if link is not None and link.strip() else None
    chat_id = await _resolve_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    action = "approve" if approved else "decline"
    if dry_run:
        return _dry_run_envelope(
            command="invites.handle_all_join_requests",
            would=f"{action.capitalize()} all pending join requests in chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "approved": approved,
                "has_link_filter": cleaned_link is not None,
            },
            planned_actions=[
                f"{action} all pending join requests in chat {chat_id}"
                + (" matching specified invite link" if cleaned_link is not None else "")
            ],
        )

    handle_all_fn = getattr(backend, "handle_all_join_requests", None)
    if handle_all_fn is None:
        raise NotImplementedError("backend does not support handle_all_join_requests")

    return await handle_all_fn(
        chat_id=chat_id,
        approved=approved,
        link=cleaned_link,
    )


__all__ = [
    "DeleteRevokedInvitesResult",
    "HandleAllJoinRequestsResult",
    "HandleJoinRequestResult",
    "InviteBackend",
    "InviteImporterInfo",
    "InviteLinkInfo",
    "InviteLinkRevokeResult",
    "InvitePreview",
    "JoinByInviteResult",
    "JoinRequestInfo",
    "check_invite_link",
    "create_invite_link",
    "delete_revoked_invite_links",
    "edit_invite_link",
    "get_primary_invite_link",
    "handle_all_join_requests",
    "handle_join_request",
    "join_by_invite_link",
    "list_invite_importers",
    "list_invite_links",
    "list_join_requests",
    "parse_invite_hash",
    "revoke_invite_link",
]

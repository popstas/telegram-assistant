"""Bulk membership-add domain shared by HTTP, CLI, and worker.

The :func:`bulk_add_members` function is the single source of truth for the
"add many users to an existing Telegram supergroup" workflow. It accepts a
list of user references (``@username``, phone string, or numeric Telegram
user id), optionally promotes them to admin per item, and runs the work
through the worker queue so ``FLOOD_WAIT`` is handled gracefully and progress
is persisted per item.

Idempotency keys (per the plan's Technical Details):

* Per item: ``MEMBER_BULK_ADD:chat=<chat_id>:user=<user>`` scoped by the
  parent operation_id via :func:`idempotency.bulk_item_key`.
* Parent: bulk parent key based on the caller-supplied ``operation_id`` (a
  fresh UUID when not supplied).

Per-item statuses returned in the aggregated response:

* ``added``         — user was added by this run (and promoted when role=admin)
* ``existed``       — replay of a previously-completed item under the same
  operation_id
* ``already_member``— Telegram reports the user is already in the chat
* ``failed``        — terminal failure (network, generic error, etc.)
* ``privacy``       — user can't be added due to their privacy settings; the
  batch keeps running when ``continue_on_error`` is true
* ``needs_review``  — undefined-outcome timeout from the underlying call
* ``skipped``       — stop_on_failure short-circuited the loop before this
  item was attempted

Privacy failures and "already member" outcomes are persisted as **completed**
items (with an inner ``status`` field in the saved result payload) because
they aren't terminal failures — Telegram reported a definitive outcome that
won't change on retry. Generic exceptions become ``failed`` items.
"""

from __future__ import annotations

import inspect
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from telegram_assistant.access.service import AccessLevel, Authorizer
from telegram_assistant.config.models import TelegramConfig
from telegram_assistant.messages.pacing import (
    PacedFloodWaitError,
    Pacer,
    SleepFn,
    sleep_step,
)
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.persistence import idempotency
from telegram_assistant.persistence.models import (
    OperationItemRecord,
    OperationRecord,
    OperationStatus,
)
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    BudgetExceededError,
    InviteOnlyViolationError,
    PeerFloodAccountError,
)
from telegram_assistant.worker.queue import BulkItemSpec, FloodWaitError, WorkerQueue

logger = logging.getLogger(__name__)

VALID_ROLES = frozenset({"member", "admin"})
VALID_REMOVE_MODES = frozenset({"ban_unban", "ban"})


class _SafetyAbortSignal(BaseException):
    """Internal control-flow signal to abort ``WorkerQueue.run_bulk`` immediately.

    Inherits from ``BaseException`` (not ``Exception``) so ``WorkerQueue._run_item``
    cannot swallow an account-level safety incident (``PEER_FLOOD``, frozen,
    banned) as an ordinary per-item failure and keep spamming remaining users.
    """

    def __init__(self, error: AccountSafetyError, item_key: str) -> None:
        super().__init__(str(error))
        self.error = error
        self.item_key = item_key


class _BudgetAbortSignal(BaseException):
    """Internal control-flow signal to abort ``WorkerQueue.run_bulk`` on budget exhaustion."""

    def __init__(self, error: BudgetExceededError, item_key: str) -> None:
        super().__init__(str(error))
        self.error = error
        self.item_key = item_key


def _alert_type_for_safety_error(exc: AccountSafetyError) -> AlertType:
    if isinstance(exc, PeerFloodAccountError):
        return AlertType.ACCOUNT_PEER_FLOOD
    if isinstance(exc, AccountFrozenError):
        return AlertType.ACCOUNT_FROZEN
    if isinstance(exc, AccountBannedError):
        return AlertType.ACCOUNT_BANNED
    return AlertType.ACCOUNT_FROZEN


def _check_account_quarantine(
    rate_gate: Any | None,
    account_id: str | None,
) -> None:
    """Fail fast when ``account_id`` currently has an active quarantine."""
    if rate_gate is None:
        return
    get_fn = getattr(rate_gate, "get_quarantine", None)
    if not callable(get_fn):
        return
    acct = account_id or "default"
    record = get_fn(acct)
    if not record:
        return
    until_ts = record.get("until_ts")
    remaining: int | None = None
    if until_ts is not None:
        remaining = max(0, int(round(float(until_ts) - time.time())))
    reason = record.get("reason") or "account_safety_error"
    raise AccountSafetyError(
        f"Account {acct!r} is quarantined ({reason})",
        code="account_quarantined",
        account_id=acct,
        quarantine_seconds=remaining,
    )


async def _record_safety_incident(
    exc: AccountSafetyError,
    *,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    chat_id: int | None = None,
    operation_id: str | None = None,
    operation: str = "members",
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
                    "failed to record quarantine for account=%s reason=%s",
                    acct,
                    exc.code,
                    exc_info=True,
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
                    "chat_id": chat_id,
                    "operation_id": operation_id,
                    "operation": operation,
                },
            )
            try:
                await emit_fn(event)
            except Exception:
                logger.warning(
                    "failed to emit safety alert for account=%s code=%s",
                    acct,
                    exc.code,
                    exc_info=True,
                )


async def _call_promote_admin(
    backend: Any,
    *,
    chat_id: int,
    user: str,
    add_admins: bool = False,
    rank: str = "admin",
    change_info: bool | None = None,
    post_messages: bool | None = None,
    edit_messages: bool | None = None,
    delete_messages: bool | None = None,
    ban_users: bool | None = None,
    invite_users: bool | None = None,
    pin_messages: bool | None = None,
    manage_topics: bool | None = None,
    manage_call: bool | None = None,
    anonymous: bool | None = None,
    other: bool | None = None,
    post_stories: bool | None = None,
    edit_stories: bool | None = None,
    delete_stories: bool | None = None,
    manage_direct_messages: bool | None = None,
    manage_ranks: bool | None = None,
    manage_linked_peers: bool | None = None,
    manage_welcome_messages: bool | None = None,
) -> None:
    """Invoke ``backend.promote_admin``, passing optional kwargs only if supported.

    Keeps legacy test fakes whose ``promote_admin(self, *, chat_id, user)``
    predates granular rights / ``add_admins`` / ``rank`` working without
    modification.
    """
    params = inspect.signature(backend.promote_admin).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {"chat_id": chat_id, "user": user}
    if accepts_varkw or "add_admins" in params:
        kwargs["add_admins"] = add_admins
    if accepts_varkw or "rank" in params:
        kwargs["rank"] = rank
    optional_rights = {
        "change_info": change_info,
        "post_messages": post_messages,
        "edit_messages": edit_messages,
        "delete_messages": delete_messages,
        "ban_users": ban_users,
        "invite_users": invite_users,
        "pin_messages": pin_messages,
        "manage_topics": manage_topics,
        "manage_call": manage_call,
        "anonymous": anonymous,
        "other": other,
        "post_stories": post_stories,
        "edit_stories": edit_stories,
        "delete_stories": delete_stories,
        "manage_direct_messages": manage_direct_messages,
        "manage_ranks": manage_ranks,
        "manage_linked_peers": manage_linked_peers,
        "manage_welcome_messages": manage_welcome_messages,
    }
    for key, val in optional_rights.items():
        if val is not None and (accepts_varkw or key in params):
            kwargs[key] = bool(val)
    await backend.promote_admin(**kwargs)


async def _call_restrict_member(
    backend: Any,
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
    """Invoke ``backend.restrict_member``, forwarding newer flags only if supported."""
    params = inspect.signature(backend.restrict_member).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    eff_send_photos = bool(send_media) if send_photos is None else bool(send_photos)
    eff_send_videos = bool(send_media) if send_videos is None else bool(send_videos)
    eff_send_roundvideos = (
        bool(send_media) if send_roundvideos is None else bool(send_roundvideos)
    )
    eff_send_audios = bool(send_media) if send_audios is None else bool(send_audios)
    eff_send_voices = bool(send_media) if send_voices is None else bool(send_voices)
    eff_send_docs = bool(send_media) if send_docs is None else bool(send_docs)
    eff_send_plain = bool(send_messages) if send_plain is None else bool(send_plain)
    kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "user": user,
        "until_date": until_date,
        "send_messages": send_messages,
        "send_media": send_media,
        "send_stickers": send_stickers,
        "send_gifs": send_gifs,
        "send_games": send_games,
        "send_inline": send_inline,
        "embed_links": embed_links,
        "send_polls": send_polls,
    }
    modern_flags = {
        "change_info": change_info,
        "invite_users": invite_users,
        "pin_messages": pin_messages,
        "manage_topics": manage_topics,
        "send_photos": eff_send_photos,
        "send_videos": eff_send_videos,
        "send_roundvideos": eff_send_roundvideos,
        "send_audios": eff_send_audios,
        "send_voices": eff_send_voices,
        "send_docs": eff_send_docs,
        "send_plain": eff_send_plain,
        "edit_rank": edit_rank,
        "send_reactions": send_reactions,
        "manage_linked_peers": manage_linked_peers,
    }
    for key, val in modern_flags.items():
        if accepts_varkw or key in params:
            kwargs[key] = bool(val)
    await backend.restrict_member(**kwargs)


def _pacer_max_inline_wait(pacer: Pacer | None) -> float | None:
    if pacer is None:
        return None
    val = getattr(pacer, "max_inline_wait_seconds", None)
    if val is None:
        val = getattr(pacer, "_max_inline_wait", None)
    return None if val is None else float(val)


async def _run_paced(
    pacer: Pacer | None,
    key: str,
    op: Callable[[], Awaitable[Any]],
    *,
    consume_budget: bool = True,
    enforce_inline_wait: bool = True,
) -> Any:
    """Run ``op`` through ``pacer`` when present, supporting legacy fakes."""
    if pacer is None:
        return await op()
    if consume_budget and enforce_inline_wait:
        return await pacer.run(key, op)
    params = inspect.signature(pacer.run).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {}
    if not consume_budget and (accepts_varkw or "consume_budget" in params):
        kwargs["consume_budget"] = False
    if not enforce_inline_wait and (accepts_varkw or "enforce_inline_wait" in params):
        kwargs["enforce_inline_wait"] = False
    return await pacer.run(key, op, **kwargs)


def _mark_aborted_item_needs_review(
    store: OperationStore,
    operation_id: str,
    item_key: str,
    reason: str,
) -> None:
    """Transition the aborted pending item (if present) to ``needs_review``."""
    for item in store.list_items(operation_id):
        if item.idempotency_key == item_key and item.status is OperationStatus.PENDING:
            store.mark_item_needs_review(item.id, reason)
            break


class MemberAddError(RuntimeError):
    """Base class for non-FLOOD_WAIT member-add failures surfaced by backends."""


class MemberPrivacyError(MemberAddError):
    """User cannot be added because of their privacy settings.

    Distinguished from a generic failure so the batch can keep running and
    the per-item status reflects the actual Telegram cause.
    """


class MemberAlreadyPresentError(MemberAddError):
    """Telegram reports the user is already in the chat — treated as success."""


class MemberNotPresentError(MemberAddError):
    """Telegram reports the user is not in the chat — treated as success on remove."""


class BasicGroupUnsupportedError(ValueError):
    """Raised when a supergroup/channel-only operation is called on a basic group."""


class BulkMemberAddFailed(RuntimeError):
    """A previous bulk-add attempt with this ``operation_id`` already failed."""


class BulkMemberAddPending(RuntimeError):
    """A concurrent bulk-add attempt with this ``operation_id`` is in flight."""


class BulkMemberAddNeedsReview(RuntimeError):
    """A previous bulk-add attempt ended in ``needs_review``; operator must
    reset via ``operations retry`` to resume.
    """


# ---------------------------------------------------------------------------
# User reference normalization
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NormalizedMember:
    """Canonical form of a Telegram user reference.

    ``kind`` is one of ``username`` | ``phone`` | ``user_id``. ``raw`` is the
    user-supplied input so re-runs with the same CSV stay stable even if
    formatting differs only in case.
    """

    raw: str
    kind: str
    value: str


_PHONE_RE = re.compile(r"^\+?\d{7,15}$")
_USER_ID_RE = re.compile(r"^-?\d+$")


def normalize_user_ref(raw: str) -> NormalizedMember:
    """Classify a free-text user reference into one of three accepted kinds.

    Accepted forms:

    * ``@username`` or bare ``username``
    * ``+15551234567`` or any digit string of 7–15 digits (treated as phone)
    * Numeric user id (positive integer, possibly with a leading ``-``)

    Telegram usernames are case-insensitive, so the ``value`` for ``username``
    kind is lowercased: ``@PlanFix_Bot`` and ``@planfix_bot`` collapse to the
    same canonical key. The original input is kept in ``raw``.
    """
    if raw is None:
        raise ValueError("user reference must not be None")
    text = str(raw).strip()
    if not text:
        raise ValueError("user reference must not be empty")
    if text.startswith("@"):
        bare = text[1:].strip()
        if not bare:
            raise ValueError(f"invalid username reference: {raw!r}")
        return NormalizedMember(raw=text, kind="username", value=f"@{bare.lower()}")
    if text.startswith("+") and _PHONE_RE.match(text):
        return NormalizedMember(raw=text, kind="phone", value=text)
    if _USER_ID_RE.match(text):
        return NormalizedMember(raw=text, kind="user_id", value=text)
    return NormalizedMember(raw=text, kind="username", value=f"@{text.lower()}")


def coerce_user_ref(user: str) -> str | int:
    """Return an int for a bare numeric Telegram user id, else the string as-is.

    Telethon's ``get_input_entity`` treats a digit *string* as a phone number,
    so a user id like ``"1234556"`` must be passed as ``int`` to resolve by id.
    ``@handles``, bare usernames, ``t.me`` links and ``+phone`` numbers (which
    keep their ``+``) pass through unchanged.
    """
    text = str(user).strip()
    if _USER_ID_RE.fullmatch(text):
        return int(text)
    return user


_TME_PHONE_RE = re.compile(r"t(?:elegram)?\.me/\+?([0-9][0-9\s\-()]*)\s*$", re.IGNORECASE)


def normalize_phone(raw: str) -> str:
    """Normalise a "dirty" phone reference to canonical ``+<digits>`` form.

    Accepts the many shapes the same number arrives in — ``+79222222222``,
    ``79222222222``, ``89222222222``, ``+7-922-222-22-22``, and ``t.me`` links
    like ``https://t.me/+79222222222`` or ``https://t.me/79222222222`` — and
    collapses them all to ``+79222222222``.

    Rules: pull the number out of a ``t.me`` link if present, keep only digits,
    rewrite a leading ``8`` on an 11-digit number to ``7`` (RU/KZ trunk prefix),
    and require 10–15 digits. A string that yields too few/many digits raises
    ``ValueError`` — it is malformed input, not a Telegram lookup miss.
    """
    if raw is None:
        raise ValueError("phone must not be None")
    text = str(raw).strip()
    if not text:
        raise ValueError("phone must not be empty")
    link = _TME_PHONE_RE.search(text)
    if link:
        text = link.group(1)
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if not 10 <= len(digits) <= 15:
        raise ValueError(f"invalid phone reference: {raw!r}")
    return f"+{digits}"


def looks_like_phone(value: str) -> bool:
    """Return ``True`` when ``value`` is a phone-style reference.

    Matches ``t.me`` phone links (``https://t.me/79222222222``,
    ``https://t.me/+79222222222``) and bare phone numbers (``+79222222222``,
    ``79222222222``, ``89222222222`` and the dirty/formatted variants), so
    ``@handles`` and plain usernames return ``False``.

    A bare digit string (no ``+`` prefix, no ``t.me`` link) is only treated as
    a phone when it carries a country code — 11+ digits. This keeps RU/KZ
    numbers detected while preventing 10-digit numeric Telegram user ids from
    being misread as phones, which would otherwise drop or rewrite the member.
    """
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    try:
        canonical = normalize_phone(text)
    except ValueError:
        return False
    if _TME_PHONE_RE.search(text) or text.startswith("+"):
        return True
    # Bare digits: require a country code (11+ digits) to count as a phone,
    # so 10-digit numeric user ids are left for normal member resolution.
    return len(canonical) - 1 >= 11


# ---------------------------------------------------------------------------
# Domain DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BulkMemberItem:
    """One row inside a bulk member-add request.

    ``role`` is ``"member"`` (default) or ``"admin"``. Anything else raises
    ``ValueError`` during construction.
    """

    user: str
    role: str = "member"
    add_admins: bool = False
    rank: str = "admin"

    def __post_init__(self) -> None:
        if self.role not in VALID_ROLES:
            raise ValueError(
                f"invalid role {self.role!r}; expected one of {sorted(VALID_ROLES)}"
            )

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"user": self.user, "role": self.role}
        if self.add_admins:
            payload["add_admins"] = True
        if self.rank != "admin":
            payload["rank"] = self.rank
        return payload


@dataclass(frozen=True)
class BulkMemberAddRequest:
    """Input to :func:`bulk_add_members`."""

    telegram_chat_id: int
    items: Sequence[BulkMemberItem]
    continue_on_error: bool = True
    operation_id: str | None = None
    invite_link: str | None = None
    invite_link_fallback: bool = False

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "telegram_chat_id": self.telegram_chat_id,
            "items": [it.to_payload() for it in self.items],
            "continue_on_error": self.continue_on_error,
            "operation_id": self.operation_id,
        }
        if self.invite_link is not None:
            payload["invite_link"] = self.invite_link
        if self.invite_link_fallback:
            payload["invite_link_fallback"] = True
        return payload


@dataclass(frozen=True)
class BulkMemberItemResult:
    """One row in the aggregated response."""

    status: str
    user: str
    role: str
    normalized_user: str | None = None
    user_kind: str | None = None
    promoted: bool = False
    error: str | None = None
    invite_link: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "user": self.user,
            "role": self.role,
            "normalized_user": self.normalized_user,
            "user_kind": self.user_kind,
            "promoted": self.promoted,
            "error": self.error,
        }
        if self.invite_link is not None:
            out["invite_link"] = self.invite_link
        return out


@dataclass(frozen=True)
class BulkMemberAddResult:
    """Aggregated outcome of :func:`bulk_add_members`."""

    operation_id: str
    telegram_chat_id: int
    added: int
    existed: int
    already_member: int
    privacy: int
    failed: int
    needs_review: int
    skipped: int
    items: list[BulkMemberItemResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "telegram_chat_id": self.telegram_chat_id,
            "added": self.added,
            "existed": self.existed,
            "already_member": self.already_member,
            "privacy": self.privacy,
            "failed": self.failed,
            "needs_review": self.needs_review,
            "skipped": self.skipped,
            "items": [it.to_dict() for it in self.items],
        }


# ---------------------------------------------------------------------------
# Backend protocol
# ---------------------------------------------------------------------------


class MemberAddBackend(Protocol):
    """Telethon-facing operations needed to add members to a supergroup.

    Tests inject a fake; production wires this to a Telethon adapter.

    ``add_member`` must raise :class:`MemberPrivacyError` when the user blocks
    invites via privacy settings and :class:`MemberAlreadyPresentError` when
    the user is already in the chat. Any other ``Exception`` is treated as a
    terminal failure for that item.
    """

    async def add_member(self, *, chat_id: int, user: str) -> None:
        ...

    async def promote_admin(self, *, chat_id: int, user: str) -> None:
        ...


# ---------------------------------------------------------------------------
# Bulk add
# ---------------------------------------------------------------------------


def _bulk_parent_key(operation_id: str | None) -> tuple[str, str]:
    if operation_id is not None and str(operation_id).strip():
        oid = str(operation_id).strip()
    else:
        oid = uuid.uuid4().hex
    return f"{idempotency.MEMBER_BULK_ADD}:id={oid}", oid


def _inner_status_from_payload(payload: dict[str, Any] | None) -> str:
    if not payload:
        return "added"
    return str(payload.get("status") or "added")


def _item_status_from_record(
    record: OperationItemRecord | None,
    *,
    was_existing: bool,
) -> str:
    if record is None:
        return "skipped"
    if record.status is OperationStatus.COMPLETED:
        inner = _inner_status_from_payload(record.result_payload)
        if inner == "privacy":
            # Privacy is sticky across replays — always report it as such.
            return "privacy"
        if inner == "already_member":
            return "existed" if was_existing else "already_member"
        return "existed" if was_existing else "added"
    if record.status is OperationStatus.FAILED:
        return "failed"
    if record.status is OperationStatus.NEEDS_REVIEW:
        return "needs_review"
    return "skipped"


def _build_item_result(
    *,
    item_input: BulkMemberItem,
    normalized: NormalizedMember,
    record: OperationItemRecord | None,
    was_existing: bool,
) -> BulkMemberItemResult:
    status = _item_status_from_record(record, was_existing=was_existing)
    if record is None:
        return BulkMemberItemResult(
            status=status,
            user=item_input.user,
            role=item_input.role,
            normalized_user=normalized.value,
            user_kind=normalized.kind,
        )
    if record.status is OperationStatus.COMPLETED:
        payload = record.result_payload or {}
        return BulkMemberItemResult(
            status=status,
            user=item_input.user,
            role=item_input.role,
            normalized_user=normalized.value,
            user_kind=normalized.kind,
            promoted=bool(payload.get("promoted", False)),
            error=payload.get("error_reason"),
            invite_link=payload.get("invite_link"),
        )
    return BulkMemberItemResult(
        status=status,
        user=item_input.user,
        role=item_input.role,
        normalized_user=normalized.value,
        user_kind=normalized.kind,
        error=record.error,
    )


async def bulk_add_members(
    *,
    backend: MemberAddBackend,
    store: OperationStore,
    queue: WorkerQueue,
    request: BulkMemberAddRequest,
    authorizer: Authorizer | None = None,
    config: TelegramConfig | None = None,
    plugins: PluginRegistry | None = None,
    invite_only: bool | None = None,
    pacer: Pacer | None = None,
    step_delay_seconds: float = 0.0,
    jitter_ratio: float = 0.0,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    invite_link: str | None = None,
    invite_link_provider: Callable[[int], Awaitable[str]] | None = None,
    sleep: SleepFn | None = None,
) -> tuple[BulkMemberAddResult, OperationRecord]:
    """Add many members to a supergroup under one parent operation.

    Per-item idempotency key: ``MEMBER_BULK_ADD:chat=<chat_id>:user=<user>``
    scoped by the parent ``operation_id`` so the same bulk run never adds the
    same user twice and a restart resumes where it left off.

    Privacy-restricted users are recorded with status ``privacy`` and a
    captured reason (plus an optional ``invite_link`` hint when configured) —
    the batch keeps running when ``continue_on_error`` is true. Account-level
    safety errors (``PEER_FLOOD``, frozen, banned) **abort the remaining batch
    immediately**, record account quarantine when ``rate_gate`` is supplied,
    emit an alert when ``alert_sink`` is supplied, mark the operation
    ``needs_review``, and re-raise the :class:`AccountSafetyError`.
    """
    if not request.items:
        raise ValueError("bulk member add requires at least one item")
    # Adding members mutates the chat — gate the whole bulk with WRITE up front.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)
    _check_account_quarantine(rate_gate, account_id)
    # Drop blank/whitespace-only user references up front so a stray empty
    # string no longer raises in normalize_user_ref and aborts the whole batch.
    items = [it for it in request.items if it.user is not None and str(it.user).strip()]
    if not items:
        raise ValueError("bulk member add requires at least one non-blank item")
    normalized_per_item: list[NormalizedMember] = [
        normalize_user_ref(it.user) for it in items
    ]

    effective_invite_only = (
        invite_only
        if invite_only is not None
        else bool(getattr(config, "invite_only", False))
    )
    if effective_invite_only:
        allowed: set[str] = set()
        if config is not None:
            allowed |= protected_user_set(config=config, plugins=plugins)
        elif plugins is not None:
            for u in plugins.protected_accounts():
                try:
                    allowed.add(normalize_user_ref(u).value)
                except ValueError:
                    continue
        disallowed = [
            it.user
            for it, norm in zip(items, normalized_per_item, strict=True)
            if norm.value not in allowed
        ]
        if disallowed:
            raise InviteOnlyViolationError(
                "invite_only mode is enabled: refusing to programmatically add "
                f"non-reserve users ({', '.join(disallowed)}); share an invite link instead"
            )

    parent_key, _ = _bulk_parent_key(request.operation_id)
    begin = store.begin_operation(
        operation_type=idempotency.MEMBER_BULK_ADD,
        idempotency_key=parent_key,
        request_payload=request.to_payload(),
    )
    parent_op = begin.operation

    specs: list[BulkItemSpec] = []
    for it, normalized in zip(items, normalized_per_item, strict=True):
        per_key = idempotency.member_add_key(
            telegram_chat_id=request.telegram_chat_id,
            user=normalized.value,
        )
        bulk_key = idempotency.bulk_item_key(
            operation_id=parent_op.id, per_item_key=per_key
        )
        specs.append(
            BulkItemSpec(
                idempotency_key=bulk_key,
                payload={
                    "telegram_chat_id": request.telegram_chat_id,
                    "user": normalized.value,
                    "raw_user": it.user,
                    "user_kind": normalized.kind,
                    "role": it.role,
                    "add_admins": it.add_admins,
                    "rank": it.rank,
                },
            )
        )

    if not begin.created:
        if parent_op.status is OperationStatus.COMPLETED:
            return (
                _replay_bulk(
                    parent_op=parent_op,
                    specs=specs,
                    items=items,
                    normalized_per_item=normalized_per_item,
                    request=request,
                    store=store,
                ),
                parent_op,
            )
        if parent_op.status is OperationStatus.FAILED:
            raise BulkMemberAddFailed(
                parent_op.error or "previous bulk failed"
            )
        if parent_op.status is OperationStatus.NEEDS_REVIEW:
            raise BulkMemberAddNeedsReview(
                parent_op.error or "previous bulk needs review"
            )
        # PENDING → fall through and resume work below.

    pre_existing_completed = {
        it.idempotency_key
        for it in store.list_items(parent_op.id)
        if it.status is OperationStatus.COMPLETED
    }

    pacing_key = f"invite:{account_id or 'default'}"
    max_inline_wait = _pacer_max_inline_wait(pacer)
    effective_delay = float(step_delay_seconds)
    if effective_delay <= 0.0 and config is not None:
        # When an HTTP/MCP pacer with max_inline_wait_seconds is active, let
        # pacer.run() own inter-item spacing (or fail fast cleanly) instead of
        # stacking an uncapped sleep_step(invite_min_interval_seconds).
        if max_inline_wait is None:
            effective_delay = float(
                getattr(config, "invite_min_interval_seconds", 0.0) or 0.0
            )
    elif max_inline_wait is not None and effective_delay > max_inline_wait:
        raise PacedFloodWaitError(
            effective_delay,
            retry_after_seconds=effective_delay,
            scope=pacing_key,
            reason=(
                f"step_delay_seconds ({effective_delay:.0f}s) exceeds max "
                f"inline wait ({max_inline_wait:.0f}s)"
            ),
        )
    effective_jitter = float(jitter_ratio)
    if effective_jitter <= 0.0 and config is not None:
        effective_jitter = float(getattr(config, "pacing_jitter_ratio", 0.0) or 0.0)

    cached_invite_link: str | None = (
        invite_link if invite_link is not None else request.invite_link
    )
    invite_link_attempted = cached_invite_link is not None
    handled_count = 0

    async def _resolve_fallback_invite_link(chat_id: int) -> str | None:
        nonlocal cached_invite_link, invite_link_attempted
        if cached_invite_link is not None:
            return cached_invite_link
        if invite_link_attempted:
            return None
        if not request.invite_link_fallback and invite_link_provider is None:
            return None
        invite_link_attempted = True
        try:
            if invite_link_provider is not None:
                cached_invite_link = await invite_link_provider(chat_id)
            else:
                create_fn = getattr(backend, "create_invite_link", None)
                if create_fn is not None:
                    cached_invite_link = await create_fn(chat_id=chat_id)
        except AccountSafetyError:
            raise
        except Exception as link_exc:
            logger.warning(
                "failed to fetch fallback invite link for chat %s: %s",
                chat_id,
                link_exc,
            )
            cached_invite_link = None
        return cached_invite_link

    async def _handler(spec: BulkItemSpec) -> dict[str, Any]:
        nonlocal handled_count
        if handled_count > 0 and effective_delay > 0.0:
            await sleep_step(effective_delay, effective_jitter, sleep=sleep)
        handled_count += 1

        payload = spec.payload
        chat_id = int(payload["telegram_chat_id"])
        user_ref = str(payload["user"])
        role = str(payload.get("role") or "member")
        add_admins = bool(payload.get("add_admins", False))
        rank = str(payload.get("rank") or "admin")

        async def _do_add() -> None:
            await backend.add_member(chat_id=chat_id, user=user_ref)

        try:
            if pacer is not None:
                await pacer.run(pacing_key, _do_add)
            else:
                await _do_add()
            already_member = False
        except AccountSafetyError as exc:
            raise _SafetyAbortSignal(exc, spec.idempotency_key) from exc
        except BudgetExceededError as exc:
            raise _BudgetAbortSignal(exc, spec.idempotency_key) from exc
        except MemberAlreadyPresentError:
            already_member = True
        except MemberPrivacyError as exc:
            # Surface as completed with status=privacy so the queue's success
            # path persists the reason. The parent aggregator treats it as a
            # non-fatal outcome that does NOT need_review the run.
            try:
                fallback_link = await _resolve_fallback_invite_link(chat_id)
            except AccountSafetyError as safety_exc:
                raise _SafetyAbortSignal(safety_exc, spec.idempotency_key) from safety_exc
            item_payload: dict[str, Any] = {
                "status": "privacy",
                "user": user_ref,
                "raw_user": payload.get("raw_user"),
                "user_kind": payload.get("user_kind"),
                "role": role,
                "promoted": False,
                "error_reason": str(exc),
            }
            if fallback_link is not None:
                item_payload["invite_link"] = fallback_link
            return item_payload

        promoted = False
        if role == "admin":
            promote_pacing_key = f"member_mod:{account_id or 'default'}"

            async def _do_promote() -> None:
                await _call_promote_admin(
                    backend,
                    chat_id=chat_id,
                    user=user_ref,
                    add_admins=add_admins,
                    rank=rank,
                )

            try:
                await _run_paced(
                    pacer,
                    promote_pacing_key,
                    _do_promote,
                    consume_budget=False,
                )
                promoted = True
            except AccountSafetyError as exc:
                raise _SafetyAbortSignal(exc, spec.idempotency_key) from exc
            except BudgetExceededError as exc:
                raise _BudgetAbortSignal(exc, spec.idempotency_key) from exc
            except FloodWaitError:
                raise
            except Exception as exc:
                # The user IS a member at this point; only admin promotion
                # failed. Re-raise with context so the per-item failure record
                # accurately reflects that the add succeeded but the promote
                # didn't (retry will hit MemberAlreadyPresentError on the add
                # and re-attempt the promote).
                raise RuntimeError(
                    f"user added but admin promotion failed: {exc}"
                ) from exc

        return {
            "status": "already_member" if already_member else "added",
            "user": user_ref,
            "raw_user": payload.get("raw_user"),
            "user_kind": payload.get("user_kind"),
            "role": role,
            "promoted": promoted,
        }

    try:
        item_records = await queue.run_bulk(
            parent_op.id,
            specs,
            _handler,
            stop_on_failure=not request.continue_on_error,
        )
    except _SafetyAbortSignal as sig:
        safety_exc = sig.error
        _mark_aborted_item_needs_review(
            store, parent_op.id, sig.item_key, str(safety_exc)
        )
        store.mark_needs_review(
            parent_op.id,
            f"bulk_member_add aborted due to {safety_exc.code}: {safety_exc}",
        )
        await _record_safety_incident(
            safety_exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=parent_op.id,
            operation="bulk_add_members",
        )
        raise safety_exc from None
    except _BudgetAbortSignal as sig:
        budget_exc = sig.error
        _mark_aborted_item_needs_review(
            store, parent_op.id, sig.item_key, str(budget_exc)
        )
        store.mark_needs_review(
            parent_op.id,
            f"bulk_member_add aborted due to budget limit: {budget_exc}",
        )
        raise budget_exc from None

    records_by_key: dict[str, OperationItemRecord] = {
        rec.idempotency_key: rec for rec in item_records
    }
    item_results: list[BulkMemberItemResult] = []
    counts = {
        "added": 0,
        "existed": 0,
        "already_member": 0,
        "privacy": 0,
        "failed": 0,
        "needs_review": 0,
        "skipped": 0,
    }
    for spec, item_input, normalized in zip(
        specs, items, normalized_per_item, strict=True
    ):
        rec = records_by_key.get(spec.idempotency_key)
        was_existing = spec.idempotency_key in pre_existing_completed
        built = _build_item_result(
            item_input=item_input,
            normalized=normalized,
            record=rec,
            was_existing=was_existing,
        )
        item_results.append(built)
        counts[built.status] = counts.get(built.status, 0) + 1

    parent_payload = {
        "telegram_chat_id": request.telegram_chat_id,
        "counts": counts,
        "operation_id": parent_op.id,
    }
    # Parent transitions to completed unless something genuinely needs
    # operator attention. Privacy is a definitive Telegram outcome (the user
    # blocked invites) and doesn't require manual follow-up, so it does not
    # trigger needs_review on its own.
    if (
        counts["failed"] == 0
        and counts["needs_review"] == 0
        and counts["skipped"] == 0
    ):
        final_parent = store.complete_operation(parent_op.id, parent_payload)
    else:
        final_parent = store.mark_needs_review(
            parent_op.id,
            f"bulk_member_add finished with "
            f"failed={counts['failed']}, "
            f"needs_review={counts['needs_review']}, "
            f"skipped={counts['skipped']}",
        )

    aggregated = BulkMemberAddResult(
        operation_id=parent_op.id,
        telegram_chat_id=request.telegram_chat_id,
        added=counts["added"],
        existed=counts["existed"],
        already_member=counts["already_member"],
        privacy=counts["privacy"],
        failed=counts["failed"],
        needs_review=counts["needs_review"],
        skipped=counts["skipped"],
        items=item_results,
    )
    return aggregated, final_parent


def _replay_bulk(
    *,
    parent_op: OperationRecord,
    specs: Sequence[BulkItemSpec],
    items: Sequence[BulkMemberItem],
    normalized_per_item: Sequence[NormalizedMember],
    request: BulkMemberAddRequest,
    store: OperationStore,
) -> BulkMemberAddResult:
    items_by_key = {
        rec.idempotency_key: rec for rec in store.list_items(parent_op.id)
    }
    item_results: list[BulkMemberItemResult] = []
    counts = {
        "added": 0,
        "existed": 0,
        "already_member": 0,
        "privacy": 0,
        "failed": 0,
        "needs_review": 0,
        "skipped": 0,
    }
    for spec, item_input, normalized in zip(
        specs, items, normalized_per_item, strict=True
    ):
        rec = items_by_key.get(spec.idempotency_key)
        built = _build_item_result(
            item_input=item_input,
            normalized=normalized,
            record=rec,
            was_existing=True,
        )
        item_results.append(built)
        counts[built.status] = counts.get(built.status, 0) + 1
    return BulkMemberAddResult(
        operation_id=parent_op.id,
        telegram_chat_id=request.telegram_chat_id,
        added=counts["added"],
        existed=counts["existed"],
        already_member=counts["already_member"],
        privacy=counts["privacy"],
        failed=counts["failed"],
        needs_review=counts["needs_review"],
        skipped=counts["skipped"],
        items=item_results,
    )


# ---------------------------------------------------------------------------
# Bulk remove
# ---------------------------------------------------------------------------


class BulkMemberRemoveFailed(RuntimeError):
    """A previous bulk-remove attempt with this ``operation_id`` already failed."""


class BulkMemberRemovePending(RuntimeError):
    """A concurrent bulk-remove attempt with this ``operation_id`` is in flight."""


class BulkMemberRemoveNeedsReview(RuntimeError):
    """A previous bulk-remove attempt ended in ``needs_review``; operator must
    reset via ``operations retry`` to resume.
    """


@dataclass(frozen=True)
class BulkMemberRemoveItem:
    """One row inside a bulk member-remove request."""

    user: str

    def to_payload(self) -> dict[str, Any]:
        return {"user": self.user}


@dataclass(frozen=True)
class BulkMemberRemoveRequest:
    """Input to :func:`bulk_remove_members`.

    ``mode`` is ``"ban_unban"`` (default) or ``"ban"``.

    * ``ban_unban``: ban the user, then unban — Telegram removes them from the
      chat without keeping them on the chat-wide blacklist, so they can be
      re-invited later.
    * ``ban``: ban only — user is removed and stays on the blacklist until an
      admin lifts it.
    """

    telegram_chat_id: int
    items: Sequence[BulkMemberRemoveItem]
    mode: str = "ban_unban"
    continue_on_error: bool = True
    operation_id: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in VALID_REMOVE_MODES:
            raise ValueError(
                f"invalid mode {self.mode!r}; "
                f"expected one of {sorted(VALID_REMOVE_MODES)}"
            )

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "items": [it.to_payload() for it in self.items],
            "mode": self.mode,
            "continue_on_error": self.continue_on_error,
            "operation_id": self.operation_id,
        }


@dataclass(frozen=True)
class BulkMemberRemoveItemResult:
    """One row in the bulk-remove aggregated response."""

    status: str
    user: str
    normalized_user: str | None = None
    user_kind: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "user": self.user,
            "normalized_user": self.normalized_user,
            "user_kind": self.user_kind,
            "error": self.error,
        }


@dataclass(frozen=True)
class BulkMemberRemoveResult:
    """Aggregated outcome of :func:`bulk_remove_members`.

    Per-item statuses:

    * ``removed``      — user banned (and unbanned if mode=ban_unban) this run
    * ``existed``      — replay of a previously-completed item under the same
      operation_id
    * ``not_present``  — Telegram reports the user wasn't in the chat (treated
      as definitive success — the end state matches the intent)
    * ``failed``       — terminal failure
    * ``needs_review`` — undefined-outcome timeout
    * ``skipped``      — stop_on_failure short-circuited before this item ran
    """

    operation_id: str
    telegram_chat_id: int
    mode: str
    removed: int
    existed: int
    not_present: int
    failed: int
    needs_review: int
    skipped: int
    items: list[BulkMemberRemoveItemResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "telegram_chat_id": self.telegram_chat_id,
            "mode": self.mode,
            "removed": self.removed,
            "existed": self.existed,
            "not_present": self.not_present,
            "failed": self.failed,
            "needs_review": self.needs_review,
            "skipped": self.skipped,
            "items": [it.to_dict() for it in self.items],
        }


class MemberRemoveBackend(Protocol):
    """Telethon-facing operations needed to remove members from a supergroup.

    ``ban_member`` must raise :class:`MemberNotPresentError` if the user is
    not in the chat. Other exceptions are treated as terminal failures for
    the item. ``unban_member`` may raise :class:`MemberNotPresentError`
    (which the bulk loop swallows) and is only invoked when ``mode == "ban_unban"``.
    """

    async def ban_member(self, *, chat_id: int, user: str) -> None:
        ...

    async def unban_member(self, *, chat_id: int, user: str) -> None:
        ...


def _bulk_remove_parent_key(operation_id: str | None) -> tuple[str, str]:
    if operation_id is not None and str(operation_id).strip():
        oid = str(operation_id).strip()
    else:
        oid = uuid.uuid4().hex
    return f"{idempotency.MEMBER_BULK_REMOVE}:id={oid}", oid


def _remove_status_from_record(
    record: OperationItemRecord | None,
    *,
    was_existing: bool,
) -> str:
    if record is None:
        return "skipped"
    if record.status is OperationStatus.COMPLETED:
        payload = record.result_payload or {}
        inner = str(payload.get("status") or "removed")
        if inner == "not_present":
            return "existed" if was_existing else "not_present"
        return "existed" if was_existing else "removed"
    if record.status is OperationStatus.FAILED:
        return "failed"
    if record.status is OperationStatus.NEEDS_REVIEW:
        return "needs_review"
    return "skipped"


def _build_remove_item_result(
    *,
    item_input: BulkMemberRemoveItem,
    normalized: NormalizedMember,
    record: OperationItemRecord | None,
    was_existing: bool,
) -> BulkMemberRemoveItemResult:
    status = _remove_status_from_record(record, was_existing=was_existing)
    if record is None:
        return BulkMemberRemoveItemResult(
            status=status,
            user=item_input.user,
            normalized_user=normalized.value,
            user_kind=normalized.kind,
        )
    if record.status is OperationStatus.COMPLETED:
        payload = record.result_payload or {}
        return BulkMemberRemoveItemResult(
            status=status,
            user=item_input.user,
            normalized_user=normalized.value,
            user_kind=normalized.kind,
            error=payload.get("error_reason"),
        )
    return BulkMemberRemoveItemResult(
        status=status,
        user=item_input.user,
        normalized_user=normalized.value,
        user_kind=normalized.kind,
        error=record.error,
    )


async def bulk_remove_members(
    *,
    backend: MemberRemoveBackend,
    store: OperationStore,
    queue: WorkerQueue,
    request: BulkMemberRemoveRequest,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    step_delay_seconds: float = 0.0,
    jitter_ratio: float = 0.0,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    sleep: SleepFn | None = None,
) -> tuple[BulkMemberRemoveResult, OperationRecord]:
    """Remove many members from a supergroup under one parent operation.

    Per-item idempotency key: ``MEMBER_BULK_REMOVE:chat=<chat_id>:user=<user>``
    scoped by the parent ``operation_id`` so a restart resumes from the last
    incomplete item.

    Telegram emits a service message ("X was removed by Y") for each kick.
    That message is part of normal chat history and is not surfaced as an
    error here — the backend is expected to swallow it. Account-level safety
    errors (``PEER_FLOOD``, frozen, banned) abort the remaining batch
    immediately, record quarantine if ``rate_gate`` is provided, emit an alert
    if ``alert_sink`` is provided, mark the operation ``needs_review``, and
    re-raise the :class:`AccountSafetyError`.
    """
    if not request.items:
        raise ValueError("bulk member remove requires at least one item")
    # Removing members mutates the chat — gate the whole bulk with WRITE up front.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)
    _check_account_quarantine(rate_gate, account_id)
    normalized_per_item: list[NormalizedMember] = [
        normalize_user_ref(it.user) for it in request.items
    ]

    parent_key, _ = _bulk_remove_parent_key(request.operation_id)
    begin = store.begin_operation(
        operation_type=idempotency.MEMBER_BULK_REMOVE,
        idempotency_key=parent_key,
        request_payload=request.to_payload(),
    )
    parent_op = begin.operation

    specs: list[BulkItemSpec] = []
    for it, normalized in zip(request.items, normalized_per_item, strict=True):
        per_key = idempotency.member_remove_key(
            telegram_chat_id=request.telegram_chat_id,
            user=normalized.value,
        )
        bulk_key = idempotency.bulk_item_key(
            operation_id=parent_op.id, per_item_key=per_key
        )
        specs.append(
            BulkItemSpec(
                idempotency_key=bulk_key,
                payload={
                    "telegram_chat_id": request.telegram_chat_id,
                    "user": normalized.value,
                    "raw_user": it.user,
                    "user_kind": normalized.kind,
                    "mode": request.mode,
                },
            )
        )

    if not begin.created:
        if parent_op.status is OperationStatus.COMPLETED:
            return (
                _replay_bulk_remove(
                    parent_op=parent_op,
                    specs=specs,
                    normalized_per_item=normalized_per_item,
                    request=request,
                    store=store,
                ),
                parent_op,
            )
        if parent_op.status is OperationStatus.FAILED:
            raise BulkMemberRemoveFailed(
                parent_op.error or "previous bulk failed"
            )
        if parent_op.status is OperationStatus.NEEDS_REVIEW:
            raise BulkMemberRemoveNeedsReview(
                parent_op.error or "previous bulk needs review"
            )

    pre_existing_completed = {
        it.idempotency_key
        for it in store.list_items(parent_op.id)
        if it.status is OperationStatus.COMPLETED
    }

    def _load_banned_pending_unban() -> tuple[dict[str, Any], set[str]]:
        latest_payload: dict[str, Any] = {}
        try:
            latest_op = store.get_operation(parent_op.id)
            if isinstance(latest_op.result_payload, dict):
                latest_payload = dict(latest_op.result_payload)
        except Exception:
            if isinstance(parent_op.result_payload, dict):
                latest_payload = dict(parent_op.result_payload)
        pending = {
            str(k)
            for k in (latest_payload.get("banned_pending_unban") or ())
            if k
        }
        return latest_payload, pending

    _, initial_pending_unban = _load_banned_pending_unban()
    banned_pending_unban: set[str] = set(initial_pending_unban)

    def _update_banned_pending_unban(
        *, add: str | None = None, discard: str | None = None
    ) -> None:
        latest_payload, merged = _load_banned_pending_unban()
        if add is not None:
            merged.add(add)
            banned_pending_unban.add(add)
        if discard is not None:
            merged.discard(discard)
            banned_pending_unban.discard(discard)
        if not hasattr(store, "update_operation_result"):
            return
        store.update_operation_result(
            parent_op.id,
            {
                **latest_payload,
                "telegram_chat_id": request.telegram_chat_id,
                "mode": request.mode,
                "operation_id": parent_op.id,
                "banned_pending_unban": sorted(merged),
            },
        )

    unban_sleep: SleepFn | None = (
        sleep if sleep is not None else getattr(queue, "_sleep", None)
    )
    unban_pacer: Any = (
        pacer
        if pacer is not None
        else Pacer(
            rate_gate,
            min_interval_seconds=0.0,
            max_inline_wait_seconds=None,
            sleep=unban_sleep,
        )
    )

    effective_delay = float(step_delay_seconds)
    effective_jitter = float(jitter_ratio)
    pacing_key = f"member_remove:{account_id or 'default'}"
    handled_count = 0

    async def _handler(spec: BulkItemSpec) -> dict[str, Any]:
        nonlocal handled_count
        if handled_count > 0 and effective_delay > 0.0:
            await sleep_step(effective_delay, effective_jitter, sleep=sleep)
        handled_count += 1

        payload = spec.payload
        chat_id = int(payload["telegram_chat_id"])
        user_ref = str(payload["user"])
        mode = str(payload.get("mode") or "ban_unban")

        _, latest_pending_unban = _load_banned_pending_unban()
        already_banned_pending_unban = mode == "ban_unban" and (
            spec.idempotency_key in banned_pending_unban
            or spec.idempotency_key in latest_pending_unban
        )
        if not already_banned_pending_unban:
            async def _do_ban() -> None:
                await backend.ban_member(chat_id=chat_id, user=user_ref)

            try:
                if pacer is not None:
                    await pacer.run(pacing_key, _do_ban)
                else:
                    await _do_ban()
            except AccountSafetyError as exc:
                raise _SafetyAbortSignal(exc, spec.idempotency_key) from exc
            except BudgetExceededError as exc:
                raise _BudgetAbortSignal(exc, spec.idempotency_key) from exc
            except MemberNotPresentError as exc:
                return {
                    "status": "not_present",
                    "user": user_ref,
                    "raw_user": payload.get("raw_user"),
                    "user_kind": payload.get("user_kind"),
                    "mode": mode,
                    "error_reason": str(exc),
                }

            if mode == "ban_unban":
                _update_banned_pending_unban(add=spec.idempotency_key)

        if mode == "ban_unban":
            unban_pacing_key = f"member_mod:{account_id or 'default'}"

            async def _do_unban() -> None:
                await backend.unban_member(chat_id=chat_id, user=user_ref)

            try:
                await _run_paced(
                    unban_pacer,
                    unban_pacing_key,
                    _do_unban,
                    consume_budget=False,
                    enforce_inline_wait=False,
                )
            except AccountSafetyError as exc:
                raise _SafetyAbortSignal(exc, spec.idempotency_key) from exc
            except BudgetExceededError as exc:
                raise _BudgetAbortSignal(exc, spec.idempotency_key) from exc
            except FloodWaitError:
                raise
            except (MemberNotPresentError, BasicGroupUnsupportedError):
                # Ban/kick succeeded — either Telegram reports the user is gone
                # or this is a basic group where DeleteChatUserRequest already
                # removed the user without blacklisting them. Treat unban as a
                # no-op rather than a failure.
                pass
            except Exception as exc:
                # Ban already happened and is recorded in banned_pending_unban so
                # a retry skips ban_member and completes unban_member directly.
                raise RuntimeError(
                    f"user banned but unban failed (pending unban): {exc}"
                ) from exc

            _update_banned_pending_unban(discard=spec.idempotency_key)

        return {
            "status": "removed",
            "user": user_ref,
            "raw_user": payload.get("raw_user"),
            "user_kind": payload.get("user_kind"),
            "mode": mode,
        }

    try:
        item_records = await queue.run_bulk(
            parent_op.id,
            specs,
            _handler,
            stop_on_failure=not request.continue_on_error,
        )
    except _SafetyAbortSignal as sig:
        safety_exc = sig.error
        _mark_aborted_item_needs_review(
            store, parent_op.id, sig.item_key, str(safety_exc)
        )
        store.mark_needs_review(
            parent_op.id,
            f"bulk_member_remove aborted due to {safety_exc.code}: {safety_exc}",
        )
        await _record_safety_incident(
            safety_exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=parent_op.id,
            operation="bulk_remove_members",
        )
        raise safety_exc from None
    except _BudgetAbortSignal as sig:
        budget_exc = sig.error
        _mark_aborted_item_needs_review(
            store, parent_op.id, sig.item_key, str(budget_exc)
        )
        store.mark_needs_review(
            parent_op.id,
            f"bulk_member_remove aborted due to budget limit: {budget_exc}",
        )
        raise budget_exc from None

    records_by_key: dict[str, OperationItemRecord] = {
        rec.idempotency_key: rec for rec in item_records
    }
    item_results: list[BulkMemberRemoveItemResult] = []
    counts = {
        "removed": 0,
        "existed": 0,
        "not_present": 0,
        "failed": 0,
        "needs_review": 0,
        "skipped": 0,
    }
    for spec, item_input, normalized in zip(
        specs, request.items, normalized_per_item, strict=True
    ):
        rec = records_by_key.get(spec.idempotency_key)
        was_existing = spec.idempotency_key in pre_existing_completed
        built = _build_remove_item_result(
            item_input=item_input,
            normalized=normalized,
            record=rec,
            was_existing=was_existing,
        )
        item_results.append(built)
        counts[built.status] = counts.get(built.status, 0) + 1

    parent_payload = {
        "telegram_chat_id": request.telegram_chat_id,
        "mode": request.mode,
        "counts": counts,
        "operation_id": parent_op.id,
    }
    if (
        counts["failed"] == 0
        and counts["needs_review"] == 0
        and counts["skipped"] == 0
    ):
        final_parent = store.complete_operation(parent_op.id, parent_payload)
    else:
        final_parent = store.mark_needs_review(
            parent_op.id,
            f"bulk_member_remove finished with "
            f"failed={counts['failed']}, "
            f"needs_review={counts['needs_review']}, "
            f"skipped={counts['skipped']}",
        )

    aggregated = BulkMemberRemoveResult(
        operation_id=parent_op.id,
        telegram_chat_id=request.telegram_chat_id,
        mode=request.mode,
        removed=counts["removed"],
        existed=counts["existed"],
        not_present=counts["not_present"],
        failed=counts["failed"],
        needs_review=counts["needs_review"],
        skipped=counts["skipped"],
        items=item_results,
    )
    return aggregated, final_parent


def _replay_bulk_remove(
    *,
    parent_op: OperationRecord,
    specs: Sequence[BulkItemSpec],
    normalized_per_item: Sequence[NormalizedMember],
    request: BulkMemberRemoveRequest,
    store: OperationStore,
) -> BulkMemberRemoveResult:
    items_by_key = {
        rec.idempotency_key: rec for rec in store.list_items(parent_op.id)
    }
    item_results: list[BulkMemberRemoveItemResult] = []
    counts = {
        "removed": 0,
        "existed": 0,
        "not_present": 0,
        "failed": 0,
        "needs_review": 0,
        "skipped": 0,
    }
    for spec, item_input, normalized in zip(
        specs, request.items, normalized_per_item, strict=True
    ):
        rec = items_by_key.get(spec.idempotency_key)
        built = _build_remove_item_result(
            item_input=item_input,
            normalized=normalized,
            record=rec,
            was_existing=True,
        )
        item_results.append(built)
        counts[built.status] = counts.get(built.status, 0) + 1
    return BulkMemberRemoveResult(
        operation_id=parent_op.id,
        telegram_chat_id=request.telegram_chat_id,
        mode=request.mode,
        removed=counts["removed"],
        existed=counts["existed"],
        not_present=counts["not_present"],
        failed=counts["failed"],
        needs_review=counts["needs_review"],
        skipped=counts["skipped"],
        items=item_results,
    )


def protected_user_set(
    *,
    config: TelegramConfig | None = None,
    plugins: PluginRegistry | None = None,
    extra_protected: Iterable[str] | None = None,
) -> set[str]:
    """Normalized references of users considered 'technical' for the --force guard.

    Includes every configured reserve admin/member, any accounts an active
    plugin marks as protected (e.g. the Planfix plugin's ``@planfix_bot``), and
    any additional references supplied via ``extra_protected``. Each reference
    is normalized via :func:`normalize_user_ref` so the guard catches
    case/whitespace variants of the same identity.
    """
    if plugins is None:
        plugins = PluginRegistry()
    protected: set[str] = set()
    candidates: list[str] = []
    if config is not None:
        candidates.extend(config.reserve_admins)
        candidates.extend(config.reserve_members)
    candidates.extend(plugins.protected_accounts())
    if extra_protected is not None:
        candidates.extend(extra_protected)
    for u in candidates:
        try:
            protected.add(normalize_user_ref(u).value)
        except ValueError:
            continue
    return protected


# ---------------------------------------------------------------------------
# Single-member moderation operations (promote, demote, restrict, unban)
# ---------------------------------------------------------------------------


class MemberModerationBackend(Protocol):
    """Backend protocol for single-member moderation operations."""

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
        manage_topics: bool = True,
        manage_call: bool = True,
        anonymous: bool = False,
        other: bool = True,
        post_stories: bool = False,
        edit_stories: bool = False,
        delete_stories: bool = False,
        manage_direct_messages: bool = False,
        manage_ranks: bool = False,
        manage_linked_peers: bool = False,
        manage_welcome_messages: bool = False,
    ) -> None:
        ...

    async def demote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        rank: str = "",
    ) -> None:
        ...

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
        ...

    async def unban_member(self, *, chat_id: int, user: str) -> None:
        ...

    async def set_member_rank(self, *, chat_id: int, user: str, rank: str) -> None:
        ...


@dataclass(frozen=True)
class MemberModerationResult:
    """Outcome of a single-member moderation action (or its dry-run preview)."""

    telegram_chat_id: int
    user: str
    normalized_user: str
    action: str
    dry_run: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "telegram_chat_id": self.telegram_chat_id,
            "user": self.user,
            "normalized_user": self.normalized_user,
            "action": self.action,
            "dry_run": self.dry_run,
        }
        if self.details:
            payload["details"] = dict(self.details)
        return payload


MemberPromoteResult = MemberModerationResult


async def promote_member(
    *,
    backend: Any,
    chat_id: int,
    user: str,
    change_info: bool = True,
    post_messages: bool = False,
    edit_messages: bool = False,
    delete_messages: bool = True,
    ban_users: bool = True,
    invite_users: bool = True,
    pin_messages: bool = True,
    manage_topics: bool = True,
    manage_call: bool = True,
    add_admins: bool = False,
    anonymous: bool = False,
    other: bool = True,
    post_stories: bool = False,
    edit_stories: bool = False,
    delete_stories: bool = False,
    manage_direct_messages: bool = False,
    manage_ranks: bool = False,
    manage_linked_peers: bool = False,
    manage_welcome_messages: bool = False,
    rank: str = "admin",
    dry_run: bool = False,
    protected_users: Iterable[str] | None = None,
    force: bool = False,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> MemberPromoteResult:
    """Promote ``user`` to admin in ``chat_id`` with granular admin rights."""
    normalized = normalize_user_ref(user)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    if not dry_run:
        _check_account_quarantine(rate_gate, account_id)
    warnings = await _check_protected_member(
        normalized,
        action="modify admin rights for",
        protected_users=protected_users,
        force=force,
        dry_run=dry_run,
        backend=backend,
    )
    details: dict[str, Any] = {
        "change_info": bool(change_info),
        "post_messages": bool(post_messages),
        "edit_messages": bool(edit_messages),
        "delete_messages": bool(delete_messages),
        "ban_users": bool(ban_users),
        "invite_users": bool(invite_users),
        "pin_messages": bool(pin_messages),
        "manage_topics": bool(manage_topics),
        "manage_call": bool(manage_call),
        "add_admins": bool(add_admins),
        "anonymous": bool(anonymous),
        "other": bool(other),
        "post_stories": bool(post_stories),
        "edit_stories": bool(edit_stories),
        "delete_stories": bool(delete_stories),
        "manage_direct_messages": bool(manage_direct_messages),
        "manage_ranks": bool(manage_ranks),
        "manage_linked_peers": bool(manage_linked_peers),
        "manage_welcome_messages": bool(manage_welcome_messages),
        "rank": rank,
    }
    if warnings:
        details["warnings"] = warnings
    if dry_run:
        return MemberPromoteResult(
            telegram_chat_id=chat_id,
            user=user,
            normalized_user=normalized.value,
            action="would_promote",
            dry_run=True,
            details=details,
        )

    async def _do() -> None:
        await _call_promote_admin(
            backend,
            chat_id=chat_id,
            user=normalized.value,
            add_admins=bool(add_admins),
            rank=rank,
            change_info=bool(change_info),
            post_messages=bool(post_messages),
            edit_messages=bool(edit_messages),
            delete_messages=bool(delete_messages),
            ban_users=bool(ban_users),
            invite_users=bool(invite_users),
            pin_messages=bool(pin_messages),
            manage_topics=bool(manage_topics),
            manage_call=bool(manage_call),
            anonymous=bool(anonymous),
            other=bool(other),
            post_stories=bool(post_stories),
            edit_stories=bool(edit_stories),
            delete_stories=bool(delete_stories),
            manage_direct_messages=bool(manage_direct_messages),
            manage_ranks=bool(manage_ranks),
            manage_linked_peers=bool(manage_linked_peers),
            manage_welcome_messages=bool(manage_welcome_messages),
        )

    try:
        if pacer is not None:
            await pacer.run(f"member_mod:{account_id or 'default'}", _do)
        else:
            await _do()
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="promote_member",
        )
        raise

    return MemberPromoteResult(
        telegram_chat_id=chat_id,
        user=user,
        normalized_user=normalized.value,
        action="promoted",
        dry_run=False,
        details=details,
    )


class ProtectedAccountError(ValueError):
    """Raised when a moderation action targets a protected account without ``force=True``."""


class ProtectedUserNotFoundError(LookupError):
    """Raised when a user/username reference definitely does not exist on Telegram."""


_NOT_FOUND_USER_RPC_ERRORS = frozenset(
    {
        "UsernameNotOccupiedError",
        "UsernameInvalidError",
    }
)
_NOT_FOUND_USER_RPC_CODES = frozenset(
    {
        "USERNAME_NOT_OCCUPIED",
        "USERNAME_INVALID",
    }
)
_FALLBACK_USERNAME_RE = re.compile(
    r"@|(?:https?://)?(?:www\.)?(?:telegram\.(?:me|dog)|t\.me)/(@|\+|joinchat/)?",
    re.IGNORECASE,
)
_FALLBACK_TG_JOIN_RE = re.compile(r"tg://(join)\?invite=", re.IGNORECASE)
_FALLBACK_VALID_USERNAME_RE = re.compile(
    r"^[a-z](?:(?!__)\w){1,30}[a-z\d]$", re.IGNORECASE
)
# A bare handle, a ``t.me/<handle>`` link or an invite link, with nothing else.
_HANDLE_LIKE_RE = re.compile(
    r"@?(?:(?:https?://)?(?:www\.)?(?:telegram\.(?:me|dog)|t\.me)/(?:\+|joinchat/)?"
    r"|tg://join\?invite=)?[a-z0-9_-]+/?",
    re.IGNORECASE | re.ASCII,
)
_TELETHON_PHONE_STRIP_RE = re.compile(r"[+()\s-]")
_CANNOT_FIND_ENTITY_RE = re.compile(
    r'^Cannot find any entity corresponding to "([^"]+)"$'
)


def _fallback_parse_username(username: str) -> tuple[str | None, bool]:
    """Mirror ``telethon.utils.parse_username`` when Telethon is unavailable."""
    text = username.strip()
    match = _FALLBACK_USERNAME_RE.match(text) or _FALLBACK_TG_JOIN_RE.match(text)
    if match:
        text = text[match.end() :]
        if bool(match.group(1)):
            return text, True
        text = text.rstrip("/")
    if _FALLBACK_VALID_USERNAME_RE.match(text):
        return text.lower(), False
    return None, False


def _parse_telethon_phone(value: str) -> str | None:
    """Mirror ``telethon.utils.parse_phone`` with a Telethon-free fallback."""
    text = str(value).strip()
    if not text:
        return None
    try:
        from telethon.utils import parse_phone
    except ImportError:
        stripped = _TELETHON_PHONE_STRIP_RE.sub("", text)
        return stripped if stripped.isdigit() else None
    return parse_phone(text)


def _is_phone_like_ref(raw: str) -> bool:
    """Return ``True`` when ``raw`` matches Telethon's phone grammar or a ``t.me`` phone link.

    Unlike :func:`looks_like_phone` (which strips arbitrary non-digits and
    requires 10–15 digits), this only accepts phone-formatted strings composed
    of digits and ``[+()\\s-]`` (matching ``telethon.utils.parse_phone``,
    including 7–9 digit international numbers like ``+298 123456``) or explicit
    ``t.me/+<digits>`` links, so invalid usernames containing digits (such as
    ``@ops-12345678901`` or ``@12345678901``) are never misclassified as phones.
    """
    text = str(raw).strip()
    if not text:
        return False
    if _parse_telethon_phone(text) is not None:
        return True
    if _TME_PHONE_RE.search(text):
        return True
    if text.startswith("@") and text[1:].lstrip().startswith("+"):
        if _parse_telethon_phone(text[1:]) is not None:
            return True
    return False


def is_valid_telegram_username(value: str) -> bool:
    """Return ``True`` when ``value`` parses as a syntactically valid Telegram username.

    Delegates to ``telethon.utils.parse_username`` lazily so :mod:`service`
    remains importable without Telethon installed, falling back to Telethon's
    exact username parser otherwise. Invite links (``is_join_chat=True``) are
    not usernames and return ``False``.
    """
    text = str(value).strip()
    if not text:
        return False
    try:
        from telethon.utils import parse_username
    except ImportError:
        parsed, is_join_chat = _fallback_parse_username(text)
        return parsed is not None and not is_join_chat
    parsed, is_join_chat = parse_username(text)
    return parsed is not None and not is_join_chat


def is_invalid_username_ref(ref: str | NormalizedMember) -> bool:
    """Return ``True`` when ``ref`` cannot name any Telegram user.

    Only a plain handle Telegram rejects (``@ops-backup``, ``@ab``,
    ``t.me/bad-name``) or an invite link qualifies. Links with extra path or
    query parts, ``tg://`` user URLs, dotted phones and typos such as
    ``@alice,`` still point at a real person, so they return ``False`` and
    protected-member checks fail closed until the entry is fixed.

    Returns ``False`` for numeric user IDs, phone numbers matching Telethon's
    phone grammar (including 7–9 digit formatted phones like ``+298 123456`` and
    ``+7-999-000-11-22``), valid ``t.me/`` username URLs, and Telethon's
    ``me``/``self`` aliases so unresolved phones and valid/special references
    remain fail-closed.
    """
    if isinstance(ref, NormalizedMember):
        norm = ref
    else:
        raw_input = str(ref).strip()
        if raw_input.lower() in ("me", "self"):
            return False
        try:
            norm = normalize_user_ref(raw_input)
        except ValueError:
            return False
    if norm.kind != "username":
        return False
    raw = norm.raw.strip()
    if raw.lower() in ("me", "self"):
        return False
    if _is_phone_like_ref(raw):
        return False
    if is_valid_telegram_username(raw) or is_valid_telegram_username(norm.value):
        return False
    return _HANDLE_LIKE_RE.fullmatch(norm.value) is not None


def _protection_lookup_ref(normalized: NormalizedMember) -> str:
    """Return the reference string to pass to ``backend.resolve_user_id``.

    Preserves ``me``/``self`` aliases, valid ``t.me/`` username URLs, and
    formatted phone numbers (so Telethon resolves them rather than seeing a
    spurious leading ``@``), while keeping ordinary usernames in canonical
    lowercased ``@username`` form.
    """
    raw = normalized.raw.strip()
    if normalized.kind == "username":
        if raw.lower() in ("me", "self"):
            return raw.lower()
        if _is_phone_like_ref(raw):
            if raw.startswith("@") and raw[1:].lstrip().startswith("+"):
                return raw[1:].strip()
            return raw
        if not is_valid_telegram_username(normalized.value) and is_valid_telegram_username(raw):
            return raw
    return normalized.value


def is_definite_user_not_found(
    exc: BaseException,
    *,
    user: str | NormalizedMember | None = None,
) -> bool:
    """Return ``True`` only when ``exc`` indicates a username definitely does not exist.

    Also treats Telethon's ``Cannot find any entity corresponding to ...``
    ``ValueError`` as definite "not found" when the referenced username fails
    ``telethon.utils.parse_username`` (e.g. ``@ops-backup`` or ``@ab``), where
    Telethon skips the network RPC and raises locally.

    Phone lookups absent from contacts (``Cannot find any entity corresponding to``),
    local session-cache misses (``Could not find the input entity for``), and
    transient network/RPC failures (``ConnectionError``, ``TimeoutError``,
    ``OSError``, generic ``RPCError``) must return ``False`` so protected-member
    checks fail closed unless Telegram definitively reports a nonexistent/invalid
    username or the username format itself is invalid.
    """
    if isinstance(exc, ProtectedUserNotFoundError):
        return True
    if isinstance(exc, (AccountSafetyError, FloodWaitError)):
        return False

    def _matches_rpc(err: BaseException) -> bool:
        if type(err).__name__ in _NOT_FOUND_USER_RPC_ERRORS:
            return True
        rpc_msg = getattr(err, "message", None)
        if (
            isinstance(rpc_msg, str)
            and rpc_msg.strip().upper() in _NOT_FOUND_USER_RPC_CODES
        ):
            return True
        return False

    if _matches_rpc(exc):
        return True
    cause = exc.__cause__
    if cause is not None and _matches_rpc(cause):
        return True

    if isinstance(exc, ValueError):
        msg = str(exc)
        if "No user has " in msg and " as username" in msg:
            return True
        upper = msg.upper()
        if any(code in upper for code in _NOT_FOUND_USER_RPC_CODES):
            return True
        if "Cannot find any entity corresponding to " in msg:
            if user is not None and is_invalid_username_ref(user):
                return True
            match = _CANNOT_FIND_ENTITY_RE.match(msg.strip())
            if match is not None and is_invalid_username_ref(match.group(1)):
                return True
    return False


async def _resolve_uid_for_protection(
    normalized: NormalizedMember,
    backend: Any | None,
) -> int | None:
    if normalized.kind == "user_id":
        try:
            return int(normalized.value)
        except ValueError:
            return None
    if backend is None:
        return None
    resolve_fn = getattr(backend, "resolve_user_id", None)
    if not callable(resolve_fn):
        return None
    res = await resolve_fn(_protection_lookup_ref(normalized))
    return int(res) if res is not None else None


async def check_protected_member(
    user: str | NormalizedMember,
    protected_users: Iterable[str] | None,
    *,
    force: bool = False,
    action: str,
    dry_run: bool = False,
    backend: Any | None = None,
) -> list[str]:
    """Check whether ``user`` matches any protected account by string or resolved user ID."""
    if force or not protected_users:
        return []
    normalized = (
        user if isinstance(user, NormalizedMember) else normalize_user_ref(user)
    )
    protected_norm: list[NormalizedMember] = []
    protected_keys: set[str] = set()
    for entry in protected_users:
        try:
            norm_entry = normalize_user_ref(entry)
        except ValueError:
            continue
        entry_key = _protection_lookup_ref(norm_entry).lower()
        if entry_key not in protected_keys:
            protected_keys.add(entry_key)
            protected_norm.append(norm_entry)
    if not protected_keys:
        return []

    matched = _protection_lookup_ref(normalized).lower() in protected_keys
    target_unverified_reason: str | None = None
    unverified_entries: list[tuple[str, str]] = []
    if (
        not matched
        and backend is not None
        and callable(getattr(backend, "resolve_user_id", None))
    ):
        target_uid: int | None = None
        try:
            target_uid = await _resolve_uid_for_protection(normalized, backend)
            if target_uid is None:
                target_unverified_reason = "could not resolve numeric user id"
        except (AccountSafetyError, FloodWaitError):
            raise
        except Exception as exc:
            target_unverified_reason = str(exc) or type(exc).__name__

        if target_uid is not None:
            numeric_entries = [e for e in protected_norm if e.kind == "user_id"]
            resolvable_entries = [e for e in protected_norm if e.kind != "user_id"]

            for norm_entry in numeric_entries:
                try:
                    if int(norm_entry.value) == target_uid:
                        matched = True
                        break
                except ValueError:
                    continue

            if not matched:
                for norm_entry in resolvable_entries:
                    if is_invalid_username_ref(norm_entry):
                        logger.warning(
                            "protected_member_entry_not_found entry=%s reason=%s",
                            norm_entry.value,
                            "invalid Telegram username format",
                        )
                        continue
                    try:
                        uid = await _resolve_uid_for_protection(norm_entry, backend)
                    except (AccountSafetyError, FloodWaitError):
                        raise
                    except Exception as exc:
                        if (
                            norm_entry.kind == "username"
                            and is_definite_user_not_found(exc, user=norm_entry)
                        ):
                            logger.warning(
                                "protected_member_entry_not_found entry=%s reason=%s",
                                norm_entry.value,
                                str(exc) or type(exc).__name__,
                            )
                            continue
                        unverified_entries.append(
                            (norm_entry.value, str(exc) or type(exc).__name__)
                        )
                        continue
                    if uid is None:
                        unverified_entries.append(
                            (norm_entry.value, "could not resolve numeric user id")
                        )
                        continue
                    if uid == target_uid:
                        matched = True
                        break

    if matched:
        if dry_run:
            return [
                f"{normalized.value} is a protected account; force=True is required to {action} this account"
            ]
        raise ProtectedAccountError(
            f"refusing to {action} protected account {normalized.value} without force=True"
        )

    if target_unverified_reason is not None:
        msg = (
            f"cannot verify whether {normalized.value} is a protected account "
            f"(failed to resolve target: {target_unverified_reason}); "
            f"refusing to {action} this account without force=True"
        )
        if dry_run:
            return [msg]
        raise ProtectedAccountError(msg)

    if unverified_entries:
        details = ", ".join(f"{ref} ({err})" for ref, err in unverified_entries)
        msg = (
            f"cannot verify {normalized.value} against protected account(s) "
            f"[{details}]; refusing to {action} this account without force=True"
        )
        if dry_run:
            return [msg]
        raise ProtectedAccountError(msg)

    return []


async def _check_protected_member(
    normalized: NormalizedMember,
    *,
    action: str,
    protected_users: Iterable[str] | None,
    force: bool,
    dry_run: bool,
    backend: Any | None = None,
) -> list[str]:
    return await check_protected_member(
        normalized,
        protected_users,
        force=force,
        action=action,
        dry_run=dry_run,
        backend=backend,
    )


async def demote_member(
    *,
    backend: Any,
    chat_id: int,
    user: str,
    rank: str = "",
    dry_run: bool = False,
    protected_users: Iterable[str] | None = None,
    force: bool = False,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> MemberModerationResult:
    """Revoke admin privileges for ``user`` in ``chat_id`` without removing them."""
    normalized = normalize_user_ref(user)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    if not dry_run:
        _check_account_quarantine(rate_gate, account_id)
    warnings = await _check_protected_member(
        normalized,
        action="demote",
        protected_users=protected_users,
        force=force,
        dry_run=dry_run,
        backend=backend,
    )
    if dry_run:
        details: dict[str, Any] = {"warnings": warnings} if warnings else {}
        return MemberModerationResult(
            telegram_chat_id=chat_id,
            user=user,
            normalized_user=normalized.value,
            action="would_demote",
            dry_run=True,
            details=details,
        )

    demote_fn = getattr(backend, "demote_admin", None) or getattr(
        backend, "demote_member", None
    )
    if demote_fn is None:
        raise NotImplementedError("backend does not support demote_admin")

    params = inspect.signature(demote_fn).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {"chat_id": chat_id, "user": normalized.value}
    if accepts_varkw or "rank" in params:
        kwargs["rank"] = rank

    async def _do() -> None:
        await demote_fn(**kwargs)

    try:
        if pacer is not None:
            await pacer.run(f"member_mod:{account_id or 'default'}", _do)
        else:
            await _do()
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="demote_member",
        )
        raise

    return MemberModerationResult(
        telegram_chat_id=chat_id,
        user=user,
        normalized_user=normalized.value,
        action="demoted",
        dry_run=False,
    )


async def restrict_member(
    *,
    backend: Any,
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
    dry_run: bool = False,
    protected_users: Iterable[str] | None = None,
    force: bool = False,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> MemberModerationResult:
    """Restrict/mute ``user`` in ``chat_id`` (read-only) without kicking them.

    Granular Layer 152+ flags default to ``None`` and inherit from their coarse
    parent when unset: ``send_plain`` inherits ``send_messages``, and
    ``send_photos`` / ``send_videos`` / ``send_roundvideos`` / ``send_audios`` /
    ``send_voices`` / ``send_docs`` inherit ``send_media``. Passing an explicit
    ``True`` or ``False`` overrides the inherited value.
    """
    normalized = normalize_user_ref(user)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    if not dry_run:
        _check_account_quarantine(rate_gate, account_id)
    warnings = await _check_protected_member(
        normalized,
        action="restrict",
        protected_users=protected_users,
        force=force,
        dry_run=dry_run,
        backend=backend,
    )
    eff_send_photos = bool(send_media) if send_photos is None else bool(send_photos)
    eff_send_videos = bool(send_media) if send_videos is None else bool(send_videos)
    eff_send_roundvideos = (
        bool(send_media) if send_roundvideos is None else bool(send_roundvideos)
    )
    eff_send_audios = bool(send_media) if send_audios is None else bool(send_audios)
    eff_send_voices = bool(send_media) if send_voices is None else bool(send_voices)
    eff_send_docs = bool(send_media) if send_docs is None else bool(send_docs)
    eff_send_plain = bool(send_messages) if send_plain is None else bool(send_plain)
    details: dict[str, Any] = {
        "until_date": until_date.isoformat()
        if isinstance(until_date, datetime)
        else until_date,
        "send_messages": bool(send_messages),
        "send_media": bool(send_media),
        "send_stickers": bool(send_stickers),
        "send_gifs": bool(send_gifs),
        "send_games": bool(send_games),
        "send_inline": bool(send_inline),
        "embed_links": bool(embed_links),
        "send_polls": bool(send_polls),
        "change_info": bool(change_info),
        "invite_users": bool(invite_users),
        "pin_messages": bool(pin_messages),
        "manage_topics": bool(manage_topics),
        "send_photos": eff_send_photos,
        "send_videos": eff_send_videos,
        "send_roundvideos": eff_send_roundvideos,
        "send_audios": eff_send_audios,
        "send_voices": eff_send_voices,
        "send_docs": eff_send_docs,
        "send_plain": eff_send_plain,
        "edit_rank": bool(edit_rank),
        "send_reactions": bool(send_reactions),
        "manage_linked_peers": bool(manage_linked_peers),
    }
    if warnings:
        details["warnings"] = warnings
    if dry_run:
        return MemberModerationResult(
            telegram_chat_id=chat_id,
            user=user,
            normalized_user=normalized.value,
            action="would_restrict",
            dry_run=True,
            details=details,
        )

    async def _do() -> None:
        await _call_restrict_member(
            backend,
            chat_id=chat_id,
            user=normalized.value,
            until_date=until_date,
            send_messages=send_messages,
            send_media=send_media,
            send_stickers=send_stickers,
            send_gifs=send_gifs,
            send_games=send_games,
            send_inline=send_inline,
            embed_links=embed_links,
            send_polls=send_polls,
            change_info=change_info,
            invite_users=invite_users,
            pin_messages=pin_messages,
            manage_topics=manage_topics,
            send_photos=eff_send_photos,
            send_videos=eff_send_videos,
            send_roundvideos=eff_send_roundvideos,
            send_audios=eff_send_audios,
            send_voices=eff_send_voices,
            send_docs=eff_send_docs,
            send_plain=eff_send_plain,
            edit_rank=edit_rank,
            send_reactions=send_reactions,
            manage_linked_peers=manage_linked_peers,
        )

    try:
        if pacer is not None:
            await pacer.run(f"member_mod:{account_id or 'default'}", _do)
        else:
            await _do()
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="restrict_member",
        )
        raise

    return MemberModerationResult(
        telegram_chat_id=chat_id,
        user=user,
        normalized_user=normalized.value,
        action="restricted",
        dry_run=False,
        details=details,
    )


async def unban_member(
    *,
    backend: MemberRemoveBackend,
    chat_id: int,
    user: str,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> MemberModerationResult:
    """Lift ban/restrictions for ``user`` in ``chat_id``."""
    normalized = normalize_user_ref(user)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    if not dry_run:
        _check_account_quarantine(rate_gate, account_id)
    if dry_run:
        return MemberModerationResult(
            telegram_chat_id=chat_id,
            user=user,
            normalized_user=normalized.value,
            action="would_unban",
            dry_run=True,
        )

    async def _do() -> None:
        await backend.unban_member(chat_id=chat_id, user=normalized.value)

    try:
        if pacer is not None:
            await pacer.run(f"member_mod:{account_id or 'default'}", _do)
        else:
            await _do()
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="unban_member",
        )
        raise

    return MemberModerationResult(
        telegram_chat_id=chat_id,
        user=user,
        normalized_user=normalized.value,
        action="unbanned",
        dry_run=False,
    )


async def set_member_rank(
    *,
    backend: Any,
    chat_id: int,
    user: str,
    rank: str = "",
    dry_run: bool = False,
    protected_users: Iterable[str] | None = None,
    force: bool = False,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> MemberModerationResult:
    """Set or clear a custom participant rank/title in ``chat_id`` (WRITE-gated)."""
    if not isinstance(rank, str):
        raise ValueError("rank must be a string")
    normalized = normalize_user_ref(user)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    if not dry_run:
        _check_account_quarantine(rate_gate, account_id)
    warnings = await _check_protected_member(
        normalized,
        action="set rank on",
        protected_users=protected_users,
        force=force,
        dry_run=dry_run,
        backend=backend,
    )
    details: dict[str, Any] = {"rank": rank}
    if warnings:
        details["warnings"] = warnings
    if dry_run:
        return MemberModerationResult(
            telegram_chat_id=chat_id,
            user=user,
            normalized_user=normalized.value,
            action="would_set_rank",
            dry_run=True,
            details=details,
        )

    set_rank_fn = getattr(backend, "set_member_rank", None)
    if not callable(set_rank_fn):
        raise NotImplementedError("backend does not support set_member_rank")

    async def _do() -> None:
        await set_rank_fn(chat_id=chat_id, user=normalized.value, rank=rank)

    try:
        if pacer is not None:
            await pacer.run(f"member_mod:{account_id or 'default'}", _do)
        else:
            await _do()
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="set_member_rank",
        )
        raise

    return MemberModerationResult(
        telegram_chat_id=chat_id,
        user=user,
        normalized_user=normalized.value,
        action="rank_updated",
        dry_run=False,
        details={"rank": rank},
    )

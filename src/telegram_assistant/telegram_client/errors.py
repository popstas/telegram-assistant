"""Helpers for translating Telethon RPC errors to domain safety & queue signals.

Telethon raises its own ``FloodWaitError`` from ``telethon.errors``; the worker
queue only pauses-and-retries when it sees the project's own
``worker.queue.FloodWaitError``. Backends that talk to Telethon must therefore
translate the upstream exception so the queue can react instead of marking the
operation as a generic failure.

Account-level safety errors (``PEER_FLOOD``, ``FROZEN_METHOD_INVALID``,
``USER_DEACTIVATED_BAN``, revoked/duplicated sessions) are similarly classified
into :class:`AccountSafetyError` subclasses so callers can immediately abort
batches, quarantine the affected account, and emit operational alerts.
"""

from __future__ import annotations

import math
import time
from typing import Any

from telegram_assistant.worker.queue import FloodWaitError


class AccountSafetyError(RuntimeError):
    """Base error for Telegram account-level safety / anti-ban incidents."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "account_safety_error",
        account_id: str | None = None,
        quarantine_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.account_id = account_id
        self.quarantine_seconds = quarantine_seconds


class PeerFloodAccountError(AccountSafetyError):
    """Raised when Telegram responds with ``PEER_FLOOD`` for an account."""

    def __init__(
        self,
        message: str = "Telegram reported PEER_FLOOD for account",
        *,
        account_id: str | None = None,
        quarantine_seconds: int | None = 86400,
        code: str = "account_peer_flood",
    ) -> None:
        super().__init__(
            message,
            code=code,
            account_id=account_id,
            quarantine_seconds=quarantine_seconds,
        )


class AccountFrozenError(AccountSafetyError):
    """Raised when Telegram rejects an action because the account is frozen."""

    def __init__(
        self,
        message: str = "Telegram account is frozen",
        *,
        account_id: str | None = None,
        quarantine_seconds: int | None = None,
        code: str = "account_frozen",
    ) -> None:
        super().__init__(
            message,
            code=code,
            account_id=account_id,
            quarantine_seconds=quarantine_seconds,
        )


class AccountBannedError(AccountSafetyError):
    """Raised when the account is banned, deactivated, or its session is revoked."""

    def __init__(
        self,
        message: str = "Telegram account is banned or session is revoked",
        *,
        account_id: str | None = None,
        quarantine_seconds: int | None = None,
        code: str = "account_banned",
    ) -> None:
        super().__init__(
            message,
            code=code,
            account_id=account_id,
            quarantine_seconds=quarantine_seconds,
        )


class InviteOnlyViolationError(ValueError):
    """Raised when ``invite_only`` mode rejects programmatic human invitees."""


class BudgetExceededError(RuntimeError):
    """Raised when an operation exceeds its configured hourly or daily budget."""

    def __init__(
        self,
        message: str | None = None,
        *,
        scope: str,
        window: str,
        limit: int,
        retry_after_seconds: float,
    ) -> None:
        self.scope = scope
        self.window = window
        self.limit = int(limit)
        self.retry_after_seconds = max(float(retry_after_seconds), 0.0)
        text = message or (
            f"Operation budget exceeded for scope={scope} "
            f"({window} limit={self.limit}); retry after {self.retry_after_seconds:.0f}s"
        )
        super().__init__(text)


_PEER_FLOOD_NAMES = frozenset({"PeerFloodError"})
_BANNED_NAMES = frozenset(
    {
        "UserDeactivatedBanError",
        "UserDeactivatedError",
        "AuthKeyUnregisteredError",
        "SessionRevokedError",
        "AuthKeyDuplicatedError",
    }
)
_BANNED_MARKERS = (
    "USER_DEACTIVATED_BAN",
    "AUTH_KEY_UNREGISTERED",
    "SESSION_REVOKED",
    "AUTH_KEY_DUPLICATED",
)
_FROZEN_NAMES = frozenset(
    {
        "FrozenMethodInvalidError",
        "FrozenParticipantMissingError",
    }
)
_FROZEN_MARKERS = (
    "FROZEN_METHOD_INVALID",
    "FROZEN_PARTICIPANT_MISSING",
)
_FLOOD_WAIT_NAMES = frozenset(
    {
        "FloodWaitError",
        "FloodPremiumWaitError",
        "SlowModeWaitError",
    }
)


def classify_account_safety_error(
    exc: BaseException,
    account_id: str | None = None,
    quarantine_seconds: int = 86400,
) -> AccountSafetyError | None:
    """Classify a Telethon/RPC exception into an :class:`AccountSafetyError`.

    Matches by exception class name and RPC message text so Telethon does not
    need to be imported at module load time (and tests can pass lightweight
    stand-ins). Returns ``None`` when *exc* is not an account safety incident.
    """
    if isinstance(exc, AccountSafetyError):
        if account_id is not None and exc.account_id is None:
            return type(exc)(
                str(exc),
                account_id=account_id,
                quarantine_seconds=exc.quarantine_seconds,
                code=exc.code,
            )
        return exc

    cls_name = type(exc).__name__
    rpc_message = getattr(exc, "message", None)
    text_parts = [cls_name, str(exc)]
    if isinstance(rpc_message, str):
        text_parts.append(rpc_message)
    combined = " ".join(text_parts)
    combined_upper = combined.upper()

    if cls_name in _PEER_FLOOD_NAMES or "PEER_FLOOD" in combined_upper:
        return PeerFloodAccountError(
            str(exc) or "PEER_FLOOD",
            account_id=account_id,
            quarantine_seconds=quarantine_seconds,
        )

    if cls_name in _FROZEN_NAMES or any(
        marker in combined_upper for marker in _FROZEN_MARKERS
    ):
        return AccountFrozenError(
            str(exc) or cls_name,
            account_id=account_id,
        )

    if cls_name in _BANNED_NAMES or any(marker in combined_upper for marker in _BANNED_MARKERS):
        return AccountBannedError(
            str(exc) or cls_name,
            account_id=account_id,
        )

    return None


def translate_flood_wait(exc: BaseException) -> BaseException:
    """Return our ``FloodWaitError`` if *exc* is a Telethon flood-wait error.

    Already-translated domain ``FloodWaitError`` / ``PacedFloodWaitError``
    instances are returned as-is without re-wrapping. Telethon's
    ``FloodWaitError``, ``FloodPremiumWaitError``, and ``SlowModeWaitError``
    are matched by class name so Telethon does not need to be imported at
    module load time.
    """
    if isinstance(exc, FloodWaitError):
        return exc
    if type(exc).__name__ in _FLOOD_WAIT_NAMES:
        seconds = getattr(exc, "seconds", 0) or 0
        return FloodWaitError(float(seconds))
    return exc


def translate_rpc_error(
    exc: BaseException,
    *,
    account_id: str | None = None,
) -> BaseException:
    """Translate Telethon safety and rate-limit RPC errors into domain errors."""
    safety = classify_account_safety_error(exc, account_id=account_id)
    if safety is not None:
        return safety
    return translate_flood_wait(exc)


def is_topic_not_modified(exc: BaseException) -> bool:
    """True if *exc* is Telegram's ``TOPIC_NOT_MODIFIED`` RPC error.

    Telegram raises this from ``EditForumTopicRequest`` when the edit would not
    change the topic's state — e.g. closing an already-closed topic or opening
    an already-open one. For our close/open state-setters that means the
    desired state already holds, so callers treat it as a successful no-op
    rather than a terminal failure. Match on the RPC error ``message`` (with a
    string fallback) to avoid importing Telethon at module load time.
    """
    if getattr(exc, "message", None) == "TOPIC_NOT_MODIFIED":
        return True
    return "TOPIC_NOT_MODIFIED" in str(exc)


def raise_if_quarantined(
    rate_gate: Any | None,
    account_id: str | None = None,
    *,
    now: float | None = None,
) -> None:
    """Raise :class:`AccountSafetyError` if ``account_id`` has an active quarantine."""
    if rate_gate is None:
        return
    get_fn = getattr(rate_gate, "get_quarantine", None)
    if get_fn is None:
        return
    acct = account_id or "default"
    record = get_fn(acct, now=now) if now is not None else get_fn(acct)
    if record is None:
        return
    until_ts = record.get("until_ts")
    remaining: int | None = None
    if until_ts is not None:
        current = float(now) if now is not None else time.time()
        remaining = max(1, int(math.ceil(float(until_ts) - current)))
    reason = record.get("reason") or "quarantined"
    raise AccountSafetyError(
        f"Account '{acct}' is quarantined: {reason}",
        code="account_quarantined",
        account_id=acct,
        quarantine_seconds=remaining,
    )


__all__ = [
    "AccountBannedError",
    "AccountFrozenError",
    "AccountSafetyError",
    "BudgetExceededError",
    "InviteOnlyViolationError",
    "PeerFloodAccountError",
    "classify_account_safety_error",
    "is_topic_not_modified",
    "raise_if_quarantined",
    "translate_flood_wait",
    "translate_rpc_error",
]

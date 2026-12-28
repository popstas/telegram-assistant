"""Shared HTTP wiring for the entity resolver and the access authorizer.

Every protected router needs the same three things once access control and the
shared entity resolver are in play:

* build an :class:`~telegram_assistant.entities.EntityResolver` from the
  Telethon session (via ``app.state.resolver_factory``);
* build an :class:`~telegram_assistant.access.Authorizer` from
  ``config.telegram.access`` plus that resolver and a folder backend (so it can
  resolve ``chat`` rules and discover folder memberships) — a no-op sentinel
  when ``access`` is ``None``;
* translate the resulting domain errors into HTTP responses
  (``AccessDenied`` → 403, entity not-found → 404, ambiguous entity → 409).

Keeping this in one module means the routers stay thin and the 403/404/409
contract is defined in exactly one place.
"""

from __future__ import annotations

import math
from typing import Any

from fastapi import HTTPException, Request, status

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.entities import (
    AmbiguousEntityError,
    EntityNotFoundError,
    EntityResolver,
)
from telegram_assistant.folders import FolderBackend
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    BudgetExceededError,
    PeerFloodAccountError,
)
from telegram_assistant.worker.queue import FloodWaitError


def resolver_optional(request: Request) -> EntityResolver | None:
    """Return the per-request entity resolver, or ``None`` when unavailable.

    Mirrors the backend-factory contract: the factory returns ``None`` until a
    Telethon client is connected, so callers that strictly need a resolver can
    surface 503.
    """
    factory = getattr(request.app.state, "resolver_factory", None)
    if factory is None:
        return None
    return factory(request)


def build_authorizer(
    request: Request, *, folder_backend: FolderBackend | None = None
) -> Authorizer:
    """Construct the per-request :class:`Authorizer` from app config.

    When ``config.telegram.access`` is ``None`` this yields the allow-all no-op
    sentinel; the resolver/folder backend are only consulted lazily when the
    policy actually references ``chat`` / ``folder`` targets. The process-global
    :class:`FolderMembershipCache` (``app.state.folder_membership_cache``, may be
    ``None``) is threaded in so folder-membership lookups are read-through the
    persistent cache.
    """
    config = getattr(request.app.state, "config", None)
    access = None
    if config is not None:
        access = getattr(config.telegram, "access", None)
    resolver = resolver_optional(request)
    cache = getattr(request.app.state, "folder_membership_cache", None)
    return Authorizer(
        access,
        resolver=resolver,
        folder_backend=folder_backend,
        cache=cache,
    )


def translate_entity_error(exc: Exception) -> HTTPException | None:
    """Map an entity-resolution error to an HTTP response (or ``None``)."""
    if isinstance(exc, AmbiguousEntityError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "ambiguous_entity",
                "entity": exc.ref,
                "matches": exc.matches,
            },
        )
    if isinstance(exc, EntityNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        )
    return None


def translate_access_error(exc: Exception) -> HTTPException | None:
    """Map ``AccessDenied`` (and entity errors) to an HTTP response (or ``None``)."""
    if isinstance(exc, AccessDenied):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "access_denied",
                "chat_ref": str(exc.chat_ref),
                "required_level": exc.required_level.name.lower(),
                "granted_level": (
                    exc.granted_level.name.lower()
                    if exc.granted_level is not None
                    else None
                ),
                "matched_rule": exc.matched_rule,
            },
        )
    return translate_entity_error(exc)


def delete_only_session_messages_default(request: Request) -> bool:
    """The policy-level ``delete_only_session_messages`` default.

    Reads ``config.telegram.access.delete_only_session_messages``. When the
    access policy is omitted (allow-all) the safe default ``True`` still applies
    so out of the box delete only touches messages this process sent. Per-rule
    overrides are resolved separately via
    :meth:`Authorizer.delete_only_session_messages`, which takes this value as
    its ``default``.
    """
    config = getattr(request.app.state, "config", None)
    access = None
    if config is not None:
        access = getattr(config.telegram, "access", None)
    if access is None:
        return True
    return access.delete_only_session_messages


def edit_only_session_messages_default(request: Request) -> bool:
    """The policy-level ``edit_only_session_messages`` default.

    Mirror of :func:`delete_only_session_messages_default`: reads
    ``config.telegram.access.edit_only_session_messages``. When the access
    policy is omitted (allow-all) the safe default ``True`` still applies so out
    of the box edit only touches messages this process sent. Per-rule overrides
    are resolved separately via :meth:`Authorizer.edit_only_session_messages`,
    which takes this value as its ``default``.
    """
    config = getattr(request.app.state, "config", None)
    access = None
    if config is not None:
        access = getattr(config.telegram, "access", None)
    if access is None:
        return True
    return access.edit_only_session_messages


def sent_message_registry(request: Request):
    """Return the process-global sent-message registry, or ``None``."""
    return getattr(request.app.state, "sent_message_registry", None)


def _extract_retry_after_seconds(exc: BaseException) -> float:
    retry_after = getattr(exc, "retry_after_seconds", None)
    if retry_after is not None:
        return float(retry_after)
    return float(getattr(exc, "seconds", 0.0) or 0.0)


def translate_flood_wait_http(exc: FloodWaitError) -> HTTPException:
    """Translate FloodWaitError / PacedFloodWaitError to HTTP 429 with Retry-After."""
    seconds = _extract_retry_after_seconds(exc)
    detail: dict[str, Any] = {
        "error": "flood_wait",
        "retry_after_seconds": seconds,
        "message": str(exc),
    }
    retry_at = getattr(exc, "retry_at", None)
    if retry_at is not None:
        detail["retry_at"] = float(retry_at)
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(max(1, math.ceil(seconds)))},
    )


def translate_rate_limited_error(exc: FloodWaitError) -> HTTPException:
    """Translate FloodWaitError / PacedFloodWaitError to HTTP 429 (``rate_limited``)."""
    seconds = _extract_retry_after_seconds(exc)
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={
            "error": "rate_limited",
            "retry_after_seconds": seconds,
            "detail": str(exc),
        },
        headers={"Retry-After": str(max(1, math.ceil(seconds)))},
    )


def translate_safety_or_budget_error(exc: Exception) -> HTTPException | None:
    """Translate safety/budget/invite-only domain errors into structured HTTP responses."""
    from telegram_assistant.groups.service import InviteOnlyViolationError

    if isinstance(exc, InviteOnlyViolationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "error": "invite_only_violation",
                "message": str(exc),
            },
        )
    if isinstance(exc, BudgetExceededError):
        retry_after = max(1, math.ceil(float(exc.retry_after_seconds)))
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "error": "budget_exceeded",
                "scope": exc.scope,
                "window": exc.window,
                "limit": exc.limit,
                "retry_after_seconds": exc.retry_after_seconds,
                "message": str(exc),
            },
            headers={"Retry-After": str(retry_after)},
        )
    if isinstance(exc, AccountSafetyError):
        headers = (
            {"Retry-After": str(max(1, math.ceil(exc.quarantine_seconds)))}
            if exc.quarantine_seconds is not None
            else None
        )
        status_code = (
            status.HTTP_429_TOO_MANY_REQUESTS
            if isinstance(exc, PeerFloodAccountError)
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        return HTTPException(
            status_code=status_code,
            detail={
                "error": exc.code,
                "account_id": exc.account_id,
                "quarantine_seconds": exc.quarantine_seconds,
                "message": str(exc),
            },
            headers=headers,
        )
    return None


async def resolve_entity_chat_id(
    request: Request,
    entity: str | int,
    *,
    translate_flood_wait: bool = True,
) -> int:
    """Resolve an entity reference to a numeric ``chat_id`` for HTTP callers.

    Raises 503 when no resolver is wired (session unauthorized), 404/409 for
    not-found / ambiguous references, 429 on FloodWaitError (unless disabled by
    a route that maps throttles to 502 with retry-after), and 429/503 on
    budget / account safety errors.
    """
    resolver = resolver_optional(request)
    if resolver is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram entity resolver is not available (session may be unauthorized)",
        )
    try:
        resolved = await resolver.resolve(entity)
    except (AmbiguousEntityError, EntityNotFoundError) as exc:
        translated = translate_entity_error(exc)
        assert translated is not None  # noqa: S101 - both branches handled above
        raise translated from exc
    except (BudgetExceededError, AccountSafetyError) as exc:
        translated = translate_safety_or_budget_error(exc)
        assert translated is not None  # noqa: S101
        raise translated from exc
    except FloodWaitError as exc:
        if not translate_flood_wait:
            raise
        raise translate_flood_wait_http(exc) from exc
    return resolved.chat_id


__all__ = [
    "build_authorizer",
    "delete_only_session_messages_default",
    "edit_only_session_messages_default",
    "resolve_entity_chat_id",
    "resolver_optional",
    "sent_message_registry",
    "translate_access_error",
    "translate_entity_error",
    "translate_flood_wait_http",
    "translate_rate_limited_error",
    "translate_safety_or_budget_error",
]

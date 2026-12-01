"""Standalone FastAPI router for safe Telegram contacts management."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from telegram_assistant.contacts import (
    ContactsBackend,
    TelethonContactsBackend,
    add_contact,
    delete_contacts,
    list_contacts,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.http_api.groups import translate_safety_or_budget_error
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    BudgetExceededError,
)
from telegram_assistant.worker.queue import FloodWaitError


class ContactAddBody(BaseModel):
    user_ref: str | int
    first_name: str | None = None
    last_name: str = ""
    add_phone_privacy_exception: bool = False
    dry_run: bool = False


class ContactDeleteBody(BaseModel):
    user_refs: list[str | int] = Field(..., min_length=1)
    dry_run: bool = False


def _contacts_backend_or_503(request: Request) -> ContactsBackend:
    factory = getattr(request.app.state, "contacts_backend_factory", None)
    if factory is not None:
        backend = factory(request)
        if backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram contacts backend is not available",
            )
        return backend

    manager = getattr(request.app.state, "session_manager", None)
    client = getattr(manager, "_client", None) if manager is not None else None
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram contacts backend is not configured (session may be unauthorized)",
        )
    return TelethonContactsBackend(client)


def _translate_flood_wait(exc: FloodWaitError) -> HTTPException:
    seconds = float(getattr(exc, "seconds", 0.0) or 0.0)
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={
            "error": "flood_wait",
            "retry_after_seconds": seconds,
            "message": str(exc),
        },
        headers={"Retry-After": str(int(max(1, round(seconds))))},
    )


def build_router() -> APIRouter:
    router = APIRouter(
        prefix="/telegram/contacts",
        tags=["contacts"],
        dependencies=[BearerAuth],
    )

    @router.get("")
    async def get_contacts(request: Request) -> dict[str, Any]:
        backend = _contacts_backend_or_503(request)
        try:
            contacts = await list_contacts(backend=backend)
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        return {
            "count": len(contacts),
            "contacts": [c.to_dict() for c in contacts],
        }

    @router.post("/add")
    async def add(body: ContactAddBody, request: Request) -> dict[str, Any]:
        backend = _contacts_backend_or_503(request)
        try:
            result = await add_contact(
                body.user_ref,
                backend=backend,
                first_name=body.first_name,
                last_name=body.last_name,
                add_phone_privacy_exception=body.add_phone_privacy_exception,
                dry_run=body.dry_run,
            )
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/delete")
    async def delete(body: ContactDeleteBody, request: Request) -> dict[str, Any]:
        backend = _contacts_backend_or_503(request)
        try:
            result = await delete_contacts(
                body.user_refs,
                backend=backend,
                dry_run=body.dry_run,
            )
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    return router


router = build_router()

__all__ = ["build_router", "router"]

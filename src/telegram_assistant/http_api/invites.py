"""Standalone FastAPI router for Telegram invite links and join requests."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, model_validator

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.entities import AmbiguousEntityError, EntityNotFoundError
from telegram_assistant.folders import FolderBackend
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolver_optional,
    translate_access_error,
    translate_entity_error,
    translate_flood_wait_http,
    translate_safety_or_budget_error,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.http_api.stories import require_account_level_access
from telegram_assistant.invites import (
    InviteBackend,
    TelethonInviteBackend,
    check_invite_link,
    create_invite_link,
    delete_revoked_invite_links,
    edit_invite_link,
    get_primary_invite_link,
    handle_all_join_requests,
    handle_join_request,
    join_by_invite_link,
    list_invite_importers,
    list_invite_links,
    list_join_requests,
    revoke_invite_link,
)
from telegram_assistant.invites.service import _UNSET
from telegram_assistant.messages.pacing import Pacer
from telegram_assistant.worker.queue import FloodWaitError


class _ChatRefBody(BaseModel):
    chat_id: int | None = None
    entity: str | int | None = None

    @model_validator(mode="after")
    def _exactly_one_ref(self) -> _ChatRefBody:
        if (self.chat_id is None) == (self.entity is None):
            raise ValueError("provide exactly one of chat_id or entity")
        return self

    @property
    def chat_ref(self) -> int | str:
        return self.chat_id if self.chat_id is not None else self.entity  # type: ignore[return-value]


class InviteCreateBody(_ChatRefBody):
    title: str | None = None
    expire_seconds: int | None = Field(default=None, gt=0)
    usage_limit: int | None = Field(default=None, gt=0)
    request_needed: bool = False
    revoke_permanent: bool = False
    dry_run: bool = False


class InviteEditBody(_ChatRefBody):
    link: str = Field(..., min_length=1)
    title: str | None = None
    expire_seconds: int | None = Field(default=None, gt=0)
    usage_limit: int | None = Field(default=None, gt=0)
    request_needed: bool | None = None
    dry_run: bool = False


class InviteRevokeBody(_ChatRefBody):
    link: str = Field(..., min_length=1)
    delete: bool = False
    dry_run: bool = False


class InviteCheckBody(BaseModel):
    link_or_hash: str = Field(..., min_length=1)


class InviteJoinBody(BaseModel):
    link_or_hash: str = Field(..., min_length=1)
    dry_run: bool = False


class HandleJoinRequestBody(_ChatRefBody):
    user_ref: str | int
    approved: bool
    dry_run: bool = False


class InviteDeleteRevokedBody(_ChatRefBody):
    admin: str | int | None = None
    dry_run: bool = False


class HandleAllJoinRequestsBody(_ChatRefBody):
    approved: bool
    link: str | None = None
    dry_run: bool = False


def _invite_backend_or_503(request: Request) -> InviteBackend:
    factory = getattr(request.app.state, "invite_backend_factory", None)
    if factory is not None:
        backend = factory(request)
        if backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram invite backend is not available",
            )
        return backend

    manager = getattr(request.app.state, "session_manager", None)
    client = getattr(manager, "_client", None) if manager is not None else None
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram invite backend is not configured (session may be unauthorized)",
        )
    return TelethonInviteBackend(client)


def _folder_backend_optional(request: Request) -> FolderBackend | None:
    factory = getattr(request.app.state, "folder_backend_factory", None)
    if factory is None:
        return None
    return factory(request)


def _build_invite_pacer(request: Request) -> Pacer | None:
    config = getattr(request.app.state, "config", None)
    tg = getattr(config, "telegram", None) if config is not None else None
    if tg is None:
        return None
    min_interval = float(getattr(tg, "invite_min_interval_seconds", 0.0) or 0.0)
    daily_limit = int(getattr(tg, "invite_daily_limit", 0) or 0)
    jitter_ratio = float(getattr(tg, "pacing_jitter_ratio", 0.0) or 0.0)
    raw_inline = getattr(tg, "http_max_inline_wait_seconds", 10.0)
    max_inline_wait = 10.0 if raw_inline is None else float(raw_inline)
    if min_interval <= 0.0 and daily_limit <= 0:
        return None
    rate_gate = getattr(request.app.state, "rate_gate_store", None)
    return Pacer(
        rate_gate,
        min_interval_seconds=min_interval,
        jitter_ratio=jitter_ratio,
        daily_limit=daily_limit,
        max_inline_wait_seconds=max_inline_wait,
    )


def _translate_flood_wait(exc: FloodWaitError) -> HTTPException:
    return translate_flood_wait_http(exc)


def _handle_domain_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AccessDenied):
        translated = translate_access_error(exc)
        if translated is not None:
            return translated
    if isinstance(exc, (AmbiguousEntityError, EntityNotFoundError)):
        translated = translate_entity_error(exc)
        if translated is not None:
            return translated
    if isinstance(exc, FloodWaitError):
        return _translate_flood_wait(exc)
    translated = translate_safety_or_budget_error(exc)
    if translated is not None:
        return translated
    if isinstance(exc, ValueError):
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    raise exc


def build_router() -> APIRouter:
    router = APIRouter(
        prefix="/telegram/invites",
        tags=["invites"],
        dependencies=[BearerAuth],
    )

    @router.post("/create")
    async def create(body: InviteCreateBody, request: Request) -> dict[str, Any]:
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            result = await create_invite_link(
                body.chat_ref,
                backend=backend,
                title=body.title,
                expire_seconds=body.expire_seconds,
                usage_limit=body.usage_limit,
                request_needed=body.request_needed,
                revoke_permanent=body.revoke_permanent,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.get("/primary")
    async def primary(
        request: Request,
        chat_id: int | None = None,
        entity: str | None = None,
    ) -> dict[str, Any]:
        if (chat_id is None) == (entity is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide exactly one of chat_id or entity",
            )
        chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            info = await get_primary_invite_link(
                chat_ref,
                backend=backend,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return info.to_dict()

    @router.get("/list")
    async def list_links(
        request: Request,
        chat_id: int | None = None,
        entity: str | None = None,
        revoked: bool = False,
        limit: int = Query(50, ge=1, le=100),
        admin: str | None = None,
        all_admins: bool = False,
    ) -> dict[str, Any]:
        if (chat_id is None) == (entity is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide exactly one of chat_id or entity",
            )
        chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            invites = await list_invite_links(
                chat_ref,
                backend=backend,
                revoked=revoked,
                limit=limit,
                admin_ref=admin,
                all_admins=all_admins,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return {
            "count": len(invites),
            "revoked": revoked,
            "invites": [inv.to_dict() for inv in invites],
        }

    @router.get("/importers")
    async def importers(
        request: Request,
        chat_id: int | None = None,
        entity: str | None = None,
        link: str | None = None,
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        if (chat_id is None) == (entity is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide exactly one of chat_id or entity",
            )
        chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            items = await list_invite_importers(
                chat_ref,
                backend=backend,
                link=link,
                limit=limit,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return {
            "count": len(items),
            "importers": [item.to_dict() for item in items],
        }

    @router.post("/delete-revoked")
    async def delete_revoked(
        body: InviteDeleteRevokedBody, request: Request
    ) -> dict[str, Any]:
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            result = await delete_revoked_invite_links(
                body.chat_ref,
                backend=backend,
                admin_ref=body.admin,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/edit")
    async def edit(body: InviteEditBody, request: Request) -> dict[str, Any]:
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        fields_set = body.model_fields_set
        try:
            result = await edit_invite_link(
                body.chat_ref,
                body.link,
                backend=backend,
                title=body.title if "title" in fields_set else _UNSET,
                expire_seconds=(
                    body.expire_seconds if "expire_seconds" in fields_set else _UNSET
                ),
                usage_limit=(
                    body.usage_limit if "usage_limit" in fields_set else _UNSET
                ),
                request_needed=(
                    body.request_needed if "request_needed" in fields_set else _UNSET
                ),
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/revoke")
    async def revoke(body: InviteRevokeBody, request: Request) -> dict[str, Any]:
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            result = await revoke_invite_link(
                body.chat_ref,
                body.link,
                backend=backend,
                delete=body.delete,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/check")
    async def check(body: InviteCheckBody, request: Request) -> dict[str, Any]:
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            await require_account_level_access(
                request,
                authorizer=authorizer,
                backend=backend,
                level=AccessLevel.READ,
            )
            preview = await check_invite_link(body.link_or_hash, backend=backend)
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return preview.to_dict()

    @router.post("/join")
    async def join(body: InviteJoinBody, request: Request) -> dict[str, Any]:
        config = getattr(request.app.state, "config", None)
        tg = getattr(config, "telegram", None) if config is not None else None
        if not bool(getattr(tg, "allow_remote_invite_join", False)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Remote /invites/join is disabled by default; "
                    "set telegram.allow_remote_invite_join: true to enable"
                ),
            )
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        try:
            await require_account_level_access(
                request,
                authorizer=authorizer,
                backend=backend,
                level=AccessLevel.WRITE,
            )
            result = await join_by_invite_link(
                body.link_or_hash,
                backend=backend,
                dry_run=body.dry_run,
                pacer=_build_invite_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.get("/join-requests")
    async def get_join_requests(
        request: Request,
        chat_id: int | None = None,
        entity: str | None = None,
        link: str | None = None,
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        if (chat_id is None) == (entity is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide exactly one of chat_id or entity",
            )
        chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            requests_list = await list_join_requests(
                chat_ref,
                backend=backend,
                link=link,
                limit=limit,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return {
            "count": len(requests_list),
            "requests": [req.to_dict() for req in requests_list],
        }

    @router.post("/join-requests/handle")
    async def handle_request(
        body: HandleJoinRequestBody, request: Request
    ) -> dict[str, Any]:
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            result = await handle_join_request(
                body.chat_ref,
                body.user_ref,
                backend=backend,
                approved=body.approved,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/requests/handle-all")
    async def handle_all_requests(
        body: HandleAllJoinRequestsBody, request: Request
    ) -> dict[str, Any]:
        backend = _invite_backend_or_503(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            result = await handle_all_join_requests(
                body.chat_ref,
                backend=backend,
                approved=body.approved,
                link=body.link,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
        except Exception as exc:
            raise _handle_domain_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    return router


router = build_router()

__all__ = ["build_router", "router"]

"""HTTP routes for supergroup creation."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, model_validator

from telegram_assistant.access import AccessDenied
from telegram_assistant.folders import (
    AmbiguousChatNameError,
    ChatNotFoundError,
    FolderBackend,
    FolderError,
    FolderIdMismatchError,
    FolderNotFoundError,
    resolve_chat_in_folder,
)
from telegram_assistant.groups import (
    ContactSpec,
    GroupBackend,
    GroupCreateFailed,
    GroupCreateNeedsReview,
    GroupCreatePending,
    GroupCreateRequest,
    GroupLayoutSetFailed,
    GroupLayoutSetNeedsReview,
    GroupLayoutSetPending,
    GroupRenameFailed,
    GroupRenameNeedsReview,
    GroupRenamePending,
    GroupRenameRequest,
    LayoutSetRequest,
    create_group,
    get_topics_layout,
    rename_group,
    set_topics_layout,
)
from telegram_assistant.groups.service import (
    BackfillReserveAdminsRequest,
    BackfillReserveBotsRequest,
    InviteOnlyViolationError,
    backfill_reserve_admins,
    backfill_reserve_bots,
)
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolve_entity_chat_id,
    translate_access_error,
    translate_flood_wait_http,
    translate_rate_limited_error,
    translate_safety_or_budget_error,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.http_api.members import _build_member_pacer
from telegram_assistant.messages.pacing import Pacer
from telegram_assistant.observability.logging import get_logger
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    BudgetExceededError,
)
from telegram_assistant.worker.queue import FloodWaitError

logger = get_logger(__name__)


def _first_or_none(value: int | str | list[str] | None) -> str | None:
    """Collapse a string-or-list request value to its first non-blank element."""
    if isinstance(value, list):
        value = next((item for item in value if str(item).strip()), None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class LayoutSetBody(BaseModel):
    chat_id: int
    layout: Literal["list", "tabs"]


class GroupRenameBody(BaseModel):
    new_title: str = Field(..., min_length=1)
    chat_id: int | None = None
    chat_name: str | None = None
    entity: str | int | None = None
    folder_name: str | None = None
    folder_id: int | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _exactly_one_chat_ref(self) -> GroupRenameBody:
        refs = sum(
            [
                self.chat_id is not None,
                self.chat_name is not None,
                self.entity is not None,
            ]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of chat_id, chat_name, or entity"
            )
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class ContactBody(BaseModel):
    phone: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)


class GroupCreateBody(BaseModel):
    title: str = Field(..., min_length=1)
    # Generic idempotency anchor. ``planfix_task_id`` is a backward-compat alias.
    external_ref: int | str | None = None
    planfix_task_id: int | str | None = None
    about: str | None = None
    admins: list[str] = Field(default_factory=list)
    members: list[str] = Field(default_factory=list)
    managers: list[str] = Field(default_factory=list)
    contacts: list[ContactBody] = Field(default_factory=list)
    reserve_admins: list[str] | None = None
    reserve_members: list[str] | None = None
    skip_reserve: bool = False
    enable_topics: bool | None = None
    topics_layout: Literal["list", "tabs"] | None = None
    create_invite_link: bool | None = None
    folder_name: str | None = None
    folder_id: int | None = None
    skip_folder: bool = False
    # ``lang`` selects the language of the localized ``answer`` response string.
    # ``telegram_id``, when filled, adds a phone-style client by numeric id.
    # Both may arrive as a bare value or a list of strings (first element wins),
    # mirroring the google-drive-access ``_apply_lang`` shape.
    lang: str | list[str] | None = None
    telegram_id: int | str | list[str] | None = None
    invite_only: bool | None = None

    @property
    def effective_external_ref(self) -> int | str | None:
        return self.external_ref if self.external_ref is not None else self.planfix_task_id

    @property
    def effective_lang(self) -> str | None:
        return _first_or_none(self.lang)

    @property
    def effective_telegram_id(self) -> str | None:
        return _first_or_none(self.telegram_id)


class BackfillAdminsBody(BaseModel):
    chat_ids: list[int] | None = None
    reserve_admins: list[str] | None = None
    dry_run: bool = False
    step_delay_seconds: float | None = Field(default=None, ge=0.0)
    group_delay_seconds: float | None = Field(default=None, ge=0.0)
    jitter_ratio: float | None = Field(default=None, ge=0.0, le=0.9)
    rank: str = "admin"


class BackfillBotsBody(BaseModel):
    chat_ids: list[int] | None = None
    reserve_bots: list[str] | None = None
    as_admin: bool = False
    dry_run: bool = False
    step_delay_seconds: float | None = Field(default=None, ge=0.0)
    group_delay_seconds: float | None = Field(default=None, ge=0.0)
    jitter_ratio: float | None = Field(default=None, ge=0.0, le=0.9)
    rank: str = "bot"


def _http_max_inline_wait(request: Request) -> float:
    config = getattr(request.app.state, "config", None)
    tg = getattr(config, "telegram", None) if config is not None else None
    raw_inline = (
        getattr(tg, "http_max_inline_wait_seconds", 10.0) if tg is not None else 10.0
    )
    return 10.0 if raw_inline is None else float(raw_inline)


def _bound_backfill_delays(
    request: Request,
    *,
    dry_run: bool,
    step_delay_seconds: float | None,
    group_delay_seconds: float | None,
    pacer: Pacer | None,
    tg_config: Any,
) -> tuple[float | None, float | None]:
    if dry_run:
        return step_delay_seconds, group_delay_seconds
    max_inline = _http_max_inline_wait(request)
    if step_delay_seconds is not None and step_delay_seconds > max_inline:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"step_delay_seconds ({step_delay_seconds}) exceeds "
                f"http_max_inline_wait_seconds ({max_inline})"
            ),
        )
    if group_delay_seconds is not None and group_delay_seconds > max_inline:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"group_delay_seconds ({group_delay_seconds}) exceeds "
                f"http_max_inline_wait_seconds ({max_inline})"
            ),
        )
    eff_step = step_delay_seconds
    eff_group = group_delay_seconds
    if pacer is None:
        if eff_step is None:
            cfg_step = float(
                getattr(tg_config, "group_create_step_delay_seconds", 0.0) or 0.0
            )
            if cfg_step > max_inline:
                eff_step = max_inline
        if eff_group is None:
            cfg_group = float(
                getattr(tg_config, "group_create_min_interval_seconds", 0.0) or 0.0
            )
            if cfg_group > max_inline:
                eff_group = max_inline
    return eff_step, eff_group


def _build_group_pacer(request: Request) -> Pacer | None:
    config = getattr(request.app.state, "config", None)
    tg = getattr(config, "telegram", None) if config is not None else None
    if tg is None:
        return None
    min_interval = float(getattr(tg, "group_create_min_interval_seconds", 0.0) or 0.0)
    hourly_limit = int(getattr(tg, "group_create_hourly_limit", 0) or 0)
    daily_limit = int(getattr(tg, "group_create_daily_limit", 0) or 0)
    jitter_ratio = float(getattr(tg, "pacing_jitter_ratio", 0.0) or 0.0)
    raw_inline = getattr(tg, "http_max_inline_wait_seconds", 10.0)
    max_inline_wait = 10.0 if raw_inline is None else float(raw_inline)
    if min_interval <= 0.0 and hourly_limit <= 0 and daily_limit <= 0:
        return None
    rate_gate = getattr(request.app.state, "rate_gate_store", None)
    return Pacer(
        rate_gate,
        min_interval_seconds=min_interval,
        jitter_ratio=jitter_ratio,
        hourly_limit=hourly_limit,
        daily_limit=daily_limit,
        max_inline_wait_seconds=max_inline_wait,
    )


def _backends_or_503(
    request: Request,
) -> tuple[GroupBackend, FolderBackend | None]:
    factory = getattr(request.app.state, "group_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram group backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram group backend is not available",
        )
    folder_factory = getattr(request.app.state, "folder_backend_factory", None)
    folder_backend = folder_factory(request) if folder_factory is not None else None
    return backend, folder_backend


def _store_or_503(request: Request) -> OperationStore:
    store = getattr(request.app.state, "operation_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Operation store is not configured",
        )
    return store


def _folder_backend_optional(request: Request) -> FolderBackend | None:
    factory = getattr(request.app.state, "folder_backend_factory", None)
    if factory is None:
        return None
    return factory(request)


def _translate_folder_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FolderNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, FolderIdMismatchError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, AmbiguousChatNameError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "ambiguous_chat_name",
                "chat_name": exc.chat_name,
                "folder_name": exc.folder_name,
                "matches": exc.matches,
            },
        )
    if isinstance(exc, ChatNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
    )


async def _resolve_rename_chat_id(body: GroupRenameBody, request: Request) -> int:
    """Resolve the rename body's chat reference to a numeric chat id.

    Mirrors the topic close/rename resolution order: ``entity`` via the shared
    resolver, then ``chat_id`` verbatim, then ``chat_name`` within a folder.
    """
    if body.entity is not None:
        return await resolve_entity_chat_id(request, body.entity)
    if body.chat_id is not None:
        return body.chat_id
    folder_backend = _folder_backend_optional(request)
    if folder_backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram folder backend is not available for chat_name resolution",
        )
    try:
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
    except FolderError as exc:
        raise _translate_folder_error(exc) from exc
    except (BudgetExceededError, AccountSafetyError) as exc:
        translated = translate_safety_or_budget_error(exc)
        assert translated is not None
        raise translated from exc
    except FloodWaitError as exc:
        raise translate_flood_wait_http(exc) from exc
    return chat.chat_id


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.post("/groups")
    async def create(
        body: GroupCreateBody, request: Request
    ) -> dict[str, Any]:
        # Structured request summary without raw PII, phone numbers, titles, or invite links.
        logger.info(
            "group_create_request",
            path=request.url.path,
            has_external_ref=body.effective_external_ref is not None,
            has_about=bool(body.about),
            admins_count=len(body.admins),
            members_count=len(body.members),
            managers_count=len(body.managers),
            contacts_count=len(body.contacts),
            skip_reserve=body.skip_reserve,
            skip_folder=body.skip_folder,
            has_folder_name=bool(body.folder_name),
            enable_topics=body.enable_topics,
            topics_layout=body.topics_layout,
            create_invite_link=body.create_invite_link,
            invite_only=body.invite_only,
            has_telegram_id=body.effective_telegram_id is not None,
        )
        config = request.app.state.config
        backend, folder_backend = _backends_or_503(request)
        store = _store_or_503(request)

        # Refuse up front when folder placement is requested but the folder
        # backend isn't ready. Without this guard the supergroup is created on
        # Telegram first, then `create_group` raises FolderPeerFailureError,
        # leaving an orphan group behind on every unauthorized request.
        if not body.skip_folder and folder_backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Telegram folder backend is not available; "
                    "set skip_folder=true to create the group without folder placement"
                ),
            )

        domain_request = GroupCreateRequest(
            title=body.title,
            external_ref=body.effective_external_ref,
            about=body.about,
            admins=body.admins,
            members=body.members,
            managers=body.managers,
            contacts=[
                ContactSpec(phone=c.phone, name=c.name) for c in body.contacts
            ],
            reserve_admins=body.reserve_admins,
            reserve_members=body.reserve_members,
            skip_reserve=body.skip_reserve,
            enable_topics=body.enable_topics,
            topics_layout=body.topics_layout,
            create_invite_link=body.create_invite_link,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            skip_folder=body.skip_folder,
            lang=body.effective_lang,
            telegram_id=body.effective_telegram_id,
            invite_only=body.invite_only,
        )

        authorizer = build_authorizer(request, folder_backend=folder_backend)
        pacer = _build_group_pacer(request)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None)
        try:
            result, op = await create_group(
                backend=backend,
                folder_backend=folder_backend,
                store=store,
                config=config.telegram,
                request=domain_request,
                plugins=request.app.state.plugin_registry,
                authorizer=authorizer,
                pacer=pacer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (InviteOnlyViolationError, BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_rate_limited_error(exc) from exc
        except GroupCreatePending as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "pending", "message": str(exc)},
            ) from exc
        except GroupCreateNeedsReview as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": "needs_review", "message": str(exc)},
            ) from exc
        except GroupCreateFailed as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "previous_attempt_failed", "message": str(exc)},
            ) from exc
        except FolderError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "folder_error", "message": str(exc)},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        payload = result.to_dict()
        payload["operation_id"] = op.id
        payload["operation_status"] = op.status.value
        return payload

    @router.post("/groups/layout")
    async def set_layout(
        body: LayoutSetBody, request: Request
    ) -> dict[str, Any]:
        backend, folder_backend = _backends_or_503(request)
        store = _store_or_503(request)

        domain_request = LayoutSetRequest(
            telegram_chat_id=body.chat_id,
            layout=body.layout,
        )
        authorizer = build_authorizer(request, folder_backend=folder_backend)
        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None)

        try:
            result, op = await set_topics_layout(
                backend=backend,
                store=store,
                request=domain_request,
                authorizer=authorizer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except GroupLayoutSetPending as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "pending", "message": str(exc)},
            ) from exc
        except GroupLayoutSetNeedsReview as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": "needs_review", "message": str(exc)},
            ) from exc
        except GroupLayoutSetFailed as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "previous_attempt_failed", "message": str(exc)},
            ) from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        payload = result.to_dict()
        payload["operation_id"] = op.id
        payload["operation_status"] = op.status.value
        return payload

    @router.get("/groups/layout")
    async def get_layout(
        request: Request,
        chat_id: int = Query(...),
    ) -> dict[str, Any]:
        backend, folder_backend = _backends_or_503(request)
        authorizer = build_authorizer(request, folder_backend=folder_backend)
        try:
            layout = await get_topics_layout(
                backend=backend,
                telegram_chat_id=chat_id,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        return {"chat_id": chat_id, "layout": layout}

    @router.post("/groups/backfill-admins")
    async def backfill_admins(
        body: BackfillAdminsBody, request: Request
    ) -> dict[str, Any]:
        config = request.app.state.config
        backend, folder_backend = _backends_or_503(request)
        store = getattr(request.app.state, "operation_store", None)
        if body.chat_ids is None and store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Operation store is not configured",
            )
        member_list_factory = getattr(request.app.state, "member_list_backend_factory", None)
        member_list_backend = (
            member_list_factory(request) if member_list_factory is not None else None
        )
        authorizer = build_authorizer(request, folder_backend=folder_backend)
        pacer = _build_member_pacer(request)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None)
        eff_step_delay, eff_group_delay = _bound_backfill_delays(
            request,
            dry_run=body.dry_run,
            step_delay_seconds=body.step_delay_seconds,
            group_delay_seconds=body.group_delay_seconds,
            pacer=pacer,
            tg_config=config.telegram,
        )
        domain_request = BackfillReserveAdminsRequest(
            reserve_admins=body.reserve_admins,
            chat_ids=body.chat_ids,
            dry_run=body.dry_run,
            step_delay_seconds=eff_step_delay,
            group_delay_seconds=eff_group_delay,
            jitter_ratio=body.jitter_ratio,
            rank=body.rank,
        )
        try:
            result = await backfill_reserve_admins(
                backend=backend,
                config=config.telegram,
                store=store,
                member_list_backend=member_list_backend,
                request=domain_request,
                authorizer=authorizer,
                pacer=pacer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return result.to_dict()

    @router.post("/groups/backfill-bots")
    async def backfill_bots(
        body: BackfillBotsBody, request: Request
    ) -> dict[str, Any]:
        config = request.app.state.config
        backend, folder_backend = _backends_or_503(request)
        store = getattr(request.app.state, "operation_store", None)
        if body.chat_ids is None and store is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Operation store is not configured",
            )
        member_list_factory = getattr(request.app.state, "member_list_backend_factory", None)
        member_list_backend = (
            member_list_factory(request) if member_list_factory is not None else None
        )
        authorizer = build_authorizer(request, folder_backend=folder_backend)
        pacer = _build_member_pacer(request)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None)
        eff_step_delay, eff_group_delay = _bound_backfill_delays(
            request,
            dry_run=body.dry_run,
            step_delay_seconds=body.step_delay_seconds,
            group_delay_seconds=body.group_delay_seconds,
            pacer=pacer,
            tg_config=config.telegram,
        )
        domain_request = BackfillReserveBotsRequest(
            reserve_bots=body.reserve_bots,
            chat_ids=body.chat_ids,
            dry_run=body.dry_run,
            step_delay_seconds=eff_step_delay,
            group_delay_seconds=eff_group_delay,
            jitter_ratio=body.jitter_ratio,
            as_admin=body.as_admin,
            rank=body.rank,
        )
        try:
            result = await backfill_reserve_bots(
                backend=backend,
                config=config.telegram,
                store=store,
                member_list_backend=member_list_backend,
                request=domain_request,
                authorizer=authorizer,
                pacer=pacer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        return result.to_dict()

    @router.post("/groups/rename")
    async def rename(body: GroupRenameBody, request: Request) -> dict[str, Any]:
        # Reuse the existing group backend factory: rename is a thin WRITE op on
        # the supergroup, so no dedicated rename backend is warranted.
        backend, folder_backend = _backends_or_503(request)
        store = _store_or_503(request)
        chat_id = await _resolve_rename_chat_id(body, request)

        domain_request = GroupRenameRequest(
            telegram_chat_id=chat_id,
            new_title=body.new_title,
            reason=body.reason,
        )

        authorizer = build_authorizer(request, folder_backend=folder_backend)
        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None)
        try:
            result, op = await rename_group(
                backend=backend,
                store=store,
                request=domain_request,
                authorizer=authorizer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except GroupRenamePending as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "pending", "message": str(exc)},
            ) from exc
        except GroupRenameNeedsReview as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": "needs_review", "message": str(exc)},
            ) from exc
        except GroupRenameFailed as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "previous_attempt_failed", "message": str(exc)},
            ) from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        payload = result.to_dict()
        payload["operation_id"] = op.id
        payload["operation_status"] = op.status.value
        return payload

    return router

"""HTTP routes for group membership operations."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from telegram_assistant.access import AccessDenied, AccessLevel, Authorizer
from telegram_assistant.folders import FolderBackend
from telegram_assistant.groups.service import InviteOnlyViolationError
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolve_entity_chat_id,
    translate_access_error,
    translate_flood_wait_http,
    translate_safety_or_budget_error,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.http_api.topics import _resolve_chat_id_generic
from telegram_assistant.members import (
    DEFAULT_MEMBER_LIST_LIMIT,
    BulkMemberAddFailed,
    BulkMemberAddNeedsReview,
    BulkMemberAddPending,
    BulkMemberAddRequest,
    BulkMemberItem,
    BulkMemberRemoveFailed,
    BulkMemberRemoveItem,
    BulkMemberRemoveNeedsReview,
    BulkMemberRemovePending,
    BulkMemberRemoveRequest,
    MemberAddBackend,
    MemberListBackend,
    MemberNotPresentError,
    MemberPrivacyError,
    MemberRemoveBackend,
    ProtectedAccountError,
    bulk_add_members,
    bulk_remove_members,
    list_members,
    protected_user_set,
)
from telegram_assistant.members.service import (
    check_protected_member,
    demote_member,
    promote_member,
    restrict_member,
    set_member_rank,
    unban_member,
)
from telegram_assistant.messages.pacing import Pacer
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    BudgetExceededError,
)
from telegram_assistant.worker.queue import FloodWaitError, WorkerQueue


class BulkMemberItemBody(BaseModel):
    user: str = Field(..., min_length=1)
    role: str = Field(default="member")
    add_admins: bool = False
    rank: str = "admin"


class BulkMemberAddBody(BaseModel):
    items: list[BulkMemberItemBody] = Field(..., min_length=1)
    continue_on_error: bool = True
    operation_id: str | None = None
    invite_only: bool | None = None
    invite_link: str | None = None
    invite_link_fallback: bool = False


class _MemberModerationBaseBody(BaseModel):
    chat_id: int | None = None
    telegram_chat_id: int | None = None
    chat_name: str | None = None
    entity: str | int | None = None
    folder_name: str | None = None
    folder_id: int | None = None
    user: str = Field(..., min_length=1)
    dry_run: bool = False

    @property
    def effective_chat_id(self) -> int | None:
        return self.telegram_chat_id if self.telegram_chat_id is not None else self.chat_id

    @model_validator(mode="after")
    def _validate_target(self) -> _MemberModerationBaseBody:
        if (
            self.chat_id is not None
            and self.telegram_chat_id is not None
            and self.chat_id != self.telegram_chat_id
        ):
            raise ValueError("provide either chat_id or telegram_chat_id, not both")
        refs = sum(
            [
                self.effective_chat_id is not None,
                self.chat_name is not None,
                self.entity is not None,
            ]
        )
        if refs != 1:
            raise ValueError("provide exactly one of chat_id, chat_name, or entity")
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class MemberPromoteBody(_MemberModerationBaseBody):
    model_config = ConfigDict(extra="forbid")
    change_info: bool = True
    post_messages: bool = False
    edit_messages: bool = False
    delete_messages: bool = True
    ban_users: bool = True
    invite_users: bool = True
    pin_messages: bool = True
    manage_topics: bool = True
    manage_call: bool = True
    add_admins: bool = False
    anonymous: bool = False
    other: bool = True
    post_stories: bool = False
    edit_stories: bool = False
    delete_stories: bool = False
    manage_direct_messages: bool = False
    manage_ranks: bool = False
    manage_linked_peers: bool = False
    manage_welcome_messages: bool = False
    rank: str = "admin"
    force: bool = False


class MemberDemoteBody(_MemberModerationBaseBody):
    rank: str = ""
    force: bool = False


_RESTRICT_POLARITY_DESC = (
    "If True, RESTRICT/FORBID this permission "
    "(opposite of chats default-rights allow_* flags)."
)


class MemberRestrictBody(_MemberModerationBaseBody):
    model_config = ConfigDict(extra="forbid")
    until_date: datetime | int | None = None
    restrict_send_messages: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_send_media: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_send_stickers: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_send_gifs: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_send_games: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_send_inline: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_embed_links: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_send_polls: bool = Field(default=True, description=_RESTRICT_POLARITY_DESC)
    restrict_change_info: bool = Field(default=False, description=_RESTRICT_POLARITY_DESC)
    restrict_invite_users: bool = Field(default=False, description=_RESTRICT_POLARITY_DESC)
    restrict_pin_messages: bool = Field(default=False, description=_RESTRICT_POLARITY_DESC)
    restrict_manage_topics: bool = Field(default=False, description=_RESTRICT_POLARITY_DESC)
    restrict_send_photos: bool | None = Field(default=None, description=_RESTRICT_POLARITY_DESC)
    restrict_send_videos: bool | None = Field(default=None, description=_RESTRICT_POLARITY_DESC)
    restrict_send_roundvideos: bool | None = Field(default=None, description=_RESTRICT_POLARITY_DESC)
    restrict_send_audios: bool | None = Field(default=None, description=_RESTRICT_POLARITY_DESC)
    restrict_send_voices: bool | None = Field(default=None, description=_RESTRICT_POLARITY_DESC)
    restrict_send_docs: bool | None = Field(default=None, description=_RESTRICT_POLARITY_DESC)
    restrict_send_plain: bool | None = Field(default=None, description=_RESTRICT_POLARITY_DESC)
    restrict_edit_rank: bool = Field(default=False, description=_RESTRICT_POLARITY_DESC)
    restrict_send_reactions: bool = Field(default=False, description=_RESTRICT_POLARITY_DESC)
    restrict_manage_linked_peers: bool = Field(default=False, description=_RESTRICT_POLARITY_DESC)
    force: bool = False


class MemberUnbanBody(_MemberModerationBaseBody):
    pass


class MemberSetRankBody(_MemberModerationBaseBody):
    rank: str = ""
    force: bool = False


class BulkMemberRemoveItemBody(BaseModel):
    user: str = Field(..., min_length=1)


class BulkMemberRemoveBody(BaseModel):
    items: list[BulkMemberRemoveItemBody] = Field(..., min_length=1)
    mode: str = "ban_unban"
    continue_on_error: bool = True
    operation_id: str | None = None
    force: bool = False


def _member_backend_or_503(request: Request) -> MemberAddBackend:
    factory = getattr(request.app.state, "member_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram member backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram member backend is not available",
        )
    return backend


def _member_list_backend_or_503(request: Request) -> MemberListBackend:
    factory = getattr(request.app.state, "member_list_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram member-list backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram member-list backend is not available",
        )
    return backend


def _member_remove_backend_or_503(request: Request) -> MemberRemoveBackend:
    """Resolve the remove backend, falling back to the add factory when the
    same Telethon adapter implements both protocols (the production case).
    """
    factory = getattr(request.app.state, "member_remove_backend_factory", None)
    if factory is None:
        factory = getattr(request.app.state, "member_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram member backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram member backend is not available",
        )
    return backend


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


def _extra_protected_accounts(request: Request) -> frozenset[str]:
    from telegram_assistant.telegram_client.accounts import collect_sibling_protected_accounts

    merged: set[str] = set()
    state_extra = getattr(request.app.state, "extra_protected_accounts", None)
    if state_extra:
        merged.update(str(item) for item in state_extra if item)
    config = getattr(request.app.state, "config", None)
    if (
        config is not None
        and getattr(config, "telegram", None) is not None
        and hasattr(config, "accounts")
    ):
        db_path = getattr(request.app.state, "database_path", None)
        try:
            merged.update(collect_sibling_protected_accounts(config, db_path))
        except Exception:
            pass
    return frozenset(merged)


def _protected_users_for_request(request: Request) -> set[str]:
    config = getattr(request.app.state, "config", None)
    tg_config = getattr(config, "telegram", None) if config is not None else None
    plugins = getattr(request.app.state, "plugin_registry", None)
    extra_protected = _extra_protected_accounts(request)
    if tg_config is None and plugins is None and not extra_protected:
        return set()
    return protected_user_set(
        config=tg_config,
        plugins=plugins,
        extra_protected=extra_protected or None,
    )


def _build_member_pacer(request: Request) -> Pacer | None:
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


def translate_member_error(exc: Exception) -> HTTPException | None:
    """Map member domain errors to structured HTTP responses (or ``None``)."""
    if isinstance(exc, MemberNotPresentError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": "member_not_present",
                "message": str(exc),
            },
        )
    if isinstance(exc, MemberPrivacyError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "member_privacy",
                "message": str(exc),
            },
        )
    return None


def _authorizer_for_request(request: Request) -> Authorizer:
    config = getattr(request.app.state, "config", None)
    if config is not None and getattr(config, "telegram", None) is None:
        return Authorizer(None)
    return build_authorizer(
        request, folder_backend=_folder_backend_optional(request)
    )


def _worker_queue_for_request(request: Request) -> WorkerQueue:
    store = _store_or_503(request)
    config = getattr(request.app.state, "config", None)
    tg = getattr(config, "telegram", None) if config is not None else None
    raw_inline = (
        getattr(tg, "http_max_inline_wait_seconds", 10.0) if tg is not None else 10.0
    )
    max_inline_wait = 10.0 if raw_inline is None else float(raw_inline)
    if config is None:
        return WorkerQueue(store, max_inline_wait_seconds=max_inline_wait)
    queue_cfg = getattr(config, "queue", None)
    if queue_cfg is None:
        return WorkerQueue(store, max_inline_wait_seconds=max_inline_wait)
    return WorkerQueue(
        store,
        max_parallel=getattr(queue_cfg, "max_parallel_telegram_ops", 1),
        flood_wait_safety_margin_seconds=getattr(
            queue_cfg, "flood_wait_safety_margin_seconds", 5.0
        ),
        default_retry_delay_seconds=getattr(
            queue_cfg, "default_retry_delay_seconds", 30.0
        ),
        max_inline_wait_seconds=max_inline_wait,
    )


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.get("/members/list")
    async def members_list(
        request: Request,
        chat_id: int | None = None,
        entity: str | None = None,
        limit: int = DEFAULT_MEMBER_LIST_LIMIT,
        query: str | None = None,
        filter: str = "all",
        user: str | None = None,
    ) -> dict[str, Any]:
        """List a chat's participants, or check one user's membership (READ-gated).

        Accepts either a numeric ``chat_id`` or a flexible ``entity`` reference,
        mirroring ``GET /telegram/messages/recent``. ``user`` answers membership
        for one user with a single request and is mutually exclusive with
        ``query``; ``filter`` is one of ``all``, ``admins``, ``bots``.
        """
        if (chat_id is None) == (entity is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide exactly one of chat_id or entity",
            )

        backend = _member_list_backend_or_503(request)
        if entity is not None:
            resolved_chat_id = await resolve_entity_chat_id(request, entity)
        else:
            resolved_chat_id = chat_id  # type: ignore[assignment]

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await list_members(
                backend=backend,
                chat_id=resolved_chat_id,
                limit=limit,
                query=query,
                filter=filter,
                user=user,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return {
            "telegram_chat_id": resolved_chat_id,
            "limit": limit,
            "query": query,
            "filter": filter,
            **result.to_dict(),
        }

    @router.post("/groups/{chat_id}/members/bulk-add")
    async def bulk_add(
        chat_id: int, body: BulkMemberAddBody, request: Request
    ) -> dict[str, Any]:
        backend = _member_backend_or_503(request)
        store = _store_or_503(request)
        queue = _worker_queue_for_request(request)

        try:
            domain_items = tuple(
                BulkMemberItem(
                    user=it.user,
                    role=it.role,
                    add_admins=it.add_admins,
                    rank=it.rank,
                )
                for it in body.items
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        domain_request = BulkMemberAddRequest(
            telegram_chat_id=chat_id,
            items=domain_items,
            continue_on_error=body.continue_on_error,
            operation_id=body.operation_id,
            invite_link=body.invite_link,
            invite_link_fallback=body.invite_link_fallback,
        )

        config = getattr(request.app.state, "config", None)
        tg_config = getattr(config, "telegram", None) if config is not None else None
        plugins = getattr(request.app.state, "plugin_registry", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result, op = await bulk_add_members(
                backend=backend,
                store=store,
                queue=queue,
                request=domain_request,
                authorizer=authorizer,
                config=tg_config,
                plugins=plugins,
                invite_only=body.invite_only,
                pacer=_build_member_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
                invite_link=body.invite_link,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (InviteOnlyViolationError, BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except BulkMemberAddPending as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "pending", "message": str(exc)},
            ) from exc
        except BulkMemberAddNeedsReview as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": "needs_review", "message": str(exc)},
            ) from exc
        except BulkMemberAddFailed as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "previous_attempt_failed", "message": str(exc)},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        payload = result.to_dict()
        payload["operation_status"] = op.status.value
        return payload

    @router.post("/groups/{chat_id}/members/bulk-remove")
    async def bulk_remove(
        chat_id: int, body: BulkMemberRemoveBody, request: Request
    ) -> dict[str, Any]:
        backend = _member_remove_backend_or_503(request)
        store = _store_or_503(request)
        queue = _worker_queue_for_request(request)
        authorizer = _authorizer_for_request(request)
        # Enforce WRITE authorization BEFORE checking protected accounts so an
        # unauthorized caller cannot probe protected accounts or spend RPCs.
        try:
            await authorizer.require(chat_id, AccessLevel.WRITE)
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc

        # Mirror the CLI's protected-account guard so an authenticated caller
        # can't accidentally (or deliberately) kick the reserve admins or any
        # plugin-protected service account (e.g. the Planfix bot). The caller
        # must pass `force: true` to remove protected accounts.
        if not body.force:
            protected = _protected_users_for_request(request)
            if protected:
                blocked: list[str] = []
                try:
                    for it in body.items:
                        try:
                            await check_protected_member(
                                it.user,
                                protected,
                                force=False,
                                action="remove",
                                dry_run=False,
                                backend=backend,
                            )
                        except ProtectedAccountError:
                            blocked.append(it.user)
                        except ValueError:
                            continue
                except (BudgetExceededError, AccountSafetyError) as exc:
                    translated = translate_safety_or_budget_error(exc)
                    assert translated is not None
                    raise translated from exc
                except FloodWaitError as exc:
                    raise _translate_flood_wait(exc) from exc
                if blocked:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "error": "protected_accounts",
                            "message": (
                                "refusing to remove protected accounts without "
                                "force=true"
                            ),
                            "users": blocked,
                        },
                    )

        domain_items = tuple(
            BulkMemberRemoveItem(user=it.user) for it in body.items
        )

        try:
            domain_request = BulkMemberRemoveRequest(
                telegram_chat_id=chat_id,
                items=domain_items,
                mode=body.mode,
                continue_on_error=body.continue_on_error,
                operation_id=body.operation_id,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        try:
            result, op = await bulk_remove_members(
                backend=backend,
                store=store,
                queue=queue,
                request=domain_request,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except BulkMemberRemovePending as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "pending", "message": str(exc)},
            ) from exc
        except BulkMemberRemoveNeedsReview as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": "needs_review", "message": str(exc)},
            ) from exc
        except BulkMemberRemoveFailed as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "previous_attempt_failed", "message": str(exc)},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        payload = result.to_dict()
        payload["operation_status"] = op.status.value
        return payload

    @router.post("/members/demote")
    async def demote(body: MemberDemoteBody, request: Request) -> dict[str, Any]:
        backend = _member_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        protected = _protected_users_for_request(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await demote_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                rank=body.rank,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except ProtectedAccountError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "protected_accounts",
                    "message": str(exc),
                    "users": [body.user],
                },
            ) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    @router.post("/members/restrict")
    async def restrict(body: MemberRestrictBody, request: Request) -> dict[str, Any]:
        backend = _member_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        protected = _protected_users_for_request(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await restrict_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                until_date=body.until_date,
                send_messages=body.restrict_send_messages,
                send_media=body.restrict_send_media,
                send_stickers=body.restrict_send_stickers,
                send_gifs=body.restrict_send_gifs,
                send_games=body.restrict_send_games,
                send_inline=body.restrict_send_inline,
                embed_links=body.restrict_embed_links,
                send_polls=body.restrict_send_polls,
                change_info=body.restrict_change_info,
                invite_users=body.restrict_invite_users,
                pin_messages=body.restrict_pin_messages,
                manage_topics=body.restrict_manage_topics,
                send_photos=body.restrict_send_photos,
                send_videos=body.restrict_send_videos,
                send_roundvideos=body.restrict_send_roundvideos,
                send_audios=body.restrict_send_audios,
                send_voices=body.restrict_send_voices,
                send_docs=body.restrict_send_docs,
                send_plain=body.restrict_send_plain,
                edit_rank=body.restrict_edit_rank,
                send_reactions=body.restrict_send_reactions,
                manage_linked_peers=body.restrict_manage_linked_peers,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except ProtectedAccountError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "protected_accounts",
                    "message": str(exc),
                    "users": [body.user],
                },
            ) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    @router.post("/members/unban")
    async def unban(body: MemberUnbanBody, request: Request) -> dict[str, Any]:
        backend = _member_remove_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await unban_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                dry_run=body.dry_run,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    @router.post("/members/promote")
    async def promote(body: MemberPromoteBody, request: Request) -> dict[str, Any]:
        backend = _member_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        protected = _protected_users_for_request(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await promote_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                change_info=body.change_info,
                post_messages=body.post_messages,
                edit_messages=body.edit_messages,
                delete_messages=body.delete_messages,
                ban_users=body.ban_users,
                invite_users=body.invite_users,
                pin_messages=body.pin_messages,
                manage_topics=body.manage_topics,
                manage_call=body.manage_call,
                add_admins=body.add_admins,
                anonymous=body.anonymous,
                other=body.other,
                post_stories=body.post_stories,
                edit_stories=body.edit_stories,
                delete_stories=body.delete_stories,
                manage_direct_messages=body.manage_direct_messages,
                manage_ranks=body.manage_ranks,
                manage_linked_peers=body.manage_linked_peers,
                manage_welcome_messages=body.manage_welcome_messages,
                rank=body.rank,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except ProtectedAccountError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "protected_accounts",
                    "message": str(exc),
                    "users": [body.user],
                },
            ) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    @router.post("/members/set-rank")
    async def set_rank(body: MemberSetRankBody, request: Request) -> dict[str, Any]:
        backend = _member_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        config = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        protected = _protected_users_for_request(request)
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await set_member_rank(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                rank=body.rank,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except ProtectedAccountError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "protected_accounts",
                    "message": str(exc),
                    "users": [body.user],
                },
            ) from exc
        except (MemberNotPresentError, MemberPrivacyError) as exc:
            translated = translate_member_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    return router

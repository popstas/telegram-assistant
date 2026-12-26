"""FastAPI router for bot onboarding and command-binding operations."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from telegram_assistant.access import AccessDenied
from telegram_assistant.bots import (
    BotBackend,
    add_bot_to_chat,
    bind_bot_command,
)
from telegram_assistant.bots.telethon_backend import TelethonBotBackend
from telegram_assistant.entities import AmbiguousEntityError, EntityNotFoundError
from telegram_assistant.folders import FolderBackend
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolver_optional,
    translate_access_error,
    translate_entity_error,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.http_api.groups import translate_safety_or_budget_error
from telegram_assistant.http_api.members import translate_member_error
from telegram_assistant.http_api.topics import (
    _resolve_chat_id_generic,
    _translate_topic_resolution_error,
)
from telegram_assistant.topics import (
    AmbiguousTopicNameError,
    TopicBackend,
    TopicNotFoundError,
)
from telegram_assistant.worker.queue import FloodWaitError


class _BotChatTargetBody(BaseModel):
    chat_id: int | None = None
    telegram_chat_id: int | None = None
    chat_name: str | None = None
    entity: str | int | None = None
    folder_name: str | None = None
    folder_id: int | None = None
    dry_run: bool = False

    @property
    def effective_chat_id(self) -> int | None:
        return self.telegram_chat_id if self.telegram_chat_id is not None else self.chat_id

    @model_validator(mode="after")
    def _validate_target(self) -> _BotChatTargetBody:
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


class BotAddBody(_BotChatTargetBody):
    model_config = ConfigDict(extra="forbid")
    bot: str | int
    start_param: str | None = None
    as_admin: bool = False
    change_info: bool = False
    post_messages: bool = False
    edit_messages: bool = False
    delete_messages: bool = False
    ban_users: bool = True
    invite_users: bool = True
    pin_messages: bool = True
    manage_topics: bool = True
    manage_call: bool = False
    add_admins: bool = False
    anonymous: bool = False
    other: bool = False
    post_stories: bool = False
    edit_stories: bool = False
    delete_stories: bool = False
    manage_direct_messages: bool = False
    manage_ranks: bool = False
    manage_linked_peers: bool = False
    manage_welcome_messages: bool = False
    rank: str = "bot"
    invite_only: bool | None = None


class BotBindBody(_BotChatTargetBody):
    command: str = Field(..., min_length=1)
    topic_id: int | None = None
    topic_name: str | None = None
    bot: str | None = None
    wait_seconds: float = Field(default=5.0, ge=0.0)
    cleanup: bool = False
    cleanup_delay_seconds: float = Field(default=0.0, ge=0.0)
    cleanup_jitter_ratio: float = Field(default=0.0, ge=0.0, lt=1.0)


def _bot_backend_or_503(request: Request) -> BotBackend:
    factory = getattr(request.app.state, "bot_backend_factory", None)
    if factory is not None:
        backend = factory(request)
        if backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram bot backend is not available",
            )
        return backend

    manager = getattr(request.app.state, "session_manager", None)
    client = getattr(manager, "_client", None) if manager is not None else None
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram bot backend is not configured (session may be unauthorized)",
        )
    config = getattr(request.app.state, "config", None)
    tg = getattr(config, "telegram", None) if config is not None else None
    account_id = getattr(config, "account_id", None) if config is not None else None
    quarantine_seconds = int(
        getattr(tg, "peer_flood_quarantine_seconds", 86400) or 86400
    )
    return TelethonBotBackend(
        client,
        account_id=account_id,
        peer_flood_quarantine_seconds=quarantine_seconds,
    )


def _folder_backend_optional(request: Request) -> FolderBackend | None:
    factory = getattr(request.app.state, "folder_backend_factory", None)
    if factory is None:
        return None
    return factory(request)


def _topic_backend_optional(request: Request) -> TopicBackend | None:
    factory = getattr(request.app.state, "topic_backend_factory", None)
    if factory is None:
        return None
    return factory(request)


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


def _handle_bot_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AccessDenied):
        translated = translate_access_error(exc)
        if translated is not None:
            return translated
    if isinstance(exc, (AmbiguousEntityError, EntityNotFoundError)):
        translated = translate_entity_error(exc)
        if translated is not None:
            return translated
    if isinstance(exc, (AmbiguousTopicNameError, TopicNotFoundError)):
        return _translate_topic_resolution_error(exc)
    if isinstance(exc, FloodWaitError):
        return _translate_flood_wait(exc)
    translated = translate_member_error(exc)
    if translated is not None:
        return translated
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
        prefix="/telegram/bots",
        tags=["bots"],
        dependencies=[BearerAuth],
    )

    @router.post("/add")
    async def add_bot(body: BotAddBody, request: Request) -> dict[str, Any]:
        backend = _bot_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        config = getattr(request.app.state, "config", None)
        tg_config = getattr(config, "telegram", None) if config is not None else None
        plugins = getattr(request.app.state, "plugin_registry", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        try:
            result = await add_bot_to_chat(
                resolved_chat_id,
                body.bot,
                backend=backend,
                start_param=body.start_param,
                as_admin=body.as_admin,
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
                authorizer=authorizer,
                resolver=resolver,
                config=tg_config,
                plugins=plugins,
                invite_only=body.invite_only,
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except Exception as exc:
            raise _handle_bot_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/bind")
    async def bind_command(body: BotBindBody, request: Request) -> dict[str, Any]:
        backend = _bot_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        config = getattr(request.app.state, "config", None)
        plugins = getattr(request.app.state, "plugin_registry", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(config, "account_id", None) if config is not None else None
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        resolver = resolver_optional(request)
        topic_backend = _topic_backend_optional(request)
        try:
            result = await bind_bot_command(
                resolved_chat_id,
                body.command,
                backend=backend,
                topic_id=body.topic_id,
                topic_name=body.topic_name,
                bot_ref=body.bot,
                wait_seconds=body.wait_seconds,
                cleanup=body.cleanup,
                cleanup_delay_seconds=body.cleanup_delay_seconds,
                cleanup_jitter_ratio=body.cleanup_jitter_ratio,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
                topic_backend=topic_backend,
                config=config,
                plugins=plugins,
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except Exception as exc:
            raise _handle_bot_error(exc) from exc
        return result if isinstance(result, dict) else result.to_dict()

    return router


router = build_router()

__all__ = [
    "BotAddBody",
    "BotBindBody",
    "_bot_backend_or_503",
    "build_router",
    "router",
]

"""HTTP endpoints for extended message operations (transcribe, scheduled, mark-read, poll, location, contact, sticker)."""

from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.entities import AmbiguousEntityError, EntityNotFoundError
from telegram_assistant.folders import (
    FolderError,
    TelethonFolderBackend,
    resolve_chat_in_folder,
)
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolve_entity_chat_id,
    translate_access_error,
    translate_flood_wait_http,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.messages import (
    ScheduleError,
    TelethonMessageExtrasBackend,
    TranscriptionUnavailableError,
    decode_base64_attachment,
    delete_scheduled_messages,
    list_scheduled_messages,
    make_url_downloader,
    mark_messages_read,
    resolve_schedule_at,
    send_contact,
    send_location,
    send_poll,
    send_sticker,
    transcribe_audio,
    validate_file_urls,
)
from telegram_assistant.topics import (
    AmbiguousTopicNameError,
    TopicNotFoundError,
    resolve_topic_id_by_name,
)
from telegram_assistant.topics.telethon_backend import TelethonTopicBackend
from telegram_assistant.worker.queue import FloodWaitError


class _ChatTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    telegram_chat_id: int | None = None
    chat_name: str | None = None
    entity: str | int | None = None
    folder_name: str | None = None
    folder_id: int | None = None


class TranscribeBody(_ChatTarget):
    message_id: int = Field(gt=0)


class ScheduledDeleteBody(_ChatTarget):
    message_ids: list[int] = Field(min_length=1)


class MarkReadBody(_ChatTarget):
    telegram_topic_id: int | None = None
    topic_name: str | None = None
    max_id: int | None = None
    clear_mentions: bool = False
    clear_reactions: bool = False


class PollSendBody(_ChatTarget):
    question: str = Field(min_length=1, max_length=255)
    options: list[str] = Field(min_length=2, max_length=10)
    anonymous: bool = True
    multiple_choice: bool = False
    quiz: bool = False
    correct_option: int | None = None
    solution: str | None = None
    close_period: int | None = None
    telegram_topic_id: int | None = None
    topic_name: str | None = None
    reply_to_message_id: int | None = None
    silent: bool = False
    schedule_at: datetime | None = None
    delay_seconds: int | None = None


class LocationSendBody(_ChatTarget):
    latitude: float
    longitude: float
    title: str | None = None
    address: str | None = None
    telegram_topic_id: int | None = None
    topic_name: str | None = None
    reply_to_message_id: int | None = None
    silent: bool = False
    schedule_at: datetime | None = None
    delay_seconds: int | None = None


class ContactSendBody(_ChatTarget):
    phone_number: str = Field(min_length=1)
    first_name: str = Field(min_length=1)
    last_name: str = ""
    vcard: str = ""
    telegram_topic_id: int | None = None
    topic_name: str | None = None
    reply_to_message_id: int | None = None
    silent: bool = False
    schedule_at: datetime | None = None
    delay_seconds: int | None = None


class StickerSendBody(_ChatTarget):
    file: str | None = None
    file_base64: str | None = None
    filename: str = "sticker.webp"
    file_url: str | None = None
    sticker_set: str | None = None
    index: int = 0
    emoji: str | None = None
    telegram_topic_id: int | None = None
    topic_name: str | None = None
    reply_to_message_id: int | None = None
    silent: bool = False
    schedule_at: datetime | None = None
    delay_seconds: int | None = None


_MAX_STICKER_BASE64_BYTES = 10 * 1024 * 1024
_STICKER_LOCAL_FILE_ERROR = (
    "HTTP server-local file paths are not supported; pass file_base64 with "
    "filename, file_url, or sticker_set"
)


async def _get_extras_backends(request: Request):
    override = getattr(request.app.state, "message_extras_backend", None)
    if override is not None:
        folder_backend = getattr(request.app.state, "folder_backend", None)
        topic_backend = getattr(request.app.state, "topic_backend", None)
        return override, folder_backend, topic_backend
    manager = getattr(request.app.state, "session_manager", None)
    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram session manager is not available",
        )
    client = await manager.get_client()
    if not await client.is_user_authorized():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram session is not authorized",
        )
    return (
        TelethonMessageExtrasBackend(client),
        TelethonFolderBackend(client),
        TelethonTopicBackend(client),
    )


async def _resolve_target(
    request: Request,
    *,
    telegram_chat_id: int | None,
    chat_name: str | None,
    entity: str | int | None,
    folder_name: str | None,
    folder_id: int | None,
    telegram_topic_id: int | None,
    topic_name: str | None,
    folder_backend: Any,
    topic_backend: Any,
) -> tuple[int, int | None]:
    refs = sum([telegram_chat_id is not None, chat_name is not None, entity is not None])
    if refs != 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide exactly one of telegram_chat_id, chat_name, or entity",
        )
    if entity is not None:
        chat_id = await resolve_entity_chat_id(request, entity)
    elif telegram_chat_id is not None:
        chat_id = telegram_chat_id
    else:
        if folder_backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Folder backend is not available",
            )
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=folder_name or "",
            chat_name=chat_name or "",
            folder_id=folder_id,
        )
        chat_id = chat.chat_id

    topic_id = telegram_topic_id
    if topic_id is None and topic_name is not None:
        if topic_backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Topic backend is not available",
            )
        topic_id = await resolve_topic_id_by_name(
            backend=topic_backend,
            telegram_chat_id=chat_id,
            topic_name=topic_name,
        )
    return chat_id, topic_id


def _map_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, AccessDenied):
        return translate_access_error(exc)
    if isinstance(exc, (ValueError, ScheduleError)):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, (EntityNotFoundError, TopicNotFoundError, FolderError)):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, (AmbiguousEntityError, AmbiguousTopicNameError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, TranscriptionUnavailableError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, FloodWaitError):
        return translate_flood_wait_http(exc)
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))


async def run_messages_extras_action(
    request: Request, action: str, payload: dict[str, Any]
) -> dict[str, Any]:
    try:
        if action == "send_sticker" and payload.get("file") is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_STICKER_LOCAL_FILE_ERROR,
            )
        backend, folder_backend, topic_backend = await _get_extras_backends(request)
        chat_id, topic_id = await _resolve_target(
            request,
            telegram_chat_id=payload.get("telegram_chat_id"),
            chat_name=payload.get("chat_name"),
            entity=payload.get("entity"),
            folder_name=payload.get("folder_name"),
            folder_id=payload.get("folder_id"),
            telegram_topic_id=payload.get("telegram_topic_id"),
            topic_name=payload.get("topic_name"),
            folder_backend=folder_backend,
            topic_backend=topic_backend,
        )
        authorizer = build_authorizer(request, folder_backend=folder_backend)

        if action == "transcribe":
            res = await transcribe_audio(
                backend=backend,
                chat_id=chat_id,
                message_id=int(payload["message_id"]),
                authorizer=authorizer,
            )
            return res.to_dict()

        if action == "scheduled_list":
            res = await list_scheduled_messages(
                backend=backend,
                chat_id=chat_id,
                topic_id=topic_id,
                authorizer=authorizer,
            )
            return res.to_dict()

        if action == "scheduled_delete":
            res = await delete_scheduled_messages(
                backend=backend,
                chat_id=chat_id,
                message_ids=payload["message_ids"],
                authorizer=authorizer,
            )
            return res.to_dict()

        if action == "mark_read":
            res = await mark_messages_read(
                backend=backend,
                chat_id=chat_id,
                topic_id=topic_id,
                max_id=payload.get("max_id"),
                clear_mentions=bool(payload.get("clear_mentions", False)),
                clear_reactions=bool(payload.get("clear_reactions", False)),
                authorizer=authorizer,
            )
            return res.to_dict()

        sched = resolve_schedule_at(
            schedule_at=payload.get("schedule_at"),
            delay_seconds=payload.get("delay_seconds"),
        )
        common = dict(
            backend=backend,
            chat_id=chat_id,
            topic_id=topic_id,
            reply_to_message_id=payload.get("reply_to_message_id"),
            silent=bool(payload.get("silent", False)),
            schedule_at=sched,
            authorizer=authorizer,
        )

        if action == "send_poll":
            res = await send_poll(
                question=payload["question"],
                options=payload["options"],
                anonymous=bool(payload.get("anonymous", True)),
                multiple_choice=bool(payload.get("multiple_choice", False)),
                quiz=bool(payload.get("quiz", False)),
                correct_option=payload.get("correct_option"),
                solution=payload.get("solution"),
                close_period=payload.get("close_period"),
                **common,
            )
            return res.to_dict()

        if action == "send_location":
            res = await send_location(
                latitude=float(payload["latitude"]),
                longitude=float(payload["longitude"]),
                title=payload.get("title"),
                address=payload.get("address"),
                **common,
            )
            return res.to_dict()

        if action == "send_contact":
            res = await send_contact(
                phone_number=payload["phone_number"],
                first_name=payload["first_name"],
                last_name=payload.get("last_name", ""),
                vcard=payload.get("vcard", ""),
                **common,
            )
            return res.to_dict()

        if action == "send_sticker":
            file_base64 = payload.get("file_base64")
            file_url = payload.get("file_url")
            sticker_set = payload.get("sticker_set")
            has_b64 = file_base64 is not None
            has_url = file_url is not None
            has_set = sticker_set is not None and bool(str(sticker_set).strip())
            if sum([has_b64, has_url, has_set]) != 1:
                raise ValueError(
                    "provide exactly one of file_base64, file_url, or sticker_set"
                )
            if has_b64:
                raw_filename = str(payload.get("filename") or "sticker.webp")
                data = decode_base64_attachment(
                    filename=raw_filename,
                    content_b64=str(file_base64),
                    max_bytes=_MAX_STICKER_BASE64_BYTES,
                )
                safe_name = os.path.basename(raw_filename.strip())
                if safe_name in {"", ".", ".."}:
                    raise ValueError(f"invalid sticker filename: {raw_filename!r}")
                with tempfile.TemporaryDirectory(prefix="tg-sticker-") as tmpdir:
                    dest = Path(tmpdir) / safe_name
                    dest.write_bytes(data)
                    res = await send_sticker(
                        file=str(dest),
                        sticker_set=None,
                        index=int(payload.get("index", 0)),
                        emoji=payload.get("emoji"),
                        **common,
                    )
                return res.to_dict()
            if has_url:
                url_str = str(file_url)
                validate_file_urls([url_str])
                await authorizer.require(chat_id, AccessLevel.WRITE)
                downloader = make_url_downloader(
                    fetcher=getattr(request.app.state, "attachment_fetcher", None)
                )
                downloaded_path: str | None = None
                with tempfile.TemporaryDirectory(prefix="tg-sticker-") as tmpdir:
                    try:
                        downloaded_path = await downloader(url_str)
                        dl_path = Path(downloaded_path)
                        fallback_name = os.path.basename(
                            str(payload.get("filename") or "sticker.webp").strip()
                        )
                        if fallback_name in {"", ".", ".."}:
                            fallback_name = "sticker.webp"
                        target_name = dl_path.name if dl_path.suffix else fallback_name
                        dest = Path(tmpdir) / target_name
                        shutil.move(downloaded_path, dest)
                        downloaded_path = None
                        res = await send_sticker(
                            file=str(dest),
                            sticker_set=None,
                            index=int(payload.get("index", 0)),
                            emoji=payload.get("emoji"),
                            **common,
                        )
                    finally:
                        if downloaded_path is not None:
                            with suppress(OSError):
                                os.unlink(downloaded_path)
                return res.to_dict()
            res = await send_sticker(
                file=None,
                sticker_set=sticker_set,
                index=int(payload.get("index", 0)),
                emoji=payload.get("emoji"),
                **common,
            )
            return res.to_dict()

        raise ValueError(f"Unknown message extras action: {action}")
    except Exception as exc:
        raise _map_error(exc) from exc


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.post("/messages/transcribe")
    async def transcribe(body: TranscribeBody, request: Request) -> dict[str, Any]:
        return await run_messages_extras_action(request, "transcribe", body.model_dump())

    @router.get("/messages/scheduled")
    async def scheduled_list(
        request: Request,
        telegram_chat_id: int | None = Query(None),
        chat_name: str | None = Query(None),
        entity: str | None = Query(None),
        folder_name: str | None = Query(None),
        folder_id: int | None = Query(None),
        telegram_topic_id: int | None = Query(None),
        topic_name: str | None = Query(None),
    ) -> dict[str, Any]:
        return await run_messages_extras_action(
            request,
            "scheduled_list",
            {
                "telegram_chat_id": telegram_chat_id,
                "chat_name": chat_name,
                "entity": entity,
                "folder_name": folder_name,
                "folder_id": folder_id,
                "telegram_topic_id": telegram_topic_id,
                "topic_name": topic_name,
            },
        )

    @router.delete("/messages/scheduled")
    async def scheduled_delete(
        body: ScheduledDeleteBody, request: Request
    ) -> dict[str, Any]:
        return await run_messages_extras_action(
            request, "scheduled_delete", body.model_dump()
        )

    @router.post("/messages/mark-read")
    async def mark_read(body: MarkReadBody, request: Request) -> dict[str, Any]:
        return await run_messages_extras_action(request, "mark_read", body.model_dump())

    @router.post("/messages/poll")
    async def poll(body: PollSendBody, request: Request) -> dict[str, Any]:
        return await run_messages_extras_action(request, "send_poll", body.model_dump())

    @router.post("/messages/location")
    async def location(body: LocationSendBody, request: Request) -> dict[str, Any]:
        return await run_messages_extras_action(
            request, "send_location", body.model_dump()
        )

    @router.post("/messages/contact")
    async def contact(body: ContactSendBody, request: Request) -> dict[str, Any]:
        return await run_messages_extras_action(
            request, "send_contact", body.model_dump()
        )

    @router.post("/messages/sticker")
    async def sticker(body: StickerSendBody, request: Request) -> dict[str, Any]:
        return await run_messages_extras_action(
            request, "send_sticker", body.model_dump()
        )

    return router

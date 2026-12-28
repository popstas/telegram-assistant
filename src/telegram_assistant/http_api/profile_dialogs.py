"""Authenticated account profile and recent-dialog HTTP endpoints."""

import os
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.account_operations import (
    delete_profile_photo,
    get_profile,
    recent_dialogs,
    set_profile_photo,
    set_username,
    update_profile,
)
from telegram_assistant.folders import TelethonFolderBackend
from telegram_assistant.http_api.access import (
    build_authorizer,
    translate_access_error,
    translate_flood_wait_http,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.http_api.stories import require_account_level_access
from telegram_assistant.messages import decode_base64_attachment
from telegram_assistant.worker.queue import FloodWaitError

_PROFILE_ACTION_ACCESS_LEVEL: dict[str, AccessLevel] = {
    "get": AccessLevel.READ,
    "username": AccessLevel.WRITE,
    "update": AccessLevel.WRITE,
    "set_photo": AccessLevel.WRITE,
    "delete_photo": AccessLevel.DELETE,
}

_PROFILE_PHOTO_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
_PROFILE_VIDEO_EXTENSIONS = frozenset({".mp4"})
_MAX_PROFILE_PHOTO_BYTES = 10 * 1024 * 1024
_MAX_PROFILE_VIDEO_BYTES = 20 * 1024 * 1024
_PROFILE_LOCAL_FILE_ERROR = (
    "HTTP server-local file paths are not supported; pass file_base64 with filename"
)


class UsernameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=33)
    dry_run: bool = False


class ProfileUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first_name: str | None = None
    last_name: str | None = None
    about: str | None = None
    dry_run: bool = False


class ProfilePhotoSetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: str | None = None
    file_base64: str | None = None
    filename: str = "profile_photo.jpg"
    video: bool = False
    video_start_ts: float | None = None
    dry_run: bool = False


class ProfilePhotoDeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    all_photos: bool = False
    dry_run: bool = False


def _decode_profile_photo_payload(
    *,
    file_base64: Any,
    filename: str,
    video: bool,
) -> tuple[bytes, str]:
    clean_name = os.path.basename((filename or "").strip())
    if not clean_name:
        raise ValueError("profile photo filename must not be empty")
    ext = Path(clean_name).suffix.lower()
    allowed = _PROFILE_VIDEO_EXTENSIONS if video else _PROFILE_PHOTO_EXTENSIONS
    if ext not in allowed:
        kind = "profile video" if video else "profile photo"
        raise ValueError(
            f"{kind} must use one of extensions {sorted(allowed)}, got {ext or '(none)'}"
        )
    if not isinstance(file_base64, str) or not file_base64.strip():
        raise ValueError("file_base64 must be a non-empty base64 string")
    max_bytes = _MAX_PROFILE_VIDEO_BYTES if video else _MAX_PROFILE_PHOTO_BYTES
    data = decode_base64_attachment(
        filename=clean_name,
        content_b64=file_base64,
        max_bytes=max_bytes,
    )
    return data, clean_name


async def account_action(request: Request, action: str, **kwargs: Any) -> dict:
    if action == "set_photo" and kwargs.get("file") is not None:
        raise HTTPException(
            400,
            detail={"error": "invalid_request", "message": _PROFILE_LOCAL_FILE_ERROR},
        )
    manager = request.app.state.session_manager
    if manager is None:
        raise HTTPException(503, detail={"error": "account_unavailable"})
    try:
        if action == "set_photo":
            video = bool(kwargs.get("video", False))
            raw_filename = str(kwargs.get("filename") or "profile_photo.jpg")
            client = await manager.get_client()
            if not await client.is_user_authorized():
                raise HTTPException(503, detail={"error": "account_unauthorized"})
            authorizer = build_authorizer(
                request,
                folder_backend=TelethonFolderBackend(client),
            )
            await require_account_level_access(
                request,
                authorizer=authorizer,
                client=client,
                level=_PROFILE_ACTION_ACCESS_LEVEL[action],
            )
            decoded_bytes, clean_name = _decode_profile_photo_payload(
                file_base64=kwargs.get("file_base64"),
                filename=raw_filename,
                video=video,
            )
            with tempfile.TemporaryDirectory(prefix="tg-profile-photo-") as tmpdir:
                dest = Path(tmpdir) / clean_name
                dest.write_bytes(decoded_bytes)
                result = await set_profile_photo(
                    client,
                    str(dest),
                    video=video,
                    video_start_ts=kwargs.get("video_start_ts"),
                    dry_run=bool(kwargs.get("dry_run", False)),
                )
            return {**result, "account_id": request.app.state.config.account_id}
        client = await manager.get_client()
        if not await client.is_user_authorized():
            raise HTTPException(503, detail={"error": "account_unauthorized"})
        authorizer = build_authorizer(
            request,
            folder_backend=TelethonFolderBackend(client),
        )
        required_level = _PROFILE_ACTION_ACCESS_LEVEL.get(action)
        if required_level is not None:
            await require_account_level_access(
                request,
                authorizer=authorizer,
                client=client,
                level=required_level,
            )
        if action == "get":
            result = await get_profile(client)
        elif action == "username":
            result = await set_username(client, **kwargs)
        elif action == "update":
            result = await update_profile(client, **kwargs)
        elif action == "delete_photo":
            result = await delete_profile_photo(client, **kwargs)
        else:
            result = await recent_dialogs(client, authorizer, **kwargs)
        return {**result, "account_id": request.app.state.config.account_id}
    except HTTPException:
        raise
    except AccessDenied as exc:
        translated = translate_access_error(exc)
        assert translated is not None
        raise translated from exc
    except ValueError as exc:
        raise HTTPException(400, detail={"error": "invalid_request", "message": str(exc)}) from exc
    except Exception as exc:
        name = type(exc).__name__
        if isinstance(exc, FloodWaitError) or name == "FloodWaitError":
            raise translate_flood_wait_http(exc) from exc  # type: ignore[arg-type]
        if name in {
            "UsernameOccupiedError",
            "UsernamePurchaseAvailableError",
            "UsernameInvalidError",
        }:
            status = 400 if name == "UsernameInvalidError" else 409
            raise HTTPException(status, detail={"error": name}) from exc
        if isinstance(exc, OSError):
            raise HTTPException(503, detail={"error": "account_unavailable"}) from exc
        raise


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.get("/profile")
    async def profile(request: Request):
        return await account_action(request, "get")

    @router.post("/profile/username")
    async def username(request: Request, body: UsernameBody):
        return await account_action(
            request, "username", username=body.username, dry_run=body.dry_run
        )

    @router.post("/profile/update")
    async def profile_update(request: Request, body: ProfileUpdateBody):
        return await account_action(
            request,
            "update",
            first_name=body.first_name,
            last_name=body.last_name,
            about=body.about,
            dry_run=body.dry_run,
        )

    @router.post("/profile/photo")
    async def profile_set_photo(request: Request, body: ProfilePhotoSetBody):
        return await account_action(
            request,
            "set_photo",
            file=body.file,
            file_base64=body.file_base64,
            filename=body.filename,
            video=body.video,
            video_start_ts=body.video_start_ts,
            dry_run=body.dry_run,
        )

    @router.delete("/profile/photo")
    async def profile_delete_photo(
        request: Request,
        all_photos: bool = Query(False),
        dry_run: bool = Query(False),
    ):
        return await account_action(
            request,
            "delete_photo",
            all_photos=all_photos,
            dry_run=dry_run,
        )

    @router.get("/dialogs/recent")
    async def dialogs(
        request: Request,
        limit: int = Query(10, ge=1, le=100),
        messages: int = Query(3, ge=0, le=20),
    ):
        return await account_action(request, "dialogs", limit=limit, messages=messages)

    return router

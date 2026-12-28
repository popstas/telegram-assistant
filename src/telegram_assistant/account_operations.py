"""Shared account profile and dialog operations for CLI, HTTP and MCP."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from telethon.tl.functions.account import (
    CheckUsernameRequest,
    UpdateProfileRequest,
    UpdateUsernameRequest,
)
from telethon.tl.functions.photos import (
    DeletePhotosRequest,
    GetUserPhotosRequest,
    UploadProfilePhotoRequest,
)
from telethon.tl.types import InputPhoto, InputUserSelf

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.messages import get_recent_messages
from telegram_assistant.messages.telethon_backend import TelethonMessageReadBackend
from telegram_assistant.telegram_client.errors import translate_flood_wait


def profile_payload(user: Any) -> dict[str, Any]:
    return {key: getattr(user, key, None) for key in ("id", "username", "first_name", "last_name")}


def validate_username(username: str) -> str:
    normalized = username.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", normalized):
        raise ValueError(
            "Username must be 5-32 ASCII letters, digits or underscores, starting with a letter."
        )
    return normalized


async def get_profile(client: Any) -> dict[str, Any]:
    return profile_payload(await client.get_me())


async def set_username(client: Any, username: str, *, dry_run: bool = False) -> dict[str, Any]:
    username = validate_username(username)
    current = await client.get_me()
    unchanged = (getattr(current, "username", None) or "").casefold() == username.casefold()
    if dry_run:
        if not unchanged and not await client(CheckUsernameRequest(username=username)):
            raise ValueError("Username is unavailable.")
        return {
            "status": "dry_run",
            "dry_run": True,
            "command": "profile.set_username",
            "would": "Keep the current username" if unchanged else "Update the username",
            "resolved": {"username": username, "current_username": current.username},
            "planned_actions": [] if unchanged else ["Update username"],
            "warnings": [],
        }
    if unchanged:
        return profile_payload(current)
    user = await client(UpdateUsernameRequest(username=username))
    if (getattr(user, "username", None) or "").casefold() != username.casefold():
        raise RuntimeError("Telegram did not confirm the requested username.")
    return profile_payload(user)


async def update_profile(
    client: Any,
    *,
    first_name: str | None = None,
    last_name: str | None = None,
    about: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if first_name is None and last_name is None and about is None:
        raise ValueError("Provide at least one of first_name, last_name, or about.")
    if first_name is not None:
        first_name = first_name.strip()
        if not first_name:
            raise ValueError("first_name must be non-empty.")
        if len(first_name) > 64:
            raise ValueError("first_name exceeds 64 characters.")
    if last_name is not None:
        last_name = last_name.strip()
        if len(last_name) > 64:
            raise ValueError("last_name exceeds 64 characters.")
    if about is not None:
        about = about.strip()
        if len(about) > 140:
            raise ValueError("about exceeds 140 characters.")
    current = await client.get_me()
    if dry_run:
        return {
            "status": "dry_run",
            "dry_run": True,
            "command": "profile.update",
            "would": "Update account profile fields",
            "resolved": {
                "first_name": first_name,
                "last_name": last_name,
                "about": about,
                "current": profile_payload(current),
            },
            "planned_actions": ["Update profile"],
            "warnings": [],
        }
    try:
        user = await client(
            UpdateProfileRequest(
                first_name=first_name,
                last_name=last_name,
                about=about,
            )
        )
    except Exception as exc:
        raise translate_flood_wait(exc) from exc
    payload = profile_payload(user)
    if about is not None:
        payload["about"] = about
    return payload


async def set_profile_photo(
    client: Any,
    file: str,
    *,
    video: bool = False,
    video_start_ts: float | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    cleaned = file.strip()
    if not cleaned:
        raise ValueError("Profile photo file path must be non-empty.")
    path = Path(cleaned)
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError(f"Profile photo file not found or empty: {cleaned}")
    if video_start_ts is not None and (not video or video_start_ts < 0):
        raise ValueError("video_start_ts requires video=True and must be non-negative.")
    if dry_run:
        return {
            "status": "dry_run",
            "dry_run": True,
            "command": "profile.set_photo",
            "would": "Upload new account profile video" if video else "Upload new account profile photo",
            "resolved": {
                "file": str(path),
                "video": video,
                "video_start_ts": video_start_ts,
            },
            "planned_actions": ["Upload profile photo"],
            "warnings": [],
        }
    try:
        uploaded = await client.upload_file(str(path))
        if video:
            req = UploadProfilePhotoRequest(
                video=uploaded,
                video_start_ts=video_start_ts,
            )
        else:
            req = UploadProfilePhotoRequest(file=uploaded)
        res = await client(req)
    except Exception as exc:
        raise translate_flood_wait(exc) from exc
    photo = getattr(res, "photo", None)
    return {
        "updated": True,
        "video": video,
        "photo_id": getattr(photo, "id", None),
    }


async def delete_profile_photo(
    client: Any,
    *,
    all_photos: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    try:
        photos_res = await client(
            GetUserPhotosRequest(
                user_id=InputUserSelf(),
                offset=0,
                max_id=0,
                limit=100 if all_photos else 1,
            )
        )
    except Exception as exc:
        raise translate_flood_wait(exc) from exc
    photos = list(getattr(photos_res, "photos", None) or ())
    targets = photos if all_photos else photos[:1]
    photo_ids = [int(getattr(p, "id", 0)) for p in targets]
    if dry_run:
        return {
            "status": "dry_run",
            "dry_run": True,
            "command": "profile.delete_photo",
            "would": (
                f"Delete {len(targets)} profile photo(s)"
                if targets
                else "No profile photos to delete"
            ),
            "resolved": {"all": all_photos, "photo_ids": photo_ids},
            "planned_actions": ["Delete profile photo(s)"] if targets else [],
            "warnings": [],
        }
    if not targets:
        return {"deleted": False, "deleted_count": 0, "deleted_ids": []}
    input_photos = [
        InputPhoto(
            id=p.id,
            access_hash=p.access_hash,
            file_reference=p.file_reference,
        )
        for p in targets
    ]
    try:
        await client(DeletePhotosRequest(id=input_photos))
    except Exception as exc:
        raise translate_flood_wait(exc) from exc
    return {
        "deleted": True,
        "deleted_count": len(photo_ids),
        "deleted_ids": photo_ids,
    }


async def recent_dialogs(
    client: Any, authorizer: Any, *, limit: int = 10, messages: int = 3
) -> dict[str, Any]:
    if not 1 <= limit <= 100 or not 0 <= messages <= 20:
        raise ValueError("Dialog limit must be 1-100 and messages must be 0-20.")
    backend = TelethonMessageReadBackend(client)
    dialogs = []
    scanned = 0
    async for dialog in client.iter_dialogs(limit=limit):
        scanned += 1
        if not await authorizer.allows(dialog.id, AccessLevel.READ):
            continue
        service = dialog.id == 777000
        rows = []
        try:
            if messages and not service:
                rows = await get_recent_messages(
                    backend=backend, chat_id=dialog.id, limit=messages, authorizer=authorizer
                )
        except AccessDenied:
            continue
        item = {
            "id": dialog.id,
            "name": dialog.name,
            "unread_count": dialog.unread_count,
            "messages": [row.to_dict() for row in rows],
        }
        if service:
            item["service_notifications"] = True
        dialogs.append(item)
    return {
        "dialogs": dialogs,
        "scanned": scanned,
        "returned": len(dialogs),
        "truncated": scanned == limit,
    }

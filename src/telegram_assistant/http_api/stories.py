"""HTTP endpoints for Telegram stories (list, send, delete)."""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from telegram_assistant.access import AccessDenied, AccessLevel, Authorizer
from telegram_assistant.entities import AmbiguousEntityError, EntityNotFoundError
from telegram_assistant.folders import TelethonFolderBackend
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolve_entity_chat_id,
    translate_access_error,
    translate_flood_wait_http,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.messages import (
    decode_base64_attachment,
    make_url_downloader,
    validate_file_urls,
)
from telegram_assistant.stories import (
    TelethonStoriesBackend,
    delete_stories,
    list_stories,
    send_story,
)
from telegram_assistant.worker.queue import FloodWaitError

_MAX_STORY_BASE64_BYTES = 20 * 1024 * 1024
_STORY_LOCAL_FILE_ERROR = (
    "HTTP server-local file paths are not supported; pass file_base64 with "
    "filename or file_url"
)
_ACTION_ACCESS_LEVEL: dict[str, AccessLevel] = {
    "list": AccessLevel.READ,
    "send": AccessLevel.WRITE,
    "delete": AccessLevel.DELETE,
}


class StorySendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file: str | None = None
    file_base64: str | None = None
    filename: str = "story.jpg"
    file_url: str | None = None
    caption: str | None = None
    privacy: str = "all"
    pinned: bool = False
    noforwards: bool = False
    period: int | None = None
    telegram_chat_id: int | None = None
    entity: str | int | None = None


class StoryDeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    story_ids: list[int] = Field(min_length=1)
    telegram_chat_id: int | None = None
    entity: str | int | None = None


async def _get_stories_backends(request: Request):
    override = getattr(request.app.state, "stories_backend", None)
    if override is not None:
        return override, getattr(request.app.state, "folder_backend", None)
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
    return TelethonStoriesBackend(client), TelethonFolderBackend(client)


def _read_shared_identity_user_id(db_path: Path, target_account: str) -> int | None:
    if not db_path.exists():
        return None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            row = conn.execute(
                "SELECT user_id FROM account_identities WHERE account_id = ?",
                (target_account,),
            ).fetchone()
        if row is not None:
            uid = row[0]
            if isinstance(uid, int) and not isinstance(uid, bool):
                return int(uid)
    except Exception:
        pass
    return None


def _lookup_cached_self_user_id(
    request: Request, cfg: Any, target_account: str
) -> int | None:
    runtime = getattr(request.app.state, "account_runtime", None)
    registry = getattr(runtime, "registry", None) if runtime is not None else None
    if registry is not None and callable(getattr(registry, "list_account_identities", None)):
        try:
            for row in registry.list_account_identities():
                if row.get("account_id") == target_account:
                    uid = row.get("user_id")
                    if isinstance(uid, int) and not isinstance(uid, bool):
                        return int(uid)
        except Exception:
            pass
    if cfg is not None:
        try:
            from telegram_assistant.health import default_database_path

            raw_db = getattr(request.app.state, "database_path", None)
            db_path = Path(raw_db) if raw_db is not None else default_database_path(cfg)
            uid = _read_shared_identity_user_id(db_path, target_account)
            if uid is not None:
                return uid
        except Exception:
            pass
    rate_gate = getattr(request.app.state, "rate_gate_store", None)
    if rate_gate is not None and hasattr(rate_gate, "list_account_identities"):
        try:
            for row in rate_gate.list_account_identities():
                if row.get("account_id") == target_account:
                    uid = row.get("user_id")
                    if isinstance(uid, int) and not isinstance(uid, bool):
                        return int(uid)
        except Exception:
            pass
    return None


async def _resolve_self_user_id(
    request: Request, backend: Any = None, *, client: Any = None
) -> int | None:
    cfg = getattr(request.app.state, "config", None)
    tg_cfg = getattr(cfg, "telegram", None) if cfg is not None else None
    cfg_uid = getattr(tg_cfg, "user_id", None) if tg_cfg is not None else None
    if isinstance(cfg_uid, int) and not isinstance(cfg_uid, bool):
        return int(cfg_uid)
    account_id = getattr(cfg, "account_id", None) if cfg is not None else None
    target_account = account_id or "default"
    cached_uid = await asyncio.to_thread(
        _lookup_cached_self_user_id, request, cfg, target_account
    )
    if cached_uid is not None:
        return cached_uid
    resolved_client = client if client is not None else getattr(backend, "_client", None)
    if resolved_client is None:
        manager = getattr(request.app.state, "session_manager", None)
        if manager is not None and callable(getattr(manager, "get_client", None)):
            try:
                resolved_client = await manager.get_client()
            except Exception:
                resolved_client = None
    get_me = getattr(resolved_client, "get_me", None) if resolved_client is not None else None
    if callable(get_me):
        try:
            me = await get_me()
            me_id = getattr(me, "id", None)
            if isinstance(me_id, int) and not isinstance(me_id, bool):
                return int(me_id)
        except Exception:
            pass
    return None


async def require_account_level_access(
    request: Request,
    *,
    authorizer: Authorizer,
    backend: Any = None,
    client: Any = None,
    level: AccessLevel,
) -> None:
    if not authorizer.enabled:
        return
    self_uid = await _resolve_self_user_id(request, backend, client=client)
    if self_uid is not None:
        await authorizer.require(self_uid, level)
        return
    # Self user ID could not be determined; under an active deny-by-default
    # access policy, only an explicit wildcard `all: true` rule granting
    # `level` can authorize account-level operations.
    cfg = getattr(request.app.state, "config", None)
    access = getattr(getattr(cfg, "telegram", None), "access", None)
    default_caps: set[AccessLevel] = set()
    if access is not None:
        for rule in access.rules:
            if rule.all:
                for perm in rule.effective_permissions:
                    default_caps.add(AccessLevel[perm.upper()])
    if level not in default_caps:
        raise AccessDenied(
            chat_ref="self",
            required_level=level,
            granted_caps=default_caps,
            matched_rule="all" if default_caps else None,
        )


async def _require_story_access(
    request: Request,
    *,
    authorizer: Authorizer,
    backend: Any,
    peer_id: int | None,
    level: AccessLevel,
) -> None:
    if not authorizer.enabled:
        return
    if peer_id is not None:
        await authorizer.require(peer_id, level)
        return
    await require_account_level_access(
        request,
        authorizer=authorizer,
        backend=backend,
        level=level,
    )


async def _resolve_peer(
    request: Request,
    *,
    telegram_chat_id: int | None,
    entity: str | int | None,
) -> int | None:
    if telegram_chat_id is not None and entity is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide at most one of telegram_chat_id or entity",
        )
    if entity is not None:
        if isinstance(entity, str) and not entity.strip():
            return None
        return await resolve_entity_chat_id(request, entity)
    return telegram_chat_id


async def run_stories_action(
    request: Request,
    action: str,
    payload: dict[str, Any],
    *,
    before_mutate: Callable[[int | None, Any], Awaitable[None] | None] | None = None,
) -> dict[str, Any]:
    try:
        required_level = _ACTION_ACCESS_LEVEL.get(action)
        if required_level is None:
            raise ValueError(f"Unknown stories action: {action}")
        if action == "send" and payload.get("file") is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_STORY_LOCAL_FILE_ERROR,
            )
        backend, folder_backend = await _get_stories_backends(request)
        peer_id = await _resolve_peer(
            request,
            telegram_chat_id=payload.get("telegram_chat_id"),
            entity=payload.get("entity"),
        )
        if before_mutate is not None:
            hook_res = before_mutate(peer_id, backend)
            if inspect.isawaitable(hook_res):
                await hook_res
        authorizer = build_authorizer(request, folder_backend=folder_backend)
        await _require_story_access(
            request,
            authorizer=authorizer,
            backend=backend,
            peer_id=peer_id,
            level=required_level,
        )

        if action == "list":
            res = await list_stories(
                backend=backend, peer_id=peer_id, authorizer=authorizer
            )
            return res.to_dict()
        if action == "send":
            file_base64 = payload.get("file_base64")
            file_url = payload.get("file_url")
            has_b64 = file_base64 is not None
            has_url = file_url is not None
            if sum([has_b64, has_url]) != 1:
                raise ValueError("provide exactly one of file_base64 or file_url")
            if has_b64:
                raw_filename = str(payload.get("filename") or "story.jpg")
                data = decode_base64_attachment(
                    filename=raw_filename,
                    content_b64=str(file_base64),
                    max_bytes=_MAX_STORY_BASE64_BYTES,
                )
                safe_name = os.path.basename(raw_filename.strip())
                if safe_name in {"", ".", ".."}:
                    raise ValueError(f"invalid story filename: {raw_filename!r}")
                with tempfile.TemporaryDirectory(prefix="tg-story-") as tmpdir:
                    dest = Path(tmpdir) / safe_name
                    dest.write_bytes(data)
                    res = await send_story(
                        backend=backend,
                        file=str(dest),
                        peer_id=peer_id,
                        caption=payload.get("caption"),
                        privacy=payload.get("privacy", "all"),
                        pinned=bool(payload.get("pinned", False)),
                        noforwards=bool(payload.get("noforwards", False)),
                        period=payload.get("period"),
                        authorizer=authorizer,
                    )
                return res.to_dict()
            url_str = str(file_url)
            validate_file_urls([url_str])
            downloader = make_url_downloader(
                fetcher=getattr(request.app.state, "attachment_fetcher", None)
            )
            downloaded_path: str | None = None
            with tempfile.TemporaryDirectory(prefix="tg-story-") as tmpdir:
                try:
                    downloaded_path = await downloader(url_str)
                    dl_path = Path(downloaded_path)
                    fallback_name = os.path.basename(
                        str(payload.get("filename") or "story.jpg").strip()
                    )
                    if fallback_name in {"", ".", ".."}:
                        fallback_name = "story.jpg"
                    target_name = dl_path.name if dl_path.suffix else fallback_name
                    dest = Path(tmpdir) / target_name
                    shutil.move(downloaded_path, dest)
                    downloaded_path = None
                    res = await send_story(
                        backend=backend,
                        file=str(dest),
                        peer_id=peer_id,
                        caption=payload.get("caption"),
                        privacy=payload.get("privacy", "all"),
                        pinned=bool(payload.get("pinned", False)),
                        noforwards=bool(payload.get("noforwards", False)),
                        period=payload.get("period"),
                        authorizer=authorizer,
                    )
                finally:
                    if downloaded_path is not None:
                        with suppress(OSError):
                            os.unlink(downloaded_path)
            return res.to_dict()
        if action == "delete":
            res = await delete_stories(
                backend=backend,
                story_ids=payload["story_ids"],
                peer_id=peer_id,
                authorizer=authorizer,
            )
            return res.to_dict()
        raise ValueError(f"Unknown stories action: {action}")
    except HTTPException:
        raise
    except AccessDenied as exc:
        raise translate_access_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except EntityNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AmbiguousEntityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except FloodWaitError as exc:
        raise translate_flood_wait_http(exc) from exc


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.get("/stories")
    async def stories_list_endpoint(
        request: Request,
        telegram_chat_id: int | None = Query(None),
        entity: str | None = Query(None),
    ) -> dict[str, Any]:
        return await run_stories_action(
            request,
            "list",
            {"telegram_chat_id": telegram_chat_id, "entity": entity},
        )

    @router.post("/stories/send")
    async def stories_send_endpoint(
        body: StorySendBody, request: Request
    ) -> dict[str, Any]:
        return await run_stories_action(request, "send", body.model_dump())

    @router.delete("/stories")
    async def stories_delete_endpoint(
        body: StoryDeleteBody, request: Request
    ) -> dict[str, Any]:
        return await run_stories_action(request, "delete", body.model_dump())

    return router

"""HTTP routes for chat-folder inspection and chat-into-folder placement."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.folders import (
    AmbiguousChatNameError,
    ChatNotFoundError,
    EmptyFolderError,
    FolderBackend,
    FolderIdMismatchError,
    FolderNotFoundError,
    FolderPeerFailureError,
    add_chat_to_folder,
    folder_unread,
    inspect_folder,
    remove_chat_from_folder,
    resolve_chat_in_folder,
)
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolve_entity_chat_id,
    translate_access_error,
    translate_flood_wait_http,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.worker.queue import FloodWaitError


class AddChatRequest(BaseModel):
    chat_id: int | None = None
    chat_name: str | None = None
    entity: str | int | None = None
    folder_id: int | None = Field(
        default=None,
        description="Optional cross-check against the resolved folder id.",
    )

    @model_validator(mode="after")
    def _exactly_one_chat_ref(self) -> AddChatRequest:
        refs = sum(
            [self.chat_id is not None, self.chat_name is not None, self.entity is not None]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of chat_id, chat_name, or entity"
            )
        return self


def _backend_or_503(request: Request) -> FolderBackend:
    factory = getattr(request.app.state, "folder_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram folder backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram folder backend is not available",
        )
    return backend


def _translate_folder_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FolderNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, EmptyFolderError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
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
    if isinstance(exc, FolderPeerFailureError):
        # The worker layer would persist this as needs_review; HTTP callers
        # need to see that the change didn't take effect.
        return HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"error": "needs_review", "message": str(exc)},
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
    )


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.get("/folders/{folder_name}")
    async def inspect(
        folder_name: str,
        request: Request,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        backend = _backend_or_503(request)
        # Listing a folder discloses every chat id/title in it, so it needs the
        # same READ gate the MCP `telegram_folders_inspect` tool applies —
        # otherwise a deny-by-default policy is enforced on one remote surface
        # and bypassed on the other.
        authorizer = build_authorizer(request, folder_backend=backend)
        try:
            # Resolve first, then gate on the folder's *own* id: the caller need
            # not repeat `folder_id`, so gating on the request value would make a
            # `folder_id:` rule unable to grant an inspect by name. Nothing is
            # disclosed before the check — only the snapshot's own identity is
            # used to run it.
            try:
                snapshot = await inspect_folder(
                    backend, folder_name=folder_name, folder_id=folder_id
                )
            except (FolderNotFoundError, FolderIdMismatchError):
                # A resolution failure must not outrank the denial: reporting
                # 404 before the gate would let an ungranted caller enumerate
                # which folder titles exist (404 = absent, 403 = present), and
                # spend a dialog-filter RPC per probe. Gate on the requested
                # *name* only — the request's `folder_id` is unverified input
                # here, and nothing proved it belongs to this name, so honouring
                # a `folder_id:` rule for it would hand back exactly the
                # 404/409 distinction (and the mismatch message's real ids) the
                # fence exists to withhold: READ on one folder id would unlock
                # probing every other title with `?folder_id=<granted id>`.
                await authorizer.require_folder(folder_name, AccessLevel.READ)
                raise
            await authorizer.require_folder(
                snapshot.folder_name,
                AccessLevel.READ,
                folder_id=snapshot.folder_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except Exception as exc:
            raise _translate_folder_error(exc) from exc
        return snapshot.to_dict()

    @router.get("/folders/{folder_name}/unread")
    async def unread(
        folder_name: str,
        request: Request,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        backend = _backend_or_503(request)
        unread_factory = getattr(request.app.state, "folder_unread_backend_factory", None)
        unread_backend: Any = unread_factory(request) if unread_factory is not None else backend
        if unread_backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram folder backend is not available",
            )
        authorizer = build_authorizer(request, folder_backend=backend)
        try:
            try:
                snapshot = await folder_unread(
                    unread_backend,
                    folder_name=folder_name,
                    folder_id=folder_id,
                )
            except (FolderNotFoundError, FolderIdMismatchError):
                await authorizer.require_folder(folder_name, AccessLevel.READ)
                raise
            await authorizer.require_folder(
                snapshot.folder_name,
                AccessLevel.READ,
                folder_id=snapshot.folder_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except Exception as exc:
            raise _translate_folder_error(exc) from exc
        return snapshot.to_dict()

    @router.post("/folders/{folder_name}/chats")
    async def add_chat(
        folder_name: str,
        body: AddChatRequest,
        request: Request,
    ) -> dict[str, Any]:
        backend = _backend_or_503(request)
        if body.entity is not None:
            chat_ref: str | int = await resolve_entity_chat_id(request, body.entity)
        elif body.chat_id is not None:
            chat_ref = body.chat_id
        else:
            chat_ref = None  # type: ignore[assignment]
        authorizer = build_authorizer(request, folder_backend=backend)
        try:
            if chat_ref is None:
                # chat_name -> chat_id via folder membership lookup
                try:
                    resolved = await resolve_chat_in_folder(
                        backend,
                        folder_name=folder_name,
                        chat_name=body.chat_name or "",
                        folder_id=body.folder_id,
                    )
                except (FolderNotFoundError, FolderIdMismatchError):
                    await authorizer.require_folder(folder_name, AccessLevel.WRITE)
                    raise
                except (ChatNotFoundError, AmbiguousChatNameError):
                    snapshot = await inspect_folder(
                        backend, folder_name=folder_name, folder_id=body.folder_id
                    )
                    await authorizer.require_folder(
                        snapshot.folder_name,
                        AccessLevel.WRITE,
                        folder_id=snapshot.folder_id,
                    )
                    raise
                chat_ref = resolved.chat_id
            result = await add_chat_to_folder(
                backend,
                folder_name=folder_name,
                chat_ref=chat_ref,
                folder_id=body.folder_id,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise _translate_folder_error(exc) from exc
        return result

    @router.delete("/folders/{folder_name}/chats")
    async def remove_chat(
        folder_name: str,
        body: AddChatRequest,
        request: Request,
    ) -> dict[str, Any]:
        backend = _backend_or_503(request)
        if body.entity is not None:
            chat_ref: str | int = await resolve_entity_chat_id(request, body.entity)
        elif body.chat_id is not None:
            chat_ref = body.chat_id
        else:
            chat_ref = None  # type: ignore[assignment]
        authorizer = build_authorizer(request, folder_backend=backend)
        try:
            if chat_ref is None:
                # chat_name -> chat_id via folder membership lookup
                try:
                    resolved = await resolve_chat_in_folder(
                        backend,
                        folder_name=folder_name,
                        chat_name=body.chat_name or "",
                        folder_id=body.folder_id,
                    )
                except (FolderNotFoundError, FolderIdMismatchError):
                    await authorizer.require_folder(folder_name, AccessLevel.WRITE)
                    raise
                except (ChatNotFoundError, AmbiguousChatNameError):
                    snapshot = await inspect_folder(
                        backend, folder_name=folder_name, folder_id=body.folder_id
                    )
                    await authorizer.require_folder(
                        snapshot.folder_name,
                        AccessLevel.WRITE,
                        folder_id=snapshot.folder_id,
                    )
                    raise
                chat_ref = resolved.chat_id
            result = await remove_chat_from_folder(
                backend,
                folder_name=folder_name,
                chat_ref=chat_ref,
                folder_id=body.folder_id,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise _translate_folder_error(exc) from exc
        return result

    return router

"""Authenticated account profile and recent-dialog HTTP endpoints."""

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from telegram_assistant.account_operations import get_profile, recent_dialogs, set_username
from telegram_assistant.folders import TelethonFolderBackend
from telegram_assistant.http_api.access import build_authorizer
from telegram_assistant.http_api.auth import BearerAuth


class UsernameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=33)
    dry_run: bool = False


async def account_action(request: Request, action: str, **kwargs: Any) -> dict:
    manager = request.app.state.session_manager
    if manager is None:
        raise HTTPException(503, detail={"error": "account_unavailable"})
    try:
        client = await manager.get_client()
        if not await client.is_user_authorized():
            raise HTTPException(503, detail={"error": "account_unauthorized"})
        if action == "get":
            result = await get_profile(client)
        elif action == "username":
            result = await set_username(client, **kwargs)
        else:
            authorizer = build_authorizer(
                request,
                folder_backend=TelethonFolderBackend(client),
            )
            result = await recent_dialogs(client, authorizer, **kwargs)
        return {**result, "account_id": request.app.state.config.account_id}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(400, detail={"error": "invalid_request", "message": str(exc)}) from exc
    except Exception as exc:
        name = type(exc).__name__
        if name in {
            "UsernameOccupiedError",
            "UsernamePurchaseAvailableError",
            "UsernameInvalidError",
            "FloodWaitError",
        }:
            status = 400 if name == "UsernameInvalidError" else 409
            detail = {"error": name}
            if name == "FloodWaitError":
                status = 429
                detail["retry_after_seconds"] = exc.seconds
            raise HTTPException(status, detail=detail) from exc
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

    @router.get("/dialogs/recent")
    async def dialogs(
        request: Request,
        limit: int = Query(10, ge=1, le=100),
        messages: int = Query(3, ge=0, le=20),
    ):
        return await account_action(request, "dialogs", limit=limit, messages=messages)

    return router

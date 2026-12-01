"""Bearer-protected local watcher diagnostics, pull/SSE event streams, cursors, and webhook outbox."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.access.service import _canonical_chat_id
from telegram_assistant.health import default_database_path
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.watcher import (
    WatcherAccessUnavailable,
    WatcherStore,
    _policy_allows_unresolved_deletes,
    _resolve_folder_chat_ids,
    _resolve_profile,
    access_fingerprint,
    ensure_account_read_authorizer,
    get_event_bus,
    kind_matches,
    read_authorized_events,
)


class ConsumerAckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    last_event_id: int = Field(..., ge=0)
    filters: dict[str, Any] | None = None


def _build_store(request: Request) -> WatcherStore:
    config = request.app.state.config
    path = request.app.state.database_path or default_database_path(config)
    watcher_cfg = config.watcher
    return WatcherStore(
        path,
        retain=watcher_cfg.retain_event_count,
        retain_days=getattr(watcher_cfg, "retain_days", 30),
        enable_fts=getattr(watcher_cfg, "enable_fts", False),
    )


def _format_sse_event(event: dict[str, Any]) -> str:
    wire = {k: v for k, v in event.items() if k != "policy_fingerprint"}
    payload = json.dumps(wire, ensure_ascii=False, sort_keys=True)
    event_id = wire.get("id", "")
    kind = wire.get("kind", "message")
    return f"id: {event_id}\nevent: {kind}\ndata: {payload}\n\n"


def _event_matches_live_filters(
    event: dict[str, Any],
    *,
    account_id: str | None,
    chat_id: int | None,
    topic_id: int | None,
    folder_chat_ids: set[int] | None,
    kinds: list[str] | None,
    include_duplicates: bool,
) -> bool:
    if not include_duplicates and event.get("is_duplicate"):
        return False
    if account_id is not None and event.get("account_id") != account_id:
        return False
    ev_chat_id = event.get("chat_id")
    if chat_id is not None:
        if ev_chat_id is None or _canonical_chat_id(int(ev_chat_id)) != _canonical_chat_id(chat_id):
            return False
    if topic_id is not None and event.get("topic_id") != topic_id:
        return False
    if folder_chat_ids is not None:
        if ev_chat_id is None or _canonical_chat_id(int(ev_chat_id)) not in folder_chat_ids:
            return False
    if kinds and not kind_matches(str(event.get("kind", "")), kinds):
        return False
    return True


async def _authorize_live_event(
    event: dict[str, Any],
    *,
    store: WatcherStore,
    config: Any,
    runtime: Any | None,
) -> bool:
    from telegram_assistant.telegram_client.accounts import has_account_registry

    profiles = config.accounts if has_account_registry(config) else {"default": config.telegram}
    acc_id = str(event.get("account_id") or "")
    profile = profiles.get(acc_id)
    if profile is None or not getattr(profile, "enabled", True):
        return False
    fp = event.get("policy_fingerprint")
    if fp is not None and fp != access_fingerprint(profile.access):
        return False
    effective = _resolve_profile(config, runtime, acc_id)
    access = effective.telegram.access
    if access is None:
        return True
    ev_chat_id = event.get("chat_id")
    if ev_chat_id is None:
        return _policy_allows_unresolved_deletes(access)
    if event.get("kind") in {"account.health", "folder.updated"} and ev_chat_id == 0:
        return True
    cached_authorizers = (
        getattr(runtime, "_watcher_read_authorizers", None) if runtime is not None else None
    )
    try:
        authorizer = await ensure_account_read_authorizer(
            store=store,
            config=config,
            runtime=runtime,
            account_id=acc_id,
            local_only=runtime is None,
            cached_authorizers=cached_authorizers,
        )
        if authorizer is None:
            return True
        return await asyncio.wait_for(
            authorizer.allows(int(ev_chat_id), AccessLevel.READ), timeout=10
        )
    except WatcherAccessUnavailable:
        raise
    except AccessDenied:
        return False
    except Exception as exc:
        raise WatcherAccessUnavailable(
            "Current journal access cannot be verified"
        ) from exc


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.get("/watcher/status")
    async def status(request: Request, account_id: str | None = None):
        result = _build_store(request).status()
        if account_id is not None:
            result["watchers"] = [
                item for item in result["watchers"] if item.get("account_id") == account_id
            ]
        return result

    @router.get("/watcher/events")
    async def events(
        request: Request,
        after: int | None = Query(None, ge=0),
        limit: int = Query(100, ge=1, le=1000),
        consumer_id: str | None = None,
        account_id: str | None = None,
        chat_id: int | None = None,
        topic_id: int | None = None,
        folder: str | None = None,
        kinds: Annotated[list[str] | None, Query()] = None,
        since: str | None = None,
        until: str | None = None,
        include_duplicates: bool = False,
        q: str | None = None,
    ):
        try:
            return await read_authorized_events(
                _build_store(request),
                request.app.state.config,
                request.app.state.account_runtime,
                after=after,
                limit=limit,
                consumer_id=consumer_id,
                account_id=account_id,
                chat_id=chat_id,
                topic_id=topic_id,
                folder=folder,
                kinds=kinds,
                since=since,
                until=until,
                include_duplicates=include_duplicates,
                q=q,
            )
        except WatcherAccessUnavailable as exc:
            raise HTTPException(503, detail={"error": "watcher_access_unavailable"}) from exc
        except ValueError as exc:
            raise HTTPException(400, detail={"error": "invalid_request", "message": str(exc)}) from exc

    @router.get("/watcher/consumers")
    async def list_consumers(request: Request):
        return {"consumers": _build_store(request).list_consumers()}

    @router.post("/watcher/consumers/{consumer_id}/ack")
    async def ack_consumer(request: Request, consumer_id: str, body: ConsumerAckBody):
        try:
            return _build_store(request).ack_consumer(
                consumer_id,
                body.last_event_id,
                filters=body.filters,
            )
        except ValueError as exc:
            raise HTTPException(400, detail={"error": "invalid_request", "message": str(exc)}) from exc

    @router.get("/watcher/webhooks/deliveries")
    async def list_webhook_deliveries(
        request: Request,
        status: str | None = None,
        webhook_id: str | None = None,
        limit: int = Query(100, ge=1, le=1000),
    ):
        try:
            deliveries = _build_store(request).list_webhook_deliveries(
                status=status, webhook_id=webhook_id, limit=limit
            )
        except ValueError as exc:
            raise HTTPException(400, detail={"error": "invalid_request", "message": str(exc)}) from exc
        return {"deliveries": deliveries}

    @router.post("/watcher/webhooks/deliveries/{delivery_id}/replay")
    async def replay_webhook_delivery(request: Request, delivery_id: int):
        try:
            replayed = _build_store(request).replay_webhook_delivery(delivery_id)
        except ValueError as exc:
            raise HTTPException(
                409,
                detail={"error": "webhook_delivery_in_flight", "message": str(exc)},
            ) from exc
        if replayed is None:
            raise HTTPException(404, detail={"error": "webhook_delivery_not_found"})
        return replayed

    @router.get("/watcher/stream")
    async def stream_events(
        request: Request,
        after: int | None = Query(None, ge=0),
        consumer_id: str | None = None,
        account_id: str | None = None,
        chat_id: int | None = None,
        topic_id: int | None = None,
        folder: str | None = None,
        kinds: Annotated[list[str] | None, Query()] = None,
        include_duplicates: bool = False,
        heartbeat_seconds: float = Query(25.0, gt=0.0, le=300.0),
        max_events: int | None = Query(None, ge=1),
        last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    ):
        store = _build_store(request)
        config = request.app.state.config
        runtime = getattr(request.app.state, "account_runtime", None)

        cursor = after
        if cursor is None and last_event_id is not None and last_event_id.strip().isdigit():
            cursor = int(last_event_id.strip())
        if cursor is None and consumer_id is not None:
            consumer = store.get_consumer(consumer_id)
            cursor = consumer["last_event_id"] if consumer is not None else 0
        if cursor is None:
            cursor = 0

        watcher_obj = getattr(request.app.state, "watcher", None)
        bus = (
            watcher_obj.event_bus
            if watcher_obj is not None and hasattr(watcher_obj, "event_bus")
            else get_event_bus(store.path)
        )

        # Validate access upfront via initial replay so unauthorized/unavailable streams fail cleanly.
        queue = bus.subscribe()
        try:
            initial = await read_authorized_events(
                store,
                config,
                runtime,
                after=cursor,
                limit=1000,
                account_id=account_id,
                chat_id=chat_id,
                topic_id=topic_id,
                folder=folder,
                kinds=kinds,
                include_duplicates=include_duplicates,
            )
        except WatcherAccessUnavailable as exc:
            bus.unsubscribe(queue)
            raise HTTPException(503, detail={"error": "watcher_access_unavailable"}) from exc
        except Exception:
            bus.unsubscribe(queue)
            raise

        async def event_generator() -> AsyncIterator[str]:
            sent = 0
            last_sent_id = cursor
            try:
                for ev in initial["events"]:
                    yield _format_sse_event(ev)
                    last_sent_id = max(last_sent_id, int(ev["id"]))
                    sent += 1
                    if max_events is not None and sent >= max_events:
                        return

                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        live_event = await asyncio.wait_for(
                            queue.get(), timeout=heartbeat_seconds
                        )
                    except TimeoutError:
                        yield ": heartbeat\n\n"
                        continue

                    ev_id = int(live_event.get("id", 0))
                    if ev_id <= last_sent_id:
                        continue
                    folder_chat_ids = (
                        _resolve_folder_chat_ids(store, config, folder, account_id=account_id)
                        if folder is not None
                        else None
                    )
                    if not _event_matches_live_filters(
                        live_event,
                        account_id=account_id,
                        chat_id=chat_id,
                        topic_id=topic_id,
                        folder_chat_ids=folder_chat_ids,
                        kinds=kinds,
                        include_duplicates=include_duplicates,
                    ):
                        continue
                    try:
                        allowed = await _authorize_live_event(
                            live_event, store=store, config=config, runtime=runtime
                        )
                    except WatcherAccessUnavailable:
                        yield (
                            "event: error\n"
                            'data: {"error": "watcher_access_unavailable"}\n\n'
                        )
                        return
                    if not allowed:
                        continue
                    yield _format_sse_event(live_event)
                    last_sent_id = ev_id
                    sent += 1
                    if max_events is not None and sent >= max_events:
                        return
            finally:
                bus.unsubscribe(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router

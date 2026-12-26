"""Bearer-protected local watcher diagnostics, pull/SSE event streams, cursors, and webhook outbox."""

from __future__ import annotations

import asyncio
import json
import time
import weakref
from collections.abc import AsyncIterator
from pathlib import Path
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
    read_authorized_webhook_deliveries,
    replay_authorized_webhook_delivery,
)


class ConsumerAckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    last_event_id: int = Field(..., ge=0)
    filters: dict[str, Any] | None = None


def _watcher_store_spec(state: Any) -> tuple[Path, tuple[str, int, int, bool]]:
    config = state.config
    path = Path(getattr(state, "database_path", None) or default_database_path(config))
    watcher_cfg = config.watcher
    retain = watcher_cfg.retain_event_count
    retain_days = getattr(watcher_cfg, "retain_days", 30)
    enable_fts = getattr(watcher_cfg, "enable_fts", False)
    key = (str(path), retain, retain_days, enable_fts)
    return path, key


def _peek_shared_watcher_store(state: Any) -> WatcherStore | None:
    path, key = _watcher_store_spec(state)
    _path_str, retain, retain_days, enable_fts = key

    watcher_obj = getattr(state, "watcher", None)
    sup_store = getattr(watcher_obj, "store", None) if watcher_obj is not None else None
    if (
        isinstance(sup_store, WatcherStore)
        and str(sup_store.path.resolve()) == str(path.resolve())
        and sup_store.retain == retain
        and sup_store.retain_days == retain_days
        and sup_store.enable_fts == enable_fts
    ):
        try:
            state.watcher_store = sup_store
            state._watcher_store_key = key
        except Exception:
            pass
        return sup_store

    cached = getattr(state, "watcher_store", None)
    cached_key = getattr(state, "_watcher_store_key", None)
    if isinstance(cached, WatcherStore) and cached_key == key:
        return cached
    return None


def get_shared_watcher_store(state: Any) -> WatcherStore:
    cached = _peek_shared_watcher_store(state)
    if cached is not None:
        return cached
    path, key = _watcher_store_spec(state)
    _path_str, retain, retain_days, enable_fts = key
    store = WatcherStore(
        path,
        retain=retain,
        retain_days=retain_days,
        enable_fts=enable_fts,
    )
    old_store = getattr(state, "watcher_store", None)
    watcher_obj = getattr(state, "watcher", None)
    sup_store = getattr(watcher_obj, "store", None) if watcher_obj is not None else None
    try:
        state.watcher_store = store
        state._watcher_store_key = key
    except Exception:
        pass
    if (
        isinstance(old_store, WatcherStore)
        and old_store is not store
        and old_store is not sup_store
    ):
        old_store.close()
    return store


async def aget_shared_watcher_store(state: Any) -> WatcherStore:
    cached = _peek_shared_watcher_store(state)
    if cached is not None:
        return cached
    return await asyncio.to_thread(get_shared_watcher_store, state)


def _build_store(request: Request) -> WatcherStore:
    return get_shared_watcher_store(request.app.state)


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
        store = await aget_shared_watcher_store(request.app.state)
        result = await asyncio.to_thread(store.status)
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
            store = await aget_shared_watcher_store(request.app.state)
            return await read_authorized_events(
                store,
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
        store = await aget_shared_watcher_store(request.app.state)
        return {"consumers": await asyncio.to_thread(store.list_consumers)}

    @router.post("/watcher/consumers/{consumer_id}/ack")
    async def ack_consumer(request: Request, consumer_id: str, body: ConsumerAckBody):
        try:
            store = await aget_shared_watcher_store(request.app.state)
            return await asyncio.to_thread(
                store.ack_consumer,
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
            store = await aget_shared_watcher_store(request.app.state)
            deliveries = await read_authorized_webhook_deliveries(
                store,
                request.app.state.config,
                getattr(request.app.state, "account_runtime", None),
                status=status,
                webhook_id=webhook_id,
                limit=limit,
            )
        except WatcherAccessUnavailable as exc:
            raise HTTPException(503, detail={"error": "watcher_access_unavailable"}) from exc
        except ValueError as exc:
            raise HTTPException(400, detail={"error": "invalid_request", "message": str(exc)}) from exc
        return {"deliveries": deliveries}

    @router.post("/watcher/webhooks/deliveries/{delivery_id}/replay")
    async def replay_webhook_delivery(request: Request, delivery_id: int):
        try:
            store = await aget_shared_watcher_store(request.app.state)
            replayed = await replay_authorized_webhook_delivery(
                store,
                request.app.state.config,
                getattr(request.app.state, "account_runtime", None),
                delivery_id,
            )
        except WatcherAccessUnavailable as exc:
            raise HTTPException(503, detail={"error": "watcher_access_unavailable"}) from exc
        except AccessDenied as exc:
            raise HTTPException(
                403,
                detail={
                    "error": "access_denied",
                    "message": "Webhook delivery is not authorized under the current access policy",
                },
            ) from exc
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
        store = await aget_shared_watcher_store(request.app.state)
        config = request.app.state.config
        runtime = getattr(request.app.state, "account_runtime", None)

        cursor = after
        if cursor is None and last_event_id is not None and last_event_id.strip().isdigit():
            cursor = int(last_event_id.strip())
        if cursor is None and consumer_id is not None:
            consumer = await asyncio.to_thread(store.get_consumer, consumer_id)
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
        page_limit = 1000
        queue = bus.subscribe()
        try:
            initial = await read_authorized_events(
                store,
                config,
                runtime,
                after=cursor,
                limit=page_limit,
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
        except ValueError as exc:
            bus.unsubscribe(queue)
            raise HTTPException(400, detail={"error": "invalid_request", "message": str(exc)}) from exc
        except BaseException:
            bus.unsubscribe(queue)
            raise

        def _drain_queue() -> None:
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

        async def event_generator() -> AsyncIterator[str]:
            sent = 0
            last_sent_id = cursor
            last_output_at = time.monotonic()

            async def _replay_from_store(
                after_id: int,
                *,
                first_page: dict[str, Any] | None = None,
            ) -> AsyncIterator[dict[str, Any]]:
                nonlocal last_sent_id
                replay_after = after_id
                page = first_page
                while True:
                    if page is None:
                        if await request.is_disconnected():
                            return
                        page = await read_authorized_events(
                            store,
                            config,
                            runtime,
                            after=replay_after,
                            limit=page_limit,
                            account_id=account_id,
                            chat_id=chat_id,
                            topic_id=topic_id,
                            folder=folder,
                            kinds=kinds,
                            include_duplicates=include_duplicates,
                        )
                    page_events = page["events"]
                    for ev in page_events:
                        yield ev
                    next_after = int(page["next_cursor"])
                    if next_after > last_sent_id:
                        last_sent_id = next_after
                    has_more = bool(page.get("has_more", len(page_events) >= page_limit))
                    if not has_more or next_after <= replay_after:
                        break
                    if await request.is_disconnected():
                        return
                    replay_after = next_after
                    page = None

            try:
                try:
                    async for ev in _replay_from_store(cursor, first_page=initial):
                        ev_id = int(ev["id"])
                        if ev_id <= last_sent_id:
                            continue
                        yield _format_sse_event(ev)
                        last_sent_id = ev_id
                        last_output_at = time.monotonic()
                        sent += 1
                        if max_events is not None and sent >= max_events:
                            return

                    while bus.consume_overflow(queue):
                        _drain_queue()
                        async for ev in _replay_from_store(last_sent_id):
                            ev_id = int(ev["id"])
                            if ev_id <= last_sent_id:
                                continue
                            yield _format_sse_event(ev)
                            last_sent_id = ev_id
                            last_output_at = time.monotonic()
                            sent += 1
                            if max_events is not None and sent >= max_events:
                                return
                except WatcherAccessUnavailable:
                    yield (
                        "event: error\n"
                        'data: {"error": "watcher_access_unavailable"}\n\n'
                    )
                    return

                while True:
                    if await request.is_disconnected():
                        return
                    local_watcher_active = bool(
                        watcher_obj is not None and getattr(watcher_obj, "is_running", False)
                    )
                    remaining = max(0.0, heartbeat_seconds - (time.monotonic() - last_output_at))
                    wait_timeout = remaining if local_watcher_active else min(remaining, 1.0)
                    try:
                        live_event = await asyncio.wait_for(queue.get(), timeout=wait_timeout)
                    except TimeoutError:
                        if not local_watcher_active:
                            try:
                                async for ev in _replay_from_store(last_sent_id):
                                    ev_id = int(ev["id"])
                                    if ev_id <= last_sent_id:
                                        continue
                                    yield _format_sse_event(ev)
                                    last_sent_id = ev_id
                                    last_output_at = time.monotonic()
                                    sent += 1
                                    if max_events is not None and sent >= max_events:
                                        return
                            except WatcherAccessUnavailable:
                                yield (
                                    "event: error\n"
                                    'data: {"error": "watcher_access_unavailable"}\n\n'
                                )
                                return
                        if time.monotonic() - last_output_at >= heartbeat_seconds:
                            yield ": heartbeat\n\n"
                            last_output_at = time.monotonic()
                        continue

                    if bus.consume_overflow(queue):
                        _drain_queue()
                        try:
                            while True:
                                async for ev in _replay_from_store(last_sent_id):
                                    ev_id = int(ev["id"])
                                    if ev_id <= last_sent_id:
                                        continue
                                    yield _format_sse_event(ev)
                                    last_sent_id = ev_id
                                    last_output_at = time.monotonic()
                                    sent += 1
                                    if max_events is not None and sent >= max_events:
                                        return
                                if not bus.consume_overflow(queue):
                                    break
                                _drain_queue()
                        except WatcherAccessUnavailable:
                            yield (
                                "event: error\n"
                                'data: {"error": "watcher_access_unavailable"}\n\n'
                            )
                            return
                        continue

                    ev_id = int(live_event.get("id", 0))
                    if ev_id <= last_sent_id:
                        continue
                    folder_chat_ids = (
                        await asyncio.to_thread(
                            _resolve_folder_chat_ids,
                            store,
                            config,
                            folder,
                            account_id=account_id,
                        )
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
                    last_output_at = time.monotonic()
                    sent += 1
                    if max_events is not None and sent >= max_events:
                        return
            finally:
                bus.unsubscribe(queue)

        gen = event_generator()
        weakref.finalize(gen, bus.unsubscribe, queue)
        return StreamingResponse(
            gen,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router

"""Lazy account-private application state shared by HTTP and MCP."""

from __future__ import annotations

import asyncio
import json
import math
import time
from contextlib import AsyncExitStack
from hashlib import sha256
from pathlib import Path
from typing import Any, get_args

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.responses import JSONResponse
from starlette.routing import Match

from telegram_assistant.http_api.auth import require_bearer_token
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    AccountSelectionError,
    RoleAssignmentNotFound,
    RoleSelectionError,
    collect_sibling_protected_accounts,
    has_account_registry,
    probe_role_manager,
)
from telegram_assistant.telegram_client.roles import (
    RoleAssignment,
    _sanitize_fingerprint_value,
    request_fingerprint,
)
from telegram_assistant.telegram_client.session import (
    SessionLockError,
    TelethonSessionManager,
)
from telegram_assistant.worker.queue import FloodWaitError

_READ_ONLY_POST_PATHS = frozenset(
    {
        "/telegram/invites/check",
        "/telegram/messages/download",
        "/telegram/messages/transcribe",
    }
)


async def _const_async(value: str) -> str:
    return value


_TRUTHY_QUERY_VALUES = frozenset({"1", "true", "yes", "on"})


def _type_declares_dry_run(annotation: Any) -> bool:
    if annotation is None:
        return False
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return "dry_run" in annotation.model_fields
    return any(_type_declares_dry_run(arg) for arg in get_args(annotation))


def _dependant_dry_run_modes(dependant: Any) -> tuple[bool, bool]:
    if dependant is None:
        return False, False
    supports_query = any(
        getattr(param, "alias", None) == "dry_run" or getattr(param, "name", None) == "dry_run"
        for param in getattr(dependant, "query_params", ())
    )
    supports_body = any(
        getattr(param, "alias", None) == "dry_run"
        or getattr(param, "name", None) == "dry_run"
        or _type_declares_dry_run(getattr(getattr(param, "field_info", None), "annotation", None))
        for param in getattr(dependant, "body_params", ())
    )
    for sub_dep in getattr(dependant, "dependencies", ()):
        sub_q, sub_b = _dependant_dry_run_modes(sub_dep)
        supports_query = supports_query or sub_q
        supports_body = supports_body or sub_b
    return supports_query, supports_body


def _match_api_route(routes: Any, scope: dict[str, Any]) -> APIRoute | None:
    for route in routes:
        if isinstance(route, APIRoute):
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return route
        elif hasattr(route, "_match"):
            match, child_scope, inner, _ = route._match(dict(scope))
            if match == Match.FULL:
                if isinstance(inner, APIRoute):
                    return inner
                if inner is not None:
                    next_scope = {**scope, **child_scope} if child_scope else scope
                    if hasattr(inner, "_match"):
                        found = _match_api_route([inner], next_scope)
                        if found is not None:
                            return found
                    elif hasattr(inner, "routes"):
                        found = _match_api_route(inner.routes, next_scope)
                        if found is not None:
                            return found
        elif hasattr(route, "routes"):
            if hasattr(route, "matches"):
                match, child_scope = route.matches(dict(scope))
                if match != Match.FULL:
                    continue
                next_scope = {**scope, **child_scope} if child_scope else scope
            else:
                next_scope = scope
            found = _match_api_route(route.routes, next_scope)
            if found is not None:
                return found
    return None


def _route_dry_run_modes(app: Any, scope: dict[str, Any]) -> tuple[bool, bool]:
    routes = getattr(app, "routes", None)
    if not routes:
        return False, False
    matched = _match_api_route(routes, scope)
    if matched is None:
        return False, False
    return _dependant_dry_run_modes(getattr(matched, "dependant", None))


async def _read_dry_run_and_replay(
    request: Request,
    receive,
    *,
    supports_query: bool = False,
    supports_body: bool = False,
):
    """Check whether a request invokes a route's declared ``dry_run`` parameter."""
    if not supports_query and not supports_body:
        return False, receive
    if supports_query:
        raw_query = request.query_params.get("dry_run")
        if isinstance(raw_query, str) and raw_query.strip().lower() in _TRUTHY_QUERY_VALUES:
            return True, receive
    if not supports_body:
        return False, receive

    body = await request.body()
    is_dry_run = False
    try:
        parsed = json.loads(body) if body else None
        if isinstance(parsed, dict) and parsed.get("dry_run") is True:
            is_dry_run = True
    except (ValueError, UnicodeError):
        pass

    async def replay_body():
        nonlocal body
        if body is None:
            return await receive()
        data, body = body, None
        return {"type": "http.request", "body": data, "more_body": False}

    return is_dry_run, replay_body


class AccountRuntime:
    def __init__(self, config, *, database_path: Path | None = None, legacy_app=None):
        self.registry = AccountRegistry(config, database_path=database_path)
        self.database_path = database_path
        self._legacy_app = legacy_app
        self._apps = {}
        self._lock = asyncio.Lock()
        self._lifespans = AsyncExitStack()
        self._restart_required = False
        self._closed = False

    def invalidate(self, config) -> None:
        """Fail closed after unsupported config changes; restart rebuilds all state."""
        if config.model_dump() != self.registry.config.model_dump():
            self._restart_required = True

    def _check_available(self) -> None:
        if self._restart_required:
            raise HTTPException(
                503,
                detail={
                    "error": "account_config_restart_required",
                    "message": "Account configuration changed; restart the service before using Telegram",
                },
            )
        if self._closed:
            raise HTTPException(503, detail={"error": "account_runtime_closed"})

    async def resolve_role(
        self,
        role: str,
        request_id: str | None = None,
        *,
        write: bool = False,
        fingerprint: str | None = None,
    ) -> str:
        self._check_available()
        return await self.registry.resolve_role(
            role,
            request_id,
            write=write,
            fingerprint=fingerprint,
            database_path=self.database_path,
            probe=self._probe,
        )

    def get_manager(self, account_id: str):
        self._check_available()
        if self._legacy_app is not None and not has_account_registry(self.registry.config):
            self.registry.resolve(account_id)
            return self._legacy_app.state.session_manager
        return self.registry.get_manager(account_id)

    async def _refresh_sibling_protection(self) -> None:
        refreshed = collect_sibling_protected_accounts(
            self.registry.config, self.database_path
        )
        async with self._lock:
            for existing_child in self._apps.values():
                existing_child.state.extra_protected_accounts = refreshed

    async def _probe(self, account_id: str) -> bool:
        manager = self.get_manager(account_id)
        if manager is None:
            return False
        had_identity = (
            manager.has_recorded_identity()
            if hasattr(manager, "has_recorded_identity")
            else True
        )
        ok = await probe_role_manager(manager)
        if (
            ok
            and not had_identity
            and hasattr(manager, "has_recorded_identity")
            and manager.has_recorded_identity()
        ):
            await self._refresh_sibling_protection()
        return ok

    async def role_assignment(self, request_id: str, *, role: str | None = None) -> RoleAssignment:
        self._check_available()
        assignment = await self.registry.role_assignment(
            request_id, database_path=self.database_path
        )
        if assignment is None:
            raise RoleAssignmentNotFound("No role assignment exists for the request ID")
        self.registry.check_assignment(assignment, role)
        return assignment

    async def get_app(self, account_id=None, *, connect: bool = True):
        self._check_available()
        selected, config = self.registry.resolve(account_id)
        if not has_account_registry(config) and self._legacy_app is not None:
            return self._legacy_app
        manager = self.registry.get_manager(selected)
        identity_newly_recorded = False
        if connect:
            had_identity = (
                manager.has_recorded_identity()
                if hasattr(manager, "has_recorded_identity")
                else True
            )
            try:
                if isinstance(manager, TelethonSessionManager):
                    client = await manager.get_client(record_identity=False)
                else:
                    client = await manager.get_client()
                authorized = await client.is_user_authorized()
                if authorized:
                    ensure_fn = getattr(manager, "ensure_identity_recorded", None)
                    if callable(ensure_fn):
                        await ensure_fn(client, authorized=True)
                    manager.record_authorized(True)
                    if (
                        not had_identity
                        and hasattr(manager, "has_recorded_identity")
                        and manager.has_recorded_identity()
                    ):
                        identity_newly_recorded = True
                else:
                    manager.record_authorized(False)
            except SessionLockError:
                raise
            except Exception as exc:
                raise HTTPException(
                    503,
                    detail={
                        "error": "account_unavailable",
                        "account_id": selected,
                        "message": "Account connection is unavailable; retry after authorization or session import completes",
                    },
                ) from exc
            if not authorized:
                raise HTTPException(
                    503, detail={"error": "account_unauthorized", "account_id": selected}
                )
        async with self._lock:
            self._check_available()
            if selected not in self._apps:
                from telegram_assistant.http_api.app import create_app

                child_config = config.model_copy(
                    update={"accounts": {}, "default_account": None, "mcp": None}
                )
                child = create_app(
                    child_config,
                    session_manager=manager,
                    database_path=self.database_path,
                    _account_child=True,
                )
                child.state.extra_protected_accounts = collect_sibling_protected_accounts(
                    self.registry.config, self.database_path
                )
                await self._lifespans.enter_async_context(child.router.lifespan_context(child))
                self._apps[selected] = child
            if identity_newly_recorded:
                refreshed = collect_sibling_protected_accounts(
                    self.registry.config, self.database_path
                )
                for existing_child in self._apps.values():
                    existing_child.state.extra_protected_accounts = refreshed
            return self._apps[selected]

    async def get_state(self, account_id=None, *, connect: bool = True):
        return (await self.get_app(account_id, connect=connect)).state

    async def health(
        self,
        *,
        active_probe: bool = False,
        auth_cache_ttl_seconds: float = 60.0,
        include_accounts: bool = False,
    ) -> dict[str, object]:
        from telegram_assistant.health import (
            DATABASE_OK,
            SESSION_AUTHORIZED,
            SESSION_DISCONNECTED,
            SESSION_TIMEOUT,
            STATUS_DEGRADED,
            STATUS_OK,
            collect_health,
            default_database_path,
            probe_database,
        )

        enabled = [account for account in self.registry.list_accounts() if account["enabled"]]
        if self._restart_required or self._closed:
            payload: dict[str, object] = {
                "status": "ok",
                "telegram_session": "unavailable",
                "database": "not_checked",
                "default_folder": "not_checked",
                "account_count": len(enabled),
                "connected_accounts": 0,
                "authorized_accounts": 0,
                "quarantined_accounts": 0,
            }
            if include_accounts:
                payload["accounts"] = {}
            return payload

        db_path = (
            self.database_path
            if self.database_path is not None
            else default_database_path(self.registry.config)
        )

        if active_probe:
            async def probe_active(account_id: str):
                _, config = self.registry.resolve(account_id)
                report = await collect_health(
                    config,
                    session_manager=self.registry.get_manager(account_id),
                    database_path=self.database_path,
                    active_probe=True,
                )
                quarantined = await asyncio.to_thread(
                    self.registry.is_quarantined, account_id, database_path=self.database_path
                )
                return account_id, report, quarantined

            probed = await asyncio.gather(
                *(probe_active(account["account_id"]) for account in enabled)
            )
            reports = [report for _, report, _ in probed]
            authorized = sum(report.telegram_session == SESSION_AUTHORIZED for report in reports)
            connected = sum(
                (mgr := self.registry.get_existing_manager(account["account_id"])) is not None
                and mgr.is_connected
                for account in enabled
            )
            quarantined_count = sum(1 for _, _, q in probed if q)
            any_timeout = any(
                report.telegram_session == SESSION_TIMEOUT for report in reports
            )
            session_status = "unauthorized"
            if authorized:
                session_status = SESSION_AUTHORIZED if authorized == len(reports) else "partial"
            elif reports and all(
                report.telegram_session == SESSION_TIMEOUT for report in reports
            ):
                session_status = SESSION_TIMEOUT
            db_ok = bool(reports) and all(report.database == DATABASE_OK for report in reports)
            overall_status = (
                STATUS_DEGRADED if (any_timeout or not db_ok) else STATUS_OK
            )
            payload = {
                "status": overall_status,
                "telegram_session": session_status,
                "database": DATABASE_OK if db_ok else "error",
                "default_folder": "not_checked",
                "account_count": len(enabled),
                "connected_accounts": connected,
                "authorized_accounts": authorized,
                "quarantined_accounts": quarantined_count,
            }
            if include_accounts:
                payload["accounts"] = {
                    acc_id: {
                        "connected": (
                            (mgr := self.registry.get_existing_manager(acc_id)) is not None
                            and mgr.is_connected
                        ),
                        "telegram_session": report.telegram_session,
                        "quarantined": is_q,
                    }
                    for acc_id, report, is_q in probed
                }
            return payload

        # Passive multi-account health probe: never wake disconnected/sleeping
        # accounts and never spam get_me() on every HTTP health check.
        db_status = await probe_database(db_path)

        async def inspect_passive(account_id: str) -> tuple[str, bool, str, bool]:
            quarantined = await asyncio.to_thread(
                self.registry.is_quarantined, account_id, database_path=self.database_path
            )
            manager = self.registry.get_existing_manager(account_id)
            if manager is None or not manager.is_connected:
                return account_id, False, SESSION_DISCONNECTED, quarantined
            _, config = self.registry.resolve(account_id)
            report = await collect_health(
                config,
                session_manager=manager,
                database_path=self.database_path,
                database_probe=lambda: _const_async(db_status),
                active_probe=False,
                auth_cache_ttl_seconds=auth_cache_ttl_seconds,
            )
            return account_id, True, report.telegram_session, quarantined

        results = await asyncio.gather(
            *(inspect_passive(account["account_id"]) for account in enabled)
        )
        connected = sum(1 for _, is_conn, _, _ in results if is_conn)
        authorized = sum(1 for _, _, status, _ in results if status == SESSION_AUTHORIZED)
        quarantined_count = sum(1 for _, _, _, q in results if q)
        any_timeout = any(status == SESSION_TIMEOUT for _, _, status, _ in results)
        if not results:
            session_status = "unauthorized"
        elif authorized == len(results):
            session_status = SESSION_AUTHORIZED
        elif authorized > 0:
            session_status = "partial"
        elif connected == 0:
            session_status = SESSION_DISCONNECTED
        elif any_timeout and all(
            status == SESSION_TIMEOUT for _, is_conn, status, _ in results if is_conn
        ):
            session_status = SESSION_TIMEOUT
        else:
            session_status = "unauthorized"
        db_val = db_status if results else "error"
        overall_status = (
            STATUS_DEGRADED if (any_timeout or db_val != DATABASE_OK) else STATUS_OK
        )
        payload = {
            "status": overall_status,
            "telegram_session": session_status,
            "database": db_val,
            "default_folder": "not_checked",
            "account_count": len(enabled),
            "connected_accounts": connected,
            "authorized_accounts": authorized,
            "quarantined_accounts": quarantined_count,
        }
        if include_accounts:
            payload["accounts"] = {
                acc_id: {
                    "connected": is_conn,
                    "telegram_session": status,
                    "quarantined": is_q,
                }
                for acc_id, is_conn, status, is_q in results
            }
        return payload

    async def disconnect(self) -> None:
        """Close all child lifespans and account clients, preserving failures."""
        async with self._lock:
            self._closed = True
            errors = []
            try:
                await self._lifespans.aclose()
            except Exception as exc:
                errors.append(exc)
            try:
                await self.registry.disconnect()
            except Exception as exc:
                errors.append(exc)
            if errors:
                raise ExceptionGroup("Account runtime shutdown failed", errors)


class AccountDispatchMiddleware:
    """Route only Telegram requests after validating the parent bearer token."""

    def __init__(self, app, *, parent):
        self.app = app
        self.parent = parent

    async def _active_quarantine(
        self, runtime: AccountRuntime, account_id: str
    ) -> dict[str, Any] | None:
        parent_gate = getattr(self.parent.state, "rate_gate_store", None)
        if parent_gate is not None:
            get_fn = getattr(parent_gate, "get_quarantine", None)
            if get_fn is not None:
                try:
                    record = await asyncio.to_thread(get_fn, account_id)
                    if record is not None:
                        return record
                except Exception:
                    pass
        child_app = runtime._apps.get(account_id)
        if child_app is not None:
            child_gate = getattr(child_app.state, "rate_gate_store", None)
            if child_gate is not None:
                get_fn = getattr(child_gate, "get_quarantine", None)
                if get_fn is not None:
                    try:
                        record = await asyncio.to_thread(get_fn, account_id)
                        if record is not None:
                            return record
                    except Exception:
                        pass
        try:
            return await asyncio.to_thread(
                runtime.registry.get_quarantine,
                account_id,
                database_path=runtime.database_path,
            )
        except Exception:
            return None

    @staticmethod
    def _quarantine_response(account_id: str, quarantine: dict[str, Any]) -> JSONResponse:
        until_ts = quarantine.get("until_ts")
        retry_after = (
            max(1, int(math.ceil(float(until_ts) - time.time())))
            if until_ts is not None
            else None
        )
        reason = quarantine.get("reason") or "quarantined"
        detail_msg = f"Account '{account_id}' is quarantined: {reason}"
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
        return JSONResponse(
            {
                "error": "account_quarantined",
                "detail": detail_msg,
                "account_id": account_id,
                "retry_after_seconds": retry_after,
            },
            status_code=503,
            headers=headers,
        )

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/telegram" or path.startswith("/telegram/")):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        account_id = request.headers.get("X-Telegram-Account")
        role = request.headers.get("X-Telegram-Role")
        request_id = request.headers.get("X-Telegram-Request-ID")
        runtime = self.parent.state.account_runtime
        is_mutating = request.method.upper() not in {"GET", "HEAD", "OPTIONS"}
        normalized_path = path.rstrip("/") or "/"
        check_quarantine = is_mutating and normalized_path not in _READ_ONLY_POST_PATHS
        if (
            not has_account_registry(self.parent.state.config)
            and not has_account_registry(runtime.registry.config)
            and account_id is None
            and role is None
            and request_id is None
        ):
            if check_quarantine:
                selected_legacy = getattr(self.parent.state.config, "account_id", None) or "default"
                quarantine = await self._active_quarantine(runtime, selected_legacy)
                if quarantine is not None:
                    try:
                        await require_bearer_token(request, request.headers.get("Authorization"))
                    except HTTPException as exc:
                        await JSONResponse(
                            {"detail": exc.detail},
                            status_code=exc.status_code,
                            headers=exc.headers,
                        )(scope, receive, send)
                        return
                    supports_query, supports_body = _route_dry_run_modes(self.parent, scope)
                    is_dry_run, replay_receive = await _read_dry_run_and_replay(
                        request,
                        receive,
                        supports_query=supports_query,
                        supports_body=supports_body,
                    )
                    if not is_dry_run:
                        await self._quarantine_response(selected_legacy, quarantine)(
                            scope, receive, send
                        )
                        return
                    await self.app(scope, replay_receive, send)
                    return
            await self.app(scope, receive, send)
            return
        try:
            await require_bearer_token(request, request.headers.get("Authorization"))
            if role is not None and account_id is not None:
                raise RoleSelectionError(
                    "X-Telegram-Account and X-Telegram-Role are mutually exclusive"
                )
            if role is None and request_id is not None:
                raise RoleSelectionError("X-Telegram-Request-ID requires X-Telegram-Role")
            if role is not None:
                write = is_mutating
                fingerprint = None
                if write and request_id is not None:
                    body = await request.body()
                    try:
                        intent = json.loads(body)
                    except (ValueError, UnicodeError):
                        intent = None
                    if isinstance(intent, (dict, list)):
                        sanitized_intent = _sanitize_fingerprint_value(intent)
                        intent_digest = sha256(
                            json.dumps(
                                sanitized_intent, sort_keys=True, default=str
                            ).encode("utf-8")
                        ).hexdigest()
                    elif not body:
                        intent_digest = "empty"
                    else:
                        # Avoid hashing raw unparsed bytes which may contain secrets/passwords.
                        intent_digest = f"unparsed:{len(body)}"
                    fingerprint = request_fingerprint(
                        "http",
                        f"{request.method} {path}",
                        [
                            scope.get("query_string", b"").hex(),
                            request.headers.get("content-type"),
                            intent_digest,
                        ],
                    )

                    async def replay_body():
                        nonlocal body
                        if body is None:
                            return await receive()
                        data, body = body, None
                        return {"type": "http.request", "body": data, "more_body": False}

                    child_receive = replay_body
                else:
                    child_receive = receive
                selected = await runtime.resolve_role(
                    role, request_id, write=write, fingerprint=fingerprint
                )
            else:
                selected, _ = runtime.registry.resolve(account_id)
                child_receive = receive
                if check_quarantine:
                    quarantine = await self._active_quarantine(runtime, selected)
                    if quarantine is not None:
                        target_app = runtime._apps.get(selected, self.parent)
                        supports_query, supports_body = _route_dry_run_modes(
                            target_app, scope
                        )
                        is_dry_run, replay_receive = await _read_dry_run_and_replay(
                            request,
                            receive,
                            supports_query=supports_query,
                            supports_body=supports_body,
                        )
                        if not is_dry_run:
                            await self._quarantine_response(selected, quarantine)(
                                scope, receive, send
                            )
                            return
                        child_receive = replay_receive
            child = await runtime.get_app(selected, connect=role is None)
        except RoleSelectionError as exc:
            await JSONResponse({"detail": exc.detail()}, status_code=exc.status_code)(
                scope, receive, send
            )
            return
        except FloodWaitError as exc:
            retry_after = float(
                getattr(exc, "retry_after_seconds", None)
                or getattr(exc, "seconds", 0.0)
                or 0.0
            )
            await JSONResponse(
                {"detail": {"error": "flood_wait", "retry_after_seconds": retry_after}},
                status_code=429,
                headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
            )(scope, receive, send)
            return
        except AccountSelectionError as exc:
            await JSONResponse(
                {"detail": {"error": "account_selection_error", "message": str(exc)}},
                status_code=400,
            )(scope, receive, send)
            return
        except SessionLockError as exc:
            await JSONResponse(
                {"detail": {"error": "session_locked", "message": str(exc)}},
                status_code=503,
            )(scope, receive, send)
            return
        except HTTPException as exc:
            await JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
            )(scope, receive, send)
            return

        async def send_with_account(message):
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"x-telegram-account", selected.encode("ascii")),
                    ],
                }
            await send(message)

        if child is self.parent:
            await self.app(scope, child_receive, send_with_account)
        else:
            await child(dict(scope), child_receive, send_with_account)

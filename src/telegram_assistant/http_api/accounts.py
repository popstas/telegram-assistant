"""Lazy account-private application state shared by HTTP and MCP."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from hashlib import sha256
from pathlib import Path

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse

from telegram_assistant.http_api.auth import require_bearer_token
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    AccountSelectionError,
    RoleAssignmentNotFound,
    RoleSelectionError,
    has_account_registry,
    probe_role_manager,
)
from telegram_assistant.telegram_client.roles import RoleAssignment, request_fingerprint
from telegram_assistant.worker.queue import FloodWaitError


async def _const_async(value: str) -> str:
    return value


class AccountRuntime:
    def __init__(self, config, *, database_path: Path | None = None, legacy_app=None):
        self.registry = AccountRegistry(config)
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

    async def _probe(self, account_id: str) -> bool:
        manager = self.get_manager(account_id)
        return manager is not None and await probe_role_manager(manager)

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
        if connect:
            try:
                client = await manager.get_client()
                authorized = await client.is_user_authorized()
                manager.record_authorized(bool(authorized))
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
                await self._lifespans.enter_async_context(child.router.lifespan_context(child))
                self._apps[selected] = child
            return self._apps[selected]

    async def get_state(self, account_id=None, *, connect: bool = True):
        return (await self.get_app(account_id, connect=connect)).state

    async def health(
        self,
        *,
        active_probe: bool = False,
        auth_cache_ttl_seconds: float = 60.0,
    ) -> dict[str, object]:
        from telegram_assistant.health import (
            DATABASE_OK,
            SESSION_AUTHORIZED,
            SESSION_DISCONNECTED,
            collect_health,
            default_database_path,
            probe_database,
        )

        enabled = [account for account in self.registry.list_accounts() if account["enabled"]]
        if self._restart_required or self._closed:
            return {
                "status": "ok",
                "telegram_session": "unavailable",
                "database": "not_checked",
                "default_folder": "not_checked",
                "account_count": len(enabled),
                "connected_accounts": 0,
                "authorized_accounts": 0,
            }

        db_path = (
            self.database_path
            if self.database_path is not None
            else default_database_path(self.registry.config)
        )

        if active_probe:
            async def probe_active(account_id: str):
                _, config = self.registry.resolve(account_id)
                return await collect_health(
                    config,
                    session_manager=self.registry.get_manager(account_id),
                    database_path=self.database_path,
                    active_probe=True,
                )

            reports = await asyncio.gather(
                *(probe_active(account["account_id"]) for account in enabled)
            )
            authorized = sum(report.telegram_session == SESSION_AUTHORIZED for report in reports)
            connected = sum(
                (mgr := self.registry.get_existing_manager(account["account_id"])) is not None
                and mgr.is_connected
                for account in enabled
            )
            session_status = "unauthorized"
            if authorized:
                session_status = SESSION_AUTHORIZED if authorized == len(reports) else "partial"
            return {
                "status": "ok",
                "telegram_session": session_status,
                "database": DATABASE_OK
                if reports and all(report.database == DATABASE_OK for report in reports)
                else "error",
                "default_folder": "not_checked",
                "account_count": len(enabled),
                "connected_accounts": connected,
                "authorized_accounts": authorized,
            }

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
        if not results:
            session_status = "unauthorized"
        elif authorized == len(results):
            session_status = SESSION_AUTHORIZED
        elif authorized > 0:
            session_status = "partial"
        elif connected == 0:
            session_status = SESSION_DISCONNECTED
        else:
            session_status = "unauthorized"
        return {
            "status": "ok",
            "telegram_session": session_status,
            "database": db_status if results else "error",
            "default_folder": "not_checked",
            "account_count": len(enabled),
            "connected_accounts": connected,
            "authorized_accounts": authorized,
            "quarantined_accounts": quarantined_count,
            "accounts": {
                acc_id: {
                    "connected": is_conn,
                    "telegram_session": status,
                    "quarantined": is_q,
                }
                for acc_id, is_conn, status, is_q in results
            },
        }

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
        if (
            not has_account_registry(self.parent.state.config)
            and not has_account_registry(runtime.registry.config)
            and account_id is None
            and role is None
            and request_id is None
        ):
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
                write = request.method not in {"GET", "HEAD", "OPTIONS"}
                fingerprint = None
                if write and request_id is not None:
                    body = await request.body()
                    try:
                        intent = json.loads(body)
                    except (ValueError, UnicodeError):
                        intent = None
                    if isinstance(intent, dict):
                        intent.pop("dry_run", None)
                        intent_body = json.dumps(intent, sort_keys=True).encode()
                    else:
                        intent_body = body
                    fingerprint = request_fingerprint(
                        "http",
                        f"{request.method} {path}",
                        [
                            scope.get("query_string", b"").hex(),
                            request.headers.get("content-type"),
                            sha256(intent_body).hexdigest(),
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
            child = await runtime.get_app(selected, connect=role is None)
        except RoleSelectionError as exc:
            await JSONResponse({"detail": exc.detail()}, status_code=exc.status_code)(
                scope, receive, send
            )
            return
        except FloodWaitError as exc:
            await JSONResponse(
                {"detail": {"error": "flood_wait", "retry_after_seconds": exc.seconds}},
                status_code=429,
            )(scope, receive, send)
            return
        except AccountSelectionError as exc:
            await JSONResponse(
                {"detail": {"error": "account_selection_error", "message": str(exc)}},
                status_code=400,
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

"""Explicit account selection and lazy independent Telethon runtimes."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.errors import (
    AuthKeyError,
    AuthKeyNotFound,
    InvalidBufferError,
    SecurityError,
    ServerError,
    UnauthorizedError,
)
from telethon.errors import (
    FloodWaitError as TelethonFloodWaitError,
)
from telethon.tl.functions.updates import GetStateRequest

from telegram_assistant.config.models import AppConfig, TelegramAccountConfig
from telegram_assistant.health import default_database_path
from telegram_assistant.persistence.account_scope import account_cache_path
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.telegram_client.errors import (
    classify_account_safety_error,
    translate_flood_wait,
)
from telegram_assistant.telegram_client.roles import (
    RoleAssignment,
    RoleAssignmentStore,
    valid_role_request_id,
)
from telegram_assistant.telegram_client.session import (
    ClientFactory,
    SessionLockError,
    TelethonSessionManager,
)
from telegram_assistant.telegram_client.session_import import session_file_path

logger = logging.getLogger(__name__)
ROLE_PROBE_TIMEOUT_SECONDS = 15.0
AUTO_CLEAR_QUARANTINE_REASONS: tuple[str, ...] = ("account_banned",)
RoleProbe = Callable[[str], Awaitable[bool]]


class AccountSelectionError(ValueError):
    """The requested account cannot be selected safely."""


class RoleSelectionError(AccountSelectionError):
    status_code = 400
    error_code = "role_selection_error"

    def __init__(self, message: str, *, account_id: str | None = None):
        super().__init__(message)
        self.account_id = account_id

    def detail(self) -> dict[str, str]:
        detail = {"error": self.error_code, "message": str(self)}
        if self.account_id is not None:
            detail["account_id"] = self.account_id
        return detail


class RoleAssignmentConflict(RoleSelectionError):
    status_code = 409
    error_code = "role_assignment_conflict"


class RoleAssignmentNotFound(RoleSelectionError):
    status_code = 404
    error_code = "role_assignment_not_found"


class RoleUnavailable(RoleSelectionError):
    status_code = 503
    error_code = "role_unavailable"


class RoleAssignmentUnavailable(RoleUnavailable):
    error_code = "role_assignment_needs_review"


class RoleStateUnavailable(RoleUnavailable):
    error_code = "role_state_unavailable"


def has_account_registry(config: AppConfig | None) -> bool:
    """Distinguish a managed empty registry from a legacy single account."""
    if config is None:
        return False
    return bool(getattr(config, "accounts", None)) or bool(
        getattr(config, "account_registry_enabled", False)
    )


def _accounts(config: AppConfig):
    return config.accounts if has_account_registry(config) else {"default": config.telegram}


def resolve_account(config: AppConfig, account_id: str | None = None) -> tuple[str, AppConfig]:
    accounts = _accounts(config)
    selected = account_id if account_id is not None else config.default_account
    if selected is not None and not selected.strip():
        raise AccountSelectionError("Account ID must not be empty")
    if selected is None:
        enabled = [key for key, value in accounts.items() if getattr(value, "enabled", True)]
        if not enabled:
            raise AccountSelectionError("No enabled Telegram accounts are configured")
        if len(enabled) != 1:
            raise AccountSelectionError(
                "Account selection is ambiguous; specify --account or default_account"
            )
        selected = enabled[0]
    if selected not in accounts:
        raise AccountSelectionError(f"Unknown account: {selected}")
    account = accounts[selected]
    if not getattr(account, "enabled", True):
        raise AccountSelectionError(f"Account is disabled: {selected}")
    if isinstance(account, dict):
        account = TelegramAccountConfig.model_validate(account)
    effective = config.model_copy(update={"telegram": account})
    effective._account_id = selected
    effective._operation_database_path = str(default_database_path(config))
    return selected, effective


async def probe_role_manager(manager: TelethonSessionManager) -> bool:
    """Check only the connection and session authorization before dispatch."""
    session_file = session_file_path(manager.session_path)
    import_lock = session_file.with_name(session_file.name + ".import-lock")
    try:
        if isinstance(manager, TelethonSessionManager):
            client = await manager.get_client(quiet=True, record_identity=False)
        else:
            client = await manager.get_client(quiet=True)
    except RuntimeError as exc:
        # A local import can start between selecting the account and opening it.
        if import_lock.exists():
            raise ConnectionError("Account session is being imported") from exc
        raise
    if isinstance(client, TelegramClient):
        # Telethon's cached is_user_authorized() treats any RPCError as unauthorized.
        await client(GetStateRequest(), flood_sleep_threshold=0)
        authorized = True
    else:
        authorized = bool(await client.is_user_authorized())
    if authorized:
        ensure_fn = getattr(manager, "ensure_identity_recorded", None)
        if callable(ensure_fn):
            await ensure_fn(client, authorized=True)
        record_fn = getattr(manager, "record_authorized", None)
        if callable(record_fn):
            record_fn(True)
    return authorized


class AccountRegistry:
    """Create managers on demand without logging in to unused accounts."""

    def __init__(
        self,
        config: AppConfig,
        *,
        client_factory: ClientFactory | None = None,
        rate_gate: RateGateStore | None = None,
        database_path: Path | None = None,
    ):
        self.config = config
        self._factory = client_factory
        self._rate_gate = rate_gate
        self._database_path = Path(database_path) if database_path is not None else None
        self._managers: dict[str, TelethonSessionManager] = {}
        self._role_stores: dict[Path, RoleAssignmentStore] = {}
        self._rate_gate_stores: dict[tuple[Path, str], RateGateStore] = {}
        self._lock = threading.Lock()

    def resolve(self, account_id: str | None = None) -> tuple[str, AppConfig]:
        return resolve_account(self.config, account_id)

    def get_manager(self, account_id: str | None = None) -> TelethonSessionManager:
        selected, effective = self.resolve(account_id)
        with self._lock:
            if selected not in self._managers:
                db_path = (
                    self._database_path
                    if self._database_path is not None
                    else default_database_path(self.config)
                )
                self._managers[selected] = TelethonSessionManager(
                    effective.telegram,
                    client_factory=self._factory,
                    account_id=selected,
                    database_path=db_path,
                    identity_recorder=lambda uid, uname, _acc=selected: self.record_account_identity(
                        _acc, user_id=uid, username=uname
                    ),
                    identity_checker=lambda _acc=selected: self.has_account_identity(_acc),
                )
            return self._managers[selected]

    def get_existing_manager(self, account_id: str) -> TelethonSessionManager | None:
        """Return an already-instantiated manager without creating or connecting one."""
        with self._lock:
            return self._managers.get(account_id)

    def _get_rate_gate_store(
        self, database_path: Path | None, *, account_id: str = "default", create: bool = False
    ) -> RateGateStore | None:
        base_path = (
            database_path
            if database_path is not None
            else (
                self._database_path
                if self._database_path is not None
                else default_database_path(self.config)
            )
        )
        scoped_path = account_cache_path(base_path, account_id)
        key = (base_path, account_id)
        with self._lock:
            cached = self._rate_gate_stores.get(key)
            if cached is not None:
                return cached
        if not create and not scoped_path.exists():
            return None
        try:
            store = RateGateStore(base_path, account_id=account_id)
        except (OSError, sqlite3.Error):
            return None
        with self._lock:
            self._rate_gate_stores[key] = store
        return store

    def get_quarantine(
        self,
        account_id: str,
        *,
        database_path: Path | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Return active quarantine metadata for ``account_id`` from RateGateStore, if any."""
        if self._rate_gate is not None:
            try:
                record = self._rate_gate.get_quarantine(account_id, now=now)
                if record is not None:
                    return record
            except (OSError, sqlite3.Error):
                pass
        # Check both shared DB (account_id="default") and account-scoped DB so
        # quarantines written from either AccountRegistry or a child app are respected.
        scopes = ["default"] if account_id == "default" else ["default", account_id]
        for scope_account in scopes:
            store = self._get_rate_gate_store(
                database_path, account_id=scope_account, create=False
            )
            if store is None:
                continue
            try:
                record = store.get_quarantine(account_id, now=now)
                if record is not None:
                    return record
            except (OSError, sqlite3.Error):
                continue
        return None

    def is_quarantined(
        self,
        account_id: str,
        *,
        database_path: Path | None = None,
        now: float | None = None,
    ) -> bool:
        return self.get_quarantine(account_id, database_path=database_path, now=now) is not None

    def record_quarantine(
        self,
        account_id: str,
        reason: str,
        until_ts: float | None = None,
        *,
        database_path: Path | None = None,
        now: float | None = None,
    ) -> None:
        if self._rate_gate is not None:
            self._rate_gate.record_quarantine(account_id, reason, until_ts, now=now)
            return
        store = self._get_rate_gate_store(database_path, account_id="default", create=True)
        if store is not None:
            store.record_quarantine(account_id, reason, until_ts, now=now)

    def clear_quarantine(
        self,
        account_id: str,
        *,
        database_path: Path | None = None,
        only_reasons: Collection[str] | None = None,
    ) -> bool:
        cleared = False
        if self._rate_gate is not None:
            cleared = (
                bool(
                    self._rate_gate.clear_quarantine(
                        account_id, only_reasons=only_reasons
                    )
                )
                or cleared
            )
        scopes = ["default"] if account_id == "default" else ["default", account_id]
        for scope_account in scopes:
            store = self._get_rate_gate_store(
                database_path, account_id=scope_account, create=False
            )
            if store is not None:
                try:
                    cleared = (
                        bool(
                            store.clear_quarantine(
                                account_id, only_reasons=only_reasons
                            )
                        )
                        or cleared
                    )
                except (OSError, sqlite3.Error):
                    pass
        return cleared

    def record_account_identity(
        self,
        account_id: str,
        *,
        user_id: int | None = None,
        username: str | None = None,
        database_path: Path | None = None,
    ) -> None:
        if self._rate_gate is not None:
            self._rate_gate.record_account_identity(
                account_id, user_id=user_id, username=username
            )
            return
        db_path = (
            database_path
            if database_path is not None
            else (
                self._database_path
                if self._database_path is not None
                else default_database_path(self.config)
            )
        )
        store = self._get_rate_gate_store(db_path, account_id="default", create=True)
        if store is not None:
            store.record_account_identity(
                account_id, user_id=user_id, username=username
            )

    def list_account_identities(
        self,
        *,
        database_path: Path | None = None,
    ) -> list[dict[str, Any]]:
        if self._rate_gate is not None:
            return self._rate_gate.list_account_identities()
        db_path = (
            database_path
            if database_path is not None
            else (
                self._database_path
                if self._database_path is not None
                else default_database_path(self.config)
            )
        )
        store = self._get_rate_gate_store(db_path, account_id="default", create=False)
        if store is None:
            return []
        return store.list_account_identities()

    def has_account_identity(
        self,
        account_id: str,
        *,
        database_path: Path | None = None,
    ) -> bool:
        """Return ``True`` if ``account_id`` already has a persisted numeric user_id."""
        try:
            for row in self.list_account_identities(database_path=database_path):
                if row["account_id"] == account_id and row.get("user_id") is not None:
                    return True
        except (OSError, sqlite3.Error):
            pass
        return False

    def list_accounts(self) -> list[dict[str, object]]:
        accounts = _accounts(self.config)
        enabled = [key for key, account in accounts.items() if getattr(account, "enabled", True)]
        default = self.config.default_account
        if default is None and len(enabled) == 1:
            default = enabled[0]
        return [
            {
                "account_id": key,
                "label": account.main_account_label,
                "enabled": getattr(account, "enabled", True),
                "default": key == default,
            }
            for key, account in accounts.items()
        ]

    def list_roles(self) -> dict[str, list[str]]:
        return {role: list(pool) for role, pool in self.config.roles.items()}

    def _role_store(self, database_path: Path | None) -> RoleAssignmentStore:
        path = database_path if database_path is not None else default_database_path(self.config)
        with self._lock:
            if path not in self._role_stores:
                self._role_stores[path] = RoleAssignmentStore(path)
            return self._role_stores[path]

    async def role_assignment(
        self, request_id: str, *, database_path: Path | None = None
    ) -> RoleAssignment | None:
        """Inspect the existing binding without connecting to any account."""
        if not valid_role_request_id(request_id):
            raise RoleSelectionError(
                "Invalid request ID: use up to 128 letters, digits, dots, underscores, colons or hyphens"
            )
        try:
            return await asyncio.to_thread(self._role_store(database_path).get, request_id)
        except (OSError, sqlite3.Error) as exc:
            raise RoleStateUnavailable("Role assignment storage is unavailable") from exc

    @staticmethod
    def check_assignment(
        assignment: RoleAssignment,
        role: str | None,
        *,
        write: bool = False,
        fingerprint: str | None = None,
    ) -> None:
        if (role is not None and assignment.role != role) or (
            write and assignment.fingerprint != fingerprint
        ):
            raise RoleAssignmentConflict(
                "The request ID is already bound to another role or request",
                account_id=assignment.account_id,
            )

    async def resolve_role(
        self,
        role: str,
        request_id: str | None = None,
        *,
        write: bool = False,
        fingerprint: str | None = None,
        database_path: Path | None = None,
        probe: RoleProbe | None = None,
    ) -> str:
        """Select an authorized executor and bind writes before any domain call."""
        if write and request_id is None:
            raise RoleSelectionError(
                "A role mutation requires a request ID (--request-id, X-Telegram-Request-ID or request_id)"
            )
        probe = probe or self._probe
        if request_id is not None:
            assignment = await self.role_assignment(request_id, database_path=database_path)
            if assignment is not None:
                self.check_assignment(assignment, role, write=write, fingerprint=fingerprint)
                return await self._use_bound_account(
                    assignment, probe, database_path=database_path
                )
            if not write:
                raise RoleAssignmentNotFound("No role assignment exists for the request ID")

        pool = self.config.roles.get(role)
        if pool is None:
            raise RoleSelectionError(f"Unknown role: {role}")
        quarantined_accounts: list[str] = []
        other_unavailable = 0
        for account_id in pool:
            quarantine = await asyncio.to_thread(
                self.get_quarantine, account_id, database_path=database_path
            )
            if quarantine is not None:
                logger.warning(
                    "role candidate quarantined role=%s account_id=%s reason=%s",
                    role,
                    account_id,
                    quarantine["reason"],
                )
                quarantined_accounts.append(account_id)
                continue
            available, newly_quarantined = await self._candidate_available_with_status(
                role, account_id, probe, database_path=database_path
            )
            if not available:
                if newly_quarantined:
                    quarantined_accounts.append(account_id)
                else:
                    other_unavailable += 1
                continue
            if request_id is None:
                return account_id
            try:
                assignment = await asyncio.to_thread(
                    self._role_store(database_path).bind,
                    RoleAssignment(request_id, role, account_id, fingerprint),
                )
            except (OSError, sqlite3.Error) as exc:
                raise RoleStateUnavailable("Role assignment storage is unavailable") from exc
            self.check_assignment(assignment, role, write=write, fingerprint=fingerprint)
            if assignment.account_id == account_id:
                return account_id
            return await self._use_bound_account(
                assignment, probe, database_path=database_path
            )
        if quarantined_accounts and other_unavailable == 0:
            raise RoleUnavailable(
                f"All candidate accounts for role {role} are quarantined "
                f"({', '.join(quarantined_accounts)})"
            )
        if quarantined_accounts:
            raise RoleUnavailable(
                f"No authorized account is available for role {role} "
                f"(quarantined: {', '.join(quarantined_accounts)})"
            )
        raise RoleUnavailable(f"No authorized account is available for role {role}")

    async def _probe(self, account_id: str) -> bool:
        return await probe_role_manager(self.get_manager(account_id))

    async def _use_bound_account(
        self,
        assignment: RoleAssignment,
        probe: RoleProbe,
        *,
        database_path: Path | None = None,
    ) -> str:
        account_id = assignment.account_id
        if account_id not in self.config.roles.get(assignment.role, []):
            raise RoleAssignmentUnavailable(
                "The assigned account was removed from its role and needs review",
                account_id=account_id,
            )
        quarantine = await asyncio.to_thread(
            self.get_quarantine, account_id, database_path=database_path
        )
        if quarantine is not None:
            raise RoleAssignmentUnavailable(
                f"The request is bound to account {account_id}, which is quarantined "
                f"({quarantine['reason']}) and needs review",
                account_id=account_id,
            )
        if not await self._candidate_available(
            assignment.role, account_id, probe, database_path=database_path
        ):
            raise RoleAssignmentUnavailable(
                f"The request is bound to account {account_id}, which is unavailable and needs review",
                account_id=account_id,
            )
        return account_id

    async def _candidate_available(
        self,
        role: str,
        account_id: str,
        probe: RoleProbe,
        *,
        database_path: Path | None = None,
    ) -> bool:
        available, _ = await self._candidate_available_with_status(
            role, account_id, probe, database_path=database_path
        )
        return available

    async def _candidate_available_with_status(
        self,
        role: str,
        account_id: str,
        probe: RoleProbe,
        *,
        database_path: Path | None = None,
    ) -> tuple[bool, bool]:
        try:
            _, effective = self.resolve(account_id)
        except AccountSelectionError:
            logger.info(
                "role candidate disabled or missing role=%s account_id=%s", role, account_id
            )
            return False, False
        quarantine_seconds = getattr(
            effective.telegram, "peer_flood_quarantine_seconds", 86400
        )
        try:
            async with asyncio.timeout(ROLE_PROBE_TIMEOUT_SECONDS):
                if await probe(account_id):
                    return True, False
        except TelethonFloodWaitError as exc:
            raise translate_flood_wait(exc) from exc
        except Exception as exc:
            cls_name = type(exc).__name__
            rpc_message = getattr(exc, "message", None)
            combined_upper = " ".join(
                part
                for part in (
                    cls_name,
                    str(exc),
                    rpc_message if isinstance(rpc_message, str) else "",
                )
                if part
            ).upper()
            if (
                cls_name == "AuthKeyUnregisteredError"
                or "AUTH_KEY_UNREGISTERED" in combined_upper
            ):
                logger.info(
                    "role candidate unauthorized (unregistered auth key) role=%s account_id=%s",
                    role,
                    account_id,
                )
                return False, False
            safety = classify_account_safety_error(
                exc, account_id=account_id, quarantine_seconds=quarantine_seconds
            )
            if safety is not None:
                until_ts = (
                    time.time() + safety.quarantine_seconds
                    if safety.quarantine_seconds is not None
                    else None
                )
                try:
                    await asyncio.to_thread(
                        self.record_quarantine,
                        account_id,
                        safety.code,
                        until_ts,
                        database_path=database_path,
                    )
                except (OSError, sqlite3.Error):
                    logger.warning(
                        "role candidate quarantine record failed account_id=%s",
                        account_id,
                        exc_info=True,
                    )
                logger.warning(
                    "role candidate quarantined on probe role=%s account_id=%s code=%s",
                    role,
                    account_id,
                    safety.code,
                )
                return False, True
            if isinstance(
                exc,
                (
                    SessionLockError,
                    OSError,
                    sqlite3.Error,
                    AuthKeyError,
                    AuthKeyNotFound,
                    InvalidBufferError,
                    SecurityError,
                    ServerError,
                    UnauthorizedError,
                ),
            ):
                logger.info(
                    "role candidate unavailable role=%s account_id=%s error_type=%s",
                    role,
                    account_id,
                    type(exc).__name__,
                )
                return False, False
            raise
        logger.info("role candidate unauthorized role=%s account_id=%s", role, account_id)
        return False, False

    async def disconnect(self) -> None:
        results = await asyncio.gather(
            *(manager.disconnect() for manager in list(self._managers.values())),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise BaseExceptionGroup("Account disconnect failed", errors)


def collect_sibling_protected_accounts(
    config: AppConfig, database_path: Path | None = None
) -> frozenset[str]:
    """Return normalized identifiers for all sibling technical accounts.

    Combines configured ``username``, ``user_id``, ``reserve_admins``, and
    ``reserve_members`` across ``config.telegram`` and ``config.accounts`` with
    any persisted ``account_identities`` in ``database_path``.
    """
    from telegram_assistant.members.service import normalize_user_ref

    protected: set[str] = set()

    def _add_ref(raw: str | int | None) -> None:
        if raw is None:
            return
        text = str(raw).strip()
        if not text:
            return
        try:
            protected.add(normalize_user_ref(text).value)
        except ValueError:
            pass

    def _add_uid(raw_uid: Any) -> None:
        if raw_uid is None or isinstance(raw_uid, bool):
            return
        try:
            uid_int = int(raw_uid)
        except (TypeError, ValueError):
            return
        if uid_int > 0:
            _add_ref(str(uid_int))

    profiles: list[Any] = [config.telegram, *config.accounts.values()]
    for profile in profiles:
        if isinstance(profile, dict):
            uname = profile.get("username")
            uid = profile.get("user_id")
            r_admins = profile.get("reserve_admins") or ()
            r_members = profile.get("reserve_members") or ()
        else:
            uname = getattr(profile, "username", None)
            uid = getattr(profile, "user_id", None)
            r_admins = getattr(profile, "reserve_admins", ()) or ()
            r_members = getattr(profile, "reserve_members", ()) or ()
        _add_uid(uid)
        if isinstance(uname, str) and uname.strip():
            _add_ref(f"@{uname.strip().lstrip('@')}")
        for entry in r_admins:
            _add_ref(entry)
        for entry in r_members:
            _add_ref(entry)

    db_path = (
        Path(database_path)
        if database_path is not None
        else default_database_path(config)
    )
    if db_path.exists():
        try:
            store = RateGateStore(db_path, account_id="default")
            for row in store.list_account_identities():
                uname = row.get("username")
                uid = row.get("user_id")
                _add_uid(uid)
                if isinstance(uname, str) and uname.strip():
                    _add_ref(f"@{uname.strip().lstrip('@')}")
        except (OSError, sqlite3.Error):
            pass

    return frozenset(protected)

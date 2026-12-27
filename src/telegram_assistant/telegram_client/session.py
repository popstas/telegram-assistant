"""Telethon session wrapper used by HTTP, CLI, and worker surfaces."""

from __future__ import annotations

import asyncio
import getpass
import inspect
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from telegram_assistant.config.models import AppConfig, TelegramConfig
from telegram_assistant.telegram_client.proxy import parse_proxy_url
from telegram_assistant.telegram_client.session_import import (
    ensure_code_login_profile,
    session_file_path,
)

logger = logging.getLogger(__name__)

DEFAULT_SESSION_LOCK_TIMEOUT_SECONDS = 0.2
DEFAULT_CLI_SESSION_LOCK_TIMEOUT_SECONDS = 30.0


class SessionLockError(RuntimeError):
    """Raised when another process already holds the lock for a session file."""


class _TelethonLike(Protocol):
    """Minimal slice of :class:`telethon.TelegramClient` we rely on."""

    async def connect(self) -> Any: ...

    async def disconnect(self) -> Any: ...

    async def is_user_authorized(self) -> bool: ...

    async def get_me(self) -> Any: ...

    async def send_code_request(self, phone: str) -> Any: ...

    async def sign_in(self, *args: Any, **kwargs: Any) -> Any: ...


ClientFactory = Callable[..., _TelethonLike]


@dataclass(frozen=True)
class SessionState:
    """Snapshot of the Telethon session for callers that only need status."""

    authorized: bool
    account_label: str
    session_path: str
    me: Any | None = None


def _supports_cancel_check(acquire_fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(acquire_fn).parameters
    except (TypeError, ValueError):
        return False
    return "cancel_check" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _default_factory(
    session_path: str,
    api_id: int,
    api_hash: str,
    *,
    proxy: dict | None = None,
    catch_up: bool = False,
    auto_post_login: bool = True,
    tz_offset: int | None = None,
    flood_sleep_threshold: int = 10,
) -> _TelethonLike:
    # Imported lazily so tests do not require Telethon to be installed or for
    # the import to succeed before they are able to swap in a mock factory.
    from telegram_assistant.telegram_client.session_import import create_session_client

    kwargs: dict = {
        "flood_sleep_threshold": flood_sleep_threshold,
        "auto_post_login": auto_post_login,
    }
    if catch_up:
        kwargs["catch_up"] = True
    if tz_offset is not None:
        kwargs["tz_offset"] = tz_offset
    if proxy is not None:
        try:
            import python_socks  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "Proxy support requires python-socks[asyncio]. "
                "Install with: pip install 'python-socks[asyncio]'"
            ) from exc
        kwargs["proxy"] = proxy
    return create_session_client(session_path, api_id, api_hash, **kwargs)


# Captured before tests can monkeypatch `_default_factory` so production
# side-effects (mkdir, interprocess FileLock, opentele2 kwargs, code-login
# profile creation) only run for the real factory, not mock lambdas.
_REAL_DEFAULT_FACTORY = _default_factory


class TelethonSessionManager:
    """Owns one Telethon client across the process lifecycle."""

    def __init__(
        self,
        telegram_config: TelegramConfig,
        *,
        client_factory: ClientFactory | None = None,
        lock_session: bool | None = None,
        lock_timeout_seconds: float | None = None,
        account_id: str | None = None,
        database_path: Path | None = None,
        identity_recorder: Callable[[int | None, str | None], None] | None = None,
        identity_checker: Callable[[], bool] | None = None,
    ) -> None:
        self._config = telegram_config
        self._factory: ClientFactory = client_factory or _default_factory
        self._client: _TelethonLike | None = None
        self._lock = asyncio.Lock()
        self._connected = False
        self._before_connect = None
        self._lock_session = lock_session
        if lock_timeout_seconds is not None:
            resolved_lock_timeout = float(lock_timeout_seconds)
        else:
            cfg_lock_timeout = getattr(telegram_config, "session_lock_timeout_seconds", None)
            resolved_lock_timeout = (
                float(cfg_lock_timeout)
                if cfg_lock_timeout is not None
                else DEFAULT_SESSION_LOCK_TIMEOUT_SECONDS
            )
        self._lock_timeout = max(resolved_lock_timeout, 0.0)
        self._account_id = account_id
        self._database_path = Path(database_path) if database_path is not None else None
        self._identity_recorder = identity_recorder
        self._identity_checker = identity_checker
        self._identity_recorded = False
        self._session_file_lock: FileLock | None = None
        self._last_authorized: bool | None = None
        self._last_auth_checked_at: float = 0.0
        self._last_me: Any | None = None

    def configure_watcher(self, before_connect) -> None:
        if before_connect is not None and self._client is not None:
            raise RuntimeError("Configure the watcher before connecting its account")
        self._before_connect = before_connect

    @property
    def config(self) -> TelegramConfig:
        return self._config

    @property
    def session_path(self) -> str:
        return self._config.session_path

    @property
    def account_label(self) -> str:
        return self._config.main_account_label

    @property
    def is_connected(self) -> bool:
        """Return ``True`` when the underlying client is currently connected."""
        if self._client is None or not self._connected:
            return False
        fn = getattr(self._client, "is_connected", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return True

    def _record_identity(self, me: Any) -> bool:
        if me is None:
            return False
        raw_id = getattr(me, "id", None)
        user_id = (
            int(raw_id)
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0
            else None
        )
        raw_username = getattr(me, "username", None)
        username = (
            raw_username.strip().lstrip("@") or None
            if isinstance(raw_username, str)
            else None
        )
        if user_id is None and username is None:
            return False
        try:
            if self._identity_recorder is not None:
                self._identity_recorder(user_id, username)
            elif self._database_path is not None:
                from telegram_assistant.persistence.rate_gate import RateGateStore

                RateGateStore(
                    self._database_path, account_id="default"
                ).record_account_identity(
                    self._account_id or "default",
                    user_id=user_id,
                    username=username,
                )
            else:
                return False
        except Exception:
            logger.debug("failed to persist account identity", exc_info=True)
            return False
        if user_id is not None:
            self._identity_recorded = True
        return True

    def has_recorded_identity(self) -> bool:
        """Return ``True`` when a numeric user_id for this account is already persisted."""
        if self._identity_recorded:
            return True
        if self._identity_checker is not None:
            try:
                if self._identity_checker():
                    self._identity_recorded = True
                    return True
            except Exception:
                logger.debug("failed to check account identity cache", exc_info=True)
            return False
        if self._database_path is None:
            # No persistence target configured (e.g. standalone in-memory manager).
            return self._identity_recorder is None
        if not self._database_path.exists():
            return False
        try:
            from telegram_assistant.persistence.rate_gate import RateGateStore

            target = self._account_id or "default"
            for row in RateGateStore(
                self._database_path, account_id="default"
            ).list_account_identities():
                if row["account_id"] == target and row.get("user_id") is not None:
                    self._identity_recorded = True
                    return True
        except Exception:
            logger.debug("failed to check persisted account identities", exc_info=True)
        return False

    async def ensure_identity_recorded(
        self,
        client: _TelethonLike | None = None,
        *,
        authorized: bool | None = None,
    ) -> Any | None:
        """Fetch and persist ``get_me()`` once when no stored user_id exists."""
        if self.has_recorded_identity():
            return self._last_me
        target = client if client is not None else self._client
        if target is None or authorized is False:
            return None
        if authorized is None:
            is_auth_fn = getattr(target, "is_user_authorized", None)
            if not callable(is_auth_fn):
                return None
            try:
                authorized = bool(await is_auth_fn())
            except Exception:
                logger.debug(
                    "skipping identity lookup; authorization check failed account_id=%s",
                    self._account_id,
                    exc_info=True,
                )
                return None
            if not authorized:
                return None
        get_me_fn = getattr(target, "get_me", None)
        if not callable(get_me_fn):
            return None
        try:
            me = await get_me_fn()
        except Exception:
            logger.debug(
                "failed to fetch account identity via get_me account_id=%s",
                self._account_id,
                exc_info=True,
            )
            return None
        if me is not None:
            self.record_authorized(True, me=me)
        return me

    def record_authorized(
        self,
        authorized: bool,
        *,
        me: Any | None = None,
        now: float | None = None,
    ) -> None:
        """Update cached authorization metadata used by passive health probes."""
        self._last_authorized = bool(authorized)
        self._last_auth_checked_at = float(now) if now is not None else time.monotonic()
        if me is not None or not authorized:
            self._last_me = me
        if me is not None and authorized:
            self._record_identity(me)

    def _should_acquire_file_lock(self, session_file: Path) -> bool:
        if self._lock_session is False:
            return False
        return self._lock_session is True or self._factory is _REAL_DEFAULT_FACTORY

    def _new_session_file_lock(self, session_file: Path) -> FileLock:
        session_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = str(session_file) + ".lock"
        return FileLock(
            lock_path,
            timeout=self._lock_timeout,
            thread_local=False,
            preserve_lock_file=True,
            fallback_to_soft=False,
        )

    def _session_lock_error(self, session_file: Path) -> SessionLockError:
        return SessionLockError(
            f"Telegram session '{session_file}' is already locked by another process; "
            "refusing concurrent open to prevent AUTH_KEY_DUPLICATED"
        )

    def _acquire_session_file_lock(self, session_file: Path) -> None:
        if self._session_file_lock is not None and self._session_file_lock.is_locked:
            return
        if not self._should_acquire_file_lock(session_file):
            return
        file_lock = self._new_session_file_lock(session_file)
        try:
            file_lock.acquire()
        except FileLockTimeout as exc:
            raise self._session_lock_error(session_file) from exc
        self._session_file_lock = file_lock

    async def _acquire_session_file_lock_async(self, session_file: Path) -> None:
        if self._session_file_lock is not None and self._session_file_lock.is_locked:
            return
        if not self._should_acquire_file_lock(session_file):
            return
        file_lock = self._new_session_file_lock(session_file)
        cancel_event = threading.Event()
        guard = threading.Lock()

        def _acquire() -> None:
            if cancel_event.is_set():
                return
            try:
                if _supports_cancel_check(file_lock.acquire):
                    file_lock.acquire(cancel_check=cancel_event.is_set)
                else:
                    file_lock.acquire()
            except FileLockTimeout as exc:
                if cancel_event.is_set():
                    return
                raise self._session_lock_error(session_file) from exc
            with guard:
                if cancel_event.is_set():
                    try:
                        file_lock.release()
                    except Exception:
                        logger.warning("telethon session lock release failed", exc_info=True)
                    return
                self._session_file_lock = file_lock

        try:
            await asyncio.to_thread(_acquire)
        except BaseException:
            with guard:
                cancel_event.set()
                if self._session_file_lock is file_lock:
                    self._release_session_file_lock()
            raise

    def _release_session_file_lock(self) -> None:
        file_lock = self._session_file_lock
        self._session_file_lock = None
        if file_lock is not None and file_lock.is_locked:
            try:
                file_lock.release()
            except Exception:
                logger.warning("telethon session lock release failed", exc_info=True)

    def __del__(self) -> None:
        self._release_session_file_lock()

    async def get_client(
        self,
        *,
        quiet: bool = False,
        record_identity: bool = True,
    ) -> _TelethonLike:
        """Return a connected client, creating one on first use.

        If ``connect()`` raises, the cached client is dropped so a later call
        retries from scratch (and so HTTP backend factories that gate on
        ``_client is None`` correctly observe the disconnected state instead
        of handing out a client that never finished connecting).

        ``quiet=True`` demotes the routine "connect start/success" lines to
        DEBUG so the repeating ``/health`` probe does not spam INFO logs;
        warnings/errors are always logged. Defaults to INFO for normal callers.
        """
        async with self._lock:
            is_connected = getattr(self._client, "is_connected", None)
            if self._client is not None and self._connected:
                if is_connected is None or is_connected():
                    return self._client
            session_file = session_file_path(self._config.session_path)
            if session_file.with_name(session_file.name + ".import-lock").exists():
                raise RuntimeError("Session import is in progress; retry after it completes")
            session_path = str(session_file)
            proxy = parse_proxy_url(self._config.proxy_url)
            factory_kwargs: dict = {"proxy": proxy} if proxy is not None else {}
            if self._factory is _REAL_DEFAULT_FACTORY:
                if self._before_connect is not None:
                    factory_kwargs["catch_up"] = True
                factory_kwargs["auto_post_login"] = getattr(
                    self._config, "auto_post_login", True
                )
                factory_kwargs["flood_sleep_threshold"] = getattr(
                    self._config, "flood_sleep_threshold", 10
                )
                tz_offset = getattr(self._config, "tz_offset", None)
                if tz_offset is not None:
                    factory_kwargs["tz_offset"] = tz_offset
                Path(session_path).parent.mkdir(parents=True, exist_ok=True)
            elif self._lock_session is True:
                Path(session_path).parent.mkdir(parents=True, exist_ok=True)
            await self._acquire_session_file_lock_async(session_file)
            client = self._client
            if client is None:
                try:
                    client = self._factory(
                        session_path,
                        self._config.api_id,
                        self._config.api_hash,
                        **factory_kwargs,
                    )
                except BaseException:
                    self._release_session_file_lock()
                    raise
                self._client = client
            started = time.perf_counter()
            connect_log = logger.debug if quiet else logger.info
            connect_log(
                "telethon connect start account_label=%s session_path=%s",
                self.account_label,
                session_path,
            )
            try:
                if self._before_connect is not None:
                    await self._before_connect(client)
                await client.connect()
            except BaseException:
                self._client = None
                self._connected = False
                try:
                    await client.disconnect()
                except Exception:
                    logger.warning("telethon failed connection cleanup", exc_info=True)
                finally:
                    self._release_session_file_lock()
                raise
            self._connected = True
            connect_log(
                "telethon connect success account_label=%s session_path=%s duration_ms=%s",
                self.account_label,
                session_path,
                int((time.perf_counter() - started) * 1000),
            )
            if record_identity:
                await self.ensure_identity_recorded(client)
            return client

    async def disconnect(self) -> None:
        async with self._lock:
            client = self._client
            self._client = None
            self._connected = False
            self._identity_recorded = False
            self._last_authorized = None
            self._last_auth_checked_at = 0.0
            self._last_me = None
            try:
                if client is not None:
                    await client.disconnect()
            finally:
                self._release_session_file_lock()

    async def reset(self) -> None:
        """Drop the in-memory client (next call will reconnect)."""
        await self.disconnect()

    def session_path_exists(self) -> bool:
        return session_file_path(self._config.session_path).exists()

    async def state(self, *, quiet: bool = False) -> SessionState:
        """Probe the client and return a snapshot of its authorization state.

        ``quiet=True`` demotes the routine probe lines (and the underlying
        connect logs) to DEBUG so the repeating ``/health`` probe stays quiet
        at INFO. Defaults to INFO for the CLI ``health`` command and other
        callers.
        """
        state_log = logger.debug if quiet else logger.info
        state_log("telethon state start account_label=%s", self.account_label)
        client = await self.get_client(quiet=quiet, record_identity=False)
        authorized = await client.is_user_authorized()
        state_log(
            "telethon state authorization account_label=%s authorized=%s",
            self.account_label,
            bool(authorized),
        )
        me = await client.get_me() if authorized else None
        self.record_authorized(bool(authorized), me=me)
        if me is not None:
            state_log(
                "telethon get_me success account_label=%s user_id=%s username=%s",
                self.account_label,
                getattr(me, "id", None),
                getattr(me, "username", None),
            )
        return SessionState(
            authorized=bool(authorized),
            account_label=self.account_label,
            session_path=self.session_path,
            me=me,
        )

    async def cached_state(
        self,
        *,
        ttl_seconds: float = 60.0,
        active_probe: bool = False,
        quiet: bool = True,
        now: float | None = None,
    ) -> SessionState:
        """Return session state without waking disconnected accounts or spamming ``get_me``.

        When ``active_probe=True``, delegates to :meth:`state`. Otherwise:
        - If not currently connected, returns an unauthorized snapshot without
          calling ``connect()`` or ``get_me()``.
        - If connected and the cached authorization is within ``ttl_seconds``,
          returns the cached snapshot with zero Telegram RPCs.
        - If connected and the cache is stale, calls ``is_user_authorized()``
          (never ``get_me()``) and refreshes the TTL cache.
        """
        if active_probe:
            return await self.state(quiet=quiet)
        if not self.is_connected or self._client is None:
            return SessionState(
                authorized=False,
                account_label=self.account_label,
                session_path=self.session_path,
                me=None,
            )
        current = float(now) if now is not None else time.monotonic()
        if (
            self._last_authorized is not None
            and ttl_seconds > 0
            and (current - self._last_auth_checked_at) < ttl_seconds
        ):
            return SessionState(
                authorized=self._last_authorized,
                account_label=self.account_label,
                session_path=self.session_path,
                me=self._last_me,
            )
        authorized = bool(await self._client.is_user_authorized())
        self.record_authorized(authorized, me=self._last_me if authorized else None, now=current)
        return SessionState(
            authorized=authorized,
            account_label=self.account_label,
            session_path=self.session_path,
            me=self._last_me,
        )

    async def interactive_login(
        self,
        *,
        phone_prompt: Callable[[], str] | None = None,
        code_prompt: Callable[[], str] | None = None,
        password_prompt: Callable[[], str] | None = None,
    ) -> SessionState:
        """Run an interactive Telethon login if the session is not yet authorized.

        Returns the resulting :class:`SessionState`. When the session is already
        authorized the prompts are not invoked and the existing identity is
        returned unchanged.
        """
        phone_prompt = phone_prompt or (
            lambda: input("Phone (international format, +...): ").strip()
        )
        code_prompt = code_prompt or (lambda: input("Login code: ").strip())
        password_prompt = password_prompt or (lambda: getpass.getpass("2FA password: "))

        if self._factory is _REAL_DEFAULT_FACTORY:
            ensure_code_login_profile(
                self._config.session_path,
                self._config.api_id,
                self._config.api_hash,
                tz_offset=getattr(self._config, "tz_offset", None),
            )

        client = await self.get_client(record_identity=False)
        if await client.is_user_authorized():
            me = await client.get_me()
            self.record_authorized(True, me=me)
            return SessionState(
                authorized=True,
                account_label=self.account_label,
                session_path=self.session_path,
                me=me,
            )

        phone = phone_prompt()
        if not phone:
            raise ValueError("Phone number is required to authenticate.")
        await client.send_code_request(phone)
        code = code_prompt()
        if not code:
            raise ValueError("Login code is required to authenticate.")

        # Telethon raises SessionPasswordNeededError when 2FA is enabled. We
        # import it lazily so the module does not require telethon at import
        # time (tests inject a fake client).
        try:
            await client.sign_in(phone=phone, code=code)
        except Exception as exc:  # pragma: no cover - branch covered via test double
            if not _is_password_needed(exc):
                raise
            password = password_prompt()
            if not password:
                raise ValueError("2FA password is required to authenticate.") from exc
            await client.sign_in(password=password)

        me = await client.get_me()
        self.record_authorized(True, me=me)
        return SessionState(
            authorized=True,
            account_label=self.account_label,
            session_path=self.session_path,
            me=me,
        )


def _is_password_needed(exc: BaseException) -> bool:
    """Return True if ``exc`` indicates that Telegram 2FA is required."""
    name = type(exc).__name__
    if name == "SessionPasswordNeededError":
        return True
    try:  # pragma: no cover - import guarded
        from telethon.errors import SessionPasswordNeededError

        return isinstance(exc, SessionPasswordNeededError)
    except Exception:  # pragma: no cover
        return False


_SHARED_MANAGER: TelethonSessionManager | None = None


def configure_shared_manager(
    config: AppConfig,
    *,
    client_factory: ClientFactory | None = None,
) -> TelethonSessionManager:
    """Install a process-wide session manager built from ``config``."""
    global _SHARED_MANAGER
    from telegram_assistant.health import default_database_path

    _SHARED_MANAGER = TelethonSessionManager(
        config.telegram,
        client_factory=client_factory,
        account_id=getattr(config, "account_id", None) or "default",
        database_path=default_database_path(config),
    )
    return _SHARED_MANAGER


def get_shared_manager() -> TelethonSessionManager:
    if _SHARED_MANAGER is None:
        raise RuntimeError(
            "Telethon session manager has not been configured. Call "
            "configure_shared_manager(config) at startup before requesting the client."
        )
    return _SHARED_MANAGER


async def get_client() -> _TelethonLike:
    """Return the shared Telethon client (connecting it if necessary)."""
    return await get_shared_manager().get_client()


async def session_state() -> SessionState:
    """Return the shared session state snapshot."""
    return await get_shared_manager().state()


async def interactive_login(
    *,
    phone_prompt: Callable[[], str] | None = None,
    code_prompt: Callable[[], str] | None = None,
    password_prompt: Callable[[], str] | None = None,
) -> SessionState:
    """Run interactive login against the shared manager."""
    return await get_shared_manager().interactive_login(
        phone_prompt=phone_prompt,
        code_prompt=code_prompt,
        password_prompt=password_prompt,
    )


async def reset_client() -> None:
    """Drop the shared client (next call reconnects)."""
    if _SHARED_MANAGER is not None:
        await _SHARED_MANAGER.reset()


def _reset_shared_for_tests() -> None:
    """Test-only helper to clear the module-level singleton."""
    global _SHARED_MANAGER
    _SHARED_MANAGER = None

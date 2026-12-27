"""Service-wide health probes used by both `GET /health` and `health` CLI."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from telegram_assistant.config.models import AppConfig
from telegram_assistant.telegram_client.session import (
    TelethonSessionManager,
)

logger = logging.getLogger(__name__)

SessionProbe = Callable[[], Awaitable[str]]
DatabaseProbe = Callable[[], Awaitable[str]]
FolderProbe = Callable[[], Awaitable[str]]

STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
SESSION_AUTHORIZED = "authorized"
SESSION_UNAUTHORIZED = "unauthorized"
SESSION_DISCONNECTED = "disconnected"
SESSION_TIMEOUT = "timeout"
DATABASE_OK = "ok"
DATABASE_ERROR = "error"
FOLDER_OK = "ok"
FOLDER_MISSING = "missing"
FOLDER_NOT_CHECKED = "not_checked"
DEFAULT_TELEGRAM_PROBE_TIMEOUT_SECONDS = 10.0
DEFAULT_HEALTH_AUTH_CACHE_TTL_SECONDS = 60.0


@dataclass(frozen=True)
class HealthReport:
    """Result of a single `/health` probe sweep."""

    status: str
    telegram_session: str
    database: str
    default_folder: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def default_database_path(config: AppConfig) -> Path:
    """Database file path derived from the Telethon session location."""
    shared_path = getattr(config, '_operation_database_path', None)
    if shared_path is not None:
        return Path(shared_path)
    session = Path(config.telegram.session_path).expanduser()
    return session.parent / "state.db"


async def probe_telegram_session(manager: TelethonSessionManager | None) -> str:
    """Return ``authorized``/``unauthorized``/``timeout`` without raising."""
    if manager is None:
        return SESSION_UNAUTHORIZED
    try:
        state = await manager.state(quiet=True)
    except TimeoutError:
        return SESSION_TIMEOUT
    except Exception:
        return SESSION_UNAUTHORIZED
    return SESSION_AUTHORIZED if state.authorized else SESSION_UNAUTHORIZED


async def probe_database(database_path: Path) -> str:
    """Verify the SQLite database file is reachable and queryable."""
    try:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        # `with sqlite3.connect(...)` only commits/rolls back on exit; it does
        # not close the connection. Wrap in `closing(...)` so liveness-probe
        # traffic doesn't leak descriptors until GC finalizes them.
        with closing(sqlite3.connect(str(database_path))) as conn:
            conn.execute("SELECT 1").fetchone()
        return DATABASE_OK
    except Exception:
        return DATABASE_ERROR


async def probe_default_folder(
    manager: TelethonSessionManager | None,
    folder_name: str,
    *,
    folder_id: int | None = None,
) -> str:
    """Probe whether the configured chat folder exists in Telegram.

    Reports ``missing`` when the Telethon session is unauthorized, when the
    folder cannot be listed, or when no folder matches ``folder_name`` (and
    ``folder_id``, when supplied). The probe never auto-creates a folder.
    """
    if manager is None:
        return FOLDER_MISSING
    try:
        state = await manager.state(quiet=True)
    except Exception:
        return FOLDER_MISSING
    if not state.authorized:
        return FOLDER_MISSING
    return await _resolve_folder_status(
        manager, folder_name, folder_id=folder_id
    )


async def _resolve_folder_status(
    manager: TelethonSessionManager,
    folder_name: str,
    *,
    folder_id: int | None = None,
) -> str:
    """Resolve folder presence on an already-known-authorized session.

    Split out from :func:`probe_default_folder` so :func:`collect_health` can
    skip the redundant ``state()`` round-trip when it has already confirmed the
    session is authorized.
    """
    try:
        client = await manager.get_client(quiet=True)
    except Exception:
        return FOLDER_MISSING
    try:
        from telegram_assistant.folders import (
            TelethonFolderBackend,
            resolve_folder,
        )

        backend = TelethonFolderBackend(client)
        await resolve_folder(
            backend, folder_name=folder_name, folder_id=folder_id
        )
    except Exception:
        return FOLDER_MISSING
    return FOLDER_OK


async def _probe_session_only(
    manager: TelethonSessionManager | None,
    *,
    timeout_seconds: float = DEFAULT_TELEGRAM_PROBE_TIMEOUT_SECONDS,
    active_probe: bool = True,
    auth_cache_ttl_seconds: float = DEFAULT_HEALTH_AUTH_CACHE_TTL_SECONDS,
) -> tuple[str, str]:
    """Return Telegram account health without probing folders.

    When ``active_probe=False``, avoids waking disconnected accounts or calling
    ``get_me()`` on every probe — reports :data:`SESSION_DISCONNECTED` for
    sleeping managers and uses TTL-cached authorization for connected ones.
    """
    if manager is None:
        logger.debug("telegram health probe skipped reason=no_session_manager")
        return SESSION_UNAUTHORIZED, FOLDER_NOT_CHECKED
    if not active_probe:
        is_connected = getattr(manager, "is_connected", None)
        if isinstance(is_connected, bool) and not is_connected:
            return SESSION_DISCONNECTED, FOLDER_NOT_CHECKED
        cached_state_fn = getattr(manager, "cached_state", None)
        if callable(cached_state_fn):
            try:
                state = await asyncio.wait_for(
                    cached_state_fn(
                        ttl_seconds=auth_cache_ttl_seconds,
                        active_probe=False,
                        quiet=True,
                    ),
                    timeout=timeout_seconds,
                )
            except TimeoutError:
                logger.warning(
                    "telegram health cached session state timeout timeout_seconds=%s",
                    timeout_seconds,
                )
                return SESSION_TIMEOUT, FOLDER_NOT_CHECKED
            except Exception as exc:
                logger.warning(
                    "telegram health cached session state failed error_type=%s error=%s",
                    type(exc).__name__,
                    exc,
                )
                return SESSION_UNAUTHORIZED, FOLDER_NOT_CHECKED
            session_status = (
                SESSION_AUTHORIZED if state.authorized else SESSION_UNAUTHORIZED
            )
            return session_status, FOLDER_NOT_CHECKED
    logger.debug("telegram health probe start")
    try:
        state = await asyncio.wait_for(
            manager.state(quiet=True), timeout=timeout_seconds
        )
    except TimeoutError:
        logger.warning(
            "telegram health session state timeout timeout_seconds=%s",
            timeout_seconds,
        )
        return SESSION_TIMEOUT, FOLDER_NOT_CHECKED
    except Exception as exc:
        logger.warning(
            "telegram health session state failed error_type=%s error=%s",
            type(exc).__name__,
            exc,
        )
        return SESSION_UNAUTHORIZED, FOLDER_NOT_CHECKED
    logger.debug(
        "telegram health session state result authorized=%s",
        bool(state.authorized),
    )
    session_status = SESSION_AUTHORIZED if state.authorized else SESSION_UNAUTHORIZED
    return session_status, FOLDER_NOT_CHECKED


async def collect_health(
    config: AppConfig,
    *,
    session_manager: TelethonSessionManager | None = None,
    database_path: Path | None = None,
    session_probe: SessionProbe | None = None,
    database_probe: DatabaseProbe | None = None,
    folder_probe: FolderProbe | None = None,
    telegram_probe_timeout_seconds: float = DEFAULT_TELEGRAM_PROBE_TIMEOUT_SECONDS,
    active_probe: bool = True,
    auth_cache_ttl_seconds: float = DEFAULT_HEALTH_AUTH_CACHE_TTL_SECONDS,
) -> HealthReport:
    """Run the three probes concurrently-safe and bundle their results.

    `status` is ``ok`` when the database is reachable and the Telegram probe
    completes (even if the session is ``unauthorized`` or ``disconnected``, so
    HTTP liveness stays reachable during initial setup before ``auth``).
    `status` is ``degraded`` when the Telegram session probe times out
    (``telegram_session == "timeout"``) or the database probe fails.
    """
    db_path = database_path if database_path is not None else default_database_path(config)
    database_status = await (
        database_probe() if database_probe is not None else probe_database(db_path)
    )

    # Production path (no injected probes): fetch the session state exactly once.
    # Folder existence is intentionally not checked from aggregate health;
    # callers that need it can still inject or call a folder probe explicitly.
    if session_probe is None and folder_probe is None:
        try:
            session_status, folder_status = await _probe_session_only(
                session_manager,
                timeout_seconds=telegram_probe_timeout_seconds,
                active_probe=active_probe,
                auth_cache_ttl_seconds=auth_cache_ttl_seconds,
            )
        except Exception as exc:
            logger.warning(
                "telegram health probe failed error_type=%s error=%s",
                type(exc).__name__,
                exc,
            )
            session_status, folder_status = SESSION_UNAUTHORIZED, FOLDER_NOT_CHECKED
    else:
        folder_name = config.telegram.default_chat_folder.folder_name
        folder_id = config.telegram.default_chat_folder.folder_id
        try:
            session_status = await asyncio.wait_for(
                session_probe()
                if session_probe is not None
                else probe_telegram_session(session_manager),
                timeout=telegram_probe_timeout_seconds,
            )
        except TimeoutError:
            session_status = SESSION_TIMEOUT
        except Exception:
            session_status = SESSION_UNAUTHORIZED
        try:
            folder_status = await asyncio.wait_for(
                folder_probe()
                if folder_probe is not None
                else probe_default_folder(
                    session_manager, folder_name, folder_id=folder_id
                ),
                timeout=telegram_probe_timeout_seconds,
            )
        except Exception:
            folder_status = FOLDER_MISSING

    overall_status = (
        STATUS_DEGRADED
        if session_status == SESSION_TIMEOUT or database_status == DATABASE_ERROR
        else STATUS_OK
    )
    return HealthReport(
        status=overall_status,
        telegram_session=session_status,
        database=database_status,
        default_folder=folder_status,
    )

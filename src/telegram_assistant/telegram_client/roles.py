"""Durable role assignments shared by CLI, HTTP and MCP."""

from __future__ import annotations

import json
import re
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from filelock import FileLock
from pydantic import SecretStr

from telegram_assistant.persistence.schema import connect

_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_ROLE_ASSIGNMENTS_DDL = """
CREATE TABLE IF NOT EXISTS role_assignments (
    request_id TEXT PRIMARY KEY NOT NULL,
    role TEXT NOT NULL,
    account_id TEXT NOT NULL,
    fingerprint TEXT
)
"""


def valid_role_request_id(request_id: str) -> bool:
    return _REQUEST_ID.fullmatch(request_id) is not None


_SECRET_KEY_MARKERS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_hash",
    "passphrase",
    "authorization",
    "cookie",
    "credential",
)


def _is_secret_key(key: object) -> bool:
    lowered = str(key).lower()
    return any(marker in lowered for marker in _SECRET_KEY_MARKERS)


def _is_secret_str(value: object) -> bool:
    return isinstance(value, SecretStr) or type(value).__name__ == "SecretStr"


def _sanitize_fingerprint_value(obj: Any) -> Any:
    """Recursively strip ``dry_run``, ``SecretStr`` values, and secret-named keys."""
    if _is_secret_str(obj):
        return "[redacted]"
    if isinstance(obj, dict):
        return {
            str(key): _sanitize_fingerprint_value(value)
            for key, value in obj.items()
            if str(key) != "dry_run"
            and not _is_secret_key(key)
            and not _is_secret_str(value)
        }
    if isinstance(obj, (list, tuple)):
        return [_sanitize_fingerprint_value(item) for item in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(
            (_sanitize_fingerprint_value(item) for item in obj),
            key=str,
        )
    return obj


def request_fingerprint(surface: str, action: str, arguments: object) -> str:
    sanitized = _sanitize_fingerprint_value(arguments)
    payload = json.dumps([surface, action, sanitized], sort_keys=True, default=str)
    return sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RoleAssignment:
    request_id: str
    role: str
    account_id: str
    fingerprint: str | None


class RoleAssignmentStore:
    """Keep the first committed executor even when another process raced it."""

    def __init__(self, database_path: Path):
        self._database_path = database_path
        self._initialized = False

    def _bootstrap(self) -> None:
        if self._initialized:
            return
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = str(self._database_path.resolve()) + ".bootstrap.lock"
        with FileLock(lock_path, timeout=30, preserve_lock_file=True, fallback_to_soft=False):
            with closing(connect(self._database_path)) as conn:
                conn.execute(_ROLE_ASSIGNMENTS_DDL)
            self._initialized = True

    def get(self, request_id: str) -> RoleAssignment | None:
        self._bootstrap()
        with closing(connect(self._database_path)) as conn:
            row = conn.execute(
                "SELECT request_id, role, account_id, fingerprint FROM role_assignments WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        return RoleAssignment(*row) if row is not None else None

    def bind(self, assignment: RoleAssignment) -> RoleAssignment:
        self._bootstrap()
        with closing(connect(self._database_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO role_assignments (request_id, role, account_id, fingerprint)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(request_id) DO NOTHING
                """,
                (
                    assignment.request_id,
                    assignment.role,
                    assignment.account_id,
                    assignment.fingerprint,
                ),
            )
            row = conn.execute(
                "SELECT request_id, role, account_id, fingerprint FROM role_assignments WHERE request_id = ?",
                (assignment.request_id,),
            ).fetchone()
            conn.execute("COMMIT")
        return RoleAssignment(*row)

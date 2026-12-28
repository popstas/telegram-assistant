"""SQLite schema bootstrap.

A single `bootstrap` function is the only public entry point — it is safe to
call repeatedly (CREATE TABLE IF NOT EXISTS) so the worker, HTTP factory, and
tests can all invoke it without coordinating.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from filelock import FileLock

SCHEMA_VERSION = 4

_OPERATIONS_DDL = """
CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    request_payload TEXT NOT NULL,
    result_payload TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_OPERATION_ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS operation_items (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    request_payload TEXT NOT NULL,
    result_payload TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (operation_id) REFERENCES operations(id),
    UNIQUE (operation_id, idempotency_key)
)
"""

_IDEMPOTENCY_INDEX_DDL = """
CREATE TABLE IF NOT EXISTS idempotency_index (
    key TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL,
    FOREIGN KEY (operation_id) REFERENCES operations(id)
)
"""

_META_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

# Single-row cache of the folder-membership map used by folder-scoped access
# rules. One Telegram account per deployment ⇒ one row suffices; the CHECK keeps
# it that way. `payload` is versioned JSON
# {"version": N, "folders": [{"id", "name", "chat_ids"}]} — keyed by the stable
# folder id, so two folders sharing a title stay separate entries; a row written
# under an older `folder_cache.PAYLOAD_VERSION` loads as a cache miss.
# `fetched_at` is a caller-supplied epoch used for the TTL check.
_FOLDER_MEMBERSHIP_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS folder_membership_cache (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload TEXT NOT NULL,
    fetched_at REAL NOT NULL
)
"""

# Cross-process pacing state: `key` names the paced resource (e.g. "pin:123",
# built by `pin_pacing_key` from the *bare* chat id — the `-100` marker is
# stripped so one chat never gets two rows) and `next_allowed_at` is the epoch
# before which the next call
# must not run. Separate CLI processes and the HTTP server share one row per
# key, so a rapid series of pins paces itself no matter which surface issues it.
_RATE_GATE_DDL = """
CREATE TABLE IF NOT EXISTS rate_gate (
    key TEXT PRIMARY KEY,
    next_allowed_at REAL NOT NULL
)
"""

_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_operations_status ON operations(status)",
    "CREATE INDEX IF NOT EXISTS idx_operations_type ON operations(type)",
    "CREATE INDEX IF NOT EXISTS idx_operation_items_operation ON operation_items(operation_id)",
    "CREATE INDEX IF NOT EXISTS idx_operation_items_status ON operation_items(status)",
]


def connect(database_path: Path) -> sqlite3.Connection:
    """Open a sqlite3 connection with sensible defaults for this service."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(database_path),
        isolation_level=None,
        check_same_thread=False,
        timeout=30.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # 30s busy timeout so CLI runs that briefly contend with the HTTP worker
    # for a write lock wait instead of erroring out with "database is locked".
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def bootstrap(database_path: Path) -> None:
    """Create the persistence schema if it does not already exist."""
    # contextlib.closing ensures the connection is actually closed on exit;
    # sqlite3.Connection's own context manager only manages the transaction.
    database_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = str(database_path.resolve()) + ".bootstrap.lock"
    with FileLock(lock_path, timeout=30, preserve_lock_file=True, fallback_to_soft=False):
        with contextlib.closing(connect(database_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            _bootstrap_schema(conn)


def _bootstrap_schema(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(_OPERATIONS_DDL)
    columns = {row[1] for row in conn.execute('PRAGMA table_info(operations)')}
    if 'account_id' not in columns:
        conn.execute("ALTER TABLE operations ADD COLUMN account_id TEXT NOT NULL DEFAULT 'default'")
    conn.execute(_OPERATION_ITEMS_DDL)
    conn.execute(_IDEMPOTENCY_INDEX_DDL)
    conn.execute(_META_DDL)
    conn.execute(_FOLDER_MEMBERSHIP_CACHE_DDL)
    conn.execute(_RATE_GATE_DDL)
    for stmt in _INDEXES:
        conn.execute(stmt)
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        ("schema_version", str(SCHEMA_VERSION)),
    )
    conn.execute("COMMIT")

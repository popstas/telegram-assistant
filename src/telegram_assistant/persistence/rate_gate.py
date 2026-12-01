"""RateGateStore — cross-process pacing state for rate-limited Telegram calls.

Telegram punishes bursts: a handful of `pin` calls fired back to back answers
with `FLOOD_WAIT` instead of pinning. Pacing therefore has to be *shared* —
the HTTP server, an MCP tool call and a CLI one-shot process all talk to the
same account, so an in-memory timestamp in one process would not stop the next
one from bursting.

This store keeps one row per paced resource (`key` → `next_allowed_at`, an
epoch). :meth:`reserve` is the whole contract: inside a single write
transaction it reads the gate, computes how long the caller must wait, and
pushes the gate forward by the minimum interval — so two concurrent processes
reserving at once get *different* slots rather than the same one.

Storage stays dumb: it never sleeps and knows nothing about FLOOD_WAIT budgets.
The pacer in :mod:`telegram_assistant.messages.pacing` owns that policy.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from telegram_assistant.persistence.account_scope import account_cache_path
from telegram_assistant.persistence.schema import bootstrap, connect

_ACCOUNT_QUARANTINE_DDL = """
CREATE TABLE IF NOT EXISTS account_quarantine (
    account_id TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    until_ts REAL,
    created_at REAL NOT NULL
)
"""

_OPERATION_BUDGETS_DDL = """
CREATE TABLE IF NOT EXISTS operation_budgets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    recorded_at REAL NOT NULL
)
"""

_OPERATION_BUDGETS_IDX = """
CREATE INDEX IF NOT EXISTS idx_operation_budgets_scope_time
ON operation_budgets(scope, recorded_at)
"""


class RateGateStore:
    """SQLite-backed slot reservation, quarantine, and budget state."""

    def __init__(self, database_path: Path, *, account_id: str = 'default') -> None:
        self._database_path = account_cache_path(database_path, account_id)
        # Belt-and-suspenders in-process lock, mirroring OperationStore: SQLite
        # handles cross-process safety, this keeps test threads from racing.
        self._lock = threading.RLock()
        bootstrap(self._database_path)
        self._ensure_safety_tables()

    def _ensure_safety_tables(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_ACCOUNT_QUARANTINE_DDL)
            conn.execute(_OPERATION_BUDGETS_DDL)
            conn.execute(_OPERATION_BUDGETS_IDX)
            conn.execute("COMMIT")

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = connect(self._database_path)
        try:
            yield conn
        finally:
            conn.close()

    def reserve(
        self,
        key: str,
        min_interval_seconds: float,
        now: float,
        *,
        max_wait: float | None = None,
    ) -> float:
        """Claim the next slot for ``key`` and return the seconds to wait.

        The returned delay is ``next_allowed_at - now`` (``0.0`` when the gate
        is already open). The gate is then advanced to
        ``max(now, next_allowed_at) + min_interval_seconds`` so the *following*
        caller — in this or any other process — waits its own full interval.

        ``max_wait`` makes the reservation conditional: when the caller is not
        willing to wait that long it would abandon the slot anyway, and booking
        it would push the gate *further* out on every rejected attempt — a
        client polling a flood-waited chat would extend its own block. With
        ``max_wait`` set, a gate beyond it is reported verbatim and left
        untouched (checked inside the same transaction, so a concurrent
        reserver can't slip between the read and the decision).
        """
        interval = max(float(min_interval_seconds), 0.0)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT next_allowed_at FROM rate_gate WHERE key = ?", (key,)
            ).fetchone()
            next_allowed_at = float(row["next_allowed_at"]) if row is not None else 0.0
            wait = max(next_allowed_at - float(now), 0.0)
            if max_wait is not None and wait > float(max_wait):
                conn.execute("COMMIT")
                return wait
            conn.execute(
                """
                INSERT INTO rate_gate (key, next_allowed_at) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET next_allowed_at = excluded.next_allowed_at
                """,
                (key, max(float(now), next_allowed_at) + interval),
            )
            conn.execute("COMMIT")
        return wait

    def block_until(self, key: str, next_allowed_at: float) -> None:
        """Push the gate for ``key`` out to ``next_allowed_at`` (never back).

        Called after a FLOOD_WAIT so every other process backs off too, not
        just the one that happened to trip the limit.
        """
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO rate_gate (key, next_allowed_at) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    next_allowed_at = MAX(rate_gate.next_allowed_at, excluded.next_allowed_at)
                """,
                (key, float(next_allowed_at)),
            )
            conn.execute("COMMIT")

    def peek(self, key: str) -> float | None:
        """Return the stored ``next_allowed_at`` for ``key`` (``None`` if unset)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT next_allowed_at FROM rate_gate WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else float(row["next_allowed_at"])

    def record_quarantine(
        self,
        account_id: str,
        reason: str,
        until_ts: float | None = None,
        *,
        now: float | None = None,
    ) -> None:
        """Record an active quarantine for ``account_id``.

        ``until_ts`` is an epoch timestamp when quarantine expires, or ``None``
        for an indefinite quarantine (e.g. frozen or banned account) until an
        operator explicitly clears it.
        """
        created = float(now) if now is not None else time.time()
        until_val = None if until_ts is None else float(until_ts)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO account_quarantine (account_id, reason, until_ts, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    reason = excluded.reason,
                    until_ts = excluded.until_ts,
                    created_at = excluded.created_at
                """,
                (account_id, str(reason), until_val, created),
            )
            conn.execute("COMMIT")

    def get_quarantine(
        self,
        account_id: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Return the active quarantine record for ``account_id``, or ``None``."""
        current = float(now) if now is not None else time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT account_id, reason, until_ts, created_at
                FROM account_quarantine
                WHERE account_id = ?
                """,
                (account_id,),
            ).fetchone()
        if row is None:
            return None
        until_ts = row["until_ts"]
        if until_ts is not None and float(until_ts) <= current:
            return None
        return {
            "account_id": str(row["account_id"]),
            "reason": str(row["reason"]),
            "until_ts": None if until_ts is None else float(until_ts),
            "created_at": float(row["created_at"]),
        }

    def clear_quarantine(self, account_id: str) -> None:
        """Remove any quarantine record for ``account_id``."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM account_quarantine WHERE account_id = ?", (account_id,)
            )
            conn.execute("COMMIT")

    def is_quarantined(self, account_id: str, *, now: float | None = None) -> bool:
        """Return ``True`` if ``account_id`` currently has an active quarantine."""
        return self.get_quarantine(account_id, now=now) is not None

    def check_and_consume_budget(
        self,
        scope: str,
        hourly_limit: int = 0,
        daily_limit: int = 0,
        *,
        now: float | None = None,
    ) -> None:
        """Atomically enforce hourly/daily sliding-window quotas for ``scope``.

        Limits of ``0`` (or negative) disable the corresponding window. Raises
        :class:`~telegram_assistant.telegram_client.errors.BudgetExceededError`
        when a limit would be exceeded, leaving the counter untouched.
        """
        h_limit = int(hourly_limit)
        d_limit = int(daily_limit)
        if h_limit <= 0 and d_limit <= 0:
            return
        from telegram_assistant.telegram_client.errors import BudgetExceededError

        current = float(now) if now is not None else time.time()
        day_cutoff = current - 86400.0
        hour_cutoff = current - 3600.0
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM operation_budgets WHERE scope = ? AND recorded_at <= ?",
                (scope, day_cutoff),
            )
            if h_limit > 0:
                hour_rows = conn.execute(
                    """
                    SELECT recorded_at FROM operation_budgets
                    WHERE scope = ? AND recorded_at > ?
                    ORDER BY recorded_at ASC
                    """,
                    (scope, hour_cutoff),
                ).fetchall()
                if len(hour_rows) >= h_limit:
                    oldest = float(hour_rows[0]["recorded_at"])
                    retry_after = max((oldest + 3600.0) - current, 1.0)
                    conn.execute("COMMIT")
                    raise BudgetExceededError(
                        scope=scope,
                        window="hourly",
                        limit=h_limit,
                        retry_after_seconds=retry_after,
                    )
            if d_limit > 0:
                day_rows = conn.execute(
                    """
                    SELECT recorded_at FROM operation_budgets
                    WHERE scope = ? AND recorded_at > ?
                    ORDER BY recorded_at ASC
                    """,
                    (scope, day_cutoff),
                ).fetchall()
                if len(day_rows) >= d_limit:
                    oldest = float(day_rows[0]["recorded_at"])
                    retry_after = max((oldest + 86400.0) - current, 1.0)
                    conn.execute("COMMIT")
                    raise BudgetExceededError(
                        scope=scope,
                        window="daily",
                        limit=d_limit,
                        retry_after_seconds=retry_after,
                    )
            conn.execute(
                "INSERT INTO operation_budgets (scope, recorded_at) VALUES (?, ?)",
                (scope, current),
            )
            conn.execute("COMMIT")


__all__ = ["RateGateStore"]

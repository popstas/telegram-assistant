"""Server-side pacing + FLOOD_WAIT retry for burst-sensitive message ops.

Pin/unpin is the motivating case: Telegram answers a rapid series of `pin`
calls with `FLOOD_WAIT` (in practice after ~3 quick pins), and until now the
error was merely translated and handed back to the caller — every surface had
to cope on its own. This module puts the policy in the domain layer instead, so
CLI, HTTP and MCP all inherit it:

  1. **Pace** — before each real backend call, wait out the shared gate
     (:class:`RateGate`, backed by SQLite) so a burst spreads over
     ``min_interval_seconds``. The gate is cross-process: a CLI one-shot and the
     running server pace against each other, since they drive the same account.
  2. **Retry** — on ``FloodWaitError`` sleep ``seconds + safety margin`` and try
     again, mirroring :class:`telegram_assistant.worker.queue.WorkerQueue`
     semantics (margin 5s, bounded attempts). The wait is also written back into
     the gate so *other* processes back off too.
  3. **Report** — when the retry budget is exhausted (or a single wait exceeds
     the cap) raise :class:`PacedFloodWaitError`, which carries
     ``retry_after_seconds`` so surfaces can tell the caller when to come back.

:class:`PacedFloodWaitError` subclasses ``FloodWaitError``, so existing
flood-wait error mapping (HTTP 502 / MCP ``needs_review``) keeps working
unchanged; surfaces only add the retry-after detail.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Protocol, TypeVar

from telegram_assistant.entities.service import EntityRef
from telegram_assistant.observability.logging import get_logger
from telegram_assistant.telegram_client.errors import BudgetExceededError
from telegram_assistant.worker.queue import (
    FloodWaitError,
    get_active_budget_tracker,
)

_log = get_logger(__name__)

T = TypeVar("T")

SleepFn = Callable[[float], Awaitable[None]]
ClockFn = Callable[[], float]
UniformFn = Callable[[float, float], float]

# Defaults mirror the worker queue so pacing and queued retries behave alike.
DEFAULT_FLOOD_WAIT_MARGIN_SECONDS = 5.0
DEFAULT_MAX_FLOOD_WAIT_RETRIES = 3
# A single FLOOD_WAIT longer than this is not worth holding a request open for;
# report it to the caller instead of sleeping for minutes.
DEFAULT_MAX_FLOOD_WAIT_SECONDS = 60.0


class RateGate(Protocol):
    """Shared pacing state — see :class:`~persistence.rate_gate.RateGateStore`."""

    def reserve(
        self,
        key: str,
        min_interval_seconds: float,
        now: float,
        *,
        max_wait: float | None = None,
    ) -> float:
        ...

    def block_until(self, key: str, next_allowed_at: float) -> None:
        ...


class PacedFloodWaitError(FloodWaitError):
    """FLOOD_WAIT that pacing could not absorb within its retry budget.

    ``retry_after_seconds`` is how long the caller should wait before trying
    again, and ``retry_at`` the corresponding epoch (the value written into the
    shared gate, so it is the same instant every surface reports).
    """

    def __init__(
        self,
        seconds: float,
        *,
        retry_after_seconds: float | None = None,
        retry_at: float | None = None,
        attempts: int = 0,
        scope: str | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(seconds)
        self.retry_after_seconds = max(
            float(seconds if retry_after_seconds is None else retry_after_seconds),
            0.0,
        )
        self.retry_at = (
            float(retry_at)
            if retry_at is not None
            else time.time() + self.retry_after_seconds
        )
        self.attempts = int(attempts)
        self.scope = scope
        if reason is not None:
            resolved_reason = reason
        elif self.attempts:
            resolved_reason = (
                f"FLOOD_WAIT {self.seconds:.0f}s not absorbed after "
                f"{self.attempts} attempt(s)"
            )
        else:
            # Raised before the op ran: the shared gate is still blocked from an
            # earlier FLOOD_WAIT, longer than we are willing to wait inline.
            resolved_reason = "pacing gate is blocked by an earlier FLOOD_WAIT"
        self.args = (f"{resolved_reason}; retry after {self.retry_after_seconds:.0f}s",)


class Pacer:
    """Runs a coroutine under a shared minimum interval + FLOOD_WAIT retries.

    ``gate`` may be ``None`` (no cross-process pacing state available — the
    retry behaviour still applies) and ``min_interval_seconds`` ``0`` disables
    pacing entirely. ``sleep``/``clock`` are injectable so tests use a fake
    clock instead of waiting for real seconds.
    """

    def __init__(
        self,
        gate: RateGate | None = None,
        *,
        min_interval_seconds: float = 0.0,
        flood_wait_safety_margin_seconds: float = DEFAULT_FLOOD_WAIT_MARGIN_SECONDS,
        max_flood_wait_retries: int = DEFAULT_MAX_FLOOD_WAIT_RETRIES,
        max_flood_wait_seconds: float = DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        max_inline_wait_seconds: float | None = None,
        jitter_ratio: float = 0.0,
        hourly_limit: int = 0,
        daily_limit: int = 0,
        sleep: SleepFn | None = None,
        clock: ClockFn | None = None,
        rand_uniform: UniformFn | None = None,
    ) -> None:
        if max_flood_wait_retries < 1:
            raise ValueError("max_flood_wait_retries must be >= 1")
        if not 0.0 <= float(jitter_ratio) <= 0.9:
            raise ValueError("jitter_ratio must be between 0.0 and 0.9")
        if int(hourly_limit) < 0 or int(daily_limit) < 0:
            raise ValueError("hourly_limit and daily_limit must be >= 0")
        if max_inline_wait_seconds is not None and float(max_inline_wait_seconds) < 0.0:
            raise ValueError("max_inline_wait_seconds must be >= 0")
        self._gate = gate
        self._min_interval = max(float(min_interval_seconds), 0.0)
        self._margin = float(flood_wait_safety_margin_seconds)
        self._max_retries = int(max_flood_wait_retries)
        self._max_wait = float(max_flood_wait_seconds)
        self._max_inline_wait: float | None = (
            None if max_inline_wait_seconds is None else float(max_inline_wait_seconds)
        )
        self._jitter_ratio = float(jitter_ratio)
        self._hourly_limit = int(hourly_limit)
        self._daily_limit = int(daily_limit)
        self._sleep: SleepFn = sleep if sleep is not None else asyncio.sleep
        self._clock: ClockFn = clock if clock is not None else time.time
        self._rand_uniform: UniformFn = (
            rand_uniform if rand_uniform is not None else random.uniform
        )

    async def run(
        self,
        key: str,
        op: Callable[[], Awaitable[T]],
        *,
        consume_budget: bool = True,
        enforce_inline_wait: bool = True,
    ) -> T:
        """Pace, enforce budgets, run ``op``, and retry through FLOOD_WAIT pauses.

        Pass ``consume_budget=False`` for paired follow-up actions (such as the
        unban half of a ``ban_unban`` removal) that must still respect slot
        pacing and FLOOD_WAIT handling without being blocked by or consuming
        hourly/daily quota. Pass ``enforce_inline_wait=False`` when such a
        follow-up action should wait through waits up to ``max_flood_wait_seconds``
        even when ``max_inline_wait_seconds`` is configured on the pacer.
        """
        # If this call is a WorkerQueue FLOOD_WAIT retry of an item/operation
        # whose earlier attempt already consumed budget for this key, reuse
        # that budget slot (equivalent to consume_budget=False) while still
        # enforcing slot pacing.
        tracker = (
            get_active_budget_tracker()
            if consume_budget and self._has_budget_limits()
            else None
        )
        tracker_key = self._budget_tracker_key(key) if tracker is not None else None
        effective_consume_budget = consume_budget
        if (
            tracker is not None
            and tracker_key is not None
            and tracker.claim_consumed(tracker_key)
        ):
            effective_consume_budget = False

        # Non-consuming pre-check prevents advancing the pacing gate when the
        # quota is already exhausted, while waiting for the slot BEFORE
        # consuming ensures an inline-wait 429 rejection never burns quota.
        if effective_consume_budget:
            self._check_budget_available(key)
        attempts = 0
        budget_consumed = False
        inline_waited = 0.0
        effective_max_inline = (
            self._max_inline_wait if enforce_inline_wait else None
        )
        while True:
            # Re-taken on *every* attempt, not just the first. The retry sleep
            # below backs this caller off, and `block_until` tells the others to
            # back off — but the gate then opens for everyone at the same
            # instant: while we sleep, another process can reserve that very
            # slot and walk in at `retry_at`, so both calls would hit Telegram
            # together at the retry boundary — the burst the gate exists to
            # prevent, on the one chat Telegram just flood-waited. Reserving
            # again makes the retry queue behind whoever booked in the meantime.
            remaining_inline = (
                max(effective_max_inline - inline_waited, 0.0)
                if effective_max_inline is not None
                else None
            )
            slot_wait = await self._wait_for_slot(
                key,
                attempts=attempts,
                remaining_inline_wait=remaining_inline,
                enforce_inline_wait=enforce_inline_wait,
            )
            inline_waited += slot_wait
            if effective_consume_budget and not budget_consumed:
                if self._check_budget(key):
                    budget_consumed = True
                    if tracker is not None and tracker_key is not None:
                        tracker.record_consumed(tracker_key)
            try:
                return await op()
            except FloodWaitError as exc:
                attempts += 1
                pause = max(float(getattr(exc, "seconds", 0.0)), 0.0) + self._margin
                retry_at = self._clock() + pause
                # Push the shared gate out so other processes/surfaces also back
                # off for this chat instead of walking into the same wall.
                # Best-effort: a gate fault here must not replace the
                # FLOOD_WAIT we are about to retry (or report) with a storage
                # error — this caller still sleeps, the others just miss the
                # hint. Mirrors how the folder-membership cache degrades.
                # The inner binding must NOT be named `exc`: Python deletes an
                # `except ... as` name when its block ends, which would unbind
                # the FLOOD_WAIT we are still handling below.
                if self._gate is not None:
                    try:
                        self._gate.block_until(key, retry_at)
                    except Exception as gate_exc:
                        _log.warning(
                            "rate_gate_block_until_failed", key=key, error=str(gate_exc)
                        )
                exceeds_inline = False
                if effective_max_inline is not None:
                    remaining_budget = max(effective_max_inline - inline_waited, 0.0)
                    if pause > effective_max_inline + 1e-9 or pause > remaining_budget + 1e-9:
                        exceeds_inline = True
                if (
                    attempts >= self._max_retries
                    or pause > self._max_wait
                    or exceeds_inline
                ):
                    raise PacedFloodWaitError(
                        getattr(exc, "seconds", 0.0),
                        retry_after_seconds=pause,
                        retry_at=retry_at,
                        attempts=attempts,
                    ) from exc
                # A silent multi-minute (or multi-hour, across retries) sleep is
                # indistinguishable from a hang to whoever is watching the
                # process — name the chat/key, the pause and which attempt this
                # is before going quiet for it.
                _log.warning(
                    "flood_wait_pause", key=key, seconds=pause, attempt=attempts
                )
                await self._sleep(pause)
                inline_waited += pause

    def _has_budget_limits(self) -> bool:
        return self._gate is not None and (
            self._hourly_limit > 0 or self._daily_limit > 0
        )

    def _budget_tracker_key(self, key: str) -> tuple[str | None, str]:
        gate_path = getattr(self._gate, "_database_path", None)
        return (str(gate_path) if gate_path is not None else None, key)

    def _call_budget_fn(self, key: str, method_name: str) -> bool:
        if self._gate is None or (self._hourly_limit <= 0 and self._daily_limit <= 0):
            return False
        fn = getattr(self._gate, method_name, None)
        if fn is None:
            return False
        try:
            fn(
                key,
                hourly_limit=self._hourly_limit,
                daily_limit=self._daily_limit,
                now=self._clock(),
            )
            return True
        except BudgetExceededError:
            raise
        except Exception as gate_exc:
            _log.warning("rate_gate_budget_check_failed", key=key, error=str(gate_exc))
            return False

    def _check_budget_available(self, key: str) -> None:
        self._call_budget_fn(key, "check_budget")

    def _check_budget(self, key: str) -> bool:
        return self._call_budget_fn(key, "check_and_consume_budget")

    def _effective_interval(self) -> float:
        if self._min_interval <= 0.0 or self._jitter_ratio <= 0.0:
            return self._min_interval
        factor = self._rand_uniform(1.0 - self._jitter_ratio, 1.0 + self._jitter_ratio)
        return max(self._min_interval * factor, 0.0)

    async def _wait_for_slot(
        self,
        key: str,
        *,
        attempts: int = 0,
        remaining_inline_wait: float | None = None,
        enforce_inline_wait: bool = True,
    ) -> float:
        if self._gate is None or self._min_interval <= 0:
            return 0.0
        interval = self._effective_interval()
        # The cap bounds waits *written into the gate by a FLOOD_WAIT*; it must
        # never reject the operator's own configured interval. With
        # `pin_min_interval_seconds` above `max_flood_wait_seconds` a plain
        # min-interval wait would otherwise exceed the cap, so every paced call
        # would fail with a flood-wait error Telegram never sent.
        cap = max(self._max_wait, interval, self._min_interval)
        if not enforce_inline_wait:
            effective_inline_cap = None
        else:
            effective_inline_cap = (
                remaining_inline_wait
                if remaining_inline_wait is not None
                else self._max_inline_wait
            )
        reserve_cap = (
            min(cap, effective_inline_cap)
            if effective_inline_cap is not None
            else cap
        )
        # `max_wait` keeps the reservation conditional: a call we are about to
        # reject must not book (and thereby advance) the slot, or a client
        # polling a flood-waited chat would push its own retry time further out
        # with every rejected attempt.
        # Best-effort, like the pacer's construction sites: an unopenable DB
        # already degrades to "no cross-process spacing" there, and a *runtime*
        # fault (write lock held past the busy timeout by the very CLI one-shot
        # this gate exists to pace against, read-only DB dir) must degrade the
        # same way. Letting `sqlite3.OperationalError` escape would surface as
        # an unhandled HTTP 500 — it is neither `AccessDenied`, `FloodWaitError`
        # nor `ValueError`, the only errors the pin/unpin routes translate.
        try:
            wait = self._gate.reserve(
                key, interval, self._clock(), max_wait=reserve_cap
            )
        except Exception as gate_exc:
            _log.warning("rate_gate_reserve_failed", key=key, error=str(gate_exc))
            return 0.0
        if wait <= 0:
            return 0.0
        if effective_inline_cap is not None and wait > effective_inline_cap + 1e-9:
            cap_label = (
                self._max_inline_wait
                if self._max_inline_wait is not None
                else effective_inline_cap
            )
            raise PacedFloodWaitError(
                wait,
                retry_after_seconds=wait,
                retry_at=self._clock() + wait,
                attempts=attempts,
                scope=key,
                reason=(
                    f"pacing gate cooldown exceeds max inline wait "
                    f"({cap_label:.0f}s)"
                ),
            )
        if wait > cap:
            # The gate is far in the future — typically a FLOOD_WAIT another
            # call (or another process) wrote into it. Holding this request open
            # for that long defeats the same cap `run()` applies to its own
            # sleeps, so report the wait instead of sleeping it off.
            # `seconds` carries the real wait too: it is the attribute
            # `worker.queue.WorkerQueue` sleeps on (`max(fw.seconds, 0) +
            # margin`), so leaving it at 0 would make a queued paced op burn its
            # whole retry budget in a few seconds and land in `needs_review`.
            raise PacedFloodWaitError(
                wait,
                retry_after_seconds=wait,
                retry_at=self._clock() + wait,
                # `attempts` is what the op has already spent: 0 before the
                # first call, and the real count when a retry finds the gate
                # pushed further out by someone else while it slept.
                attempts=attempts,
                scope=key,
            )
        await self._sleep(wait)
        return float(wait)


async def sleep_step(
    base_seconds: float,
    jitter_ratio: float = 0.0,
    *,
    sleep: SleepFn | None = None,
    rand_uniform: UniformFn | None = None,
) -> float:
    """Sleep for ``base_seconds`` with optional ±``jitter_ratio`` jitter.

    Intended for inter-step delays inside multi-RPC workflows (e.g. group
    creation or Planfix cleanup). A ``base_seconds <= 0`` returns immediately
    with ``0.0`` so default-zero configs keep unit tests fast.
    """
    base = float(base_seconds)
    if base <= 0.0:
        return 0.0
    ratio = max(min(float(jitter_ratio), 0.9), 0.0)
    if ratio > 0.0:
        uniform = rand_uniform if rand_uniform is not None else random.uniform
        delay = max(base * uniform(1.0 - ratio, 1.0 + ratio), 0.0)
    else:
        delay = base
    if delay <= 0.0:
        return 0.0
    sleep_fn = sleep if sleep is not None else asyncio.sleep
    await sleep_fn(delay)
    return delay


def pin_pacing_key(chat_id: int) -> str:
    """Gate key for pin/unpin — Telegram's pin limits bite per chat.

    The id is reduced to its bare form (``EntityRef.numeric_id``, i.e. the
    ``-100`` marker stripped) because the same chat reaches the domain in either
    shape: an explicit ``telegram_chat_id: -1001234567890`` keeps the marker,
    while an ``entity``/``chat_name`` lookup yields the bare ``1234567890``.
    Keying on the raw value would open *two* independent gate rows for one chat,
    so cross-surface pacing — the whole point of the shared SQLite gate — would
    silently not apply, and a ``block_until()`` written after a FLOOD_WAIT under
    one shape would leave the other wide open.
    """
    return f"pin:{EntityRef(raw=int(chat_id)).numeric_id}"


def ttl_pacing_key(chat_id: int) -> str:
    """Gate key for auto-delete (TTL) writes — a different Telegram limit than pins.

    Its own gate row rather than sharing ``pin:``: Telegram meters
    ``messages.SetHistoryTTL`` separately, and observed waits on it escalate far
    past anything pins produce (261s, 703s and 866s within one hour on one
    account, 2026-08-05). Sharing a row would let a slow TTL sweep throttle
    unrelated pins and vice versa.

    The id is reduced to its bare form for the same reason ``pin_pacing_key``
    does it: an explicit ``--chat-id -1001234567890`` keeps the marker while an
    ``--entity`` lookup yields the bare id, and keying on the raw value would
    open two independent rows for one chat.
    """
    return f"ttl:{EntityRef(raw=int(chat_id)).numeric_id}"


def retry_after_details(exc: BaseException) -> dict[str, float] | None:
    """Extract the retry-after payload from a paced flood-wait error.

    Returns ``None`` for anything without retry-after information, so surfaces
    can call it unconditionally on their flood-wait path.
    """
    retry_after = getattr(exc, "retry_after_seconds", None)
    if retry_after is None:
        return None
    details: dict[str, float] = {"retry_after_seconds": float(retry_after)}
    retry_at = getattr(exc, "retry_at", None)
    if retry_at is not None:
        details["retry_at"] = float(retry_at)
    return details


__all__ = [
    "DEFAULT_FLOOD_WAIT_MARGIN_SECONDS",
    "DEFAULT_MAX_FLOOD_WAIT_RETRIES",
    "DEFAULT_MAX_FLOOD_WAIT_SECONDS",
    "Pacer",
    "PacedFloodWaitError",
    "RateGate",
    "pin_pacing_key",
    "retry_after_details",
    "sleep_step",
    "ttl_pacing_key",
]

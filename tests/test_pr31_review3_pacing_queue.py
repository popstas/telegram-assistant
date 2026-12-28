"""Regression tests for PR #31 review #3 finding #2:
WorkerQueue FLOOD_WAIT retries must not double-consume Pacer budgets.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from telegram_assistant.members.service import (
    BulkMemberAddRequest,
    BulkMemberItem,
    BulkMemberRemoveItem,
    BulkMemberRemoveRequest,
    MemberAlreadyPresentError,
    bulk_add_members,
    bulk_remove_members,
)
from telegram_assistant.messages.pacing import PacedFloodWaitError, Pacer
from telegram_assistant.persistence.models import OperationStatus
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.errors import BudgetExceededError
from telegram_assistant.worker.queue import (
    BulkItemSpec,
    FloodWaitError,
    WorkerQueue,
    get_active_budget_tracker,
)


def _budget_count(gate: RateGateStore, scope: str) -> int:
    with sqlite3.connect(gate._database_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM operation_budgets WHERE scope = ?", (scope,)
        ).fetchone()
    return int(row[0]) if row else 0


def _seed_budget(
    gate: RateGateStore,
    scope: str,
    count: int,
    *,
    now: float,
    daily_limit: int,
) -> None:
    for i in range(count):
        gate.check_and_consume_budget(
            scope,
            hourly_limit=0,
            daily_limit=daily_limit,
            now=now - 100.0 + i,
        )


# ---------------------------------------------------------------------------
# 1. Exact 14/15 invite_daily_limit + long FLOOD_WAIT scenario (end-to-end)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_add_at_14_of_15_daily_limit_retries_after_long_flood_wait_without_double_consume(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "bulk_add_14_15.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 10_000.0
    pacer_sleeps: list[float] = []
    queue_sleeps: list[float] = []

    async def _pacer_sleep(sec: float) -> None:
        nonlocal now
        pacer_sleeps.append(sec)
        now += sec

    async def _queue_sleep(sec: float) -> None:
        nonlocal now
        queue_sleeps.append(sec)
        now += sec

    _seed_budget(gate, "invite:acc1", 14, now=now, daily_limit=15)
    assert _budget_count(gate, "invite:acc1") == 14

    pacer = Pacer(
        gate,
        min_interval_seconds=5.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        max_inline_wait_seconds=None,
        sleep=_pacer_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(
        store,
        max_inline_wait_seconds=None,
        sleep=_queue_sleep,
    )

    class _AddBackend:
        def __init__(self) -> None:
            self.attempts: dict[str, int] = {}
            self.added: list[str] = []

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.attempts[user] = self.attempts.get(user, 0) + 1
            if user == "@user15" and self.attempts[user] == 1:
                raise FloodWaitError(120.0)
            self.added.append(user)

        async def promote_admin(self, *, chat_id: int, user: str) -> None:
            return None

    backend = _AddBackend()
    result, op = await bulk_add_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-1001234567,
            items=(BulkMemberItem(user="@user15"),),
        ),
        pacer=pacer,
        rate_gate=gate,
        account_id="acc1",
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.added == 1
    assert result.failed == 0
    assert result.needs_review == 0
    assert backend.added == ["@user15"]
    assert backend.attempts == {"@user15": 2}
    # Long FLOOD_WAIT (120s + 5s margin = 125s) exceeded Pacer's 60s cap, so
    # WorkerQueue slept it off and retried the handler.
    assert queue_sleeps == [125.0]
    assert _budget_count(gate, "invite:acc1") == 15
    assert get_active_budget_tracker() is None


@pytest.mark.asyncio
async def test_retry_after_long_flood_wait_still_respects_slot_pacing(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "slot_pacing_retry.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 20_000.0
    pacer_sleeps: list[float] = []
    queue_sleeps: list[float] = []

    async def _pacer_sleep(sec: float) -> None:
        nonlocal now
        pacer_sleeps.append(sec)
        now += sec

    async def _queue_sleep(sec: float) -> None:
        nonlocal now
        queue_sleeps.append(sec)
        now += sec
        # Simulate another process reserving the slot right at retry_at,
        # pushing next_allowed_at out by min_interval (5s).
        gate.reserve("invite:acc1", 5.0, now)

    _seed_budget(gate, "invite:acc1", 14, now=now, daily_limit=15)

    pacer = Pacer(
        gate,
        min_interval_seconds=5.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        sleep=_pacer_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, sleep=_queue_sleep)

    calls = 0

    async def _handler(spec: BulkItemSpec) -> dict[str, object]:
        nonlocal calls

        async def _op() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FloodWaitError(120.0)

        await pacer.run("invite:acc1", _op)
        return {"ok": True}

    parent = store.begin_operation(
        operation_type="bulk_test", idempotency_key="slot-pace", request_payload={}
    ).operation
    records = await queue.run_bulk(
        parent.id,
        [BulkItemSpec(idempotency_key="item-1", payload={})],
        _handler,
    )

    assert records[0].status is OperationStatus.COMPLETED
    assert calls == 2
    assert queue_sleeps == [125.0]
    # Retry still respected the 5s slot reservation made by the sibling process
    assert pacer_sleeps == [5.0]
    assert _budget_count(gate, "invite:acc1") == 15


# ---------------------------------------------------------------------------
# 2. Next item gets a fresh tracker and still consumes / enforces daily limit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_next_item_still_enforces_budget_after_previous_item_flood_wait_retry(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "next_item_enforces.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 30_000.0

    async def _sleep(sec: float) -> None:
        nonlocal now
        now += sec

    _seed_budget(gate, "invite:acc1", 14, now=now, daily_limit=15)

    pacer = Pacer(
        gate,
        min_interval_seconds=2.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, sleep=_sleep)

    class _AddBackend:
        def __init__(self) -> None:
            self.attempts: dict[str, int] = {}
            self.added: list[str] = []

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.attempts[user] = self.attempts.get(user, 0) + 1
            if user == "@user15" and self.attempts[user] == 1:
                raise FloodWaitError(100.0)
            self.added.append(user)

        async def promote_admin(self, *, chat_id: int, user: str) -> None:
            return None

    backend = _AddBackend()
    with pytest.raises(BudgetExceededError):
        await bulk_add_members(
            backend=backend,
            store=store,
            queue=queue,
            request=BulkMemberAddRequest(
                telegram_chat_id=-100999,
                items=(
                    BulkMemberItem(user="@user15"),
                    BulkMemberItem(user="@user16"),
                ),
            ),
            pacer=pacer,
            rate_gate=gate,
            account_id="acc1",
        )

    # @user15 consumed slot #15, survived the long FLOOD_WAIT retry, and succeeded;
    # @user16 started with a fresh tracker and hit BudgetExceededError.
    assert backend.added == ["@user15"]
    assert backend.attempts == {"@user15": 2}
    assert _budget_count(gate, "invite:acc1") == 15
    assert get_active_budget_tracker() is None


@pytest.mark.asyncio
async def test_next_item_consumes_its_own_unit_when_budget_remains(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "next_item_consumes.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 35_000.0

    async def _sleep(sec: float) -> None:
        nonlocal now
        now += sec

    _seed_budget(gate, "invite:acc1", 10, now=now, daily_limit=15)

    pacer = Pacer(
        gate,
        min_interval_seconds=1.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, sleep=_sleep)

    class _AddBackend:
        def __init__(self) -> None:
            self.attempts: dict[str, int] = {}
            self.added: list[str] = []

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.attempts[user] = self.attempts.get(user, 0) + 1
            if user == "@u1" and self.attempts[user] == 1:
                raise FloodWaitError(90.0)
            self.added.append(user)

        async def promote_admin(self, *, chat_id: int, user: str) -> None:
            return None

    backend = _AddBackend()
    result, op = await bulk_add_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-100999,
            items=(
                BulkMemberItem(user="@u1"),
                BulkMemberItem(user="@u2"),
            ),
        ),
        pacer=pacer,
        rate_gate=gate,
        account_id="acc1",
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.added == 2
    assert backend.added == ["@u1", "@u2"]
    # 10 seeded + 1 for @u1 (despite retry) + 1 for @u2 = 12
    assert _budget_count(gate, "invite:acc1") == 12


# ---------------------------------------------------------------------------
# 3. Multiple consecutive FLOOD_WAIT retries on the same item
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiple_consecutive_flood_wait_retries_consume_only_once(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "multi_fw.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 40_000.0
    queue_sleeps: list[float] = []

    async def _pacer_sleep(sec: float) -> None:
        nonlocal now
        now += sec

    async def _queue_sleep(sec: float) -> None:
        nonlocal now
        queue_sleeps.append(sec)
        now += sec

    _seed_budget(gate, "invite:acc1", 14, now=now, daily_limit=15)

    pacer = Pacer(
        gate,
        min_interval_seconds=2.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        sleep=_pacer_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, max_flood_wait_retries=6, sleep=_queue_sleep)

    attempts = 0

    async def _handler(spec: BulkItemSpec) -> dict[str, object]:
        nonlocal attempts

        async def _op() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FloodWaitError(70.0)
            if attempts == 2:
                raise FloodWaitError(80.0)
            if attempts == 3:
                raise FloodWaitError(90.0)

        await pacer.run("invite:acc1", _op)
        return {"attempts": attempts}

    parent = store.begin_operation(
        operation_type="bulk_test", idempotency_key="multi-fw", request_payload={}
    ).operation
    records = await queue.run_bulk(
        parent.id,
        [BulkItemSpec(idempotency_key="item-1", payload={})],
        _handler,
    )

    assert records[0].status is OperationStatus.COMPLETED
    assert records[0].result_payload == {"attempts": 4}
    assert queue_sleeps == [75.0, 85.0, 95.0]
    assert _budget_count(gate, "invite:acc1") == 15


# ---------------------------------------------------------------------------
# 4. FloodWaitError BEFORE budget consumption still consumes once on retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flood_wait_before_budget_consumption_still_consumes_on_retry(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fw_before_budget.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 50_000.0
    queue_sleeps: list[float] = []

    async def _pacer_sleep(sec: float) -> None:
        nonlocal now
        now += sec

    async def _queue_sleep(sec: float) -> None:
        nonlocal now
        queue_sleeps.append(sec)
        now += sec

    _seed_budget(gate, "invite:acc1", 14, now=now, daily_limit=15)
    # Pre-block the shared gate past max_flood_wait_seconds (60s) so
    # _wait_for_slot raises PacedFloodWaitError BEFORE _check_budget runs.
    gate.block_until("invite:acc1", now + 120.0)

    pacer = Pacer(
        gate,
        min_interval_seconds=2.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        sleep=_pacer_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, max_flood_wait_retries=6, sleep=_queue_sleep)

    op_calls = 0
    budget_after_first_gate_reject: int | None = None

    async def _handler(spec: BulkItemSpec) -> dict[str, object]:
        nonlocal op_calls, budget_after_first_gate_reject

        async def _op() -> None:
            nonlocal op_calls
            op_calls += 1
            # On first actual execution (attempt #2 overall), hit a long
            # FLOOD_WAIT AFTER budget #15 has just been consumed.
            if op_calls == 1:
                raise FloodWaitError(90.0)

        try:
            await pacer.run("invite:acc1", _op)
        except PacedFloodWaitError:
            if budget_after_first_gate_reject is None:
                budget_after_first_gate_reject = _budget_count(gate, "invite:acc1")
            raise
        return {"ok": True}

    parent = store.begin_operation(
        operation_type="bulk_test", idempotency_key="fw-pre", request_payload={}
    ).operation
    records = await queue.run_bulk(
        parent.id,
        [BulkItemSpec(idempotency_key="item-pre", payload={})],
        _handler,
    )

    assert records[0].status is OperationStatus.COMPLETED
    # Attempt 1 rejected in _wait_for_slot BEFORE consuming budget -> still 14
    assert budget_after_first_gate_reject == 14
    # Attempt 2 consumed #15 and hit FloodWaitError(90); attempt 3 reused #15
    assert op_calls == 2
    assert queue_sleeps == [120.0, 95.0]
    assert _budget_count(gate, "invite:acc1") == 15


@pytest.mark.asyncio
async def test_handler_flood_wait_before_pacer_call_still_consumes_once(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fw_pre_pacer.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 55_000.0

    async def _sleep(sec: float) -> None:
        nonlocal now
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=1.0,
        daily_limit=5,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, flood_wait_safety_margin_seconds=5.0, sleep=_sleep)

    handler_calls = 0

    async def _handler(spec: BulkItemSpec) -> dict[str, object]:
        nonlocal handler_calls
        handler_calls += 1
        if handler_calls == 1:
            # Simulates an unpaced pre-step failing with FLOOD_WAIT before pacer.run
            raise FloodWaitError(30.0)

        async def _op() -> None:
            return None

        await pacer.run("invite:acc1", _op)
        return {"ok": True}

    parent = store.begin_operation(
        operation_type="bulk_test", idempotency_key="fw-pre-pacer", request_payload={}
    ).operation
    records = await queue.run_bulk(
        parent.id,
        [BulkItemSpec(idempotency_key="item-1", payload={})],
        _handler,
    )

    assert records[0].status is OperationStatus.COMPLETED
    assert handler_calls == 2
    assert _budget_count(gate, "invite:acc1") == 1


# ---------------------------------------------------------------------------
# 5. Concurrency > 1 isolation across concurrent WorkerQueue items
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_items_with_max_parallel_gt_1_have_isolated_budget_trackers(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "concurrency_isolation.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 60_000.0
    item_a_paused = asyncio.Event()
    item_b_finished = asyncio.Event()
    item_c_finished = asyncio.Event()

    async def _pacer_sleep(sec: float) -> None:
        nonlocal now
        now += sec

    async def _queue_sleep(sec: float) -> None:
        nonlocal now
        # Item A releases the semaphore and waits here while Items B and C run
        # concurrently on the same WorkerQueue.
        item_a_paused.set()
        await item_b_finished.wait()
        await item_c_finished.wait()
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=0.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        daily_limit=2,
        sleep=_pacer_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, max_parallel=2, sleep=_queue_sleep)

    attempts: dict[str, int] = {}

    async def _handler(spec: BulkItemSpec) -> dict[str, object]:
        tag = str(spec.payload["tag"])
        attempts[tag] = attempts.get(tag, 0) + 1

        async def _op() -> None:
            if tag == "A" and attempts[tag] == 1:
                raise FloodWaitError(120.0)

        await pacer.run("invite:acc1", _op)
        return {"tag": tag}

    op_a = store.begin_operation(
        operation_type="bulk_test", idempotency_key="par-a", request_payload={}
    ).operation
    op_b = store.begin_operation(
        operation_type="bulk_test", idempotency_key="par-b", request_payload={}
    ).operation
    op_c = store.begin_operation(
        operation_type="bulk_test", idempotency_key="par-c", request_payload={}
    ).operation

    async def _run_a():
        return await queue.run_bulk(
            op_a.id,
            [BulkItemSpec(idempotency_key="a-1", payload={"tag": "A"})],
            _handler,
        )

    async def _run_b():
        await item_a_paused.wait()
        try:
            return await queue.run_bulk(
                op_b.id,
                [BulkItemSpec(idempotency_key="b-1", payload={"tag": "B"})],
                _handler,
            )
        finally:
            item_b_finished.set()

    async def _run_c():
        await item_b_finished.wait()
        try:
            return await queue.run_bulk(
                op_c.id,
                [BulkItemSpec(idempotency_key="c-1", payload={"tag": "C"})],
                _handler,
            )
        finally:
            item_c_finished.set()

    res_a, res_b, res_c = await asyncio.gather(_run_a(), _run_b(), _run_c())

    # Item A consumed slot #1, slept on FLOOD_WAIT, and succeeded on retry
    # even after Item B had consumed slot #2 (reaching the 2/2 daily limit).
    assert res_a[0].status is OperationStatus.COMPLETED
    # Item B had an isolated tracker so it consumed slot #2 (did not inherit A's).
    assert res_b[0].status is OperationStatus.COMPLETED
    # Item C had an isolated tracker and was rejected by the 2/2 daily limit.
    assert res_c[0].status is OperationStatus.FAILED
    assert "budget" in (res_c[0].error or "").lower()
    assert attempts == {"A": 2, "B": 1, "C": 1}
    assert _budget_count(gate, "invite:acc1") == 2


# ---------------------------------------------------------------------------
# 6. Multiple distinct keys, repeated same-key calls, and paired consume_budget=False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multiple_pacing_keys_and_repeated_key_calls_in_single_item(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "multi_keys.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 70_000.0

    async def _sleep(sec: float) -> None:
        nonlocal now
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=0.0,
        max_flood_wait_seconds=60.0,
        daily_limit=2,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, sleep=_sleep)

    calls = 0

    async def _handler(spec: BulkItemSpec) -> dict[str, object]:
        nonlocal calls
        calls += 1

        # Two distinct budget-consuming calls on "key_a" (exhausts 2/2 on key_a)
        async def _noop() -> None:
            return None

        await pacer.run("key_a", _noop)
        await pacer.run("key_a", _noop)

        # A distinct budget-consuming call on "key_b" that hits long FLOOD_WAIT
        async def _op_b() -> None:
            if calls == 1:
                raise FloodWaitError(100.0)

        await pacer.run("key_b", _op_b)

        # Paired follow-up explicitly passing consume_budget=False on "key_a"
        await pacer.run("key_a", _noop, consume_budget=False)
        return {"calls": calls}

    parent = store.begin_operation(
        operation_type="bulk_test", idempotency_key="multi-keys", request_payload={}
    ).operation
    records = await queue.run_bulk(
        parent.id,
        [BulkItemSpec(idempotency_key="item-1", payload={})],
        _handler,
    )

    assert records[0].status is OperationStatus.COMPLETED
    assert calls == 2
    assert _budget_count(gate, "key_a") == 2
    assert _budget_count(gate, "key_b") == 1


@pytest.mark.asyncio
async def test_bulk_add_admin_promote_flood_wait_retry_does_not_reconsume_invite_budget(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "admin_promote_fw.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 75_000.0

    async def _sleep(sec: float) -> None:
        nonlocal now
        now += sec

    _seed_budget(gate, "invite:acc1", 14, now=now, daily_limit=15)

    pacer = Pacer(
        gate,
        min_interval_seconds=1.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, sleep=_sleep)

    class _AdminAddBackend:
        def __init__(self) -> None:
            self.add_calls = 0
            self.promote_calls = 0

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.add_calls += 1
            if self.add_calls > 1:
                raise MemberAlreadyPresentError("already in chat")

        async def promote_admin(self, *, chat_id: int, user: str) -> None:
            self.promote_calls += 1
            if self.promote_calls == 1:
                raise FloodWaitError(110.0)

    backend = _AdminAddBackend()
    result, op = await bulk_add_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-100555,
            items=(BulkMemberItem(user="@admin15", role="admin"),),
        ),
        pacer=pacer,
        rate_gate=gate,
        account_id="acc1",
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.items[0].promoted is True
    assert backend.add_calls == 2
    assert backend.promote_calls == 2
    assert _budget_count(gate, "invite:acc1") == 15
    # promote_admin uses consume_budget=False so member_mod stays at 0
    assert _budget_count(gate, "member_mod:acc1") == 0


# ---------------------------------------------------------------------------
# 7. run_operation, resume_bulk, and bulk_remove_members end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_operation_and_resume_bulk_preserve_budget_across_flood_wait(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "op_and_resume.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 80_000.0

    async def _sleep(sec: float) -> None:
        nonlocal now
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=1.0,
        max_flood_wait_seconds=60.0,
        daily_limit=1,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, sleep=_sleep)

    # A) Single-shot run_operation
    op_single = store.begin_operation(
        operation_type="single_test", idempotency_key="single-1", request_payload={}
    ).operation
    single_calls = 0

    async def _single_handler() -> dict[str, object]:
        nonlocal single_calls

        async def _op() -> None:
            nonlocal single_calls
            single_calls += 1
            if single_calls == 1:
                raise FloodWaitError(100.0)

        await pacer.run("single:acc1", _op)
        return {"ok": True}

    single_rec = await queue.run_operation(op_single.id, _single_handler)
    assert single_rec.status is OperationStatus.COMPLETED
    assert single_calls == 2
    assert _budget_count(gate, "single:acc1") == 1

    # B) resume_bulk on a pre-registered pending item
    op_bulk = store.begin_operation(
        operation_type="bulk_test", idempotency_key="resume-1", request_payload={}
    ).operation
    store.begin_item(
        operation_id=op_bulk.id,
        idempotency_key="pending-1",
        request_payload={"user": "@u1"},
    )
    resume_calls = 0

    async def _resume_handler(spec: BulkItemSpec) -> dict[str, object]:
        nonlocal resume_calls

        async def _op() -> None:
            nonlocal resume_calls
            resume_calls += 1
            if resume_calls == 1:
                raise FloodWaitError(100.0)

        await pacer.run("resume:acc1", _op)
        return {"ok": True}

    resumed = await queue.resume_bulk(op_bulk.id, _resume_handler)
    assert len(resumed) == 1
    assert resumed[0].status is OperationStatus.COMPLETED
    assert resume_calls == 2
    assert _budget_count(gate, "resume:acc1") == 1


@pytest.mark.asyncio
async def test_bulk_remove_at_14_of_15_retries_after_long_flood_wait_without_double_consume(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "bulk_remove_14_15.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path, account_id="acc1")

    now = 90_000.0

    async def _sleep(sec: float) -> None:
        nonlocal now
        now += sec

    _seed_budget(gate, "member_remove:acc1", 14, now=now, daily_limit=15)

    pacer = Pacer(
        gate,
        min_interval_seconds=2.0,
        max_flood_wait_seconds=60.0,
        daily_limit=15,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, sleep=_sleep)

    class _RemoveBackend:
        def __init__(self) -> None:
            self.ban_attempts = 0
            self.banned: list[str] = []
            self.unbanned: list[str] = []

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            self.ban_attempts += 1
            if self.ban_attempts == 1:
                raise FloodWaitError(120.0)
            self.banned.append(user)

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            self.unbanned.append(user)

    backend = _RemoveBackend()
    result, op = await bulk_remove_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-100777,
            items=(BulkMemberRemoveItem(user="@target15"),),
            mode="ban_unban",
        ),
        pacer=pacer,
        rate_gate=gate,
        account_id="acc1",
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.removed == 1
    assert backend.ban_attempts == 2
    assert backend.banned == ["@target15"]
    assert backend.unbanned == ["@target15"]
    assert _budget_count(gate, "member_remove:acc1") == 15

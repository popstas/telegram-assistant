"""Regression tests for PR #31 final review & TODO fixes (ops, pacing, members, albums)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from telethon.tl import functions, types

from telegram_assistant.config import load_config_from_text
from telegram_assistant.groups.service import (
    GroupCreateRequest,
    GroupRenameRequest,
    LayoutSetRequest,
    create_group,
    rename_group,
    set_topics_layout,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.members.service import (
    BulkMemberAddRequest,
    BulkMemberItem,
    BulkMemberRemoveItem,
    BulkMemberRemoveRequest,
    MemberNotPresentError,
    ProtectedAccountError,
    ProtectedUserNotFoundError,
    bulk_add_members,
    bulk_remove_members,
    check_protected_member,
    demote_member,
    promote_member,
    restrict_member,
    set_member_rank,
)
from telegram_assistant.members.telethon_backend import TelethonMemberBackend
from telegram_assistant.messages.pacing import PacedFloodWaitError, Pacer
from telegram_assistant.messages.service import (
    MessageSendNeedsReview,
    SendMessageRequest,
    send_message,
)
from telegram_assistant.messages.telethon_backend import TelethonMessageBackend
from telegram_assistant.observability.alerts import AlertEvent
from telegram_assistant.persistence.models import OperationStatus
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.accounts import (
    collect_sibling_protected_accounts,
)
from telegram_assistant.telegram_client.errors import (
    AccountFrozenError,
    PeerFloodAccountError,
)
from telegram_assistant.topics.service import (
    TopicCloseRequest,
    TopicCreateRequest,
    TopicOpenRequest,
    TopicRenameRequest,
    close_topic,
    create_topic,
    open_topic,
    rename_topic,
)
from telegram_assistant.worker.queue import BulkItemSpec, FloodWaitError, WorkerQueue


class _RecordingAlertSink:
    def __init__(self) -> None:
        self.events: list[AlertEvent] = []

    async def emit(self, event: AlertEvent) -> None:
        self.events.append(event)


# ---------------------------------------------------------------------------
# 1. Review #1: Stale/dead @username in protected list skipped with warning,
#    saved sibling user_id used directly, transient errors still fail closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_protected_member_skips_definite_not_found_entry_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    username_not_occupied_cls = type("UsernameNotOccupiedError", (Exception,), {})
    username_invalid_cls = type("UsernameInvalidError", (Exception,), {})

    class _Client:
        def __init__(self) -> None:
            self.actions = 0
            self.entity_calls: list[Any] = []

        async def get_entity(self, ref: Any) -> Any:
            self.entity_calls.append(ref)
            if ref == "@dead_occupied":
                raise username_not_occupied_cls("USERNAME_NOT_OCCUPIED")
            if ref == "@dead_invalid":
                raise username_invalid_cls("USERNAME_INVALID")
            if ref == "@dead_telethon_val":
                raise ValueError('No user has "dead_telethon_val" as username')
            if ref == "+79990001122":
                raise ValueError(
                    'Cannot find any entity corresponding to "+79990001122"'
                )
            if ref == "@cache_miss_user":
                raise ValueError(
                    'Could not find the input entity for "@cache_miss_user"'
                )
            if ref == "@live_admin":
                return SimpleNamespace(id=777001)
            if ref == "@unrelated":
                return SimpleNamespace(id=888002)
            raise AssertionError(f"unexpected ref {ref!r}")

        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=1, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            self.actions += 1
            return SimpleNamespace()

    client = _Client()
    backend = TelethonMemberBackend(client)

    # Definite username-not-found variants translate to ProtectedUserNotFoundError
    # AND are cached per backend so repeated bulk checks do not spam ResolveUsername.
    for dead_ref in (
        "@dead_occupied",
        "@dead_invalid",
        "@dead_telethon_val",
    ):
        with pytest.raises(ProtectedUserNotFoundError):
            await backend.resolve_user_id(dead_ref)
    calls_after_first = len(client.entity_calls)
    for dead_ref in (
        "@dead_occupied",
        "@dead_invalid",
        "@dead_telethon_val",
    ):
        with pytest.raises(ProtectedUserNotFoundError):
            await backend.resolve_user_id(dead_ref)
    assert len(client.entity_calls) == calls_after_first

    # Phone missing from contacts & session-cache miss MUST NOT be treated as not-found
    with pytest.raises(ProtectedAccountError, match=r"\+79990001122"):
        await check_protected_member(
            "@unrelated",
            {"+79990001122"},
            force=False,
            action="restrict",
            backend=backend,
        )
    with pytest.raises(ProtectedAccountError, match="@cache_miss_user"):
        await check_protected_member(
            "@unrelated",
            {"@cache_miss_user"},
            force=False,
            action="restrict",
            backend=backend,
        )

    protected = {
        "@dead_occupied",
        "@dead_invalid",
        "@dead_telethon_val",
        "@live_admin",
    }

    # Unrelated user can be moderated across all moderation ops despite dead entries
    with caplog.at_level(logging.WARNING, logger="telegram_assistant.members.service"):
        r1 = await restrict_member(
            backend=backend, chat_id=-1001, user="@unrelated", protected_users=protected
        )
        r2 = await demote_member(
            backend=backend, chat_id=-1001, user="@unrelated", protected_users=protected
        )
        r3 = await promote_member(
            backend=backend, chat_id=-1001, user="@unrelated", protected_users=protected
        )
        r4 = await set_member_rank(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            rank="member",
            protected_users=protected,
        )
    assert (r1.action, r2.action, r3.action, r4.action) == (
        "restricted",
        "demoted",
        "promoted",
        "rank_updated",
    )
    assert client.actions == 4
    assert any(
        "protected_member_entry_not_found" in rec.message for rec in caplog.records
    )

    # Active protected account is STILL blocked by numeric ID despite dead entries
    with pytest.raises(ProtectedAccountError, match="777001"):
        await restrict_member(
            backend=backend, chat_id=-1001, user="777001", protected_users=protected
        )

    # Exact string match still blocks even a dead username before any RPC
    with pytest.raises(ProtectedAccountError, match="@dead_occupied"):
        await restrict_member(
            backend=backend,
            chat_id=-1001,
            user="@dead_occupied",
            protected_users=protected,
        )


@pytest.mark.asyncio
async def test_protected_member_transient_error_and_unresolvable_target_fail_closed() -> None:
    rpc_error_cls = type("RPCError", (Exception,), {})

    class _TransientClient:
        def __init__(self) -> None:
            self.mode = "connection"

        async def get_entity(self, ref: Any) -> Any:
            if ref == "@unrelated":
                return SimpleNamespace(id=888002)
            if ref == "@unresolvable_target":
                raise ValueError('No user has "unresolvable_target" as username')
            if ref == "@reserve_admin":
                if self.mode == "connection":
                    raise ConnectionError("network down")
                if self.mode == "timeout":
                    raise TimeoutError("rpc timed out")
                raise rpc_error_cls("INTERNAL_SERVER_ERROR")
            raise AssertionError(f"unexpected {ref!r}")

    client = _TransientClient()
    backend = TelethonMemberBackend(client)

    for mode in ("connection", "timeout", "rpc"):
        client.mode = mode
        with pytest.raises(ProtectedAccountError, match="@reserve_admin"):
            await check_protected_member(
                "@unrelated",
                {"@reserve_admin"},
                force=False,
                action="restrict",
                backend=backend,
            )

    # Unresolvable target still fails closed (cannot verify against numeric protected IDs)
    with pytest.raises(ProtectedAccountError, match="failed to resolve target"):
        await check_protected_member(
            "@unresolvable_target",
            {"777001"},
            force=False,
            action="restrict",
            backend=backend,
        )


@pytest.mark.asyncio
async def test_sibling_saved_user_id_protects_renamed_account_without_blocking_others(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        "creator": {
            **raw["telegram"],
            "session_path": str(tmp_path / "creator.session"),
        },
        "worker": {
            **raw["telegram"],
            "session_path": str(tmp_path / "worker.session"),
            "username": "old_worker_handle",
        },
    }
    raw["default_account"] = "creator"
    cfg = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "state.db"
    gate = RateGateStore(db_path)
    gate.record_account_identity("worker", user_id=20002, username="old_worker_handle")

    protected = collect_sibling_protected_accounts(cfg, db_path)
    assert "20002" in protected
    assert "@old_worker_handle" in protected

    resolve_calls: list[Any] = []
    username_not_occupied_cls = type("UsernameNotOccupiedError", (Exception,), {})

    class _RenamedSiblingClient:
        async def get_entity(self, ref: Any) -> Any:
            resolve_calls.append(ref)
            if ref == "@new_worker_handle":
                return SimpleNamespace(id=20002)
            if ref == "@old_worker_handle":
                raise username_not_occupied_cls("USERNAME_NOT_OCCUPIED")
            if ref == "@unrelated":
                return SimpleNamespace(id=99999)
            if ref == "@reserve_account":
                return SimpleNamespace(id=30003)
            if ref == "@planfix_bot":
                return SimpleNamespace(id=40004)
            raise AssertionError(f"unexpected {ref!r}")

    backend = TelethonMemberBackend(_RenamedSiblingClient())

    # Moderating renamed sibling @new_worker_handle matches saved user_id 20002
    # directly BEFORE resolving any @username protected entries!
    with pytest.raises(ProtectedAccountError, match="@new_worker_handle"):
        await check_protected_member(
            "@new_worker_handle",
            protected,
            force=False,
            action="restrict",
            backend=backend,
        )
    assert resolve_calls == ["@new_worker_handle"]

    # Moderating unrelated user skips stale @old_worker_handle and succeeds
    warnings = await check_protected_member(
        "@unrelated",
        protected,
        force=False,
        action="restrict",
        backend=backend,
    )
    assert warnings == []


# ---------------------------------------------------------------------------
# 2. Review #2: CLI bulk-add & bulk-remove sleep and retry on PacedFloodWaitError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_queue_cli_mode_retries_paced_flood_wait_while_http_raises(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cli_fw.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path)
    now = 1000.0
    queue_sleeps: list[float] = []
    pacer_sleeps: list[float] = []

    async def _queue_sleep(sec: float) -> None:
        nonlocal now
        queue_sleeps.append(sec)
        now += sec

    async def _pacer_sleep(sec: float) -> None:
        nonlocal now
        pacer_sleeps.append(sec)
        now += sec

    # Safe-template style pacer: min_interval + daily_limit, default max_wait=60s,
    # CLI mode (max_inline_wait_seconds=None).
    cli_pacer = Pacer(
        gate,
        min_interval_seconds=2.0,
        daily_limit=10,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        max_inline_wait_seconds=None,
        sleep=_pacer_sleep,
        clock=lambda: now,
    )
    cli_queue = WorkerQueue(
        store,
        flood_wait_safety_margin_seconds=5.0,
        max_inline_wait_seconds=None,
        sleep=_queue_sleep,
    )

    # 1) bulk_add_members: FLOOD_WAIT 75s (> 55s -> Pacer raises PacedFloodWaitError
    #    with retry_after_seconds=80s); CLI queue sleeps 80s and completes!
    class _LongFwAddBackend:
        def __init__(self) -> None:
            self.attempts = 0
            self.added: list[str] = []

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.attempts += 1
            if user == "@u2" and self.attempts == 2:
                raise FloodWaitError(75.0)
            self.added.append(user)

        async def promote_admin(self, **_kw: Any) -> None:
            return None

    add_backend = _LongFwAddBackend()
    add_res, add_op = await bulk_add_members(
        backend=add_backend,
        store=store,
        queue=cli_queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-1001,
            items=(BulkMemberItem(user="@u1"), BulkMemberItem(user="@u2")),
            operation_id="op-cli-add-fw",
        ),
        pacer=cli_pacer,
        account_id="cli_acc",
    )
    assert add_op.status is OperationStatus.COMPLETED
    assert add_res.added == 2
    assert add_backend.added == ["@u1", "@u2"]
    assert queue_sleeps == [80.0]

    # 2) bulk_remove_members: same long FLOOD_WAIT 75s sleeps and completes in CLI mode
    queue_sleeps.clear()

    class _LongFwRemoveBackend:
        def __init__(self) -> None:
            self.ban_calls = 0
            self.unbanned: list[str] = []

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            self.ban_calls += 1
            if self.ban_calls == 1:
                raise FloodWaitError(75.0)

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            self.unbanned.append(user)

    rm_backend = _LongFwRemoveBackend()
    rm_res, rm_op = await bulk_remove_members(
        backend=rm_backend,
        store=store,
        queue=cli_queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-1001,
            items=(BulkMemberRemoveItem(user="@u1"),),
            mode="ban_unban",
            operation_id="op-cli-rm-fw",
        ),
        pacer=cli_pacer,
        account_id="cli_acc",
    )
    assert rm_op.status is OperationStatus.COMPLETED
    assert rm_res.removed == 1
    assert rm_backend.unbanned == ["@u1"]
    assert queue_sleeps == [80.0]

    # 3) run_operation in CLI mode also retries PacedFloodWaitError using retry_after_seconds
    queue_sleeps.clear()
    op_single = store.begin_operation(
        operation_type="single_test",
        idempotency_key="single-paced-fw",
        request_payload={},
    ).operation
    single_calls = 0

    async def _single_handler() -> dict[str, Any]:
        nonlocal single_calls
        single_calls += 1
        if single_calls == 1:
            raise PacedFloodWaitError(70.0, retry_after_seconds=75.0)
        return {"ok": True}

    single_rec = await cli_queue.run_operation(op_single.id, _single_handler)
    assert single_rec.status is OperationStatus.COMPLETED
    assert queue_sleeps == [75.0]

    # 4) HTTP/MCP mode (max_inline_wait_seconds set) STILL re-raises PacedFloodWaitError
    http_sleeps: list[float] = []

    async def _http_sleep(sec: float) -> None:
        http_sleeps.append(sec)

    http_queue = WorkerQueue(
        store,
        max_inline_wait_seconds=10.0,
        sleep=_http_sleep,
    )
    op_http = store.begin_operation(
        operation_type="http_test",
        idempotency_key="http-paced-fw",
        request_payload={},
    ).operation

    async def _http_handler(_spec: BulkItemSpec) -> dict[str, Any]:
        raise PacedFloodWaitError(70.0, retry_after_seconds=75.0)

    with pytest.raises(PacedFloodWaitError):
        await http_queue.run_bulk(
            op_http.id, [BulkItemSpec("item-http", {})], _http_handler
        )
    assert http_sleeps == []


# ---------------------------------------------------------------------------
# 3. TODO #2: Pre-side-effect AccountSafetyError deletes op row & quarantines;
#    post-side-effect AccountSafetyError marks needs_review & quarantines
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_group_account_safety_error_pre_vs_post_creation(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "groups_safety.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path)
    alerts = _RecordingAlertSink()

    class _SafetyGroupBackend:
        def __init__(self) -> None:
            self.fail_create: Exception | None = PeerFloodAccountError(
                "PEER_FLOOD", account_id="acc1", quarantine_seconds=600
            )
            self.fail_enable_forum: Exception | None = None

        async def create_supergroup(
            self, *, title: str, about: str | None, enable_topics: bool
        ) -> int:
            if self.fail_create is not None:
                raise self.fail_create
            return -100901

        async def enable_forum(self, *, chat_id: int) -> None:
            if self.fail_enable_forum is not None:
                raise self.fail_enable_forum

        async def set_default_permissions(self, **_kw: Any) -> None:
            return None

        async def set_topics_layout(self, **_kw: Any) -> None:
            return None

        async def create_invite_link(self, *, chat_id: int) -> str:
            return "https://t.me/+ok"

        async def add_member(self, **_kw: Any) -> None:
            return None

        async def promote_admin(self, **_kw: Any) -> None:
            return None

        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

    backend = _SafetyGroupBackend()

    # 1) Pre-creation PEER_FLOOD -> quarantine recorded + op row DELETED
    with pytest.raises(PeerFloodAccountError):
        await create_group(
            backend=backend,  # type: ignore[arg-type]
            folder_backend=None,
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(
                title="SafeGroup", external_ref=9101, skip_folder=True
            ),
            rate_gate=gate,
            alert_sink=alerts,
            account_id="acc1",
        )
    assert gate.is_quarantined("acc1") is True
    assert len(alerts.events) == 1
    assert store.find_by_idempotency_key("group_create:external_ref=9101") is None

    # After quarantine clears, retrying the SAME external_ref succeeds cleanly!
    gate.clear_quarantine("acc1")
    backend.fail_create = None
    res, op = await create_group(
        backend=backend,  # type: ignore[arg-type]
        folder_backend=None,
        store=store,
        config=cfg.telegram,
        plugins=PluginRegistry(),
        request=GroupCreateRequest(
            title="SafeGroup", external_ref=9101, skip_folder=True
        ),
        rate_gate=gate,
        alert_sink=alerts,
        account_id="acc1",
    )
    assert op.status is OperationStatus.COMPLETED
    assert res.telegram_chat_id == -100901

    # 2) Post-creation AccountFrozenError -> quarantine recorded + NEEDS_REVIEW with chat_id
    backend.fail_enable_forum = AccountFrozenError(
        "FROZEN_METHOD_INVALID", account_id="acc1"
    )
    with pytest.raises(AccountFrozenError):
        await create_group(
            backend=backend,  # type: ignore[arg-type]
            folder_backend=None,
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(
                title="PartialSafetyGroup",
                external_ref=9102,
                enable_topics=True,
                skip_folder=True,
            ),
            rate_gate=gate,
            alert_sink=alerts,
            account_id="acc1",
        )
    assert gate.is_quarantined("acc1") is True
    op_post = store.find_by_idempotency_key("group_create:external_ref=9102")
    assert op_post is not None
    assert op_post.status is OperationStatus.NEEDS_REVIEW
    assert op_post.result_payload == {"telegram_chat_id": -100901, "partial": True}


@pytest.mark.asyncio
async def test_topics_and_messages_pre_vs_post_account_safety_error(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "tm_safety.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path)

    class _TopicBackend:
        def __init__(self) -> None:
            self.fail_create: Exception | None = PeerFloodAccountError(
                "PEER_FLOOD", account_id="acc_t", quarantine_seconds=600
            )
            self.fail_send: Exception | None = None
            self.fail_mut: Exception | None = PeerFloodAccountError(
                "PEER_FLOOD", account_id="acc_t", quarantine_seconds=600
            )

        async def create_topic(self, *, chat_id: int, name: str) -> int:
            if self.fail_create is not None:
                raise self.fail_create
            return 404

        async def send_message(
            self, *, chat_id: int, text: str, topic_id: int | None = None
        ) -> int:
            if self.fail_send is not None:
                raise self.fail_send
            return 505

        async def close_topic(self, *, chat_id: int, topic_id: int) -> None:
            if self.fail_mut is not None:
                raise self.fail_mut

        async def open_topic(self, *, chat_id: int, topic_id: int) -> None:
            if self.fail_mut is not None:
                raise self.fail_mut

        async def rename_topic(
            self, *, chat_id: int, topic_id: int, title: str
        ) -> None:
            if self.fail_mut is not None:
                raise self.fail_mut

    t_be = _TopicBackend()

    # create_topic pre-create AccountSafetyError -> quarantined + deleted row + retryable
    with pytest.raises(PeerFloodAccountError):
        await create_topic(
            backend=t_be,  # type: ignore[arg-type]
            store=store,
            request=TopicCreateRequest(
                telegram_chat_id=-1001, topic_name="T1", external_ref="t-safe-1"
            ),
            rate_gate=gate,
            account_id="acc_t",
        )
    assert gate.is_quarantined("acc_t") is True
    assert store.find_by_idempotency_key("topic_create:external_ref=t-safe-1") is None

    gate.clear_quarantine("acc_t")
    t_be.fail_create = None
    t_res, t_op = await create_topic(
        backend=t_be,  # type: ignore[arg-type]
        store=store,
        request=TopicCreateRequest(
            telegram_chat_id=-1001, topic_name="T1", external_ref="t-safe-1"
        ),
        rate_gate=gate,
        account_id="acc_t",
    )
    assert t_op.status is OperationStatus.COMPLETED
    assert t_res.telegram_topic_id == 404

    # create_topic post-create AccountSafetyError -> quarantined + NEEDS_REVIEW with topic_id
    t_be.fail_send = AccountFrozenError("FROZEN_METHOD_INVALID", account_id="acc_t")
    with pytest.raises(AccountFrozenError):
        await create_topic(
            backend=t_be,  # type: ignore[arg-type]
            store=store,
            request=TopicCreateRequest(
                telegram_chat_id=-1001, topic_name="T2", external_ref="t-safe-2"
            ),
            rate_gate=gate,
            account_id="acc_t",
        )
    op_t2 = store.find_by_idempotency_key("topic_create:external_ref=t-safe-2")
    assert op_t2 is not None and op_t2.status is OperationStatus.NEEDS_REVIEW
    assert op_t2.result_payload == {
        "telegram_chat_id": -1001,
        "telegram_topic_id": 404,
        "partial": True,
    }

    # close_topic, open_topic, rename_topic -> delete pending row + record quarantine
    for coro in (
        close_topic(
            backend=t_be,  # type: ignore[arg-type]
            store=store,
            request=TopicCloseRequest(telegram_chat_id=-1001, telegram_topic_id=404),
            rate_gate=gate,
            account_id="acc_t",
        ),
        open_topic(
            backend=t_be,  # type: ignore[arg-type]
            store=store,
            request=TopicOpenRequest(telegram_chat_id=-1001, telegram_topic_id=404),
            rate_gate=gate,
            account_id="acc_t",
        ),
        rename_topic(
            backend=t_be,  # type: ignore[arg-type]
            store=store,
            request=TopicRenameRequest(
                telegram_chat_id=-1001, telegram_topic_id=404, new_title="Renamed"
            ),
            rate_gate=gate,
            account_id="acc_t",
        ),
    ):
        gate.clear_quarantine("acc_t")
        with pytest.raises(PeerFloodAccountError):
            await coro
        assert gate.is_quarantined("acc_t") is True

    assert (
        store.find_by_idempotency_key("topic_rename:chat=-1001:topic=404:title=Renamed")
        is None
    )
    gate.clear_quarantine("acc_t")
    t_be.fail_mut = None
    ren_res, ren_op = await rename_topic(
        backend=t_be,  # type: ignore[arg-type]
        store=store,
        request=TopicRenameRequest(
            telegram_chat_id=-1001, telegram_topic_id=404, new_title="Renamed"
        ),
        rate_gate=gate,
        account_id="acc_t",
    )
    assert ren_op.status is OperationStatus.COMPLETED
    assert ren_res.new_title == "Renamed"

    # send_message pre-side-effect AccountSafetyError -> delete row + quarantine + retry works
    class _MsgBackend:
        def __init__(self) -> None:
            self.fail: Exception | None = PeerFloodAccountError(
                "PEER_FLOOD", account_id="acc_m", quarantine_seconds=600
            )

        async def send_message(self, **_kw: Any) -> int:
            if self.fail is not None:
                raise self.fail
            return 808

    m_be = _MsgBackend()
    with pytest.raises(PeerFloodAccountError):
        await send_message(
            backend=m_be,  # type: ignore[arg-type]
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="hello", operation_id="op-msg-safe"
            ),
            rate_gate=gate,
            account_id="acc_m",
        )
    assert gate.is_quarantined("acc_m") is True
    assert (
        store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-msg-safe")
        is None
    )
    gate.clear_quarantine("acc_m")
    m_be.fail = None
    m_res, m_op = await send_message(
        backend=m_be,  # type: ignore[arg-type]
        store=store,
        request=SendMessageRequest(
            telegram_chat_id=-1001, text="hello", operation_id="op-msg-safe"
        ),
        rate_gate=gate,
        account_id="acc_m",
    )
    assert m_op.status is OperationStatus.COMPLETED
    assert m_res.telegram_message_id == 808


# ---------------------------------------------------------------------------
# 4. TODO #3: Pacer enforce_inline_wait=False & bulk_remove ban_unban recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pacer_enforce_inline_wait_false_bypasses_inline_cap_not_max_wait(
    tmp_path: Path,
) -> None:
    gate = RateGateStore(tmp_path / "gate_inline.db")
    now = 1000.0
    sleeps: list[float] = []

    async def _sleep(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=15.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        max_flood_wait_retries=3,
        max_inline_wait_seconds=10.0,
        sleep=_sleep,
        clock=lambda: now,
    )

    # First call books the slot at 1000 -> next allowed at 1015 (15s > 10s inline cap)
    assert await pacer.run("k1", lambda: _ok()) == "ok"

    # Default enforce_inline_wait=True rejects the 15s slot wait immediately
    with pytest.raises(PacedFloodWaitError):
        await pacer.run("k1", lambda: _ok())
    assert sleeps == []

    # enforce_inline_wait=False sleeps the 15s slot wait AND a 20s FLOOD_WAIT (25s <= 60s)
    attempts = 0

    async def _fw20_once() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FloodWaitError(20.0)
        return "unbanned"

    res = await pacer.run(
        "k1", _fw20_once, consume_budget=False, enforce_inline_wait=False
    )
    assert res == "unbanned"
    assert sleeps == [15.0, 25.0]
    assert gate.peek("k1") >= 1040.0

    # Still enforces max_flood_wait_seconds=60.0 even when enforce_inline_wait=False
    async def _fw70() -> str:
        raise FloodWaitError(70.0)

    with pytest.raises(PacedFloodWaitError) as exc_max:
        await pacer.run("k2", _fw70, consume_budget=False, enforce_inline_wait=False)
    assert exc_max.value.retry_after_seconds == pytest.approx(75.0)


@pytest.mark.asyncio
async def test_bulk_remove_ban_unban_waits_for_unban_flood_wait_and_recovers_on_retry(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ban_unban_rec.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path)
    now = 2000.0
    sleeps: list[float] = []

    async def _sleep(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    # HTTP-style pacer & queue with max_inline_wait_seconds=10.0
    pacer = Pacer(
        gate,
        min_interval_seconds=0.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        max_flood_wait_retries=3,
        max_inline_wait_seconds=10.0,
        sleep=_sleep,
        clock=lambda: now,
    )
    queue = WorkerQueue(store, max_inline_wait_seconds=10.0, sleep=_sleep)

    # Case 1: unban hits FLOOD_WAIT 25s (pause 30s > 10s inline cap, <= 60s max_wait)
    # -> enforce_inline_wait=False waits 30s and completes unban without stranding user!
    class _UnbanFwBackend:
        def __init__(self) -> None:
            self.banned: list[str] = []
            self.unbanned: list[str] = []
            self.unban_attempts = 0

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            self.banned.append(user)

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            self.unban_attempts += 1
            if self.unban_attempts == 1:
                raise FloodWaitError(25.0)
            self.unbanned.append(user)

    be1 = _UnbanFwBackend()
    res1, op1 = await bulk_remove_members(
        backend=be1,
        store=store,
        queue=queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-1001,
            items=(BulkMemberRemoveItem(user="@alice"),),
            mode="ban_unban",
            operation_id="op-unban-fw-30s",
        ),
        pacer=pacer,
        account_id="acc_u1",
    )
    assert op1.status is OperationStatus.COMPLETED
    assert res1.removed == 1
    assert be1.banned == ["@alice"]
    assert be1.unbanned == ["@alice"]
    assert sleeps == [30.0]

    # Case 2: unban hits catastrophic FLOOD_WAIT 120s (> max_wait=60s) under HTTP:
    # ban succeeded -> durable banned_pending_unban recorded -> retry skips ban_member
    # (even though ban_member would raise MemberNotPresentError) and completes unban!
    class _CatastrophicUnbanFwBackend:
        def __init__(self) -> None:
            self.banned_users: set[str] = set()
            self.ban_calls: list[str] = []
            self.unban_calls: list[str] = []
            self.fail_unban: Exception | None = FloodWaitError(120.0)

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            self.ban_calls.append(user)
            if user in self.banned_users:
                raise MemberNotPresentError("user already kicked/banned")
            self.banned_users.add(user)

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            self.unban_calls.append(user)
            if self.fail_unban is not None:
                raise self.fail_unban
            self.banned_users.discard(user)

    be2 = _CatastrophicUnbanFwBackend()
    req2 = BulkMemberRemoveRequest(
        telegram_chat_id=-1001,
        items=(BulkMemberRemoveItem(user="@bob"),),
        mode="ban_unban",
        operation_id="op-unban-fw-120s",
    )
    with pytest.raises(PacedFloodWaitError):
        await bulk_remove_members(
            backend=be2,
            store=store,
            queue=queue,
            request=req2,
            pacer=pacer,
            account_id="acc_u2",
        )
    assert be2.banned_users == {"@bob"}
    op2_mid = store.find_by_idempotency_key("member_bulk_remove:id=op-unban-fw-120s")
    assert op2_mid is not None
    assert op2_mid.status is OperationStatus.PENDING
    assert op2_mid.result_payload is not None
    assert len(op2_mid.result_payload.get("banned_pending_unban") or []) == 1

    # Advance clock past cooldown and retry same operation_id
    now += 200.0
    be2.fail_unban = None
    res2, op2 = await bulk_remove_members(
        backend=be2,
        store=store,
        queue=queue,
        request=req2,
        pacer=pacer,
        account_id="acc_u2",
    )
    assert op2.status is OperationStatus.COMPLETED
    assert res2.removed == 1
    assert be2.ban_calls == ["@bob"]  # ban_member NOT called again!
    assert be2.unban_calls == ["@bob", "@bob"]
    assert be2.banned_users == set()

    # Case 3: unban hits network error -> parent needs_review keeps banned_pending_unban;
    # after operations retry reset, re-running skips ban_member and completes unban!
    be3 = _CatastrophicUnbanFwBackend()
    be3.fail_unban = ConnectionError("dropped during unban")
    req3 = BulkMemberRemoveRequest(
        telegram_chat_id=-1001,
        items=(BulkMemberRemoveItem(user="@charlie"),),
        mode="ban_unban",
        operation_id="op-unban-neterr",
    )
    res3_fail, op3_fail = await bulk_remove_members(
        backend=be3,
        store=store,
        queue=queue,
        request=req3,
        pacer=pacer,
        account_id="acc_u3",
    )
    assert op3_fail.status is OperationStatus.NEEDS_REVIEW
    assert res3_fail.failed == 1
    assert be3.banned_users == {"@charlie"}
    assert op3_fail.result_payload is not None
    assert len(op3_fail.result_payload.get("banned_pending_unban") or []) == 1

    # Operator resets for retry, network recovers -> unban finishes without re-banning
    store.reset_operation_for_retry(op3_fail.id)
    store.reset_items_for_retry(op3_fail.id)
    be3.fail_unban = None
    res3_ok, op3_ok = await bulk_remove_members(
        backend=be3,
        store=store,
        queue=queue,
        request=req3,
        pacer=pacer,
        account_id="acc_u3",
    )
    assert op3_ok.status is OperationStatus.COMPLETED
    assert res3_ok.removed == 1
    assert be3.ban_calls == ["@charlie"]
    assert be3.banned_users == set()


async def _ok() -> str:
    return "ok"


# ---------------------------------------------------------------------------
# 5. TODO #4: Album > 10 files attaches partial_sent_ids on ANY error after
#    chunk 1 (both standard and TL paths) and marks operation needs_review
# ---------------------------------------------------------------------------


def _make_12_files(tmp_path: Path) -> tuple[str, ...]:
    paths: list[str] = []
    for i in range(12):
        p = tmp_path / f"photo_{i:02d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0fakejpg")
        paths.append(str(p))
    return tuple(paths)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tl", [False, True])
@pytest.mark.parametrize(
    "error_factory,expected_exc_type",
    [
        (lambda: ConnectionError("connection reset"), MessageSendNeedsReview),
        (lambda: RuntimeError("internal rpc failure"), MessageSendNeedsReview),
        (
            lambda: type("PeerFloodError", (Exception,), {})("PEER_FLOOD"),
            PeerFloodAccountError,
        ),
    ],
)
async def test_album_over_10_files_any_error_on_chunk2_marks_needs_review_with_partial_ids(
    tmp_path: Path,
    use_tl: bool,
    error_factory: Any,
    expected_exc_type: type[Exception],
) -> None:
    files = _make_12_files(tmp_path)
    store = OperationStore(tmp_path / "album_partial.db")
    gate = RateGateStore(tmp_path / "album_partial.db")

    class _ChunkFailClient:
        parse_mode = None

        def __init__(self) -> None:
            self._next_id = 200
            self.chunk_calls = 0

        async def get_input_entity(self, peer: Any) -> Any:
            return types.InputPeerChannel(channel_id=abs(int(peer)), access_hash=1)

        async def upload_file(self, path: Any, **kwargs: Any) -> Any:
            return types.InputFile(
                id=1, parts=1, name=Path(str(path)).name, md5_checksum=""
            )

        async def send_file(self, entity: Any, file: Any, **kwargs: Any) -> Any:
            self.chunk_calls += 1
            if self.chunk_calls == 2:
                raise error_factory()
            msgs = []
            for _ in file:
                self._next_id += 1
                msgs.append(SimpleNamespace(id=self._next_id))
            return msgs

        async def __call__(self, req: Any) -> Any:
            if isinstance(req, functions.messages.UploadMediaRequest):
                return types.MessageMediaPhoto(
                    photo=types.Photo(
                        id=1,
                        access_hash=2,
                        file_reference=b"ref",
                        date=1700000000,
                        sizes=[],
                        dc_id=1,
                    )
                )
            if isinstance(req, functions.messages.SendMultiMediaRequest):
                self.chunk_calls += 1
                if self.chunk_calls == 2:
                    raise error_factory()
                updates = []
                for item in req.multi_media:
                    self._next_id += 1
                    updates.append(
                        types.UpdateMessageID(id=self._next_id, random_id=item.random_id)
                    )
                return types.Updates(
                    updates=updates, users=[], chats=[], date=1700000000, seq=0
                )
            raise AssertionError(f"unexpected request {type(req).__name__}")

    client = _ChunkFailClient()
    backend = TelethonMessageBackend(client)
    op_id = f"op-album-{'tl' if use_tl else 'std'}-{expected_exc_type.__name__}"

    with pytest.raises(expected_exc_type):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="12-file album",
                files=files,
                spoiler=use_tl,
                invert_media=use_tl,
                operation_id=op_id,
            ),
            rate_gate=gate,
            account_id="acc_alb",
        )

    op = store.find_by_idempotency_key(f"message_send:chat=-1001:topic=-:id={op_id}")
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW
    assert op.result_payload == {
        "telegram_chat_id": -1001,
        "telegram_message_ids": list(range(201, 211)),
        "partial": True,
    }
    if expected_exc_type is PeerFloodAccountError:
        assert gate.is_quarantined("acc_alb") is True
        gate.clear_quarantine("acc_alb")

    # Retrying the same operation_id MUST refuse with MessageSendNeedsReview
    # instead of re-sending chunk 1!
    with pytest.raises(MessageSendNeedsReview):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="12-file album",
                files=files,
                spoiler=use_tl,
                invert_media=use_tl,
                operation_id=op_id,
            ),
            rate_gate=gate,
            account_id="acc_alb",
        )
    assert client.chunk_calls == 2


@pytest.mark.asyncio
async def test_album_over_10_files_chunk1_error_marks_failed_not_needs_review(
    tmp_path: Path,
) -> None:
    files = _make_12_files(tmp_path)
    store = OperationStore(tmp_path / "album_chunk1_fail.db")

    class _Chunk1FailClient:
        async def send_file(self, entity: Any, file: Any, **kwargs: Any) -> Any:
            raise RuntimeError("chunk 1 failed before any message sent")

    with pytest.raises(RuntimeError, match="chunk 1 failed"):
        await send_message(
            backend=TelethonMessageBackend(_Chunk1FailClient()),
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="12-file album",
                files=files,
                operation_id="op-chunk1-fail",
            ),
        )

    op = store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-chunk1-fail")
    assert op is not None
    assert op.status is OperationStatus.FAILED
    assert op.result_payload is None


# ---------------------------------------------------------------------------
# 6. Additional review fixes: set_topics_layout / rename_group safety errors,
#    ban_unban with pacer=None, and banned_pending_unban reload/merge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_layout_and_rename_safety_errors_delete_row_and_quarantine(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "grp_mut_safety.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path)
    alerts = _RecordingAlertSink()

    class _GroupMutBackend:
        def __init__(self) -> None:
            self.fail: Exception | None = PeerFloodAccountError(
                "PEER_FLOOD", account_id="default", quarantine_seconds=600
            )
            self.calls: list[str] = []

        async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
            self.calls.append("layout")
            if self.fail is not None:
                raise self.fail

        async def set_title(self, *, chat_id: int, title: str) -> None:
            self.calls.append("rename")
            if self.fail is not None:
                raise self.fail

    backend = _GroupMutBackend()

    # Domain: set_topics_layout records quarantine, emits alert, deletes pending row
    with pytest.raises(PeerFloodAccountError):
        await set_topics_layout(
            backend=backend,  # type: ignore[arg-type]
            store=store,
            request=LayoutSetRequest(telegram_chat_id=-1001, layout="tabs"),
            rate_gate=gate,
            alert_sink=alerts,
            account_id="default",
        )
    assert gate.is_quarantined("default") is True
    assert len(alerts.events) == 1
    assert store.find_by_idempotency_key("group_layout_set:chat=-1001:layout=tabs") is None

    # Domain: quarantined account rejected before backend call
    calls_before = len(backend.calls)
    with pytest.raises(PeerFloodAccountError.__mro__[1]):
        await rename_group(
            backend=backend,  # type: ignore[arg-type]
            store=store,
            request=GroupRenameRequest(telegram_chat_id=-1001, new_title="RenamedGrp"),
            rate_gate=gate,
            account_id="default",
        )
    assert len(backend.calls) == calls_before

    # HTTP: POST /telegram/groups/layout & /telegram/groups/rename wire rate_gate,
    # delete pending row on safety error, return 429, and succeed on retry after clear.
    gate.clear_quarantine("default")
    app = create_app(
        cfg,
        database_path=db_path,
        operation_store=store,
        group_backend_factory=lambda _r: backend,
    )
    app.state.rate_gate_store = gate
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_layout = await client.post(
            "/telegram/groups/layout",
            headers=hdr,
            json={"chat_id": -1001, "layout": "tabs"},
        )
        assert r_layout.status_code == 429, r_layout.text
        assert gate.is_quarantined("default") is True
        assert (
            store.find_by_idempotency_key("group_layout_set:chat=-1001:layout=tabs")
            is None
        )

        gate.clear_quarantine("default")
        r_rename = await client.post(
            "/telegram/groups/rename",
            headers=hdr,
            json={"chat_id": -1001, "new_title": "RenamedGrp"},
        )
        assert r_rename.status_code == 429, r_rename.text
        assert gate.is_quarantined("default") is True
        assert (
            store.find_by_idempotency_key(
                "group_rename:chat=-1001:title=RenamedGrp"
            )
            is None
        )

        gate.clear_quarantine("default")
        backend.fail = None
        r_layout_ok = await client.post(
            "/telegram/groups/layout",
            headers=hdr,
            json={"chat_id": -1001, "layout": "tabs"},
        )
        assert r_layout_ok.status_code == 200, r_layout_ok.text
        r_rename_ok = await client.post(
            "/telegram/groups/rename",
            headers=hdr,
            json={"chat_id": -1001, "new_title": "RenamedGrp"},
        )
        assert r_rename_ok.status_code == 200, r_rename_ok.text


@pytest.mark.asyncio
async def test_bulk_remove_ban_unban_without_pacer_waits_past_http_inline_cap_and_merges_state(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ban_unban_nopacer.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path)
    sleeps: list[float] = []

    async def _sleep(sec: float) -> None:
        sleeps.append(sec)

    # Default HTTP/MCP config: pacer is None, queue still caps inline wait at 10s
    queue = WorkerQueue(store, max_inline_wait_seconds=10.0, sleep=_sleep)

    class _NoPacerUnbanFwBackend:
        def __init__(self) -> None:
            self.banned: list[str] = []
            self.unbanned: list[str] = []
            self.unban_attempts = 0

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            self.banned.append(user)

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            self.unban_attempts += 1
            if self.unban_attempts == 1:
                # Inject a concurrent key into parent_op.result_payload before unban completes
                op_now = store.find_by_idempotency_key(
                    "member_bulk_remove:id=op-nopacer-unban"
                )
                assert op_now is not None
                existing = dict(op_now.result_payload or {})
                merged = sorted(
                    {*existing.get("banned_pending_unban", []), "other_concurrent_key"}
                )
                store.update_operation_result(
                    op_now.id, {**existing, "banned_pending_unban": merged}
                )
                raise FloodWaitError(25.0)
            self.unbanned.append(user)

    backend = _NoPacerUnbanFwBackend()
    res, op = await bulk_remove_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-1001,
            items=(BulkMemberRemoveItem(user="@alice"),),
            mode="ban_unban",
            operation_id="op-nopacer-unban",
        ),
        pacer=None,
        rate_gate=gate,
        account_id="acc_np",
    )
    assert op.status is OperationStatus.COMPLETED
    assert res.removed == 1
    assert backend.banned == ["@alice"]
    assert backend.unbanned == ["@alice"]
    assert sleeps == [30.0]

    # Verify merge behavior directly when parent stays PENDING after one item finishes:
    # discarding item 1's key preserves an externally added key in banned_pending_unban.
    class _MergeCheckBackend:
        def __init__(self) -> None:
            self.step = 0

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            return None

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            self.step += 1
            op_now = store.find_by_idempotency_key(
                "member_bulk_remove:id=op-merge-check"
            )
            assert op_now is not None
            if self.step == 1:
                existing = dict(op_now.result_payload or {})
                merged = sorted(
                    {*existing.get("banned_pending_unban", []), "external_key"}
                )
                store.update_operation_result(
                    op_now.id, {**existing, "banned_pending_unban": merged}
                )
            elif self.step == 2:
                # Before item 2 finishes, external_key must STILL be preserved!
                pending = (op_now.result_payload or {}).get("banned_pending_unban") or []
                assert "external_key" in pending
                raise ConnectionError("stop item 2 so parent stays needs_review")

    res_m, op_m = await bulk_remove_members(
        backend=_MergeCheckBackend(),
        store=store,
        queue=queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-1001,
            items=(
                BulkMemberRemoveItem(user="@first"),
                BulkMemberRemoveItem(user="@second"),
            ),
            mode="ban_unban",
            operation_id="op-merge-check",
        ),
        pacer=None,
        rate_gate=gate,
        account_id="acc_merge",
    )
    assert op_m.status is OperationStatus.NEEDS_REVIEW
    assert res_m.removed == 1
    assert res_m.failed == 1
    assert "external_key" in ((op_m.result_payload or {}).get("banned_pending_unban") or [])

"""Regression tests for PR #31 re-review pacing, ops, entities, members & album fixes."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from telethon.tl import functions, types

from telegram_assistant.config import load_config, load_config_from_text
from telegram_assistant.groups.service import (
    GroupCreateNeedsReview,
    GroupCreateRequest,
    create_group,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.members.service import (
    BulkMemberRemoveItem,
    BulkMemberRemoveRequest,
    ProtectedAccountError,
    bulk_remove_members,
    check_protected_member,
    demote_member,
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
from telegram_assistant.persistence.models import OperationStatus
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.entities import resolve_chat_input_entity
from telegram_assistant.telegram_client.errors import (
    AccountFrozenError,
    BudgetExceededError,
)
from telegram_assistant.topics.service import (
    TopicCreateNeedsReview,
    TopicCreateRequest,
    create_topic,
)
from telegram_assistant.worker.queue import FloodWaitError, WorkerQueue

# ---------------------------------------------------------------------------
# Item 1: Pre-creation FLOOD_WAIT deletes op row (429 + Retry-After) &
#         early chat_id persistence before post-create steps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_create_flood_wait_on_creating_rpc_deletes_row_and_returns_429(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.http_max_inline_wait_seconds = 10.0
    cfg.telegram.group_create_min_interval_seconds = 60.0
    db_path = tmp_path / "groups.db"
    store = OperationStore(db_path)
    gate = RateGateStore(db_path)

    class _CreateBackend:
        def __init__(self) -> None:
            self.fail_create: Exception | None = FloodWaitError(20.0)
            self.created_calls = 0

        async def create_supergroup(
            self, *, title: str, about: str | None, enable_topics: bool
        ) -> int:
            self.created_calls += 1
            if self.fail_create is not None:
                raise self.fail_create
            return -100555001

        async def enable_forum(self, *, chat_id: int) -> None:
            return None

        async def set_default_permissions(self, **_kw: Any) -> None:
            return None

        async def set_topics_layout(self, **_kw: Any) -> None:
            return None

        async def create_invite_link(self, *, chat_id: int) -> str:
            return f"https://t.me/+inv{abs(chat_id)}"

        async def add_member(self, **_kw: Any) -> None:
            return None

        async def promote_admin(self, **_kw: Any) -> None:
            return None

        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

    backend = _CreateBackend()
    app = create_app(
        cfg,
        database_path=db_path,
        operation_store=store,
        group_backend_factory=lambda _r: backend,
    )
    app.state.rate_gate_store = gate
    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r1 = await client.post(
            "/telegram/groups",
            headers=headers,
            json={"title": "Client A", "external_ref": 4201, "skip_folder": True},
        )
        assert r1.status_code == 429, r1.text
        assert int(r1.headers["Retry-After"]) >= 25
        # No needs_review / pending row left behind for the uncreated group
        assert store.find_by_idempotency_key("group_create:external_ref=4201") is None

        # Clear cooldown and clear error -> retry with the SAME external_ref succeeds
        with sqlite3.connect(gate._database_path) as conn:
            conn.execute("DELETE FROM rate_gate")
            conn.commit()
        backend.fail_create = None

        r2 = await client.post(
            "/telegram/groups",
            headers=headers,
            json={"title": "Client A", "external_ref": 4201, "skip_folder": True},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["telegram_chat_id"] == -100555001
        op = store.find_by_idempotency_key("group_create:external_ref=4201")
        assert op is not None
        assert op.status is OperationStatus.COMPLETED


@pytest.mark.asyncio
async def test_group_create_persists_chat_id_immediately_and_preserves_on_needs_review(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "g.db")
    seen_pending_payload: dict[str, Any] | None = None

    class _PostCreateFailBackend:
        async def create_supergroup(
            self, *, title: str, about: str | None, enable_topics: bool
        ) -> int:
            return -100777888

        async def enable_forum(self, *, chat_id: int) -> None:
            nonlocal seen_pending_payload
            op_now = store.find_by_idempotency_key("group_create:external_ref=4202")
            assert op_now is not None
            assert op_now.status is OperationStatus.PENDING
            seen_pending_payload = op_now.result_payload
            raise FloodWaitError(20.0)

        async def set_default_permissions(self, **_kw: Any) -> None:
            return None

        async def set_topics_layout(self, **_kw: Any) -> None:
            return None

        async def create_invite_link(self, *, chat_id: int) -> str:
            return "https://t.me/+x"

        async def add_member(self, **_kw: Any) -> None:
            return None

        async def promote_admin(self, **_kw: Any) -> None:
            return None

        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

    with pytest.raises(GroupCreateNeedsReview):
        await create_group(
            backend=_PostCreateFailBackend(),  # type: ignore[arg-type]
            folder_backend=None,
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(
                title="Partial Group",
                external_ref=4202,
                enable_topics=True,
                skip_folder=True,
            ),
        )

    assert seen_pending_payload == {"telegram_chat_id": -100777888, "partial": True}
    op = store.find_by_idempotency_key("group_create:external_ref=4202")
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW
    assert op.result_payload == {"telegram_chat_id": -100777888, "partial": True}
    assert "-100777888" in (op.error or "")


@pytest.mark.asyncio
async def test_topic_create_flood_wait_pre_vs_post_creation(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "topics.db"
    store = OperationStore(db_path)

    class _TopicBackend:
        def __init__(self) -> None:
            self.fail_create: Exception | None = FloodWaitError(20.0)
            self.fail_first_msg: Exception | None = None

        async def create_topic(self, *, chat_id: int, name: str) -> int:
            if self.fail_create is not None:
                raise self.fail_create
            return 303

        async def send_message(
            self, *, chat_id: int, text: str, topic_id: int | None = None
        ) -> int:
            if self.fail_first_msg is not None:
                raise self.fail_first_msg
            return 909

    backend = _TopicBackend()
    app = create_app(
        cfg,
        database_path=db_path,
        operation_store=store,
        topic_backend_factory=lambda _r: backend,
    )
    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1) FloodWaitError on create_topic itself -> 429 + Retry-After, op deleted
        r1 = await client.post(
            "/telegram/topics",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "topic_name": "T1",
                "external_ref": "topic-fw-1",
            },
        )
        assert r1.status_code == 429, r1.text
        assert r1.headers["Retry-After"] == "20"
        assert store.find_by_idempotency_key("topic_create:external_ref=topic-fw-1") is None

        # 2) Retrying the same external_ref after flood wait clears succeeds!
        backend.fail_create = None
        r2 = await client.post(
            "/telegram/topics",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "topic_name": "T1",
                "external_ref": "topic-fw-1",
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["telegram_topic_id"] == 303

    # 3) FloodWaitError on post-create send_message -> needs_review with topic_id saved
    backend.fail_first_msg = FloodWaitError(15.0)
    with pytest.raises(TopicCreateNeedsReview):
        await create_topic(
            backend=backend,  # type: ignore[arg-type]
            store=store,
            request=TopicCreateRequest(
                telegram_chat_id=-1001,
                topic_name="T2",
                external_ref="topic-fw-2",
            ),
        )
    op = store.find_by_idempotency_key("topic_create:external_ref=topic-fw-2")
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW
    assert op.result_payload == {
        "telegram_chat_id": -1001,
        "telegram_topic_id": 303,
        "partial": True,
    }


@pytest.mark.asyncio
async def test_send_message_flood_wait_on_send_rpc_deletes_row_and_returns_429(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "msgs.db"
    store = OperationStore(db_path)

    class _MsgBackend:
        def __init__(self) -> None:
            self.fail_exc: Exception | None = FloodWaitError(20.0)

        async def send_message(self, **_kw: Any) -> int:
            if self.fail_exc is not None:
                raise self.fail_exc
            return 505

    backend = _MsgBackend()
    app = create_app(
        cfg,
        database_path=db_path,
        operation_store=store,
        message_backend_factory=lambda _r: backend,
    )
    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r1 = await client.post(
            "/telegram/messages",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "text": "hello",
                "operation_id": "msg-fw-retry",
            },
        )
        assert r1.status_code == 429, r1.text
        assert r1.headers["Retry-After"] == "20"
        assert (
            store.find_by_idempotency_key(
                "message_send:chat=-1001:topic=-:id=msg-fw-retry"
            )
            is None
        )

        # Retrying with the same operation_id succeeds cleanly
        backend.fail_exc = None
        r2 = await client.post(
            "/telegram/messages",
            headers=headers,
            json={
                "telegram_chat_id": -1001,
                "text": "hello",
                "operation_id": "msg-fw-retry",
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["telegram_message_id"] == 505


# ---------------------------------------------------------------------------
# Item 2: Pacer caps FLOOD_WAIT sleep by max_inline_wait_seconds + docs note
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pacer_caps_single_and_cumulative_flood_wait_sleep_by_max_inline_wait(
    tmp_path: Path,
) -> None:
    gate = RateGateStore(tmp_path / "gate.db")
    now = 1000.0
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=0.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        max_flood_wait_retries=3,
        max_inline_wait_seconds=10.0,
        sleep=_fake_sleep,
        clock=lambda: now,
    )

    # Single FLOOD_WAIT of 50s -> pause 55s > 10s inline cap: raises immediately with 0 sleep
    async def _fw50() -> str:
        raise FloodWaitError(50.0)

    with pytest.raises(PacedFloodWaitError) as exc1:
        await pacer.run("group_create:acc1", _fw50)
    assert exc1.value.attempts == 1
    assert exc1.value.retry_after_seconds == pytest.approx(55.0)
    assert sleeps == []
    # Shared gate still records the backoff for other processes
    assert gate.peek("group_create:acc1") == pytest.approx(1055.0)

    # Cumulative short FLOOD_WAITs (3s + 5s margin = 8s each): sleeps once (8s),
    # then rejects on 2nd FLOOD_WAIT because 8 + 8 = 16s > 10s inline cap.
    attempts_seen = 0

    async def _fw3_twice() -> str:
        nonlocal attempts_seen
        attempts_seen += 1
        raise FloodWaitError(3.0)

    with pytest.raises(PacedFloodWaitError) as exc2:
        await pacer.run("group_create:acc2", _fw3_twice)
    assert attempts_seen == 2
    assert exc2.value.attempts == 2
    assert sleeps == [8.0]
    assert sum(sleeps) <= 10.0

    # Without max_inline_wait_seconds, a 20s FLOOD_WAIT (pause 25s <= 60s) still sleeps & retries
    cli_sleeps: list[float] = []
    cli_now = 2000.0

    async def _cli_sleep(sec: float) -> None:
        nonlocal cli_now
        cli_sleeps.append(sec)
        cli_now += sec

    cli_pacer = Pacer(
        gate,
        min_interval_seconds=0.0,
        flood_wait_safety_margin_seconds=5.0,
        max_flood_wait_seconds=60.0,
        max_flood_wait_retries=3,
        max_inline_wait_seconds=None,
        sleep=_cli_sleep,
        clock=lambda: cli_now,
    )
    calls = 0

    async def _fw20_once() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise FloodWaitError(20.0)
        return "ok"

    assert await cli_pacer.run("group_create:acc3", _fw20_once) == "ok"
    assert cli_sleeps == [25.0]


def test_safe_config_templates_valid_and_document_step_delay_multiplication() -> None:
    root = Path(__file__).resolve().parent.parent
    for rel in (
        "docs/config.safe-2account.example.yml",
        "docs/config.safe-multiaccount.example.yml",
    ):
        path = root / rel
        cfg = load_config(path)
        assert cfg.telegram.group_create_step_delay_seconds == 1.0
        text = path.read_text(encoding="utf-8")
        assert "90s" in text
        assert "group_create_step_delay_seconds" in text
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "group_create_step_delay_seconds" in readme
    assert "90" in readme


@pytest.mark.asyncio
async def test_http_pin_pacer_enforces_http_max_inline_wait_seconds(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.http_max_inline_wait_seconds = 10.0
    db_path = tmp_path / "pin_http.db"

    class _FloodPinBackend:
        def __init__(self) -> None:
            self.calls = 0

        async def pin_message(self, **_kw: Any) -> None:
            self.calls += 1
            raise FloodWaitError(25.0)

    backend = _FloodPinBackend()
    app = create_app(cfg, database_path=db_path)
    app.state.pin_backend_factory = lambda _r: backend
    headers = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/telegram/messages/pin",
            headers=headers,
            json={"telegram_chat_id": -1001, "message_id": 42},
        )
        assert resp.status_code == 429, resp.text
        # 25s + 5s margin = 30s > 10s inline cap -> rejected after 1 attempt without sleeping
        assert backend.calls == 1
        assert int(resp.headers["Retry-After"]) >= 30


# ---------------------------------------------------------------------------
# Item 3: Bare positive ID resolution does not blindly misclassify as PeerChat
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_chat_input_entity_prefers_dialogs_over_local_peer_chat() -> None:
    supergroup_id = 2345678901
    channel_entity = SimpleNamespace(id=supergroup_id, title="Uncached Supergroup")
    expected_channel_peer = types.InputPeerChannel(
        channel_id=supergroup_id, access_hash=987654321
    )

    class _RealisticTelethonClient:
        """Simulates real Telethon: PeerChat(x) succeeds locally without network."""

        def __init__(self) -> None:
            self.full_chat_calls: list[int] = []

        async def get_input_entity(self, ref: Any) -> Any:
            if ref is channel_entity:
                return expected_channel_peer
            if isinstance(ref, types.PeerChat):
                return types.InputPeerChat(chat_id=ref.chat_id)
            raise ValueError(f"Could not find the input entity for {ref!r}")

        async def iter_dialogs(self):
            yield SimpleNamespace(entity=channel_entity)

        async def __call__(self, req: Any) -> Any:
            if isinstance(req, functions.messages.GetFullChatRequest):
                self.full_chat_calls.append(req.chat_id)
            raise ValueError("unexpected RPC")

    client = _RealisticTelethonClient()
    peer = await resolve_chat_input_entity(client, supergroup_id)
    assert peer == expected_channel_peer
    assert client.full_chat_calls == []


@pytest.mark.asyncio
async def test_resolve_chat_input_entity_rejects_unknown_bare_id_and_verifies_basic_group() -> None:
    class _CallableTelethonClient:
        def __init__(self, valid_basic_chats: set[int]) -> None:
            self._valid_basic_chats = valid_basic_chats
            self.full_chat_calls: list[int] = []

        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, types.PeerChat):
                return types.InputPeerChat(chat_id=ref.chat_id)
            raise ValueError(f"Could not find the input entity for {ref!r}")

        async def iter_dialogs(self):
            if False:  # empty async generator
                yield None

        async def __call__(self, req: Any) -> Any:
            if isinstance(req, functions.messages.GetFullChatRequest):
                self.full_chat_calls.append(req.chat_id)
                if req.chat_id in self._valid_basic_chats:
                    return SimpleNamespace(full_chat=SimpleNamespace(id=req.chat_id))
                chat_err = type("ChatIdInvalidError", (Exception,), {})
                raise chat_err("CHAT_ID_INVALID")
            raise AssertionError(f"unexpected request: {req!r}")

    # Unknown bare ID (e.g. deleted supergroup) MUST raise ValueError, not return InputPeerChat
    unknown_client = _CallableTelethonClient(valid_basic_chats=set())
    with pytest.raises(ValueError, match="Could not find the input entity"):
        await resolve_chat_input_entity(unknown_client, 999888777)
    assert unknown_client.full_chat_calls == [999888777]

    # Real basic group verified via GetFullChatRequest returns InputPeerChat
    basic_client = _CallableTelethonClient(valid_basic_chats={4242})
    peer = await resolve_chat_input_entity(basic_client, 4242)
    assert isinstance(peer, types.InputPeerChat)
    assert peer.chat_id == 4242
    assert basic_client.full_chat_calls == [4242]


@pytest.mark.asyncio
async def test_resolve_chat_input_entity_skips_dialogs_with_none_entity_id() -> None:
    target_id = 3456789012
    good_entity = SimpleNamespace(id=target_id, title="Target Supergroup")
    expected_peer = types.InputPeerChannel(channel_id=target_id, access_hash=55)

    class _NoneIdDialogClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if ref is good_entity:
                return expected_peer
            raise ValueError(f"Could not find the input entity for {ref!r}")

        async def iter_dialogs(self):
            yield SimpleNamespace(entity=SimpleNamespace(id=None, title="Broken"))
            yield SimpleNamespace(entity=good_entity)

    assert await resolve_chat_input_entity(_NoneIdDialogClient(), target_id) == expected_peer


# ---------------------------------------------------------------------------
# Item 5: Protected-member check fails closed on resolve errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_protected_member_fails_closed_on_network_error_and_does_not_cache_none() -> None:
    class _FlakyResolveClient:
        def __init__(self) -> None:
            self.fail_protected = True
            self.fail_target = False
            self.calls: list[Any] = []
            self.restrict_calls = 0

        async def get_entity(self, ref: Any) -> Any:
            self.calls.append(ref)
            if ref == "@planfix_bot":
                if self.fail_protected:
                    raise ConnectionError("network link dropped")
                return SimpleNamespace(id=777001)
            if ref == "+79990001122":
                if self.fail_target:
                    raise TimeoutError("timed out")
                return SimpleNamespace(id=777001)
            if ref == "@normal_user":
                return SimpleNamespace(id=888002)
            raise ValueError(f"unknown {ref}")

        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=1, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            self.restrict_calls += 1
            return SimpleNamespace()

    client = _FlakyResolveClient()
    backend = TelethonMemberBackend(client)
    protected = {"@planfix_bot"}

    # Network drop resolving @planfix_bot MUST fail-closed on numeric ID target without force
    for coro in (
        restrict_member(
            backend=backend, chat_id=-1001, user="777001", protected_users=protected
        ),
        demote_member(
            backend=backend, chat_id=-1001, user="777001", protected_users=protected
        ),
        set_member_rank(
            backend=backend,
            chat_id=-1001,
            user="777001",
            rank="guest",
            protected_users=protected,
        ),
    ):
        with pytest.raises(ProtectedAccountError, match="planfix_bot"):
            await coro
    assert client.restrict_calls == 0

    # dry_run surfaces warning instead of allowing silently
    dry = await restrict_member(
        backend=backend,
        chat_id=-1001,
        user="777001",
        protected_users=protected,
        dry_run=True,
    )
    assert dry.details.get("warnings")
    assert "@planfix_bot" in dry.details["warnings"][0]

    # force=True bypasses the check cleanly
    res_forced = await restrict_member(
        backend=backend,
        chat_id=-1001,
        user="777001",
        protected_users=protected,
        force=True,
    )
    assert res_forced.action == "restricted"
    assert client.restrict_calls == 1

    # Transient failure was NOT cached as None: once network recovers, lookup succeeds!
    client.fail_protected = False
    assert await backend.resolve_user_id("@planfix_bot") == 777001

    # Verified non-matching user passes cleanly without false positives
    res_normal = await restrict_member(
        backend=backend,
        chat_id=-1001,
        user="@normal_user",
        protected_users=protected,
    )
    assert res_normal.action == "restricted"

    # Target resolution error also fails closed
    client.fail_target = True
    with pytest.raises(ProtectedAccountError, match="failed to resolve target"):
        await check_protected_member(
            "+79990001122",
            protected,
            force=False,
            action="restrict",
            backend=backend,
        )


@pytest.mark.asyncio
async def test_protected_member_fails_closed_on_none_and_propagates_flood_and_safety() -> None:
    class _NoneBackend:
        async def resolve_user_id(self, user: str) -> int | None:
            return None

    with pytest.raises(ProtectedAccountError, match="@planfix_bot"):
        await check_protected_member(
            "777001",
            {"@planfix_bot"},
            force=False,
            action="restrict",
            backend=_NoneBackend(),
        )

    class _FloodBackend:
        async def resolve_user_id(self, user: str) -> int | None:
            raise FloodWaitError(12.0)

    with pytest.raises(FloodWaitError):
        await check_protected_member(
            "777001",
            {"@planfix_bot"},
            force=False,
            action="restrict",
            backend=_FloodBackend(),
        )

    class _SafetyBackend:
        async def resolve_user_id(self, user: str) -> int | None:
            raise AccountFrozenError("frozen", account_id="acc1")

    with pytest.raises(AccountFrozenError):
        await check_protected_member(
            "777001",
            {"@planfix_bot"},
            force=False,
            action="restrict",
            backend=_SafetyBackend(),
        )


# ---------------------------------------------------------------------------
# Item 7: Pacer consume_budget=False & bulk_remove ban_unban never strands user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pacer_consume_budget_false_and_bulk_remove_ban_unban(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "bulk_remove.db"
    gate = RateGateStore(db_path)
    store = OperationStore(db_path)
    queue = WorkerQueue(store)
    now = 5000.0
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        nonlocal now
        sleeps.append(sec)
        now += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=2.0,
        daily_limit=3,
        sleep=_fake_sleep,
        clock=lambda: now,
    )

    # Exhaust member_mod:acc1 daily budget (limit=3) with 3 prior moderation ops
    for _ in range(3):
        await pacer.run("member_mod:acc1", lambda: _noop())
    with pytest.raises(BudgetExceededError):
        await pacer.run("member_mod:acc1", lambda: _noop())

    # Direct consume_budget=False still paces slots & succeeds without burning budget
    before_count = _budget_count(gate, "member_mod:acc1")
    assert before_count == 3
    sleeps.clear()
    await pacer.run("member_mod:acc1", lambda: _noop(), consume_budget=False)
    assert sleeps == [2.0]
    assert _budget_count(gate, "member_mod:acc1") == 3

    # Bulk remove in ban_unban mode for 3 users must ban AND unban every user
    # even though member_mod:acc1 daily budget is already exhausted!
    banned: list[str] = []
    unbanned: list[str] = []

    class _RemoveBackend:
        async def ban_member(self, *, chat_id: int, user: str) -> None:
            banned.append(user)

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            unbanned.append(user)

    result, op = await bulk_remove_members(
        backend=_RemoveBackend(),
        store=store,
        queue=queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-1001,
            items=(
                BulkMemberRemoveItem(user="@u1"),
                BulkMemberRemoveItem(user="@u2"),
                BulkMemberRemoveItem(user="@u3"),
            ),
            mode="ban_unban",
        ),
        pacer=pacer,
        account_id="acc1",
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.removed == 3
    assert result.failed == 0
    assert banned == ["@u1", "@u2", "@u3"]
    assert unbanned == ["@u1", "@u2", "@u3"]
    assert _budget_count(gate, "member_remove:acc1") == 3
    assert _budget_count(gate, "member_mod:acc1") == 3


async def _noop() -> None:
    return None


def _budget_count(gate: RateGateStore, scope: str) -> int:
    with sqlite3.connect(gate._database_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM operation_budgets WHERE scope = ?", (scope,)
        ).fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------------------
# Item 15: Album > 10 files with spoiler / invert_media chunked by 10
# ---------------------------------------------------------------------------


def _make_album_fake_client(
    *, fail_on_multi_call: int | None = None
) -> tuple[Any, list[Any]]:
    requests: list[Any] = []
    next_msg_id = 100
    multi_call_count = 0

    class _AlbumClient:
        parse_mode = None

        async def get_input_entity(self, peer: Any) -> Any:
            return types.InputPeerChannel(channel_id=abs(int(peer)), access_hash=1)

        async def upload_file(self, path: Any, **kwargs: Any) -> Any:
            return types.InputFile(
                id=1, parts=1, name=Path(str(path)).name, md5_checksum=""
            )

        async def __call__(self, req: Any) -> Any:
            nonlocal next_msg_id, multi_call_count
            requests.append(req)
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
                multi_call_count += 1
                if fail_on_multi_call is not None and multi_call_count == fail_on_multi_call:
                    fw_cls = type("FloodWaitError", (Exception,), {"seconds": 20})
                    raise fw_cls("FLOOD_WAIT_20")
                updates = []
                for item in req.multi_media:
                    next_msg_id += 1
                    updates.append(
                        types.UpdateMessageID(id=next_msg_id, random_id=item.random_id)
                    )
                return types.Updates(
                    updates=updates, users=[], chats=[], date=1700000000, seq=0
                )
            if isinstance(req, functions.messages.SendMediaRequest):
                next_msg_id += 1
                return types.UpdateShortSentMessage(
                    id=next_msg_id, pts=1, pts_count=1, date=1700000000, out=True
                )
            raise AssertionError(f"unexpected request: {type(req).__name__}")

    return _AlbumClient(), requests


@pytest.mark.asyncio
async def test_send_media_with_tl_chunks_12_file_album_by_10(tmp_path: Path) -> None:
    files = []
    for i in range(12):
        p = tmp_path / f"img_{i:02d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0fakejpg")
        files.append(str(p))

    client, requests = _make_album_fake_client()
    backend = TelethonMessageBackend(client)

    ids = await backend.send_message(
        chat_id=-1001,
        text="Album caption",
        files=tuple(files),
        spoiler=True,
        invert_media=True,
    )

    assert isinstance(ids, list)
    assert len(ids) == 12
    assert ids == list(range(101, 113))

    multi_reqs = [
        r for r in requests if isinstance(r, functions.messages.SendMultiMediaRequest)
    ]
    assert len(multi_reqs) == 2
    assert len(multi_reqs[0].multi_media) == 10
    assert len(multi_reqs[1].multi_media) == 2
    # Caption only on first item of first chunk
    assert multi_reqs[0].multi_media[0].message == "Album caption"
    assert all(m.message == "" for m in multi_reqs[0].multi_media[1:])
    assert all(m.message == "" for m in multi_reqs[1].multi_media)
    # Spoiler and invert_media preserved on every chunk
    assert all(m.media.spoiler is True for r in multi_reqs for m in r.multi_media)
    assert all(r.invert_media is True for r in multi_reqs)


@pytest.mark.asyncio
async def test_send_media_with_tl_handles_trailing_single_item_chunk_on_11_files(
    tmp_path: Path,
) -> None:
    files = []
    for i in range(11):
        p = tmp_path / f"img_{i:02d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0fakejpg")
        files.append(str(p))

    client, requests = _make_album_fake_client()
    backend = TelethonMessageBackend(client)

    ids = await backend.send_message(
        chat_id=-1001,
        text="Eleven photos",
        files=tuple(files),
        spoiler=True,
    )

    assert ids == list(range(101, 112))
    multi_reqs = [
        r for r in requests if isinstance(r, functions.messages.SendMultiMediaRequest)
    ]
    single_reqs = [
        r for r in requests if isinstance(r, functions.messages.SendMediaRequest)
    ]
    assert len(multi_reqs) == 1
    assert len(multi_reqs[0].multi_media) == 10
    assert multi_reqs[0].multi_media[0].message == "Eleven photos"
    assert len(single_reqs) == 1
    assert single_reqs[0].message == ""
    assert single_reqs[0].media.spoiler is True


@pytest.mark.asyncio
async def test_send_media_with_tl_partial_album_flood_wait_marks_needs_review(
    tmp_path: Path,
) -> None:
    files = []
    for i in range(12):
        p = tmp_path / f"img_{i:02d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0fakejpg")
        files.append(str(p))

    client, _requests = _make_album_fake_client(fail_on_multi_call=2)
    backend = TelethonMessageBackend(client)
    store = OperationStore(tmp_path / "partial.db")

    with pytest.raises(MessageSendNeedsReview):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="Partial album",
                files=tuple(files),
                spoiler=True,
                operation_id="op-partial-album",
            ),
        )

    op = store.find_by_idempotency_key(
        "message_send:chat=-1001:topic=-:id=op-partial-album"
    )
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW
    assert op.result_payload == {
        "telegram_chat_id": -1001,
        "telegram_message_ids": list(range(101, 111)),
        "partial": True,
    }

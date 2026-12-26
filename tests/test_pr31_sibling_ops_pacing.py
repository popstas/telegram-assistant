"""Regression tests for PR #31 sibling-audit ops, pacing, entities, members & album fixes."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from telethon.tl import functions, types

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.telethon_backend import (
    TelethonResolverBackend,
    _to_resolved,
)
from telegram_assistant.folders.service import (
    FolderChat,
    FolderSnapshot,
    add_chat_to_folder,
    remove_chat_from_folder,
)
from telegram_assistant.folders.telethon_backend import TelethonFolderBackend
from telegram_assistant.groups.service import (
    BackfillReserveAdminsRequest,
    BackfillReserveBotsRequest,
    GroupCreateRequest,
    GroupRenameRequest,
    LayoutSetRequest,
    backfill_reserve_admins,
    backfill_reserve_bots,
    create_group,
    rename_group,
    set_topics_layout,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.members.service import (
    BulkMemberAddRequest,
    BulkMemberItem,
    ProtectedAccountError,
    bulk_add_members,
    promote_member,
)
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
from telegram_assistant.telegram_client.errors import AccountSafetyError
from telegram_assistant.topics.service import (
    TopicCloseRequest,
    TopicOpenRequest,
    TopicRenameRequest,
    close_topic,
    open_topic,
    rename_topic,
)
from telegram_assistant.worker.queue import BulkItemSpec, FloodWaitError, WorkerQueue


def _auth_headers(cfg: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.http.bearer_token}"}


# ---------------------------------------------------------------------------
# 1. OperationStore + FloodWaitError on single-RPC ops & create_group replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_rpc_topic_and_group_ops_delete_row_and_return_429_on_flood_wait(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "ops.db")

    class _TopicBackend:
        def __init__(self) -> None:
            self.fail = True
            self.calls: list[str] = []

        async def close_topic(self, *, chat_id: int, topic_id: int) -> None:
            self.calls.append("close")
            if self.fail:
                raise FloodWaitError(17.0)

        async def open_topic(self, *, chat_id: int, topic_id: int) -> None:
            self.calls.append("open")
            if self.fail:
                raise FloodWaitError(18.0)

        async def rename_topic(self, *, chat_id: int, topic_id: int, title: str) -> None:
            self.calls.append("rename")
            if self.fail:
                raise FloodWaitError(19.0)

    class _GroupBackend:
        def __init__(self) -> None:
            self.fail = True
            self.calls: list[str] = []

        async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
            self.calls.append("layout")
            if self.fail:
                raise FloodWaitError(14.0)

        async def set_title(self, *, chat_id: int, title: str) -> None:
            self.calls.append("rename")
            if self.fail:
                raise FloodWaitError(15.0)

    t_backend = _TopicBackend()
    g_backend = _GroupBackend()

    # Domain level: FloodWaitError propagates directly and deletes pending row
    with pytest.raises(FloodWaitError):
        await close_topic(
            backend=t_backend,  # type: ignore[arg-type]
            store=store,
            request=TopicCloseRequest(telegram_chat_id=-100, telegram_topic_id=7),
        )
    with pytest.raises(FloodWaitError):
        await open_topic(
            backend=t_backend,  # type: ignore[arg-type]
            store=store,
            request=TopicOpenRequest(telegram_chat_id=-100, telegram_topic_id=7),
        )
    with pytest.raises(FloodWaitError):
        await rename_topic(
            backend=t_backend,  # type: ignore[arg-type]
            store=store,
            request=TopicRenameRequest(
                telegram_chat_id=-100, telegram_topic_id=7, new_title="NewTopic"
            ),
        )
    with pytest.raises(FloodWaitError):
        await set_topics_layout(
            backend=g_backend,  # type: ignore[arg-type]
            store=store,
            request=LayoutSetRequest(telegram_chat_id=-100, layout="tabs"),
        )
    with pytest.raises(FloodWaitError):
        await rename_group(
            backend=g_backend,  # type: ignore[arg-type]
            store=store,
            request=GroupRenameRequest(telegram_chat_id=-100, new_title="NewGroup"),
        )

    # None of the deterministic keys or audit rows should remain wedged
    with sqlite3.connect(tmp_path / "ops.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0

    # HTTP level: all 5 endpoints return 429 + Retry-After, then succeed on retry
    app = create_app(
        cfg,
        database_path=tmp_path / "http_ops.db",
        operation_store=store,
        topic_backend_factory=lambda _r: t_backend,
        group_backend_factory=lambda _r: g_backend,
    )
    hdr = _auth_headers(cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path, body, expected_ra in [
            ("/telegram/topics/7/close", {"telegram_chat_id": -100}, 17),
            ("/telegram/topics/7/open", {"telegram_chat_id": -100}, 18),
            ("/telegram/topics/7/rename", {"telegram_chat_id": -100, "new_title": "NewTopic"}, 19),
            ("/telegram/groups/layout", {"chat_id": -100, "layout": "tabs"}, 14),
            ("/telegram/groups/rename", {"chat_id": -100, "new_title": "NewGroup"}, 15),
        ]:
            resp = await client.post(path, headers=hdr, json=body)
            assert resp.status_code == 429, (path, resp.text)
            assert int(resp.headers["Retry-After"]) >= expected_ra

        with sqlite3.connect(tmp_path / "ops.db") as conn:
            assert conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0

        t_backend.fail = False
        g_backend.fail = False
        for path, body in [
            ("/telegram/topics/7/close", {"telegram_chat_id": -100}),
            ("/telegram/topics/7/open", {"telegram_chat_id": -100}),
            ("/telegram/topics/7/rename", {"telegram_chat_id": -100, "new_title": "NewTopic"}),
            ("/telegram/groups/layout", {"chat_id": -100, "layout": "tabs"}),
            ("/telegram/groups/rename", {"chat_id": -100, "new_title": "NewGroup"}),
        ]:
            resp = await client.post(path, headers=hdr, json=body)
            assert resp.status_code == 200, (path, resp.text)


@pytest.mark.asyncio
async def test_create_group_replay_chat_exists_flood_wait_returns_429(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "replay.db")

    class _ReplayGroupBackend:
        def __init__(self) -> None:
            self.fail_exists = False
            self.created = 0

        async def create_supergroup(
            self, *, title: str, about: str | None, enable_topics: bool
        ) -> int:
            self.created += 1
            return -100888001

        async def set_default_permissions(self, **_kw: Any) -> None:
            return None

        async def set_topics_layout(self, **_kw: Any) -> None:
            return None

        async def create_invite_link(self, *, chat_id: int) -> str:
            return "https://t.me/+inv"

        async def add_member(self, **_kw: Any) -> None:
            return None

        async def promote_admin(self, **_kw: Any) -> None:
            return None

        async def chat_exists(self, *, chat_id: int) -> bool:
            if self.fail_exists:
                raise FloodWaitError(22.0)
            return True

    backend = _ReplayGroupBackend()
    app = create_app(
        cfg,
        database_path=tmp_path / "replay.db",
        operation_store=store,
        group_backend_factory=lambda _r: backend,
    )
    hdr = _auth_headers(cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r1 = await client.post(
            "/telegram/groups",
            headers=hdr,
            json={"title": "ReplayCo", "external_ref": 7001, "skip_folder": True},
        )
        assert r1.status_code == 200, r1.text

        backend.fail_exists = True
        r2 = await client.post(
            "/telegram/groups",
            headers=hdr,
            json={"title": "ReplayCo", "external_ref": 7001, "skip_folder": True},
        )
        assert r2.status_code == 429, r2.text
        assert int(r2.headers["Retry-After"]) >= 22
        assert backend.created == 1
        op = store.find_by_idempotency_key("group_create:external_ref=7001")
        assert op is not None and op.status is OperationStatus.COMPLETED


# ---------------------------------------------------------------------------
# 2. WorkerQueue inline wait cap & uncapped sleep_step fixes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_queue_never_sleeps_on_paced_flood_wait_or_past_max_inline_wait(
    tmp_path: Path,
) -> None:
    store = OperationStore(tmp_path / "q.db")
    sleeps: list[float] = []

    async def _rec_sleep(sec: float) -> None:
        sleeps.append(sec)

    q = WorkerQueue(
        store,
        flood_wait_safety_margin_seconds=5.0,
        max_inline_wait_seconds=10.0,
        sleep=_rec_sleep,
    )

    op1 = store.begin_operation(
        operation_type="bulk_test", idempotency_key="k1", request_payload={}
    ).operation

    async def _paced_handler(_spec: BulkItemSpec) -> dict[str, Any]:
        raise PacedFloodWaitError(3.0, retry_after_seconds=3.0)

    with pytest.raises(PacedFloodWaitError):
        await q.run_bulk(op1.id, [BulkItemSpec("item1", {})], _paced_handler)
    assert sleeps == []

    op2 = store.begin_operation(
        operation_type="bulk_test", idempotency_key="k2", request_payload={}
    ).operation

    async def _long_fw_handler(_spec: BulkItemSpec) -> dict[str, Any]:
        raise FloodWaitError(12.0)  # pause = 12 + 5 = 17 > 10

    with pytest.raises(FloodWaitError):
        await q.run_bulk(op2.id, [BulkItemSpec("item2", {})], _long_fw_handler)
    assert sleeps == []

    # Short FloodWaitError (pause = 2 + 5 = 7 <= 10) still retries inline
    op3 = store.begin_operation(
        operation_type="bulk_test", idempotency_key="k3", request_payload={}
    ).operation
    attempts = 0

    async def _short_fw_handler(_spec: BulkItemSpec) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FloodWaitError(2.0)
        return {"ok": True}

    recs = await q.run_bulk(op3.id, [BulkItemSpec("item3", {})], _short_fw_handler)
    assert len(recs) == 1 and recs[0].status is OperationStatus.COMPLETED
    assert sleeps == [7.0]


@pytest.mark.asyncio
async def test_http_bulk_endpoints_fast_fail_429_without_inline_sleep(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["http_max_inline_wait_seconds"] = 10.0
    raw["telegram"]["invite_min_interval_seconds"] = 30.0
    raw["telegram"]["group_create_min_interval_seconds"] = 60.0
    raw["telegram"]["reserve_admins"] = ["@res_adm"]
    raw["telegram"]["reserve_members"] = ["@res_bot"]
    cfg = load_config_from_text(yaml.safe_dump(raw))

    store = OperationStore(tmp_path / "bulk_http.db")
    gate = RateGateStore(tmp_path / "bulk_http.db")

    class _TopicBulkBackend:
        async def create_topic(self, *, chat_id: int, name: str) -> int:
            raise FloodWaitError(25.0)

    class _MemberBulkBackend:
        def __init__(self) -> None:
            self.added: list[str] = []
            self.banned: list[str] = []

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.added.append(user)

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            self.banned.append(user)

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            return None

    class _GroupBackfillBackend:
        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

        async def get_participant(self, *, chat_id: int, user: str) -> Any:
            return None

        async def add_member(self, *, chat_id: int, user: str) -> None:
            return None

        async def promote_admin(self, **_kw: Any) -> None:
            return None

    m_backend = _MemberBulkBackend()
    g_backend = _GroupBackfillBackend()
    app = create_app(
        cfg,
        database_path=tmp_path / "bulk_http.db",
        operation_store=store,
        topic_backend_factory=lambda _r: _TopicBulkBackend(),
        member_backend_factory=lambda _r: m_backend,
        member_remove_backend_factory=lambda _r: m_backend,
        group_backend_factory=lambda _r: g_backend,
        member_list_backend_factory=lambda _r: g_backend,
    )
    app.state.rate_gate_store = gate
    hdr = _auth_headers(cfg)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1) topics/bulk-create fast-fails 429 on FloodWaitError > http_max_inline_wait_seconds
        r_topic = await client.post(
            "/telegram/topics/bulk-create",
            headers=hdr,
            json={"telegram_chat_id": -1001, "items": [{"topic_name": "T1"}]},
        )
        assert r_topic.status_code == 429, r_topic.text
        assert int(r_topic.headers["Retry-After"]) >= 25

        # 2) members/bulk-add with 2 items & invite_min_interval_seconds=30 > 10:
        #    item 1 succeeds, item 2 hits PacedFloodWaitError -> 429 (no 30s sleep_step!)
        r_add = await client.post(
            "/telegram/groups/-1001/members/bulk-add",
            headers=hdr,
            json={
                "items": [{"user": "@u1"}, {"user": "@u2"}],
                "operation_id": "op-bulk-add-fast429",
            },
        )
        assert r_add.status_code == 429, r_add.text
        assert int(r_add.headers["Retry-After"]) >= 29
        assert m_backend.added == ["@u1"]

        # 3) members/bulk-remove with 2 items & invite_min_interval_seconds=30 > 10 -> 429
        r_rem = await client.post(
            "/telegram/groups/-1001/members/bulk-remove",
            headers=hdr,
            json={
                "items": [{"user": "@u1"}, {"user": "@u2"}],
                "mode": "ban",
                "operation_id": "op-bulk-rem-fast429",
            },
        )
        assert r_rem.status_code == 429, r_rem.text
        assert int(r_rem.headers["Retry-After"]) >= 29
        assert m_backend.banned == ["@u1"]

        # 4) backfill-admins & backfill-bots reject caller delays > http_max_inline_wait_seconds
        r_ba = await client.post(
            "/telegram/groups/backfill-admins",
            headers=hdr,
            json={"chat_ids": [-1001, -1002], "group_delay_seconds": 45.0},
        )
        assert r_ba.status_code == 400, r_ba.text

        r_bb = await client.post(
            "/telegram/groups/backfill-bots",
            headers=hdr,
            json={"chat_ids": [-1001, -1002], "step_delay_seconds": 45.0},
        )
        assert r_bb.status_code == 400, r_bb.text


@pytest.mark.asyncio
async def test_backfill_with_http_pacer_does_not_stack_uncapped_group_delay_sleep(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.group_create_min_interval_seconds = 60.0
    cfg.telegram.reserve_admins = ["@res_adm"]
    cfg.telegram.reserve_members = ["@res_bot"]
    gate = RateGateStore(tmp_path / "bf_sleep.db")

    now_val = 1000.0

    def _clock() -> float:
        return now_val

    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        nonlocal now_val
        sleeps.append(sec)
        now_val += sec

    pacer = Pacer(
        gate,
        min_interval_seconds=2.0,
        max_inline_wait_seconds=10.0,
        sleep=_fake_sleep,
        clock=_clock,
    )

    class _BFBackend:
        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

        async def get_participant(self, *, chat_id: int, user: str) -> Any:
            return None

        async def add_member(self, *, chat_id: int, user: str) -> None:
            return None

        async def promote_admin(self, **_kw: Any) -> None:
            return None

    await backfill_reserve_admins(
        backend=_BFBackend(),  # type: ignore[arg-type]
        config=cfg.telegram,
        request=BackfillReserveAdminsRequest(chat_ids=[-1001, -1002]),
        pacer=pacer,
        sleep=_fake_sleep,
    )
    assert all(s <= 10.0 for s in sleeps), sleeps

    sleeps.clear()
    await backfill_reserve_bots(
        backend=_BFBackend(),  # type: ignore[arg-type]
        config=cfg.telegram,
        request=BackfillReserveBotsRequest(chat_ids=[-1001, -1002], as_admin=True),
        pacer=pacer,
        sleep=_fake_sleep,
    )
    assert all(s <= 10.0 for s in sleeps), sleeps


# ---------------------------------------------------------------------------
# 3. Bare positive chat_id resolution & ChatEmpty handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_folder_resolve_chat_uses_resolve_chat_input_entity_on_bare_positive_id() -> None:
    channel_peer = types.InputPeerChannel(channel_id=5742588924, access_hash=999)
    resolved_channel = SimpleNamespace(id=5742588924, title="Client Supergroup")

    class _UncachedClient:
        def __init__(self) -> None:
            self.get_entity_args: list[Any] = []

        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, int) and ref == 5742588924:
                raise ValueError("Could not find the input entity for PeerUser(user_id=5742588924)")
            if isinstance(ref, types.PeerChannel) and ref.channel_id == 5742588924:
                return channel_peer
            raise ValueError(f"unexpected ref {ref!r}")

        async def get_entity(self, target: Any) -> Any:
            self.get_entity_args.append(target)
            assert target == channel_peer
            return resolved_channel

    client = _UncachedClient()
    backend = TelethonFolderBackend(client)

    fc = await backend.resolve_chat(5742588924)
    assert fc == FolderChat(chat_id=5742588924, title="Client Supergroup")
    assert client.get_entity_args == [channel_peer]

    fc_str = await backend.resolve_chat("5742588924")
    assert fc_str == FolderChat(chat_id=5742588924, title="Client Supergroup")


@pytest.mark.asyncio
async def test_chats_set_discussion_group_resolves_bare_positive_id() -> None:
    chan_peer = types.InputPeerChannel(channel_id=1001, access_hash=11)
    disc_peer = types.InputPeerChannel(channel_id=2002, access_hash=22)

    class _DiscClient:
        def __init__(self) -> None:
            self.requests: list[Any] = []

        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, int) and ref == -1001001:
                return chan_peer
            if isinstance(ref, int) and ref == 2002:
                raise ValueError("Could not find the input entity for PeerUser(user_id=2002)")
            if isinstance(ref, types.PeerChannel) and ref.channel_id == 2002:
                return disc_peer
            raise ValueError(f"unexpected {ref!r}")

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            return True

    client = _DiscClient()
    backend = TelethonChatManageBackend(client)
    await backend.set_discussion_group(chat_id=-1001001, group_ref=2002)

    assert len(client.requests) == 1
    assert isinstance(client.requests[0], functions.channels.SetDiscussionGroupRequest)
    assert client.requests[0].group == disc_peer


@pytest.mark.asyncio
async def test_resolver_backend_rejects_chat_empty_and_probes_dialogs_before_peer_chat() -> None:
    assert _to_resolved(types.ChatEmpty(id=42)) is None
    assert _to_resolved(types.UserEmpty(id=42)) is None

    # 1) PeerChat returning ChatEmpty must not short-circuit PeerUser
    real_user = SimpleNamespace(id=777, first_name="Alice", last_name=None, username="alice")

    class _ChatEmptyClient:
        async def get_entity(self, peer: Any) -> Any:
            if isinstance(peer, types.PeerChannel):
                raise ValueError("not channel")
            if isinstance(peer, types.PeerChat):
                return types.ChatEmpty(id=777)
            if isinstance(peer, types.PeerUser):
                return real_user
            raise ValueError("unknown")

        async def iter_dialogs(self):
            if False:
                yield None

    res = await TelethonResolverBackend(_ChatEmptyClient()).resolve_by_id(777)
    assert res is not None
    assert res.chat_id == 777
    assert res.kind == "user"
    assert res.title == "Alice"

    # 2) iter_dialogs() must be probed BEFORE PeerChat
    probe_log: list[str] = []
    dialog_chan = SimpleNamespace(id=888, title="Uncached Forum", megagroup=True)

    class _DialogBeforePeerChatClient:
        async def get_entity(self, peer: Any) -> Any:
            probe_log.append(type(peer).__name__)
            if isinstance(peer, (types.PeerChannel, types.PeerUser)):
                raise ValueError("not cached")
            raise AssertionError("PeerChat should not be probed before iter_dialogs match")

        async def iter_dialogs(self):
            probe_log.append("iter_dialogs")
            yield SimpleNamespace(entity=dialog_chan)

    res2 = await TelethonResolverBackend(_DialogBeforePeerChatClient()).resolve_by_id(888)
    assert res2 is not None
    assert res2.chat_id == 888
    assert res2.kind == "channel"
    assert probe_log == ["PeerChannel", "PeerUser", "iter_dialogs"]


# ---------------------------------------------------------------------------
# 4. promote_member protected guard, MemberPromoteBody extra="forbid",
#    bulk_remove auth order
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_promote_member_protects_reserve_admins_and_forbids_extra_fields(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["reserve_admins"] = ["@reserve_admin"]
    cfg = load_config_from_text(yaml.safe_dump(raw))

    class _PromoteBackend:
        def __init__(self) -> None:
            self.promoted: list[dict[str, Any]] = []

        async def resolve_user_id(self, user: str) -> int | None:
            mapping = {"@reserve_admin": 9001, "9001": 9001, "@normal": 9002}
            return mapping.get(user)

        async def promote_admin(self, **kwargs: Any) -> None:
            self.promoted.append(kwargs)

    backend = _PromoteBackend()

    # Domain: protected by username OR resolved numeric ID blocked without force
    with pytest.raises(ProtectedAccountError, match="modify admin rights for"):
        await promote_member(
            backend=backend,
            chat_id=-1001,
            user="9001",
            protected_users={"@reserve_admin"},
            force=False,
        )
    assert backend.promoted == []

    # Domain dry_run emits warning
    dry = await promote_member(
        backend=backend,
        chat_id=-1001,
        user="@reserve_admin",
        protected_users={"@reserve_admin"},
        dry_run=True,
    )
    assert dry.details.get("warnings")

    # HTTP: extra="forbid" rejects wrong/legacy flags; protected returns 409; force=True succeeds
    app = create_app(
        cfg,
        database_path=tmp_path / "prom.db",
        member_backend_factory=lambda _r: backend,
    )
    hdr = _auth_headers(cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_extra = await client.post(
            "/telegram/members/promote",
            headers=hdr,
            json={
                "chat_id": -1001,
                "user": "@normal",
                "allow_ban_users": False,
            },
        )
        assert r_extra.status_code == 422, r_extra.text

        r_prot = await client.post(
            "/telegram/members/promote",
            headers=hdr,
            json={"chat_id": -1001, "user": "@reserve_admin", "ban_users": False},
        )
        assert r_prot.status_code == 409, r_prot.text
        assert r_prot.json()["detail"]["error"] == "protected_accounts"
        assert backend.promoted == []

        r_force = await client.post(
            "/telegram/members/promote",
            headers=hdr,
            json={
                "chat_id": -1001,
                "user": "@reserve_admin",
                "add_admins": True,
                "force": True,
            },
        )
        assert r_force.status_code == 200, r_force.text
        assert len(backend.promoted) == 1


def test_cli_and_mcp_members_promote_protect_reserve_admins(
    monkeypatch: pytest.MonkeyPatch,
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    import asyncio
    import json

    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError
    from typer.testing import CliRunner

    from telegram_assistant.cli import main as cli_main
    from telegram_assistant.http_api.mcp.tools import register_telegram_tools

    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["reserve_admins"] = ["@reserve_admin"]
    cfg = load_config_from_text(yaml.safe_dump(raw))
    store = OperationStore(tmp_path / "prom_surfaces.db")

    class _PromoteBackend:
        def __init__(self) -> None:
            self.promoted: list[dict[str, Any]] = []

        async def resolve_user_id(self, user: str) -> int | None:
            return {"@reserve_admin": 9001, "9001": 9001, "@normal": 9002}.get(user)

        async def promote_admin(self, **kwargs: Any) -> None:
            self.promoted.append(kwargs)

    backend = _PromoteBackend()
    app = create_app(
        cfg,
        database_path=tmp_path / "prom_surfaces.db",
        operation_store=store,
        member_backend_factory=lambda _r: backend,
    )

    # MCP surface: dry_run warns, protected blocked without force, force=True succeeds
    mcp = FastMCP("test")
    register_telegram_tools(mcp, lambda: app.state)

    async def _run_mcp_checks() -> None:
        _c, dry_struct = await mcp.call_tool(
            "telegram_members_promote",
            {"chat_id": -1001, "user": "@reserve_admin", "dry_run": True},
        )
        assert dict(dry_struct)["details"].get("warnings")
        assert backend.promoted == []

        with pytest.raises(ToolError) as exc_info:
            await mcp.call_tool(
                "telegram_members_promote",
                {"chat_id": -1001, "user": "9001", "ban_users": False},
            )
        err_text = str(exc_info.value)
        err_payload = json.loads(err_text[err_text.index("{") :])
        assert err_payload["error"] == "protected_accounts"
        assert err_payload["status"] == 409
        assert backend.promoted == []

        _c, ok_struct = await mcp.call_tool(
            "telegram_members_promote",
            {"chat_id": -1001, "user": "@reserve_admin", "add_admins": True, "force": True},
        )
        assert dict(ok_struct)["action"] == "promoted"
        assert len(backend.promoted) == 1

    asyncio.run(_run_mcp_checks())

    # CLI surface: dry_run warns, protected blocked without --force, --force succeeds
    class _DummyMgr:
        async def disconnect(self) -> None:
            return None

    async def _open() -> tuple[Any, Any]:
        return backend, None

    monkeypatch.setattr(
        cli_main,
        "_build_member_backends",
        lambda _p: (cfg, _DummyMgr(), store, _open),
    )
    runner = CliRunner()

    r_dry = runner.invoke(
        cli_main.app,
        ["members", "promote", "--chat-id", "-1001", "--user", "@reserve_admin", "--dry-run"],
    )
    assert r_dry.exit_code == 0, r_dry.output
    assert json.loads(r_dry.output)["details"].get("warnings")
    assert len(backend.promoted) == 1

    r_block = runner.invoke(
        cli_main.app,
        ["members", "promote", "--chat-id", "-1001", "--user", "9001", "--no-ban-users"],
    )
    assert r_block.exit_code == 2, r_block.output
    assert "protected" in r_block.output.lower()
    assert len(backend.promoted) == 1

    r_force = runner.invoke(
        cli_main.app,
        [
            "members",
            "promote",
            "--chat-id",
            "-1001",
            "--user",
            "@reserve_admin",
            "--add-admins",
            "--force",
        ],
    )
    assert r_force.exit_code == 0, r_force.output
    assert json.loads(r_force.output)["action"] == "promoted"
    assert len(backend.promoted) == 2


@pytest.mark.asyncio
async def test_http_bulk_remove_enforces_authorizer_before_protected_check(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["reserve_admins"] = ["@reserve_admin"]
    raw["telegram"]["access"] = {"rules": []}
    cfg = load_config_from_text(yaml.safe_dump(raw))

    resolve_calls: list[str] = []

    class _RemoveBackend:
        async def resolve_user_id(self, user: str) -> int | None:
            resolve_calls.append(user)
            return 9001

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            raise AssertionError("should not be called")

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            raise AssertionError("should not be called")

    app = create_app(
        cfg,
        database_path=tmp_path / "rem_auth.db",
        operation_store=OperationStore(tmp_path / "rem_auth.db"),
        member_backend_factory=lambda _r: _RemoveBackend(),
    )
    hdr = _auth_headers(cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/telegram/groups/-1001/members/bulk-remove",
            headers=hdr,
            json={"items": [{"user": "@reserve_admin"}]},
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["error"] == "access_denied"
        assert resolve_calls == []


# ---------------------------------------------------------------------------
# 5. Missing FloodWaitError -> 429 translations & pre-404 folder auth fence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_folders_flood_wait_and_pre_404_auth_fence(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    # Domain: add/remove re-raise FloodWaitError instead of wrapping into FolderPeerFailureError
    class _FloodFolderBackend:
        def __init__(self, *, fail_list: bool = False, fail_mut: bool = False) -> None:
            self.fail_list = fail_list
            self.fail_mut = fail_mut

        async def list_folders(self) -> list[FolderSnapshot]:
            if self.fail_list:
                raise FloodWaitError(16.0)
            return [
                FolderSnapshot(
                    folder_id=2,
                    folder_name="Work",
                    chats=[
                        FolderChat(chat_id=100, title="Dup"),
                        FolderChat(chat_id=101, title="Dup"),
                    ],
                )
            ]

        async def resolve_chat(self, chat_ref: str | int) -> FolderChat:
            return FolderChat(chat_id=int(chat_ref), title="Chat")

        async def add_chat_to_folder(self, folder_id: int, chat_id: int) -> None:
            if self.fail_mut:
                raise FloodWaitError(13.0)

        async def remove_chat_from_folder(self, folder_id: int, chat_id: int) -> None:
            if self.fail_mut:
                raise FloodWaitError(14.0)

    mut_backend = _FloodFolderBackend(fail_mut=True)
    with pytest.raises(FloodWaitError):
        await add_chat_to_folder(mut_backend, folder_name="Work", chat_ref=200)
    with pytest.raises(FloodWaitError):
        await remove_chat_from_folder(mut_backend, folder_name="Work", chat_ref=100)

    # HTTP: FloodWaitError -> 429 on GET/POST/DELETE folders
    cfg = load_config_from_text(minimal_config_yaml)
    app = create_app(
        cfg,
        database_path=tmp_path / "fld.db",
        folder_backend_factory=lambda _r: _FloodFolderBackend(fail_list=True),
    )
    hdr = _auth_headers(cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_get = await client.get("/telegram/folders/Work", headers=hdr)
        assert r_get.status_code == 429, r_get.text
        assert int(r_get.headers["Retry-After"]) >= 16

    app2 = create_app(
        cfg,
        database_path=tmp_path / "fld2.db",
        folder_backend_factory=lambda _r: mut_backend,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2), base_url="http://test"
    ) as client:
        r_post = await client.post(
            "/telegram/folders/Work/chats", headers=hdr, json={"chat_id": 200}
        )
        assert r_post.status_code == 429, r_post.text
        assert int(r_post.headers["Retry-After"]) >= 13

        r_del = await client.request(
            "DELETE",
            "/telegram/folders/Work/chats",
            headers=hdr,
            json={"chat_id": 100},
        )
        assert r_del.status_code == 429, r_del.text
        assert int(r_del.headers["Retry-After"]) >= 14

    # Pre-404 / pre-409 auth fence under access: []
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["access"] = {"rules": []}
    deny_cfg = load_config_from_text(yaml.safe_dump(raw))
    app_deny = create_app(
        deny_cfg,
        database_path=tmp_path / "fld_deny.db",
        folder_backend_factory=lambda _r: _FloodFolderBackend(),
    )
    hdr_deny = _auth_headers(deny_cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_deny), base_url="http://test"
    ) as client:
        for method in ("POST", "DELETE"):
            # Missing folder -> 403 (not 404)
            r1 = await client.request(
                method,
                "/telegram/folders/NoSuchFolder/chats",
                headers=hdr_deny,
                json={"chat_id": 200},
            )
            assert r1.status_code == 403, (method, r1.text)
            # Missing chat_name in existing folder -> 403 (not 404)
            r2 = await client.request(
                method,
                "/telegram/folders/Work/chats",
                headers=hdr_deny,
                json={"chat_name": "Missing"},
            )
            assert r2.status_code == 403, (method, r2.text)
            # Ambiguous chat_name in existing folder -> 403 (not 409)
            r3 = await client.request(
                method,
                "/telegram/folders/Work/chats",
                headers=hdr_deny,
                json={"chat_name": "Dup"},
            )
            assert r3.status_code == 403, (method, r3.text)


@pytest.mark.asyncio
async def test_notifications_and_messages_missing_flood_wait_429_routes(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)

    class _FloodFolderBackend:
        async def list_folders(self) -> list[FolderSnapshot]:
            raise FloodWaitError(11.0)

        async def resolve_chat(self, chat_ref: str | int) -> FolderChat:
            raise FloodWaitError(11.0)

        async def add_chat_to_folder(self, folder_id: int, chat_id: int) -> None:
            raise FloodWaitError(11.0)

        async def remove_chat_from_folder(self, folder_id: int, chat_id: int) -> None:
            raise FloodWaitError(11.0)

    class _NotifBackend:
        async def mute_chat(self, *, chat_id: int, mute_until: Any) -> None:
            raise FloodWaitError(9.0)

        async def unmute_chat(self, *, chat_id: int) -> None:
            raise FloodWaitError(10.0)

    class _MsgReadBackend:
        async def get_recent_messages(self, *, chat_id: int, limit: int) -> list[Any]:
            raise FloodWaitError(12.0)

    class _DummyMsgBackend:
        async def set_reaction(self, **_kw: Any) -> None:
            return None

        async def delete_messages(self, **_kw: Any) -> int:
            return 1

        async def edit_message(self, **_kw: Any) -> None:
            return None

        async def pin_message(self, **_kw: Any) -> None:
            return None

        async def unpin_message(self, **_kw: Any) -> None:
            return None

        async def download_media(self, **_kw: Any) -> Any:
            return None

    dummy = _DummyMsgBackend()
    app = create_app(
        cfg,
        database_path=tmp_path / "fw429.db",
        folder_backend_factory=lambda _r: _FloodFolderBackend(),
        notification_backend_factory=lambda _r: _NotifBackend(),
        message_read_backend_factory=lambda _r: _MsgReadBackend(),
        reaction_backend_factory=lambda _r: dummy,
        delete_backend_factory=lambda _r: dummy,
        edit_backend_factory=lambda _r: dummy,
        pin_backend_factory=lambda _r: dummy,
        download_backend_factory=lambda _r: dummy,
    )
    hdr = _auth_headers(cfg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Notifications: mute/unmute RPC FloodWait -> 429; _resolve_target FloodWait -> 429
        r_m1 = await client.post(
            "/telegram/notifications/mute",
            headers=hdr,
            json={"telegram_chat_id": -1001},
        )
        assert r_m1.status_code == 429 and int(r_m1.headers["Retry-After"]) >= 9

        r_u1 = await client.post(
            "/telegram/notifications/unmute",
            headers=hdr,
            json={"telegram_chat_id": -1001},
        )
        assert r_u1.status_code == 429 and int(r_u1.headers["Retry-After"]) >= 10

        r_m2 = await client.post(
            "/telegram/notifications/mute",
            headers=hdr,
            json={"chat_name": "Acme", "folder_name": "Work"},
        )
        assert r_m2.status_code == 429 and int(r_m2.headers["Retry-After"]) >= 11

        # GET /messages/recent FloodWait -> 429
        r_rec = await client.get(
            "/telegram/messages/recent",
            headers=hdr,
            params={"chat_id": -1001},
        )
        assert r_rec.status_code == 429 and int(r_rec.headers["Retry-After"]) >= 12

        # All 6 resolve_chat_in_folder routes in messages.py -> 429
        for path, payload in [
            (
                "/telegram/messages/reactions",
                {"chat_name": "Acme", "folder_name": "Work", "message_id": 1, "emoji": "👍"},
            ),
            (
                "/telegram/messages/delete",
                {"chat_name": "Acme", "folder_name": "Work", "message_ids": [1]},
            ),
            (
                "/telegram/messages/edit",
                {"chat_name": "Acme", "folder_name": "Work", "message_id": 1, "text": "hi"},
            ),
            (
                "/telegram/messages/pin",
                {"chat_name": "Acme", "folder_name": "Work", "message_id": 1},
            ),
            (
                "/telegram/messages/download",
                {"chat_name": "Acme", "folder_name": "Work", "message_id": 1},
            ),
            (
                "/telegram/messages/unpin",
                {"chat_name": "Acme", "folder_name": "Work", "message_id": 1},
            ),
        ]:
            resp = await client.post(path, headers=hdr, json=payload)
            assert resp.status_code == 429, (path, resp.text)
            assert int(resp.headers["Retry-After"]) >= 11


# ---------------------------------------------------------------------------
# 6. Paired promote budget, backfill quarantine, and create_group skip_folder auth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paired_promote_does_not_consume_second_budget_unit_and_backfill_checks_quarantine(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.reserve_admins = ["@res_adm"]
    cfg.telegram.reserve_members = ["@res_bot"]

    # 1) Backfill quarantine check up front when dry_run=False
    q_gate = RateGateStore(tmp_path / "q.db")
    q_gate.record_quarantine("acc1", "account_peer_flood", until_ts=9999999999.0)

    class _BoomBackend:
        async def chat_exists(self, *, chat_id: int) -> bool:
            raise AssertionError("quarantined account must not call backend")

        async def add_member(self, **_kw: Any) -> None:
            raise AssertionError("quarantined account must not call backend")

        async def promote_admin(self, **_kw: Any) -> None:
            raise AssertionError("quarantined account must not call backend")

    with pytest.raises(AccountSafetyError) as e_ba:
        await backfill_reserve_admins(
            backend=_BoomBackend(),  # type: ignore[arg-type]
            config=cfg.telegram,
            request=BackfillReserveAdminsRequest(chat_ids=[-1001]),
            rate_gate=q_gate,
            account_id="acc1",
        )
    assert e_ba.value.code == "account_quarantined"

    with pytest.raises(AccountSafetyError) as e_bb:
        await backfill_reserve_bots(
            backend=_BoomBackend(),  # type: ignore[arg-type]
            config=cfg.telegram,
            request=BackfillReserveBotsRequest(chat_ids=[-1001]),
            rate_gate=q_gate,
            account_id="acc1",
        )
    assert e_bb.value.code == "account_quarantined"

    # 2) Paired add + promote in backfill_reserve_admins & backfill_reserve_bots
    #    with daily_limit=1 must succeed without BudgetExceededError
    class _OkBackend:
        def __init__(self) -> None:
            self.added: list[str] = []
            self.promoted: list[str] = []

        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

        async def get_participant(self, *, chat_id: int, user: str) -> Any:
            return None

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.added.append(user)

        async def promote_admin(self, *, chat_id: int, user: str, **_kw: Any) -> None:
            self.promoted.append(user)

    b_gate = RateGateStore(tmp_path / "budget.db")
    pacer = Pacer(b_gate, min_interval_seconds=0.0, daily_limit=1)
    ok_adm = _OkBackend()
    res_adm = await backfill_reserve_admins(
        backend=ok_adm,  # type: ignore[arg-type]
        config=cfg.telegram,
        request=BackfillReserveAdminsRequest(chat_ids=[-1001]),
        pacer=pacer,
        account_id="acc_b1",
    )
    assert res_adm.added_and_promoted == 1
    assert ok_adm.added == ["@res_adm"] and ok_adm.promoted == ["@res_adm"]

    ok_bot = _OkBackend()
    res_bot = await backfill_reserve_bots(
        backend=ok_bot,  # type: ignore[arg-type]
        config=cfg.telegram,
        request=BackfillReserveBotsRequest(chat_ids=[-1001], as_admin=True),
        pacer=pacer,
        account_id="acc_b2",
    )
    assert res_bot.added_and_promoted == 1
    assert ok_bot.added == ["@res_bot"] and ok_bot.promoted == ["@res_bot"]

    # 3) Paired _do_promote in bulk_add_members (role="admin") uses consume_budget=False
    #    even when member_mod:<account> is already at daily_limit=1.
    m_gate = RateGateStore(tmp_path / "mbudget.db")
    m_gate.check_and_consume_budget("member_mod:acc_m", daily_limit=1)
    m_pacer = Pacer(m_gate, min_interval_seconds=0.0, daily_limit=1)
    m_store = OperationStore(tmp_path / "mbudget.db")
    m_queue = WorkerQueue(m_store)
    ok_mem = _OkBackend()

    add_res, op = await bulk_add_members(
        backend=ok_mem,  # type: ignore[arg-type]
        store=m_store,
        queue=m_queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-1001,
            items=(BulkMemberItem(user="@lead", role="admin"),),
        ),
        pacer=m_pacer,
        account_id="acc_m",
    )
    assert op.status is OperationStatus.COMPLETED
    assert add_res.added == 1
    assert ok_mem.added == ["@lead"] and ok_mem.promoted == ["@lead"]


@pytest.mark.asyncio
async def test_create_group_skip_folder_requires_wildcard_write_when_authorizer_enabled(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "sf.db")

    class _CreateBackend:
        def __init__(self) -> None:
            self.created = 0

        async def create_supergroup(
            self, *, title: str, about: str | None, enable_topics: bool
        ) -> int:
            self.created += 1
            return -100999

        async def set_default_permissions(self, **_kw: Any) -> None:
            return None

        async def set_topics_layout(self, **_kw: Any) -> None:
            return None

        async def create_invite_link(self, *, chat_id: int) -> str:
            return "https://t.me/+sf"

        async def add_member(self, **_kw: Any) -> None:
            return None

        async def promote_admin(self, **_kw: Any) -> None:
            return None

        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

    backend = _CreateBackend()
    req = GroupCreateRequest(title="Unplaced", external_ref=8801, skip_folder=True)

    # Denied under access: [], folder-only write, and wildcard read-only
    for rules in [
        [],
        [AccessRule(folder="Work", permission="write")],
        [AccessRule(all=True, permission="read")],
    ]:
        auth = Authorizer(AccessConfig(rules=rules))
        with pytest.raises(AccessDenied):
            await create_group(
                backend=backend,  # type: ignore[arg-type]
                folder_backend=None,
                store=store,
                config=cfg.telegram,
                plugins=PluginRegistry(),
                request=req,
                authorizer=auth,
            )
    assert backend.created == 0
    assert store.find_by_idempotency_key("group_create:external_ref=8801") is None

    # Allowed under explicit wildcard all: true with write permission
    allow_auth = Authorizer(AccessConfig(rules=[AccessRule(all=True, permission="write")]))
    res, op = await create_group(
        backend=backend,  # type: ignore[arg-type]
        folder_backend=None,
        store=store,
        config=cfg.telegram,
        plugins=PluginRegistry(),
        request=req,
        authorizer=allow_auth,
    )
    assert op.status is OperationStatus.COMPLETED
    assert res.telegram_chat_id == -100999
    assert backend.created == 1


# ---------------------------------------------------------------------------
# 7. Standard >10-file album chunking & mid-batch FloodWait partial_sent_ids
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_standard_album_chunks_over_10_files_and_records_partial_ids_on_flood_wait(
    tmp_path: Path,
) -> None:
    files = []
    for i in range(12):
        p = tmp_path / f"doc_{i:02d}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0jpg")
        files.append(str(p))

    class _SendFileClient:
        def __init__(self, *, fail_on_call: int | None = None) -> None:
            self.fail_on_call = fail_on_call
            self.calls: list[tuple[Any, Any, dict[str, Any]]] = []
            self._next_id = 500

        async def send_file(self, entity: Any, file: Any, **kwargs: Any) -> Any:
            self.calls.append((entity, file, dict(kwargs)))
            if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
                fw_cls = type("FloodWaitError", (Exception,), {"seconds": 21})
                raise fw_cls("FLOOD_WAIT_21")
            if isinstance(file, list):
                msgs = []
                for _ in file:
                    self._next_id += 1
                    msgs.append(SimpleNamespace(id=self._next_id))
                return msgs
            self._next_id += 1
            return SimpleNamespace(id=self._next_id)

    # 1) Full 12-file send chunks into 10 + 2 with caption only on chunk 0
    ok_client = _SendFileClient()
    ids = await TelethonMessageBackend(ok_client).send_message(
        chat_id=-1001,
        text="Main caption",
        files=tuple(files),
    )
    assert ids == list(range(501, 513))
    assert len(ok_client.calls) == 2
    assert len(ok_client.calls[0][1]) == 10
    assert ok_client.calls[0][2]["caption"] == "Main caption"
    assert len(ok_client.calls[1][1]) == 2
    assert ok_client.calls[1][2]["caption"] is None

    # 2) Mid-batch FloodWaitError on chunk 2 preserves chunk-1 IDs in needs_review
    fw_client = _SendFileClient(fail_on_call=2)
    store = OperationStore(tmp_path / "std_partial.db")
    with pytest.raises(MessageSendNeedsReview):
        await send_message(
            backend=TelethonMessageBackend(fw_client),
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001,
                text="Main caption",
                files=tuple(files),
                operation_id="op-std-partial-album",
            ),
        )
    op = store.find_by_idempotency_key(
        "message_send:chat=-1001:topic=-:id=op-std-partial-album"
    )
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW
    assert op.result_payload == {
        "telegram_chat_id": -1001,
        "telegram_message_ids": list(range(501, 511)),
        "partial": True,
    }


@pytest.mark.asyncio
async def test_multi_dash_numeric_string_is_not_parsed_as_int() -> None:
    from telegram_assistant.folders.service import _numeric_chat_ref

    # 1) _numeric_chat_ref returns None for "--123" (and still parses "-123" / "123")
    assert _numeric_chat_ref("--123") is None
    assert _numeric_chat_ref("-") is None
    assert _numeric_chat_ref("-123") == -123
    assert _numeric_chat_ref("123") == 123

    # Pre-404 auth fence in folders/service.py raises AccessDenied (not ValueError)
    class _EmptyFolderBackend:
        async def list_folders(self) -> list[FolderSnapshot]:
            return []

        async def resolve_chat(self, chat_ref: str | int) -> FolderChat:
            raise AssertionError("should not be reached")

        async def add_chat_to_folder(self, folder_id: int, chat_id: int) -> None:
            raise AssertionError("should not be reached")

        async def remove_chat_from_folder(self, folder_id: int, chat_id: int) -> None:
            raise AssertionError("should not be reached")

    deny_auth = Authorizer(AccessConfig(rules=[]))
    with pytest.raises(AccessDenied):
        await add_chat_to_folder(
            _EmptyFolderBackend(),
            folder_name="NoSuchFolder",
            chat_ref="--123",
            authorizer=deny_auth,
        )

    # 2) TelethonFolderBackend.resolve_chat passes "--123" straight to get_entity (no int() crash)
    seen_targets: list[Any] = []

    class _FolderClient:
        async def get_input_entity(self, ref: Any) -> Any:
            raise AssertionError(f"should not resolve non-numeric ref {ref!r} as int")

        async def get_entity(self, target: Any) -> Any:
            seen_targets.append(target)
            return SimpleNamespace(id=777, title="DashChat")

    fc = await TelethonFolderBackend(_FolderClient()).resolve_chat("--123")
    assert fc == FolderChat(chat_id=777, title="DashChat")
    assert seen_targets == ["--123"]

    # 3) TelethonChatManageBackend.set_discussion_group passes "--123" as str (no int() crash)
    chan_peer = types.InputPeerChannel(channel_id=1001, access_hash=11)
    disc_peer = types.InputPeerChannel(channel_id=2002, access_hash=22)
    seen_refs: list[Any] = []

    class _ChatClient:
        async def get_input_entity(self, ref: Any) -> Any:
            seen_refs.append(ref)
            if ref == -1001001:
                return chan_peer
            if ref == "--123":
                return disc_peer
            raise ValueError(f"unexpected ref {ref!r}")

        async def __call__(self, _req: Any) -> Any:
            return True

    await TelethonChatManageBackend(_ChatClient()).set_discussion_group(
        chat_id=-1001001, group_ref="--123"
    )
    assert seen_refs == [-1001001, "--123"]


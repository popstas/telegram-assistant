"""Comprehensive tests for Track B — Zero-Spam Pro Watcher (Stages 1-4)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from filelock import FileLock
from mcp.server.fastmcp import FastMCP
from telethon import events
from telethon.tl import types
from typer.testing import CliRunner

from telegram_assistant.cli.main import app as cli_app
from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import (
    AppConfig,
    WatcherWebhookConfig,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.mcp.watcher_tools import register_watcher_mcp_tools
from telegram_assistant.observability.alerts import AlertEmitter, AlertEvent
from telegram_assistant.persistence.folder_cache import FolderMembershipCache
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.watcher import (
    SPAMBOT_USER_ID,
    TELEGRAM_SERVICE_CHAT_ID,
    WatcherStore,
    WatcherSupervisor,
    WatcherWebhookDispatcher,
    access_fingerprint,
    compute_webhook_signature,
    read_authorized_events,
)


class _RecordingAlertSink:
    def __init__(self) -> None:
        self.events: list[AlertEvent] = []

    async def emit(self, event: AlertEvent) -> None:
        self.events.append(event)


def _multi_config(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    account_names: list[str] = ("acc1", "acc2"),
    access_by_account: dict[str, dict[str, Any] | None] | None = None,
    watcher_overrides: dict[str, Any] | None = None,
) -> AppConfig:
    base = load_config_from_text(minimal_config_yaml)
    profile = base.telegram.model_dump()
    access_by_account = access_by_account or {}
    accounts = {}
    for name in account_names:
        acc_data = {
            **profile,
            "session_path": str(tmp_path / name / "session.session"),
        }
        if name in access_by_account:
            acc_data["access"] = access_by_account[name]
        accounts[name] = acc_data
    watcher_cfg = {
        "enabled": True,
        "role": "watcher",
        "poll_interval_seconds": 0.02,
        "silence_probe_seconds": 600.0,
        **(watcher_overrides or {}),
    }
    return AppConfig.model_validate(
        {
            **base.model_dump(),
            "accounts": accounts,
            "roles": {"watcher": list(account_names)},
            "watcher": watcher_cfg,
        }
    )


class _FakeSmartClient:
    """Fake Telethon client with local is_connected() and zero-RPC guards."""

    def __init__(self, *, self_id: int = 9001, fail_on_rpc: bool = True) -> None:
        self.handlers: list[tuple[Any, Any]] = []
        self.connected = True
        self.authorized = True
        self.probe_calls = 0
        self.catch_up_calls = 0
        self._self_id = self_id
        self._fail_on_rpc = fail_on_rpc

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        self.probe_calls += 1
        return self.authorized

    async def get_entity(self, *args: Any, **kwargs: Any) -> Any:
        if self._fail_on_rpc:
            raise AssertionError("Hot path must not call get_entity()")
        return SimpleNamespace(id=10, first_name="Test")

    async def get_sender(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Hot path must not call get_sender()")

    async def download_media(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Hot path must not call download_media()")

    def add_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.append((callback, builder))

    def remove_event_handler(self, callback: Any, builder: Any) -> None:
        self.handlers.remove((callback, builder))

    async def catch_up(self) -> None:
        self.catch_up_calls += 1


class _FakeRuntime:
    def __init__(self, config: AppConfig, clients: dict[str, Any]) -> None:
        self.config = config
        self.clients = clients
        self.managers: dict[str, Any] = {}
        self.quarantined: dict[str, tuple[str, float | None]] = {}
        self._restart_required = False
        self.registry = self._build_registry()

    def _build_registry(self):
        runtime = self

        class _Registry:
            def resolve(self, key: str):
                return key, runtime.config.model_copy(
                    update={"telegram": runtime.config.accounts[key]}
                )

            def is_quarantined(self, account_id: str, *, database_path: Path | None = None) -> bool:
                return account_id in runtime.quarantined

            def record_quarantine(
                self,
                account_id: str,
                reason: str,
                until_ts: float | None = None,
                *,
                database_path: Path | None = None,
            ) -> None:
                runtime.quarantined[account_id] = (reason, until_ts)
                if database_path is not None:
                    RateGateStore(database_path, account_id="default").record_quarantine(
                        account_id, reason, until_ts
                    )

        return _Registry()

    def _check_available(self) -> None:
        if self._restart_required:
            raise RuntimeError("restart required")

    def get_manager(self, key: str):
        if key not in self.managers:
            clients = self.clients
            self_config = self.config

            class _Manager:
                def __init__(self) -> None:
                    self.hook = None
                    self.get_client_error: Exception | None = None
                    self.session_path = str(self_config.accounts[key].session_path)

                def configure_watcher(self, hook: Any) -> None:
                    self.hook = hook

                async def get_client(self, **kwargs: Any) -> Any:
                    if self.get_client_error is not None:
                        raise self.get_client_error
                    c = clients[key]
                    if self.hook and not c.handlers:
                        await self.hook(c)
                    return c

                async def disconnect(self) -> None:
                    pass

            self.managers[key] = _Manager()
        return self.managers[key]

    async def resolve_role(self, role: str, **kwargs: Any) -> str:
        for key in self.config.roles[role]:
            if key not in self.quarantined and self.clients[key].connected:
                return key
        raise RuntimeError("No healthy watcher account")


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


# =============================================================================
# Stage 1 — Zero-Spam Core
# =============================================================================


@pytest.mark.asyncio
async def test_zero_spam_no_getstate_polling_while_connected(tmp_path, minimal_config_yaml):
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        watcher_overrides={"poll_interval_seconds": 0.02, "silence_probe_seconds": 600.0},
    )
    client = _FakeSmartClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        assert isinstance(client.handlers[0][1], events.Raw)
        # Let several poll ticks run while connected -> ZERO active probes!
        await asyncio.sleep(0.12)
        assert client.probe_calls == 0

        # Simulate silence exceeding silence_probe_seconds -> exactly 1 active probe.
        supervisor._last_rx_monotonic["acc1"] = time.monotonic() - 1000.0
        supervisor._last_probe_monotonic["acc1"] = time.monotonic() - 1000.0
        await _wait_until(lambda: client.probe_calls >= 1)
        probes_after = client.probe_calls
        await asyncio.sleep(0.08)
        assert client.probe_calls == probes_after  # reset after probe, no spam
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_event_driven_folder_cache_update_and_invalidation(tmp_path, minimal_config_yaml):
    db_path = tmp_path / "journal.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        access_by_account={
            "acc1": {
                "rules": [{"folder": "Clients", "permission": "read"}],
                "folder_cache_ttl": 3600,
            }
        },
    )
    # Pre-warm FolderMembershipCache with folder 2 ("Clients") containing chat 1001.
    cache = FolderMembershipCache(db_path, account_id="acc1")
    cache.save({2: ("Clients", {1001})}, time.time())

    client = _FakeSmartClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, db_path)
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        raw_handler = client.handlers[0][0]

        # Chat 1001 is allowed via cached folder; chat 2002 is denied (0 RPC!).
        msg_1001 = types.UpdateNewChannelMessage(
            message=types.Message(
                id=1,
                peer_id=types.PeerChannel(channel_id=1001),
                date=datetime.now(UTC),
                message="allowed in Clients",
            ),
            pts=1,
            pts_count=1,
        )
        msg_2002 = types.UpdateNewChannelMessage(
            message=types.Message(
                id=2,
                peer_id=types.PeerChannel(channel_id=2002),
                date=datetime.now(UTC),
                message="not yet in Clients",
            ),
            pts=2,
            pts_count=1,
        )
        await raw_handler(msg_1001)
        await raw_handler(msg_2002)
        await supervisor.drain()
        evts = supervisor.store.events(kinds=["message.new"])["events"]
        assert [e["chat_id"] for e in evts] == [-1001001]

        # Incoming UpdateDialogFilter adds channel 2002 to folder 2 ("Clients") -> 0 RPC cache update!
        filter_update = types.UpdateDialogFilter(
            id=2,
            filter=types.DialogFilter(
                id=2,
                title=types.TextWithEntities(text="Clients", entities=[]),
                pinned_peers=[],
                include_peers=[
                    types.InputPeerChannel(channel_id=1001, access_hash=0),
                    types.InputPeerChannel(channel_id=2002, access_hash=0),
                ],
                exclude_peers=[],
            ),
        )
        await raw_handler(filter_update)

        # Now chat 2002 is immediately allowed without any GetDialogFiltersRequest!
        msg_2002_after = types.UpdateNewChannelMessage(
            message=types.Message(
                id=3,
                peer_id=types.PeerChannel(channel_id=2002),
                date=datetime.now(UTC),
                message="now in Clients",
            ),
            pts=3,
            pts_count=1,
        )
        await raw_handler(msg_2002_after)
        await supervisor.drain()
        evts2 = supervisor.store.events(kinds=["message.new"])["events"]
        assert [e["chat_id"] for e in evts2] == [-1001001, -1002002]

        # UpdateDialogFilters / UpdateDialogFilterOrder / UpdateFolderPeers invalidate cache cleanly.
        for inv_update in (
            types.UpdateDialogFilters(),
            types.UpdateDialogFilterOrder(order=[2]),
            types.UpdateFolderPeers(
                folder_peers=[
                    types.FolderPeer(peer=types.PeerChannel(channel_id=1001), folder_id=1)
                ],
                pts=4,
                pts_count=1,
            ),
        ):
            cache.save({2: ("Clients", {1001})}, time.time())
            await raw_handler(inv_update)
            await supervisor.drain()
            assert cache.load() is None
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_read_authorized_events_reuses_authorizer_and_cached_state(
    tmp_path, minimal_config_yaml
):
    db_path = tmp_path / "journal.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        access_by_account={
            "acc1": {
                "rules": [{"folder": "VIP", "permission": "read"}],
                "folder_cache_ttl": 3600,
            }
        },
    )
    FolderMembershipCache(db_path, account_id="acc1").save({5: ("VIP", {777})}, time.time())
    store = WatcherStore(db_path)
    fp = access_fingerprint(config.accounts["acc1"].access)
    store.append("acc1", "watcher", -100777, 1, "message.new", {"text": "vip"}, policy_fingerprint=fp)
    store.append("acc1", "watcher", -100888, 2, "message.new", {"text": "other"}, policy_fingerprint=fp)

    cached_state_calls = 0

    class _ManagerWithCachedState:
        is_connected = True
        _client = _FakeSmartClient()

        async def cached_state(self, **kwargs: Any):
            nonlocal cached_state_calls
            cached_state_calls += 1
            return SimpleNamespace(authorized=True)

    runtime = _FakeRuntime(config, {})
    runtime.managers["acc1"] = _ManagerWithCachedState()

    res1 = await read_authorized_events(store, config, runtime)
    res2 = await read_authorized_events(store, config, runtime)
    assert [e["chat_id"] for e in res1["events"]] == [-100777]
    assert [e["chat_id"] for e in res2["events"]] == [-100777]
    assert cached_state_calls == 2
    assert len(runtime._watcher_read_authorizers) == 1


def test_cli_watcher_events_never_opens_telethon_and_fails_closed_without_cache(
    tmp_path, minimal_config_yaml, monkeypatch
):
    import yaml

    data = yaml.safe_load(minimal_config_yaml)
    session_path = tmp_path / "locked.session"
    session_path.write_bytes(b"active-session")
    data["telegram"]["session_path"] = str(session_path)
    data["telegram"]["access"] = {
        "rules": [{"folder": "Support", "permission": "read"}],
        "folder_cache_ttl": 3600,
    }
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(yaml.safe_dump(data))

    config = load_config_from_text(cfg_path.read_text())
    from telegram_assistant.health import default_database_path

    db_path = default_database_path(config)
    store = WatcherStore(db_path)
    fp = access_fingerprint(config.telegram.access)
    e1 = store.append(
        "default", "watcher", -100333, 10, "message.new", {"text": "ticket"}, policy_fingerprint=fp
    )
    e2 = store.append(
        "default", "watcher", -100444, 11, "message.new", {"text": "denied"}, policy_fingerprint=fp
    )
    assert e2 > e1

    # Hold the .session.lock as if a live watcher/daemon owns the Telethon session!
    lock = FileLock(str(session_path) + ".lock", timeout=0)
    lock.acquire()
    try:
        # 1. Empty folder cache -> fails closed cleanly without touching Telethon!
        res_missing = CliRunner().invoke(cli_app, ["watcher", "events", "-c", str(cfg_path)])
        assert res_missing.exit_code == 1
        assert "folder membership cache is empty" in res_missing.output

        # 2. Populate FolderMembershipCache -> CLI reads strictly offline even while lock is held!
        FolderMembershipCache(db_path, account_id="default").save({3: ("Support", {333})}, time.time())
        res_ok = CliRunner().invoke(cli_app, ["watcher", "events", "-c", str(cfg_path)])
        assert res_ok.exit_code == 0, res_ok.output
        payload = json.loads(res_ok.output)
        assert [e["chat_id"] for e in payload["events"]] == [-100333]

        # 3. CLI `watcher ack` + `--consumer-id` resumes cleanly offline!
        res_ack = CliRunner().invoke(
            cli_app,
            ["watcher", "ack", "--consumer-id", "planfix", "--last-event-id", str(e1), "-c", str(cfg_path)],
        )
        assert res_ack.exit_code == 0, res_ack.output
        assert json.loads(res_ack.output)["last_event_id"] == e1

        res_after = CliRunner().invoke(
            cli_app,
            ["watcher", "events", "--consumer-id", "planfix", "-c", str(cfg_path)],
        )
        assert res_after.exit_code == 0, res_after.output
        assert json.loads(res_after.output)["events"] == []
    finally:
        lock.release()


# =============================================================================
# Stage 2 — events.Raw, Local DM-Delete Index, Rich Events & Passive Health
# =============================================================================


@pytest.mark.asyncio
async def test_raw_pipeline_rich_message_metadata_and_topic_id(tmp_path, minimal_config_yaml):
    config = _multi_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeSmartClient(fail_on_rpc=True)
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        raw_handler = client.handlers[0][0]

        now = datetime.now(UTC)
        doc = types.Document(
            id=123,
            access_hash=456,
            file_reference=b"ref",
            date=now,
            mime_type="video/mp4",
            size=987654,
            dc_id=2,
            attributes=[
                types.DocumentAttributeFilename(file_name="demo.mp4"),
                types.DocumentAttributeVideo(duration=42, w=1280, h=720),
            ],
        )
        msg = types.Message(
            id=50,
            peer_id=types.PeerChannel(channel_id=5555),
            from_id=types.PeerUser(user_id=77),
            date=now,
            message="check @user https://example.com",
            reply_to=types.MessageReplyHeader(
                reply_to_msg_id=49, reply_to_top_id=12, forum_topic=True
            ),
            fwd_from=types.MessageFwdHeader(
                date=now, from_id=types.PeerChannel(channel_id=8888), channel_post=9
            ),
            via_bot_id=1010,
            grouped_id=321321,
            media=types.MessageMediaDocument(document=doc, spoiler=True),
            entities=[
                types.MessageEntityMention(offset=6, length=5),
                types.MessageEntityUrl(offset=12, length=19),
            ],
        )
        await raw_handler(types.UpdateNewChannelMessage(message=msg, pts=1, pts_count=1))
        await supervisor.drain()

        evts = supervisor.store.events()["events"]
        assert len(evts) == 1
        ev = evts[0]
        assert ev["kind"] == "message.new"
        assert ev["chat_id"] == -1005555
        assert ev["topic_id"] == 12
        assert ev["actor_id"] == 77
        p = ev["payload"]
        assert p["reply_to_msg_id"] == 49
        assert p["via_bot_id"] == 1010
        assert p["fwd_from"]["from_id"] == -1008888
        assert p["entities_summary"] == {"mention": 1, "url": 1}
        assert p["media"]["kind"] == "video"
        assert p["media"]["file_name"] == "demo.mp4"
        assert p["media"]["duration"] == 42
        assert p["media"]["size"] == 987654
        assert p["media"]["has_spoiler"] is True
        assert p["media"]["grouped_id"] == 321321
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_local_dm_delete_index_resolves_and_records_unresolved(tmp_path, minimal_config_yaml):
    config = _multi_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeSmartClient(fail_on_rpc=True)
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        raw_handler = client.handlers[0][0]

        dm_msg = types.UpdateNewMessage(
            message=types.Message(
                id=101,
                peer_id=types.PeerUser(user_id=4242),
                date=datetime.now(UTC),
                message="dm hello",
            ),
            pts=1,
            pts_count=1,
        )
        await raw_handler(dm_msg)

        # Delete known message 101 AND unknown message 999 -> 0 RPC!
        del_update = types.UpdateDeleteMessages(messages=[101, 999], pts=2, pts_count=2)
        await raw_handler(del_update)
        await supervisor.drain()

        deletes = supervisor.store.events(kinds=["message.deleted"])["events"]
        assert len(deletes) == 2
        by_mid = {e["message_id"]: e for e in deletes}
        assert by_mid[101]["chat_id"] == 4242
        assert by_mid[101]["payload"]["resolved_from_index"] is True
        assert by_mid[999]["chat_id"] is None
        assert by_mid[999]["payload"]["unresolved"] is True
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_raw_message_service_events(tmp_path, minimal_config_yaml):
    config = _multi_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeSmartClient(fail_on_rpc=True)
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        raw_handler = client.handlers[0][0]
        now = datetime.now(UTC)
        peer = types.PeerChannel(channel_id=7000)

        actions = [
            types.MessageActionChatAddUser(users=[11, 12]),
            types.MessageActionChatJoinedByLink(inviter_id=5),
            types.MessageActionChatJoinedByRequest(),
            types.MessageActionChatDeleteUser(user_id=12),
            types.MessageActionChatEditTitle(title="New Group Name"),
            types.MessageActionChatDeletePhoto(),
            types.MessageActionSetMessagesTTL(period=86400),
            types.MessageActionChannelMigrateFrom(title="Old", chat_id=123),
            types.MessageActionTopicCreate(title="Billing", icon_color=0x6FB9F0),
            types.MessageActionTopicEdit(title="Billing v2", closed=True, hidden=False),
            types.MessageActionPinMessage(),
        ]
        for idx, action in enumerate(actions, start=1):
            svc = types.MessageService(
                id=idx,
                peer_id=peer,
                from_id=types.PeerUser(user_id=5),
                date=now,
                action=action,
                reply_to=types.MessageReplyHeader(reply_to_msg_id=100, forum_topic=True),
            )
            await raw_handler(types.UpdateNewChannelMessage(message=svc, pts=idx, pts_count=1))
        await supervisor.drain()

        evts = supervisor.store.events()["events"]
        kinds = [e["kind"] for e in evts]
        assert kinds == [
            "member.added",
            "member.joined_by_link",
            "member.joined_by_request",
            "member.removed",
            "group.title_changed",
            "group.photo_changed",
            "group.ttl_changed",
            "group.migrated",
            "topic.created",
            "topic.edited",
            "message.pinned_service",
        ]
        assert evts[1]["payload"]["inviter_id"] == 5
        assert evts[8]["payload"]["title"] == "Billing"
        assert evts[9]["payload"]["closed"] is True
        assert evts[10]["payload"]["pinned_msg_id"] == 100
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_participant_updated_invite_attribution_and_self_admin_rights_changed(
    tmp_path, minimal_config_yaml
):
    config = _multi_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeSmartClient(self_id=9001, fail_on_rpc=True)
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        raw_handler = client.handlers[0][0]
        now = datetime.now(UTC)

        # 1. Another user joins via invite link -> invite attribution captured!
        invite_update = types.UpdateChannelParticipant(
            channel_id=8000,
            date=now,
            actor_id=50,
            user_id=50,
            qts=1,
            prev_participant=None,
            new_participant=types.ChannelParticipant(user_id=50, date=now),
            invite=types.ChatInviteExported(
                link="https://t.me/+secretlink",
                admin_id=9001,
                date=now,
                title="Planfix Onboarding",
                usage=3,
            ),
        )
        await raw_handler(invite_update)

        # 2. Our own account (self_id=9001) loses admin rights -> emits account.admin_rights_changed!
        demote_self = types.UpdateChannelParticipant(
            channel_id=8000,
            date=now,
            actor_id=1,
            user_id=9001,
            qts=2,
            prev_participant=types.ChannelParticipantAdmin(
                user_id=9001,
                promoted_by=1,
                date=now,
                admin_rights=types.ChatAdminRights(change_info=True, pin_messages=True),
            ),
            new_participant=types.ChannelParticipant(user_id=9001, date=now),
        )
        await raw_handler(demote_self)
        await supervisor.drain()

        evts = supervisor.store.events()["events"]
        assert [e["kind"] for e in evts] == [
            "participant.updated",
            "participant.updated",
            "account.admin_rights_changed",
        ]
        assert evts[0]["payload"]["invite"]["link"] == "https://t.me/+secretlink"
        assert evts[0]["payload"]["invite"]["title"] == "Planfix Onboarding"
        assert evts[2]["payload"]["lost_admin"] is True
        assert evts[2]["payload"]["user_id"] == 9001
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_join_requests_pins_reactions_read_state_notify_and_channel_gap(
    tmp_path, minimal_config_yaml
):
    config = _multi_config(minimal_config_yaml, tmp_path, account_names=["acc1"])
    client = _FakeSmartClient(fail_on_rpc=True)
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        raw_handler = client.handlers[0][0]
        peer = types.PeerChannel(channel_id=6000)

        updates = [
            types.UpdatePendingJoinRequests(
                peer=peer, requests_pending=2, recent_requesters=[111, 222]
            ),
            types.UpdatePinnedChannelMessages(
                channel_id=6000, messages=[10, 11], pts=1, pts_count=1, pinned=True
            ),
            types.UpdateMessageReactions(
                peer=peer,
                msg_id=10,
                top_msg_id=3,
                reactions=types.MessageReactions(
                    results=[
                        types.ReactionCount(
                            reaction=types.ReactionEmoji(emoticon="👍"), count=4
                        )
                    ]
                ),
            ),
            types.UpdateReadChannelInbox(
                channel_id=6000, max_id=25, still_unread_count=3, pts=5
            ),
            types.UpdateReadChannelOutbox(channel_id=6000, max_id=24),
            types.UpdateNotifySettings(
                peer=types.NotifyPeer(peer=peer),
                notify_settings=types.PeerNotifySettings(silent=True, mute_until=999999),
            ),
            types.UpdateChannelTooLong(channel_id=6000, pts=100),
        ]
        for upd in updates:
            await raw_handler(upd)
        await supervisor.drain()

        evts = supervisor.store.events()["events"]
        assert [e["kind"] for e in evts] == [
            "join_request.pending",
            "message.pinned",
            "message.reactions",
            "chat.read_inbox",
            "chat.read_outbox",
            "chat.notify_changed",
            "channel.gap",
        ]
        assert evts[0]["payload"]["requests_pending"] == 2
        assert evts[1]["payload"]["pinned"] is True
        assert evts[2]["payload"]["results"] == [{"reaction": "👍", "count": 4}]
        assert evts[3]["payload"]["still_unread_count"] == 3
        assert evts[5]["payload"]["silent"] is True
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_service_notices_777000_and_spambot_never_expose_codes(tmp_path, minimal_config_yaml):
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        watcher_overrides={"enable_fts": True},
    )
    client = _FakeSmartClient(fail_on_rpc=True)
    runtime = _FakeRuntime(config, {"acc1": client})
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db")
    await supervisor.start()
    try:
        await _wait_until(lambda: len(client.handlers) >= 1)
        raw_handler = client.handlers[0][0]
        now = datetime.now(UTC)

        login_code_msg = types.UpdateNewMessage(
            message=types.Message(
                id=1,
                peer_id=types.PeerUser(user_id=TELEGRAM_SERVICE_CHAT_ID),
                date=now,
                message="Login code: 54321. Do not give this code to anyone.",
            ),
            pts=1,
            pts_count=1,
        )
        spambot_msg = types.UpdateNewMessage(
            message=types.Message(
                id=2,
                peer_id=types.PeerUser(user_id=SPAMBOT_USER_ID),
                date=now,
                message="Your account has temporary limits.",
            ),
            pts=2,
            pts_count=1,
        )
        await raw_handler(login_code_msg)
        await raw_handler(spambot_msg)
        await supervisor.drain()

        evts = supervisor.store.events()["events"]
        svc_ev = next(e for e in evts if e["chat_id"] == TELEGRAM_SERVICE_CHAT_ID)
        assert svc_ev["payload"]["text"] is None
        assert svc_ev["payload"]["service_notice"] is True
        assert svc_ev["payload"]["notice_kind"] == "login_alert"
        # Login code must NOT be searchable via FTS5!
        assert supervisor.store.events(q="54321")["events"] == []

        spambot_msg_ev = next(
            e
            for e in evts
            if e["chat_id"] == SPAMBOT_USER_ID and e["kind"] == "message.new"
        )
        assert spambot_msg_ev["payload"]["text"] is None
        assert spambot_msg_ev["payload"]["spambot_notice"] is True
        assert supervisor.store.events(q="temporary limits")["events"] == []

        health_ev = next(e for e in evts if e["kind"] == "account.health")
        assert health_ev["chat_id"] == 0
        assert health_ev["payload"]["reason"] == "spambot_notice"
        assert health_ev["payload"]["source_chat_id"] == SPAMBOT_USER_ID
    finally:
        await supervisor.stop()


@pytest.mark.asyncio
async def test_passive_account_health_quarantines_alerts_and_stops_worker(
    tmp_path, minimal_config_yaml
):
    class FrozenRpcError(RuntimeError):
        message = "FROZEN_METHOD_INVALID"

    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        watcher_overrides={"mode": "multi_active", "poll_interval_seconds": 0.02},
    )
    client = _FakeSmartClient()
    runtime = _FakeRuntime(config, {"acc1": client})
    runtime.get_manager("acc1").get_client_error = FrozenRpcError("420 FROZEN_METHOD_INVALID")

    sink = _RecordingAlertSink()
    supervisor = WatcherSupervisor(
        config, runtime, tmp_path / "journal.db", alert_emitter=AlertEmitter([sink])
    )
    await supervisor.start()
    try:
        # Worker should quarantine, emit alert, emit account.health, and terminate cleanly (no retry loop!).
        await _wait_until(lambda: supervisor._worker_tasks["acc1"].done())
        assert "acc1" in runtime.quarantined
        assert runtime.quarantined["acc1"][0] == "account_frozen"
        assert RateGateStore(tmp_path / "journal.db", account_id="default").is_quarantined("acc1")

        status = supervisor.store.status()["watchers"]
        assert status[0]["status"] == "quarantined"
        assert status[0]["health_state"] == "frozen"

        health_events = supervisor.store.events(kinds=["account.health"])["events"]
        assert len(health_events) == 1
        assert health_events[0]["payload"]["health_state"] == "frozen"
        assert any(a.type.value == "account_frozen" for a in sink.events)
    finally:
        await supervisor.stop()


# =============================================================================
# Stage 3 — SQLite v2, Push (SSE + Webhooks), Consumer Cursors & MCP
# =============================================================================


def test_sqlite_v2_additive_migration_batch_retention_and_fts5(tmp_path):
    db_path = tmp_path / "legacy.db"
    # Create an old v1 watcher_events table with chat_id NOT NULL and no v2 columns.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE watcher_events (id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT UNIQUE NOT NULL, account_id TEXT NOT NULL, role TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, received_at TEXT NOT NULL)"
    )
    old_ts = (datetime.now(UTC) - timedelta(days=45)).isoformat()
    conn.execute(
        "INSERT INTO watcher_events(event_key,account_id,role,chat_id,message_id,kind,payload,received_at) VALUES('old1','default','watcher',10,1,'new','{\"text\":\"ancient\"}',?)",
        (old_ts,),
    )
    conn.commit()
    conn.close()

    # Open with v2 WatcherStore -> seamless additive migration!
    store = WatcherStore(
        db_path, retain=5, retain_days=30, enable_fts=True, retention_batch_size=10
    )
    e1 = store.append(
        "default", "watcher", -10010, 10, "message.new", {"text": "invoice alpha"}, topic_id=7
    )
    e2 = store.append(
        "default", "watcher", -10010, 11, "message.new", {"text": "invoice beta"}, topic_id=8
    )
    # 777000 is excluded from FTS5
    store.append(
        "default", "watcher", TELEGRAM_SERVICE_CHAT_ID, 12, "message.new", {"text": None, "service_notice": True}
    )

    # FTS5 search finds "beta"
    found = store.events(q="beta")["events"]
    assert [e["id"] for e in found] == [e2]

    # Batch retention didn't prune yet (batch size 10), then explicit prune removes 45-day-old row!
    assert len(store.events()["events"]) == 4
    removed = store.prune()
    assert removed == 1
    remaining_ids = [e["id"] for e in store.events()["events"]]
    assert e1 in remaining_ids and e2 in remaining_ids

    # Consumer cursor ack & resume
    store.ack_consumer("agent-1", e1, filters={"topic_id": 7})
    resumed = store.events(consumer_id="agent-1", after=None)["events"]
    assert all(e["id"] > e1 for e in resumed)


@pytest.mark.asyncio
async def test_http_rich_filters_consumers_and_sse_stream(tmp_path, minimal_config_yaml):
    config = load_config_from_text(minimal_config_yaml)
    config.watcher.enable_fts = True
    db_path = tmp_path / "http_watcher.db"
    app = create_app(config, database_path=db_path)
    headers = {"Authorization": f"Bearer {config.http.bearer_token}"}

    FolderMembershipCache(db_path, account_id="default").save({1: ("Clients", {500})}, time.time())
    store = WatcherStore(db_path, enable_fts=True)
    fp = access_fingerprint(config.telegram.access)
    id1 = store.append(
        "default", "watcher", -100500, 1, "member.added", {"users": [9]}, policy_fingerprint=fp, topic_id=2
    )
    id2 = store.append(
        "default", "watcher", -100500, 2, "message.new", {"text": "deploy done"}, policy_fingerprint=fp, topic_id=3
    )
    store.append(
        "default", "watcher", -100999, 3, "message.new", {"text": "other folder"}, policy_fingerprint=fp
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Prefix kind filter + folder filter + topic filter
        r = await client.get(
            "/watcher/events",
            params={"folder": "Clients", "kinds": "member.*", "topic_id": 2},
            headers=headers,
        )
        assert r.status_code == 200
        assert [e["id"] for e in r.json()["events"]] == [id1]

        # FTS query
        r_q = await client.get("/watcher/events", params={"q": "deploy"}, headers=headers)
        assert r_q.status_code == 200
        assert [e["id"] for e in r_q.json()["events"]] == [id2]

        # Consumer ack + resume
        r_ack = await client.post(
            "/watcher/consumers/planfix/ack",
            json={"last_event_id": id1},
            headers=headers,
        )
        assert r_ack.status_code == 200
        assert r_ack.json()["last_event_id"] == id1

        r_resumed = await client.get(
            "/watcher/events",
            params={"consumer_id": "planfix", "folder": "Clients"},
            headers=headers,
        )
        assert r_resumed.status_code == 200
        assert [e["id"] for e in r_resumed.json()["events"]] == [id2]

        # SSE stream with Last-Event-ID + live event push
        live_event = {
            "id": id2 + 10,
            "account_id": "default",
            "role": "watcher",
            "chat_id": -100500,
            "topic_id": 3,
            "message_id": 99,
            "kind": "message.new",
            "payload": {"text": "live sse"},
            "policy_fingerprint": fp,
            "is_duplicate": False,
        }

        async def publish_soon():
            await asyncio.sleep(0.05)
            app.state.watcher.event_bus.publish(live_event)

        pub_task = asyncio.create_task(publish_soon())
        sse_lines: list[str] = []
        async with client.stream(
            "GET",
            "/watcher/stream",
            params={"folder": "Clients", "max_events": 2, "heartbeat_seconds": 5.0},
            headers={**headers, "Last-Event-ID": str(id1)},
        ) as resp:
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                if line:
                    sse_lines.append(line)
        await pub_task

        data_frames = [
            json.loads(line.removeprefix("data: "))
            for line in sse_lines
            if line.startswith("data: ")
        ]
        assert [d["id"] for d in data_frames] == [id2, id2 + 10]
        assert data_frames[1]["payload"]["text"] == "live sse"


@pytest.mark.asyncio
async def test_transactional_outbox_webhooks_hmac_retries_dead_letter_and_replay(
    tmp_path, minimal_config_yaml
):
    config = load_config_from_text(minimal_config_yaml)
    wh = WatcherWebhookConfig(
        id="planfix-hook",
        url="https://hooks.example.test/tg",
        secret="super-secret-key",
        kinds=["member.*"],
        max_retries=1,
    )
    config.watcher.webhooks = [wh]
    db_path = tmp_path / "webhooks.db"
    store = WatcherStore(db_path)

    # Non-matching kind creates NO outbox row; matching kind creates 1 outbox row atomically.
    store.append("default", "watcher", -10050, 1, "message.new", {"text": "ignored"}, webhooks=[wh])
    ev_id = store.append(
        "default", "watcher", -10050, 2, "member.added", {"users": [7]}, webhooks=[wh]
    )
    deliveries = store.list_webhook_deliveries()
    assert len(deliveries) == 1
    assert deliveries[0]["event_id"] == ev_id
    assert deliveries[0]["status"] == "pending"

    # Simulate 2 failures -> retry then dead_letter, verifying HMAC signature header!
    captured: list[tuple[str, bytes, dict[str, str]]] = []
    responses = [
        SimpleNamespace(status_code=500),
        SimpleNamespace(status_code=502),
        SimpleNamespace(status_code=200),
    ]

    class _FakeHttp:
        async def post(self, url: str, *, content: bytes, headers: dict[str, str]):
            captured.append((url, content, headers))
            return responses.pop(0)

    dispatcher = WatcherWebhookDispatcher(store, [wh], http_client=_FakeHttp())
    now = time.time() + 1.0
    assert await dispatcher.dispatch_once(now=now) == 1
    d1 = store.list_webhook_deliveries()[0]
    assert d1["status"] == "retry"
    assert d1["attempts"] == 1

    # Verify HMAC-SHA256 signature and headers
    url, body, hdrs = captured[0]
    assert url == "https://hooks.example.test/tg"
    assert hdrs["X-Telegram-Assistant-Event-Id"] == str(ev_id)
    expected_sig = compute_webhook_signature(
        "super-secret-key", hdrs["X-Telegram-Assistant-Timestamp"], body
    )
    assert hdrs["X-Signature-256"] == expected_sig

    # Second attempt after backoff -> exceeds max_retries=1 -> dead_letter
    assert await dispatcher.dispatch_once(now=now + 5.0) == 1
    d2 = store.list_webhook_deliveries()[0]
    assert d2["status"] == "dead_letter"

    # Replay via HTTP API -> resets to pending -> third dispatch succeeds!
    app = create_app(config, database_path=db_path)
    auth_hdrs = {"Authorization": f"Bearer {config.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_list = await client.get(
            "/watcher/webhooks/deliveries", params={"status": "dead_letter"}, headers=auth_hdrs
        )
        assert r_list.status_code == 200
        assert len(r_list.json()["deliveries"]) == 1

        r_replay = await client.post(
            f"/watcher/webhooks/deliveries/{d2['id']}/replay", headers=auth_hdrs
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["status"] == "pending"

    assert await dispatcher.dispatch_once(now=time.time() + 1.0) == 1
    assert store.list_webhook_deliveries()[0]["status"] == "delivered"


@pytest.mark.asyncio
async def test_mcp_watcher_tools_standalone(tmp_path, minimal_config_yaml):
    config = load_config_from_text(minimal_config_yaml)
    db_path = tmp_path / "mcp_watcher.db"
    store = WatcherStore(db_path)
    store.set_status("watcher", "default", "running", health_state="healthy")
    fp = access_fingerprint(config.telegram.access)
    id1 = store.append(
        "default", "watcher", -100123, 1, "message.new", {"text": "hello mcp"}, policy_fingerprint=fp
    )
    id2 = store.append(
        "default", "watcher", -100123, 2, "topic.created", {"title": "Ops"}, policy_fingerprint=fp
    )

    state = SimpleNamespace(config=config, database_path=db_path, account_runtime=None)
    server = FastMCP("test-watcher")
    register_watcher_mcp_tools(server, lambda: state)

    status_tool = server._tool_manager.get_tool("telegram_watcher_status")
    events_tool = server._tool_manager.get_tool("telegram_watcher_events")
    ack_tool = server._tool_manager.get_tool("telegram_watcher_ack")
    assert status_tool is not None and events_tool is not None and ack_tool is not None

    status_res = await status_tool.run({})
    assert status_res["watchers"][0]["health_state"] == "healthy"

    evts_res = await events_tool.run({"kinds": ["topic.*"]})
    assert [e["id"] for e in evts_res["events"]] == [id2]

    ack_res = await ack_tool.run({"consumer_id": "mcp-agent", "last_event_id": id1})
    assert ack_res["last_event_id"] == id1

    after_ack = await events_tool.run({"consumer_id": "mcp-agent"})
    assert [e["id"] for e in after_ack["events"]] == [id2]


# =============================================================================
# Stage 4 — Multi-Active Mode + Cross-Account Deduplication
# =============================================================================


@pytest.mark.asyncio
async def test_multi_active_mode_and_cross_account_dedup(tmp_path, minimal_config_yaml):
    wh = WatcherWebhookConfig(id="dedup-hook", url="https://hooks.example.test/dedup")
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1", "acc2"],
        watcher_overrides={
            "mode": "multi_active",
            "accounts": ["acc1", "acc2"],
            "poll_interval_seconds": 0.02,
            "webhooks": [wh.model_dump()],
        },
    )
    clients = {"acc1": _FakeSmartClient(self_id=101), "acc2": _FakeSmartClient(self_id=202)}
    runtime = _FakeRuntime(config, clients)
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "multi.db")

    bus_queue = supervisor.event_bus.subscribe()
    await supervisor.start()
    try:
        await _wait_until(
            lambda: len(clients["acc1"].handlers) >= 1 and len(clients["acc2"].handlers) >= 1
        )
        raw1 = clients["acc1"].handlers[0][0]
        raw2 = clients["acc2"].handlers[0][0]
        now = datetime.now(UTC)

        # Same supergroup message seen by BOTH acc1 and acc2 within 60s!
        channel_upd = types.UpdateNewChannelMessage(
            message=types.Message(
                id=42,
                peer_id=types.PeerChannel(channel_id=999888),
                from_id=types.PeerUser(user_id=7),
                date=now,
                message="shared client group msg",
            ),
            pts=1,
            pts_count=1,
        )
        await raw1(channel_upd)
        await supervisor.drain("acc1")
        await raw2(channel_upd)
        await supervisor.drain("acc2")

        # Default events() returns ONLY 1 primary event with seen_by_accounts == ["acc1", "acc2"]!
        primary_evts = supervisor.store.events(chat_id=-100999888)["events"]
        assert len(primary_evts) == 1
        assert primary_evts[0]["seen_by_accounts"] == ["acc1", "acc2"]
        assert primary_evts[0]["is_duplicate"] is False

        # include_duplicates=True reveals both rows (secondary marked is_duplicate=True).
        all_evts = supervisor.store.events(chat_id=-100999888, include_duplicates=True)["events"]
        assert len(all_evts) == 2
        assert all_evts[1]["is_duplicate"] is True

        # Webhook outbox & SSE bus received ONLY 1 event (zero duplicate push!).
        assert len(supervisor.store.list_webhook_deliveries()) == 1
        assert bus_queue.qsize() == 1

        # DM events stay scoped by account_id (NOT deduplicated across accounts!).
        dm_upd = types.UpdateNewMessage(
            message=types.Message(
                id=1,
                peer_id=types.PeerUser(user_id=555),
                date=now,
                message="direct message",
            ),
            pts=1,
            pts_count=1,
        )
        await raw1(dm_upd)
        await raw2(dm_upd)
        await supervisor.drain()
        dm_evts = supervisor.store.events(chat_id=555)["events"]
        assert len(dm_evts) == 2
        assert {e["account_id"] for e in dm_evts} == {"acc1", "acc2"}
    finally:
        supervisor.event_bus.unsubscribe(bus_queue)
        await supervisor.stop()


@pytest.mark.asyncio
async def test_read_authorized_events_fails_closed_when_empty_and_folder_cache_missing(
    tmp_path, minimal_config_yaml
):
    from telegram_assistant.watcher import WatcherAccessUnavailable

    db_path = tmp_path / "empty_fail_closed.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        access_by_account={
            "acc1": {
                "rules": [{"folder": "VIP", "permission": "read"}],
                "folder_cache_ttl": 3600,
            }
        },
    )
    store = WatcherStore(db_path)
    # 0 events in store and NO FolderMembershipCache on disk -> must fail closed!
    with pytest.raises(WatcherAccessUnavailable):
        await read_authorized_events(store, config, None, local_only=True)

    app = create_app(config, database_path=db_path)
    headers = {"Authorization": f"Bearer {config.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_events = await client.get("/watcher/events", headers=headers)
        assert r_events.status_code == 503
        r_stream = await client.get("/watcher/stream", headers=headers)
        assert r_stream.status_code == 503


@pytest.mark.asyncio
async def test_read_authorized_events_paginates_past_unauthorized_rows(
    tmp_path, minimal_config_yaml
):
    db_path = tmp_path / "paginate.db"
    config = _multi_config(
        minimal_config_yaml,
        tmp_path,
        account_names=["acc1"],
        access_by_account={
            "acc1": {
                "rules": [{"folder": "VIP", "permission": "read"}],
                "folder_cache_ttl": 3600,
            }
        },
    )
    FolderMembershipCache(db_path, account_id="acc1").save({5: ("VIP", {777})}, time.time())
    store = WatcherStore(db_path)
    fp = access_fingerprint(config.accounts["acc1"].access)

    # First 3 events are in unauthorized chat -100888, next 3 in VIP chat -100777.
    denied_ids = [
        store.append("acc1", "watcher", -100888, i, "message.new", {"text": f"no{i}"}, policy_fingerprint=fp)
        for i in range(1, 4)
    ]
    vip_ids = [
        store.append("acc1", "watcher", -100777, i, "message.new", {"text": f"yes{i}"}, policy_fingerprint=fp)
        for i in range(10, 13)
    ]
    assert len(denied_ids) == 3

    page1 = await read_authorized_events(store, config, None, local_only=True, after=0, limit=2)
    assert [e["id"] for e in page1["events"]] == vip_ids[:2]
    assert page1["next_cursor"] == vip_ids[1]

    page2 = await read_authorized_events(
        store, config, None, local_only=True, after=page1["next_cursor"], limit=2
    )
    assert [e["id"] for e in page2["events"]] == vip_ids[2:]


@pytest.mark.asyncio
async def test_webhook_url_validation_live_url_orphaned_and_in_flight_guard(
    tmp_path, minimal_config_yaml
):
    from pydantic import ValidationError

    for bad_url in ("file:///etc/passwd", "ftp://example.com/hook", "https:///missing-host"):
        with pytest.raises(ValidationError):
            WatcherWebhookConfig(id="bad", url=bad_url)

    config = load_config_from_text(minimal_config_yaml)
    wh_active_v1 = WatcherWebhookConfig(
        id="active-hook",
        url="https://old.example.test/hook",
        kinds=["member.*"],
        batch_size=1,
    )
    wh_orphan = WatcherWebhookConfig(
        id="removed-hook",
        url="https://orphan.example.test/hook",
        kinds=["member.*"],
    )
    db_path = tmp_path / "webhook_hardening.db"
    store = WatcherStore(db_path)

    # Enqueue orphaned webhook delivery first, plus 2 active deliveries.
    store.append("default", "watcher", -10050, 1, "member.added", {"users": [1]}, webhooks=[wh_orphan])
    ev2 = store.append("default", "watcher", -10050, 2, "member.added", {"users": [2]}, webhooks=[wh_active_v1])
    ev3 = store.append("default", "watcher", -10050, 3, "member.added", {"users": [3]}, webhooks=[wh_active_v1])

    # Updated config has ONLY active-hook with a NEW URL and batch_size=1.
    wh_active_v2 = WatcherWebhookConfig(
        id="active-hook",
        url="https://new.example.test/hook",
        kinds=["member.*"],
        batch_size=1,
    )
    config.watcher.webhooks = [wh_active_v2]

    delivered_urls: list[tuple[str, str]] = []

    class _FakeHttp:
        async def post(self, url: str, *, content: bytes, headers: dict[str, str]):
            delivered_urls.append((url, headers["X-Telegram-Assistant-Event-Id"]))
            return SimpleNamespace(status_code=200)

    dispatcher = WatcherWebhookDispatcher(store, [wh_active_v2], http_client=_FakeHttp())
    # batch_size=1 -> delivers ev2 first, ignoring orphan delivery (no head-of-line blocking),
    # and sends to the NEW live URL instead of stale DB URL.
    assert await dispatcher.dispatch_once(now=time.time() + 1.0) == 1
    assert delivered_urls == [("https://new.example.test/hook", str(ev2))]
    assert await dispatcher.dispatch_once(now=time.time() + 1.0) == 1
    assert delivered_urls[1] == ("https://new.example.test/hook", str(ev3))

    # Simulate an in_flight row -> replay_webhook_delivery must refuse with ValueError / HTTP 409!
    active_deliveries = store.list_webhook_deliveries(webhook_id="active-hook")
    target_id = active_deliveries[0]["id"]
    with store._connection() as db:
        db.execute("UPDATE watcher_webhook_deliveries SET status='in_flight' WHERE id=?", (target_id,))
        db.commit()

    with pytest.raises(ValueError, match="in_flight"):
        store.replay_webhook_delivery(target_id)

    app = create_app(config, database_path=db_path)
    auth_hdrs = {"Authorization": f"Bearer {config.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_replay = await client.post(
            f"/watcher/webhooks/deliveries/{target_id}/replay", headers=auth_hdrs
        )
        assert r_replay.status_code == 409

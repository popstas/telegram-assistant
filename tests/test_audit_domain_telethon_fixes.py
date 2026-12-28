"""Regression tests for domain-layer and Telethon adapter audit fixes (items 1-16)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.bots import bind_bot_command
from telegram_assistant.bots.telethon_backend import TelethonBotBackend
from telegram_assistant.chats import (
    delete_chat,
    set_chat_settings,
    set_default_banned_rights,
    transfer_chat_ownership,
)
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.config.models import (
    AccessConfig,
    AccessRule,
    DefaultChatFolderConfig,
    TelegramConfig,
)
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.groups import (
    GroupCreateRequest,
    create_group,
)
from telegram_assistant.groups.telethon_backend import TelethonGroupBackend
from telegram_assistant.members import (
    BasicGroupUnsupportedError,
    BulkMemberAddRequest,
    BulkMemberItem,
    BulkMemberRemoveItem,
    BulkMemberRemoveRequest,
    MemberAlreadyPresentError,
    bulk_add_members,
    bulk_remove_members,
    restrict_member,
)
from telegram_assistant.members.telethon_backend import (
    TelethonMemberBackend,
    TelethonMemberListBackend,
    _classify_rpc_error,
)
from telegram_assistant.messages.pacing import PacedFloodWaitError
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.persistence import OperationStatus, OperationStore
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.errors import (
    AccountFrozenError,
    BudgetExceededError,
    PeerFloodAccountError,
    classify_account_safety_error,
    translate_flood_wait,
    translate_rpc_error,
)
from telegram_assistant.topics import (
    BulkTopicCreateRequest,
    BulkTopicItem,
    TopicCreateRequest,
    bulk_create_topics,
    create_topic,
)
from telegram_assistant.topics.telethon_backend import TelethonTopicBackend
from telegram_assistant.worker.queue import FloodWaitError, WorkerQueue


class _FakeAlertSink:
    def __init__(self) -> None:
        self.events: list[AlertEvent] = []

    async def emit(self, event: AlertEvent) -> None:
        self.events.append(event)


class _FakeResolver:
    def __init__(self, mapping: dict[str, int]) -> None:
        self._mapping = mapping

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        key = str(ref)
        if key not in self._mapping:
            raise ValueError(f"unknown entity {ref}")
        return ResolvedEntity(chat_id=self._mapping[key], title=key, kind="supergroup")


def _make_queue(store: OperationStore) -> WorkerQueue:
    async def _noop_sleep(_sec: float) -> None:
        return None

    return WorkerQueue(
        store,
        flood_wait_safety_margin_seconds=0.0,
        max_flood_wait_retries=3,
        sleep=_noop_sleep,
    )


# ---------------------------------------------------------------------------
# 1. Frozen account error classification with real Telethon RPC errors
# ---------------------------------------------------------------------------


def test_classify_real_telethon_frozen_errors() -> None:
    from telethon.errors import rpc_message_to_error
    from telethon.tl.types import RpcError

    err_method = rpc_message_to_error(RpcError(420, "FROZEN_METHOD_INVALID"), None)
    err_participant = rpc_message_to_error(
        RpcError(400, "FROZEN_PARTICIPANT_MISSING"), None
    )

    classified_method = classify_account_safety_error(err_method, account_id="acc1")
    classified_participant = classify_account_safety_error(
        err_participant, account_id="acc2"
    )

    assert isinstance(classified_method, AccountFrozenError)
    assert classified_method.account_id == "acc1"
    assert isinstance(classified_participant, AccountFrozenError)
    assert classified_participant.account_id == "acc2"

    # translate_rpc_error also translates both into AccountFrozenError
    assert isinstance(translate_rpc_error(err_method), AccountFrozenError)
    assert isinstance(translate_rpc_error(err_participant), AccountFrozenError)


# ---------------------------------------------------------------------------
# 2. Flood wait translation (no re-wrap + FloodPremiumWaitError + SlowModeWaitError)
# ---------------------------------------------------------------------------


def test_translate_flood_wait_real_telethon_variants_and_idempotence() -> None:
    from telethon.errors import rpc_message_to_error
    from telethon.tl.types import RpcError

    # Already-translated domain FloodWaitError / PacedFloodWaitError must not be re-wrapped
    domain_fw = FloodWaitError(12.0)
    assert translate_flood_wait(domain_fw) is domain_fw
    assert _classify_rpc_error(domain_fw) is domain_fw

    paced_fw = PacedFloodWaitError(
        10.0, retry_after_seconds=15.0, retry_at=9999.0, attempts=2
    )
    assert translate_flood_wait(paced_fw) is paced_fw
    assert _classify_rpc_error(paced_fw) is paced_fw

    # Real Telethon FloodPremiumWaitError and SlowModeWaitError
    premium_err = rpc_message_to_error(RpcError(420, "FLOOD_PREMIUM_WAIT_17"), None)
    slow_err = rpc_message_to_error(RpcError(420, "SLOWMODE_WAIT_25"), None)

    t_premium = translate_flood_wait(premium_err)
    t_slow = translate_flood_wait(slow_err)
    assert isinstance(t_premium, FloodWaitError)
    assert t_premium.seconds == pytest.approx(17.0)
    assert isinstance(t_slow, FloodWaitError)
    assert t_slow.seconds == pytest.approx(25.0)

    # _classify_rpc_error translates them too
    c_premium = _classify_rpc_error(premium_err)
    c_slow = _classify_rpc_error(slow_err)
    assert isinstance(c_premium, FloodWaitError)
    assert c_premium.seconds == pytest.approx(17.0)
    assert isinstance(c_slow, FloodWaitError)
    assert c_slow.seconds == pytest.approx(25.0)


# ---------------------------------------------------------------------------
# 3. Telethon rights-flag version guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rights_version_guard_filters_default_and_rejects_unsupported_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telethon.tl import types as tl_types

    class _OldAdminRights:
        def __init__(
            self,
            *,
            change_info: bool = False,
            post_messages: bool = False,
            edit_messages: bool = False,
            delete_messages: bool = False,
            ban_users: bool = False,
            invite_users: bool = False,
            pin_messages: bool = False,
            add_admins: bool = False,
            anonymous: bool = False,
            manage_call: bool = False,
            other: bool = False,
            manage_topics: bool = False,
        ) -> None:
            self.change_info = change_info
            self.manage_topics = manage_topics

    class _OldBannedRights:
        def __init__(
            self,
            *,
            until_date: Any = None,
            view_messages: bool = False,
            send_messages: bool = False,
            send_media: bool = False,
            send_stickers: bool = False,
            send_gifs: bool = False,
            send_games: bool = False,
            send_inline: bool = False,
            embed_links: bool = False,
            send_polls: bool = False,
            change_info: bool = False,
            invite_users: bool = False,
            pin_messages: bool = False,
            manage_topics: bool = False,
            send_photos: bool = False,
            send_videos: bool = False,
            send_roundvideos: bool = False,
            send_audios: bool = False,
            send_voices: bool = False,
            send_docs: bool = False,
            send_plain: bool = False,
        ) -> None:
            self.until_date = until_date
            self.send_messages = send_messages
            self.send_plain = send_plain
            self.pin_messages = pin_messages
            self.manage_topics = manage_topics

        def to_dict(self) -> dict[str, Any]:
            return {
                "_": "ChatBannedRights",
                "pin_messages": self.pin_messages,
                "manage_topics": self.manage_topics,
            }

    monkeypatch.setattr(tl_types, "ChatAdminRights", _OldAdminRights)
    monkeypatch.setattr(tl_types, "ChatBannedRights", _OldBannedRights)

    class _Client:
        def __init__(self) -> None:
            self.reqs: list[Any] = []

        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, int) and ref < 0:
                return tl_types.InputPeerChannel(channel_id=abs(ref), access_hash=1)
            return tl_types.InputPeerUser(user_id=77, access_hash=2)

        async def __call__(self, req: Any) -> Any:
            self.reqs.append(req)
            if type(req).__name__ == "GetFullChannelRequest":
                return SimpleNamespace(
                    full_chat=SimpleNamespace(id=500),
                    chats=[SimpleNamespace(id=500, default_banned_rights=None)],
                )
            return True

    client = _Client()

    # Members promote: default False for unsupported `manage_welcome_messages` succeeds
    member_be = TelethonMemberBackend(client)
    await member_be.promote_admin(chat_id=-100500, user="@alice")
    # Explicit True for unsupported flag raises ValueError (not TypeError)
    with pytest.raises(ValueError, match="manage_welcome_messages"):
        await member_be.promote_admin(
            chat_id=-100500, user="@alice", manage_welcome_messages=True
        )

    # Members restrict: default False for unsupported `send_reactions` succeeds
    await member_be.restrict_member(chat_id=-100500, user="@alice")
    with pytest.raises(ValueError, match="send_reactions"):
        await member_be.restrict_member(
            chat_id=-100500, user="@alice", send_reactions=True
        )

    # Bots promote: default succeeds, explicit unsupported raises ValueError
    bot_be = TelethonBotBackend(client)
    await bot_be.promote_admin(chat_id=-100500, user="@helper_bot")
    with pytest.raises(ValueError, match="post_stories"):
        await bot_be.promote_admin(
            chat_id=-100500, user="@helper_bot", post_stories=True
        )

    # Groups promote: default succeeds, explicit unsupported raises ValueError
    group_be = TelethonGroupBackend(client)
    await group_be.promote_admin(chat_id=-100500, user="@alice")
    with pytest.raises(ValueError, match="manage_ranks"):
        await group_be.promote_admin(
            chat_id=-100500, user="@alice", manage_ranks=True
        )

    # Chats default-rights: explicitly requesting unsupported flag raises ValueError
    chat_be = TelethonChatManageBackend(client)
    with pytest.raises(ValueError, match="edit_rank"):
        await set_default_banned_rights(
            -100500, backend=chat_be, allow_edit_rank=True
        )


# ---------------------------------------------------------------------------
# 4. groups create set_default_permissions preserves existing default_banned_rights
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_set_default_permissions_preserves_change_info_and_other_flags() -> None:
    from telethon.tl import functions, types

    existing = types.ChatBannedRights(
        until_date=None,
        change_info=True,
        invite_users=True,
        send_polls=True,
        manage_topics=True,
        pin_messages=True,
    )

    class _Client:
        def __init__(self, current: Any) -> None:
            self._current = current
            self.reqs: list[Any] = []

        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=500, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            self.reqs.append(req)
            if isinstance(req, functions.channels.GetFullChannelRequest):
                return SimpleNamespace(
                    full_chat=SimpleNamespace(id=500),
                    chats=[SimpleNamespace(id=500, default_banned_rights=self._current)],
                )
            return True

    # Case A: existing default_banned_rights present -> preserve change_info/invite_users/send_polls
    client_existing = _Client(existing)
    backend = TelethonGroupBackend(client_existing)
    await backend.set_default_permissions(
        chat_id=-100500, allow_create_topics=True, allow_pin_messages=True
    )
    assert isinstance(client_existing.reqs[0], functions.channels.GetFullChannelRequest)
    edit_req = client_existing.reqs[1]
    assert isinstance(edit_req, functions.messages.EditChatDefaultBannedRightsRequest)
    assert edit_req.banned_rights.change_info is True
    assert edit_req.banned_rights.invite_users is True
    assert edit_req.banned_rights.send_polls is True
    assert edit_req.banned_rights.manage_topics is False
    assert edit_req.banned_rights.pin_messages is False

    # Case B: current default_banned_rights is None -> fall back to change_info=True
    client_none = _Client(None)
    backend_none = TelethonGroupBackend(client_none)
    await backend_none.set_default_permissions(
        chat_id=-100500, allow_create_topics=False, allow_pin_messages=True
    )
    edit_req_none = client_none.reqs[1]
    assert edit_req_none.banned_rights.change_info is True
    assert edit_req_none.banned_rights.manage_topics is True
    assert edit_req_none.banned_rights.pin_messages is False


# ---------------------------------------------------------------------------
# 5. chats delete requires AccessLevel.DELETE (not WRITE)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_chat_requires_delete_access_level() -> None:
    called: list[int] = []

    class _FakeBackend:
        async def delete_chat(self, *, chat_id: int) -> None:
            called.append(chat_id)

    write_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read", "write"])])
    )
    delete_allowed = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["delete"])])
    )

    with pytest.raises(AccessDenied):
        await delete_chat(
            -100500, force=True, backend=_FakeBackend(), authorizer=write_only  # type: ignore[arg-type]
        )
    with pytest.raises(AccessDenied):
        await delete_chat(
            -100500,
            force=False,
            dry_run=True,
            backend=_FakeBackend(),  # type: ignore[arg-type]
            authorizer=write_only,
        )
    assert called == []

    res = await delete_chat(
        -100500, force=True, backend=_FakeBackend(), authorizer=delete_allowed  # type: ignore[arg-type]
    )
    assert not isinstance(res, dict)
    assert res.deleted is True
    assert called == [-100500]


# ---------------------------------------------------------------------------
# 6. bulk_add_members & bulk_remove_members propagate FloodWaitError / BudgetExceededError
#    and route promote_admin / unban_member through pacer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bulk_add_promote_propagates_flood_wait_and_uses_pacer(
    tmp_path: Path,
) -> None:
    store = OperationStore(tmp_path / "ops.db")
    queue = _make_queue(store)

    class _RecordingPacer:
        def __init__(self) -> None:
            self.keys: list[str] = []

        async def run(self, key: str, op: Any) -> Any:
            self.keys.append(key)
            return await op()

    class _FlakyPromoteBackend:
        def __init__(self) -> None:
            self.add_calls = 0
            self.promote_calls = 0

        async def add_member(self, *, chat_id: int, user: str) -> None:
            self.add_calls += 1
            if self.add_calls > 1:
                raise MemberAlreadyPresentError("already in chat")

        async def promote_admin(self, *, chat_id: int, user: str, **kwargs: Any) -> None:
            self.promote_calls += 1
            if self.promote_calls == 1:
                raise FloodWaitError(1.0)

    backend = _FlakyPromoteBackend()
    pacer = _RecordingPacer()
    res, op = await bulk_add_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-100500,
            items=(BulkMemberItem(user="@alice", role="admin"),),
            operation_id="op-bulk-promote-fw",
        ),
        pacer=pacer,  # type: ignore[arg-type]
        account_id="acc1",
    )
    # WorkerQueue retried the item after FloodWaitError on promote_admin -> succeeded!
    assert op.status is OperationStatus.COMPLETED
    assert res.failed == 0
    assert backend.promote_calls == 2
    assert len(pacer.keys) == 4  # 2x add_member + 2x promote_admin

    # BudgetExceededError on promote_admin aborts cleanly (not wrapped into RuntimeError)
    class _BudgetPromoteBackend:
        async def add_member(self, *, chat_id: int, user: str) -> None:
            return None

        async def promote_admin(self, *, chat_id: int, user: str, **kwargs: Any) -> None:
            raise BudgetExceededError(
                scope="member_mod:acc1", window="hourly", limit=1, retry_after_seconds=60.0
            )

    with pytest.raises(BudgetExceededError):
        await bulk_add_members(
            backend=_BudgetPromoteBackend(),
            store=store,
            queue=queue,
            request=BulkMemberAddRequest(
                telegram_chat_id=-100500,
                items=(
                    BulkMemberItem(user="@bob", role="admin"),
                    BulkMemberItem(user="@carol", role="admin"),
                ),
                operation_id="op-bulk-promote-budget",
            ),
        )


@pytest.mark.asyncio
async def test_bulk_remove_unban_propagates_flood_wait_and_uses_pacer(
    tmp_path: Path,
) -> None:
    store = OperationStore(tmp_path / "ops.db")
    queue = _make_queue(store)

    class _RecordingPacer:
        def __init__(self) -> None:
            self.keys: list[str] = []

        async def run(self, key: str, op: Any) -> Any:
            self.keys.append(key)
            return await op()

    class _FlakyUnbanBackend:
        def __init__(self) -> None:
            self.ban_calls = 0
            self.unban_calls = 0

        async def ban_member(self, *, chat_id: int, user: str) -> None:
            self.ban_calls += 1

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            self.unban_calls += 1
            if self.unban_calls == 1:
                raise FloodWaitError(1.0)

    backend = _FlakyUnbanBackend()
    pacer = _RecordingPacer()
    res, op = await bulk_remove_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-100500,
            items=(BulkMemberRemoveItem(user="@alice"),),
            mode="ban_unban",
            operation_id="op-bulk-unban-fw",
        ),
        pacer=pacer,  # type: ignore[arg-type]
        account_id="acc1",
    )
    assert op.status is OperationStatus.COMPLETED
    assert res.removed == 1
    assert backend.ban_calls == 1
    assert backend.unban_calls == 2
    assert pacer.keys == ["member_remove:acc1", "member_mod:acc1", "member_mod:acc1"]

    # BudgetExceededError on unban_member aborts cleanly
    class _BudgetUnbanBackend:
        async def ban_member(self, *, chat_id: int, user: str) -> None:
            return None

        async def unban_member(self, *, chat_id: int, user: str) -> None:
            raise BudgetExceededError(
                scope="member_mod:acc1", window="hourly", limit=1, retry_after_seconds=60.0
            )

    with pytest.raises(BudgetExceededError):
        await bulk_remove_members(
            backend=_BudgetUnbanBackend(),
            store=store,
            queue=queue,
            request=BulkMemberRemoveRequest(
                telegram_chat_id=-100500,
                items=(
                    BulkMemberRemoveItem(user="@bob"),
                    BulkMemberRemoveItem(user="@carol"),
                ),
                mode="ban_unban",
                operation_id="op-bulk-unban-budget",
            ),
        )


# ---------------------------------------------------------------------------
# 7. transfer_chat_ownership coerces numeric string user_ref to int
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transfer_ownership_coerces_numeric_string_user_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telethon.tl import functions, types

    seen_refs: list[Any] = []

    class _Client:
        async def get_input_entity(self, target: Any) -> Any:
            seen_refs.append(target)
            if target == -100500:
                return types.InputPeerChannel(channel_id=500, access_hash=1)
            if isinstance(target, int) and target == 123456789:
                return types.InputPeerUser(user_id=123456789, access_hash=2)
            raise ValueError(f"unexpected target type={type(target).__name__} val={target!r}")

        async def get_entity(self, target: Any) -> Any:
            return SimpleNamespace(id=123456789, username="new_owner", bot=False)

        async def __call__(self, req: Any) -> Any:
            if isinstance(req, functions.account.GetPasswordRequest):
                return SimpleNamespace(has_password=True, srp_id=1)
            return True

    fake_srp = types.InputCheckPasswordSRP(srp_id=1, A=b"a", M1=b"m")
    monkeypatch.setattr("telethon.password.compute_check", lambda _i, _p: fake_srp)

    backend = TelethonChatManageBackend(_Client())

    # Service layer coerces "123456789" -> int(123456789)
    res = await transfer_chat_ownership(
        -100500,
        "123456789",
        password="pw",
        force=True,
        backend=backend,
    )
    assert not isinstance(res, dict)
    assert res.user_ref == 123456789
    assert res.new_owner_id == 123456789
    assert 123456789 in seen_refs

    # Negative / zero digit strings rejected
    with pytest.raises(ValueError, match="positive integer"):
        await transfer_chat_ownership(
            -100500, "0", password="pw", force=True, backend=backend
        )
    with pytest.raises(ValueError, match="positive integer"):
        await transfer_chat_ownership(
            -100500, "-5", password="pw", force=True, backend=backend
        )

    # Direct backend call with digit string also coerces to int
    seen_refs.clear()
    await backend.transfer_ownership(
        chat_id=-100500, user_ref="123456789", password="pw"
    )
    assert any(isinstance(r, int) and r == 123456789 for r in seen_refs)


# ---------------------------------------------------------------------------
# 8. restrict_member granular Layer 152+ defaults inherit send_messages / send_media
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restrict_member_granular_flags_inherit_and_override() -> None:
    from telethon.tl import functions, types

    reqs: list[Any] = []

    class _Client:
        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, int) and ref < 0:
                return types.InputPeerChannel(channel_id=abs(ref), access_hash=1)
            return types.InputPeerUser(user_id=77, access_hash=2)

        async def __call__(self, req: Any) -> Any:
            reqs.append(req)
            return True

    backend = TelethonMemberBackend(_Client())

    # Default mute: send_messages=True, send_media=True -> send_plain & 6 media flags all True!
    res = await restrict_member(backend=backend, chat_id=-100500, user="@alice")
    req = reqs[-1]
    assert isinstance(req, functions.channels.EditBannedRequest)
    assert res.details["send_plain"] is True
    assert req.banned_rights.send_plain is True
    for flag in (
        "send_photos",
        "send_videos",
        "send_roundvideos",
        "send_audios",
        "send_voices",
        "send_docs",
    ):
        assert res.details[flag] is True
        assert getattr(req.banned_rights, flag) is True

    # Allow messages & media, override only send_photos=True and send_plain=True
    res2 = await restrict_member(
        backend=backend,
        chat_id=-100500,
        user="@alice",
        send_messages=False,
        send_media=False,
        send_photos=True,
        send_plain=True,
    )
    req2 = reqs[-1]
    assert res2.details["send_plain"] is True
    assert req2.banned_rights.send_plain is True
    assert res2.details["send_photos"] is True
    assert req2.banned_rights.send_photos is True
    for flag in ("send_videos", "send_roundvideos", "send_audios", "send_voices", "send_docs"):
        assert res2.details[flag] is False
        assert getattr(req2.banned_rights, flag) is False

    # Mute messages & media, explicitly override send_plain=False and send_docs=False
    res3 = await restrict_member(
        backend=backend,
        chat_id=-100500,
        user="@alice",
        send_messages=True,
        send_media=True,
        send_plain=False,
        send_docs=False,
    )
    req3 = reqs[-1]
    assert res3.details["send_plain"] is False
    assert req3.banned_rights.send_plain is False
    assert res3.details["send_docs"] is False
    assert req3.banned_rights.send_docs is False
    assert req3.banned_rights.send_photos is True


# ---------------------------------------------------------------------------
# 9. set_chat_settings(discussion_group=...) checks WRITE on target supergroup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_chat_settings_discussion_group_requires_write_on_target() -> None:
    calls: list[tuple[int, Any]] = []

    class _FakeBackend:
        async def set_discussion_group(
            self, *, chat_id: int, group_ref: str | int | None
        ) -> None:
            calls.append((chat_id, group_ref))

    resolver = _FakeResolver(
        {"@disc_group": 999, "-100500": 500, "-100999": 999, "500": 500, "999": 999}
    )
    # Authorizer allows WRITE on channel 500 (-100500) ONLY, NOT on supergroup 999 (-100999)
    only_channel = Authorizer(
        AccessConfig(
            rules=[AccessRule(chat=-100500, permissions=["read", "write"])]
        ),
        resolver=resolver,  # type: ignore[arg-type]
    )
    both_allowed = Authorizer(
        AccessConfig(
            rules=[
                AccessRule(chat=-100500, permissions=["read", "write"]),
                AccessRule(chat=-100999, permissions=["read", "write"]),
            ]
        ),
        resolver=resolver,  # type: ignore[arg-type]
    )

    # Denied specifically on discussion_group (live and dry_run)
    with pytest.raises(AccessDenied) as exc_num:
        await set_chat_settings(
            -100500,
            backend=_FakeBackend(),  # type: ignore[arg-type]
            discussion_group=-100999,
            authorizer=only_channel,
        )
    assert exc_num.value.chat_ref == -100999

    with pytest.raises(AccessDenied) as exc_dry:
        await set_chat_settings(
            -100500,
            backend=_FakeBackend(),  # type: ignore[arg-type]
            discussion_group="@disc_group",
            dry_run=True,
            authorizer=only_channel,
            resolver=resolver,  # type: ignore[arg-type]
        )
    assert exc_dry.value.chat_ref == 999
    assert calls == []

    # Allowed when both have WRITE
    res = await set_chat_settings(
        -100500,
        backend=_FakeBackend(),  # type: ignore[arg-type]
        discussion_group="@disc_group",
        authorizer=both_allowed,
        resolver=resolver,  # type: ignore[arg-type]
    )
    assert not isinstance(res, dict)
    assert calls == [(-100500, 999)]


# ---------------------------------------------------------------------------
# 10. topics safety error propagation & bulk abort
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_topics_safety_error_propagates_and_aborts_bulk(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "ops.db")
    queue = _make_queue(store)
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()

    # Single create_topic: AccountSafetyError from send_message must NOT be swallowed
    class _SendSafetyTopicBackend:
        async def create_topic(self, *, chat_id: int, name: str) -> int:
            return 42

        async def send_message(
            self, *, chat_id: int, text: str, topic_id: int | None = None
        ) -> int:
            raise AccountFrozenError("FROZEN_METHOD_INVALID", account_id="acc_single")

    with pytest.raises(AccountFrozenError):
        await create_topic(
            backend=_SendSafetyTopicBackend(),  # type: ignore[arg-type]
            store=store,
            request=TopicCreateRequest(telegram_chat_id=-100500, topic_name="Topic A"),
            rate_gate=rate_gate,
            alert_sink=alerts,
        )
    assert rate_gate.is_quarantined("acc_single") is True
    assert len(alerts.events) == 1
    assert alerts.events[0].type is AlertType.ACCOUNT_FROZEN

    # bulk_create_topics: AccountSafetyError on 2nd item aborts 3rd & 4th items cleanly
    created_names: list[str] = []

    class _BulkSafetyTopicBackend:
        async def create_topic(self, *, chat_id: int, name: str) -> int:
            if name == "Second":
                raise PeerFloodAccountError(
                    "PEER_FLOOD", account_id="acc_bulk", quarantine_seconds=3600
                )
            created_names.append(name)
            return len(created_names) + 10

        async def send_message(
            self, *, chat_id: int, text: str, topic_id: int | None = None
        ) -> int:
            return 100

    alerts_bulk = _FakeAlertSink()
    with pytest.raises(PeerFloodAccountError):
        await bulk_create_topics(
            backend=_BulkSafetyTopicBackend(),  # type: ignore[arg-type]
            store=store,
            queue=queue,
            request=BulkTopicCreateRequest(
                telegram_chat_id=-100500,
                items=(
                    BulkTopicItem(topic_name="First"),
                    BulkTopicItem(topic_name="Second"),
                    BulkTopicItem(topic_name="Third"),
                    BulkTopicItem(topic_name="Fourth"),
                ),
                continue_on_error=True,
                operation_id="op-bulk-topics-safety",
            ),
            rate_gate=rate_gate,
            alert_sink=alerts_bulk,
        )

    assert created_names == ["First"]
    op = store.find_by_idempotency_key("topic_bulk_create:id=op-bulk-topics-safety")
    assert op is not None and op.status is OperationStatus.NEEDS_REVIEW
    assert rate_gate.is_quarantined("acc_bulk") is True
    assert len(alerts_bulk.events) == 1
    assert alerts_bulk.events[0].type is AlertType.ACCOUNT_PEER_FLOOD


# ---------------------------------------------------------------------------
# 11. TelethonTopicBackend.list_topics pagination (msg_dates, short pages, dedup)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_topics_pagination_uses_msg_dates_handles_short_pages_and_dedups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from telegram_assistant.topics import telethon_backend as topics_tb

    class _FakeGetTopicsReq:
        def __init__(
            self,
            *,
            peer: Any,
            offset_date: Any,
            offset_id: int,
            offset_topic: int,
            limit: int,
            q: str | None = None,
        ) -> None:
            self.peer = peer
            self.offset_date = offset_date
            self.offset_id = offset_id
            self.offset_topic = offset_topic
            self.limit = limit
            self.q = q

    monkeypatch.setattr(
        topics_tb,
        "_import_forum_request",
        lambda name: _FakeGetTopicsReq if name == "GetForumTopicsRequest" else None,
    )

    dt_topic_create = datetime(2025, 1, 1, tzinfo=UTC)
    dt_top_msg_1 = datetime(2026, 5, 10, tzinfo=UTC)
    dt_top_msg_2 = datetime(2026, 5, 1, tzinfo=UTC)

    # Server returns short pages (2 items per call even though batch_limit=100)
    # with an overlapping duplicate topic_id=2 on page 2, and count=3.
    t1 = SimpleNamespace(id=1, title="Alpha", top_message=101, date=dt_topic_create)
    t2 = SimpleNamespace(id=2, title="Beta", top_message=102, date=dt_topic_create)
    t3 = SimpleNamespace(id=3, title="Gamma", top_message=103, date=dt_topic_create)

    pages = [
        SimpleNamespace(
            count=3,
            order_by_create_date=False,
            topics=[t1, t2],
            messages=[
                SimpleNamespace(id=101, date=dt_top_msg_1),
                SimpleNamespace(id=102, date=dt_top_msg_2),
            ],
        ),
        SimpleNamespace(
            count=3,
            order_by_create_date=False,
            topics=[t2, t3],  # duplicate t2 + new t3
            messages=[
                SimpleNamespace(id=102, date=dt_top_msg_2),
                SimpleNamespace(id=103, date=dt_top_msg_2),
            ],
        ),
    ]

    sent: list[_FakeGetTopicsReq] = []

    class _Client:
        async def get_input_entity(self, chat_id: int) -> Any:
            return SimpleNamespace(channel_id=abs(chat_id))

        async def __call__(self, req: Any) -> Any:
            sent.append(req)
            idx = len(sent) - 1
            if idx < len(pages):
                return pages[idx]
            return SimpleNamespace(count=3, topics=[], messages=[])

    backend = TelethonTopicBackend(_Client())
    result = await backend.list_topics(chat_id=-100500)

    assert [t.topic_id for t in result] == [1, 2, 3]
    assert len(sent) == 2
    # Page 2 offset_date MUST come from msg_dates[102] (dt_top_msg_2), not t2.date (dt_topic_create)!
    assert sent[1].offset_id == 102
    assert sent[1].offset_topic == 2
    assert sent[1].offset_date == dt_top_msg_2

    # When order_by_create_date=True, offset_date MUST come from last.date
    sent2: list[_FakeGetTopicsReq] = []
    pages_create = [
        SimpleNamespace(
            count=2,
            order_by_create_date=True,
            topics=[t1],
            messages=[SimpleNamespace(id=101, date=dt_top_msg_1)],
        ),
        SimpleNamespace(
            count=2,
            order_by_create_date=True,
            topics=[t2],
            messages=[SimpleNamespace(id=102, date=dt_top_msg_2)],
        ),
    ]

    class _ClientCreateOrder:
        async def get_input_entity(self, chat_id: int) -> Any:
            return SimpleNamespace(channel_id=abs(chat_id))

        async def __call__(self, req: Any) -> Any:
            sent2.append(req)
            return pages_create[len(sent2) - 1]

    res_create = await TelethonTopicBackend(_ClientCreateOrder()).list_topics(chat_id=-100500)
    assert [t.topic_id for t in res_create] == [1, 2]
    assert sent2[1].offset_date == dt_topic_create


# ---------------------------------------------------------------------------
# 12. basic_group / non-channel guards in chat_exists and TelethonChatManageBackend
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_chat_exists_handles_basic_group_and_chat_forbidden() -> None:
    from telethon.errors import ChatForbiddenError
    from telethon.tl import functions, types

    reqs: list[Any] = []

    class _Client:
        def __init__(self, *, forbidden: bool = False) -> None:
            self._forbidden = forbidden

        async def get_input_entity(self, chat_id: int) -> Any:
            return types.InputPeerChat(chat_id=999)

        async def __call__(self, req: Any) -> Any:
            reqs.append(req)
            if self._forbidden:
                raise ChatForbiddenError(req)
            return SimpleNamespace(full_chat=SimpleNamespace(id=999))

    assert await TelethonGroupBackend(_Client()).chat_exists(chat_id=-999) is True
    assert isinstance(reqs[-1], functions.messages.GetFullChatRequest)
    assert reqs[-1].chat_id == 999

    assert (
        await TelethonGroupBackend(_Client(forbidden=True)).chat_exists(chat_id=-999)
        is False
    )


@pytest.mark.asyncio
async def test_chat_manage_backend_guards_channel_only_rpcs_and_leave_on_user() -> None:
    from telethon.tl import types

    class _Client:
        async def get_input_entity(self, chat_id: int) -> Any:
            if chat_id == -999:
                return types.InputPeerChat(chat_id=999)
            if chat_id == 777:
                return types.InputPeerUser(user_id=777, access_hash=1)
            return types.InputPeerSelf()

        async def __call__(self, req: Any) -> Any:
            raise AssertionError(f"RPC should not be sent: {req!r}")

    backend = TelethonChatManageBackend(_Client())

    channel_only_calls = [
        lambda cid: backend.set_slowmode(chat_id=cid, seconds=10),
        lambda cid: backend.set_hidden_prehistory(chat_id=cid, enabled=True),
        lambda cid: backend.set_participants_hidden(chat_id=cid, enabled=True),
        lambda cid: backend.set_antispam(chat_id=cid, enabled=True),
        lambda cid: backend.set_join_to_send(chat_id=cid, enabled=True),
        lambda cid: backend.set_join_request(chat_id=cid, enabled=True),
        lambda cid: backend.set_forum_enabled(chat_id=cid, enabled=True),
        lambda cid: backend.set_view_forum_as_messages(chat_id=cid, enabled=True),
    ]

    for call in channel_only_calls:
        with pytest.raises(BasicGroupUnsupportedError):
            await call(-999)
        with pytest.raises(ValueError):
            await call(777)
        with pytest.raises(ValueError):
            await call(1)

    # leave_chat rejects InputPeerUser and InputPeerSelf with ValueError
    with pytest.raises(ValueError):
        await backend.leave_chat(chat_id=777)
    with pytest.raises(ValueError):
        await backend.leave_chat(chat_id=1)


# ---------------------------------------------------------------------------
# 13. groups._execute_create handles MemberAlreadyPresentError and still promotes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_group_already_present_admin_is_still_promoted(
    tmp_path: Path,
) -> None:
    store = OperationStore(tmp_path / "ops.db")

    class _AlreadyPresentGroupBackend:
        def __init__(self) -> None:
            self.promoted: list[str] = []

        async def create_supergroup(
            self, *, title: str, about: str | None, enable_topics: bool
        ) -> int:
            return -100555

        async def set_default_permissions(
            self, *, chat_id: int, allow_create_topics: bool, allow_pin_messages: bool
        ) -> None:
            return None

        async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
            return None

        async def add_member(self, *, chat_id: int, user: str) -> None:
            if user == "@existing_admin":
                raise MemberAlreadyPresentError("already in chat")

        async def promote_admin(
            self, *, chat_id: int, user: str, add_admins: bool = False, rank: str = "admin"
        ) -> None:
            self.promoted.append(user)

        async def create_invite_link(self, *, chat_id: int) -> str:
            return "https://t.me/+test"

    backend = _AlreadyPresentGroupBackend()
    cfg = TelegramConfig(
        api_id=1,
        api_hash="hash",
        session_path=str(tmp_path / "test.session"),
        default_chat_folder=DefaultChatFolderConfig(folder_name="Work"),
        reserve_admins=[],
        reserve_members=[],
    )
    res, op = await create_group(
        backend=backend,  # type: ignore[arg-type]
        folder_backend=None,
        store=store,
        config=cfg,
        plugins=PluginRegistry(),
        request=GroupCreateRequest(
            title="Already Present Group",
            admins=("@existing_admin",),
            skip_folder=True,
        ),
    )
    assert op.status is OperationStatus.COMPLETED
    assert "@existing_admin" in res.members_added
    assert "@existing_admin" in res.admins_promoted
    assert backend.promoted == ["@existing_admin"]


# ---------------------------------------------------------------------------
# 14. TelethonMemberListBackend.get_participant for InputPeerSelf on basic groups
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_list_get_participant_input_peer_self_on_basic_group() -> None:
    from telethon.tl import functions, types

    class _Client:
        async def get_input_entity(self, ref: Any) -> Any:
            if ref == -999:
                return types.InputPeerChat(chat_id=999)
            return types.InputPeerSelf()

        async def get_me(self) -> Any:
            return SimpleNamespace(id=4242, username="my_account")

        async def __call__(self, req: Any) -> Any:
            assert isinstance(req, functions.messages.GetFullChatRequest)
            return SimpleNamespace(
                full_chat=SimpleNamespace(
                    participants=SimpleNamespace(
                        participants=[
                            types.ChatParticipantCreator(user_id=4242),
                        ]
                    )
                ),
                users=[
                    SimpleNamespace(
                        id=4242,
                        username="my_account",
                        first_name="Self",
                        last_name=None,
                        bot=False,
                    )
                ],
            )

    backend = TelethonMemberListBackend(_Client())
    participant = await backend.get_participant(chat_id=-999, user="@my_account")
    assert participant is not None
    assert participant.user_id == 4242
    assert participant.role == "creator"


# ---------------------------------------------------------------------------
# 15. bind_bot_command numeric bot_ref matching & sender_id in get_recent_messages
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bind_bot_command_matches_numeric_bot_ref_via_sender_id() -> None:
    from telethon.tl import types

    async def _noop_sleep(_sec: float) -> None:
        return None

    class _Client:
        async def get_input_entity(self, chat_id: int) -> Any:
            return types.InputPeerChannel(channel_id=500, access_hash=1)

        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
            return SimpleNamespace(id=100)

        def iter_messages(self, channel: Any, **kwargs: Any) -> Any:
            msgs = [
                # Another user's message after command — must NOT match
                SimpleNamespace(
                    id=101,
                    sender_id=88888,
                    sender=SimpleNamespace(id=88888, username="other_user"),
                    reply_to_msg_id=None,
                    message="noise",
                ),
                # Target bot (numeric id 777001, no username) replied without reply_to_msg_id
                SimpleNamespace(
                    id=102,
                    sender_id=777001,
                    sender=SimpleNamespace(id=777001, username=None),
                    reply_to_msg_id=None,
                    message="Linked OK",
                ),
            ]

            async def _gen() -> Any:
                for m in msgs:
                    yield m

            return _gen()

    # Check both TelethonBotBackend and TelethonGroupBackend expose sender_id
    group_msgs = await TelethonGroupBackend(_Client()).get_recent_messages(
        chat_id=-100500, limit=10
    )
    assert group_msgs[0]["sender_id"] == 88888
    assert group_msgs[1]["sender_id"] == 777001

    bot_backend = TelethonBotBackend(_Client())
    res = await bind_bot_command(
        -100500,
        "/bind 123",
        backend=bot_backend,
        bot_ref="777001",
        wait_seconds=1.0,
        sleep=_noop_sleep,
    )
    assert not isinstance(res, dict)
    assert res.reply_received is True
    assert res.reply_message_id == 102
    assert res.reply_text == "Linked OK"


# ---------------------------------------------------------------------------
# 16. _channel_participants truncated=True on ~10k Telegram ceiling empty page
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_participants_marks_truncated_when_empty_page_before_total() -> None:
    from telethon.tl import functions, types

    class _CeilingClient:
        async def get_input_entity(self, chat_id: int) -> Any:
            return types.InputPeerChannel(channel_id=500, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            assert isinstance(req, functions.channels.GetParticipantsRequest)
            if req.offset == 0:
                return SimpleNamespace(
                    count=15000,
                    participants=[
                        types.ChannelParticipant(user_id=1, date=datetime(2026, 1, 1, tzinfo=UTC)),
                        types.ChannelParticipant(user_id=2, date=datetime(2026, 1, 1, tzinfo=UTC)),
                    ],
                    users=[
                        SimpleNamespace(id=1, username="u1", first_name="U1", last_name=None, bot=False),
                        SimpleNamespace(id=2, username="u2", first_name="U2", last_name=None, bot=False),
                    ],
                )
            # Telegram returns empty page at ceiling even though count=15000 > offset=2
            return SimpleNamespace(count=15000, participants=[], users=[])

    backend = TelethonMemberListBackend(_CeilingClient())
    res = await backend.list_participants(
        chat_id=-100500, limit=500, query=None, filter="all"
    )
    assert len(res.participants) == 2
    assert res.participants_count == 15000
    assert res.truncated is True

"""Unit tests for new topics (list/pin/delete) and chats (about/leave/settings) ops."""

from __future__ import annotations

from typing import Any

import pytest

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.chats.service import (
    ChatSettingsResult,
    EditChatAboutResult,
    LeaveChatResult,
    edit_chat_about,
    leave_chat,
    set_chat_settings,
)
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.topics import telethon_backend as topics_tb
from telegram_assistant.topics.service import (
    TopicDeleteResult,
    TopicPinResult,
    TopicSummary,
    delete_topic,
    list_topics,
    pin_topic,
)
from telegram_assistant.topics.telethon_backend import TelethonTopicBackend
from telegram_assistant.worker.queue import FloodWaitError
from tests.test_dry_run_contract import assert_dry_run_envelope


class _FakeResolver:
    def __init__(self, mapping: dict[str, int]) -> None:
        self._mapping = mapping

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        key = str(ref)
        if key not in self._mapping:
            raise ValueError(f"unknown entity {ref}")
        return ResolvedEntity(chat_id=self._mapping[key], title=key, kind="supergroup")


# ---------------------------------------------------------------------------
# Topics: list_topics, pin_topic, delete_topic
# ---------------------------------------------------------------------------


class _FakeTopicBackend:
    def __init__(self, topics: list[TopicSummary] | None = None) -> None:
        self.topics = topics or [
            TopicSummary(
                topic_id=1,
                title="General",
                closed=False,
                pinned=True,
                hidden=False,
                icon_color=0x6FB9F0,
                icon_emoji_id=5300001,
                unread_count=3,
            ),
            TopicSummary(
                topic_id=2,
                title="Billing",
                closed=True,
                pinned=False,
                hidden=False,
                icon_color=0xFFD67E,
                icon_emoji_id=None,
                unread_count=0,
            ),
        ]
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_topics(
        self,
        *,
        chat_id: int,
        query: str | None = None,
        limit: int | None = None,
    ) -> list[TopicSummary]:
        self.calls.append(("list_topics", {"chat_id": chat_id, "query": query, "limit": limit}))
        items = list(self.topics)
        if query:
            items = [t for t in items if query.lower() in t.title.lower()]
        return items[:limit] if limit is not None else items

    async def pin_topic(self, *, chat_id: int, topic_id: int, pinned: bool) -> None:
        self.calls.append(("pin_topic", {"chat_id": chat_id, "topic_id": topic_id, "pinned": pinned}))

    async def delete_topic(self, *, chat_id: int, topic_id: int) -> None:
        self.calls.append(("delete_topic", {"chat_id": chat_id, "topic_id": topic_id}))


class _LegacyListOnlyBackend:
    """Fake implementing only the legacy ``list_topics(*, chat_id)`` signature."""

    async def list_topics(self, *, chat_id: int) -> list[TopicSummary]:
        return [
            TopicSummary(topic_id=10, title="Alpha"),
            TopicSummary(topic_id=20, title="Beta"),
            TopicSummary(topic_id=30, title="Alpha 2"),
        ]


@pytest.mark.asyncio
async def test_list_topics_access_query_limit_and_fields() -> None:
    backend = _FakeTopicBackend()
    write_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    with pytest.raises(AccessDenied):
        await list_topics(-1001, backend=backend, authorizer=write_only)
    assert backend.calls == []

    reader = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    items = await list_topics(
        "Ops Group",
        backend=backend,
        query="gen",
        limit=10,
        authorizer=reader,
        resolver=_FakeResolver({"Ops Group": -10077}),
    )
    assert len(items) == 1
    first = items[0]
    assert first.id == 1
    assert first.topic_id == 1
    assert first.to_dict() == {
        "id": 1,
        "topic_id": 1,
        "title": "General",
        "closed": False,
        "pinned": True,
        "hidden": False,
        "icon_color": 0x6FB9F0,
        "icon_emoji_id": 5300001,
        "unread_count": 3,
    }

    # Legacy backend fallback still filters by query and respects limit.
    legacy_items = await list_topics(
        -1001, backend=_LegacyListOnlyBackend(), query="alpha", limit=1  # type: ignore[arg-type]
    )
    assert [t.topic_id for t in legacy_items] == [10]

    with pytest.raises(ValueError, match="positive integer"):
        await list_topics(-1001, backend=backend, limit=0)


@pytest.mark.asyncio
async def test_pin_topic_write_gate_and_dry_run() -> None:
    backend = _FakeTopicBackend()
    read_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    with pytest.raises(AccessDenied):
        await pin_topic(-1001, 5, backend=backend, pinned=True, authorizer=read_only)
    assert backend.calls == []

    writer = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    dry = await pin_topic(
        -1001, 5, backend=backend, pinned=True, dry_run=True, authorizer=writer
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="topics.pin",
        resolved_keys=("telegram_chat_id", "telegram_topic_id", "pinned"),
    )
    assert backend.calls == []

    res = await pin_topic(-1001, 5, backend=backend, pinned=False, authorizer=writer)
    assert isinstance(res, TopicPinResult)
    assert res.status == "unpinned"
    assert res.pinned is False
    assert backend.calls == [("pin_topic", {"chat_id": -1001, "topic_id": 5, "pinned": False})]

    with pytest.raises(ValueError, match="positive topic_id"):
        await pin_topic(-1001, 0, backend=backend, pinned=True)


@pytest.mark.asyncio
async def test_delete_topic_requires_delete_permission_and_supports_dry_run() -> None:
    backend = _FakeTopicBackend()
    # WRITE is NOT sufficient for delete_topic — must require DELETE!
    write_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read", "write"])])
    )
    with pytest.raises(AccessDenied):
        await delete_topic(-1001, 7, backend=backend, authorizer=write_only)
    assert backend.calls == []

    deleter = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["delete"])])
    )
    dry = await delete_topic(
        -1001, 7, backend=backend, dry_run=True, authorizer=deleter
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="topics.delete",
        resolved_keys=("telegram_chat_id", "telegram_topic_id"),
    )
    assert dry["warnings"]
    assert any("force=true" in w.lower() for w in dry["warnings"])
    assert backend.calls == []

    with pytest.raises(ValueError, match="force=True"):
        await delete_topic(-1001, 7, backend=backend, authorizer=deleter)
    assert backend.calls == []

    res = await delete_topic(-1001, 7, force=True, backend=backend, authorizer=deleter)
    assert isinstance(res, TopicDeleteResult)
    assert res.deleted is True
    assert res.status == "deleted"
    assert backend.calls == [("delete_topic", {"chat_id": -1001, "topic_id": 7})]


@pytest.mark.asyncio
async def test_telethon_topic_backend_list_pin_and_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    class _FakePinReq:
        def __init__(self, *, peer: Any, topic_id: int, pinned: bool) -> None:
            self.peer = peer
            self.topic_id = topic_id
            self.pinned = pinned

    class _FakeDeleteReq:
        def __init__(self, *, peer: Any, top_msg_id: int) -> None:
            self.peer = peer
            self.top_msg_id = top_msg_id

    mapping = {
        "GetForumTopicsRequest": _FakeGetTopicsReq,
        "UpdatePinnedForumTopicRequest": _FakePinReq,
        "DeleteTopicHistoryRequest": _FakeDeleteReq,
    }
    monkeypatch.setattr(topics_tb, "_import_forum_request", lambda name: mapping[name])

    delete_calls = 0

    class _Client:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        async def get_input_entity(self, chat_id: int) -> Any:
            return type("Peer", (), {"chat_id": chat_id})()

        async def __call__(self, req: Any) -> Any:
            nonlocal delete_calls
            self.sent.append(req)
            if isinstance(req, _FakeGetTopicsReq):
                t = type(
                    "ForumTopic",
                    (),
                    {
                        "id": 15,
                        "title": "Invoices",
                        "closed": False,
                        "pinned": True,
                        "hidden": False,
                        "icon_color": 12345,
                        "icon_emoji_id": 99999,
                        "unread_count": 4,
                        "top_message": 200,
                        "date": None,
                    },
                )()
                return type("ForumTopics", (), {"topics": [t]})()
            if isinstance(req, _FakePinReq):
                return type("Updates", (), {})()
            if isinstance(req, _FakeDeleteReq):
                delete_calls += 1
                # First call returns offset > 0 to verify pagination loop, second finishes.
                return type("AffectedHistory", (), {"offset": 10 if delete_calls == 1 else 0})()
            raise AssertionError(req)

    client = _Client()
    backend = TelethonTopicBackend(client)

    topics = await backend.list_topics(chat_id=-1001, query="Inv", limit=10)
    assert len(topics) == 1
    assert topics[0].pinned is True
    assert topics[0].icon_emoji_id == 99999
    assert topics[0].unread_count == 4
    assert client.sent[0].q == "Inv"

    await backend.pin_topic(chat_id=-1001, topic_id=15, pinned=True)
    assert isinstance(client.sent[-1], _FakePinReq)
    assert client.sent[-1].pinned is True

    await backend.delete_topic(chat_id=-1001, topic_id=15)
    assert delete_calls == 2


# ---------------------------------------------------------------------------
# Chats: edit_chat_about, leave_chat, set_chat_settings
# ---------------------------------------------------------------------------


class _FakeChatManageBackend:
    def __init__(self, current_about: str | None = "Old bio") -> None:
        self.current_about = current_about
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get_chat_about(self, *, chat_id: int) -> str | None:
        self.calls.append(("get_chat_about", {"chat_id": chat_id}))
        return self.current_about

    async def edit_chat_about(self, *, chat_id: int, about: str) -> None:
        self.calls.append(("edit_chat_about", {"chat_id": chat_id, "about": about}))
        self.current_about = about

    async def leave_chat(self, *, chat_id: int) -> None:
        self.calls.append(("leave_chat", {"chat_id": chat_id}))

    async def set_slowmode(self, *, chat_id: int, seconds: int) -> None:
        self.calls.append(("set_slowmode", {"chat_id": chat_id, "seconds": seconds}))

    async def set_noforwards(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_noforwards", {"chat_id": chat_id, "enabled": enabled}))

    async def set_hidden_prehistory(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_hidden_prehistory", {"chat_id": chat_id, "enabled": enabled}))


@pytest.mark.asyncio
async def test_edit_chat_about_noop_dry_run_write_gate_and_length_validation() -> None:
    backend = _FakeChatManageBackend(current_about="Same text")
    read_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    with pytest.raises(AccessDenied):
        await edit_chat_about(-1001, "New", backend=backend, authorizer=read_only)
    assert backend.calls == []

    with pytest.raises(ValueError, match="exceeds Telegram maximum"):
        await edit_chat_about(-1001, "x" * 256, backend=backend)

    # No-op when unchanged (does NOT invoke edit_chat_about)
    res_noop = await edit_chat_about(-1001, "Same text", backend=backend)
    assert isinstance(res_noop, EditChatAboutResult)
    assert res_noop.changed is False
    assert [c[0] for c in backend.calls] == ["get_chat_about"]

    # Dry-run on unchanged reports warning & empty planned_actions
    dry_noop = await edit_chat_about(-1001, "Same text", backend=backend, dry_run=True)
    assert isinstance(dry_noop, dict)
    assert_dry_run_envelope(dry_noop, command="chats.edit_about", resolved_keys=("chat_id", "unchanged"))
    assert dry_noop["resolved"]["unchanged"] is True
    assert dry_noop["planned_actions"] == []
    assert dry_noop["warnings"]

    # Live update via EntityResolver
    writer = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    res_changed = await edit_chat_about(
        "Client Chat",
        "Updated bio",
        backend=backend,
        authorizer=writer,
        resolver=_FakeResolver({"Client Chat": -10099}),
    )
    assert isinstance(res_changed, EditChatAboutResult)
    assert res_changed.changed is True
    assert res_changed.previous_about == "Same text"
    assert res_changed.about == "Updated bio"
    assert ("edit_chat_about", {"chat_id": -10099, "about": "Updated bio"}) in backend.calls


@pytest.mark.asyncio
async def test_leave_chat_write_gate_and_dry_run() -> None:
    backend = _FakeChatManageBackend()
    read_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    with pytest.raises(AccessDenied):
        await leave_chat(-1001, backend=backend, authorizer=read_only)

    writer = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    dry = await leave_chat(-1001, backend=backend, dry_run=True, authorizer=writer)
    assert isinstance(dry, dict)
    assert_dry_run_envelope(dry, command="chats.leave", resolved_keys=("chat_id",))
    assert backend.calls == []

    res = await leave_chat(-1001, backend=backend, authorizer=writer)
    assert isinstance(res, LeaveChatResult)
    assert res.left is True
    assert backend.calls == [("leave_chat", {"chat_id": -1001})]


@pytest.mark.asyncio
async def test_set_chat_settings_validation_dry_run_and_apply() -> None:
    backend = _FakeChatManageBackend()
    with pytest.raises(ValueError, match="at least one"):
        await set_chat_settings(-1001, backend=backend)

    with pytest.raises(ValueError, match="non-negative integer"):
        await set_chat_settings(-1001, backend=backend, slowmode_seconds=-5)

    read_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    with pytest.raises(AccessDenied):
        await set_chat_settings(-1001, backend=backend, noforwards=True, authorizer=read_only)

    dry = await set_chat_settings(
        -1001,
        backend=backend,
        slowmode_seconds=15,
        noforwards=True,
        hidden_prehistory=False,
        dry_run=True,
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="chats.set_settings",
        resolved_keys=("chat_id", "slowmode_seconds", "noforwards", "hidden_prehistory"),
    )
    assert len(dry["planned_actions"]) == 3
    assert any("outside Telegram standard presets" in w for w in dry["warnings"])
    assert backend.calls == []

    res = await set_chat_settings(
        -1001,
        backend=backend,
        slowmode_seconds=30,
        noforwards=True,
        hidden_prehistory=True,
    )
    assert isinstance(res, ChatSettingsResult)
    assert res.applied == ["slowmode_seconds", "noforwards", "hidden_prehistory"]
    assert backend.calls == [
        ("set_slowmode", {"chat_id": -1001, "seconds": 30}),
        ("set_noforwards", {"chat_id": -1001, "enabled": True}),
        ("set_hidden_prehistory", {"chat_id": -1001, "enabled": True}),
    ]


@pytest.mark.asyncio
async def test_telethon_chat_manage_backend_rpcs_and_errors() -> None:
    class _Client:
        def __init__(self, *, peer_kind: str = "InputPeerChannel", error: Exception | None = None) -> None:
            self.peer_kind = peer_kind
            self.error = error
            self.requests: list[Any] = []

        async def get_input_entity(self, chat_id: int) -> Any:
            if self.peer_kind == "InputPeerChat":
                return type("InputPeerChat", (), {"chat_id": abs(chat_id)})()
            return type("InputPeerChannel", (), {"channel_id": abs(chat_id), "access_hash": 1})()

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            if self.error is not None:
                raise self.error
            return True

    # Normal channel operations
    client = _Client()
    backend = TelethonChatManageBackend(client)
    await backend.edit_chat_about(chat_id=-1001, about="Hello")
    await backend.leave_chat(chat_id=-1001)
    await backend.set_slowmode(chat_id=-1001, seconds=10)
    await backend.set_noforwards(chat_id=-1001, enabled=True)
    await backend.set_hidden_prehistory(chat_id=-1001, enabled=False)

    assert [type(r).__name__ for r in client.requests] == [
        "EditChatAboutRequest",
        "LeaveChannelRequest",
        "ToggleSlowModeRequest",
        "ToggleNoForwardsRequest",
        "TogglePreHistoryHiddenRequest",
    ]

    # Legacy basic group leave uses DeleteChatUserRequest
    basic_client = _Client(peer_kind="InputPeerChat")
    await TelethonChatManageBackend(basic_client).leave_chat(chat_id=-555)
    assert type(basic_client.requests[0]).__name__ == "DeleteChatUserRequest"

    # ChatAboutNotModifiedError and ChatNotModifiedError are swallowed idempotently
    class ChatAboutNotModifiedError(Exception):
        message = "CHAT_ABOUT_NOT_MODIFIED"

    class ChatNotModifiedError(Exception):
        message = "CHAT_NOT_MODIFIED"

    await TelethonChatManageBackend(_Client(error=ChatAboutNotModifiedError())).edit_chat_about(
        chat_id=-1001, about="same"
    )
    await TelethonChatManageBackend(_Client(error=ChatNotModifiedError())).set_slowmode(
        chat_id=-1001, seconds=10
    )

    # FloodWait translation
    class _FakeFlood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"FLOOD_WAIT_{seconds}")
            self.seconds = seconds

    _FakeFlood.__name__ = "FloodWaitError"
    with pytest.raises(FloodWaitError) as exc_info:
        await TelethonChatManageBackend(_Client(error=_FakeFlood(17))).leave_chat(chat_id=-1001)
    assert exc_info.value.seconds == 17.0

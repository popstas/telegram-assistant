"""Offline unit tests for extended supergroup settings, default rights, archive, admin log, and topic edits."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.chats import (
    AdminLogEntry,
    AdminLogResult,
    ChatArchiveResult,
    ChatSettingsResult,
    DefaultBannedRightsResult,
    get_admin_log,
    set_chat_archived,
    set_chat_settings,
    set_default_banned_rights,
)
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.telegram_client.errors import PeerFloodAccountError
from telegram_assistant.topics import (
    TopicEditResult,
    TopicGeneralVisibilityResult,
    edit_topic,
    set_general_topic_hidden,
)
from telegram_assistant.topics import telethon_backend as topics_tb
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


def _auth(permissions: list[str]) -> Authorizer:
    return Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=permissions)])
    )


# ---------------------------------------------------------------------------
# Fake backends
# ---------------------------------------------------------------------------


class _FakeChatManageExtendedBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.admin_log_events: list[AdminLogEntry] = []

    async def get_chat_about(self, *, chat_id: int) -> str | None:
        return None

    async def edit_chat_about(self, *, chat_id: int, about: str) -> None:
        self.calls.append(("edit_chat_about", {"chat_id": chat_id, "about": about}))

    async def leave_chat(self, *, chat_id: int) -> None:
        self.calls.append(("leave_chat", {"chat_id": chat_id}))

    async def set_slowmode(self, *, chat_id: int, seconds: int) -> None:
        self.calls.append(("set_slowmode", {"chat_id": chat_id, "seconds": seconds}))

    async def set_noforwards(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_noforwards", {"chat_id": chat_id, "enabled": enabled}))

    async def set_hidden_prehistory(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_hidden_prehistory", {"chat_id": chat_id, "enabled": enabled})
        )

    async def set_participants_hidden(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_participants_hidden", {"chat_id": chat_id, "enabled": enabled})
        )

    async def set_antispam(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_antispam", {"chat_id": chat_id, "enabled": enabled}))

    async def set_join_to_send(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_join_to_send", {"chat_id": chat_id, "enabled": enabled}))

    async def set_join_request(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_join_request", {"chat_id": chat_id, "enabled": enabled}))

    async def set_forum_enabled(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_forum_enabled", {"chat_id": chat_id, "enabled": enabled}))

    async def set_default_banned_rights(
        self, *, chat_id: int, allowed: Mapping[str, bool]
    ) -> dict[str, Any] | None:
        self.calls.append(
            ("set_default_banned_rights", {"chat_id": chat_id, "allowed": dict(allowed)})
        )
        return {k: (not v) for k, v in allowed.items()}

    async def set_chat_archived(self, *, chat_id: int, archived: bool) -> None:
        self.calls.append(
            ("set_chat_archived", {"chat_id": chat_id, "archived": archived})
        )

    async def get_admin_log(
        self, *, chat_id: int, query: str = "", limit: int = 50
    ) -> list[AdminLogEntry]:
        self.calls.append(
            ("get_admin_log", {"chat_id": chat_id, "query": query, "limit": limit})
        )
        return list(self.admin_log_events)


class _LegacyChatManageBackend:
    """Implements only the original 6 methods of ChatManageBackend."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_chat_about(self, *, chat_id: int) -> str | None:
        return None

    async def edit_chat_about(self, *, chat_id: int, about: str) -> None:
        self.calls.append("edit_chat_about")

    async def leave_chat(self, *, chat_id: int) -> None:
        self.calls.append("leave_chat")

    async def set_slowmode(self, *, chat_id: int, seconds: int) -> None:
        self.calls.append("set_slowmode")

    async def set_noforwards(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append("set_noforwards")

    async def set_hidden_prehistory(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append("set_hidden_prehistory")


class _FakeTopicExtendedBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def set_general_topic_hidden(self, *, chat_id: int, hidden: bool) -> None:
        self.calls.append(
            ("set_general_topic_hidden", {"chat_id": chat_id, "hidden": hidden})
        )

    async def edit_topic(
        self,
        *,
        chat_id: int,
        topic_id: int,
        title: str | None = None,
        icon_emoji_id: int | None = None,
        closed: bool | None = None,
        hidden: bool | None = None,
    ) -> None:
        self.calls.append(
            (
                "edit_topic",
                {
                    "chat_id": chat_id,
                    "topic_id": topic_id,
                    "title": title,
                    "icon_emoji_id": icon_emoji_id,
                    "closed": closed,
                    "hidden": hidden,
                },
            )
        )


# ---------------------------------------------------------------------------
# 1. Extended set_chat_settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_chat_settings_extended_flags_dry_run_and_apply() -> None:
    backend = _FakeChatManageExtendedBackend()

    with pytest.raises(AccessDenied):
        await set_chat_settings(
            -1001,
            backend=backend,
            antispam=True,
            authorizer=_auth(["read"]),
        )
    assert backend.calls == []

    dry = await set_chat_settings(
        "Ops Group",
        backend=backend,
        participants_hidden=True,
        antispam=True,
        join_to_send=True,
        join_request=False,
        forum_enabled=True,
        dry_run=True,
        authorizer=_auth(["write"]),
        resolver=_FakeResolver({"Ops Group": -10077}),
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="chats.set_settings",
        resolved_keys=(
            "chat_id",
            "participants_hidden",
            "antispam",
            "join_to_send",
            "join_request",
            "forum_enabled",
        ),
    )
    assert len(dry["planned_actions"]) == 5
    assert backend.calls == []

    res = await set_chat_settings(
        -10077,
        backend=backend,
        participants_hidden=True,
        antispam=False,
        join_to_send=True,
        join_request=True,
        forum_enabled=False,
        authorizer=_auth(["write"]),
    )
    assert isinstance(res, ChatSettingsResult)
    assert res.applied == [
        "participants_hidden",
        "antispam",
        "join_to_send",
        "join_request",
        "forum_enabled",
    ]
    assert res.to_dict()["forum_enabled"] is False
    assert backend.calls == [
        ("set_participants_hidden", {"chat_id": -10077, "enabled": True}),
        ("set_antispam", {"chat_id": -10077, "enabled": False}),
        ("set_join_to_send", {"chat_id": -10077, "enabled": True}),
        ("set_join_request", {"chat_id": -10077, "enabled": True}),
        ("set_forum_enabled", {"chat_id": -10077, "enabled": False}),
    ]


@pytest.mark.asyncio
async def test_set_chat_settings_backward_compatible_with_legacy_fake() -> None:
    legacy = _LegacyChatManageBackend()
    res = await set_chat_settings(-1001, backend=legacy, slowmode_seconds=10)  # type: ignore[arg-type]
    assert isinstance(res, ChatSettingsResult)
    assert res.applied == ["slowmode_seconds"]
    assert legacy.calls == ["set_slowmode"]

    with pytest.raises(NotImplementedError, match="set_antispam"):
        await set_chat_settings(-1001, backend=legacy, antispam=True)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_telethon_chat_manage_backend_extended_settings_rpcs_and_errors() -> None:
    class _Client:
        def __init__(self, error: Exception | None = None) -> None:
            self.error = error
            self.requests: list[Any] = []

        async def get_input_entity(self, chat_id: int) -> Any:
            return type("InputPeerChannel", (), {"channel_id": abs(chat_id), "access_hash": 1})()

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            if self.error is not None:
                raise self.error
            return True

    client = _Client()
    backend = TelethonChatManageBackend(client)
    await backend.set_participants_hidden(chat_id=-1001, enabled=True)
    await backend.set_antispam(chat_id=-1001, enabled=True)
    await backend.set_join_to_send(chat_id=-1001, enabled=False)
    await backend.set_join_request(chat_id=-1001, enabled=True)
    await backend.set_forum_enabled(chat_id=-1001, enabled=True)
    await backend.set_forum_enabled(chat_id=-1001, enabled=False)

    assert [type(r).__name__ for r in client.requests] == [
        "ToggleParticipantsHiddenRequest",
        "ToggleAntiSpamRequest",
        "ToggleJoinToSendRequest",
        "ToggleJoinRequestRequest",
        "ToggleForumRequest",
        "ToggleForumRequest",
    ]
    assert client.requests[4].enabled is True
    assert client.requests[4].tabs is True
    assert client.requests[4].sidebar is False
    assert client.requests[5].enabled is False
    assert client.requests[5].tabs is False
    assert client.requests[5].sidebar is False

    # ChatNotModifiedError swallowed idempotently
    class ChatNotModifiedError(Exception):
        message = "CHAT_NOT_MODIFIED"

    for method_call in (
        lambda b: b.set_participants_hidden(chat_id=-1001, enabled=True),
        lambda b: b.set_antispam(chat_id=-1001, enabled=True),
        lambda b: b.set_join_to_send(chat_id=-1001, enabled=True),
        lambda b: b.set_join_request(chat_id=-1001, enabled=True),
        lambda b: b.set_forum_enabled(chat_id=-1001, enabled=True),
    ):
        await method_call(TelethonChatManageBackend(_Client(error=ChatNotModifiedError())))

    # Safety & FloodWait translation
    class _PeerFlood(Exception):
        message = "PEER_FLOOD"

    _PeerFlood.__name__ = "PeerFloodError"
    with pytest.raises(PeerFloodAccountError):
        await TelethonChatManageBackend(_Client(error=_PeerFlood())).set_antispam(
            chat_id=-1001, enabled=True
        )

    class _Flood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"FLOOD_WAIT_{seconds}")
            self.seconds = seconds

    _Flood.__name__ = "FloodWaitError"
    with pytest.raises(FloodWaitError) as exc_info:
        await TelethonChatManageBackend(_Client(error=_Flood(11))).set_forum_enabled(
            chat_id=-1001, enabled=True
        )
    assert exc_info.value.seconds == 11.0


# ---------------------------------------------------------------------------
# 2. set_default_banned_rights
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_default_banned_rights_service_validation_dry_run_and_apply() -> None:
    backend = _FakeChatManageExtendedBackend()

    with pytest.raises(ValueError, match="at least one"):
        await set_default_banned_rights(-1001, backend=backend)

    with pytest.raises(ValueError, match="boolean"):
        await set_default_banned_rights(
            -1001, backend=backend, allow_send_messages="yes"  # type: ignore[arg-type]
        )

    with pytest.raises(AccessDenied):
        await set_default_banned_rights(
            -1001,
            backend=backend,
            allow_send_messages=False,
            authorizer=_auth(["read"]),
        )
    assert backend.calls == []

    dry = await set_default_banned_rights(
        "Team Chat",
        backend=backend,
        allow_send_messages=False,
        allow_pin_messages=True,
        allow_send_photos=False,
        dry_run=True,
        authorizer=_auth(["write"]),
        resolver=_FakeResolver({"Team Chat": -10055}),
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="chats.set_default_banned_rights",
        resolved_keys=("chat_id", "allow"),
    )
    assert dry["resolved"]["allow"] == {
        "send_messages": False,
        "pin_messages": True,
        "send_photos": False,
    }
    assert len(dry["planned_actions"]) == 3
    assert backend.calls == []

    res = await set_default_banned_rights(
        -10055,
        backend=backend,
        allow_send_messages=False,
        allow_manage_topics=True,
        allow_send_plain=False,
        authorizer=_auth(["write"]),
    )
    assert isinstance(res, DefaultBannedRightsResult)
    assert res.chat_id == -10055
    assert res.applied == ["send_messages", "manage_topics", "send_plain"]
    assert res.allow == {
        "send_messages": False,
        "manage_topics": True,
        "send_plain": False,
    }
    assert res.default_banned_rights == {
        "send_messages": True,
        "manage_topics": False,
        "send_plain": True,
    }


@pytest.mark.asyncio
async def test_telethon_set_default_banned_rights_preserves_existing_flags() -> None:
    from telethon.tl import types

    existing = types.ChatBannedRights(
        until_date=None,
        view_messages=False,
        send_messages=False,
        send_stickers=True,
        embed_links=True,
        pin_messages=True,
    )

    class _Client:
        def __init__(self, *, peer_kind: str = "InputPeerChannel", has_rights: bool = True) -> None:
            self.peer_kind = peer_kind
            self.has_rights = has_rights
            self.requests: list[Any] = []

        async def get_input_entity(self, chat_id: int) -> Any:
            if self.peer_kind == "InputPeerChat":
                return type("InputPeerChat", (), {"chat_id": abs(chat_id)})()
            if self.peer_kind == "InputPeerUser":
                return type("InputPeerUser", (), {"user_id": abs(chat_id)})()
            return type(
                "InputPeerChannel", (), {"channel_id": abs(chat_id), "access_hash": 1}
            )()

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            name = type(req).__name__
            if name in {"GetFullChannelRequest", "GetFullChatRequest"}:
                entity = type(
                    "Channel",
                    (),
                    {
                        "id": 1001,
                        "default_banned_rights": existing if self.has_rights else None,
                    },
                )()
                full_chat = type("ChannelFull", (), {"id": 1001})()
                return type("ChatFull", (), {"full_chat": full_chat, "chats": [entity]})()
            if name == "EditChatDefaultBannedRightsRequest":
                return type("Updates", (), {})()
            raise AssertionError(req)

    # Supergroup preserves unspecified flags and flips specified ones
    client = _Client(peer_kind="InputPeerChannel", has_rights=True)
    backend = TelethonChatManageBackend(client)
    rights_dict = await backend.set_default_banned_rights(
        chat_id=-1001,
        allowed={"pin_messages": True, "send_audios": False, "send_plain": False},
    )
    assert [type(r).__name__ for r in client.requests] == [
        "GetFullChannelRequest",
        "EditChatDefaultBannedRightsRequest",
    ]
    sent_rights = client.requests[1].banned_rights
    assert sent_rights.pin_messages is False  # allow=True -> banned=False
    assert sent_rights.send_audios is True  # allow=False -> banned=True
    assert sent_rights.send_plain is True  # allow=False -> banned=True
    # Unspecified flags preserved from existing:
    assert sent_rights.send_stickers is True
    assert sent_rights.embed_links is True
    assert sent_rights.send_messages is False
    assert sent_rights.view_messages is False
    assert rights_dict is not None
    assert rights_dict["send_stickers"] is True
    assert rights_dict["pin_messages"] is False

    # Basic group uses GetFullChatRequest and handles None default_banned_rights
    basic_client = _Client(peer_kind="InputPeerChat", has_rights=False)
    await TelethonChatManageBackend(basic_client).set_default_banned_rights(
        chat_id=-555, allowed={"send_polls": False}
    )
    assert [type(r).__name__ for r in basic_client.requests] == [
        "GetFullChatRequest",
        "EditChatDefaultBannedRightsRequest",
    ]
    assert basic_client.requests[1].banned_rights.send_polls is True

    # User peer fails cleanly
    user_client = _Client(peer_kind="InputPeerUser")
    with pytest.raises(ValueError, match="no default_banned_rights"):
        await TelethonChatManageBackend(user_client).set_default_banned_rights(
            chat_id=77, allowed={"send_messages": False}
        )


# ---------------------------------------------------------------------------
# 3. set_chat_archived
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_chat_archived_service_and_telethon_backend() -> None:
    backend = _FakeChatManageExtendedBackend()

    with pytest.raises(AccessDenied):
        await set_chat_archived(
            -1001, backend=backend, archived=True, authorizer=_auth(["read"])
        )

    dry = await set_chat_archived(
        -1001, backend=backend, archived=True, dry_run=True, authorizer=_auth(["write"])
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="chats.set_archived",
        resolved_keys=("chat_id", "archived", "folder_id"),
    )
    assert dry["resolved"]["folder_id"] == 1
    assert backend.calls == []

    res = await set_chat_archived(
        -1001, backend=backend, archived=True, authorizer=_auth(["write"])
    )
    assert isinstance(res, ChatArchiveResult)
    assert res.archived is True
    assert res.folder_id == 1
    assert res.status == "archived"

    res_un = await set_chat_archived(
        -1001, backend=backend, archived=False, authorizer=_auth(["write"])
    )
    assert isinstance(res_un, ChatArchiveResult)
    assert res_un.archived is False
    assert res_un.folder_id == 0
    assert res_un.status == "unarchived"

    class _Client:
        def __init__(self) -> None:
            self.requests: list[Any] = []

        async def get_input_entity(self, chat_id: int) -> Any:
            return type("InputPeerChannel", (), {"channel_id": abs(chat_id), "access_hash": 1})()

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            return type("Updates", (), {})()

    client = _Client()
    tb = TelethonChatManageBackend(client)
    await tb.set_chat_archived(chat_id=-1001, archived=True)
    await tb.set_chat_archived(chat_id=-1001, archived=False)
    assert [type(r).__name__ for r in client.requests] == [
        "EditPeerFoldersRequest",
        "EditPeerFoldersRequest",
    ]
    assert client.requests[0].folder_peers[0].folder_id == 1
    assert client.requests[1].folder_peers[0].folder_id == 0


# ---------------------------------------------------------------------------
# 4. get_admin_log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_admin_log_service_and_telethon_backend() -> None:
    backend = _FakeChatManageExtendedBackend()
    backend.admin_log_events = [
        AdminLogEntry(
            id=9001,
            date=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            user_id=42,
            username="admin_user",
            action_type="ChannelAdminLogEventActionChangeTitle",
            summary="ChannelAdminLogEventActionChangeTitle: 'Old' -> 'New'",
        )
    ]

    with pytest.raises(AccessDenied):
        await get_admin_log(-1001, backend=backend, authorizer=_auth(["write"]))
    assert backend.calls == []

    for bad_limit in (0, -5, 101, True):
        with pytest.raises(ValueError, match="between 1 and 100"):
            await get_admin_log(-1001, backend=backend, limit=bad_limit)  # type: ignore[arg-type]

    res = await get_admin_log(
        "Ops",
        backend=backend,
        query="Title",
        limit=25,
        authorizer=_auth(["read"]),
        resolver=_FakeResolver({"Ops": -10088}),
    )
    assert isinstance(res, AdminLogResult)
    assert res.chat_id == -10088
    assert res.count == 1
    serialized = json.dumps(res.to_dict())
    assert "ChannelAdminLogEventActionChangeTitle" in serialized
    assert backend.calls == [
        ("get_admin_log", {"chat_id": -10088, "query": "Title", "limit": 25})
    ]

    from telethon.tl import types

    class _Client:
        def __init__(self, *, peer_kind: str = "InputPeerChannel", events: list[Any] | None = None) -> None:
            self.peer_kind = peer_kind
            self.events = events if events is not None else []
            self.requests: list[Any] = []

        async def get_input_entity(self, chat_id: int) -> Any:
            if self.peer_kind == "InputPeerChat":
                return type("InputPeerChat", (), {"chat_id": abs(chat_id)})()
            if self.peer_kind == "InputPeerUser":
                return type("InputPeerUser", (), {"user_id": abs(chat_id)})()
            return type(
                "InputPeerChannel", (), {"channel_id": abs(chat_id), "access_hash": 1}
            )()

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            user = type("User", (), {"id": 42, "username": "alice"})()
            return type("AdminLogResults", (), {"events": self.events, "users": [user]})()

    ev1 = types.ChannelAdminLogEvent(
        id=11,
        date=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        user_id=42,
        action=types.ChannelAdminLogEventActionChangeTitle(
            prev_value="Alpha", new_value="Beta"
        ),
    )
    ev2 = types.ChannelAdminLogEvent(
        id=12,
        date=datetime(2026, 12, 1, 12, 5, tzinfo=UTC),
        user_id=99,
        action=types.ChannelAdminLogEventActionToggleAntiSpam(new_value=True),
    )
    chan_client = _Client(events=[ev1, ev2])
    entries = await TelethonChatManageBackend(chan_client).get_admin_log(
        chat_id=-1001, query="Alpha", limit=10
    )
    assert len(chan_client.requests) == 1
    assert chan_client.requests[0].q == "Alpha"
    assert chan_client.requests[0].limit == 10
    assert len(entries) == 2
    assert entries[0].username == "alice"
    assert entries[0].action_type == "ChannelAdminLogEventActionChangeTitle"
    assert "Alpha" in entries[0].summary and "Beta" in entries[0].summary
    assert entries[1].username is None
    assert entries[1].action_type == "ChannelAdminLogEventActionToggleAntiSpam"

    # Empty log
    empty_entries = await TelethonChatManageBackend(_Client(events=[])).get_admin_log(
        chat_id=-1001
    )
    assert empty_entries == []

    # Basic group unsupported -> returns empty list without RPC crash
    basic_client = _Client(peer_kind="InputPeerChat")
    assert await TelethonChatManageBackend(basic_client).get_admin_log(chat_id=-555) == []
    assert basic_client.requests == []

    # User peer -> ValueError
    with pytest.raises(ValueError, match="no admin log"):
        await TelethonChatManageBackend(_Client(peer_kind="InputPeerUser")).get_admin_log(
            chat_id=123
        )


# ---------------------------------------------------------------------------
# 5. Topics: set_general_topic_hidden and edit_topic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_general_topic_hidden_and_edit_topic_service() -> None:
    backend = _FakeTopicExtendedBackend()

    with pytest.raises(AccessDenied):
        await set_general_topic_hidden(
            -1001, backend=backend, hidden=True, authorizer=_auth(["read"])  # type: ignore[arg-type]
        )
    assert backend.calls == []

    dry_gen = await set_general_topic_hidden(
        "Forum",
        backend=backend,  # type: ignore[arg-type]
        hidden=True,
        dry_run=True,
        authorizer=_auth(["write"]),
        resolver=_FakeResolver({"Forum": -10033}),
    )
    assert isinstance(dry_gen, dict)
    assert_dry_run_envelope(
        dry_gen,
        command="topics.set_general_hidden",
        resolved_keys=("telegram_chat_id", "telegram_topic_id", "hidden"),
    )
    assert dry_gen["resolved"]["telegram_topic_id"] == 1
    assert backend.calls == []

    res_gen = await set_general_topic_hidden(
        -10033, backend=backend, hidden=True, authorizer=_auth(["write"])  # type: ignore[arg-type]
    )
    assert isinstance(res_gen, TopicGeneralVisibilityResult)
    assert res_gen.telegram_topic_id == 1
    assert res_gen.hidden is True
    assert res_gen.status == "hidden"

    res_gen_vis = await set_general_topic_hidden(
        -10033, backend=backend, hidden=False, authorizer=_auth(["write"])  # type: ignore[arg-type]
    )
    assert isinstance(res_gen_vis, TopicGeneralVisibilityResult)
    assert res_gen_vis.status == "visible"

    # edit_topic validation, dry-run, and apply
    with pytest.raises(ValueError, match="at least one"):
        await edit_topic(-10033, 42, backend=backend)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="non-empty title"):
        await edit_topic(-10033, 42, backend=backend, title="   ")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="positive topic_id"):
        await edit_topic(-10033, 0, backend=backend, icon_emoji_id=123)  # type: ignore[arg-type]

    dry_edit = await edit_topic(
        -10033,
        42,
        backend=backend,  # type: ignore[arg-type]
        title="  Support  ",
        icon_emoji_id=5300001,
        closed=True,
        dry_run=True,
        authorizer=_auth(["write"]),
    )
    assert isinstance(dry_edit, dict)
    assert_dry_run_envelope(
        dry_edit,
        command="topics.edit",
        resolved_keys=(
            "telegram_chat_id",
            "telegram_topic_id",
            "title",
            "icon_emoji_id",
            "closed",
        ),
    )
    assert dry_edit["resolved"]["title"] == "Support"
    assert len(dry_edit["planned_actions"]) == 3

    res_edit = await edit_topic(
        -10033,
        42,
        backend=backend,  # type: ignore[arg-type]
        title="  Support  ",
        icon_emoji_id=5300001,
        closed=False,
        hidden=True,
        authorizer=_auth(["write"]),
    )
    assert isinstance(res_edit, TopicEditResult)
    assert res_edit.title == "Support"
    assert res_edit.icon_emoji_id == 5300001
    assert res_edit.applied == ("title", "icon_emoji_id", "closed", "hidden")
    assert backend.calls[-1] == (
        "edit_topic",
        {
            "chat_id": -10033,
            "topic_id": 42,
            "title": "Support",
            "icon_emoji_id": 5300001,
            "closed": False,
            "hidden": True,
        },
    )


@pytest.mark.asyncio
async def test_telethon_topic_backend_general_hidden_edit_and_icon_emoji(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _EditForumTopicRequest:
        def __init__(
            self,
            *,
            peer: Any,
            topic_id: int,
            title: str | None = None,
            icon_emoji_id: int | None = None,
            closed: bool | None = None,
            hidden: bool | None = None,
        ) -> None:
            self.peer = peer
            self.topic_id = topic_id
            self.title = title
            self.icon_emoji_id = icon_emoji_id
            self.closed = closed
            self.hidden = hidden

    monkeypatch.setattr(
        topics_tb,
        "_import_forum_request",
        lambda name: _EditForumTopicRequest if name == "EditForumTopicRequest" else None,
    )

    class _Client:
        def __init__(self, error: Exception | None = None) -> None:
            self.error = error
            self.calls: list[Any] = []

        async def get_input_entity(self, chat_id: int) -> Any:
            return type("Peer", (), {"chat_id": chat_id})()

        async def __call__(self, req: Any) -> Any:
            self.calls.append(req)
            if self.error is not None:
                raise self.error
            return type("Updates", (), {})()

    client = _Client()
    backend = TelethonTopicBackend(client)

    await backend.set_general_topic_hidden(chat_id=-1001, hidden=True)
    assert client.calls[0].topic_id == 1
    assert client.calls[0].hidden is True
    assert client.calls[0].title is None

    await backend.edit_topic(
        chat_id=-1001, topic_id=9, title="New", icon_emoji_id=777, closed=True
    )
    assert client.calls[1].topic_id == 9
    assert client.calls[1].title == "New"
    assert client.calls[1].icon_emoji_id == 777
    assert client.calls[1].closed is True

    await backend.rename_topic(
        chat_id=-1001, topic_id=9, title="Icon Rename", icon_emoji_id=888
    )
    assert client.calls[2].title == "Icon Rename"
    assert client.calls[2].icon_emoji_id == 888

    # TOPIC_NOT_MODIFIED ignored idempotently for set_general_topic_hidden and edit_topic
    class _TopicNotModified(Exception):
        message = "TOPIC_NOT_MODIFIED"

    not_mod_backend = TelethonTopicBackend(_Client(error=_TopicNotModified()))
    await not_mod_backend.set_general_topic_hidden(chat_id=-1001, hidden=True)
    await not_mod_backend.edit_topic(chat_id=-1001, topic_id=9, icon_emoji_id=777)

    # FloodWait translation
    class _Flood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"FLOOD_WAIT_{seconds}")
            self.seconds = seconds

    _Flood.__name__ = "FloodWaitError"
    with pytest.raises(FloodWaitError) as exc_info:
        await TelethonTopicBackend(_Client(error=_Flood(6))).set_general_topic_hidden(
            chat_id=-1001, hidden=False
        )
    assert exc_info.value.seconds == 6.0

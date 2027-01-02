"""``messages lookup``: who a message goes to and what it replies to.

The card a human approves shows what this command answered, so a wrong chat or
a foreign quote here is a message to the wrong person.
"""

from __future__ import annotations

import json
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import errors, types
from telethon.sessions import MemorySession
from typer.testing import CliRunner

from telegram_assistant.chats import ChatInfo
from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config
from telegram_assistant.entities import CachingEntityResolver, ResolvedEntity
from telegram_assistant.entities.telethon_backend import TelethonResolverBackend
from telegram_assistant.messages.lookup import LookedUpMessage
from telegram_assistant.messages.telethon_backend import TelethonLookupBackend
from telegram_assistant.worker.queue import FloodWaitError


def _info(chat_id: int, **kwargs: Any) -> ChatInfo:
    return ChatInfo(chat_id=chat_id, **{"kind": "user", "title": "Some Name", **kwargs})


class _Resolver:
    """The numeric half of the Telethon resolver: ids known to the account."""

    def __init__(self, *ids: int) -> None:
        self.ids = ids
        self.titles_scanned: list[str] = []

    async def resolve_by_id(self, numeric_id: int) -> ResolvedEntity | None:
        if numeric_id not in self.ids:
            return None
        return ResolvedEntity(chat_id=numeric_id, title="t", kind="user")

    async def resolve_by_handle(self, handle: str) -> ResolvedEntity | None:
        return None

    async def find_by_title(self, title: str) -> list[ResolvedEntity]:
        self.titles_scanned.append(title)
        return [ResolvedEntity(chat_id=999, title=title, kind="user")]


class _Backend:
    def __init__(
        self,
        *chats: ChatInfo,
        logins: dict[str, int] | None = None,
        shared_ids: tuple[int, ...] = (),
        messages: dict[tuple[int, int], Any] | None = None,
    ) -> None:
        self.chats = {c.chat_id: c for c in chats}
        self.logins = logins or {}
        self.shared_ids = shared_ids
        self.messages = messages or {}
        self.inspected: list[int] = []
        self.read: list[tuple[int, int]] = []

    async def resolve_login(self, login: str) -> int | None:
        return self.logins.get(login.lower())

    async def shares_id(self, chat_id: int) -> bool:
        return chat_id in self.shared_ids

    async def inspect_chat(self, *, chat_id: int, raw: bool = False) -> ChatInfo:
        self.inspected.append(chat_id)
        return self.chats[chat_id]

    async def get_message(self, *, chat_id: int, message_id: int) -> Any:
        self.read.append((chat_id, message_id))
        return self.messages.get((chat_id, message_id))


class _Folders:
    async def list_folders(self) -> list:
        return []


def _write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yml"
    path.write_text(body)
    return path


def _with_access(minimal_config_yaml: str, rules: str) -> str:
    access = textwrap.indent(f"access:\n  rules:\n{textwrap.indent(rules, '    ')}", "  ")
    return minimal_config_yaml.replace(
        "  default_chat_folder:", access + "  default_chat_folder:"
    )


def _patch_backends(
    monkeypatch: pytest.MonkeyPatch, backend: _Backend, resolver: _Resolver
) -> list[str]:
    """Fake the CLI's backends; returns a log of connects and disconnects."""
    log: list[str] = []

    class _Manager:
        async def disconnect(self) -> None:
            log.append("disconnect")

    def _factory(config_path: Path | None) -> Any:
        async def _open() -> Any:
            log.append("open")
            return backend, _Folders(), CachingEntityResolver(resolver)

        return load_config(config_path), _Manager(), _open

    monkeypatch.setattr(cli_main, "_build_lookup_backends", _factory)
    return log


def _lookup(cfg: Path, items: Any) -> Any:
    raw = items if isinstance(items, str) else json.dumps(items)
    return CliRunner().invoke(
        cli_main.app, ["messages", "lookup", "--config", str(cfg)], input=raw
    )


def test_lookup_answers_in_order_over_one_connection(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = _Backend(
        _info(555, username="alice_login"),
        _info(777, kind="supergroup", title="Team", participants_count=34),
    )
    log = _patch_backends(monkeypatch, backend, _Resolver(555, 777))

    result = _lookup(
        cfg,
        [
            {"entity": "777", "message_id": None},
            {"entity": "555", "message_id": None},
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "items": [
            {
                "ok": True,
                "chat": {
                    "chat_id": 777,
                    "kind": "supergroup",
                    "title": "Team",
                    "username": None,
                    "participants_count": 34,
                },
                "message": None,
            },
            {
                "ok": True,
                "chat": {
                    "chat_id": 555,
                    "kind": "user",
                    "title": "Some Name",
                    "username": "alice_login",
                    "participants_count": None,
                },
                "message": None,
            },
        ]
    }
    assert log == ["open", "disconnect"]
    assert backend.read == []


def test_a_failed_item_does_not_fail_its_neighbour(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Broken(_Backend):
        async def inspect_chat(self, *, chat_id: int, raw: bool = False) -> ChatInfo:
            if chat_id == 555:
                raise ValueError("chat 555 is private or inaccessible")
            return await super().inspect_chat(chat_id=chat_id, raw=raw)

    cfg = _write_config(tmp_path, minimal_config_yaml)
    _patch_backends(monkeypatch, _Broken(_info(777)), _Resolver(555, 777))

    result = _lookup(cfg, [{"entity": "555"}, {"entity": "111"}, {"entity": "777"}])

    assert result.exit_code == 0, result.output
    first, second, third = json.loads(result.stdout)["items"]
    assert first == {
        "ok": False,
        "error": "failed",
        "why": "chat 555 is private or inaccessible",
    }
    assert (second["ok"], second["error"]) == (False, "not_found")
    assert third["ok"] is True


def test_no_read_right_is_denied_before_the_chat_is_read(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = "- chat: 777\n  permissions: [read]\n"
    cfg = _write_config(tmp_path, _with_access(minimal_config_yaml, rules))
    backend = _Backend(_info(555), _info(777))
    _patch_backends(monkeypatch, backend, _Resolver(555, 777))

    result = _lookup(
        cfg, [{"entity": "555", "message_id": 5}, {"entity": "777", "message_id": None}]
    )

    assert result.exit_code == 0, result.output
    first, second = json.loads(result.stdout)["items"]
    assert (first["ok"], first["error"]) == (False, "denied")
    assert second["ok"] is True
    assert backend.inspected == [777]
    assert backend.read == []


def test_a_flood_wait_fails_the_whole_command(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Flooded(_Backend):
        async def inspect_chat(self, *, chat_id: int, raw: bool = False) -> ChatInfo:
            raise FloodWaitError(30)

    cfg = _write_config(tmp_path, minimal_config_yaml)
    log = _patch_backends(monkeypatch, _Flooded(), _Resolver(555))

    result = _lookup(cfg, [{"entity": "555"}])

    assert result.exit_code == 1
    assert "messages lookup failed: FLOOD_WAIT 30" in result.output
    assert log == ["open", "disconnect"]


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "{}",
        "[]",
        json.dumps([{"entity": "555"}] * 21),
        '[{"entity": "555", "message_id": 0}]',
        '[{"entity": "555", "message_id": "12"}]',
        '[{"entity": "555", "message_id": true}]',
        '[{"entity": "555", "message_id": 2147483648}]',
        '[{"entity": "555", "messageId": 12}]',
        '[{"message_id": 12}]',
        '["555"]',
    ],
)
def test_bad_input_exits_2_without_connecting(
    raw: str,
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    log = _patch_backends(monkeypatch, _Backend(), _Resolver(555))

    result = _lookup(cfg, raw)

    assert result.exit_code == 2, result.output
    assert log == []


def test_twenty_items_are_accepted(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    _patch_backends(monkeypatch, _Backend(_info(555)), _Resolver(555))

    result = _lookup(cfg, [{"entity": "555"}] * 20)

    assert result.exit_code == 0, result.output
    assert len(json.loads(result.stdout)["items"]) == 20


# ---------------------------------------------------------------------------
# The address
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "entity",
    [
        "@alice_login",
        "@Alice_Login",
        "https://t.me/alice_login",
        "t.me/alice_login",
        "555",
        555,
        "-100555",
        -100555,
        "-555",
    ],
)
def test_accepted_addresses(
    entity: Any, minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = _Backend(
        _info(555, username="alice_login"), logins={"alice_login": 555}
    )
    _patch_backends(monkeypatch, backend, _Resolver(555))

    result = _lookup(cfg, [{"entity": entity}])

    assert result.exit_code == 0, result.output
    [item] = json.loads(result.stdout)["items"]
    assert item["ok"] is True, item
    assert item["chat"]["chat_id"] == 555


@pytest.mark.parametrize(
    "entity",
    [
        "Some Name",
        "alice_login",
        "+15550001122",
        "t.me/+AbCdEf",
        "https://t.me/+AbCdEf",
        "t.me/c/123",
        "t.me/c/123/4",
        "t.me/alice_login/12",
        "t.me/joinchat/AbCdEf",
        "@alice_login ",
        "@",
        "me",
        "0",
        True,
        None,
        555.0,
    ],
)
def test_rejected_addresses_exit_2(
    entity: Any, minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    log = _patch_backends(monkeypatch, _Backend(), _Resolver(555))

    result = _lookup(cfg, [{"entity": entity}])

    assert result.exit_code == 2, result.output
    assert log == []


def test_unknown_login_is_not_found_even_with_a_chat_of_that_title(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    resolver = _Resolver(999)
    backend = _Backend(_info(999, title="alice_login"))
    _patch_backends(monkeypatch, backend, resolver)

    result = _lookup(cfg, [{"entity": "@alice_login"}])

    [item] = json.loads(result.stdout)["items"]
    assert (item["ok"], item["error"]) == (False, "not_found")
    assert resolver.titles_scanned == []
    assert backend.inspected == []


def test_login_whose_number_reaches_another_chat_is_ambiguous(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The user's id is also a known channel's: sending by number reaches the channel.
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = _Backend(
        _info(555, kind="channel", title="News", username="some_channel"),
        logins={"alice_login": 555},
    )
    _patch_backends(monkeypatch, backend, _Resolver(555))

    result = _lookup(cfg, [{"entity": "@alice_login", "message_id": 5}])

    assert json.loads(result.stdout)["items"] == [
        {"ok": False, "error": "failed", "why": "ambiguous id"}
    ]
    assert backend.read == []


def test_login_whose_id_two_kinds_of_peer_hold_is_ambiguous(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = _Backend(
        _info(555, username="alice_login"),
        logins={"alice_login": 555},
        shared_ids=(555,),
    )
    _patch_backends(monkeypatch, backend, _Resolver(555))

    result = _lookup(cfg, [{"entity": "@alice_login"}])

    assert json.loads(result.stdout)["items"] == [
        {"ok": False, "error": "failed", "why": "ambiguous id"}
    ]


def test_a_collectible_username_counts(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = _Backend(
        _info(555, usernames=("Alice_Login",)), logins={"alice_login": 555}
    )
    _patch_backends(monkeypatch, backend, _Resolver(555))

    result = _lookup(cfg, [{"entity": "@alice_login"}])

    [item] = json.loads(result.stdout)["items"]
    assert item["ok"] is True, item


# --- the Telethon adapter ---------------------------------------------------


class _Client:
    def __init__(self, entity: Any = None, error: Exception | None = None) -> None:
        self.entity = entity
        self.error = error
        self.asked: list[Any] = []
        self.session = MemorySession()

    async def get_entity(self, ref: Any) -> Any:
        self.asked.append(ref)
        if self.error is not None:
            raise self.error
        return self.entity


def _user(**kwargs: Any) -> types.User:
    return types.User(id=555, access_hash=1, **kwargs)


def _channel() -> types.Channel:
    return types.Channel(
        id=555, access_hash=2, title="News", photo=types.ChatPhotoEmpty(), date=None
    )


async def test_resolve_login_requires_the_login_on_the_answer() -> None:
    client = _Client(_user(username="Alice_Login"))
    assert await TelethonLookupBackend(client).resolve_login("alice_login") == 555
    assert client.asked == ["@alice_login"]

    collectible = types.Username(username="alice_login", active=True)
    client = _Client(_user(usernames=[collectible]))
    assert await TelethonLookupBackend(client).resolve_login("alice_login") == 555


async def test_resolve_login_refuses_a_chat_telethon_matched_by_name() -> None:
    # Telethon falls back to the session's names when nobody holds the username.
    for entity in (_user(first_name="alice_login"), _user(username="other_login")):
        backend = TelethonLookupBackend(_Client(entity))
        assert await backend.resolve_login("alice_login") is None


async def test_resolve_login_unknown_is_none_and_flood_propagates() -> None:
    for error in (ValueError("no user"), errors.UsernameInvalidError(request=None)):
        backend = TelethonLookupBackend(_Client(error=error))
        assert await backend.resolve_login("alice_login") is None

    flood = errors.FloodWaitError(request=None, capture=30)
    with pytest.raises(FloodWaitError):
        await TelethonLookupBackend(_Client(error=flood)).resolve_login("alice_login")


async def test_shares_id_asks_the_session_for_every_kind() -> None:
    client = _Client()
    backend = TelethonLookupBackend(client)
    client.session.process_entities([_user(username="alice_login")])
    assert await backend.shares_id(555) is False

    client.session.process_entities([_channel()])
    assert await backend.shares_id(555) is True

    client = _Client()
    group = types.Chat(
        id=555,
        title="Team",
        photo=types.ChatPhotoEmpty(),
        participants_count=2,
        date=None,
        version=1,
    )
    client.session.process_entities([_user(username="alice_login"), group])
    assert await TelethonLookupBackend(client).shares_id(555) is True


# ---------------------------------------------------------------------------
# The message replied to
# ---------------------------------------------------------------------------


def test_lookup_reports_the_message_and_refuses_a_missing_one(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    found = LookedUpMessage(
        id=12,
        date="2027-01-01T10:00:00+00:00",
        author="Some Name",
        text="can you do it?",
        media=None,
        topic_id=7,
    )
    backend = _Backend(_info(555), messages={(555, 12): found})
    _patch_backends(monkeypatch, backend, _Resolver(555))

    result = _lookup(
        cfg, [{"entity": "555", "message_id": 12}, {"entity": "555", "message_id": 13}]
    )

    first, second = json.loads(result.stdout)["items"]
    assert first["message"] == {
        "id": 12,
        "date": "2027-01-01T10:00:00+00:00",
        "author": "Some Name",
        "text": "can you do it?",
        "media": None,
        "topic_id": 7,
    }
    assert (second["ok"], second["error"]) == (False, "message_not_found")
    assert "chat" not in second


DATE = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)


def _message(**kwargs: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "id": 12,
        "date": DATE,
        "message": "can you do it?",
        "media": None,
        "reply_to": None,
        "out": False,
        "peer_id": types.PeerUser(555),
        "sender": _user(first_name="Some", last_name="Name"),
        **kwargs,
    }
    message = SimpleNamespace(**fields)

    async def get_sender() -> Any:
        return message.sender

    message.get_sender = get_sender
    return message


class _MessageClient:
    def __init__(self, message: Any, peer: Any = None) -> None:
        self.message = message
        self.peer = peer or types.InputPeerUser(555, 1)
        self.asked: list[int] = []

    async def get_input_entity(self, chat_id: int) -> Any:
        return self.peer

    async def get_messages(self, peer: Any, *, ids: int) -> Any:
        assert peer is self.peer
        self.asked.append(ids)
        return self.message

    async def get_me(self) -> types.User:
        return _user(first_name="Me")


async def _get(client: _MessageClient) -> LookedUpMessage | None:
    return await TelethonLookupBackend(client).get_message(chat_id=555, message_id=12)


async def test_get_message() -> None:
    client = _MessageClient(_message())
    assert await _get(client) == LookedUpMessage(
        id=12,
        date="2027-01-01T10:00:00+00:00",
        author="Some Name",
        text="can you do it?",
        media=None,
        topic_id=None,
    )
    assert client.asked == [12]


async def test_a_deleted_message_is_not_found() -> None:
    assert await _get(_MessageClient(None)) is None


@pytest.mark.parametrize(
    ("peer", "peer_id"),
    [
        (types.InputPeerUser(555, 1), types.PeerUser(777)),
        (types.InputPeerUser(555, 1), types.PeerChat(555)),
        (types.InputPeerChat(555), types.PeerUser(555)),
        (types.InputPeerChannel(555, 2), types.PeerChannel(777)),
    ],
)
async def test_a_message_of_another_chat_is_not_found(peer: Any, peer_id: Any) -> None:
    assert await _get(_MessageClient(_message(peer_id=peer_id), peer)) is None


@pytest.mark.parametrize(
    ("peer", "peer_id"),
    [
        (types.InputPeerChat(555), types.PeerChat(555)),
        (types.InputPeerChannel(555, 2), types.PeerChannel(555)),
        (types.InputPeerSelf(), types.PeerUser(555)),
    ],
)
async def test_a_message_of_this_chat_is_found(peer: Any, peer_id: Any) -> None:
    assert await _get(_MessageClient(_message(peer_id=peer_id), peer)) is not None


@pytest.mark.parametrize(
    ("header", "topic_id"),
    [
        (types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=7), 7),
        (
            types.MessageReplyHeader(
                forum_topic=True, reply_to_msg_id=9, reply_to_top_id=7
            ),
            7,
        ),
        # A reply thread outside a forum has a top id too, and no topic.
        (types.MessageReplyHeader(reply_to_msg_id=9, reply_to_top_id=7), None),
    ],
)
async def test_topic_id(header: Any, topic_id: int | None) -> None:
    found = await _get(_MessageClient(_message(reply_to=header)))
    assert found is not None
    assert found.topic_id == topic_id


async def test_an_attachment_without_text_is_named_by_its_kind() -> None:
    found = await _get(
        _MessageClient(_message(message="", media=types.MessageMediaPhoto()))
    )
    assert found is not None
    assert (found.text, found.media) == ("", "photo")


async def test_my_own_private_message_has_me_as_author() -> None:
    found = await _get(_MessageClient(_message(sender=None, out=True)))
    assert found is not None
    assert found.author == "Me"


async def test_a_flood_wait_reading_the_message_propagates() -> None:
    class _Flooded(_MessageClient):
        async def get_messages(self, peer: Any, *, ids: int) -> Any:
            raise errors.FloodWaitError(request=None, capture=30)

    with pytest.raises(FloodWaitError):
        await _get(_Flooded(None))


# ---------------------------------------------------------------------------
# What a later item, a dead session or an unknown sender must not get past
# ---------------------------------------------------------------------------


def test_a_later_item_can_make_an_earlier_id_ambiguous(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Resolving the second login teaches the session another peer under 555.
    class _Learning(_Backend):
        async def resolve_login(self, login: str) -> int | None:
            if login == "some_channel":
                self.shared_ids = (555,)
            return await super().resolve_login(login)

    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = _Learning(
        _info(555, username="alice_login"),
        logins={"alice_login": 555, "some_channel": 555},
    )
    _patch_backends(monkeypatch, backend, _Resolver(555))

    result = _lookup(cfg, [{"entity": "@alice_login"}, {"entity": "@some_channel"}])

    first, _ = json.loads(result.stdout)["items"]
    assert first == {"ok": False, "error": "failed", "why": "ambiguous id"}


def test_a_number_two_kinds_of_peer_hold_is_ambiguous(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = _Backend(_info(555), _info(777), shared_ids=(555,))
    _patch_backends(monkeypatch, backend, _Resolver(555, 777))

    result = _lookup(cfg, [{"entity": "555"}, {"entity": "777"}])

    first, second = json.loads(result.stdout)["items"]
    assert first == {"ok": False, "error": "failed", "why": "ambiguous id"}
    assert second["ok"] is True


def test_a_revoked_session_fails_the_whole_command(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The resolver lets such an RPC error out untranslated.
    class _Revoked(_Resolver):
        async def resolve_by_id(self, numeric_id: int) -> ResolvedEntity | None:
            raise errors.SessionRevokedError(request=None)

    cfg = _write_config(tmp_path, minimal_config_yaml)
    _patch_backends(monkeypatch, _Backend(), _Revoked())

    result = _lookup(cfg, [{"entity": "555"}])

    assert result.exit_code == 1, result.stdout
    assert "account safety error" in result.output
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("peer", "peer_id"),
    [
        (types.InputPeerChannel(555, 2), types.PeerChannel(555)),
        (types.InputPeerChat(555), types.PeerChat(555)),
    ],
)
async def test_an_unknown_sender_outside_a_private_chat_is_not_me(
    peer: Any, peer_id: Any
) -> None:
    message = _message(sender=None, out=True, peer_id=peer_id)
    found = await _get(_MessageClient(message, peer))
    assert found is not None
    assert found.author is None


def test_a_dead_session_behind_the_real_resolver_fails_the_command(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its peer probes swallow the error, and the dialog walk after them raises it.
    class _Dead:
        async def get_entity(self, ref: Any) -> Any:
            raise errors.SessionRevokedError(request=None)

        async def iter_dialogs(self) -> Any:
            raise errors.SessionRevokedError(request=None)
            yield

    cfg = _write_config(tmp_path, minimal_config_yaml)
    _patch_backends(monkeypatch, _Backend(), TelethonResolverBackend(_Dead()))

    result = _lookup(cfg, [{"entity": "555"}])

    assert result.exit_code == 1, result.stdout
    assert "account safety error" in result.output
    assert result.stdout == ""

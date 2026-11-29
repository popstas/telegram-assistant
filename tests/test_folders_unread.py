"""Tests for ``folders unread`` — unread counters of one folder's chats.

Covers the domain function (folder picking, batching), the Telethon adapter
(``getPeerDialogs`` mapping: ``unread_count``, ``unread_mark``, archive,
missing dialog, Saved Messages, flood wait) and the CLI command, all with
fakes — no Telegram traffic.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from telegram_assistant.cli import main as cli_main
from telegram_assistant.folders import (
    ChatUnread,
    FolderIdMismatchError,
    FolderNotFoundError,
    FolderPeers,
    folder_unread,
)
from telegram_assistant.folders.telethon_backend import TelethonFolderBackend
from telegram_assistant.worker.queue import FloodWaitError

# ---------------------------------------------------------------------------
# Telethon doubles
# ---------------------------------------------------------------------------


class InputPeerUser:
    def __init__(self, user_id: int) -> None:
        self.user_id = user_id


class InputPeerChannel:
    def __init__(self, channel_id: int) -> None:
        self.channel_id = channel_id


class InputPeerChat:
    def __init__(self, chat_id: int) -> None:
        self.chat_id = chat_id


class InputPeerSelf:
    pass


class PeerUser:
    def __init__(self, user_id: int) -> None:
        self.user_id = user_id


class PeerChat:
    def __init__(self, chat_id: int) -> None:
        self.chat_id = chat_id


class Channel:
    def __init__(self, id: int, title: str) -> None:
        self.id = id
        self.title = title


class Chat:
    def __init__(self, id: int, title: str) -> None:
        self.id = id
        self.title = title


def _user(id: int, first: str, last: str | None = None) -> Any:
    return SimpleNamespace(id=id, first_name=first, last_name=last, username=None)


def _dialog(
    peer: Any, *, unread: int = 0, mark: bool | None = None, folder_id: int | None = None
) -> Any:
    return SimpleNamespace(
        peer=peer, unread_count=unread, unread_mark=mark, folder_id=folder_id
    )


class _Filter:
    def __init__(self, *, id: int | None, title: Any, include=None, pinned=None) -> None:
        self.id = id
        self.title = title
        self.include_peers = include or []
        self.pinned_peers = pinned or []


class _FakeClient:
    """Answers ``GetDialogFiltersRequest`` and ``GetPeerDialogsRequest``."""

    def __init__(
        self,
        *,
        filters: list[Any] | None = None,
        dialogs: list[Any] | None = None,
        users: list[Any] | None = None,
        chats: list[Any] | None = None,
        me_id: int = 999,
        flood: bool = False,
    ) -> None:
        self.filters = filters or []
        self.dialogs = dialogs or []
        self.users = users or []
        self.chats = chats or []
        self.me_id = me_id
        self.flood = flood
        self.requests: list[Any] = []
        self.get_me_calls = 0

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        name = type(request).__name__
        if self.flood:
            err = type("FloodWaitError", (Exception,), {})("flood")
            err.seconds = 12
            raise err
        if name == "GetDialogFiltersRequest":
            return SimpleNamespace(filters=self.filters)
        if name == "GetPeerDialogsRequest":
            return SimpleNamespace(
                dialogs=self.dialogs, users=self.users, chats=self.chats, messages=[]
            )
        raise AssertionError(f"unexpected (non read-only?) request {name}")

    async def get_me(self) -> Any:
        self.get_me_calls += 1
        return SimpleNamespace(id=self.me_id)

    async def get_entity(self, peer: Any) -> Any:  # pragma: no cover
        raise AssertionError("folders unread must not call get_entity")


# ---------------------------------------------------------------------------
# Telethon adapter
# ---------------------------------------------------------------------------


async def test_peer_dialogs_maps_unread_mark_archive_and_missing() -> None:
    client = _FakeClient(
        dialogs=[
            # out of input order on purpose: getPeerDialogs promises no order
            _dialog(PeerUser(2), unread=0, mark=True),
            _dialog(PeerUser(1), unread=3),
            _dialog(PeerUser(3), unread=0, folder_id=1),
        ],
        users=[_user(1, "Ann"), _user(2, "Bob", "B"), _user(3, "Cid")],
    )
    backend = TelethonFolderBackend(client)
    peers = [InputPeerUser(1), InputPeerUser(2), InputPeerUser(3), InputPeerUser(4)]

    result = await backend.peer_dialogs(peers)

    assert result == [
        ChatUnread(1, "Ann", 3, False, False),
        ChatUnread(2, "Bob B", 0, True, False),
        ChatUnread(3, "Cid", 0, False, True),
        ChatUnread(4, "", None, False, None),
    ]
    assert [c.is_unread for c in result] == [True, True, False, False]
    (request,) = client.requests
    assert type(request).__name__ == "GetPeerDialogsRequest"
    assert [p.peer for p in request.peers] == peers


async def test_peer_dialogs_keeps_chat_and_user_with_same_id_apart() -> None:
    client = _FakeClient(
        dialogs=[_dialog(PeerChat(5), unread=1), _dialog(PeerUser(5), unread=0)],
        users=[_user(5, "Eve")],
        chats=[Chat(5, "Group")],
    )
    result = await TelethonFolderBackend(client).peer_dialogs(
        [InputPeerUser(5), InputPeerChat(5)]
    )
    assert result == [
        ChatUnread(5, "Eve", 0, False, False),
        ChatUnread(5, "Group", 1, False, False),
    ]


async def test_peer_dialogs_channel_title_and_saved_messages() -> None:
    client = _FakeClient(
        dialogs=[
            _dialog(SimpleNamespace(channel_id=77), unread=2),
            _dialog(PeerUser(999), unread=0),
        ],
        users=[_user(999, "Me")],
        chats=[Channel(77, "Team")],
        me_id=999,
    )
    backend = TelethonFolderBackend(client)
    result = await backend.peer_dialogs([InputPeerChannel(77), InputPeerSelf()])
    assert result == [
        ChatUnread(77, "Team", 2, False, False),
        ChatUnread(999, "Me", 0, False, False),
    ]
    await backend.peer_dialogs([InputPeerSelf()])
    assert client.get_me_calls == 1


async def test_peer_dialogs_empty_batch_issues_no_rpc() -> None:
    client = _FakeClient()
    assert await TelethonFolderBackend(client).peer_dialogs([]) == []
    assert client.requests == []


async def test_peer_dialogs_translates_flood_wait() -> None:
    backend = TelethonFolderBackend(_FakeClient(flood=True))
    with pytest.raises(FloodWaitError) as info:
        await backend.peer_dialogs([InputPeerUser(1)])
    assert info.value.seconds == 12


async def test_list_folder_peers_pinned_then_include_skips_default() -> None:
    p1, p2 = InputPeerUser(1), InputPeerUser(2)
    client = _FakeClient(
        filters=[
            SimpleNamespace(),  # DialogFilterDefault: no id, no title
            _Filter(id=24, title=SimpleNamespace(text="EM P"), include=[p2], pinned=[p1]),
        ]
    )
    result = await TelethonFolderBackend(client).list_folder_peers()
    assert result == [FolderPeers(24, "EM P", [p1, p2])]


# ---------------------------------------------------------------------------
# Domain
# ---------------------------------------------------------------------------


class FakeUnreadBackend:
    def __init__(self, folders: list[FolderPeers], states: dict[int, ChatUnread]) -> None:
        self.folders = folders
        self.states = states
        self.batches: list[list[Any]] = []

    async def list_folder_peers(self) -> list[FolderPeers]:
        return self.folders

    async def peer_dialogs(self, peers: list[Any]) -> list[ChatUnread]:
        self.batches.append(list(peers))
        return [
            self.states.get(p, ChatUnread(p, "", None, False, None)) for p in peers
        ]


def _state(chat_id: int, unread: int | None, mark: bool = False, archived=False):
    return ChatUnread(chat_id, f"chat {chat_id}", unread, mark, archived)


async def test_folder_unread_counts_unread_count_mark_and_archived() -> None:
    backend = FakeUnreadBackend(
        [FolderPeers(24, "EM P", [1, 2, 3, 4, 5]), FolderPeers(9, "Other", [6])],
        {
            1: _state(1, 4),
            2: _state(2, 0, mark=True),
            3: _state(3, 2, archived=True),
            4: _state(4, 0, archived=True),
            # 5 has no dialog
        },
    )
    snapshot = await folder_unread(backend, folder_name="EM P")
    payload = snapshot.to_dict()
    assert payload["folder_id"] == 24
    assert payload["chats_count"] == 5
    assert payload["unread_chats"] == 3
    assert payload["chats"][2] == {
        "chat_id": 3,
        "title": "chat 3",
        "unread_count": 2,
        "unread_mark": False,
        "archived": True,
    }
    assert payload["chats"][4]["unread_count"] is None


async def test_folder_unread_batches_peers() -> None:
    peers = list(range(1, 251))
    backend = FakeUnreadBackend(
        [FolderPeers(24, "EM P", peers)], {p: _state(p, 1) for p in peers}
    )
    snapshot = await folder_unread(backend, folder_name="EM P")
    assert [len(b) for b in backend.batches] == [100, 100, 50]
    assert [c.chat_id for c in snapshot.chats] == peers
    assert snapshot.unread_chats == 250


async def test_folder_unread_empty_folder_issues_no_dialog_rpc() -> None:
    backend = FakeUnreadBackend([FolderPeers(24, "EM P", [])], {})
    snapshot = await folder_unread(backend, folder_name="EM P")
    assert snapshot.to_dict()["unread_chats"] == 0
    assert backend.batches == []


async def test_folder_unread_unknown_folder_and_id_mismatch() -> None:
    backend = FakeUnreadBackend([FolderPeers(24, "EM P", [1])], {})
    with pytest.raises(FolderNotFoundError):
        await folder_unread(backend, folder_name="Nope")
    with pytest.raises(FolderIdMismatchError):
        await folder_unread(backend, folder_name="EM P", folder_id=25)
    assert backend.batches == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _patch_cli_backend(monkeypatch: pytest.MonkeyPatch, backend: Any) -> None:
    class _FakeManager:
        async def disconnect(self) -> None:
            return None

    def _factory(config_path: Path | None) -> Any:
        from telegram_assistant.config import load_config

        async def _open() -> Any:
            return backend

        return load_config(config_path), _FakeManager(), _open

    monkeypatch.setattr(cli_main, "_build_folder_backend", _factory)


def _config(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "config.yml"
    p.write_text(body)
    return p


def test_cli_folders_unread_outputs_payload(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeUnreadBackend(
        [FolderPeers(24, "EM P", [1, 2, 3])],
        {1: _state(1, 0, mark=True), 2: _state(2, 0), 3: _state(3, 5, archived=True)},
    )
    _patch_cli_backend(monkeypatch, backend)
    result = CliRunner().invoke(
        cli_main.app,
        [
            "folders",
            "unread",
            "--folder-name",
            "EM P",
            "--folder-id",
            "24",
            "--config",
            str(_config(tmp_path, minimal_config_yaml)),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["unread_chats"] == 2
    assert payload["chats_count"] == 3
    assert set(payload) == {
        "folder_id",
        "folder_name",
        "chats_count",
        "unread_chats",
        "chats",
    }


def test_cli_folders_unread_uses_default_folder(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = _config(tmp_path, minimal_config_yaml)
    from telegram_assistant.config import load_config

    default = load_config(config_file).telegram.default_chat_folder
    backend = FakeUnreadBackend(
        [FolderPeers(default.folder_id or 1, default.folder_name, [1])],
        {1: _state(1, 1)},
    )
    _patch_cli_backend(monkeypatch, backend)
    result = CliRunner().invoke(
        cli_main.app, ["folders", "unread", "--config", str(config_file)]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["folder_name"] == default.folder_name
    assert payload["unread_chats"] == 1


def test_cli_folders_unread_unknown_folder_exits_2(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_cli_backend(monkeypatch, FakeUnreadBackend([FolderPeers(24, "EM P", [])], {}))
    result = CliRunner().invoke(
        cli_main.app,
        [
            "folders",
            "unread",
            "--folder-name",
            "Nope",
            "--config",
            str(_config(tmp_path, minimal_config_yaml)),
        ],
    )
    assert result.exit_code == 2
    assert "not found" in result.output


def test_cli_folders_unread_flood_wait_exits_1(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Flooding(FakeUnreadBackend):
        async def peer_dialogs(self, peers: list[Any]) -> list[ChatUnread]:
            raise FloodWaitError(30)

    _patch_cli_backend(monkeypatch, _Flooding([FolderPeers(24, "EM P", [1])], {}))
    result = CliRunner().invoke(
        cli_main.app,
        [
            "folders",
            "unread",
            "--folder-name",
            "EM P",
            "--config",
            str(_config(tmp_path, minimal_config_yaml)),
        ],
    )
    assert result.exit_code == 1
    assert "FLOOD_WAIT" in result.output
    assert "30s" in result.output

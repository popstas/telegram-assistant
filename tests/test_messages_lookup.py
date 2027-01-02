"""``messages lookup``: who a message goes to and what it replies to.

The card a human approves shows what this command answered, so a wrong chat or
a foreign quote here is a message to the wrong person.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from telegram_assistant.chats import ChatInfo
from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config
from telegram_assistant.entities import CachingEntityResolver, ResolvedEntity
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
        messages: dict[tuple[int, int], Any] | None = None,
    ) -> None:
        self.chats = {c.chat_id: c for c in chats}
        self.logins = logins or {}
        self.messages = messages or {}
        self.inspected: list[int] = []
        self.read: list[tuple[int, int]] = []

    async def resolve_login(self, login: str) -> int | None:
        return self.logins.get(login.lower())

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

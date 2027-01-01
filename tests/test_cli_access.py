"""CLI tests for Task 4 — the ``messages recent`` read op, ``--entity``
resolution, and access-denied / entity-error exit codes.

The CLI builds its backends via the ``_build_message_read_backends`` /
``_build_message_backends`` factories; we monkeypatch those to inject fakes so
no real Telegram traffic happens.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config
from telegram_assistant.entities import (
    AmbiguousEntityError,
    EntityNotFoundError,
    ResolvedEntity,
)
from telegram_assistant.messages import RecentMessage
from telegram_assistant.persistence import OperationStore


def _write_config(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "config.yml"
    p.write_text(body)
    return p


class _FakeManager:
    async def get_client(self) -> Any:  # pragma: no cover - not used by fakes
        return object()

    async def disconnect(self) -> None:
        return None


class FakeReadBackend:
    def __init__(self, messages: list[RecentMessage]) -> None:
        self._messages = messages
        self.calls: list[dict[str, int]] = []

    async def get_recent_messages(
        self, *, chat_id: int, limit: int = 5
    ) -> list[RecentMessage]:
        self.calls.append({"chat_id": chat_id, "limit": limit})
        return self._messages[:limit]


class FakeFolderBackend:
    async def list_folders(self) -> list:
        return []


class FakeResolver:
    def __init__(self, *, mapping=None, error: Exception | None = None) -> None:
        self._mapping = mapping or {}
        self._error = error

    async def resolve(self, ref) -> ResolvedEntity:
        if self._error is not None:
            raise self._error
        return ResolvedEntity(
            chat_id=self._mapping[str(ref)], title=str(ref), kind="channel"
        )


def _patch_read_backends(
    monkeypatch: pytest.MonkeyPatch,
    read_backend: FakeReadBackend,
    resolver: FakeResolver,
) -> None:
    def _factory(config_path: Path | None) -> Any:
        from telegram_assistant.config import load_config

        config = load_config(config_path)

        async def _open() -> Any:
            return read_backend, FakeFolderBackend(), resolver

        return config, _FakeManager(), _open

    monkeypatch.setattr(cli_main, "_build_message_read_backends", _factory)


def _messages(n: int) -> list[RecentMessage]:
    return [
        RecentMessage(id=i, sender=None, date=None, reply_to=None, text=f"m{i}")
        for i in range(1, n + 1)
    ]


def _run(args: list[str]) -> Any:
    return CliRunner().invoke(cli_main.app, args)


# ---------------------------------------------------------------------------
# messages recent
# ---------------------------------------------------------------------------


def test_recent_default_limit(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = FakeReadBackend(_messages(10))
    _patch_read_backends(monkeypatch, backend, FakeResolver())

    result = _run(
        ["messages", "recent", "--chat-id", "-100", "--config", str(cfg)]
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["count"] == 5
    assert backend.calls == [{"chat_id": -100, "limit": 5}]


def test_recent_limit_override(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = FakeReadBackend(_messages(10))
    _patch_read_backends(monkeypatch, backend, FakeResolver())

    result = _run(
        ["messages", "recent", "--chat-id", "-100", "--limit", "2", "--config", str(cfg)]
    )
    assert result.exit_code == 0, result.stdout
    assert backend.calls[-1]["limit"] == 2


def test_recent_via_entity(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    backend = FakeReadBackend(_messages(3))
    resolver = FakeResolver(mapping={"@client": -100999})
    _patch_read_backends(monkeypatch, backend, resolver)

    result = _run(
        ["messages", "recent", "--entity", "@client", "--config", str(cfg)]
    )
    assert result.exit_code == 0, result.stdout
    assert backend.calls[-1]["chat_id"] == -100999


def test_recent_requires_one_ref(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    _patch_read_backends(monkeypatch, FakeReadBackend([]), FakeResolver())
    result = _run(["messages", "recent", "--config", str(cfg)])
    assert result.exit_code == 2


def test_recent_entity_not_found_exit_2(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    resolver = FakeResolver(error=EntityNotFoundError("no entity"))
    _patch_read_backends(monkeypatch, FakeReadBackend([]), resolver)
    result = _run(
        ["messages", "recent", "--entity", "@ghost", "--config", str(cfg)]
    )
    assert result.exit_code == 2


def test_recent_entity_ambiguous_exit_2(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, minimal_config_yaml)
    resolver = FakeResolver(error=AmbiguousEntityError(ref="Team", matches=[1, 2]))
    _patch_read_backends(monkeypatch, FakeReadBackend([]), resolver)
    result = _run(["messages", "recent", "--entity", "Team", "--config", str(cfg)])
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# access-denied exit code
# ---------------------------------------------------------------------------


def _config_deny_all(minimal_config_yaml: str) -> str:
    # Insert a present-but-empty access policy (deny-by-default) under telegram.
    access = textwrap.indent("access:\n  rules: []\n", "  ")
    return minimal_config_yaml.replace(
        "  default_chat_folder:",
        access + "  default_chat_folder:",
    )


def test_recent_access_denied_exit_3(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, _config_deny_all(minimal_config_yaml))
    backend = FakeReadBackend(_messages(5))
    _patch_read_backends(monkeypatch, backend, FakeResolver())

    result = _run(
        ["messages", "recent", "--chat-id", "-100", "--config", str(cfg)]
    )
    assert result.exit_code == cli_main.ACCESS_DENIED_EXIT_CODE
    assert backend.calls == []


# ---------------------------------------------------------------------------
# messages send --approved (write_ask)
# ---------------------------------------------------------------------------


class _SendBackend:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> int:
        self.sent.append(kwargs)
        return 42


def _patch_send_backends(
    monkeypatch: pytest.MonkeyPatch, backend: _SendBackend, database: Path
) -> list[str]:
    """Fake the CLI's send backends; returns a log of backend openings."""
    opened: list[str] = []

    class _Manager:
        async def get_client(self) -> Any:
            return object()

        async def disconnect(self) -> None:
            return None

    def _factory(config_path: Path | None) -> Any:
        async def _open() -> Any:
            opened.append("open")
            return backend, backend, None

        return load_config(config_path), _Manager(), OperationStore(database), _open

    monkeypatch.setattr(cli_main, "_build_message_backends", _factory)
    return opened


def _config_all(minimal_config_yaml: str, permission: str) -> str:
    access = textwrap.indent(
        f"access:\n  rules:\n    - all: true\n      permissions: [{permission}]\n", "  "
    )
    return minimal_config_yaml.replace(
        "  default_chat_folder:",
        access + "  default_chat_folder:",
    )


def _send_args(cfg: Path, *extra: str) -> list[str]:
    return ["messages", "send", "--text", "hi", "--config", str(cfg), *extra]


def test_approved_send_to_write_ask_chat(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, _config_all(minimal_config_yaml, "write_ask"))
    backend = _SendBackend()
    _patch_send_backends(monkeypatch, backend, tmp_path / "state.db")
    text = "__init__ **a** [b](https://example.com) 🙂\n\nlast"

    result = _run(
        [
            "messages", "send", "--chat-id", "-100", "--topic-id", "7",
            "--text", text, "--parse-mode", "plain", "--approved",
            "--operation-id", "k1", "--config", str(cfg),
        ]
    )

    assert result.exit_code == 0, result.output
    assert backend.sent == [
        {"chat_id": -100, "text": text, "topic_id": 7, "parse_mode": "plain"}
    ]


def test_unapproved_send_to_write_ask_chat_exit_3(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, _config_all(minimal_config_yaml, "write_ask"))
    backend = _SendBackend()
    _patch_send_backends(monkeypatch, backend, tmp_path / "state.db")

    result = _run(_send_args(cfg, "--chat-id", "-100"))

    assert result.exit_code == cli_main.ACCESS_DENIED_EXIT_CODE, result.output
    assert "requires human approval" in result.output
    assert backend.sent == []


def test_approved_send_to_read_only_chat_exit_3(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, _config_all(minimal_config_yaml, "read"))
    backend = _SendBackend()
    _patch_send_backends(monkeypatch, backend, tmp_path / "state.db")

    result = _run(_send_args(cfg, "--chat-id", "-100", "--approved"))

    assert result.exit_code == cli_main.ACCESS_DENIED_EXIT_CODE, result.output
    assert backend.sent == []


@pytest.mark.parametrize("dry_run", [False, True], ids=["send", "dry-run"])
@pytest.mark.parametrize(
    "flag",
    ["--mass", "--file", "--file-url", "--schedule-at", "--delay", "--rich-markdown"],
)
def test_approved_rejects_what_no_human_reviewed(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    dry_run: bool,
) -> None:
    cfg = _write_config(tmp_path, _config_all(minimal_config_yaml, "write"))
    backend = _SendBackend()
    opened = _patch_send_backends(monkeypatch, backend, tmp_path / "state.db")
    attachment = tmp_path / "a.txt"
    attachment.write_text("x")
    article = tmp_path / "a.md"
    article.write_text("# t")
    extra = {
        "--mass": ["--text", "hi", "--mass", "--topic-name", "t"],
        "--file": ["--text", "hi", "--chat-id", "-100", "--file", str(attachment)],
        "--file-url": [
            "--text", "hi", "--chat-id", "-100",
            "--file-url", "https://example.com/a.txt",
        ],
        "--schedule-at": [
            "--text", "hi", "--chat-id", "-100",
            "--schedule-at", "2099-01-01T00:00:00+00:00",
        ],
        "--delay": ["--text", "hi", "--chat-id", "-100", "--delay", "1h"],
        "--rich-markdown": ["--chat-id", "-100", "--rich-markdown", str(article)],
    }[flag]
    if dry_run:
        extra = [*extra, "--dry-run"]

    result = _run(["messages", "send", "--approved", "--config", str(cfg), *extra])

    assert result.exit_code == 2, result.output
    assert "--approved cannot be combined" in result.output
    assert opened == []
    assert backend.sent == []


def test_approved_send_is_literal_without_parse_mode(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path, _config_all(minimal_config_yaml, "write_ask"))
    backend = _SendBackend()
    _patch_send_backends(monkeypatch, backend, tmp_path / "state.db")

    result = _run(_send_args(cfg, "--chat-id", "-100", "--approved"))

    assert result.exit_code == 0, result.output
    assert backend.sent == [
        {"chat_id": -100, "text": "hi", "topic_id": None, "parse_mode": "plain"}
    ]


@pytest.mark.parametrize("dry_run", [False, True], ids=["send", "dry-run"])
@pytest.mark.parametrize("parse_mode", ["md", "markdown", "html"])
def test_approved_rejects_formatting_parse_modes(
    minimal_config_yaml: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parse_mode: str,
    dry_run: bool,
) -> None:
    cfg = _write_config(tmp_path, _config_all(minimal_config_yaml, "write"))
    backend = _SendBackend()
    opened = _patch_send_backends(monkeypatch, backend, tmp_path / "state.db")
    args = ["--chat-id", "-100", "--approved", "--parse-mode", parse_mode]
    if dry_run:
        args.append("--dry-run")

    result = _run(_send_args(cfg, *args))

    assert result.exit_code == 2, result.output
    assert "--approved cannot be combined" in result.output
    assert opened == []
    assert backend.sent == []

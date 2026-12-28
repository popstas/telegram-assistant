"""Tests for Task 5 — edit surfaces (CLI + HTTP).

The edit-message *domain* op, the ``edit_only_session_messages`` config flag,
and the authorizer resolution are covered in ``test_messages_edit.py`` /
``test_access.py``; this module exercises the wiring through each runtime
surface:

* the CLI ``messages edit`` command (exit codes, dry-run, session-limit);
* the HTTP ``POST /telegram/messages/edit`` endpoint (status codes incl.
  503/403/400, end-to-end session-limit honoring a freshly-sent message).

MCP wiring is exercised in ``test_mcp_tools.py`` /
``test_mcp_mount.py``.
"""

from __future__ import annotations

import json
import tempfile
import textwrap
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config_from_text
from telegram_assistant.http_api import create_app
from telegram_assistant.messages.editing import MessageEditRejected
from telegram_assistant.persistence import OperationStore
from telegram_assistant.worker.queue import FloodWaitError

AUTH = {"Authorization": "Bearer secret_token"}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeEditBackend:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._error = error

    async def edit_message(self, *, chat_id: int, message_id: int, text: str) -> int:
        self.calls.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text}
        )
        if self._error is not None:
            raise self._error
        return message_id


class FakeMessageBackend:
    def __init__(self, *, message_id: int = 777) -> None:
        self.sent: list[dict[str, Any]] = []
        self._message_id = message_id

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        topic_id: int | None = None,
        files: tuple[str, ...] = (),
        schedule_at: object | None = None,
    ) -> int:
        self.sent.append({"chat_id": chat_id, "text": text})
        return self._message_id


def _config_with_access(access_block: str | None) -> str:
    base = textwrap.dedent(
        """
        telegram:
          api_id: 123456
          api_hash: "telegram_api_hash"
          session_path: /data/telegram-assistant.session
          default_chat_folder:
            folder_id: 2
            folder_name: "Planfix clients"
        {access}
        http:
          host: "0.0.0.0"
          port: 8085
          bearer_token: "secret_token"
        logging:
          level: INFO
        """
    )
    indented = ""
    if access_block is not None:
        indented = textwrap.indent(access_block, "  ")
    return base.format(access=indented).strip()


def _make_store() -> OperationStore:
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp.close()
    return OperationStore(Path(tmp.name))


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class FakeResolver:
    """Entity resolver double: ``@ref -> bare chat id``, as Telethon returns."""

    def __init__(self, mapping: dict[str, int]) -> None:
        self._mapping = mapping
        self.calls: list[str] = []

    async def resolve(self, ref: object) -> Any:
        from telegram_assistant.entities import EntityNotFoundError, ResolvedEntity

        self.calls.append(str(ref))
        if str(ref) not in self._mapping:
            raise EntityNotFoundError(str(ref))
        return ResolvedEntity(
            chat_id=self._mapping[str(ref)], title=str(ref), kind="channel"
        )


class FakeFolderBackend:
    """Folder backend double exposing folders with named chats."""

    def __init__(self, folders: dict[str, tuple[int, dict[str, int]]]) -> None:
        self._folders = folders

    async def list_folders(self) -> list[Any]:
        from telegram_assistant.folders.service import FolderChat, FolderSnapshot

        return [
            FolderSnapshot(
                folder_id=folder_id,
                folder_name=name,
                chats=[
                    FolderChat(chat_id=cid, title=title) for title, cid in chats.items()
                ],
            )
            for name, (folder_id, chats) in self._folders.items()
        ]


def _http_client(
    *,
    access_block: str | None = None,
    edit_backend: FakeEditBackend | None = None,
    message_backend: FakeMessageBackend | None = None,
    has_edit_factory: bool = True,
    resolver: FakeResolver | None = None,
    folder_backend: FakeFolderBackend | None = None,
) -> TestClient:
    config = load_config_from_text(_config_with_access(access_block))
    app = create_app(
        config,
        session_manager=None,
        edit_backend_factory=(
            (lambda _r: edit_backend) if has_edit_factory else (lambda _r: None)
        ),
        message_backend_factory=(
            (lambda _r: message_backend) if message_backend is not None else (lambda _r: None)
        ),
        folder_backend_factory=lambda _r: folder_backend,
        resolver_factory=lambda _r: resolver,
        operation_store=_make_store(),
    )
    return TestClient(app)


def test_http_edit_session_limit_blocks_unsent_message() -> None:
    # No access block -> allow-all authorizer, but edit_only_session_messages
    # defaults to true: an id this process never sent is rejected with 403.
    backend = FakeEditBackend()
    client = _http_client(edit_backend=backend)
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 999, "text": "new"},
        headers=AUTH,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error"] == "edit_forbidden"
    assert resp.json()["detail"]["message_id"] == 999
    assert backend.calls == []


def test_http_edit_end_to_end_allows_sent_message() -> None:
    # Send a message through the same app (records the id in the process
    # registry), then edit it: the default session-limit lets it through.
    message_backend = FakeMessageBackend(message_id=555)
    edit_backend = FakeEditBackend()
    client = _http_client(
        edit_backend=edit_backend, message_backend=message_backend
    )

    send = client.post(
        "/telegram/messages",
        json={"telegram_chat_id": -100123, "text": "hello"},
        headers=AUTH,
    )
    assert send.status_code == 200, send.text
    sent_id = send.json()["telegram_message_id"]
    assert sent_id == 555

    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": sent_id, "text": "bye"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["telegram_message_id"] == sent_id
    assert body["text"] == "bye"
    assert body["dry_run"] is False
    assert edit_backend.calls == [
        {"chat_id": -100123, "message_id": sent_id, "text": "bye"}
    ]


def test_http_edit_flag_off_allows_arbitrary_ids() -> None:
    backend = FakeEditBackend()
    client = _http_client(
        access_block=(
            "access:\n  rules:\n    - all: true\n      permission: write\n"
            "  edit_only_session_messages: false\n"
        ),
        edit_backend=backend,
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 42, "text": "patched"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["text"] == "patched"
    assert backend.calls == [
        {"chat_id": -100123, "message_id": 42, "text": "patched"}
    ]


_FREE_EDIT_ACCESS = (
    "access:\n  rules:\n    - all: true\n      permission: write\n"
    "  edit_only_session_messages: false\n"
)


def test_http_edit_via_entity() -> None:
    """`entity` is a documented target shape; it must reach the backend."""
    backend = FakeEditBackend()
    resolver = FakeResolver({"@client": 100123})
    client = _http_client(
        access_block=_FREE_EDIT_ACCESS, edit_backend=backend, resolver=resolver
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"entity": "@client", "message_id": 42, "text": "patched"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["telegram_chat_id"] == 100123
    assert backend.calls[-1]["chat_id"] == 100123
    assert resolver.calls == ["@client"]


def test_http_edit_unknown_entity_is_404() -> None:
    backend = FakeEditBackend()
    client = _http_client(
        access_block=_FREE_EDIT_ACCESS,
        edit_backend=backend,
        resolver=FakeResolver({}),
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"entity": "@nope", "message_id": 42, "text": "patched"},
        headers=AUTH,
    )
    assert resp.status_code == 404, resp.text
    assert backend.calls == []


def test_http_edit_via_chat_name_in_folder() -> None:
    backend = FakeEditBackend()
    folders = FakeFolderBackend({"Clients": (2, {"Client chat": -100777})})
    client = _http_client(
        access_block=_FREE_EDIT_ACCESS, edit_backend=backend, folder_backend=folders
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={
            "chat_name": "Client chat",
            "folder_name": "Clients",
            "message_id": 42,
            "text": "patched",
        },
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["telegram_chat_id"] == -100777
    assert resp.json()["chat_name"] == "Client chat"
    assert backend.calls[-1]["chat_id"] == -100777


def test_http_edit_unknown_chat_name_is_404() -> None:
    backend = FakeEditBackend()
    folders = FakeFolderBackend({"Clients": (2, {"Client chat": -100777})})
    client = _http_client(
        access_block=_FREE_EDIT_ACCESS, edit_backend=backend, folder_backend=folders
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={
            "chat_name": "Missing",
            "folder_name": "Clients",
            "message_id": 42,
            "text": "patched",
        },
        headers=AUTH,
    )
    assert resp.status_code == 404, resp.text
    assert backend.calls == []


def test_http_edit_rule_level_override_restricts_over_policy_default() -> None:
    # Policy default false (would allow arbitrary ids), but the matching rule
    # re-imposes the session limit via a per-rule override — the unsent id is
    # rejected with 403.
    backend = FakeEditBackend()
    client = _http_client(
        access_block=(
            "access:\n  rules:\n    - all: true\n      permission: write\n"
            "      edit_only_session_messages: true\n"
            "  edit_only_session_messages: false\n"
        ),
        edit_backend=backend,
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 999, "text": "x"},
        headers=AUTH,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error"] == "edit_forbidden"
    assert backend.calls == []


def test_http_edit_dry_run_does_not_call_backend() -> None:
    backend = FakeEditBackend()
    client = _http_client(
        access_block=(
            "access:\n  rules:\n    - all: true\n      permission: write\n"
            "  edit_only_session_messages: false\n"
        ),
        edit_backend=backend,
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={
            "telegram_chat_id": -100123,
            "message_id": 42,
            "text": "x",
            "dry_run": True,
        },
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["dry_run"] is True
    assert backend.calls == []


def test_http_edit_403_access_denied_without_write_permission() -> None:
    backend = FakeEditBackend()
    client = _http_client(
        access_block=(
            "access:\n  rules:\n    - all: true\n      permission: read\n"
            "  edit_only_session_messages: false\n"
        ),
        edit_backend=backend,
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 42, "text": "x"},
        headers=AUTH,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error"] == "access_denied"
    assert backend.calls == []


def test_http_edit_503_when_backend_unavailable() -> None:
    client = _http_client(
        access_block=(
            "access:\n  rules:\n    - all: true\n      permission: write\n"
            "  edit_only_session_messages: false\n"
        ),
        has_edit_factory=False,
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 42, "text": "x"},
        headers=AUTH,
    )
    assert resp.status_code == 503, resp.text


def test_http_edit_requires_auth() -> None:
    client = _http_client(edit_backend=FakeEditBackend())
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 1, "text": "x"},
    )
    assert resp.status_code == 401


def test_http_edit_422_empty_text() -> None:
    backend = FakeEditBackend()
    client = _http_client(edit_backend=backend)
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 1, "text": "   "},
        headers=AUTH,
    )
    assert resp.status_code == 422, resp.text
    assert backend.calls == []


def test_http_edit_400_on_edit_rejected() -> None:
    # A Telegram-side rejection (own-message / window / not-modified) surfaces as
    # a 400 carrying the reason slug. The session gate is disabled so the request
    # reaches the backend.
    backend = FakeEditBackend(
        error=MessageEditRejected("window expired", reason="edit_window_expired")
    )
    client = _http_client(
        access_block=(
            "access:\n  rules:\n    - all: true\n      permission: write\n"
            "  edit_only_session_messages: false\n"
        ),
        edit_backend=backend,
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 42, "text": "x"},
        headers=AUTH,
    )
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["error"] == "edit_rejected"
    assert detail["reason"] == "edit_window_expired"


def test_http_edit_502_on_flood_wait() -> None:
    backend = FakeEditBackend(error=FloodWaitError(7.0))
    client = _http_client(
        access_block=(
            "access:\n  rules:\n    - all: true\n      permission: write\n"
            "  edit_only_session_messages: false\n"
        ),
        edit_backend=backend,
    )
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 42, "text": "x"},
        headers=AUTH,
    )
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"]["error"] == "flood_wait"
    assert resp.headers["Retry-After"] == "7"


class _FloodFolderBackend:
    """Folder backend whose membership fetch always floods.

    Resolving ``edit_only_session_messages`` for a folder-scoped policy consults
    folder memberships; this stands in to make that lookup raise FloodWaitError.
    """

    async def list_folder_chat_ids(self) -> list:
        raise FloodWaitError(9.0)


def test_http_edit_502_when_folder_membership_fetch_floods() -> None:
    # A folder-scoped rule makes edit_only_session_messages resolution fetch
    # folder memberships. That fetch raising FloodWaitError must map to 502, not
    # bubble up as an unhandled 500 (regression: the resolution ran outside the
    # route's try/except).
    backend = FakeEditBackend()
    config = load_config_from_text(
        _config_with_access(
            'access:\n  rules:\n    - folder: "Planfix clients"\n'
            "      permission: write\n"
        )
    )
    app = create_app(
        config,
        session_manager=None,
        edit_backend_factory=lambda _r: backend,
        folder_backend_factory=lambda _r: _FloodFolderBackend(),
        resolver_factory=lambda _r: None,
        operation_store=_make_store(),
    )
    client = TestClient(app)
    resp = client.post(
        "/telegram/messages/edit",
        json={"telegram_chat_id": -100123, "message_id": 42, "text": "x"},
        headers=AUTH,
    )
    assert resp.status_code == 429, resp.text
    assert resp.headers["Retry-After"] == "9"
    assert backend.calls == []  # never reached the backend


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_config(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "config.yml"
    p.write_text(body)
    return p


def _patch_cli_edit_backends(
    monkeypatch: pytest.MonkeyPatch,
    backend: FakeEditBackend,
) -> None:
    class _FakeManager:
        async def disconnect(self) -> None:
            return None

        async def get_client(self) -> Any:
            # A configured access policy makes the command build a resolver even
            # for --chat-id targets; the resolver wraps the client but never
            # calls resolve() on the numeric-id path, so a sentinel suffices.
            return object()

    def _factory(config_path: Path | None) -> Any:
        from telegram_assistant.config import load_config

        config = load_config(config_path)

        async def _open() -> Any:
            return backend, None

        return config, _FakeManager(), _open

    monkeypatch.setattr(cli_main, "_build_edit_backends", _factory)


def _cli_config(flag: bool | None) -> str:
    if flag is None:
        return _config_with_access(None)
    return _config_with_access(
        "access:\n  rules:\n    - all: true\n      permission: write\n"
        f"  edit_only_session_messages: {'true' if flag else 'false'}\n"
    )


def test_cli_edit_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = _write_config(tmp_path, _cli_config(False))
    backend = FakeEditBackend()
    _patch_cli_edit_backends(monkeypatch, backend)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.app,
        [
            "messages",
            "edit",
            "--chat-id",
            "-100123",
            "--message-id",
            "5",
            "--text",
            "updated",
            "--dry-run",
            "--config",
            str(config_file),
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["dry_run"] is True
    assert payload["telegram_message_id"] == 5
    assert payload["text"] == "updated"
    assert backend.calls == []


def test_cli_edit_real_with_flag_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = _write_config(tmp_path, _cli_config(False))
    backend = FakeEditBackend()
    _patch_cli_edit_backends(monkeypatch, backend)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.app,
        [
            "messages",
            "edit",
            "--chat-id",
            "-100123",
            "--message-id",
            "5",
            "--text",
            "updated",
            "--config",
            str(config_file),
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["telegram_message_id"] == 5
    assert payload["text"] == "updated"
    assert backend.calls == [
        {"chat_id": -100123, "message_id": 5, "text": "updated"}
    ]


def test_cli_edit_rejected_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Telegram-side rejection surfaces as exit code 2 (like a ValueError),
    # distinct from the session-gate's exit 3.
    config_file = _write_config(tmp_path, _cli_config(False))
    backend = FakeEditBackend(
        error=MessageEditRejected("not your message", reason="not_own_message")
    )
    _patch_cli_edit_backends(monkeypatch, backend)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.app,
        [
            "messages",
            "edit",
            "--chat-id",
            "-100123",
            "--message-id",
            "5",
            "--text",
            "updated",
            "--config",
            str(config_file),
        ],
    )
    assert result.exit_code == 2, result.stdout


def test_cli_edit_session_limit_blocks_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Default flag (true) + a fresh CLI process with an empty registry means
    # every id is unrecorded -> MessageEditForbidden -> exit code 3.
    config_file = _write_config(tmp_path, _cli_config(None))
    backend = FakeEditBackend()
    _patch_cli_edit_backends(monkeypatch, backend)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.app,
        [
            "messages",
            "edit",
            "--chat-id",
            "-100123",
            "--message-id",
            "5",
            "--text",
            "updated",
            "--config",
            str(config_file),
        ],
    )
    assert result.exit_code == 3, result.stdout
    assert backend.calls == []


def test_cli_edit_access_denied_exit_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = _write_config(
        tmp_path,
        _config_with_access(
            "access:\n  rules:\n    - all: true\n      permission: read\n"
            "  edit_only_session_messages: false\n"
        ),
    )
    backend = FakeEditBackend()
    _patch_cli_edit_backends(monkeypatch, backend)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.app,
        [
            "messages",
            "edit",
            "--chat-id",
            "-100123",
            "--message-id",
            "5",
            "--text",
            "updated",
            "--config",
            str(config_file),
        ],
    )
    assert result.exit_code == 3, result.stdout
    assert backend.calls == []


def test_cli_edit_requires_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = _write_config(tmp_path, _cli_config(False))
    backend = FakeEditBackend()
    _patch_cli_edit_backends(monkeypatch, backend)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.app,
        [
            "messages",
            "edit",
            "--chat-id",
            "-100123",
            "--message-id",
            "5",
            "--text",
            "   ",
            "--config",
            str(config_file),
        ],
    )
    assert result.exit_code == 2


def test_cli_edit_rejects_two_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_file = _write_config(tmp_path, _cli_config(False))
    backend = FakeEditBackend()
    _patch_cli_edit_backends(monkeypatch, backend)

    runner = CliRunner()
    result = runner.invoke(
        cli_main.app,
        [
            "messages",
            "edit",
            "--chat-id",
            "-100123",
            "--entity",
            "@other",
            "--message-id",
            "5",
            "--text",
            "updated",
            "--config",
            str(config_file),
        ],
    )
    assert result.exit_code == 2

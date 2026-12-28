"""Offline unit & surface tests for chat lifecycle operations:
- transfer_chat_ownership (messages.EditChatCreatorRequest / channels.editCreator)
- get_future_creator_after_leave (messages.GetFutureChatCreatorAfterLeaveRequest)
- set_chat_photo / delete_chat_photo (channels.EditPhotoRequest / messages.EditChatPhotoRequest)
- delete_chat (channels.DeleteChannelRequest / messages.DeleteChatRequest)
- view_forum_as_messages (channels.ToggleViewForumAsMessagesRequest via set_chat_settings)
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.chats import (
    ChatPhotoResult,
    DeleteChatResult,
    FutureCreatorResult,
    TransferOwnershipResult,
    delete_chat,
    delete_chat_photo,
    get_future_creator_after_leave,
    set_chat_photo,
    set_chat_settings,
    transfer_chat_ownership,
)
from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.service import ResolvedEntity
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


class _FakeLifecycleBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.future_creator: dict[str, Any] | None = {
            "user_id": 777001,
            "username": "reserve_admin",
            "first_name": "Reserve",
            "last_name": "Admin",
            "is_bot": False,
        }

    async def transfer_ownership(
        self, *, chat_id: int, user_ref: str | int, password: str
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "transfer_ownership",
                {"chat_id": chat_id, "user_ref": user_ref, "has_password": bool(password)},
            )
        )
        return {"user_id": 777001, "username": "reserve_admin"}

    async def get_future_creator_after_leave(
        self, *, chat_id: int
    ) -> dict[str, Any] | None:
        self.calls.append(("get_future_creator_after_leave", {"chat_id": chat_id}))
        return self.future_creator

    async def set_chat_photo(
        self, *, chat_id: int, photo_bytes: bytes, filename: str
    ) -> None:
        self.calls.append(
            (
                "set_chat_photo",
                {"chat_id": chat_id, "size": len(photo_bytes), "filename": filename},
            )
        )

    async def delete_chat_photo(self, *, chat_id: int) -> None:
        self.calls.append(("delete_chat_photo", {"chat_id": chat_id}))

    async def delete_chat(self, *, chat_id: int) -> None:
        self.calls.append(("delete_chat", {"chat_id": chat_id}))

    async def set_view_forum_as_messages(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(
            ("set_view_forum_as_messages", {"chat_id": chat_id, "enabled": enabled})
        )


# ---------------------------------------------------------------------------
# 1. Domain service tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transfer_ownership_dry_run_never_leaks_password() -> None:
    backend = _FakeLifecycleBackend()
    secret = "SuperSecret2FA!987"
    res = await transfer_chat_ownership(
        -100500,
        "@reserve_admin",
        password=secret,
        force=False,
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        authorizer=_auth(["delete"]),
    )
    assert isinstance(res, dict)
    assert_dry_run_envelope(res, command="chats.transfer_ownership")
    assert res["resolved"]["chat_id"] == -100500
    assert res["resolved"]["user_ref"] == "@reserve_admin"
    assert res["resolved"]["password_provided"] is True
    assert secret not in json.dumps(res)
    assert any("force" in w.lower() for w in res["warnings"])
    assert backend.calls == []


@pytest.mark.asyncio
async def test_transfer_ownership_requires_force_and_password_and_delete_access() -> None:
    backend = _FakeLifecycleBackend()

    # READ and WRITE-only access are insufficient — transfer_chat_ownership is DELETE-gated
    for perms in (["read"], ["read", "write"]):
        with pytest.raises(AccessDenied):
            await transfer_chat_ownership(
                -100500,
                "@reserve_admin",
                password="pw",
                force=True,
                backend=backend,  # type: ignore[arg-type]
                authorizer=_auth(perms),
            )

    with pytest.raises(ValueError, match="force"):
        await transfer_chat_ownership(
            -100500,
            "@reserve_admin",
            password="pw",
            force=False,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["delete"]),
        )

    with pytest.raises(ValueError, match="2FA password"):
        await transfer_chat_ownership(
            -100500,
            "@reserve_admin",
            password="",
            force=True,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["delete"]),
        )

    res = await transfer_chat_ownership(
        -100500,
        "@reserve_admin",
        password="my-2fa-password",
        force=True,
        backend=backend,  # type: ignore[arg-type]
        authorizer=_auth(["delete"]),
    )
    assert isinstance(res, TransferOwnershipResult)
    assert res.chat_id == -100500
    assert res.new_owner_id == 777001
    assert res.new_owner_username == "reserve_admin"
    assert res.transferred is True
    assert "my-2fa-password" not in json.dumps(res.to_dict())
    assert backend.calls == [
        (
            "transfer_ownership",
            {"chat_id": -100500, "user_ref": "@reserve_admin", "has_password": True},
        )
    ]


@pytest.mark.asyncio
async def test_get_future_creator_after_leave_read_gated() -> None:
    backend = _FakeLifecycleBackend()
    with pytest.raises(AccessDenied):
        await get_future_creator_after_leave(
            -100500,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth([]),
        )

    res = await get_future_creator_after_leave(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        authorizer=_auth(["read"]),
    )
    assert isinstance(res, FutureCreatorResult)
    assert res.has_candidate is True
    assert res.user_id == 777001
    assert res.username == "reserve_admin"

    backend.future_creator = None
    res_none = await get_future_creator_after_leave(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        authorizer=_auth(["read"]),
    )
    assert res_none.has_candidate is False
    assert res_none.user_id is None


@pytest.mark.asyncio
async def test_set_and_delete_chat_photo_validation_and_execution(tmp_path: Path) -> None:
    backend = _FakeLifecycleBackend()
    img = tmp_path / "avatar.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    bad_ext = tmp_path / "notes.txt"
    bad_ext.write_text("not an image", encoding="utf-8")
    with pytest.raises(ValueError, match="image"):
        await set_chat_photo(
            -100500,
            photo_path=bad_ext,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["write"]),
        )

    dry = await set_chat_photo(
        -100500,
        photo_path=img,
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        authorizer=_auth(["write"]),
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(dry, command="chats.set_photo")
    assert dry["resolved"]["filename"] == "avatar.png"
    assert backend.calls == []

    res = await set_chat_photo(
        -100500,
        photo_path=img,
        backend=backend,  # type: ignore[arg-type]
        authorizer=_auth(["write"]),
    )
    assert isinstance(res, ChatPhotoResult)
    assert res.action == "set"
    assert res.filename == "avatar.png"
    assert res.size_bytes == 40
    assert backend.calls[-1][0] == "set_chat_photo"

    del_dry = await delete_chat_photo(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        authorizer=_auth(["write"]),
    )
    assert isinstance(del_dry, dict)
    assert_dry_run_envelope(del_dry, command="chats.delete_photo")

    del_res = await delete_chat_photo(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        authorizer=_auth(["write"]),
    )
    assert isinstance(del_res, ChatPhotoResult)
    assert del_res.action == "deleted"
    assert backend.calls[-1] == ("delete_chat_photo", {"chat_id": -100500})


@pytest.mark.asyncio
async def test_delete_chat_requires_force_and_supports_dry_run() -> None:
    backend = _FakeLifecycleBackend()

    # WRITE-only access is insufficient — chats delete is DELETE-gated
    with pytest.raises(AccessDenied):
        await delete_chat(
            -100500,
            force=True,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["write"]),
        )

    dry = await delete_chat(
        -100500,
        force=False,
        backend=backend,  # type: ignore[arg-type]
        dry_run=True,
        authorizer=_auth(["delete"]),
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(dry, command="chats.delete")
    assert any("force" in w.lower() for w in dry["warnings"])
    assert backend.calls == []

    with pytest.raises(ValueError, match="force"):
        await delete_chat(
            -100500,
            force=False,
            backend=backend,  # type: ignore[arg-type]
            authorizer=_auth(["delete"]),
        )

    res = await delete_chat(
        -100500,
        force=True,
        backend=backend,  # type: ignore[arg-type]
        authorizer=_auth(["delete"]),
    )
    assert isinstance(res, DeleteChatResult)
    assert res.chat_id == -100500
    assert res.deleted is True
    assert backend.calls == [("delete_chat", {"chat_id": -100500})]


@pytest.mark.asyncio
async def test_set_chat_settings_view_forum_as_messages() -> None:
    backend = _FakeLifecycleBackend()
    res = await set_chat_settings(
        -100500,
        backend=backend,  # type: ignore[arg-type]
        view_forum_as_messages=True,
        authorizer=_auth(["write"]),
    )
    assert not isinstance(res, dict)
    assert res.view_forum_as_messages is True
    assert res.applied == ["view_forum_as_messages"]
    assert backend.calls == [
        ("set_view_forum_as_messages", {"chat_id": -100500, "enabled": True})
    ]


# ---------------------------------------------------------------------------
# 2. Telethon backend tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telethon_backend_lifecycle_rpcs(monkeypatch: pytest.MonkeyPatch) -> None:
    from telethon.tl import functions, types

    sent_requests: list[Any] = []
    uploaded_files: list[tuple[bytes, str]] = []

    class _FakeClient:
        async def get_input_entity(self, target: Any) -> Any:
            if target == -100500:
                return types.InputPeerChannel(channel_id=500, access_hash=111)
            if target == -999:
                return types.InputPeerChat(chat_id=999)
            if target == "@reserve_admin":
                return types.InputPeerUser(user_id=777001, access_hash=222)
            if target == 12345:
                return types.InputPeerUser(user_id=12345, access_hash=333)
            raise ValueError(f"unexpected target {target}")

        async def get_entity(self, target: Any) -> Any:
            return SimpleNamespace(id=777001, username="reserve_admin", bot=False)

        async def upload_file(self, file: Any, *, file_name: str | None = None) -> Any:
            raw = file.read() if hasattr(file, "read") else bytes(file)
            uploaded_files.append((raw, file_name or ""))
            return types.InputFile(id=1, parts=1, name=file_name or "photo.jpg", md5_checksum="")

        async def __call__(self, req: Any) -> Any:
            sent_requests.append(req)
            if isinstance(req, functions.account.GetPasswordRequest):
                return SimpleNamespace(has_password=True, srp_id=1)
            if isinstance(req, functions.messages.GetFutureChatCreatorAfterLeaveRequest):
                return SimpleNamespace(
                    id=777001,
                    username="reserve_admin",
                    first_name="Reserve",
                    last_name="Admin",
                    bot=False,
                )
            return True

    fake_srp = types.InputCheckPasswordSRP(srp_id=1, A=b"a", M1=b"m")
    monkeypatch.setattr(
        "telethon.password.compute_check",
        lambda pwd_info, password: fake_srp,
    )

    backend = TelethonChatManageBackend(_FakeClient())

    # 1) transfer_ownership
    out = await backend.transfer_ownership(
        chat_id=-100500, user_ref="@reserve_admin", password="2fa"
    )
    assert out["user_id"] == 777001
    assert any(
        isinstance(r, functions.messages.EditChatCreatorRequest)
        and r.password is fake_srp
        for r in sent_requests
    )

    # 2) get_future_creator_after_leave
    fc = await backend.get_future_creator_after_leave(chat_id=-100500)
    assert fc is not None and fc["user_id"] == 777001
    assert any(
        isinstance(r, functions.messages.GetFutureChatCreatorAfterLeaveRequest)
        for r in sent_requests
    )

    # 3) set_chat_photo + delete_chat_photo (supergroup & basic group)
    await backend.set_chat_photo(
        chat_id=-100500, photo_bytes=b"\xff\xd8\xff\xe0jpg", filename="logo.jpg"
    )
    await backend.delete_chat_photo(chat_id=-100500)
    await backend.delete_chat_photo(chat_id=-999)
    assert len(uploaded_files) == 1
    assert uploaded_files[0][1] == "logo.jpg"
    assert any(
        isinstance(r, functions.channels.EditPhotoRequest)
        and isinstance(r.photo, types.InputChatUploadedPhoto)
        for r in sent_requests
    )
    assert any(
        isinstance(r, functions.channels.EditPhotoRequest)
        and isinstance(r.photo, types.InputChatPhotoEmpty)
        for r in sent_requests
    )
    assert any(
        isinstance(r, functions.messages.EditChatPhotoRequest)
        and isinstance(r.photo, types.InputChatPhotoEmpty)
        for r in sent_requests
    )

    # 4) delete_chat (supergroup & basic group)
    await backend.delete_chat(chat_id=-100500)
    await backend.delete_chat(chat_id=-999)
    assert any(isinstance(r, functions.channels.DeleteChannelRequest) for r in sent_requests)
    assert any(isinstance(r, functions.messages.DeleteChatRequest) for r in sent_requests)

    # 5) set_view_forum_as_messages
    await backend.set_view_forum_as_messages(chat_id=-100500, enabled=True)
    assert any(
        isinstance(r, functions.channels.ToggleViewForumAsMessagesRequest)
        and r.enabled is True
        for r in sent_requests
    )


# ---------------------------------------------------------------------------
# 3. HTTP API & CLI surfaces
# ---------------------------------------------------------------------------


def test_http_chat_lifecycle_endpoints(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    from telegram_assistant.config.loader import load_config_from_text
    from telegram_assistant.http_api.app import create_app
    from telegram_assistant.persistence.store import OperationStore

    backend = _FakeLifecycleBackend()
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "ops.db")
    app = create_app(
        cfg,
        database_path=tmp_path / "ops.db",
        operation_store=store,
        chat_manage_backend_factory=lambda _req: backend,
    )
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}

    # Future creator (GET)
    r = client.get("/telegram/chats/future-creator", params={"chat_id": -100500}, headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()["user_id"] == 777001

    # Transfer ownership dry-run + real
    r = client.post(
        "/telegram/chats/transfer-ownership",
        json={"chat_id": -100500, "user": "@reserve_admin", "dry_run": True},
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert r.json()["dry_run"] is True

    r = client.post(
        "/telegram/chats/transfer-ownership",
        json={
            "chat_id": -100500,
            "user": "@reserve_admin",
            "password": "2fa-secret",
            "force": True,
        },
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert r.json()["transferred"] is True
    assert "2fa-secret" not in r.text

    # Photo set rejects server-local photo_path (security boundary)
    r = client.post(
        "/telegram/chats/photo",
        json={"chat_id": -100500, "photo_path": "/etc/passwd"},
        headers=hdr,
    )
    assert r.status_code == 400

    # Photo set (base64) & delete
    b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n12345678").decode("ascii")
    r = client.post(
        "/telegram/chats/photo",
        json={"chat_id": -100500, "photo_base64": b64, "filename": "brand.png"},
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "set"

    r = client.post(
        "/telegram/chats/photo/delete",
        json={"chat_id": -100500},
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert r.json()["action"] == "deleted"

    # Settings with view_forum_as_messages
    r = client.post(
        "/telegram/chats/settings",
        json={"chat_id": -100500, "view_forum_as_messages": True},
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert r.json()["view_forum_as_messages"] is True
    assert r.json()["applied"] == ["view_forum_as_messages"]

    # Delete chat: fails without force, succeeds with force
    r = client.post(
        "/telegram/chats/delete",
        json={"chat_id": -100500},
        headers=hdr,
    )
    assert r.status_code == 400

    r = client.post(
        "/telegram/chats/delete",
        json={"chat_id": -100500, "force": True},
        headers=hdr,
    )
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] is True


def test_cli_chat_lifecycle_commands(
    monkeypatch: pytest.MonkeyPatch, minimal_config_yaml: str, tmp_path: Path
) -> None:
    from telegram_assistant.cli import main as cli_main
    from telegram_assistant.config.loader import load_config_from_text

    backend = _FakeLifecycleBackend()
    cfg = load_config_from_text(minimal_config_yaml)

    class _DummyMgr:
        async def disconnect(self) -> None:
            return None

    async def _open() -> tuple[Any, Any, Any]:
        return backend, None, _FakeResolver({"@client": -100500})

    monkeypatch.setattr(
        cli_main,
        "_build_chat_manage_backends",
        lambda _cfg_path: (cfg, _DummyMgr(), _open),
    )

    runner = CliRunner()

    # future-creator
    res = runner.invoke(cli_main.app, ["chats", "future-creator", "--chat-id", "-100500"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["user_id"] == 777001

    # set-photo & delete-photo
    img = tmp_path / "logo.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n1234")
    res = runner.invoke(
        cli_main.app, ["chats", "set-photo", "--chat-id", "-100500", "--photo", str(img)]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["action"] == "set"

    res = runner.invoke(cli_main.app, ["chats", "delete-photo", "--chat-id", "-100500"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["action"] == "deleted"

    # settings --view-forum-as-messages
    res = runner.invoke(
        cli_main.app,
        ["chats", "settings", "--chat-id", "-100500", "--view-forum-as-messages"],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["view_forum_as_messages"] is True

    # transfer-ownership via env var
    monkeypatch.setenv("TG_TEST_2FA_PW", "secret-2fa")
    res = runner.invoke(
        cli_main.app,
        [
            "chats",
            "transfer-ownership",
            "--chat-id",
            "-100500",
            "--user",
            "@reserve_admin",
            "--password-env",
            "TG_TEST_2FA_PW",
            "--force",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["transferred"] is True
    assert "secret-2fa" not in res.output

    # delete chat
    res = runner.invoke(
        cli_main.app, ["chats", "delete", "--chat-id", "-100500", "--force"]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["deleted"] is True


@pytest.mark.asyncio
async def test_mcp_chat_lifecycle_tools(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    from mcp.server.fastmcp import FastMCP

    from telegram_assistant.config.loader import load_config_from_text
    from telegram_assistant.http_api.app import create_app
    from telegram_assistant.http_api.mcp.tools import register_telegram_tools
    from telegram_assistant.persistence.store import OperationStore

    backend = _FakeLifecycleBackend()
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "ops.db")
    app = create_app(
        cfg,
        database_path=tmp_path / "ops.db",
        operation_store=store,
        chat_manage_backend_factory=lambda _req: backend,
    )
    mcp = FastMCP("test")
    register_telegram_tools(mcp, lambda: app.state)

    async def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        _content, structured = await mcp.call_tool(name, args)
        return dict(structured)

    fc = await _call("telegram_chats_future_creator", {"chat_id": -100500})
    assert fc["user_id"] == 777001

    b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n12345678").decode("ascii")
    sp = await _call(
        "telegram_chats_set_photo",
        {"chat_id": -100500, "photo_base64": b64, "filename": "icon.png"},
    )
    assert sp["action"] == "set"

    dp = await _call("telegram_chats_delete_photo", {"chat_id": -100500})
    assert dp["action"] == "deleted"

    tr = await _call(
        "telegram_chats_transfer_ownership",
        {
            "chat_id": -100500,
            "user": "@reserve_admin",
            "password": "mcp-2fa-secret",
            "force": True,
        },
    )
    assert tr["transferred"] is True
    assert "mcp-2fa-secret" not in json.dumps(tr)

    dl = await _call(
        "telegram_chats_delete", {"chat_id": -100500, "force": True}
    )
    assert dl["deleted"] is True

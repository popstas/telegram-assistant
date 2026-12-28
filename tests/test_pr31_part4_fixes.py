"""Regression tests for PR #31 Part 4 security & correctness fixes."""

from __future__ import annotations

import asyncio
import base64
import inspect
import struct
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from telethon.tl import functions, types

from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import AppConfig
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.members import MemberRestrictBody
from telegram_assistant.invites import (
    TelethonInviteBackend,
    edit_invite_link,
)
from telegram_assistant.members import (
    BulkMemberAddRequest,
    BulkMemberItem,
    BulkMemberRemoveItem,
    BulkMemberRemoveRequest,
    ProtectedAccountError,
    bulk_add_members,
    bulk_remove_members,
)
from telegram_assistant.members.service import (
    demote_member,
    promote_member,
    restrict_member,
    set_member_rank,
    unban_member,
)
from telegram_assistant.members.telethon_backend import TelethonMemberBackend
from telegram_assistant.messages import TelethonMessageExtrasBackend
from telegram_assistant.messages.telethon_backend import (
    TelethonDeleteBackend,
    TelethonEditBackend,
    TelethonMessageBackend,
    TelethonMessageReadBackend,
    TelethonPinBackend,
)
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.stories import TelethonStoriesBackend
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    PeerFloodAccountError,
)
from telegram_assistant.worker.queue import FloodWaitError, WorkerQueue


def _make_config(
    tmp_path: Path,
    *,
    reserve_admins: list[str] | None = None,
    invite_min_interval_seconds: float = 0.0,
) -> AppConfig:
    session_path = (tmp_path / "test.session").as_posix()
    reserves_yaml = ""
    if reserve_admins:
        reserves_yaml = "  reserve_admins:\n" + "".join(
            f'    - "{u}"\n' for u in reserve_admins
        )
    return load_config_from_text(
        f"""
telegram:
  api_id: 12345
  api_hash: test-api-hash
  session_path: "{session_path}"
  invite_min_interval_seconds: {invite_min_interval_seconds}
{reserves_yaml}  default_chat_folder:
    folder_name: Clients
  access:
    rules:
      - all: true
        permission: read
      - all: true
        permission: write
      - all: true
        permission: delete
http:
  host: 127.0.0.1
  port: 8000
  bearer_token: test-token-123456
mcp:
  enabled: true
  server_url: "https://mcp.example.test/mcp"
  issuer_url: "https://mcp.example.test"
  google_client_id: "google-client-id"
  google_client_secret: "google-client-secret"
  allowed_emails:
    - "owner@example.test"
  allowed_redirect_hosts:
    - "client.example"
  signing_secret: "local-token-signing-secret-with-32-chars"
"""
    )


class _DummySessionManager:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def get_client(self) -> Any:
        return self._client


class _FakeUploadClient:
    def __init__(self) -> None:
        self.sent_files: list[tuple[Any, Any, dict[str, Any]]] = []
        self.uploaded_paths: list[str] = []
        self.uploaded_existed_during_call: list[bool] = []
        self.rpc_calls: list[Any] = []
        self.next_rpc_result: Any = None

    async def is_user_authorized(self) -> bool:
        return True

    async def get_input_entity(self, peer: Any) -> Any:
        return types.InputPeerChannel(channel_id=abs(int(peer)) if isinstance(peer, int) else 1, access_hash=1)

    async def upload_file(self, path: Any, **kwargs: Any) -> Any:
        p = str(path)
        self.uploaded_paths.append(p)
        self.uploaded_existed_during_call.append(Path(p).is_file())
        return types.InputFile(id=1, parts=1, name=Path(p).name, md5_checksum="")

    async def send_file(self, entity: Any, file: Any, **kwargs: Any) -> Any:
        if isinstance(file, str):
            self.uploaded_paths.append(file)
            self.uploaded_existed_during_call.append(Path(file).is_file())
        self.sent_files.append((entity, file, kwargs))
        return SimpleNamespace(id=501)

    async def __call__(self, req: Any) -> Any:
        self.rpc_calls.append(req)
        if callable(self.next_rpc_result):
            return self.next_rpc_result(req)
        return self.next_rpc_result


# ---------------------------------------------------------------------------
# 1. Part 4 #1: Block arbitrary server-local file paths on HTTP & MCP
# ---------------------------------------------------------------------------


def test_http_blocks_local_file_paths_and_accepts_base64_and_url(tmp_path: Path) -> None:
    fake_client = _FakeUploadClient()
    fake_client.next_rpc_result = SimpleNamespace(
        photo=SimpleNamespace(id=777),
        updates=[SimpleNamespace(story=SimpleNamespace(id=888))],
    )
    cfg = _make_config(tmp_path)
    app = create_app(cfg, database_path=tmp_path / "ops.db")
    app.state.message_extras_backend = TelethonMessageExtrasBackend(fake_client)
    app.state.stories_backend = TelethonStoriesBackend(fake_client)
    app.state.session_manager = _DummySessionManager(fake_client)

    async def _fake_fetcher(url: str, timeout: float) -> AsyncIterator[bytes]:
        yield b"RIFF\x00\x00\x00\x00WEBP"

    app.state.attachment_fetcher = _fake_fetcher

    headers = {"Authorization": "Bearer test-token-123456"}
    b64_webp = base64.b64encode(b"RIFF\x00\x00\x00\x00WEBP").decode("ascii")
    b64_jpg = base64.b64encode(b"\xff\xd8\xff\xe0hello").decode("ascii")
    b64_mp4 = base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii")

    with TestClient(app) as http:
        # Sticker: local file rejected with 400
        r = http.post(
            "/telegram/messages/sticker",
            json={"telegram_chat_id": -1001, "file": "/etc/passwd"},
            headers=headers,
        )
        assert r.status_code == 400
        assert "server-local" in r.json()["detail"]

        # Sticker: file_base64 works and temp dir is cleaned up
        r = http.post(
            "/telegram/messages/sticker",
            json={
                "telegram_chat_id": -1001,
                "file_base64": b64_webp,
                "filename": "cool.webp",
            },
            headers=headers,
        )
        assert r.status_code == 200
        assert r.json()["kind"] == "sticker"
        sticker_tmp_path = fake_client.uploaded_paths[-1]
        assert fake_client.uploaded_existed_during_call[-1] is True
        assert not Path(sticker_tmp_path).exists()

        # Sticker: file_url works and temp dir is cleaned up; file:// rejected
        r = http.post(
            "/telegram/messages/sticker",
            json={"telegram_chat_id": -1001, "file_url": "file:///etc/passwd"},
            headers=headers,
        )
        assert r.status_code == 400

        r = http.post(
            "/telegram/messages/sticker",
            json={
                "telegram_chat_id": -1001,
                "file_url": "https://cdn.example.test/s.webp",
            },
            headers=headers,
        )
        assert r.status_code == 200
        url_sticker_path = fake_client.uploaded_paths[-1]
        assert fake_client.uploaded_existed_during_call[-1] is True
        assert not Path(url_sticker_path).exists()

        # Story: local file rejected with 400
        r = http.post(
            "/telegram/stories/send",
            json={"file": "/etc/passwd"},
            headers=headers,
        )
        assert r.status_code == 400
        assert "server-local" in r.json()["detail"]

        # Story: file_base64 works and temp dir is cleaned up
        r = http.post(
            "/telegram/stories/send",
            json={"file_base64": b64_jpg, "filename": "launch.jpg", "caption": "Hi"},
            headers=headers,
        )
        assert r.status_code == 200
        assert r.json()["story_id"] == 888
        story_tmp_path = fake_client.uploaded_paths[-1]
        assert fake_client.uploaded_existed_during_call[-1] is True
        assert not Path(story_tmp_path).exists()

        # Story: file_url works and temp dir is cleaned up
        r = http.post(
            "/telegram/stories/send",
            json={"file_url": "https://cdn.example.test/story.jpg"},
            headers=headers,
        )
        assert r.status_code == 200
        story_url_path = fake_client.uploaded_paths[-1]
        assert fake_client.uploaded_existed_during_call[-1] is True
        assert not Path(story_url_path).exists()

        # Profile photo: local file rejected with 400
        r = http.post(
            "/telegram/profile/photo",
            json={"file": "/etc/passwd"},
            headers=headers,
        )
        assert r.status_code == 400
        assert "server-local" in r.json()["detail"]["message"]

        # Profile photo: bad extension rejected with 400
        r = http.post(
            "/telegram/profile/photo",
            json={"file_base64": b64_jpg, "filename": "evil.sh"},
            headers=headers,
        )
        assert r.status_code == 400

        # Profile photo: valid base64 image works and cleans up temp file
        r = http.post(
            "/telegram/profile/photo",
            json={"file_base64": b64_jpg, "filename": "avatar.jpg"},
            headers=headers,
        )
        assert r.status_code == 200
        assert r.json()["photo_id"] == 777
        avatar_tmp_path = fake_client.uploaded_paths[-1]
        assert fake_client.uploaded_existed_during_call[-1] is True
        assert not Path(avatar_tmp_path).exists()

        # Profile video: valid .mp4 works; .jpg with video=True rejected
        r = http.post(
            "/telegram/profile/photo",
            json={"file_base64": b64_jpg, "filename": "avatar.jpg", "video": True},
            headers=headers,
        )
        assert r.status_code == 400

        r = http.post(
            "/telegram/profile/photo",
            json={"file_base64": b64_mp4, "filename": "avatar.mp4", "video": True},
            headers=headers,
        )
        assert r.status_code == 200
        video_tmp_path = fake_client.uploaded_paths[-1]
        assert not Path(video_tmp_path).exists()


def test_mcp_extra_tools_remove_file_param_and_gate_account_stories(tmp_path: Path) -> None:
    fake_client = _FakeUploadClient()
    fake_client.next_rpc_result = SimpleNamespace(
        updates=[SimpleNamespace(story=SimpleNamespace(id=901))],
        photo=SimpleNamespace(id=902),
    )
    cfg = _make_config(tmp_path)
    app = create_app(cfg, database_path=tmp_path / "ops.db")
    app.state.message_extras_backend = TelethonMessageExtrasBackend(fake_client)
    app.state.stories_backend = TelethonStoriesBackend(fake_client)
    app.state.session_manager = _DummySessionManager(fake_client)

    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None
    tools = {t.name: t for t in asyncio.run(fastmcp.list_tools())}

    # Part 4 #1: `file` parameter must be completely absent from MCP schemas
    for name in (
        "telegram_messages_send_sticker",
        "telegram_stories_send",
        "telegram_profile_set_photo",
    ):
        props = tools[name].inputSchema["properties"]
        assert "file" not in props
        assert "file_base64" in props
        assert "filename" in props

    assert "file_url" in tools["telegram_messages_send_sticker"].inputSchema["properties"]
    assert "file_url" in tools["telegram_stories_send"].inputSchema["properties"]
    assert "file_url" not in tools["telegram_profile_set_photo"].inputSchema["properties"]

    # Part 4 #5: account-level stories require telegram:admin scope
    b64_jpg = base64.b64encode(b"\xff\xd8\xff\xe0").decode("ascii")
    non_admin_user = AuthenticatedUser(
        AccessToken(token="t", client_id="c", scopes=["telegram:read", "telegram:write"])
    )
    admin_user = AuthenticatedUser(
        AccessToken(token="t", client_id="c", scopes=["telegram:admin"])
    )

    async def _run_scope_checks() -> None:
        tok = auth_context_var.set(non_admin_user)
        try:
            with pytest.raises(Exception, match="insufficient_scope"):
                await fastmcp.call_tool(
                    "telegram_stories_send",
                    {"file_base64": b64_jpg, "filename": "s.jpg"},
                )
            with pytest.raises(Exception, match="insufficient_scope"):
                await fastmcp.call_tool(
                    "telegram_stories_delete",
                    {"story_ids": [1]},
                )
            # Channel-level story (telegram_chat_id provided) does NOT require admin scope
            await fastmcp.call_tool(
                "telegram_stories_send",
                {
                    "file_base64": b64_jpg,
                    "filename": "s.jpg",
                    "telegram_chat_id": -1001,
                },
            )
            fake_client.next_rpc_result = [1]
            await fastmcp.call_tool(
                "telegram_stories_delete",
                {"story_ids": [1], "telegram_chat_id": -1001},
            )
        finally:
            auth_context_var.reset(tok)

        tok = auth_context_var.set(admin_user)
        try:
            fake_client.next_rpc_result = SimpleNamespace(
                updates=[SimpleNamespace(story=SimpleNamespace(id=901))]
            )
            await fastmcp.call_tool(
                "telegram_stories_send",
                {"file_base64": b64_jpg, "filename": "s.jpg"},
            )
            fake_client.next_rpc_result = [901]
            await fastmcp.call_tool(
                "telegram_stories_delete",
                {"story_ids": [901]},
            )
        finally:
            auth_context_var.reset(tok)

    asyncio.run(_run_scope_checks())


# ---------------------------------------------------------------------------
# 2. Part 4 #8 (protected UID/phone bypass) + Part 1 #3 (members quarantine)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_protected_member_blocked_by_uid_and_phone_across_services_and_surfaces(
    tmp_path: Path,
) -> None:
    class _FakeResolveClient:
        def __init__(self) -> None:
            self.lookups: list[Any] = []

        async def get_entity(self, ref: Any) -> Any:
            self.lookups.append(ref)
            mapping = {
                "@reserve_admin": SimpleNamespace(id=777001),
                "+79990001122": SimpleNamespace(id=777001),
                "@normal_user": SimpleNamespace(id=888002),
            }
            if ref in mapping:
                return mapping[ref]
            raise ValueError(f"not found: {ref}")

        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=1, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            return SimpleNamespace()

    fake_client = _FakeResolveClient()
    backend = TelethonMemberBackend(fake_client)

    # Cache check on resolve_user_id
    assert await backend.resolve_user_id("@reserve_admin") == 777001
    assert await backend.resolve_user_id("@reserve_admin") == 777001
    assert fake_client.lookups.count("@reserve_admin") == 1
    assert await backend.resolve_user_id("777001") == 777001
    assert await backend.resolve_user_id("+79990001122") == 777001

    protected = {"@reserve_admin"}

    # Demote, restrict, set_rank all block numeric UID and phone without force
    for target in ("777001", "+79990001122"):
        with pytest.raises(ProtectedAccountError):
            await demote_member(
                backend=backend, chat_id=-1001, user=target, protected_users=protected
            )
        with pytest.raises(ProtectedAccountError):
            await restrict_member(
                backend=backend, chat_id=-1001, user=target, protected_users=protected
            )
        with pytest.raises(ProtectedAccountError):
            await set_member_rank(
                backend=backend,
                chat_id=-1001,
                user=target,
                rank="guest",
                protected_users=protected,
            )

    # dry_run surfaces warning when matched via resolved UID
    dry = await demote_member(
        backend=backend,
        chat_id=-1001,
        user="777001",
        protected_users=protected,
        dry_run=True,
    )
    assert dry.details.get("warnings")

    # Non-protected user is allowed
    dry_ok = await demote_member(
        backend=backend,
        chat_id=-1001,
        user="@normal_user",
        protected_users=protected,
        dry_run=True,
    )
    assert not dry_ok.details.get("warnings")

    # HTTP bulk-remove & MCP telegram_members_remove block numeric UID + phone
    cfg = _make_config(tmp_path, reserve_admins=["@reserve_admin"])
    app = create_app(cfg, database_path=tmp_path / "ops.db")
    app.state.member_backend_factory = lambda _req: backend
    headers = {"Authorization": "Bearer test-token-123456"}

    with TestClient(app) as http:
        for target in ("777001", "+79990001122"):
            r = http.post(
                "/telegram/groups/-1001/members/bulk-remove",
                json={"items": [{"user": target}]},
                headers=headers,
            )
            assert r.status_code == 409
            assert r.json()["detail"]["error"] == "protected_accounts"
            assert target in r.json()["detail"]["users"]

    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None
    with pytest.raises(Exception, match="protected_accounts"):
        await fastmcp.call_tool(
            "telegram_members_remove",
            {"chat_id": -1001, "items": [{"user": "777001"}]},
        )


@pytest.mark.asyncio
async def test_members_service_quarantine_fails_fast(tmp_path: Path) -> None:
    gate = RateGateStore(tmp_path / "gate.db")
    gate.record_quarantine("acct1", "account_peer_flood", time.time() + 3600)
    store = OperationStore(tmp_path / "ops.db")
    queue = WorkerQueue(store)

    class _ExplodingBackend:
        async def add_member(self, **kwargs: Any) -> None:
            raise AssertionError("backend must not be called while quarantined")

        async def promote_admin(self, **kwargs: Any) -> None:
            raise AssertionError("backend must not be called while quarantined")

        async def demote_admin(self, **kwargs: Any) -> None:
            raise AssertionError("backend must not be called while quarantined")

        async def restrict_member(self, **kwargs: Any) -> None:
            raise AssertionError("backend must not be called while quarantined")

        async def ban_member(self, **kwargs: Any) -> None:
            raise AssertionError("backend must not be called while quarantined")

        async def unban_member(self, **kwargs: Any) -> None:
            raise AssertionError("backend must not be called while quarantined")

        async def set_member_rank(self, **kwargs: Any) -> None:
            raise AssertionError("backend must not be called while quarantined")

    be = _ExplodingBackend()

    for coro in (
        bulk_add_members(
            backend=be,
            store=store,
            queue=queue,
            request=BulkMemberAddRequest(
                telegram_chat_id=-1001, items=(BulkMemberItem(user="@alice"),)
            ),
            rate_gate=gate,
            account_id="acct1",
        ),
        bulk_remove_members(
            backend=be,
            store=store,
            queue=queue,
            request=BulkMemberRemoveRequest(
                telegram_chat_id=-1001, items=(BulkMemberRemoveItem(user="@alice"),)
            ),
            rate_gate=gate,
            account_id="acct1",
        ),
        promote_member(
            backend=be, chat_id=-1001, user="@alice", rate_gate=gate, account_id="acct1"
        ),
        demote_member(
            backend=be, chat_id=-1001, user="@alice", rate_gate=gate, account_id="acct1"
        ),
        restrict_member(
            backend=be, chat_id=-1001, user="@alice", rate_gate=gate, account_id="acct1"
        ),
        unban_member(
            backend=be, chat_id=-1001, user="@alice", rate_gate=gate, account_id="acct1"
        ),
        set_member_rank(
            backend=be,
            chat_id=-1001,
            user="@alice",
            rank="mod",
            rate_gate=gate,
            account_id="acct1",
        ),
    ):
        with pytest.raises(AccountSafetyError) as exc_info:
            await coro
        assert exc_info.value.code == "account_quarantined"
        assert exc_info.value.account_id == "acct1"
        assert exc_info.value.quarantine_seconds is not None
        assert exc_info.value.quarantine_seconds > 0


# ---------------------------------------------------------------------------
# 3. Part 4 #9 (pacer), Part 1 #7 (bot defaults), Part 1 #3 (MCP create_topic), Part 4 #11 (polarity docs)
# ---------------------------------------------------------------------------


def test_single_member_moderation_passes_pacer_and_mcp_defaults_and_docs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_config(tmp_path, invite_min_interval_seconds=2.5)
    app = create_app(cfg, database_path=tmp_path / "ops.db")

    class _NoopMemberBackend:
        async def promote_admin(self, **kwargs: Any) -> None:
            return None

        async def demote_admin(self, **kwargs: Any) -> None:
            return None

        async def restrict_member(self, **kwargs: Any) -> None:
            return None

        async def unban_member(self, **kwargs: Any) -> None:
            return None

        async def set_member_rank(self, **kwargs: Any) -> None:
            return None

    app.state.member_backend_factory = lambda _req: _NoopMemberBackend()

    pacer_keys: list[str] = []
    from telegram_assistant.messages.pacing import Pacer

    orig_run = Pacer.run

    async def _recording_run(self: Pacer, key: str, fn: Any, **kwargs: Any) -> Any:
        pacer_keys.append(key)
        return await fn()

    monkeypatch.setattr(Pacer, "run", _recording_run)
    try:
        headers = {"Authorization": "Bearer test-token-123456"}
        with TestClient(app) as http:
            for endpoint, payload in [
                ("/telegram/members/promote", {"chat_id": -1001, "user": "@u1"}),
                ("/telegram/members/demote", {"chat_id": -1001, "user": "@u1"}),
                ("/telegram/members/restrict", {"chat_id": -1001, "user": "@u1"}),
                ("/telegram/members/unban", {"chat_id": -1001, "user": "@u1"}),
                ("/telegram/members/set-rank", {"chat_id": -1001, "user": "@u1", "rank": "vip"}),
            ]:
                r = http.post(endpoint, json=payload, headers=headers)
                assert r.status_code == 200

        assert len(pacer_keys) == 5

        fastmcp = app.state.mcp_fastmcp_server
        assert fastmcp is not None

        async def _call_mcp_mod() -> None:
            for tool_name, args in [
                ("telegram_members_promote", {"chat_id": -1001, "user": "@u1"}),
                ("telegram_members_demote", {"chat_id": -1001, "user": "@u1"}),
                ("telegram_members_restrict", {"chat_id": -1001, "user": "@u1"}),
                ("telegram_members_unban", {"chat_id": -1001, "user": "@u1"}),
                ("telegram_members_set_rank", {"chat_id": -1001, "user": "@u1", "rank": "vip"}),
            ]:
                await fastmcp.call_tool(tool_name, args)

        asyncio.run(_call_mcp_mod())
        assert len(pacer_keys) == 10
    finally:
        monkeypatch.setattr(Pacer, "run", orig_run)

    # Part 1 #7: telegram_bots_add defaults for delete_messages, change_info, manage_call, other are False
    tools = {t.name: t for t in asyncio.run(fastmcp.list_tools())}
    bot_props = tools["telegram_bots_add"].inputSchema["properties"]
    for flag in ("delete_messages", "change_info", "manage_call", "other"):
        assert bot_props[flag]["default"] is False, f"{flag} should default to False"

    # Part 4 #11: polarity descriptions on MemberRestrictBody (restrict_* fields) and MCP docstring
    restrict_fields = [
        name for name in MemberRestrictBody.model_fields if name.startswith("restrict_")
    ]
    assert len(restrict_fields) == 22
    for field_name in restrict_fields:
        field_info = MemberRestrictBody.model_fields[field_name]
        assert field_info.description and "RESTRICT/FORBID" in field_info.description
    restrict_doc = tools["telegram_members_restrict"].description or ""
    assert "RESTRICT" in restrict_doc and "allow_*" in restrict_doc

    # Part 1 #3: MCP telegram_topics_create passes rate_gate & account_id (records quarantine on PeerFlood)
    class _PeerFloodTopicBackend:
        async def create_topic(self, **kwargs: Any) -> int:
            raise PeerFloodAccountError("PEER_FLOOD")

    app.state.topic_backend_factory = lambda _req: _PeerFloodTopicBackend()

    async def _trigger_topic_peer_flood() -> None:
        with pytest.raises(Exception, match="account_peer_flood"):
            await fastmcp.call_tool(
                "telegram_topics_create",
                {"telegram_chat_id": -1001, "topic_name": "Ops"},
            )

    asyncio.run(_trigger_topic_peer_flood())
    acct_id = app.state.config.account_id or "default"
    assert app.state.rate_gate_store.get_quarantine(acct_id) is not None


# ---------------------------------------------------------------------------
# 4. Part 1 #3 (messages/telethon_backend.py translate_rpc_error)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_messages_telethon_backends_translate_account_safety_errors() -> None:
    class PeerFloodError(Exception):
        message = "PEER_FLOOD"

    class FrozenMethodInvalidError(Exception):
        message = "FROZEN_METHOD_INVALID"

    class UserDeactivatedBanError(Exception):
        message = "USER_DEACTIVATED_BAN"

    class _FakeFlood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"FLOOD_WAIT_{seconds}")
            self.seconds = seconds

    _FakeFlood.__name__ = "FloodWaitError"

    for exc_factory, expected_cls in [
        (lambda: PeerFloodError("PEER_FLOOD"), PeerFloodAccountError),
        (lambda: FrozenMethodInvalidError("FROZEN_METHOD_INVALID"), AccountFrozenError),
        (lambda: UserDeactivatedBanError("USER_DEACTIVATED_BAN"), AccountBannedError),
        (lambda: _FakeFlood(7), FloodWaitError),
    ]:
        class _ErrClient:
            def __init__(self, ef: Any = exc_factory) -> None:
                self._ef = ef

            async def get_input_entity(self, peer: Any) -> Any:
                raise self._ef()

            async def send_message(self, *args: Any, **kwargs: Any) -> Any:
                raise self._ef()

        err_client = _ErrClient()
        with pytest.raises(expected_cls):
            await TelethonMessageBackend(err_client).send_message(chat_id=-1001, text="hi")
        with pytest.raises(expected_cls):
            await TelethonMessageReadBackend(err_client).get_recent_messages(chat_id=-1001)
        with pytest.raises(expected_cls):
            await TelethonDeleteBackend(err_client).delete_messages(chat_id=-1001, message_ids=(1,))
        with pytest.raises(expected_cls):
            await TelethonEditBackend(err_client).edit_message(chat_id=-1001, message_id=1, text="x")
        with pytest.raises(expected_cls):
            await TelethonPinBackend(err_client).pin_message(
                chat_id=-1001, message_id=1, silent=False, pm_oneside=False
            )


# ---------------------------------------------------------------------------
# 5. Part 4 #10 (marked peer IDs) & Part 4 #13 (edit_invite_link null clearing)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invites_marked_peer_ids_all_five_sites() -> None:
    from datetime import UTC, datetime

    channel = types.Channel(
        id=2222333344,
        title="Supergroup",
        photo=types.ChatPhotoEmpty(),
        date=datetime.now(UTC),
        megagroup=True,
    )
    basic_chat = types.Chat(
        id=998877,
        title="Basic",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=datetime.now(UTC),
        version=0,
    )

    class _Client:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        async def __call__(self, req: Any) -> Any:
            return self._fn(req)

    # 1. check_invite_link -> ChatInviteAlready (Channel -> -100...)
    be = TelethonInviteBackend(_Client(lambda _r: types.ChatInviteAlready(chat=channel)))
    p1 = await be.check_invite_link(invite_hash="AbCdEf123456")
    assert p1.chat_id == -1002222333344

    # 2. check_invite_link -> ChatInvitePeek (Chat -> -...)
    be = TelethonInviteBackend(
        _Client(lambda _r: types.ChatInvitePeek(chat=basic_chat, expires=123456))
    )
    p2 = await be.check_invite_link(invite_hash="AbCdEf123456")
    assert p2.chat_id == -998877

    # 3. join_by_invite_link -> UserAlreadyParticipantError carrying .chat
    class UserAlreadyParticipantError(Exception):
        message = "USER_ALREADY_PARTICIPANT"

        def __init__(self) -> None:
            super().__init__("already")
            self.chat = channel

    be = TelethonInviteBackend(
        _Client(lambda _r: (_ for _ in ()).throw(UserAlreadyParticipantError()))
    )
    j1 = await be.join_by_invite_link(invite_hash="AbCdEf123456")
    assert j1.chat_id == -1002222333344

    # 4. join_by_invite_link -> direct ChatInviteAlready
    be = TelethonInviteBackend(_Client(lambda _r: types.ChatInviteAlready(chat=channel)))
    j2 = await be.join_by_invite_link(invite_hash="AbCdEf123456")
    assert j2.chat_id == -1002222333344

    # 5. join_by_invite_link -> Updates(chats=[channel]) & Updates(chats=[basic_chat])
    be = TelethonInviteBackend(
        _Client(lambda _r: SimpleNamespace(chats=[channel]))
    )
    j3 = await be.join_by_invite_link(invite_hash="AbCdEf123456")
    assert j3.chat_id == -1002222333344

    be = TelethonInviteBackend(
        _Client(lambda _r: SimpleNamespace(chats=[basic_chat]))
    )
    j4 = await be.join_by_invite_link(invite_hash="AbCdEf123456")
    assert j4.chat_id == -998877


@pytest.mark.asyncio
async def test_edit_invite_link_explicit_null_clears_fields_and_serializes_tl() -> None:
    captured: list[Any] = []

    class _Client:
        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=1, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            captured.append(req)
            return SimpleNamespace(
                invite=SimpleNamespace(
                    link="https://t.me/+AbCdEf123456",
                    title="",
                    usage_limit=0,
                    expire_date=None,
                    request_needed=False,
                )
            )

    backend = TelethonInviteBackend(_Client())

    # Explicit null for request_needed must raise ValueError
    with pytest.raises(ValueError, match="request_needed cannot be null"):
        await edit_invite_link(
            -1001,
            "https://t.me/+AbCdEf123456",
            backend=backend,
            request_needed=None,
        )

    # Explicit null for expire_seconds, usage_limit, title clears them via 0, 0, ""
    await edit_invite_link(
        -1001,
        "https://t.me/+AbCdEf123456",
        backend=backend,
        expire_seconds=None,
        usage_limit=None,
        title=None,
    )
    req = captured[-1]
    assert isinstance(req, functions.messages.EditExportedChatInviteRequest)
    assert req.expire_date == 0
    assert req.usage_limit == 0
    assert req.title == ""
    assert req.request_needed is None

    # Verify real Telethon 1.46 TL serialization sets bits 1 | 2 | 16 = 19
    raw = req._bytes()
    flags = struct.unpack("<I", raw[4:8])[0]
    assert flags == (1 | 2 | 16)

    # Omitting expire_seconds/usage_limit while updating title passes None (leaves bits unset)
    await edit_invite_link(
        -1001,
        "https://t.me/+AbCdEf123456",
        backend=backend,
        title="Only Title",
    )
    req2 = captured[-1]
    assert req2.expire_date is None
    assert req2.usage_limit is None
    assert req2.title == "Only Title"
    raw2 = req2._bytes()
    flags2 = struct.unpack("<I", raw2[4:8])[0]
    assert flags2 == 16

    # Sanity check signature allows int for expire_date
    sig = inspect.signature(TelethonInviteBackend.edit_invite_link)
    assert "int" in str(sig.parameters["expire_date"].annotation)

"""Regression tests for bugs discovered and fixed during live testing."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from telegram_assistant.config import (
    AppConfig,
    DefaultChatFolderConfig,
    HttpConfig,
    TelegramConfig,
)
from telegram_assistant.folders.service import (
    EmptyFolderError,
    FolderChat,
    FolderSnapshot,
)
from telegram_assistant.folders.telethon_backend import TelethonFolderBackend
from telegram_assistant.http_api import create_app
from telegram_assistant.invites.telethon_backend import TelethonInviteBackend
from telegram_assistant.messages.pacing import PacedFloodWaitError, Pacer
from telegram_assistant.messages.telethon_backend import TelethonMessageBackend
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.telegram_client.entities import (
    call_with_chat_peer_fallback,
    resolve_chat_input_entity,
)
from telegram_assistant.worker.queue import FloodWaitError


class _FakeFloodModule:
    class FloodWaitError(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"A wait of {seconds} seconds is required")
            self.seconds = seconds


class InviteHashExpiredError(Exception):
    pass


class InviteHashInvalidError(Exception):
    pass


class FilterIncludeEmptyError(Exception):
    pass


def _make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        telegram=TelegramConfig(
            api_id=12345,
            api_hash="0" * 32,
            session_path=str(tmp_path / "live-test.session"),
            default_chat_folder=DefaultChatFolderConfig(folder_name="Clients"),
        ),
        http=HttpConfig(
            host="127.0.0.1",
            port=8085,
            bearer_token="test-bearer-token",
        ),
    )


# ---------------------------------------------------------------------------
# Bug #1: Uncached bare positive chat_id resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_chat_input_entity_fast_path_when_cached() -> None:
    expected = SimpleNamespace(channel_id=5742588924)

    class Client:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def get_input_entity(self, ref: Any) -> Any:
            self.calls.append(ref)
            return expected

    client = Client()
    resolved = await resolve_chat_input_entity(client, 5742588924)
    assert resolved is expected
    assert client.calls == [5742588924]


@pytest.mark.asyncio
async def test_resolve_chat_input_entity_probes_channel_then_chat_then_dialogs() -> None:
    from telethon.tl.types import PeerChannel, PeerChat

    chan_peer = SimpleNamespace(kind="channel", id=5742588924)

    class ChannelClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, PeerChannel):
                return chan_peer
            raise ValueError(f"Could not find the input entity for PeerUser(user_id={ref})")

    assert await resolve_chat_input_entity(ChannelClient(), 5742588924) is chan_peer

    chat_peer = SimpleNamespace(kind="chat", id=4242)

    class ChatClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, PeerChat):
                return chat_peer
            raise ValueError("Could not find the input entity")

    assert await resolve_chat_input_entity(ChatClient(), 4242) is chat_peer

    dialog_entity = SimpleNamespace(id=7777, title="Uncached Group")
    dialog_peer = SimpleNamespace(kind="dialog_peer", id=7777)

    class DialogFallbackClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if ref is dialog_entity:
                return dialog_peer
            raise ValueError("Could not find the input entity")

        async def iter_dialogs(self):
            yield SimpleNamespace(entity=dialog_entity)

    assert await resolve_chat_input_entity(DialogFallbackClient(), 7777) is dialog_peer


@pytest.mark.asyncio
async def test_resolve_chat_input_entity_propagates_flood_wait() -> None:
    from telethon.tl.types import PeerChannel

    class FloodClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, PeerChannel):
                raise _FakeFloodModule.FloodWaitError(17)
            raise ValueError("Could not find the input entity")

    with pytest.raises(FloodWaitError) as exc_info:
        await resolve_chat_input_entity(FloodClient(), 5742588924)
    assert exc_info.value.seconds == 17


@pytest.mark.asyncio
async def test_send_message_falls_back_to_probed_peer_on_uncached_bare_id() -> None:
    from telethon.tl.types import PeerChannel

    probed = SimpleNamespace(kind="InputPeerChannel", channel_id=5742588924)

    class ColdCacheClient:
        def __init__(self) -> None:
            self.send_targets: list[Any] = []

        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, PeerChannel):
                return probed
            raise ValueError(f"Could not find the input entity for PeerUser(user_id={ref})")

        async def send_message(self, target: Any, text: str, **kwargs: Any) -> Any:
            self.send_targets.append(target)
            if isinstance(target, int):
                raise ValueError(f"Could not find the input entity for PeerUser(user_id={target})")
            return SimpleNamespace(id=99)

    client = ColdCacheClient()
    backend = TelethonMessageBackend(client)
    msg_id = await backend.send_message(chat_id=5742588924, text="hello")
    assert msg_id == 99
    assert client.send_targets == [5742588924, probed]

    direct_calls: list[Any] = []

    async def _raw_send(target: Any) -> str:
        direct_calls.append(target)
        return "ok"

    assert await call_with_chat_peer_fallback(object(), 123, _raw_send) == "ok"
    assert direct_calls == [123]


# ---------------------------------------------------------------------------
# Bug #2: Invite importers 500 on InviteHashExpiredError / link=None fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_invite_importers_falls_back_to_primary_link_when_none_rejected() -> None:
    from telethon.tl.functions.messages import (
        GetChatInviteImportersRequest,
        GetExportedChatInvitesRequest,
    )

    calls: list[Any] = []
    fake_peer = SimpleNamespace(channel_id=5742588924)
    primary_invite = SimpleNamespace(
        link="https://t.me/+PrimaryActive123",
        permanent=True,
        revoked=False,
        admin_id=1,
        date=datetime(2026, 12, 17, tzinfo=UTC),
        expire_date=None,
        usage_limit=None,
        usage=0,
        request_needed=False,
        requested=0,
        title=None,
    )

    class ImportersClient:
        async def get_input_entity(self, ref: Any) -> Any:
            return fake_peer

        async def get_me(self) -> Any:
            return SimpleNamespace(id=9257015236)

        async def __call__(self, req: Any) -> Any:
            calls.append(req)
            if isinstance(req, GetChatInviteImportersRequest):
                if req.link is None:
                    raise InviteHashExpiredError(
                        "The chat the user tried to join has expired (INVITE_HASH_EXPIRED)"
                    )
                assert req.link == "https://t.me/+PrimaryActive123"
                return SimpleNamespace(
                    importers=[
                        SimpleNamespace(
                            user_id=42,
                            date=datetime(2026, 12, 17, tzinfo=UTC),
                            about="hi",
                            via_chatlist=False,
                            requested=False,
                            approved_by=None,
                        )
                    ],
                    users=[SimpleNamespace(id=42, username="alice", first_name="Alice", last_name=None)],
                )
            if isinstance(req, GetExportedChatInvitesRequest):
                return SimpleNamespace(invites=[primary_invite])
            raise AssertionError(f"unexpected request: {req!r}")

    backend = TelethonInviteBackend(ImportersClient())
    items = await backend.list_invite_importers(chat_id=5742588924, link=None, limit=10)
    assert len(items) == 1
    assert items[0].user_id == 42
    assert items[0].username == "alice"


@pytest.mark.asyncio
async def test_list_invite_importers_explicit_expired_link_raises_value_error() -> None:
    class ExpiredClient:
        async def get_input_entity(self, ref: Any) -> Any:
            return SimpleNamespace(channel_id=5742588924)

        async def __call__(self, req: Any) -> Any:
            raise InviteHashInvalidError("INVITE_HASH_INVALID")

    backend = TelethonInviteBackend(ExpiredClient())
    with pytest.raises(ValueError, match="invite link is invalid or expired"):
        await backend.list_invite_importers(chat_id=5742588924, link="https://t.me/+BadHash")


def test_http_invites_importers_returns_400_instead_of_500_on_invalid_link(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)

    class ExpiredInviteBackend:
        async def list_invite_importers(
            self, *, chat_id: int, link: str | None = None, limit: int = 50
        ) -> list[Any]:
            raise ValueError("invite link is invalid or expired: INVITE_HASH_EXPIRED")

    app = create_app(cfg, invite_backend_factory=lambda _req: ExpiredInviteBackend())
    with TestClient(app) as client:
        resp = client.get(
            "/telegram/invites/importers",
            headers={"Authorization": "Bearer test-bearer-token"},
            params={"chat_id": 5742588924, "link": "https://t.me/+Expired"},
        )
    assert resp.status_code == 400
    assert "invalid or expired" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Bug #3: EmptyFolderError on removing last chat from custom folder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remove_last_chat_from_folder_raises_empty_folder_error() -> None:
    only_peer = SimpleNamespace(channel_id=5742588924)
    filt = SimpleNamespace(
        id=2,
        title="TALiveTest",
        include_peers=[only_peer],
        pinned_peers=[],
        contacts=False,
        non_contacts=False,
        groups=False,
        broadcasts=False,
        bots=False,
    )
    rpc_calls: list[Any] = []

    class FolderClient:
        async def get_input_entity(self, ref: Any) -> Any:
            return only_peer

        async def __call__(self, req: Any) -> Any:
            rpc_calls.append(req)
            if len(rpc_calls) == 1:
                return SimpleNamespace(filters=[filt])
            raise AssertionError("UpdateDialogFilterRequest should not be called on empty folder")

    backend = TelethonFolderBackend(FolderClient())
    with pytest.raises(EmptyFolderError, match="cannot remove the last chat"):
        await backend.remove_chat_from_folder(2, 5742588924)
    assert len(rpc_calls) == 1


@pytest.mark.asyncio
async def test_remove_chat_from_folder_translates_filter_include_empty_rpc() -> None:
    peer_a = SimpleNamespace(channel_id=5742588924)
    peer_b = SimpleNamespace(channel_id=999999)
    filt = SimpleNamespace(
        id=2,
        title="TALiveTest",
        include_peers=[peer_a],
        pinned_peers=[peer_b],
        contacts=False,
        non_contacts=False,
        groups=False,
        broadcasts=False,
        bots=False,
    )
    call_idx = 0

    class FilterEmptyRpcClient:
        async def get_input_entity(self, ref: Any) -> Any:
            return peer_a

        async def __call__(self, req: Any) -> Any:
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return SimpleNamespace(filters=[filt])
            raise FilterIncludeEmptyError("The include_peers vector of the filter is empty")

    backend = TelethonFolderBackend(FilterEmptyRpcClient())
    with pytest.raises(EmptyFolderError, match="Telegram does not allow empty custom folders"):
        await backend.remove_chat_from_folder(2, 5742588924)


def test_http_folders_remove_last_chat_returns_400(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)

    class SingleChatFolderBackend:
        async def list_folders(self) -> list[FolderSnapshot]:
            return [
                FolderSnapshot(
                    folder_id=2,
                    folder_name="TALiveTest",
                    chats=(FolderChat(chat_id=5742588924, title="Sandbox"),),
                )
            ]

        async def resolve_chat(self, chat_ref: str | int) -> FolderChat:
            return FolderChat(chat_id=5742588924, title="Sandbox")

        async def add_chat_to_folder(self, folder_id: int, chat_id: int) -> None:
            return None

        async def remove_chat_from_folder(self, folder_id: int, chat_id: int) -> None:
            raise EmptyFolderError(
                "cannot remove the last chat (5742588924) from folder id 2"
            )

    app = create_app(cfg, folder_backend_factory=lambda _req: SingleChatFolderBackend())
    with TestClient(app) as client:
        resp = client.request(
            "DELETE",
            "/telegram/folders/TALiveTest/chats",
            headers={"Authorization": "Bearer test-bearer-token"},
            json={"chat_id": 5742588924},
        )
    assert resp.status_code == 400
    assert "last chat" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Fix #4: Pacer inline wait cutoff wording vs earlier FLOOD_WAIT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pacer_inline_wait_cutoff_message_distinguishes_cooldown_from_flood_wait(
    tmp_path: Path,
) -> None:
    now = [1000.0]
    gate = RateGateStore(tmp_path / "gate.sqlite3")
    pacer = Pacer(
        gate,
        min_interval_seconds=60.0,
        max_inline_wait_seconds=2.0,
        clock=lambda: now[0],
        sleep=lambda _s: pytest.fail("should not sleep past max_inline_wait_seconds"),
    )

    async def noop() -> str:
        return "ok"

    assert await pacer.run("groups:create:default", noop) == "ok"
    now[0] += 1.0
    with pytest.raises(PacedFloodWaitError) as exc_info:
        await pacer.run("groups:create:default", noop)
    msg = str(exc_info.value)
    assert "pacing gate cooldown exceeds max inline wait" in msg
    assert "earlier FLOOD_WAIT" not in msg


# ---------------------------------------------------------------------------
# Bug #5: Bot/member RPC error translation (BOT_ACCESS_RESTRICTED / UserIdInvalidError)
# ---------------------------------------------------------------------------


class UserIdInvalidError(Exception):
    pass


class BotGroupsBlockedError(Exception):
    pass


class _BotAccessRestrictedRpc(Exception):
    message = "BOT_ACCESS_RESTRICTED"


def test_bot_and_member_backends_translate_restricted_and_invalid_user_errors() -> None:
    from telegram_assistant.bots.telethon_backend import TelethonBotBackend
    from telegram_assistant.members.service import MemberPrivacyError
    from telegram_assistant.members.telethon_backend import _classify_rpc_error

    bot_backend = TelethonBotBackend(SimpleNamespace())

    for exc in (_BotAccessRestrictedRpc("RPCError 406: BOT_ACCESS_RESTRICTED"), BotGroupsBlockedError("blocked")):
        translated_bot = bot_backend._translate_error(exc)
        translated_member = _classify_rpc_error(exc)
        assert isinstance(translated_bot, MemberPrivacyError)
        assert isinstance(translated_member, MemberPrivacyError)

    uid_exc = UserIdInvalidError("Invalid object ID for a user")
    assert isinstance(bot_backend._translate_error(uid_exc), ValueError)
    assert isinstance(_classify_rpc_error(uid_exc), ValueError)


def test_http_bots_add_returns_structured_403_and_400_for_restricted_and_invalid_bot(
    tmp_path: Path,
) -> None:
    from telegram_assistant.bots.service import BotInfo
    from telegram_assistant.bots.telethon_backend import TelethonBotBackend

    cfg = _make_config(tmp_path)

    class FailingAddClient:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def get_entity(self, _ref: Any) -> Any:
            return SimpleNamespace(id=1000000002, username="guarded_test_bot", first_name="Guarded Bot", bot=True)

        async def get_input_entity(self, _ref: Any) -> Any:
            return SimpleNamespace(channel_id=5742588924, user_id=1000000002, access_hash=1)

        async def __call__(self, _req: Any) -> Any:
            raise self._exc

    # Case 1: 406 BOT_ACCESS_RESTRICTED -> HTTP 403 member_privacy
    restricted_backend = TelethonBotBackend(
        FailingAddClient(_BotAccessRestrictedRpc("RPCError 406: BOT_ACCESS_RESTRICTED"))
    )
    app_restricted = create_app(cfg, bot_backend_factory=lambda _req: restricted_backend)
    with TestClient(app_restricted) as client:
        resp_403 = client.post(
            "/telegram/bots/add",
            headers={"Authorization": "Bearer test-bearer-token"},
            json={
                "telegram_chat_id": 5742588924,
                "bot": "@guarded_test_bot",
                "start_param": "init",
                "as_admin": False,
            },
        )
    assert resp_403.status_code == 403
    assert resp_403.json()["detail"]["error"] == "member_privacy"

    # Case 2: UserIdInvalidError -> HTTP 400 (no 500 traceback)
    invalid_backend = TelethonBotBackend(FailingAddClient(UserIdInvalidError("Invalid object ID for a user")))
    app_invalid = create_app(cfg, bot_backend_factory=lambda _req: invalid_backend)
    with TestClient(app_invalid) as client:
        resp_400 = client.post(
            "/telegram/bots/add",
            headers={"Authorization": "Bearer test-bearer-token"},
            json={
                "telegram_chat_id": 5742588924,
                "bot": "@guarded_test_bot",
                "as_admin": False,
            },
        )
    assert resp_400.status_code == 400
    assert "Invalid object ID" in resp_400.json()["detail"]
    assert isinstance(BotInfo(user_id=1), BotInfo)

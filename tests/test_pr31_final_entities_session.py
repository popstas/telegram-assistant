"""Regression tests for PR #31 final review items on entities and session lock."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChatIdInvalidError,
    ChatInvalidError,
    PeerIdInvalidError,
    UserIdInvalidError,
)
from telethon.tl import functions, types

from telegram_assistant.config.models import DefaultChatFolderConfig, TelegramConfig
from telegram_assistant.entities.telethon_backend import TelethonResolverBackend
from telegram_assistant.groups.telethon_backend import TelethonGroupBackend
from telegram_assistant.telegram_client.entities import resolve_chat_input_entity
from telegram_assistant.telegram_client.session import (
    SessionLockError,
    TelethonSessionManager,
)
from telegram_assistant.worker.queue import FloodWaitError

# ---------------------------------------------------------------------------
# 1. Review #3: PeerUser probed BEFORE iter_dialogs() in resolve_by_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_by_id_cached_peer_user_skips_iter_dialogs() -> None:
    user = SimpleNamespace(id=123456, first_name="Bob", last_name="Smith", username="bob")
    calls: list[str] = []

    class _CachedUserClient:
        async def get_entity(self, peer: Any) -> Any:
            calls.append(type(peer).__name__)
            if isinstance(peer, types.PeerChannel):
                raise ValueError("not a channel")
            if isinstance(peer, types.PeerUser):
                return user
            raise AssertionError(f"unexpected peer probe: {peer!r}")

        async def iter_dialogs(self):
            calls.append("iter_dialogs")
            raise AssertionError("iter_dialogs must not be called for a cached PeerUser")
            yield None  # pragma: no cover

    resolved = await TelethonResolverBackend(_CachedUserClient()).resolve_by_id(123456)
    assert resolved is not None
    assert resolved.chat_id == 123456
    assert resolved.kind == "user"
    assert resolved.title == "Bob Smith"
    assert resolved.username == "bob"
    assert calls == ["PeerChannel", "PeerUser"]


@pytest.mark.asyncio
async def test_resolve_by_id_user_empty_falls_through_to_iter_dialogs() -> None:
    calls: list[str] = []
    dialog_group = SimpleNamespace(id=444, title="Real Group", megagroup=True)

    class _EmptyUserClient:
        async def get_entity(self, peer: Any) -> Any:
            calls.append(type(peer).__name__)
            if isinstance(peer, types.PeerChannel):
                raise ValueError("not cached")
            if isinstance(peer, types.PeerUser):
                return types.UserEmpty(id=444)
            raise AssertionError(f"unexpected peer probe: {peer!r}")

        async def iter_dialogs(self):
            calls.append("iter_dialogs")
            yield SimpleNamespace(entity=dialog_group)

    resolved = await TelethonResolverBackend(_EmptyUserClient()).resolve_by_id(444)
    assert resolved is not None
    assert resolved.chat_id == 444
    assert resolved.kind == "channel"
    assert calls == ["PeerChannel", "PeerUser", "iter_dialogs"]


@pytest.mark.asyncio
async def test_resolve_by_id_peer_user_flood_wait_propagates_without_dialogs() -> None:
    calls: list[str] = []

    class _FakeFlood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"wait {seconds}")
            self.seconds = seconds

    _FakeFlood.__name__ = "FloodWaitError"

    class _FloodUserClient:
        async def get_entity(self, peer: Any) -> Any:
            calls.append(type(peer).__name__)
            if isinstance(peer, types.PeerChannel):
                raise ValueError("not a channel")
            if isinstance(peer, types.PeerUser):
                raise _FakeFlood(12)
            raise AssertionError("unexpected probe")

        async def iter_dialogs(self):
            calls.append("iter_dialogs")
            raise AssertionError("iter_dialogs must not run after FloodWaitError")
            yield None  # pragma: no cover

    with pytest.raises(FloodWaitError) as exc_info:
        await TelethonResolverBackend(_FloodUserClient()).resolve_by_id(777)
    assert exc_info.value.seconds == 12
    assert calls == ["PeerChannel", "PeerUser"]


@pytest.mark.asyncio
async def test_resolve_by_id_peer_chat_fallback_rejects_chat_empty() -> None:
    calls: list[str] = []

    class _ChatEmptyFallbackClient:
        async def get_entity(self, peer: Any) -> Any:
            calls.append(type(peer).__name__)
            if isinstance(peer, types.PeerChat):
                return types.ChatEmpty(id=555)
            raise ValueError("miss")

        async def iter_dialogs(self):
            calls.append("iter_dialogs")
            if False:
                yield None

    assert await TelethonResolverBackend(_ChatEmptyFallbackClient()).resolve_by_id(555) is None
    assert calls == ["PeerChannel", "PeerUser", "iter_dialogs", "PeerChat"]


# ---------------------------------------------------------------------------
# 2. TODO #1: resolve_chat_input_entity propagates non-not-found errors
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: ConnectionError("network dropped"),
        lambda: TimeoutError("timed out"),
        lambda: OSError("socket unreachable"),
        lambda: RuntimeError("unexpected client failure"),
    ],
)
async def test_resolve_chat_input_entity_propagates_network_errors_at_every_stage(
    error_factory: Any,
) -> None:
    # Stage 1: PeerChannel probe fails with transient/unexpected error
    class _FailChannelClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, types.PeerChannel):
                raise error_factory()
            raise ValueError("Could not find the input entity")

        async def iter_dialogs(self):
            raise AssertionError("iter_dialogs must not run after non-not-found error")
            yield None  # pragma: no cover

    with pytest.raises(type(error_factory())):
        await resolve_chat_input_entity(_FailChannelClient(), 123456)

    # Stage 2: iter_dialogs fails with transient/unexpected error
    class _FailDialogsClient:
        async def get_input_entity(self, ref: Any) -> Any:
            raise ValueError("Could not find the input entity")

        async def iter_dialogs(self):
            raise error_factory()
            yield None  # pragma: no cover

        async def __call__(self, req: Any) -> Any:
            raise AssertionError("GetFullChatRequest must not run after non-not-found error")

    with pytest.raises(type(error_factory())):
        await resolve_chat_input_entity(_FailDialogsClient(), 123456)

    # Stage 3: GetFullChatRequest fails with transient/unexpected error
    class _FailFullChatClient:
        async def get_input_entity(self, ref: Any) -> Any:
            raise ValueError("Could not find the input entity")

        async def iter_dialogs(self):
            if False:
                yield None

        async def __call__(self, req: Any) -> Any:
            assert isinstance(req, functions.messages.GetFullChatRequest)
            raise error_factory()

    with pytest.raises(type(error_factory())):
        await resolve_chat_input_entity(_FailFullChatClient(), 123456)

    # chat_exists must propagate the transient error instead of returning False
    backend = TelethonGroupBackend(_FailFullChatClient())
    with pytest.raises(type(error_factory())):
        await backend.chat_exists(chat_id=123456)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "not_found_exc",
    [
        ChatIdInvalidError(request=None),
        PeerIdInvalidError(request=None),
        ChannelInvalidError(request=None),
        ChannelPrivateError(request=None),
        ChatInvalidError(request=None),
        UserIdInvalidError(request=None),
        ValueError("not found"),
    ],
)
async def test_resolve_chat_input_entity_returns_original_value_error_on_not_found(
    not_found_exc: Exception,
) -> None:
    original = ValueError("Could not find the input entity for PeerUser(user_id=999)")

    class _NotFoundFullChatClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, types.PeerChannel):
                raise not_found_exc
            raise original

        async def iter_dialogs(self):
            if False:
                yield None

        async def __call__(self, req: Any) -> Any:
            assert isinstance(req, functions.messages.GetFullChatRequest)
            raise not_found_exc

    with pytest.raises(ValueError) as exc_info:
        await resolve_chat_input_entity(_NotFoundFullChatClient(), 999)
    assert exc_info.value is original

    # chat_exists maps definite not-found back to False
    assert await TelethonGroupBackend(_NotFoundFullChatClient()).chat_exists(chat_id=999) is False


@pytest.mark.asyncio
async def test_resolve_chat_input_entity_minimal_client_propagates_non_not_found_peer_chat() -> None:
    class _MinimalFailingClient:
        async def get_input_entity(self, ref: Any) -> Any:
            if isinstance(ref, types.PeerChat):
                raise ConnectionError("peer chat lookup failed")
            raise ValueError("Could not find the input entity")

    with pytest.raises(ConnectionError, match="peer chat lookup failed"):
        await resolve_chat_input_entity(_MinimalFailingClient(), 4242)


# ---------------------------------------------------------------------------
# 3. TODO #5: get_client() acquires session file lock off the event loop
# ---------------------------------------------------------------------------


class _StubClient:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False


@pytest.mark.asyncio
async def test_get_client_session_lock_wait_does_not_block_event_loop(
    tmp_path: Path,
) -> None:
    session_file = tmp_path / "busy.session"
    lock_path = str(session_file) + ".lock"
    external_lock = FileLock(
        lock_path,
        timeout=0.5,
        thread_local=False,
        preserve_lock_file=True,
        fallback_to_soft=False,
    )
    external_lock.acquire()
    try:
        cfg = TelegramConfig(
            api_id=12345,
            api_hash="0" * 32,
            session_path=str(session_file),
            session_lock_timeout_seconds=0.5,
            default_chat_folder=DefaultChatFolderConfig(folder_name="Clients"),
        )
        manager = TelethonSessionManager(
            cfg,
            client_factory=_StubClient,
            lock_session=True,
        )

        ticks: list[float] = []
        started = time.monotonic()

        async def _ticker() -> None:
            for _ in range(5):
                await asyncio.sleep(0.02)
                ticks.append(time.monotonic() - started)

        lock_task = asyncio.create_task(manager.get_client())
        tick_task = asyncio.create_task(_ticker())

        await tick_task
        # While lock_task is still waiting (~0.5s), all 5 ticks completed quickly.
        assert not lock_task.done()
        assert len(ticks) == 5
        assert ticks[-1] < 0.35

        with pytest.raises(SessionLockError):
            await lock_task
    finally:
        external_lock.release()


@pytest.mark.asyncio
async def test_get_client_cross_thread_acquire_and_disconnect_releases_os_lock(
    tmp_path: Path,
) -> None:
    session_file = tmp_path / "release.session"
    lock_path = str(session_file) + ".lock"
    cfg = TelegramConfig(
        api_id=12345,
        api_hash="0" * 32,
        session_path=str(session_file),
        session_lock_timeout_seconds=0.2,
        default_chat_folder=DefaultChatFolderConfig(folder_name="Clients"),
    )
    manager = TelethonSessionManager(
        cfg,
        client_factory=_StubClient,
        lock_session=True,
    )
    await manager.get_client()

    probe = FileLock(
        lock_path,
        timeout=0.05,
        thread_local=False,
        preserve_lock_file=True,
        fallback_to_soft=False,
    )
    # OS lock is actually held after async get_client() returns
    with pytest.raises(FileLockTimeout):
        probe.acquire()

    # disconnect() on the event loop thread must cleanly release the lock acquired in worker thread
    await manager.disconnect()
    probe.acquire()
    assert probe.is_locked
    probe.release()


@pytest.mark.asyncio
async def test_get_client_cancel_while_waiting_does_not_leak_session_lock(
    tmp_path: Path,
) -> None:
    session_file = tmp_path / "cancel.session"
    lock_path = str(session_file) + ".lock"
    external_lock = FileLock(
        lock_path,
        timeout=0.5,
        thread_local=False,
        preserve_lock_file=True,
        fallback_to_soft=False,
    )
    external_lock.acquire()
    cfg = TelegramConfig(
        api_id=12345,
        api_hash="0" * 32,
        session_path=str(session_file),
        session_lock_timeout_seconds=1.0,
        default_chat_folder=DefaultChatFolderConfig(folder_name="Clients"),
    )
    manager = TelethonSessionManager(
        cfg,
        client_factory=_StubClient,
        lock_session=True,
    )

    try:
        task = asyncio.create_task(manager.get_client())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        external_lock.release()

    # Release the external lock; the cancelled worker thread may briefly acquire
    # and must immediately release without leaking the OS lock.
    await asyncio.sleep(0.15)

    probe = FileLock(
        lock_path,
        timeout=0.1,
        thread_local=False,
        preserve_lock_file=True,
        fallback_to_soft=False,
    )
    probe.acquire()
    assert probe.is_locked
    probe.release()
    assert manager._session_file_lock is None


@pytest.mark.asyncio
async def test_get_client_cancel_stops_worker_thread_promptly_via_cancel_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    session_file = tmp_path / "cancel_prompt.session"
    lock_path = str(session_file) + ".lock"
    external_lock = FileLock(
        lock_path,
        timeout=5.0,
        thread_local=False,
        preserve_lock_file=True,
        fallback_to_soft=False,
    )
    external_lock.acquire()
    cfg = TelegramConfig(
        api_id=12345,
        api_hash="0" * 32,
        session_path=str(session_file),
        session_lock_timeout_seconds=10.0,
        default_chat_folder=DefaultChatFolderConfig(folder_name="Clients"),
    )
    manager = TelethonSessionManager(
        cfg,
        client_factory=_StubClient,
        lock_session=True,
    )

    real_to_thread = asyncio.to_thread
    worker_exited = threading.Event()

    async def _tracked_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        def _wrapped() -> Any:
            try:
                return func(*args, **kwargs)
            finally:
                worker_exited.set()

        return await real_to_thread(_wrapped)

    monkeypatch.setattr(asyncio, "to_thread", _tracked_to_thread)

    try:
        task = asyncio.create_task(manager.get_client())
        await asyncio.sleep(0.05)
        cancel_started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Worker thread must exit promptly (well before the 10s lock timeout)
        # even while external_lock is STILL held.
        assert await real_to_thread(worker_exited.wait, 1.0)
        assert time.monotonic() - cancel_started < 1.0
        assert manager._session_file_lock is None
    finally:
        external_lock.release()

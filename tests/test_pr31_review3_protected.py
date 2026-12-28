"""Tests for PR #31 review #3 finding #1: invalid-format usernames in protected_accounts.

Covers:
1. ``is_valid_telegram_username`` and ``is_invalid_username_ref`` classification
   against ``telethon.utils.parse_username`` (valid usernames, invalid typos
   such as ``@ops-backup`` / ``@ab`` / ``@12345`` / ``@a_``, phones, numeric IDs,
   and Telethon ``me``/``self`` aliases).
2. ``is_definite_user_not_found`` treating Telethon's local
   ``Cannot find any entity corresponding to ...`` as definite not-found for
   invalid usernames while keeping phones, valid usernames, cache misses, and
   transient/RPC/safety/flood errors fail-closed.
3. ``TelethonMemberBackend.resolve_user_id`` classifying invalid usernames as
   cached ``ProtectedUserNotFoundError`` without hitting Telegram, while
   preserving fail-closed propagation for unresolved phones and transient errors.
4. End-to-end moderation (``restrict_member``, ``demote_member``,
   ``promote_member``, ``set_member_rank``, and ``remove`` via both
   ``check_protected_member`` and HTTP ``/telegram/groups/{chat_id}/members/bulk-remove``)
   succeeding with a warning when a typo/invalid username is in
   ``protected_accounts``, while still blocking real protected accounts and
   failing closed on unresolved phones or transient errors on valid usernames.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from telethon.tl import types

from telegram_assistant.config.loader import load_config_from_text
from telegram_assistant.http_api.app import create_app
from telegram_assistant.members.service import (
    ProtectedAccountError,
    ProtectedUserNotFoundError,
    _fallback_parse_username,
    check_protected_member,
    demote_member,
    is_definite_user_not_found,
    is_invalid_username_ref,
    is_valid_telegram_username,
    normalize_user_ref,
    promote_member,
    restrict_member,
    set_member_rank,
)
from telegram_assistant.members.telethon_backend import TelethonMemberBackend
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.errors import AccountFrozenError
from telegram_assistant.worker.queue import FloodWaitError

# ---------------------------------------------------------------------------
# 1. Username format validation & is_definite_user_not_found
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "valid_ref",
    [
        "@valid_user",
        "valid_user",
        "@Valid_User_123",
        "@abcd",
        "@a" + "b" * 31,
        "https://t.me/valid_user",
        "t.me/valid_user",
        "https://telegram.me/valid_user/",
    ],
)
def test_valid_telegram_usernames_are_not_flagged_invalid(valid_ref: str) -> None:
    assert is_valid_telegram_username(valid_ref) is True
    assert is_invalid_username_ref(valid_ref) is False
    assert is_invalid_username_ref(normalize_user_ref(valid_ref)) is False


@pytest.mark.parametrize(
    "invalid_ref",
    [
        "@ops-backup",
        "ops-backup",
        "@ab",
        "ab",
        "@12345",
        "@12345678901",
        "@ops-12345678901",
        "ops-12345678901",
        "@a_",
        "@user__name",
        "@_leading",
        "@a" + "b" * 32,
        "@me",
        "t.me/bad-name",
        "https://t.me/bad-name",
        "https://t.me/+invitehash123",
    ],
)
def test_invalid_telegram_usernames_are_detected(invalid_ref: str) -> None:
    assert is_valid_telegram_username(invalid_ref) is False
    assert is_invalid_username_ref(invalid_ref) is True
    assert is_invalid_username_ref(normalize_user_ref(invalid_ref)) is True


@pytest.mark.parametrize(
    "non_username_or_alias",
    [
        "+79990001122",
        "+7-999-000-11-22",
        "@+7-999-000-11-22",
        "+298 123456",
        "@+298 123456",
        "+1 234-567",
        "https://t.me/+79990001122",
        "123456",
        "-1001234567890",
        "me",
        "self",
    ],
)
def test_phones_numeric_ids_and_self_aliases_are_not_invalid_usernames(
    non_username_or_alias: str,
) -> None:
    assert is_invalid_username_ref(non_username_or_alias) is False
    assert is_invalid_username_ref(normalize_user_ref(non_username_or_alias)) is False


def test_fallback_parse_username_matches_telethon_parse_username() -> None:
    from telethon.utils import parse_username

    samples = [
        "@valid_user",
        "valid_user",
        "https://t.me/valid_user",
        "t.me/valid_user/",
        "https://telegram.me/valid_user",
        "t.me/bad-name",
        "https://t.me/+invitehash123",
        "https://t.me/joinchat/abc123",
        "tg://join?invite=abc123",
        "@ops-backup",
        "@ab",
        "@ops-12345678901",
        "@a_",
        "@_leading",
        "@user__name",
    ]
    for sample in samples:
        assert _fallback_parse_username(sample) == parse_username(sample), sample


def test_is_definite_user_not_found_distinguishes_invalid_usernames_from_phones_and_errors() -> None:
    # Telethon's local ValueError for invalid usernames -> definite not-found
    for typo in (
        "@ops-backup",
        "@ab",
        "ops-backup",
        "ab",
        "@12345",
        "@12345678901",
        "@ops-12345678901",
        "t.me/bad-name",
        "@a_",
    ):
        exc = ValueError(f'Cannot find any entity corresponding to "{typo}"')
        assert is_definite_user_not_found(exc) is True
        assert is_definite_user_not_found(exc, user=typo) is True
        assert is_definite_user_not_found(exc, user=normalize_user_ref(typo)) is True

    # Valid nonexistent usernames -> definite not-found
    username_not_occupied = type("UsernameNotOccupiedError", (Exception,), {})
    username_invalid = type("UsernameInvalidError", (Exception,), {})
    assert is_definite_user_not_found(username_not_occupied("USERNAME_NOT_OCCUPIED")) is True
    assert is_definite_user_not_found(username_invalid("USERNAME_INVALID")) is True
    assert (
        is_definite_user_not_found(ValueError('No user has "missing_user" as username'))
        is True
    )

    # Unresolved phones (including 7-9 digit formatted phones) -> MUST stay fail-closed (False)
    for phone in ("+79990001122", "+7-999-000-11-22", "+298 123456", "+1 234-567"):
        exc = ValueError(f'Cannot find any entity corresponding to "{phone}"')
        assert is_definite_user_not_found(exc) is False
        assert is_definite_user_not_found(exc, user=phone) is False
        assert is_definite_user_not_found(exc, user=normalize_user_ref(phone)) is False

    # Valid username / t.me URL / me alias with generic entity-not-found -> MUST stay fail-closed
    for valid_ref in ("@valid_user", "https://t.me/valid_user", "t.me/valid_user", "me"):
        valid_cannot_find = ValueError(
            f'Cannot find any entity corresponding to "{valid_ref}"'
        )
        assert is_definite_user_not_found(valid_cannot_find) is False
        assert is_definite_user_not_found(valid_cannot_find, user=valid_ref) is False
        assert (
            is_definite_user_not_found(
                valid_cannot_find, user=normalize_user_ref(valid_ref)
            )
            is False
        )

    cache_miss = ValueError('Could not find the input entity for "@valid_user"')
    assert is_definite_user_not_found(cache_miss, user="@valid_user") is False

    # Transient, RPC, safety, and flood errors -> MUST stay fail-closed
    rpc_error = type("RPCError", (Exception,), {})
    for err in (
        ConnectionError("network down"),
        TimeoutError("rpc timed out"),
        rpc_error("INTERNAL_SERVER_ERROR"),
        FloodWaitError(15.0),
        AccountFrozenError("frozen", account_id="acc1"),
    ):
        assert is_definite_user_not_found(err, user="@valid_user") is False
        assert is_definite_user_not_found(err, user="@ops-backup") is False


# ---------------------------------------------------------------------------
# 2. TelethonMemberBackend.resolve_user_id behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telethon_backend_resolve_user_id_handles_invalid_usernames_phones_and_transient() -> None:
    username_not_occupied = type("UsernameNotOccupiedError", (Exception,), {})
    rpc_error = type("RPCError", (Exception,), {})

    class _Client:
        def __init__(self) -> None:
            self.calls: list[Any] = []
            self.fail_transient = True

        async def get_entity(self, ref: Any) -> Any:
            self.calls.append(ref)
            if ref == "me":
                return SimpleNamespace(id=10001)
            if ref == "@nonexistent_valid":
                raise username_not_occupied("USERNAME_NOT_OCCUPIED")
            if ref == "+79990001122":
                raise ValueError(
                    'Cannot find any entity corresponding to "+79990001122"'
                )
            if ref == "@flaky_valid":
                if self.fail_transient:
                    raise ConnectionError("network down")
                return SimpleNamespace(id=20002)
            if ref == "@rpc_error_valid":
                raise rpc_error("INTERNAL_SERVER_ERROR")
            raise AssertionError(f"unexpected get_entity call for {ref!r}")

    client = _Client()
    backend = TelethonMemberBackend(client)

    # Invalid-format usernames raise ProtectedUserNotFoundError without calling Telethon
    for typo in ("@ops-backup", "@ab", "ops-backup", "ab", "@12345", "@a_"):
        with pytest.raises(ProtectedUserNotFoundError, match="invalid Telegram username"):
            await backend.resolve_user_id(typo)
    assert client.calls == []

    # Repeated calls hit the not-found cache cleanly
    with pytest.raises(ProtectedUserNotFoundError):
        await backend.resolve_user_id("@ops-backup")
    assert client.calls == []

    # "me" still delegates to Telethon get_entity("me")
    assert await backend.resolve_user_id("me") == 10001
    assert client.calls == ["me"]

    # Valid nonexistent username translates to cached ProtectedUserNotFoundError
    with pytest.raises(ProtectedUserNotFoundError):
        await backend.resolve_user_id("@nonexistent_valid")
    calls_after_nonexistent = len(client.calls)
    with pytest.raises(ProtectedUserNotFoundError):
        await backend.resolve_user_id("@nonexistent_valid")
    assert len(client.calls) == calls_after_nonexistent

    # Unresolved phone number propagates ValueError uncached (NOT ProtectedUserNotFoundError)
    with pytest.raises(ValueError, match=r"\+79990001122"):
        await backend.resolve_user_id("+79990001122")
    assert "+79990001122" not in backend._not_found_users

    # Transient network / RPC errors on valid usernames propagate uncached
    with pytest.raises(ConnectionError):
        await backend.resolve_user_id("@flaky_valid")
    with pytest.raises(Exception, match="INTERNAL_SERVER_ERROR"):
        await backend.resolve_user_id("@rpc_error_valid")
    client.fail_transient = False
    assert await backend.resolve_user_id("@flaky_valid") == 20002


# ---------------------------------------------------------------------------
# 3. Moderation operations with typo/invalid usernames in protected_accounts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_moderation_ops_succeed_when_protected_list_contains_invalid_usernames(
    caplog: pytest.LogCaptureFixture,
) -> None:
    username_not_occupied = type("UsernameNotOccupiedError", (Exception,), {})

    class _Client:
        def __init__(self) -> None:
            self.rpc_actions = 0
            self.entity_calls: list[Any] = []

        async def get_entity(self, ref: Any) -> Any:
            self.entity_calls.append(ref)
            if ref == "@live_admin":
                return SimpleNamespace(id=777001)
            if ref == "@unrelated":
                return SimpleNamespace(id=888002)
            if ref == "@valid_missing":
                raise username_not_occupied("USERNAME_NOT_OCCUPIED")
            if ref in ("@ops-backup", "@ab", "@12345", "@a_"):
                raise ValueError(
                    f'Cannot find any entity corresponding to "{ref}"'
                )
            raise AssertionError(f"unexpected get_entity({ref!r})")

        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=1, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            self.rpc_actions += 1
            return SimpleNamespace()

    client = _Client()
    backend = TelethonMemberBackend(client)
    protected = {
        "@ops-backup",
        "@ab",
        "ops-backup",
        "@12345",
        "@a_",
        "@valid_missing",
        "@live_admin",
    }

    with caplog.at_level(logging.WARNING, logger="telegram_assistant.members.service"):
        r_restrict = await restrict_member(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            protected_users=protected,
        )
        r_demote = await demote_member(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            protected_users=protected,
        )
        r_promote = await promote_member(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            protected_users=protected,
        )
        r_rank = await set_member_rank(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            rank="member",
            protected_users=protected,
        )
        remove_warnings = await check_protected_member(
            "@unrelated",
            protected,
            force=False,
            action="remove",
            dry_run=False,
            backend=backend,
        )
        dry_warnings = await check_protected_member(
            "@unrelated",
            protected,
            force=False,
            action="restrict",
            dry_run=True,
            backend=backend,
        )

    assert (
        r_restrict.action,
        r_demote.action,
        r_promote.action,
        r_rank.action,
    ) == ("restricted", "demoted", "promoted", "rank_updated")
    assert remove_warnings == []
    assert dry_warnings == []
    assert client.rpc_actions == 4

    # Warnings were emitted for the invalid-format usernames
    warning_messages = [rec.message for rec in caplog.records]
    assert any(
        "protected_member_entry_not_found" in msg and "@ops-backup" in msg
        for msg in warning_messages
    )
    assert any(
        "protected_member_entry_not_found" in msg and "@ab" in msg
        for msg in warning_messages
    )
    # Invalid usernames were never even sent to Telethon get_entity
    assert "@ops-backup" not in client.entity_calls
    assert "@ab" not in client.entity_calls

    # Real protected account is STILL blocked by numeric ID despite typos in list
    with pytest.raises(ProtectedAccountError, match="777001"):
        await restrict_member(
            backend=backend,
            chat_id=-1001,
            user="777001",
            protected_users=protected,
        )

    # Exact string match against the typo entry itself still blocks
    with pytest.raises(ProtectedAccountError, match="@ops-backup"):
        await check_protected_member(
            "@ops-backup",
            protected,
            force=False,
            action="remove",
            backend=backend,
        )


@pytest.mark.asyncio
async def test_custom_backend_raising_telethon_cannot_find_entity_on_typo_still_skips_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Even a non-Telethon backend raising Telethon's ValueError skips invalid usernames."""

    class _CustomBackend:
        async def resolve_user_id(self, user: str) -> int | None:
            if user == "@unrelated":
                return 888002
            raise ValueError(f'Cannot find any entity corresponding to "{user}"')

    with caplog.at_level(logging.WARNING, logger="telegram_assistant.members.service"):
        warnings = await check_protected_member(
            "@unrelated",
            {"@ops-backup", "@ab"},
            force=False,
            action="remove",
            backend=_CustomBackend(),
        )
    assert warnings == []
    assert any(
        "protected_member_entry_not_found" in rec.message for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_unresolved_phone_and_transient_valid_username_still_fail_closed_with_typos() -> None:
    rpc_error = type("RPCError", (Exception,), {})

    class _Client:
        def __init__(self) -> None:
            self.actions = 0
            self.mode = "connection"

        async def get_entity(self, ref: Any) -> Any:
            if ref == "@unrelated":
                return SimpleNamespace(id=888002)
            if ref == "+79990001122":
                raise ValueError(
                    'Cannot find any entity corresponding to "+79990001122"'
                )
            if ref == "@valid_admin":
                if self.mode == "connection":
                    raise ConnectionError("network down")
                if self.mode == "timeout":
                    raise TimeoutError("rpc timed out")
                raise rpc_error("INTERNAL_SERVER_ERROR")
            raise AssertionError(f"unexpected ref {ref!r}")

        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=1, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            self.actions += 1
            return SimpleNamespace()

    client = _Client()
    backend = TelethonMemberBackend(client)

    # Unresolved phone number alongside invalid username MUST still fail closed
    protected_with_phone = {"@ops-backup", "@ab", "+79990001122"}
    for coro in (
        restrict_member(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            protected_users=protected_with_phone,
        ),
        demote_member(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            protected_users=protected_with_phone,
        ),
        promote_member(
            backend=backend,
            chat_id=-1001,
            user="@unrelated",
            protected_users=protected_with_phone,
        ),
        check_protected_member(
            "@unrelated",
            protected_with_phone,
            force=False,
            action="remove",
            backend=backend,
        ),
    ):
        with pytest.raises(ProtectedAccountError, match=r"\+79990001122"):
            await coro

    # Valid username with transient errors alongside invalid username MUST still fail closed
    protected_with_valid = {"@ops-backup", "@ab", "@valid_admin"}
    for mode in ("connection", "timeout", "rpc"):
        client.mode = mode
        with pytest.raises(ProtectedAccountError, match="@valid_admin"):
            await restrict_member(
                backend=backend,
                chat_id=-1001,
                user="@unrelated",
                protected_users=protected_with_valid,
            )
        with pytest.raises(ProtectedAccountError, match="@valid_admin"):
            await check_protected_member(
                "@unrelated",
                protected_with_valid,
                force=False,
                action="remove",
                backend=backend,
            )
    assert client.actions == 0


def test_http_bulk_remove_succeeds_with_typo_in_reserve_admins_and_still_blocks_live_admin(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["session_path"] = str(tmp_path / "test.session")
    raw["telegram"]["reserve_admins"] = ["@ops-backup", "@ab", "@live_admin"]
    raw["telegram"]["reserve_members"] = []
    config = load_config_from_text(yaml.safe_dump(raw))
    store = OperationStore(tmp_path / "remove.db")

    class _Client:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def get_entity(self, ref: Any) -> Any:
            if ref == "@live_admin":
                return SimpleNamespace(id=777001)
            if ref == "@planfix_bot":
                return SimpleNamespace(id=777002)
            if ref == "@unrelated":
                return SimpleNamespace(id=888002)
            raise ValueError(f'Cannot find any entity corresponding to "{ref}"')

        async def get_input_entity(self, ref: Any) -> Any:
            return types.InputPeerChannel(channel_id=1, access_hash=1)

        async def __call__(self, req: Any) -> Any:
            self.calls.append(type(req).__name__)
            return SimpleNamespace()

    backend = TelethonMemberBackend(_Client())
    app = create_app(
        config,
        session_manager=None,
        member_backend_factory=lambda _req: backend,
        member_remove_backend_factory=lambda _req: backend,
        operation_store=store,
    )
    http = TestClient(app)

    # Removing an unrelated member succeeds despite @ops-backup and @ab in reserve_admins
    resp_ok = http.post(
        "/telegram/groups/-1001/members/bulk-remove",
        json={
            "operation_id": "op-typo-ok",
            "items": [{"user": "@unrelated"}],
        },
        headers={"Authorization": "Bearer secret_token"},
    )
    assert resp_ok.status_code == 200, resp_ok.text
    assert resp_ok.json()["removed"] == 1

    # Removing the live admin by numeric user ID is STILL blocked with 409
    resp_blocked = http.post(
        "/telegram/groups/-1001/members/bulk-remove",
        json={
            "operation_id": "op-live-blocked",
            "items": [{"user": "777001"}],
        },
        headers={"Authorization": "Bearer secret_token"},
    )
    assert resp_blocked.status_code == 409, resp_blocked.text
    assert resp_blocked.json()["detail"]["error"] == "protected_accounts"


# ---------------------------------------------------------------------------
# 4. Regression tests: "me"/"self" cache isolation, t.me URLs, short phones,
#    and digit-heavy invalid usernames
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_me_and_at_me_do_not_collide_in_telethon_backend_cache() -> None:
    class _Client:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def get_entity(self, ref: Any) -> Any:
            self.calls.append(ref)
            if ref == "me":
                return SimpleNamespace(id=10001)
            if ref == "self":
                return SimpleNamespace(id=10001)
            if ref == "@self":
                return SimpleNamespace(id=20002)
            raise AssertionError(f"unexpected get_entity({ref!r})")

    # Order 1: "@me" first (invalid username), then "me" (valid self alias)
    client1 = _Client()
    backend1 = TelethonMemberBackend(client1)
    with pytest.raises(ProtectedUserNotFoundError):
        await backend1.resolve_user_id("@me")
    assert await backend1.resolve_user_id("me") == 10001
    assert client1.calls == ["me"]

    # Order 2: "me" first (resolved self), then "@me" (must still be invalid username!)
    client2 = _Client()
    backend2 = TelethonMemberBackend(client2)
    assert await backend2.resolve_user_id("me") == 10001
    with pytest.raises(ProtectedUserNotFoundError):
        await backend2.resolve_user_id("@me")
    assert client2.calls == ["me"]

    # "self" alias vs "@self" username stay isolated too
    assert await backend2.resolve_user_id("self") == 10001
    assert await backend2.resolve_user_id("@self") == 20002


@pytest.mark.asyncio
async def test_protected_member_preserves_me_tme_urls_and_short_formatted_phones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _Client:
        def __init__(self) -> None:
            self.calls: list[Any] = []
            self.fail_me = False

        async def get_entity(self, ref: Any) -> Any:
            self.calls.append(ref)
            if ref == "@unrelated":
                return SimpleNamespace(id=888002)
            if ref == "me":
                if self.fail_me:
                    raise ValueError('Cannot find any entity corresponding to "me"')
                return SimpleNamespace(id=10001)
            if ref in ("https://t.me/valid_user", "t.me/valid_user"):
                return SimpleNamespace(id=30003)
            if ref in ("+298 123456", "+1 234-567"):
                raise ValueError(f'Cannot find any entity corresponding to "{ref}"')
            raise AssertionError(f"unexpected get_entity({ref!r})")

    client = _Client()
    backend = TelethonMemberBackend(client)

    # "me" in protected_users resolves via get_entity("me") and protects self's numeric ID
    with pytest.raises(ProtectedAccountError, match="10001"):
        await check_protected_member(
            "10001",
            ["me"],
            force=False,
            action="restrict",
            backend=backend,
        )
    assert "me" in client.calls

    # Valid t.me/ username URLs resolve and protect the account's numeric ID
    for url in ("https://t.me/valid_user", "t.me/valid_user"):
        with pytest.raises(ProtectedAccountError, match="30003"):
            await check_protected_member(
                "30003",
                [url],
                force=False,
                action="demote",
                backend=backend,
            )

    # Failing "me" lookup MUST fail closed (never treated as ProtectedUserNotFoundError)
    client_fail_me = _Client()
    client_fail_me.fail_me = True
    backend_fail_me = TelethonMemberBackend(client_fail_me)
    with pytest.raises(ProtectedAccountError):
        await check_protected_member(
            "@unrelated",
            ["me"],
            force=False,
            action="restrict",
            backend=backend_fail_me,
        )

    # 7-9 digit formatted phones (and "@+<phone>" normalized form) MUST stay fail-closed
    for phone in ("+298 123456", "@+298 123456", "+1 234-567"):
        with pytest.raises(ProtectedAccountError):
            await check_protected_member(
                "@unrelated",
                [phone],
                force=False,
                action="restrict",
                backend=backend,
            )

    # Digit-heavy invalid usernames & invalid t.me URLs ARE skipped with warnings
    with caplog.at_level(logging.WARNING, logger="telegram_assistant.members.service"):
        warnings = await check_protected_member(
            "@unrelated",
            ["@ops-12345678901", "@12345678901", "t.me/bad-name", "@me"],
            force=False,
            action="restrict",
            backend=backend,
        )
    assert warnings == []
    assert any(
        "protected_member_entry_not_found" in rec.message
        and "@ops-12345678901" in rec.message
        for rec in caplog.records
    )
    assert any(
        "protected_member_entry_not_found" in rec.message
        and "t.me/bad-name" in rec.message
        for rec in caplog.records
    )


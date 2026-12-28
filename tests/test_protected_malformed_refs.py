"""Malformed but identifiable protected entries must fail closed.

Only plain handles Telegram rejects (``@ops-backup``, ``@ab``) and invite links
can be skipped as "definitely not a user". Links, phones with unusual separators and typos still
point at a real person, so moderation is refused until the entry is fixed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from telethon import utils

from telegram_assistant.members.service import (
    ProtectedAccountError,
    check_protected_member,
    is_invalid_username_ref,
)
from telegram_assistant.members.telethon_backend import TelethonMemberBackend

PROTECTED_ID = 777
OTHER_ID = 5


class _Client:
    """Resolve references with Telethon's own phone/username grammar."""

    async def get_entity(self, ref):
        text = str(ref)
        if utils.parse_phone(text):
            return SimpleNamespace(id=PROTECTED_ID)
        username, is_invite = utils.parse_username(text)
        if username and not is_invite:
            if username == "alice_w":
                return SimpleNamespace(id=PROTECTED_ID)
            raise ValueError(f'No user has "{username}" as username')
        raise ValueError(f'Cannot find any entity corresponding to "{text}"')


async def _check(target: int, entry: str) -> list[str]:
    return await check_protected_member(
        str(target),
        [entry],
        action="restrict",
        backend=TelethonMemberBackend(_Client()),
    )


MALFORMED = [
    "https://t.me/alice_w?start=1",
    "https://t.me/alice_w/12",
    "https://t.me/s/alice_w",
    "https://t.me/@alice_w",
    "tg://resolve?domain=alice_w",
    "tg://user?id=777",
    "@alice_w (Alice)",
    "@alice_w,",
    "@@alice_w",
    "+7.999.000.11.22",
    "+298.123.456",
    "@\u0430lice_w",  # Cyrillic "a"
]


@pytest.mark.parametrize("entry", MALFORMED)
async def test_malformed_identifiable_entry_fails_closed(entry: str) -> None:
    assert not is_invalid_username_ref(entry)
    with pytest.raises(ProtectedAccountError, match="cannot verify"):
        await _check(PROTECTED_ID, entry)


async def test_space_after_at_sign_resolves_to_the_protected_user() -> None:
    with pytest.raises(ProtectedAccountError, match="refusing to restrict protected"):
        await _check(PROTECTED_ID, "@ alice_w")
    assert await _check(OTHER_ID, "@ alice_w") == []


@pytest.mark.parametrize(
    "entry", ["@ops-backup", "ops-backup", "@ab", "@12345678901", "t.me/ops-backup"]
)
async def test_handle_like_invalid_entry_is_still_skipped(entry: str) -> None:
    assert is_invalid_username_ref(entry)
    assert await _check(OTHER_ID, entry) == []

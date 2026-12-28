"""Read-only chat metadata — the inspect op of the chats domain.

A READ op in the shape of :mod:`telegram_assistant.members.listing`: no
operation row, no idempotency key, no ``--dry-run``. It answers "what is this
chat" for every peer kind with one flat payload, so a caller can read
``ttl_period`` without knowing whether the target is a supergroup or a private
chat.

The payload is a *curated* set rather than a dump of Telethon's ``*Full``
objects: those carry 60+ fields that move with the Telegram layer, and pinning
tests to them would turn a Telethon upgrade into a test failure. ``raw`` is the
escape hatch for everything left out.
"""

from __future__ import annotations

import base64
import binascii
import inspect
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from telegram_assistant.access.service import AccessLevel, Authorizer
from telegram_assistant.entities.service import EntityResolver
from telegram_assistant.telegram_client.errors import AccountSafetyError
from telegram_assistant.worker.queue import FloodWaitError

#: Peer kinds ``ChatInfo.kind`` may report.
CHAT_KINDS: frozenset[str] = frozenset(
    {"user", "bot", "basic_group", "supergroup", "channel"}
)


@dataclass(frozen=True)
class ChatInfo:
    """One chat's metadata, flat and kind-agnostic.

    Every field exists for every kind; the ones Telegram does not answer for a
    given peer are ``None`` (or ``False`` for flags). That is deliberate — a
    caller running ``jq .ttl_period`` must not have to branch on ``kind``.
    """

    # --- identity (all kinds) ---
    chat_id: int
    kind: str
    title: str | None = None
    username: str | None = None
    usernames: tuple[str, ...] = ()
    about: str | None = None
    created_at: datetime | None = None

    # --- the reason this op exists, plus the settings next to it ---
    ttl_period: int | None = None
    pinned_message_id: int | None = None
    archived: bool = False
    #: Notifications suppressed *right now* — i.e. ``muted_until`` is in the
    #: future. An expired mute, and the ``mute_until = 0`` Telegram writes for
    #: an unmute, both report ``False`` with ``muted_until`` ``None``.
    muted: bool = False
    muted_until: datetime | None = None
    #: The separate ``silent`` notify flag: the notification's *sound* is off,
    #: which is not the same thing as the chat being muted — hence its own
    #: field rather than being folded into ``muted``.
    silent: bool = False
    has_scheduled: bool = False

    # --- trust / restrictions (all kinds) ---
    restricted: bool = False
    restriction_reason: tuple[dict[str, Any], ...] = ()
    verified: bool = False
    scam: bool = False
    fake: bool = False

    # --- our standing (all kinds) ---
    is_creator: bool = False
    left: bool = False
    invite_link: str | None = None
    my_admin_rights: dict[str, Any] | None = None
    default_banned_rights: dict[str, Any] | None = None

    # --- groups and channels ---
    is_forum: bool = False
    topics_layout: str | None = None
    broadcast: bool = False
    megagroup: bool = False
    gigagroup: bool = False
    participants_count: int | None = None
    admins_count: int | None = None
    kicked_count: int | None = None
    banned_count: int | None = None
    online_count: int | None = None
    slowmode_seconds: int | None = None
    slowmode_next_send_date: datetime | None = None
    linked_chat_id: int | None = None
    migrated_from_chat_id: int | None = None
    migrated_to_chat_id: int | None = None
    deactivated: bool = False
    hidden_prehistory: bool = False
    participants_hidden: bool = False
    antispam: bool = False
    can_view_participants: bool = False
    can_view_stats: bool = False
    can_delete_channel: bool = False
    can_set_username: bool = False
    join_to_send: bool = False
    join_request: bool = False
    requests_pending: int | None = None
    noforwards: bool = False
    unread_count: int | None = None
    available_reactions: Any = None
    reactions_limit: int | None = None
    call_active: bool = False

    # --- users and bots ---
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    is_bot: bool = False
    is_deleted: bool = False
    is_premium: bool = False
    is_contact: bool = False
    is_mutual_contact: bool = False
    blocked: bool = False
    common_chats_count: int | None = None
    birthday: dict[str, Any] | None = None
    personal_channel_id: int | None = None
    last_seen_status: str | None = None

    # --- escape hatch ---
    raw: dict[str, Any] | None = field(default=None)

    def to_dict(self) -> dict[str, Any]:
        """The payload body. ``raw`` appears only when it was requested."""
        payload = asdict(self)
        payload["usernames"] = list(self.usernames)
        payload["restriction_reason"] = list(self.restriction_reason)
        if self.raw is None:
            payload.pop("raw")
        return payload


class ChatInspectBackend(Protocol):
    """Telethon-facing surface needed to read one chat's metadata.

    Production wires this to
    :class:`telegram_assistant.chats.telethon_backend.TelethonChatInspectBackend`;
    tests inject a fake.
    """

    async def inspect_chat(self, *, chat_id: int, raw: bool) -> ChatInfo:
        ...


async def inspect_chat(
    *,
    backend: ChatInspectBackend,
    chat_id: int,
    raw: bool = False,
    authorizer: Authorizer | None = None,
) -> ChatInfo:
    """Read ``chat_id``'s metadata.

    A READ op: when an ``authorizer`` is supplied it must grant READ on the
    chat, checked before any Telegram call. The payload carries the
    description, the member counts and the invite link, so a denied caller must
    cost no round trip and learn nothing about the chat.
    """
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)

    return await backend.inspect_chat(chat_id=chat_id, raw=raw)


# ---------------------------------------------------------------------------
# Chat management WRITE operations (about, leave, settings)
# ---------------------------------------------------------------------------

MAX_CHAT_ABOUT_LENGTH = 255
MAX_CHAT_PHOTO_BYTES = 10 * 1024 * 1024
ALLOWED_CHAT_PHOTO_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp"}
)
_STANDARD_SLOWMODE_SECONDS = frozenset({0, 10, 30, 60, 300, 900, 3600})


def _chat_dry_run_envelope(
    *,
    command: str,
    would: str,
    resolved: dict[str, Any],
    planned_actions: list[str],
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "status": "dry_run",
        "dry_run": True,
        "command": command,
        "would": would,
        "resolved": resolved,
        "planned_actions": planned_actions,
        "warnings": list(warnings or []),
    }


async def _resolve_chat_ref(
    chat_ref: int | str,
    resolver: EntityResolver | None,
) -> int:
    if isinstance(chat_ref, bool):
        raise ValueError("chat_ref must be an integer chat_id or non-empty string")
    if isinstance(chat_ref, int):
        return chat_ref
    text = str(chat_ref).strip()
    if not text:
        raise ValueError("chat_ref must not be empty")
    if text.lstrip("-").isdigit():
        return int(text)
    if resolver is None:
        raise ValueError(
            f"cannot resolve non-numeric chat_ref {chat_ref!r} without an EntityResolver"
        )
    resolved = await resolver.resolve(text)
    return resolved.chat_id


class EditChatAboutResult(BaseModel):
    """Outcome of :func:`edit_chat_about`."""

    chat_id: int
    previous_about: str | None = None
    about: str
    changed: bool

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class LeaveChatResult(BaseModel):
    """Outcome of :func:`leave_chat`."""

    chat_id: int
    left: bool = True
    status: str = "left"

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ChatSettingsResult(BaseModel):
    """Outcome of :func:`set_chat_settings`."""

    chat_id: int
    slowmode_seconds: int | None = None
    noforwards: bool | None = None
    hidden_prehistory: bool | None = None
    participants_hidden: bool | None = None
    antispam: bool | None = None
    join_to_send: bool | None = None
    join_request: bool | None = None
    forum_enabled: bool | None = None
    view_forum_as_messages: bool | None = None
    signatures_enabled: bool | None = None
    profiles_enabled: bool | None = None
    discussion_group: str | int | None = None
    unlink_discussion_group: bool | None = None
    applied: list[str]

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


DEFAULT_BANNED_RIGHT_FIELDS: tuple[str, ...] = (
    "send_messages",
    "send_media",
    "send_stickers",
    "send_gifs",
    "send_games",
    "send_inline",
    "embed_links",
    "send_polls",
    "change_info",
    "invite_users",
    "pin_messages",
    "manage_topics",
    "send_photos",
    "send_videos",
    "send_audios",
    "send_docs",
    "send_voices",
    "send_roundvideos",
    "send_plain",
    "send_reactions",
    "edit_rank",
    "manage_linked_peers",
)


class DefaultBannedRightsResult(BaseModel):
    """Outcome of :func:`set_default_banned_rights`."""

    chat_id: int
    applied: list[str]
    allow: dict[str, bool]
    default_banned_rights: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ChatArchiveResult(BaseModel):
    """Outcome of :func:`set_chat_archived`."""

    chat_id: int
    archived: bool
    folder_id: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class AdminLogEntry(BaseModel):
    """One curated entry from a supergroup/channel admin log."""

    id: int
    date: datetime | None = None
    user_id: int | None = None
    username: str | None = None
    action_type: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class AdminLogResult(BaseModel):
    """Outcome of :func:`get_admin_log`."""

    chat_id: int
    query: str = ""
    limit: int = 50
    count: int
    events: list[AdminLogEntry]

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class TransferOwnershipResult(BaseModel):
    """Outcome of :func:`transfer_chat_ownership`."""

    chat_id: int
    user_ref: str | int
    new_owner_id: int | None = None
    new_owner_username: str | None = None
    transferred: bool = True
    status: str = "transferred"

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class FutureCreatorResult(BaseModel):
    """Outcome of :func:`get_future_creator_after_leave`."""

    chat_id: int
    has_candidate: bool
    user_id: int | None = None
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    is_bot: bool = False

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ChatPhotoResult(BaseModel):
    """Outcome of :func:`set_chat_photo` or :func:`delete_chat_photo`."""

    chat_id: int
    action: str
    filename: str | None = None
    size_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class DeleteChatResult(BaseModel):
    """Outcome of :func:`delete_chat`."""

    chat_id: int
    deleted: bool = True
    status: str = "deleted"

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class MigrateChatResult(BaseModel):
    """Outcome of :func:`migrate_chat_to_supergroup`."""

    chat_id: int
    new_chat_id: int
    migrated: bool = True
    status: str = "migrated"

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class ChatManageBackend(Protocol):
    """Telethon-facing surface for chat management WRITE/READ operations."""

    async def get_chat_about(self, *, chat_id: int) -> str | None: ...

    async def edit_chat_about(self, *, chat_id: int, about: str) -> None: ...

    async def leave_chat(self, *, chat_id: int) -> None: ...

    async def set_slowmode(self, *, chat_id: int, seconds: int) -> None: ...

    async def set_noforwards(self, *, chat_id: int, enabled: bool) -> None: ...

    async def set_hidden_prehistory(self, *, chat_id: int, enabled: bool) -> None: ...

    async def set_participants_hidden(self, *, chat_id: int, enabled: bool) -> None: ...

    async def set_antispam(self, *, chat_id: int, enabled: bool) -> None: ...

    async def set_join_to_send(self, *, chat_id: int, enabled: bool) -> None: ...

    async def set_join_request(self, *, chat_id: int, enabled: bool) -> None: ...

    async def set_forum_enabled(self, *, chat_id: int, enabled: bool) -> None: ...

    async def set_view_forum_as_messages(
        self, *, chat_id: int, enabled: bool
    ) -> None: ...

    async def set_signatures(
        self,
        *,
        chat_id: int,
        signatures_enabled: bool | None = None,
        profiles_enabled: bool | None = None,
    ) -> None: ...

    async def set_discussion_group(
        self, *, chat_id: int, group_ref: str | int | None
    ) -> None: ...

    async def migrate_to_supergroup(self, *, chat_id: int) -> int: ...

    async def set_default_banned_rights(
        self, *, chat_id: int, allowed: Mapping[str, bool]
    ) -> dict[str, Any] | None: ...

    async def set_chat_archived(self, *, chat_id: int, archived: bool) -> None: ...

    async def get_admin_log(
        self, *, chat_id: int, query: str = "", limit: int = 50
    ) -> list[AdminLogEntry]: ...

    async def transfer_ownership(
        self, *, chat_id: int, user_ref: str | int, password: str
    ) -> dict[str, Any]: ...

    async def get_future_creator_after_leave(
        self, *, chat_id: int
    ) -> dict[str, Any] | None: ...

    async def set_chat_photo(
        self, *, chat_id: int, photo_bytes: bytes, filename: str
    ) -> None: ...

    async def delete_chat_photo(self, *, chat_id: int) -> None: ...

    async def delete_chat(self, *, chat_id: int) -> None: ...


async def edit_chat_about(
    chat_ref: int | str,
    about: str,
    *,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> EditChatAboutResult | dict[str, Any]:
    """Update a chat's description/about text (WRITE-gated, no-op if unchanged)."""
    if len(about) > MAX_CHAT_ABOUT_LENGTH:
        raise ValueError(
            f"about length {len(about)} exceeds Telegram maximum of {MAX_CHAT_ABOUT_LENGTH} characters"
        )

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    current_about: str | None = None
    getter = getattr(backend, "get_chat_about", None)
    if callable(getter):
        current_about = await getter(chat_id=chat_id)
    unchanged = (current_about or "") == about

    if dry_run:
        warnings = (
            ["chat description is already equal to requested value (no-op)"]
            if unchanged
            else []
        )
        planned = (
            []
            if unchanged
            else [f"update chat {chat_id} description via EditChatAboutRequest"]
        )
        return _chat_dry_run_envelope(
            command="chats.edit_about",
            would=f"Update description for chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "previous_about": current_about,
                "about": about,
                "unchanged": unchanged,
            },
            planned_actions=planned,
            warnings=warnings,
        )

    if unchanged:
        return EditChatAboutResult(
            chat_id=chat_id,
            previous_about=current_about,
            about=about,
            changed=False,
        )

    await backend.edit_chat_about(chat_id=chat_id, about=about)
    return EditChatAboutResult(
        chat_id=chat_id,
        previous_about=current_about,
        about=about,
        changed=True,
    )


def _extract_is_creator(info: Any) -> bool | None:
    if info is None:
        return None
    if isinstance(info, Mapping):
        if "is_creator" in info:
            return bool(info["is_creator"])
        if "creator" in info:
            return bool(info["creator"])
        if "status" in info:
            return info["status"] == "creator"
        return None
    if hasattr(info, "is_creator"):
        return bool(info.is_creator)
    if hasattr(info, "creator"):
        return bool(info.creator)
    if hasattr(info, "status"):
        return info.status == "creator"
    return None


def _format_future_creator(candidate: Any) -> str | None:
    if not candidate:
        return None
    if isinstance(candidate, Mapping):
        if candidate.get("has_candidate") is False:
            return None
        uid = candidate.get("user_id")
        username = candidate.get("username")
        first = candidate.get("first_name")
        last = candidate.get("last_name")
    else:
        if getattr(candidate, "has_candidate", True) is False:
            return None
        uid = getattr(candidate, "user_id", None)
        username = getattr(candidate, "username", None)
        first = getattr(candidate, "first_name", None)
        last = getattr(candidate, "last_name", None)
    parts: list[str] = []
    if username:
        parts.append(f"@{str(username).lstrip('@')}")
    full_name = " ".join(p for p in (first, last) if p)
    if full_name:
        parts.append(full_name)
    if uid is not None:
        parts.append(f"user_id={uid}")
    return " ".join(parts) if parts else None


async def _inspect_creator_for_leave(
    backend: ChatManageBackend, *, chat_id: int
) -> tuple[bool | None, Any | None]:
    is_creator: bool | None = None
    future_creator: Any | None = None

    inspect_fn = getattr(backend, "inspect_chat", None)
    if callable(inspect_fn):
        try:
            params = inspect.signature(inspect_fn).parameters
            accepts_varkw = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            kwargs: dict[str, Any] = {"chat_id": chat_id}
            if accepts_varkw or "raw" in params:
                kwargs["raw"] = False
            info = await inspect_fn(**kwargs)
            is_creator = _extract_is_creator(info)
        except NotImplementedError:
            is_creator = None

    fc_fn = getattr(backend, "get_future_creator_after_leave", None)
    if callable(fc_fn) and is_creator is not False:
        try:
            candidate = await fc_fn(chat_id=chat_id)
        except (FloodWaitError, AccountSafetyError):
            raise
        except NotImplementedError:
            candidate = None
        except Exception:
            if is_creator is None:
                raise
            candidate = None
        if candidate:
            has_cand = (
                candidate.get("has_candidate", True)
                if isinstance(candidate, Mapping)
                else getattr(candidate, "has_candidate", True)
            )
            if has_cand:
                future_creator = candidate
                if is_creator is None:
                    is_creator = True
        elif is_creator is None:
            is_creator = False

    return is_creator, future_creator


async def leave_chat(
    chat_ref: int | str,
    *,
    force: bool = False,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> LeaveChatResult | dict[str, Any]:
    """Leave a supergroup, channel, or basic group (WRITE-gated)."""
    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    is_creator: bool | None = None
    future_creator: Any | None = None
    if dry_run or not force:
        is_creator, future_creator = await _inspect_creator_for_leave(
            backend, chat_id=chat_id
        )

    if dry_run:
        warnings = ["leaving a private chat requires a new invite link to rejoin"]
        resolved: dict[str, Any] = {"chat_id": chat_id, "force": bool(force)}
        if is_creator is not None:
            resolved["is_creator"] = bool(is_creator)
        if future_creator is not None:
            resolved["future_creator"] = future_creator
        if is_creator:
            creator_label = _format_future_creator(future_creator)
            if creator_label:
                warnings.append(f"Future creator after leave: {creator_label}.")
            warnings.append(
                "You are the creator of this chat; leaving will automatically transfer ownership. "
                "Consider running 'chats transfer-ownership' first, or pass force=True to leave."
            )
        return _chat_dry_run_envelope(
            command="chats.leave",
            would=f"Leave chat {chat_id}",
            resolved=resolved,
            planned_actions=[f"leave chat {chat_id}"],
            warnings=warnings,
        )

    if is_creator and not force:
        creator_label = _format_future_creator(future_creator)
        suffix = f" (future creator would be {creator_label})" if creator_label else ""
        raise ValueError(
            f"You are the creator of chat {chat_id}; leaving will automatically transfer ownership{suffix}. "
            "Consider running 'chats transfer-ownership' first, or pass force=True to leave."
        )

    await backend.leave_chat(chat_id=chat_id)
    return LeaveChatResult(chat_id=chat_id, left=True, status="left")


async def set_chat_settings(
    chat_ref: int | str,
    *,
    backend: ChatManageBackend,
    slowmode_seconds: int | None = None,
    noforwards: bool | None = None,
    hidden_prehistory: bool | None = None,
    participants_hidden: bool | None = None,
    antispam: bool | None = None,
    join_to_send: bool | None = None,
    join_request: bool | None = None,
    forum_enabled: bool | None = None,
    view_forum_as_messages: bool | None = None,
    signatures_enabled: bool | None = None,
    profiles_enabled: bool | None = None,
    discussion_group: str | int | None = None,
    unlink_discussion_group: bool = False,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> ChatSettingsResult | dict[str, Any]:
    """Toggle supergroup/chat settings (WRITE-gated)."""
    bool_settings: tuple[tuple[str, bool | None, str], ...] = (
        ("noforwards", noforwards, "set_noforwards"),
        ("hidden_prehistory", hidden_prehistory, "set_hidden_prehistory"),
        ("participants_hidden", participants_hidden, "set_participants_hidden"),
        ("antispam", antispam, "set_antispam"),
        ("join_to_send", join_to_send, "set_join_to_send"),
        ("join_request", join_request, "set_join_request"),
        ("forum_enabled", forum_enabled, "set_forum_enabled"),
        (
            "view_forum_as_messages",
            view_forum_as_messages,
            "set_view_forum_as_messages",
        ),
    )
    if discussion_group is not None and unlink_discussion_group:
        raise ValueError(
            "discussion_group and unlink_discussion_group are mutually exclusive"
        )
    normalized_discussion_group: str | int | None = None
    if discussion_group is not None:
        if isinstance(discussion_group, bool):
            raise ValueError(
                "discussion_group must be a supergroup chat_id or non-empty reference"
            )
        if isinstance(discussion_group, int):
            normalized_discussion_group = discussion_group
        else:
            text_group = str(discussion_group).strip()
            if not text_group:
                raise ValueError("discussion_group must not be empty")
            normalized_discussion_group = (
                int(text_group) if text_group.lstrip("-").isdigit() else text_group
            )
    if (
        slowmode_seconds is None
        and signatures_enabled is None
        and profiles_enabled is None
        and normalized_discussion_group is None
        and not unlink_discussion_group
        and all(val is None for _, val, _ in bool_settings)
    ):
        raise ValueError(
            "set_chat_settings requires at least one of slowmode_seconds, "
            "noforwards, hidden_prehistory, participants_hidden, antispam, "
            "join_to_send, join_request, forum_enabled, view_forum_as_messages, "
            "signatures_enabled, profiles_enabled, discussion_group, or "
            "unlink_discussion_group"
        )
    if slowmode_seconds is not None:
        if isinstance(slowmode_seconds, bool) or slowmode_seconds < 0:
            raise ValueError("slowmode_seconds must be a non-negative integer")

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    resolved_discussion_group_id: int | None = None
    if normalized_discussion_group is not None:
        resolved_discussion_group_id = await _resolve_chat_ref(
            normalized_discussion_group, resolver
        )
        if authorizer is not None:
            await authorizer.require(resolved_discussion_group_id, AccessLevel.WRITE)

    if dry_run:
        planned: list[str] = []
        warnings: list[str] = []
        if slowmode_seconds is not None:
            planned.append(f"set slowmode to {slowmode_seconds}s on chat {chat_id}")
            if slowmode_seconds not in _STANDARD_SLOWMODE_SECONDS:
                warnings.append(
                    f"slowmode_seconds={slowmode_seconds} is outside Telegram standard presets "
                    f"({sorted(_STANDARD_SLOWMODE_SECONDS)})"
                )
        for name, val, _ in bool_settings:
            if val is not None:
                planned.append(f"set {name}={val} on chat {chat_id}")
        if signatures_enabled is not None or profiles_enabled is not None:
            planned.append(
                f"set signatures_enabled={signatures_enabled}, "
                f"profiles_enabled={profiles_enabled} on channel {chat_id}"
            )
        if resolved_discussion_group_id is not None:
            planned.append(
                f"link discussion group {resolved_discussion_group_id!r} to channel {chat_id}"
            )
        elif unlink_discussion_group:
            planned.append(f"unlink discussion group from channel {chat_id}")
        return _chat_dry_run_envelope(
            command="chats.set_settings",
            would=f"Update settings for chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "slowmode_seconds": slowmode_seconds,
                "noforwards": noforwards,
                "hidden_prehistory": hidden_prehistory,
                "participants_hidden": participants_hidden,
                "antispam": antispam,
                "join_to_send": join_to_send,
                "join_request": join_request,
                "forum_enabled": forum_enabled,
                "view_forum_as_messages": view_forum_as_messages,
                "signatures_enabled": signatures_enabled,
                "profiles_enabled": profiles_enabled,
                "discussion_group": resolved_discussion_group_id,
                "unlink_discussion_group": unlink_discussion_group or None,
            },
            planned_actions=planned,
            warnings=warnings,
        )

    applied: list[str] = []
    if slowmode_seconds is not None:
        await backend.set_slowmode(chat_id=chat_id, seconds=slowmode_seconds)
        applied.append("slowmode_seconds")
    for name, val, method_name in bool_settings:
        if val is not None:
            method = getattr(backend, method_name, None)
            if not callable(method):
                raise NotImplementedError(
                    f"chat manage backend does not implement {method_name}"
                )
            await method(chat_id=chat_id, enabled=val)
            applied.append(name)
    if signatures_enabled is not None or profiles_enabled is not None:
        sig_method = getattr(backend, "set_signatures", None)
        if not callable(sig_method):
            raise NotImplementedError(
                "chat manage backend does not implement set_signatures"
            )
        await sig_method(
            chat_id=chat_id,
            signatures_enabled=signatures_enabled,
            profiles_enabled=profiles_enabled,
        )
        if signatures_enabled is not None:
            applied.append("signatures_enabled")
        if profiles_enabled is not None:
            applied.append("profiles_enabled")
    if resolved_discussion_group_id is not None:
        disc_method = getattr(backend, "set_discussion_group", None)
        if not callable(disc_method):
            raise NotImplementedError(
                "chat manage backend does not implement set_discussion_group"
            )
        await disc_method(chat_id=chat_id, group_ref=resolved_discussion_group_id)
        applied.append("discussion_group")
    elif unlink_discussion_group:
        disc_method = getattr(backend, "set_discussion_group", None)
        if not callable(disc_method):
            raise NotImplementedError(
                "chat manage backend does not implement set_discussion_group"
            )
        await disc_method(chat_id=chat_id, group_ref=None)
        applied.append("unlink_discussion_group")

    return ChatSettingsResult(
        chat_id=chat_id,
        slowmode_seconds=slowmode_seconds,
        noforwards=noforwards,
        hidden_prehistory=hidden_prehistory,
        participants_hidden=participants_hidden,
        antispam=antispam,
        join_to_send=join_to_send,
        join_request=join_request,
        forum_enabled=forum_enabled,
        view_forum_as_messages=view_forum_as_messages,
        signatures_enabled=signatures_enabled,
        profiles_enabled=profiles_enabled,
        discussion_group=resolved_discussion_group_id,
        unlink_discussion_group=True if unlink_discussion_group else None,
        applied=applied,
    )


async def set_default_banned_rights(
    chat_ref: int | str,
    *,
    backend: ChatManageBackend,
    allow_send_messages: bool | None = None,
    allow_send_media: bool | None = None,
    allow_send_stickers: bool | None = None,
    allow_send_gifs: bool | None = None,
    allow_send_games: bool | None = None,
    allow_send_inline: bool | None = None,
    allow_embed_links: bool | None = None,
    allow_send_polls: bool | None = None,
    allow_change_info: bool | None = None,
    allow_invite_users: bool | None = None,
    allow_pin_messages: bool | None = None,
    allow_manage_topics: bool | None = None,
    allow_send_photos: bool | None = None,
    allow_send_videos: bool | None = None,
    allow_send_audios: bool | None = None,
    allow_send_docs: bool | None = None,
    allow_send_voices: bool | None = None,
    allow_send_roundvideos: bool | None = None,
    allow_send_plain: bool | None = None,
    allow_send_reactions: bool | None = None,
    allow_edit_rank: bool | None = None,
    allow_manage_linked_peers: bool | None = None,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> DefaultBannedRightsResult | dict[str, Any]:
    """Update default member permissions (``default_banned_rights``) on a chat (WRITE-gated)."""
    raw_flags: tuple[tuple[str, bool | None], ...] = (
        ("send_messages", allow_send_messages),
        ("send_media", allow_send_media),
        ("send_stickers", allow_send_stickers),
        ("send_gifs", allow_send_gifs),
        ("send_games", allow_send_games),
        ("send_inline", allow_send_inline),
        ("embed_links", allow_embed_links),
        ("send_polls", allow_send_polls),
        ("change_info", allow_change_info),
        ("invite_users", allow_invite_users),
        ("pin_messages", allow_pin_messages),
        ("manage_topics", allow_manage_topics),
        ("send_photos", allow_send_photos),
        ("send_videos", allow_send_videos),
        ("send_audios", allow_send_audios),
        ("send_docs", allow_send_docs),
        ("send_voices", allow_send_voices),
        ("send_roundvideos", allow_send_roundvideos),
        ("send_plain", allow_send_plain),
        ("send_reactions", allow_send_reactions),
        ("edit_rank", allow_edit_rank),
        ("manage_linked_peers", allow_manage_linked_peers),
    )
    allowed: dict[str, bool] = {}
    for field_name, val in raw_flags:
        if val is not None:
            if not isinstance(val, bool):
                raise ValueError(f"allow_{field_name} must be a boolean")
            allowed[field_name] = val

    if not allowed:
        raise ValueError(
            "set_default_banned_rights requires at least one allow_* flag"
        )

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        return _chat_dry_run_envelope(
            command="chats.set_default_banned_rights",
            would=f"Update default member permissions for chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "allow": dict(allowed),
            },
            planned_actions=[
                f"set default right {k} allow={v} (banned={not v}) on chat {chat_id}"
                for k, v in allowed.items()
            ],
        )

    resulting = await backend.set_default_banned_rights(
        chat_id=chat_id, allowed=dict(allowed)
    )
    return DefaultBannedRightsResult(
        chat_id=chat_id,
        applied=list(allowed.keys()),
        allow=dict(allowed),
        default_banned_rights=resulting,
    )


async def set_chat_archived(
    chat_ref: int | str,
    *,
    backend: ChatManageBackend,
    archived: bool,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> ChatArchiveResult | dict[str, Any]:
    """Archive (folder_id=1) or unarchive (folder_id=0) a chat (WRITE-gated)."""
    if not isinstance(archived, bool):
        raise ValueError("archived must be a boolean")

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    folder_id = 1 if archived else 0
    if dry_run:
        action = "Archive" if archived else "Unarchive"
        return _chat_dry_run_envelope(
            command="chats.set_archived",
            would=f"{action} chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "archived": archived,
                "folder_id": folder_id,
            },
            planned_actions=[
                f"move chat {chat_id} to folder_id={folder_id} "
                f"({'archive' if archived else 'main'})"
            ],
        )

    await backend.set_chat_archived(chat_id=chat_id, archived=archived)
    return ChatArchiveResult(
        chat_id=chat_id,
        archived=archived,
        folder_id=folder_id,
        status="archived" if archived else "unarchived",
    )


async def get_admin_log(
    chat_ref: int | str,
    *,
    backend: ChatManageBackend,
    query: str = "",
    limit: int = 50,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> AdminLogResult:
    """Read curated admin log events for a supergroup or channel (READ-gated)."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 100):
        raise ValueError("limit must be an integer between 1 and 100")

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)

    events = list(
        await backend.get_admin_log(chat_id=chat_id, query=query, limit=limit)
    )
    return AdminLogResult(
        chat_id=chat_id,
        query=query,
        limit=limit,
        count=len(events),
        events=events,
    )


def _validate_photo_filename(filename: str) -> str:
    clean_name = Path(filename).name.strip()
    if not clean_name:
        raise ValueError("photo filename must not be empty")
    ext = Path(clean_name).suffix.lower()
    if ext not in ALLOWED_CHAT_PHOTO_EXTENSIONS:
        raise ValueError(
            f"photo must be an image with one of extensions "
            f"{sorted(ALLOWED_CHAT_PHOTO_EXTENSIONS)}, got {ext or '(none)'}"
        )
    return clean_name


def decode_chat_photo_base64(
    photo_base64: str, *, filename: str = "chat_photo.jpg"
) -> tuple[bytes, str]:
    """Decode and validate a base64-encoded chat photo payload for remote surfaces."""
    if not isinstance(photo_base64, str) or not photo_base64.strip():
        raise ValueError("photo_base64 must be a non-empty base64 string")
    clean_name = _validate_photo_filename(filename)
    try:
        raw = base64.b64decode(photo_base64.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("photo_base64 is not valid base64") from exc
    if not raw:
        raise ValueError("decoded photo payload must not be empty")
    if len(raw) > MAX_CHAT_PHOTO_BYTES:
        raise ValueError(
            f"photo size {len(raw)} bytes exceeds maximum of {MAX_CHAT_PHOTO_BYTES} bytes"
        )
    return raw, clean_name


def _validate_user_ref(user_ref: str | int) -> str | int:
    if isinstance(user_ref, bool):
        raise ValueError("user_ref must be a username, phone, or numeric user id")
    if isinstance(user_ref, int):
        if user_ref <= 0:
            raise ValueError("numeric user_ref must be a positive integer")
        return user_ref
    text = str(user_ref).strip()
    if not text:
        raise ValueError("user_ref must not be empty")
    if text.lstrip("-").isdigit():
        uid = int(text)
        if uid <= 0:
            raise ValueError("numeric user_ref must be a positive integer")
        return uid
    return text


async def transfer_chat_ownership(
    chat_ref: int | str,
    user_ref: str | int,
    *,
    password: str | None = None,
    force: bool = False,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> TransferOwnershipResult | dict[str, Any]:
    """Transfer supergroup/group ownership via EditChatCreatorRequest (DELETE-gated).

    Never logs or returns ``password``. Real execution requires both ``force=True``
    and a non-empty Telegram 2FA cloud password.
    """
    validated_user = _validate_user_ref(user_ref)
    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.DELETE)

    has_password = bool(password and password.strip())

    if dry_run:
        warnings = [
            "ownership transfer is permanent and irreversible",
            "requires Telegram 2FA enabled on the current owner account for at least 7 days",
        ]
        if not force:
            warnings.append("force=True is required to execute ownership transfer")
        if not has_password:
            warnings.append("a Telegram 2FA password is required for live execution")
        return _chat_dry_run_envelope(
            command="chats.transfer_ownership",
            would=f"Transfer ownership of chat {chat_id} to {validated_user}",
            resolved={
                "chat_id": chat_id,
                "user_ref": validated_user,
                "force": bool(force),
                "password_provided": has_password,
            },
            planned_actions=[
                f"verify 2FA SRP password and transfer ownership of chat {chat_id} to {validated_user}"
            ],
            warnings=warnings,
        )

    if not force:
        raise ValueError(
            "transfer_chat_ownership is irreversible and requires force=True"
        )
    if not has_password:
        raise ValueError(
            "transfer_chat_ownership requires the account Telegram 2FA password"
        )

    method = getattr(backend, "transfer_ownership", None)
    if not callable(method):
        raise NotImplementedError(
            "chat manage backend does not implement transfer_ownership"
        )
    info = await method(
        chat_id=chat_id,
        user_ref=validated_user,
        password=password or "",
    )
    info_dict = info if isinstance(info, Mapping) else {}
    return TransferOwnershipResult(
        chat_id=chat_id,
        user_ref=validated_user,
        new_owner_id=info_dict.get("user_id"),
        new_owner_username=info_dict.get("username"),
        transferred=True,
        status="transferred",
    )


async def get_future_creator_after_leave(
    chat_ref: int | str,
    *,
    backend: ChatManageBackend,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> FutureCreatorResult:
    """Query which member Telegram would promote to owner if the creator leaves (READ-gated)."""
    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)

    method = getattr(backend, "get_future_creator_after_leave", None)
    if not callable(method):
        raise NotImplementedError(
            "chat manage backend does not implement get_future_creator_after_leave"
        )
    candidate = await method(chat_id=chat_id)
    if not candidate:
        return FutureCreatorResult(chat_id=chat_id, has_candidate=False)
    return FutureCreatorResult(
        chat_id=chat_id,
        has_candidate=True,
        user_id=candidate.get("user_id"),
        username=candidate.get("username"),
        first_name=candidate.get("first_name"),
        last_name=candidate.get("last_name"),
        is_bot=bool(candidate.get("is_bot", False)),
    )


async def set_chat_photo(
    chat_ref: int | str,
    *,
    photo_path: str | Path | None = None,
    photo_bytes: bytes | None = None,
    filename: str | None = None,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> ChatPhotoResult | dict[str, Any]:
    """Set or replace a supergroup/group avatar photo (WRITE-gated)."""
    if (photo_path is None) == (photo_bytes is None):
        raise ValueError("provide exactly one of photo_path or photo_bytes")

    if photo_path is not None:
        path = Path(photo_path)
        if not path.exists() or not path.is_file():
            raise ValueError(f"photo file does not exist: {path}")
        clean_name = _validate_photo_filename(filename or path.name)
        raw = path.read_bytes()
    else:
        assert photo_bytes is not None
        raw = bytes(photo_bytes)
        clean_name = _validate_photo_filename(filename or "chat_photo.jpg")

    if not raw:
        raise ValueError("photo file must not be empty")
    if len(raw) > MAX_CHAT_PHOTO_BYTES:
        raise ValueError(
            f"photo size {len(raw)} bytes exceeds maximum of {MAX_CHAT_PHOTO_BYTES} bytes"
        )

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        return _chat_dry_run_envelope(
            command="chats.set_photo",
            would=f"Set avatar photo for chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "filename": clean_name,
                "size_bytes": len(raw),
            },
            planned_actions=[
                f"upload {clean_name} ({len(raw)} bytes) and set as photo of chat {chat_id}"
            ],
        )

    method = getattr(backend, "set_chat_photo", None)
    if not callable(method):
        raise NotImplementedError("chat manage backend does not implement set_chat_photo")
    await method(chat_id=chat_id, photo_bytes=raw, filename=clean_name)
    return ChatPhotoResult(
        chat_id=chat_id,
        action="set",
        filename=clean_name,
        size_bytes=len(raw),
    )


async def delete_chat_photo(
    chat_ref: int | str,
    *,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> ChatPhotoResult | dict[str, Any]:
    """Remove a supergroup/group avatar photo via InputChatPhotoEmpty (WRITE-gated)."""
    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        return _chat_dry_run_envelope(
            command="chats.delete_photo",
            would=f"Delete avatar photo of chat {chat_id}",
            resolved={"chat_id": chat_id},
            planned_actions=[f"remove avatar photo on chat {chat_id}"],
        )

    method = getattr(backend, "delete_chat_photo", None)
    if not callable(method):
        raise NotImplementedError(
            "chat manage backend does not implement delete_chat_photo"
        )
    await method(chat_id=chat_id)
    return ChatPhotoResult(chat_id=chat_id, action="deleted")


async def delete_chat(
    chat_ref: int | str,
    *,
    force: bool = False,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> DeleteChatResult | dict[str, Any]:
    """Permanently delete a supergroup/channel or basic group for all members (DELETE-gated)."""
    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.DELETE)

    if dry_run:
        warnings = [
            "deleting a chat permanently destroys the group and its entire message history for ALL participants"
        ]
        if not force:
            warnings.append("force=True is required to execute chat deletion")
        return _chat_dry_run_envelope(
            command="chats.delete",
            would=f"Permanently delete chat {chat_id}",
            resolved={"chat_id": chat_id, "force": bool(force)},
            planned_actions=[f"permanently delete chat {chat_id} for all members"],
            warnings=warnings,
        )

    if not force:
        raise ValueError(
            "delete_chat permanently destroys the chat for all members and requires force=True"
        )

    method = getattr(backend, "delete_chat", None)
    if not callable(method):
        raise NotImplementedError("chat manage backend does not implement delete_chat")
    await method(chat_id=chat_id)
    return DeleteChatResult(chat_id=chat_id, deleted=True, status="deleted")


async def migrate_chat_to_supergroup(
    chat_ref: int | str,
    *,
    force: bool = False,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> MigrateChatResult | dict[str, Any]:
    """Irreversibly upgrade a legacy basic group to a supergroup (WRITE-gated)."""
    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        warnings = [
            "migrating a basic group to a supergroup is irreversible, changes chat_id "
            "to a new -100<channel_id> supergroup ID, and requires force=True"
        ]
        return _chat_dry_run_envelope(
            command="chats.migrate_to_supergroup",
            would=f"Migrate basic group {chat_id} to a supergroup",
            resolved={"chat_id": chat_id, "force": bool(force)},
            planned_actions=[
                f"migrate basic group {chat_id} to a supergroup via MigrateChatRequest"
            ],
            warnings=warnings,
        )

    if not force:
        raise ValueError(
            "migrate_chat_to_supergroup is irreversible and changes chat_id; pass force=True to proceed"
        )

    method = getattr(backend, "migrate_to_supergroup", None)
    if not callable(method):
        raise NotImplementedError(
            "chat manage backend does not implement migrate_to_supergroup"
        )
    new_chat_id = int(await method(chat_id=chat_id))
    return MigrateChatResult(
        chat_id=chat_id,
        new_chat_id=new_chat_id,
        migrated=True,
        status="migrated",
    )


__all__ = [
    "ALLOWED_CHAT_PHOTO_EXTENSIONS",
    "CHAT_KINDS",
    "DEFAULT_BANNED_RIGHT_FIELDS",
    "MAX_CHAT_ABOUT_LENGTH",
    "MAX_CHAT_PHOTO_BYTES",
    "AdminLogEntry",
    "AdminLogResult",
    "ChatArchiveResult",
    "ChatInfo",
    "ChatInspectBackend",
    "ChatManageBackend",
    "ChatPhotoResult",
    "ChatSettingsResult",
    "DefaultBannedRightsResult",
    "DeleteChatResult",
    "EditChatAboutResult",
    "FutureCreatorResult",
    "LeaveChatResult",
    "MigrateChatResult",
    "TransferOwnershipResult",
    "decode_chat_photo_base64",
    "delete_chat",
    "delete_chat_photo",
    "edit_chat_about",
    "get_admin_log",
    "get_future_creator_after_leave",
    "inspect_chat",
    "leave_chat",
    "migrate_chat_to_supergroup",
    "set_chat_archived",
    "set_chat_photo",
    "set_chat_settings",
    "set_default_banned_rights",
    "transfer_chat_ownership",
]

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

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Protocol

from pydantic import BaseModel

from telegram_assistant.access.service import AccessLevel, Authorizer
from telegram_assistant.entities.service import EntityResolver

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

    async def set_default_banned_rights(
        self, *, chat_id: int, allowed: Mapping[str, bool]
    ) -> dict[str, Any] | None: ...

    async def set_chat_archived(self, *, chat_id: int, archived: bool) -> None: ...

    async def get_admin_log(
        self, *, chat_id: int, query: str = "", limit: int = 50
    ) -> list[AdminLogEntry]: ...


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


async def leave_chat(
    chat_ref: int | str,
    *,
    backend: ChatManageBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> LeaveChatResult | dict[str, Any]:
    """Leave a supergroup, channel, or basic group (WRITE-gated)."""
    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        return _chat_dry_run_envelope(
            command="chats.leave",
            would=f"Leave chat {chat_id}",
            resolved={"chat_id": chat_id},
            planned_actions=[f"leave chat {chat_id}"],
            warnings=["leaving a private chat requires a new invite link to rejoin"],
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
    )
    if slowmode_seconds is None and all(val is None for _, val, _ in bool_settings):
        raise ValueError(
            "set_chat_settings requires at least one of slowmode_seconds, "
            "noforwards, hidden_prehistory, participants_hidden, antispam, "
            "join_to_send, join_request, or forum_enabled"
        )
    if slowmode_seconds is not None:
        if isinstance(slowmode_seconds, bool) or slowmode_seconds < 0:
            raise ValueError("slowmode_seconds must be a non-negative integer")

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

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


__all__ = [
    "CHAT_KINDS",
    "DEFAULT_BANNED_RIGHT_FIELDS",
    "MAX_CHAT_ABOUT_LENGTH",
    "AdminLogEntry",
    "AdminLogResult",
    "ChatArchiveResult",
    "ChatInfo",
    "ChatInspectBackend",
    "ChatManageBackend",
    "ChatSettingsResult",
    "DefaultBannedRightsResult",
    "EditChatAboutResult",
    "LeaveChatResult",
    "edit_chat_about",
    "get_admin_log",
    "inspect_chat",
    "leave_chat",
    "set_chat_archived",
    "set_chat_settings",
    "set_default_banned_rights",
]

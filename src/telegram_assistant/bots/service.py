"""Bot onboarding and command-binding domain shared by HTTP, CLI, and MCP.

Follows the codebase's pure-service + Protocol-backend architecture:

* :class:`BotBackend` isolates Telethon RPC calls so domain orchestration and
  tests stay completely offline.
* :func:`add_bot_to_chat` validates bot references (rejecting phone numbers),
  enforces :class:`Authorizer` ``WRITE``, verifies ``is_bot == True`` via
  :meth:`BotBackend.resolve_bot_info` even when ``telegram.invite_only`` is
  enabled, supports optional ``start_param`` (``messages.StartBotRequest``) vs
  plain ``channels.InviteToChannelRequest``, and optionally promotes the bot
  with granular ``ChatAdminRights``.
* :func:`bind_bot_command` sends a bot command in a chat or topic, polls for
  the bot's reply, detects common error/denial responses via
  :func:`detect_bot_reply_error`, and performs optional delayed cleanup.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from telegram_assistant.access.service import AccessLevel, Authorizer
from telegram_assistant.config.models import TelegramConfig
from telegram_assistant.entities.service import EntityResolver
from telegram_assistant.members.service import (
    MemberAlreadyPresentError,
    _call_promote_admin,
    _record_safety_incident,
    looks_like_phone,
    normalize_user_ref,
    protected_user_set,
)
from telegram_assistant.messages.pacing import Pacer, SleepFn, sleep_step
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    FloodWaitError,
    InviteOnlyViolationError,
    raise_if_quarantined,
)
from telegram_assistant.topics.service import (
    TopicBackend,
    resolve_topic_id_by_name,
)

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 1.0

_PHONE_LIKE_RE = re.compile(r"^\+[\d\s().-]+$")
_NON_PLUS_PHONE_RE = re.compile(r"^(?=.*[\s().-])[\d\s().-]+$")
_TME_PHONE_URL_RE = re.compile(r"t(?:elegram)?\.me/\+\d", re.IGNORECASE)
_COMMAND_BOT_MENTION_RE = re.compile(r"^/[A-Za-z0-9_]+@([A-Za-z][A-Za-z0-9_]{2,31})\b")

_BOT_REPLY_ERROR_MARKERS: tuple[str, ...] = (
    "только сотрудникам",
    "не найден",
    "not found",
    "ошибка",
    "error",
    "denied",
    "доступн",
    "forbidden",
    "failed",
    "запрещ",
    "не привязан",
    "not linked",
    "unauthorized",
)


class BotError(RuntimeError):
    """Base class for bot-domain failures surfaced to callers."""


@dataclass(frozen=True)
class BotInfo:
    """Resolved Telegram identity metadata for a bot target."""

    user_id: int
    username: str | None = None
    first_name: str | None = None
    is_bot: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "first_name": self.first_name,
            "is_bot": self.is_bot,
        }


@dataclass(frozen=True)
class BotAddResult:
    """Outcome of :func:`add_bot_to_chat`."""

    chat_id: int
    bot: str
    bot_user_id: int | None = None
    added: bool = True
    already_present: bool = False
    promoted: bool = False
    as_admin: bool = False
    start_param: str | None = None
    rank: str | None = None
    rights: dict[str, bool] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "bot": self.bot,
            "bot_user_id": self.bot_user_id,
            "added": self.added,
            "already_present": self.already_present,
            "promoted": self.promoted,
            "as_admin": self.as_admin,
            "start_param": self.start_param,
            "rank": self.rank,
            "rights": dict(self.rights),
        }


@dataclass(frozen=True)
class BotBindResult:
    """Outcome of :func:`bind_bot_command`."""

    chat_id: int
    topic_id: int | None
    bot: str | None
    command: str
    command_message_id: int | None = None
    reply_received: bool = False
    reply_message_id: int | None = None
    reply_text: str | None = None
    looks_like_error: bool = False
    error_reason: str | None = None
    cleaned_up: bool = False
    skipped: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "topic_id": self.topic_id,
            "bot": self.bot,
            "command": self.command,
            "command_message_id": self.command_message_id,
            "reply_received": self.reply_received,
            "reply_message_id": self.reply_message_id,
            "reply_text": self.reply_text,
            "looks_like_error": self.looks_like_error,
            "error_reason": self.error_reason,
            "cleaned_up": self.cleaned_up,
            "skipped": list(self.skipped),
        }


class BotBackend(Protocol):
    """Telethon-facing operations required by the bots domain."""

    async def resolve_bot_info(self, bot_ref: str | int) -> BotInfo: ...

    async def add_bot(
        self,
        *,
        chat_id: int,
        bot_ref: str | int,
        start_param: str | None = None,
    ) -> None: ...

    async def promote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        add_admins: bool = False,
        rank: str = "bot",
        change_info: bool = False,
        post_messages: bool = False,
        edit_messages: bool = False,
        delete_messages: bool = False,
        ban_users: bool = True,
        invite_users: bool = True,
        pin_messages: bool = True,
        manage_topics: bool = True,
        manage_call: bool = False,
        anonymous: bool = False,
        other: bool = False,
        post_stories: bool = False,
        edit_stories: bool = False,
        delete_stories: bool = False,
        manage_direct_messages: bool = False,
        manage_ranks: bool = False,
        manage_linked_peers: bool = False,
        manage_welcome_messages: bool = False,
    ) -> None: ...

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        topic_id: int | None = None,
    ) -> int: ...

    async def get_recent_messages(
        self,
        *,
        chat_id: int,
        limit: int = 20,
        topic_id: int | None = None,
    ) -> list[dict[str, Any]]: ...

    async def delete_messages(
        self,
        *,
        chat_id: int,
        message_ids: Sequence[int],
    ) -> None: ...


def _dry_run_envelope(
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


def normalize_bot_ref(bot_ref: str | int) -> str:
    """Validate and normalize a bot reference to ``@username`` or positive numeric id.

    Phone numbers and phone-like strings (``+7999...``, ``8 (999)...``,
    ``t.me/+...``) are explicitly rejected.
    """
    if isinstance(bot_ref, bool) or bot_ref is None:
        raise ValueError("bot_ref must be a @username or positive integer user id")
    if isinstance(bot_ref, int):
        if bot_ref <= 0:
            raise ValueError("bot_ref numeric user id must be positive")
        return str(bot_ref)

    raw = str(bot_ref).strip()
    if not raw:
        raise ValueError("bot_ref must not be empty")
    if (
        raw.startswith("+")
        or _PHONE_LIKE_RE.match(raw)
        or _NON_PLUS_PHONE_RE.match(raw)
        or _TME_PHONE_URL_RE.search(raw)
        or looks_like_phone(raw)
    ):
        raise ValueError(
            "phone numbers are not allowed for bot_ref; "
            "use @username or positive numeric user id"
        )

    normalized = normalize_user_ref(raw)
    if normalized.kind == "phone":
        raise ValueError(
            "phone numbers are not allowed for bot_ref; "
            "use @username or positive numeric user id"
        )
    if normalized.kind == "user_id":
        uid = int(normalized.value)
        if uid <= 0:
            raise ValueError("bot_ref numeric user id must be positive")
        return normalized.value

    bare = normalized.value.lstrip("@")
    if not bare or any(ch.isspace() or ch in {"/", "+"} for ch in bare):
        raise ValueError(f"invalid bot_ref {bot_ref!r}")
    return normalized.value


def detect_bot_reply_error(text: str | None) -> str | None:
    """Inspect bot reply text for common error or rejection markers.

    Returns a short diagnostic reason when an error/denial marker is matched,
    or ``None`` when the reply looks normal.
    """
    if not text:
        return None
    lowered = str(text).strip().lower()
    if not lowered:
        return None
    for marker in _BOT_REPLY_ERROR_MARKERS:
        if marker in lowered:
            return f"bot reply indicates error ({marker})"
    return None


def _allowed_reserves(
    *,
    config: TelegramConfig | None,
    plugins: PluginRegistry | None,
) -> set[str]:
    allowed: set[str] = set()
    if config is not None:
        allowed |= protected_user_set(config=config, plugins=plugins)
    elif plugins is not None:
        for entry in plugins.protected_accounts():
            try:
                allowed.add(normalize_user_ref(entry).value)
            except ValueError:
                continue
    return allowed


def _resolve_default_bot_ref(
    *,
    bot_ref: str | int | None,
    command_text: str,
    config: Any | None,
    plugins: PluginRegistry | None,
) -> str | None:
    if bot_ref is not None and str(bot_ref).strip():
        return normalize_bot_ref(bot_ref)

    if config is not None:
        plugins_cfg = getattr(config, "plugins", None)
        planfix_cfg = getattr(plugins_cfg, "planfix", None) if plugins_cfg is not None else None
        if planfix_cfg is None:
            planfix_cfg = getattr(config, "planfix", None)
        if planfix_cfg is None and hasattr(config, "bot_username"):
            planfix_cfg = config
        if planfix_cfg is not None:
            username = getattr(planfix_cfg, "bot_username", None)
            if username and str(username).strip():
                return normalize_bot_ref(str(username))

    match = _COMMAND_BOT_MENTION_RE.match(command_text.strip())
    if match:
        return normalize_bot_ref(f"@{match.group(1)}")

    if plugins is not None:
        for plugin in plugins.active:
            cfg = getattr(plugin, "_config", None)
            username = getattr(cfg, "bot_username", None) if cfg is not None else None
            if username and str(username).strip():
                return normalize_bot_ref(str(username))

    return None


async def add_bot_to_chat(
    chat_ref: int | str,
    bot_ref: str | int,
    *,
    backend: BotBackend,
    start_param: str | None = None,
    as_admin: bool = False,
    change_info: bool = False,
    post_messages: bool = False,
    edit_messages: bool = False,
    delete_messages: bool = False,
    ban_users: bool = True,
    invite_users: bool = True,
    pin_messages: bool = True,
    manage_topics: bool = True,
    manage_call: bool = False,
    add_admins: bool = False,
    anonymous: bool = False,
    other: bool = False,
    post_stories: bool = False,
    edit_stories: bool = False,
    delete_stories: bool = False,
    manage_direct_messages: bool = False,
    manage_ranks: bool = False,
    manage_linked_peers: bool = False,
    manage_welcome_messages: bool = False,
    rank: str = "bot",
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
    config: TelegramConfig | None = None,
    plugins: PluginRegistry | None = None,
    invite_only: bool | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> BotAddResult | dict[str, Any]:
    """Add a Telegram bot to a chat, verifying ``is_bot`` and optionally promoting."""
    if not dry_run:
        raise_if_quarantined(rate_gate, account_id)
    normalized_bot = normalize_bot_ref(bot_ref)
    cleaned_start = start_param.strip() if isinstance(start_param, str) else None
    if cleaned_start == "":
        cleaned_start = None

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    effective_invite_only = (
        bool(invite_only)
        if invite_only is not None
        else bool(getattr(config, "invite_only", False))
    )
    allowed_reserves = _allowed_reserves(config=config, plugins=plugins)

    rights = {
        "change_info": bool(change_info),
        "post_messages": bool(post_messages),
        "edit_messages": bool(edit_messages),
        "delete_messages": bool(delete_messages),
        "ban_users": bool(ban_users),
        "invite_users": bool(invite_users),
        "pin_messages": bool(pin_messages),
        "manage_topics": bool(manage_topics),
        "manage_call": bool(manage_call),
        "add_admins": bool(add_admins),
        "anonymous": bool(anonymous),
        "other": bool(other),
        "post_stories": bool(post_stories),
        "edit_stories": bool(edit_stories),
        "delete_stories": bool(delete_stories),
        "manage_direct_messages": bool(manage_direct_messages),
        "manage_ranks": bool(manage_ranks),
        "manage_linked_peers": bool(manage_linked_peers),
        "manage_welcome_messages": bool(manage_welcome_messages),
    }

    if dry_run:
        planned = [
            f"verify {normalized_bot} is a bot via resolve_bot_info",
            (
                f"start bot {normalized_bot} in chat {chat_id} via StartBotRequest"
                if cleaned_start is not None
                else f"invite bot {normalized_bot} to chat {chat_id} via InviteToChannelRequest"
            ),
        ]
        if as_admin:
            planned.append(
                f"promote {normalized_bot} to admin in chat {chat_id} with rank={rank!r}"
            )
        warnings: list[str] = []
        if effective_invite_only and normalized_bot not in allowed_reserves:
            warnings.append(
                "invite_only mode is active: live execution requires resolve_bot_info().is_bot == True"
            )
        return _dry_run_envelope(
            command="bots.add",
            would=f"Add bot {normalized_bot} to chat {chat_id}",
            resolved={
                "chat_id": chat_id,
                "bot": normalized_bot,
                "start_param": cleaned_start,
                "as_admin": as_admin,
                "rank": rank if as_admin else None,
                "rights": rights if as_admin else {},
                "invite_only": effective_invite_only,
            },
            planned_actions=planned,
            warnings=warnings,
        )

    async def _run_paced(op: Any) -> Any:
        if pacer is not None:
            return await pacer.run(f"bots:{account_id or 'default'}", op)
        return await op()

    try:
        bot_info = await backend.resolve_bot_info(normalized_bot)
        if not bot_info.is_bot:
            if effective_invite_only:
                if normalized_bot not in allowed_reserves:
                    raise InviteOnlyViolationError(
                        "invite_only mode is enabled: refusing to add non-bot "
                        f"account {normalized_bot} outside configured reserves"
                    )
            else:
                raise ValueError(
                    f"target account {normalized_bot} is not a bot (is_bot=False)"
                )

        added = True
        already_present = False
        try:
            await _run_paced(
                lambda: backend.add_bot(
                    chat_id=chat_id,
                    bot_ref=normalized_bot,
                    start_param=cleaned_start,
                )
            )
        except MemberAlreadyPresentError:
            added = False
            already_present = True

        promoted = False
        if as_admin:
            await _run_paced(
                lambda: _call_promote_admin(
                    backend,
                    chat_id=chat_id,
                    user=normalized_bot,
                    rank=rank,
                    **rights,
                )
            )
            promoted = True
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="add_bot_to_chat",
        )
        raise

    return BotAddResult(
        chat_id=chat_id,
        bot=normalized_bot,
        bot_user_id=bot_info.user_id,
        added=added,
        already_present=already_present,
        promoted=promoted,
        as_admin=bool(as_admin),
        start_param=cleaned_start,
        rank=rank if as_admin else None,
        rights=rights if as_admin else {},
    )


def _match_bot_reply(
    messages: Sequence[dict[str, Any]],
    *,
    command_message_id: int,
    bot_handle: str | None,
    bot_user_id: int | None = None,
) -> dict[str, Any] | None:
    def _is_target_bot(msg: dict[str, Any]) -> bool:
        if bot_handle is None and bot_user_id is None:
            return True
        if bot_user_id is not None:
            raw_sid = msg.get("sender_id")
            if raw_sid is not None and not isinstance(raw_sid, bool):
                try:
                    return int(raw_sid) == bot_user_id
                except (TypeError, ValueError):
                    return False
            return False
        sender = str(msg.get("sender_username") or "").lstrip("@").lower()
        return sender == bot_handle

    direct = next(
        (
            m
            for m in messages
            if _is_target_bot(m)
            and m.get("reply_to_msg_id") == command_message_id
            and int(m.get("id") or 0) != command_message_id
        ),
        None,
    )
    if direct is not None:
        return direct

    if bot_handle is None and bot_user_id is None:
        return None

    after = [
        m
        for m in messages
        if _is_target_bot(m) and int(m.get("id") or 0) > command_message_id
    ]
    if not after:
        return None
    return min(after, key=lambda m: int(m.get("id") or 0))


async def _send_command_message(
    backend: BotBackend,
    *,
    chat_id: int,
    text: str,
    topic_id: int | None,
) -> int:
    params = inspect.signature(backend.send_message).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if topic_id is not None and (accepts_varkw or "topic_id" in params):
        kwargs["topic_id"] = topic_id
    return int(await backend.send_message(**kwargs))


async def _fetch_recent_messages(
    backend: BotBackend,
    *,
    chat_id: int,
    limit: int,
    topic_id: int | None,
) -> list[dict[str, Any]]:
    params = inspect.signature(backend.get_recent_messages).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {"chat_id": chat_id, "limit": limit}
    if topic_id is not None and (accepts_varkw or "topic_id" in params):
        kwargs["topic_id"] = topic_id
    return list(await backend.get_recent_messages(**kwargs))


async def bind_bot_command(
    chat_ref: int | str,
    command_text: str,
    *,
    backend: BotBackend,
    topic_id: int | None = None,
    topic_name: str | None = None,
    bot_ref: str | int | None = None,
    wait_seconds: float = 5.0,
    cleanup: bool = False,
    cleanup_delay_seconds: float = 0.0,
    cleanup_jitter_ratio: float = 0.0,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
    topic_backend: TopicBackend | None = None,
    config: Any | None = None,
    plugins: PluginRegistry | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    sleep: SleepFn | None = None,
) -> BotBindResult | dict[str, Any]:
    """Send a bot command in a chat/topic, inspect the reply, and optionally clean up."""
    if not dry_run:
        raise_if_quarantined(rate_gate, account_id)
    if not isinstance(command_text, str) or not command_text.strip():
        raise ValueError("command_text must not be empty")
    cmd = command_text.strip()

    if wait_seconds < 0:
        raise ValueError("wait_seconds must be non-negative")
    if cleanup_delay_seconds < 0:
        raise ValueError("cleanup_delay_seconds must be non-negative")
    if not (0.0 <= cleanup_jitter_ratio < 1.0):
        raise ValueError("cleanup_jitter_ratio must be in [0.0, 1.0)")

    if topic_id is not None and topic_name is not None:
        raise ValueError("specify either topic_id or topic_name, not both")
    if topic_id is not None and (isinstance(topic_id, bool) or topic_id <= 0):
        raise ValueError("topic_id must be a positive integer")
    if topic_name is not None and not str(topic_name).strip():
        raise ValueError("topic_name must not be empty")

    normalized_bot = _resolve_default_bot_ref(
        bot_ref=bot_ref,
        command_text=cmd,
        config=config,
        plugins=plugins,
    )
    bot_handle = (
        normalized_bot.lstrip("@").lower()
        if normalized_bot is not None and normalized_bot.startswith("@")
        else None
    )
    bot_user_id = (
        int(normalized_bot)
        if normalized_bot is not None and normalized_bot.isdigit()
        else None
    )

    chat_id = await _resolve_chat_ref(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    resolved_topic_id = topic_id
    if topic_name is not None:
        tb: Any = topic_backend or (backend if hasattr(backend, "list_topics") else None)
        if tb is not None:
            resolved_topic_id = await resolve_topic_id_by_name(
                backend=tb,
                telegram_chat_id=chat_id,
                topic_name=topic_name,
            )
        elif not dry_run:
            raise ValueError(
                "cannot resolve topic_name without topic_backend or list_topics support"
            )

    if dry_run:
        target_desc = (
            f"chat {chat_id} topic {resolved_topic_id}"
            if resolved_topic_id is not None
            else (
                f"chat {chat_id} topic {topic_name!r}"
                if topic_name is not None
                else f"chat {chat_id}"
            )
        )
        planned = [
            f"send command {cmd!r} to {target_desc}",
            f"poll recent messages up to {wait_seconds}s for reply from {normalized_bot or 'target bot'}",
        ]
        if cleanup:
            planned.append("delete command and bot reply messages")
        warnings: list[str] = []
        if normalized_bot is None:
            warnings.append("no target bot username resolved; matching direct reply_to_msg_id only")
        return _dry_run_envelope(
            command="bots.bind",
            would=f"Send command {cmd!r} to {target_desc}",
            resolved={
                "chat_id": chat_id,
                "topic_id": resolved_topic_id,
                "topic_name": topic_name,
                "bot": normalized_bot,
                "command": cmd,
                "wait_seconds": wait_seconds,
                "cleanup": cleanup,
            },
            planned_actions=planned,
            warnings=warnings,
        )

    sleep_fn = sleep or asyncio.sleep
    skipped: list[dict[str, Any]] = []

    async def _run_paced(op: Any) -> Any:
        if pacer is not None:
            return await pacer.run(f"bots:{account_id or 'default'}", op)
        return await op()

    try:
        command_message_id = await _run_paced(
            lambda: _send_command_message(
                backend,
                chat_id=chat_id,
                text=cmd,
                topic_id=resolved_topic_id,
            )
        )
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="bind_bot_command",
        )
        raise

    reply_msg: dict[str, Any] | None = None
    elapsed = 0.0
    while True:
        try:
            recent = await _fetch_recent_messages(
                backend,
                chat_id=chat_id,
                limit=20,
                topic_id=resolved_topic_id,
            )
        except AccountSafetyError as exc:
            await _record_safety_incident(
                exc,
                rate_gate=rate_gate,
                alert_sink=alert_sink,
                account_id=account_id,
                chat_id=chat_id,
                operation="bind_bot_command",
            )
            raise
        except FloodWaitError as exc:
            skipped.append({"step": "get_recent_messages", "reason": str(exc)})
            break
        except Exception as exc:
            skipped.append({"step": "get_recent_messages", "reason": str(exc)})
            break

        reply_msg = _match_bot_reply(
            recent,
            command_message_id=command_message_id,
            bot_handle=bot_handle,
            bot_user_id=bot_user_id,
        )
        if reply_msg is not None:
            break
        if elapsed >= wait_seconds:
            break
        step = min(_POLL_INTERVAL, wait_seconds - elapsed)
        await sleep_fn(step if step > 0 else _POLL_INTERVAL)
        elapsed += step if step > 0 else _POLL_INTERVAL

    reply_received = reply_msg is not None
    reply_message_id = int(reply_msg["id"]) if reply_msg is not None else None
    reply_text = str(reply_msg.get("text") or "") if reply_msg is not None else None

    error_reason = detect_bot_reply_error(reply_text) if reply_received else None
    looks_like_error = error_reason is not None
    if looks_like_error:
        skipped.append(
            {
                "step": "bot_reply_warning",
                "reason": error_reason,
                "reply_text": reply_text,
            }
        )
        logger.warning(
            "bot command reply indicates error: chat_id=%s topic_id=%s bot=%s reason=%s reply_text=%r",
            chat_id,
            resolved_topic_id,
            normalized_bot,
            error_reason,
            reply_text,
        )
    elif not reply_received and not any(
        entry.get("step") == "get_recent_messages" for entry in skipped
    ):
        skipped.append(
            {
                "step": "bot_reply",
                "reason": "bot reply did not arrive within wait window",
            }
        )

    cleaned_up = False
    if cleanup:
        to_delete: list[int] = [command_message_id]
        if reply_message_id is not None and reply_message_id != command_message_id:
            to_delete.append(reply_message_id)
        if cleanup_delay_seconds > 0.0:
            await sleep_step(
                cleanup_delay_seconds,
                cleanup_jitter_ratio,
                sleep=sleep,
            )
        try:
            await backend.delete_messages(chat_id=chat_id, message_ids=to_delete)
            cleaned_up = True
        except AccountSafetyError as exc:
            await _record_safety_incident(
                exc,
                rate_gate=rate_gate,
                alert_sink=alert_sink,
                account_id=account_id,
                chat_id=chat_id,
                operation="bind_bot_command_cleanup",
            )
            raise
        except Exception as exc:
            skipped.append({"step": "cleanup_delete", "reason": str(exc)})

    return BotBindResult(
        chat_id=chat_id,
        topic_id=resolved_topic_id,
        bot=normalized_bot,
        command=cmd,
        command_message_id=command_message_id,
        reply_received=reply_received,
        reply_message_id=reply_message_id,
        reply_text=reply_text,
        looks_like_error=looks_like_error,
        error_reason=error_reason,
        cleaned_up=cleaned_up,
        skipped=skipped,
    )


__all__ = [
    "BotAddResult",
    "BotBackend",
    "BotBindResult",
    "BotError",
    "BotInfo",
    "add_bot_to_chat",
    "bind_bot_command",
    "detect_bot_reply_error",
    "normalize_bot_ref",
]

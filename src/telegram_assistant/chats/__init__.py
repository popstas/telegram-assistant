"""Chat-wide operations: metadata inspection (read), management, and auto-delete TTL (write)."""

from telegram_assistant.chats.service import (
    CHAT_KINDS,
    MAX_CHAT_ABOUT_LENGTH,
    ChatInfo,
    ChatInspectBackend,
    ChatManageBackend,
    ChatSettingsResult,
    EditChatAboutResult,
    LeaveChatResult,
    edit_chat_about,
    inspect_chat,
    leave_chat,
    set_chat_settings,
)
from telegram_assistant.chats.ttl import (
    MAX_TTL_SECONDS,
    ChatTtlBackend,
    SetTtlRequest,
    SetTtlResult,
    parse_ttl,
    set_chat_ttl,
)

__all__ = [
    "CHAT_KINDS",
    "MAX_CHAT_ABOUT_LENGTH",
    "MAX_TTL_SECONDS",
    "ChatInfo",
    "ChatInspectBackend",
    "ChatManageBackend",
    "ChatSettingsResult",
    "ChatTtlBackend",
    "EditChatAboutResult",
    "LeaveChatResult",
    "SetTtlRequest",
    "SetTtlResult",
    "edit_chat_about",
    "inspect_chat",
    "leave_chat",
    "parse_ttl",
    "set_chat_settings",
    "set_chat_ttl",
]

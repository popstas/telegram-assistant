"""Bot onboarding and command-binding domain."""

from telegram_assistant.bots.service import (
    BotAddResult,
    BotBackend,
    BotBindResult,
    BotError,
    BotInfo,
    add_bot_to_chat,
    bind_bot_command,
    detect_bot_reply_error,
    normalize_bot_ref,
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

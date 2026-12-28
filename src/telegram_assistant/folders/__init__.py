"""Chat folder resolution and folder-membership operations."""

from telegram_assistant.folders.service import (
    AmbiguousChatNameError,
    ChatNotFoundError,
    EmptyFolderError,
    FolderBackend,
    FolderChat,
    FolderChats,
    FolderError,
    FolderIdMismatchError,
    FolderNotFoundError,
    FolderPeerFailureError,
    FolderSnapshot,
    add_chat_to_folder,
    inspect_folder,
    pick_folder,
    remove_chat_from_folder,
    resolve_chat_in_folder,
    resolve_folder,
)
from telegram_assistant.folders.telethon_backend import (
    TelethonFolderBackend,
)
from telegram_assistant.folders.unread import (
    PEER_DIALOGS_BATCH,
    ChatUnread,
    FolderPeers,
    FolderUnreadBackend,
    FolderUnreadSnapshot,
    folder_unread,
)

__all__ = [
    "PEER_DIALOGS_BATCH",
    "ChatUnread",
    "FolderPeers",
    "FolderUnreadBackend",
    "FolderUnreadSnapshot",
    "folder_unread",
    "pick_folder",
    "AmbiguousChatNameError",
    "ChatNotFoundError",
    "EmptyFolderError",
    "FolderBackend",
    "FolderChat",
    "FolderChats",
    "FolderError",
    "FolderIdMismatchError",
    "FolderNotFoundError",
    "FolderPeerFailureError",
    "FolderSnapshot",
    "TelethonFolderBackend",
    "add_chat_to_folder",
    "inspect_folder",
    "remove_chat_from_folder",
    "resolve_chat_in_folder",
    "resolve_folder",
]

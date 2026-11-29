"""Read-only unread counters for the chats of one folder (``folders unread``).

A private chat's unread counter lives on its *dialog*, not on ``UserFull``, so
``chats inspect`` reports ``unread_count: null`` for it. This module reads the
dialogs of a folder's chats instead: the backend lists each folder's raw
``InputPeer`` objects (the same ``pinned_peers + include_peers`` set
``folders inspect`` enumerates — the folder's rule flags such as
``contacts``/``non_contacts`` are deliberately not expanded, exactly like
inspect) and answers ``messages.getPeerDialogs`` for them in batches.

A chat counts as unread when ``unread_count > 0`` **or** it carries the manual
"mark as unread" flag (``Dialog.unread_mark``). Archived chats are counted like
any other; they are reported with ``archived: true``. Nothing here marks
anything read and nothing touches the operation store.

Kept apart from :mod:`service` (like ``members/listing.py``) so the existing
:class:`~telegram_assistant.folders.service.FolderBackend` fakes do not have to
grow the new methods.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from telegram_assistant.folders.service import pick_folder

#: Peers per ``messages.getPeerDialogs`` call. Telegram documents no limit for
#: the vector; 100 matches the page size of the other dialog RPCs and keeps a
#: ~60-chat folder to a single round-trip.
PEER_DIALOGS_BATCH = 100


@dataclass(frozen=True)
class FolderPeers:
    """One folder with its raw ``InputPeer`` objects, in folder order."""

    folder_id: int
    folder_name: str
    peers: list[Any] = field(default_factory=list)


@dataclass(frozen=True)
class ChatUnread:
    """Unread state of one folder chat.

    ``unread_count``/``archived`` are ``None`` when Telegram returned no dialog
    for the peer (a chat the account has left or never opened); such a chat is
    listed but never counted as unread.
    """

    chat_id: int | None
    title: str
    unread_count: int | None
    unread_mark: bool
    archived: bool | None

    @property
    def is_unread(self) -> bool:
        return (self.unread_count or 0) > 0 or self.unread_mark

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "title": self.title,
            "unread_count": self.unread_count,
            "unread_mark": self.unread_mark,
            "archived": self.archived,
        }


@dataclass
class FolderUnreadSnapshot:
    folder_id: int
    folder_name: str
    chats: list[ChatUnread] = field(default_factory=list)

    @property
    def unread_chats(self) -> int:
        return sum(1 for c in self.chats if c.is_unread)

    def to_dict(self) -> dict[str, Any]:
        return {
            "folder_id": self.folder_id,
            "folder_name": self.folder_name,
            "chats_count": len(self.chats),
            "unread_chats": self.unread_chats,
            "chats": [c.to_dict() for c in self.chats],
        }


class FolderUnreadBackend(Protocol):
    async def list_folder_peers(self) -> list[FolderPeers]:
        ...

    async def peer_dialogs(self, peers: list[Any]) -> list[ChatUnread]:
        """Return one :class:`ChatUnread` per peer, in the order given."""
        ...


async def folder_unread(
    backend: FolderUnreadBackend,
    *,
    folder_name: str,
    folder_id: int | None = None,
    batch_size: int = PEER_DIALOGS_BATCH,
) -> FolderUnreadSnapshot:
    """Read the unread state of every chat in the named folder.

    The folder is picked with the same rules as ``folders inspect``
    (:func:`~telegram_assistant.folders.service.pick_folder`), so an unknown
    name or an id mismatch raises the same ``FolderError``.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    folder = pick_folder(
        await backend.list_folder_peers(),
        folder_name=folder_name,
        folder_id=folder_id,
    )
    chats: list[ChatUnread] = []
    peers = list(folder.peers)
    for start in range(0, len(peers), batch_size):
        batch = peers[start : start + batch_size]
        chats.extend(await backend.peer_dialogs(batch))
    return FolderUnreadSnapshot(
        folder_id=folder.folder_id,
        folder_name=folder.folder_name,
        chats=chats,
    )


__all__ = [
    "PEER_DIALOGS_BATCH",
    "ChatUnread",
    "FolderPeers",
    "FolderUnreadBackend",
    "FolderUnreadSnapshot",
    "folder_unread",
]

"""Telegram stories domain: list, publish, and delete stories for self or channels."""

from __future__ import annotations

import asyncio
import mimetypes
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from telegram_assistant.access import AccessLevel, Authorizer
from telegram_assistant.messages import media_probe
from telegram_assistant.telegram_client.entities import resolve_chat_input_entity
from telegram_assistant.telegram_client.errors import translate_flood_wait

VALID_STORY_PRIVACY: tuple[str, ...] = ("all", "contacts", "close_friends")
VALID_STORY_PERIODS: tuple[int, ...] = (21600, 43200, 86400, 172800)


@dataclass(frozen=True)
class StoryItem:
    story_id: int
    date: str | None
    expire_date: str | None
    caption: str | None
    pinned: bool
    noforwards: bool
    media_type: str | None
    views_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "date": self.date,
            "expire_date": self.expire_date,
            "caption": self.caption,
            "pinned": self.pinned,
            "noforwards": self.noforwards,
            "media_type": self.media_type,
            "views_count": self.views_count,
        }


@dataclass(frozen=True)
class ListStoriesResult:
    peer_id: int | None
    stories: tuple[StoryItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "peer_id": self.peer_id,
            "count": len(self.stories),
            "stories": [s.to_dict() for s in self.stories],
        }


@dataclass(frozen=True)
class SendStoryResult:
    peer_id: int | None
    story_id: int | None
    privacy: str
    pinned: bool
    noforwards: bool
    period: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "peer_id": self.peer_id,
            "story_id": self.story_id,
            "privacy": self.privacy,
            "pinned": self.pinned,
            "noforwards": self.noforwards,
            "period": self.period,
        }


@dataclass(frozen=True)
class DeleteStoriesResult:
    peer_id: int | None
    deleted_ids: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "peer_id": self.peer_id,
            "deleted_ids": list(self.deleted_ids),
            "deleted_count": len(self.deleted_ids),
        }


class StoriesBackend(Protocol):
    async def list_stories(self, *, peer_id: int | None = None) -> list[StoryItem]: ...

    async def send_story(
        self,
        *,
        file: str,
        peer_id: int | None = None,
        caption: str | None = None,
        privacy: str = "all",
        pinned: bool = False,
        noforwards: bool = False,
        period: int | None = None,
    ) -> int | None: ...

    async def delete_stories(
        self, *, story_ids: tuple[int, ...], peer_id: int | None = None
    ) -> list[int]: ...


async def list_stories(
    *,
    backend: StoriesBackend,
    peer_id: int | None = None,
    authorizer: Authorizer | None = None,
) -> ListStoriesResult:
    if peer_id is not None and authorizer is not None:
        await authorizer.require(peer_id, AccessLevel.READ)
    items = await backend.list_stories(peer_id=peer_id)
    return ListStoriesResult(peer_id=peer_id, stories=tuple(items))


async def send_story(
    *,
    backend: StoriesBackend,
    file: str,
    peer_id: int | None = None,
    caption: str | None = None,
    privacy: str = "all",
    pinned: bool = False,
    noforwards: bool = False,
    period: int | None = None,
    authorizer: Authorizer | None = None,
) -> SendStoryResult:
    cleaned_file = file.strip()
    if not cleaned_file:
        raise ValueError("story file path must be non-empty")
    p = Path(cleaned_file)
    if not p.is_file() or p.stat().st_size <= 0:
        raise ValueError(f"story file not found or empty: {cleaned_file}")
    cleaned_privacy = privacy.strip().lower()
    if cleaned_privacy not in VALID_STORY_PRIVACY:
        raise ValueError(
            f"unsupported story privacy {privacy!r}; expected one of: {', '.join(VALID_STORY_PRIVACY)}"
        )
    if period is not None and period not in VALID_STORY_PERIODS:
        raise ValueError(
            f"unsupported story period {period}; expected one of: {', '.join(str(x) for x in VALID_STORY_PERIODS)}"
        )
    cleaned_caption = caption.strip() if caption is not None else None
    if cleaned_caption is not None and len(cleaned_caption) > 2048:
        raise ValueError("story caption exceeds 2048 characters")
    if peer_id is not None and authorizer is not None:
        await authorizer.require(peer_id, AccessLevel.WRITE)
    story_id = await backend.send_story(
        file=cleaned_file,
        peer_id=peer_id,
        caption=cleaned_caption or None,
        privacy=cleaned_privacy,
        pinned=pinned,
        noforwards=noforwards,
        period=period,
    )
    return SendStoryResult(
        peer_id=peer_id,
        story_id=story_id,
        privacy=cleaned_privacy,
        pinned=pinned,
        noforwards=noforwards,
        period=period,
    )


async def delete_stories(
    *,
    backend: StoriesBackend,
    story_ids: Sequence[int],
    peer_id: int | None = None,
    authorizer: Authorizer | None = None,
) -> DeleteStoriesResult:
    if not story_ids:
        raise ValueError("story_ids must not be empty")
    deduped: list[int] = []
    seen: set[int] = set()
    for raw in story_ids:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise ValueError("story_ids must be positive integers")
        if raw not in seen:
            seen.add(raw)
            deduped.append(raw)
    if peer_id is not None and authorizer is not None:
        await authorizer.require(peer_id, AccessLevel.DELETE)
    deleted = await backend.delete_stories(story_ids=tuple(deduped), peer_id=peer_id)
    return DeleteStoriesResult(peer_id=peer_id, deleted_ids=tuple(deleted))


def _story_privacy_rules(privacy: str) -> list[Any]:
    from telethon.tl import types

    if privacy == "contacts":
        return [types.InputPrivacyValueAllowContacts()]
    if privacy == "close_friends":
        return [types.InputPrivacyValueAllowCloseFriends()]
    return [types.InputPrivacyValueAllowAll()]


def _extract_story_id(updates: Any) -> int | None:
    for upd in getattr(updates, "updates", None) or ():
        story = getattr(upd, "story", None)
        if story is not None and getattr(story, "id", None) is not None:
            return int(story.id)
    story = getattr(updates, "story", None)
    if story is not None and getattr(story, "id", None) is not None:
        return int(story.id)
    return None


class TelethonStoriesBackend:
    """Telethon adapter for Telegram stories."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _resolve_peer(self, peer_id: int | None) -> Any:
        from telethon.tl import types

        if peer_id is None:
            return types.InputPeerSelf()
        return await resolve_chat_input_entity(self._client, peer_id)

    async def list_stories(self, *, peer_id: int | None = None) -> list[StoryItem]:
        from telethon.tl import functions

        try:
            peer = await self._resolve_peer(peer_id)
            res = await self._client(functions.stories.GetPeerStoriesRequest(peer=peer))
        except Exception as exc:
            raise translate_flood_wait(exc) from exc
        container = getattr(res, "stories", None)
        raw_stories = getattr(container, "stories", None) or ()
        items: list[StoryItem] = []
        for s in raw_stories:
            sid = getattr(s, "id", None)
            if sid is None:
                continue
            date_val = getattr(s, "date", None)
            exp_val = getattr(s, "expire_date", None)
            views = getattr(s, "views", None)
            media = getattr(s, "media", None)
            items.append(
                StoryItem(
                    story_id=int(sid),
                    date=date_val.isoformat() if isinstance(date_val, datetime) else None,
                    expire_date=exp_val.isoformat() if isinstance(exp_val, datetime) else None,
                    caption=getattr(s, "caption", None),
                    pinned=bool(getattr(s, "pinned", False)),
                    noforwards=bool(getattr(s, "noforwards", False)),
                    media_type=type(media).__name__ if media is not None else None,
                    views_count=getattr(views, "views_count", None) if views is not None else None,
                )
            )
        return items

    async def send_story(
        self,
        *,
        file: str,
        peer_id: int | None = None,
        caption: str | None = None,
        privacy: str = "all",
        pinned: bool = False,
        noforwards: bool = False,
        period: int | None = None,
    ) -> int | None:
        from telethon import utils
        from telethon.tl import functions, types

        try:
            peer = await self._resolve_peer(peer_id)
            handle = await self._client.upload_file(file)
            if utils.is_image(file):
                media: Any = types.InputMediaUploadedPhoto(file=handle)
            else:
                probe = await asyncio.to_thread(media_probe.probe_media, file)
                duration = float(probe.duration) if probe and probe.duration else 0.0
                width = int(probe.width) if probe and probe.width else 720
                height = int(probe.height) if probe and probe.height else 1280
                media = types.InputMediaUploadedDocument(
                    file=handle,
                    mime_type=mimetypes.guess_type(file)[0] or "video/mp4",
                    attributes=[
                        types.DocumentAttributeVideo(
                            duration=duration,
                            w=width,
                            h=height,
                            supports_streaming=True,
                        )
                    ],
                )
            res = await self._client(
                functions.stories.SendStoryRequest(
                    peer=peer,
                    media=media,
                    privacy_rules=_story_privacy_rules(privacy),
                    pinned=pinned or None,
                    noforwards=noforwards or None,
                    caption=caption,
                    period=period,
                )
            )
        except Exception as exc:
            raise translate_flood_wait(exc) from exc
        return _extract_story_id(res)

    async def delete_stories(
        self, *, story_ids: tuple[int, ...], peer_id: int | None = None
    ) -> list[int]:
        from telethon.tl import functions

        try:
            peer = await self._resolve_peer(peer_id)
            deleted = await self._client(
                functions.stories.DeleteStoriesRequest(peer=peer, id=list(story_ids))
            )
        except Exception as exc:
            raise translate_flood_wait(exc) from exc
        if isinstance(deleted, list):
            return [int(x) for x in deleted]
        return list(story_ids)

"""Telethon-backed :class:`ResolverBackend` implementation.

Kept separate from :mod:`service` so the domain layer and tests stay free of
Telethon imports. The adapter implements the three low-level lookups the
resolver orchestrates (numeric id, string handle/link/phone, exact title) and
translates Telethon's ``FloodWaitError`` into the project's queue signal so the
worker can pause-and-retry rather than treating a throttle as a hard failure.
"""

from __future__ import annotations

from typing import Any

from telegram_assistant.entities.service import (
    CachingEntityResolver,
    ResolvedEntity,
)
from telegram_assistant.telegram_client.errors import translate_flood_wait


def _entity_title(entity: Any) -> str:
    """Best-effort display title for a channel, group, or user entity."""
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    parts = [
        getattr(entity, "first_name", None) or "",
        getattr(entity, "last_name", None) or "",
    ]
    joined = " ".join(p for p in parts if p).strip()
    return joined or str(getattr(entity, "username", "") or "")


def _entity_kind(entity: Any) -> str:
    """Classify an entity as ``"user"``, ``"channel"``, or ``"chat"``.

    Users have no ``title``; channels/supergroups carry the ``broadcast`` /
    ``megagroup`` flags that a basic-group ``Chat`` lacks.
    """
    if getattr(entity, "title", None) is None:
        return "user"
    if hasattr(entity, "broadcast") or hasattr(entity, "megagroup"):
        return "channel"
    return "chat"


def _to_resolved(entity: Any) -> ResolvedEntity | None:
    if type(entity).__name__ in {"ChatEmpty", "UserEmpty"}:
        return None
    chat_id = getattr(entity, "id", None)
    if chat_id is None:
        return None
    return ResolvedEntity(
        chat_id=int(chat_id),
        title=_entity_title(entity),
        kind=_entity_kind(entity),
        username=getattr(entity, "username", None) or None,
    )


class TelethonResolverBackend:
    """Adapter from a Telethon ``TelegramClient`` to :class:`ResolverBackend`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def resolve_by_id(self, numeric_id: int) -> ResolvedEntity | None:
        from telethon.tl.types import PeerChannel, PeerChat, PeerUser

        # Probe PeerChannel and PeerUser first (fast session-cache lookup) to
        # avoid scanning iter_dialogs() when the entity is already cached. Keep
        # iter_dialogs() BEFORE PeerChat so an uncached supergroup/basic-group
        # is matched from real dialogs before falling back to PeerChat (and
        # ChatEmpty/UserEmpty are rejected by _to_resolved).
        for peer_cls in (PeerChannel, PeerUser):
            try:
                entity = await self._client.get_entity(peer_cls(numeric_id))
            except Exception as exc:
                translated = translate_flood_wait(exc)
                if translated is not exc:
                    raise translated from exc
            else:
                resolved = _to_resolved(entity)
                if resolved is not None:
                    return resolved

        iter_dialogs = getattr(self._client, "iter_dialogs", None)
        if callable(iter_dialogs):
            user_fallback: ResolvedEntity | None = None
            try:
                async for dialog in iter_dialogs():
                    entity = getattr(dialog, "entity", None)
                    if entity is None:
                        continue
                    raw_id = getattr(entity, "id", None)
                    if raw_id is not None and int(raw_id) == numeric_id:
                        resolved = _to_resolved(entity)
                        if resolved is None:
                            continue
                        if resolved.kind == "user":
                            user_fallback = resolved
                            continue
                        return resolved
            except Exception as exc:
                raise translate_flood_wait(exc) from exc
            if user_fallback is not None:
                return user_fallback

        try:
            entity = await self._client.get_entity(PeerChat(numeric_id))
        except Exception as exc:
            translated = translate_flood_wait(exc)
            if translated is not exc:
                raise translated from exc
            return None
        return _to_resolved(entity)

    async def resolve_by_handle(self, handle: str) -> ResolvedEntity | None:
        try:
            entity = await self._client.get_entity(handle)
        except Exception as exc:
            translated = translate_flood_wait(exc)
            if translated is not exc:
                raise translated from exc
            # Not found / invalid handle — let the resolver try a title scan.
            return None
        return _to_resolved(entity)

    async def find_by_title(self, title: str) -> list[ResolvedEntity]:
        matches: list[ResolvedEntity] = []
        try:
            async for dialog in self._client.iter_dialogs():
                entity = getattr(dialog, "entity", None)
                if entity is None:
                    continue
                if _entity_title(entity) == title:
                    resolved = _to_resolved(entity)
                    if resolved is not None:
                        matches.append(resolved)
        except Exception as exc:
            raise translate_flood_wait(exc) from exc
        return matches


class TelethonEntityResolver(CachingEntityResolver):
    """Production resolver: a caching resolver over a Telethon backend."""

    def __init__(self, client: Any) -> None:
        super().__init__(TelethonResolverBackend(client))


__all__ = [
    "TelethonEntityResolver",
    "TelethonResolverBackend",
]

"""Telethon-backed :class:`TopicBackend` implementation.

Kept separate from :mod:`service` so the domain layer stays free of Telethon
imports.
"""

from __future__ import annotations

import inspect
import secrets
from collections.abc import Sequence
from typing import Any

from telegram_assistant.telegram_client.entities import (
    call_with_chat_peer_fallback,
    resolve_chat_input_entity,
)
from telegram_assistant.telegram_client.errors import (
    is_topic_not_modified,
    translate_rpc_error,
)
from telegram_assistant.topics.service import TopicSummary


def _import_forum_request(name: str) -> Any:
    """Locate a forum-topic request type across Telethon versions.

    Telethon shipped these requests under ``tl.functions.channels`` in older
    builds and moved them to ``tl.functions.messages`` later. We try both so
    the adapter works against whichever Telethon the host has installed.
    """
    try:
        module = __import__(
            "telethon.tl.functions.channels", fromlist=[name]
        )
        return getattr(module, name)
    except (ImportError, AttributeError):
        module = __import__(
            "telethon.tl.functions.messages", fromlist=[name]
        )
        return getattr(module, name)


def _peer_kwarg(request_cls: Any, peer: Any) -> dict[str, Any]:
    """Return the entity kwarg for ``request_cls`` (``peer`` vs ``channel``)."""
    params = inspect.signature(request_cls).parameters
    if "peer" in params:
        return {"peer": peer}
    if "channel" in params:
        return {"channel": peer}
    raise RuntimeError(
        f"{request_cls.__name__} accepts neither `peer` nor `channel`"
    )


def _extract_topic_id(updates: Any) -> int:
    """Find the new topic id inside the Telethon ``Updates`` result.

    ``CreateForumTopicRequest`` returns an ``Updates`` envelope whose
    ``updates`` list contains ``UpdateMessageID`` carrying the new topic's
    root message id — which Telegram also uses as the topic id.
    """
    for update in getattr(updates, "updates", None) or []:
        topic_id = getattr(update, "id", None)
        if topic_id is None:
            topic_id = getattr(update, "message", None)
        if isinstance(topic_id, int) and topic_id > 0:
            return topic_id
    raise RuntimeError("Telegram did not return a topic id for the new topic")


class TelethonTopicBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`TopicBackend`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def create_topic(self, *, chat_id: int, name: str) -> int:
        # Wrap the whole body — `get_input_entity` can RPC for unknown peers
        # and surface Telethon's own `FloodWaitError`, which the worker queue
        # only recognises after `translate_flood_wait`.
        try:
            request_cls = _import_forum_request("CreateForumTopicRequest")
            peer = await resolve_chat_input_entity(self._client, chat_id)
            kwargs: dict[str, Any] = {**_peer_kwarg(request_cls, peer), "title": name}
            params = inspect.signature(request_cls).parameters
            if "random_id" in params:
                # Telethon's newer signature requires an explicit random_id so that
                # replays don't accidentally create duplicates server-side.
                kwargs["random_id"] = secrets.randbits(63)
            result = await self._client(request_cls(**kwargs))
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return _extract_topic_id(result)

    async def send_message(
        self, *, chat_id: int, text: str, topic_id: int | None = None
    ) -> int:
        kwargs: dict[str, Any] = {}
        if topic_id is not None:
            kwargs["reply_to"] = topic_id
        try:
            sent = await call_with_chat_peer_fallback(
                self._client,
                chat_id,
                lambda target: self._client.send_message(target, text, **kwargs),
            )
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return int(getattr(sent, "id", 0))

    async def get_recent_messages(
        self, *, chat_id: int, limit: int, topic_id: int | None = None
    ) -> list[dict[str, Any]]:
        # When ``topic_id`` is set, scope the scan to that forum topic thread so
        # cleanup never touches messages from sibling topics. Telethon's
        # ``reply_to`` filter on ``iter_messages`` selects a single topic thread.
        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            kwargs: dict[str, Any] = {"limit": limit}
            if topic_id is not None:
                kwargs["reply_to"] = topic_id
            out: list[dict[str, Any]] = []
            async for msg in self._client.iter_messages(channel, **kwargs):
                sender = getattr(msg, "sender", None)
                username = (
                    getattr(sender, "username", None) if sender is not None else None
                )
                reply_to = getattr(msg, "reply_to_msg_id", None)
                out.append(
                    {
                        "id": int(getattr(msg, "id", 0)),
                        "sender_username": username,
                        "reply_to_msg_id": int(reply_to) if reply_to else None,
                        "text": getattr(msg, "message", "") or "",
                    }
                )
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return out

    async def delete_messages(
        self, *, chat_id: int, message_ids: Sequence[int]
    ) -> None:
        ids = [int(m) for m in message_ids]
        if not ids:
            return
        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            await self._client.delete_messages(channel, ids)
        except Exception as exc:
            raise translate_rpc_error(exc) from exc

    async def _edit_forum_topic(
        self,
        *,
        chat_id: int,
        topic_id: int,
        fields: dict[str, Any],
        ignore_not_modified: bool = True,
    ) -> None:
        try:
            request_cls = _import_forum_request("EditForumTopicRequest")
            peer = await resolve_chat_input_entity(self._client, chat_id)
            params = inspect.signature(request_cls).parameters
            has_var_kw = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            kwargs: dict[str, Any] = {
                **_peer_kwarg(request_cls, peer),
                "topic_id": topic_id,
            }
            for key, value in fields.items():
                if has_var_kw or key in params:
                    kwargs[key] = value
            await self._client(request_cls(**kwargs))
        except Exception as exc:
            if ignore_not_modified and is_topic_not_modified(exc):
                return
            raise translate_rpc_error(exc) from exc

    async def close_topic(self, *, chat_id: int, topic_id: int) -> None:
        await self._edit_forum_topic(
            chat_id=chat_id, topic_id=topic_id, fields={"closed": True}
        )

    async def open_topic(self, *, chat_id: int, topic_id: int) -> None:
        await self._edit_forum_topic(
            chat_id=chat_id, topic_id=topic_id, fields={"closed": False}
        )

    async def rename_topic(
        self,
        *,
        chat_id: int,
        topic_id: int,
        title: str,
        icon_emoji_id: int | None = None,
    ) -> None:
        fields: dict[str, Any] = {"title": title}
        if icon_emoji_id is not None:
            fields["icon_emoji_id"] = icon_emoji_id
        await self._edit_forum_topic(
            chat_id=chat_id,
            topic_id=topic_id,
            fields=fields,
            ignore_not_modified=False,
        )

    async def set_general_topic_hidden(self, *, chat_id: int, hidden: bool) -> None:
        await self._edit_forum_topic(
            chat_id=chat_id,
            topic_id=1,
            fields={"hidden": hidden},
        )

    async def edit_topic(
        self,
        *,
        chat_id: int,
        topic_id: int,
        title: str | None = None,
        icon_emoji_id: int | None = None,
        closed: bool | None = None,
        hidden: bool | None = None,
    ) -> None:
        fields: dict[str, Any] = {}
        if title is not None:
            fields["title"] = title
        if icon_emoji_id is not None:
            fields["icon_emoji_id"] = icon_emoji_id
        if closed is not None:
            fields["closed"] = closed
        if hidden is not None:
            fields["hidden"] = hidden
        await self._edit_forum_topic(
            chat_id=chat_id,
            topic_id=topic_id,
            fields=fields,
        )

    async def list_topics(
        self,
        *,
        chat_id: int,
        query: str | None = None,
        limit: int | None = None,
    ) -> list[TopicSummary]:
        try:
            request_cls = _import_forum_request("GetForumTopicsRequest")
            peer = await resolve_chat_input_entity(self._client, chat_id)
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        params = inspect.signature(request_cls).parameters
        page_size = 100
        offset_date: Any = None
        offset_id = 0
        offset_topic = 0
        seen_ids: set[int] = set()
        total: int | None = None
        out: list[TopicSummary] = []
        # Paginate until Telegram returns an empty page, the cursor stops
        # advancing, the reported total is reached, or caller's limit is met.
        while True:
            batch_limit = (
                min(page_size, limit - len(out))
                if limit is not None
                else page_size
            )
            if batch_limit <= 0:
                break
            kwargs: dict[str, Any] = {
                **_peer_kwarg(request_cls, peer),
                "offset_date": offset_date,
                "offset_id": offset_id,
                "offset_topic": offset_topic,
                "limit": batch_limit,
            }
            if query is not None and "q" in params:
                kwargs["q"] = query
            try:
                result = await self._client(request_cls(**kwargs))
            except Exception as exc:
                raise translate_rpc_error(exc) from exc
            page = list(getattr(result, "topics", None) or [])
            if not page:
                break
            raw_count = getattr(result, "count", None)
            if isinstance(raw_count, int):
                total = raw_count
            msg_dates = {
                int(m.id): getattr(m, "date", None)
                for m in (getattr(result, "messages", None) or ())
                if getattr(m, "id", None) is not None
            }
            for topic in page:
                topic_id = getattr(topic, "id", None)
                if isinstance(topic_id, int):
                    if topic_id in seen_ids:
                        continue
                    seen_ids.add(topic_id)
                title = getattr(topic, "title", None)
                closed = bool(getattr(topic, "closed", False))
                pinned = bool(getattr(topic, "pinned", False))
                hidden = bool(getattr(topic, "hidden", False))
                icon_color = getattr(topic, "icon_color", None)
                icon_emoji_id = getattr(topic, "icon_emoji_id", None)
                unread_count = int(getattr(topic, "unread_count", 0) or 0)
                if isinstance(topic_id, int) and isinstance(title, str):
                    out.append(
                        TopicSummary(
                            topic_id=topic_id,
                            title=title,
                            closed=closed,
                            pinned=pinned,
                            hidden=hidden,
                            icon_color=(
                                int(icon_color) if icon_color is not None else None
                            ),
                            icon_emoji_id=(
                                int(icon_emoji_id)
                                if icon_emoji_id is not None
                                else None
                            ),
                            unread_count=unread_count,
                        )
                    )
            if limit is not None and len(out) >= limit:
                return out[:limit]
            if total is not None and len(seen_ids) >= total:
                break
            last = page[-1]
            last_id = getattr(last, "id", None)
            if not isinstance(last_id, int):
                break
            top_message = getattr(last, "top_message", None)
            next_offset_id = int(top_message) if isinstance(top_message, int) else 0
            if getattr(result, "order_by_create_date", False):
                next_offset_date = getattr(last, "date", None)
            else:
                next_offset_date = msg_dates.get(
                    next_offset_id, getattr(last, "date", None)
                )
            if (
                next_offset_date,
                next_offset_id,
                last_id,
            ) == (offset_date, offset_id, offset_topic) or last_id == offset_topic:
                # Defensive guard: if the server doesn't advance the cursor,
                # stop rather than spinning forever.
                break
            offset_topic = last_id
            offset_id = next_offset_id
            offset_date = next_offset_date
        return out

    async def pin_topic(self, *, chat_id: int, topic_id: int, pinned: bool) -> None:
        try:
            request_cls = _import_forum_request("UpdatePinnedForumTopicRequest")
            peer = await resolve_chat_input_entity(self._client, chat_id)
            kwargs: dict[str, Any] = {
                **_peer_kwarg(request_cls, peer),
                "topic_id": topic_id,
                "pinned": pinned,
            }
            await self._client(request_cls(**kwargs))
        except Exception as exc:
            if is_topic_not_modified(exc):
                return
            raise translate_rpc_error(exc) from exc

    async def delete_topic(self, *, chat_id: int, topic_id: int) -> None:
        try:
            request_cls = _import_forum_request("DeleteTopicHistoryRequest")
            peer = await resolve_chat_input_entity(self._client, chat_id)
            kwargs: dict[str, Any] = {
                **_peer_kwarg(request_cls, peer),
                "top_msg_id": topic_id,
            }
            # Telegram returns AffectedHistory with a non-zero offset when more
            # chunks remain to be purged; loop until offset == 0 (capped).
            for _ in range(100):
                result = await self._client(request_cls(**kwargs))
                offset = int(getattr(result, "offset", 0) or 0)
                if offset <= 0:
                    break
        except Exception as exc:
            raise translate_rpc_error(exc) from exc

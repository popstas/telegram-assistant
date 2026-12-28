"""Extended Telegram message operations: transcribe, scheduled, mark-read, polls, locations, contacts, stickers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from telegram_assistant.access import AccessLevel, Authorizer
from telegram_assistant.telegram_client.entities import (
    call_with_chat_peer_fallback,
    resolve_chat_input_entity,
)
from telegram_assistant.telegram_client.errors import translate_flood_wait


class TranscriptionUnavailableError(RuntimeError):
    """Raised when Telegram refuses audio transcription (e.g. Premium required)."""


@dataclass(frozen=True)
class TranscribeResult:
    telegram_chat_id: int
    telegram_message_id: int
    transcription_id: int | None
    text: str
    pending: bool
    trial_remains_num: int | None = None
    trial_remains_until_date: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_message_id": self.telegram_message_id,
            "transcription_id": self.transcription_id,
            "text": self.text,
            "pending": self.pending,
            "trial_remains_num": self.trial_remains_num,
            "trial_remains_until_date": self.trial_remains_until_date,
        }


@dataclass(frozen=True)
class ScheduledMessageItem:
    message_id: int
    date: str | None
    text: str
    media_type: str | None = None
    reply_to_message_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "date": self.date,
            "text": self.text,
            "media_type": self.media_type,
            "reply_to_message_id": self.reply_to_message_id,
        }


@dataclass(frozen=True)
class ScheduledMessagesResult:
    telegram_chat_id: int
    telegram_topic_id: int | None
    messages: tuple[ScheduledMessageItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "count": len(self.messages),
            "messages": [item.to_dict() for item in self.messages],
        }


@dataclass(frozen=True)
class DeleteScheduledResult:
    telegram_chat_id: int
    deleted_ids: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "deleted_ids": list(self.deleted_ids),
            "deleted_count": len(self.deleted_ids),
        }


@dataclass(frozen=True)
class MarkReadResult:
    telegram_chat_id: int
    telegram_topic_id: int | None
    max_id: int | None
    clear_mentions: bool
    clear_reactions: bool
    marked: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "max_id": self.max_id,
            "clear_mentions": self.clear_mentions,
            "clear_reactions": self.clear_reactions,
            "marked": self.marked,
        }


@dataclass(frozen=True)
class SendExtraMessageResult:
    telegram_chat_id: int
    telegram_topic_id: int | None
    telegram_message_id: int
    kind: str
    scheduled: bool = False
    schedule_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "telegram_message_id": self.telegram_message_id,
            "kind": self.kind,
            "scheduled": self.scheduled,
            "schedule_at": self.schedule_at,
        }


class MessageExtrasBackend(Protocol):
    async def transcribe_audio(
        self, *, chat_id: int, message_id: int
    ) -> TranscribeResult: ...

    async def list_scheduled_messages(
        self, *, chat_id: int, topic_id: int | None = None
    ) -> list[ScheduledMessageItem]: ...

    async def delete_scheduled_messages(
        self, *, chat_id: int, message_ids: tuple[int, ...]
    ) -> list[int]: ...

    async def mark_messages_read(
        self,
        *,
        chat_id: int,
        topic_id: int | None = None,
        max_id: int | None = None,
        clear_mentions: bool = False,
        clear_reactions: bool = False,
    ) -> bool: ...

    async def send_poll(
        self,
        *,
        chat_id: int,
        question: str,
        options: tuple[str, ...],
        anonymous: bool = True,
        multiple_choice: bool = False,
        quiz: bool = False,
        correct_option: int | None = None,
        solution: str | None = None,
        close_period: int | None = None,
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int: ...

    async def send_location(
        self,
        *,
        chat_id: int,
        latitude: float,
        longitude: float,
        title: str | None = None,
        address: str | None = None,
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int: ...

    async def send_contact(
        self,
        *,
        chat_id: int,
        phone_number: str,
        first_name: str,
        last_name: str = "",
        vcard: str = "",
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int: ...

    async def send_sticker(
        self,
        *,
        chat_id: int,
        file: str | None = None,
        sticker_set: str | None = None,
        index: int = 0,
        emoji: str | None = None,
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int: ...


def _require_positive_id(value: int, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _dedupe_positive_ids(message_ids: Sequence[int], *, name: str = "message_ids") -> tuple[int, ...]:
    if not message_ids:
        raise ValueError(f"{name} must not be empty")
    seen: set[int] = set()
    ordered: list[int] = []
    for raw in message_ids:
        mid = _require_positive_id(raw, name=name)
        if mid not in seen:
            seen.add(mid)
            ordered.append(mid)
    return tuple(ordered)


async def transcribe_audio(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    message_id: int,
    authorizer: Authorizer | None = None,
) -> TranscribeResult:
    mid = _require_positive_id(message_id, name="message_id")
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)
    return await backend.transcribe_audio(chat_id=chat_id, message_id=mid)


async def list_scheduled_messages(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    topic_id: int | None = None,
    authorizer: Authorizer | None = None,
) -> ScheduledMessagesResult:
    if topic_id is not None:
        _require_positive_id(topic_id, name="topic_id")
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)
    items = await backend.list_scheduled_messages(chat_id=chat_id, topic_id=topic_id)
    return ScheduledMessagesResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        messages=tuple(items),
    )


async def delete_scheduled_messages(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    message_ids: Sequence[int],
    authorizer: Authorizer | None = None,
) -> DeleteScheduledResult:
    ids = _dedupe_positive_ids(message_ids)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.DELETE)
    deleted = await backend.delete_scheduled_messages(chat_id=chat_id, message_ids=ids)
    return DeleteScheduledResult(
        telegram_chat_id=chat_id,
        deleted_ids=tuple(deleted),
    )


async def mark_messages_read(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    topic_id: int | None = None,
    max_id: int | None = None,
    clear_mentions: bool = False,
    clear_reactions: bool = False,
    authorizer: Authorizer | None = None,
) -> MarkReadResult:
    if topic_id is not None:
        _require_positive_id(topic_id, name="topic_id")
    if max_id is not None and (isinstance(max_id, bool) or max_id < 0):
        raise ValueError("max_id must be a non-negative integer")
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    marked = await backend.mark_messages_read(
        chat_id=chat_id,
        topic_id=topic_id,
        max_id=max_id,
        clear_mentions=clear_mentions,
        clear_reactions=clear_reactions,
    )
    return MarkReadResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        max_id=max_id,
        clear_mentions=clear_mentions,
        clear_reactions=clear_reactions,
        marked=bool(marked),
    )


async def send_poll(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    question: str,
    options: Sequence[str],
    anonymous: bool = True,
    multiple_choice: bool = False,
    quiz: bool = False,
    correct_option: int | None = None,
    solution: str | None = None,
    close_period: int | None = None,
    topic_id: int | None = None,
    reply_to_message_id: int | None = None,
    silent: bool = False,
    schedule_at: datetime | None = None,
    authorizer: Authorizer | None = None,
) -> SendExtraMessageResult:
    cleaned_question = question.strip()
    if not cleaned_question:
        raise ValueError("poll question must be non-empty")
    if len(cleaned_question) > 255:
        raise ValueError("poll question exceeds 255 characters")
    cleaned_options = tuple(opt.strip() for opt in options)
    if len(cleaned_options) < 2 or len(cleaned_options) > 10:
        raise ValueError("poll requires between 2 and 10 options")
    if any(not opt for opt in cleaned_options):
        raise ValueError("poll options must be non-empty")
    if any(len(opt) > 100 for opt in cleaned_options):
        raise ValueError("each poll option must be at most 100 characters")
    if quiz and multiple_choice:
        raise ValueError("quiz polls cannot enable multiple_choice")
    if quiz:
        if correct_option is None or isinstance(correct_option, bool) or not (
            0 <= correct_option < len(cleaned_options)
        ):
            raise ValueError(
                f"quiz requires correct_option index in 0..{len(cleaned_options) - 1}"
            )
    else:
        if correct_option is not None:
            raise ValueError("correct_option is only valid when quiz=True")
        if solution is not None:
            raise ValueError("solution is only valid when quiz=True")
    cleaned_solution = solution.strip() if solution is not None else None
    if cleaned_solution is not None and len(cleaned_solution) > 200:
        raise ValueError("poll solution exceeds 200 characters")
    if close_period is not None and not (5 <= close_period <= 600):
        raise ValueError("close_period must be between 5 and 600 seconds")
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    msg_id = await backend.send_poll(
        chat_id=chat_id,
        question=cleaned_question,
        options=cleaned_options,
        anonymous=anonymous,
        multiple_choice=multiple_choice,
        quiz=quiz,
        correct_option=correct_option,
        solution=cleaned_solution or None,
        close_period=close_period,
        topic_id=topic_id,
        reply_to_message_id=reply_to_message_id,
        silent=silent,
        schedule_at=schedule_at,
    )
    return SendExtraMessageResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        telegram_message_id=msg_id,
        kind="poll",
        scheduled=schedule_at is not None,
        schedule_at=schedule_at.isoformat() if schedule_at is not None else None,
    )


async def send_location(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    latitude: float,
    longitude: float,
    title: str | None = None,
    address: str | None = None,
    topic_id: int | None = None,
    reply_to_message_id: int | None = None,
    silent: bool = False,
    schedule_at: datetime | None = None,
    authorizer: Authorizer | None = None,
) -> SendExtraMessageResult:
    if not (-90.0 <= latitude <= 90.0):
        raise ValueError("latitude must be between -90 and 90")
    if not (-180.0 <= longitude <= 180.0):
        raise ValueError("longitude must be between -180 and 180")
    cleaned_title = title.strip() if title is not None else None
    cleaned_address = address.strip() if address is not None else None
    if bool(cleaned_title) != bool(cleaned_address):
        raise ValueError("venue requires both title and address")
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    msg_id = await backend.send_location(
        chat_id=chat_id,
        latitude=latitude,
        longitude=longitude,
        title=cleaned_title or None,
        address=cleaned_address or None,
        topic_id=topic_id,
        reply_to_message_id=reply_to_message_id,
        silent=silent,
        schedule_at=schedule_at,
    )
    return SendExtraMessageResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        telegram_message_id=msg_id,
        kind="venue" if cleaned_title else "location",
        scheduled=schedule_at is not None,
        schedule_at=schedule_at.isoformat() if schedule_at is not None else None,
    )


async def send_contact(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    phone_number: str,
    first_name: str,
    last_name: str = "",
    vcard: str = "",
    topic_id: int | None = None,
    reply_to_message_id: int | None = None,
    silent: bool = False,
    schedule_at: datetime | None = None,
    authorizer: Authorizer | None = None,
) -> SendExtraMessageResult:
    cleaned_phone = phone_number.strip()
    cleaned_first = first_name.strip()
    if not cleaned_phone:
        raise ValueError("phone_number must be non-empty")
    if not cleaned_first:
        raise ValueError("first_name must be non-empty")
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    msg_id = await backend.send_contact(
        chat_id=chat_id,
        phone_number=cleaned_phone,
        first_name=cleaned_first,
        last_name=last_name.strip(),
        vcard=vcard,
        topic_id=topic_id,
        reply_to_message_id=reply_to_message_id,
        silent=silent,
        schedule_at=schedule_at,
    )
    return SendExtraMessageResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        telegram_message_id=msg_id,
        kind="contact",
        scheduled=schedule_at is not None,
        schedule_at=schedule_at.isoformat() if schedule_at is not None else None,
    )


async def send_sticker(
    *,
    backend: MessageExtrasBackend,
    chat_id: int,
    file: str | None = None,
    sticker_set: str | None = None,
    index: int = 0,
    emoji: str | None = None,
    topic_id: int | None = None,
    reply_to_message_id: int | None = None,
    silent: bool = False,
    schedule_at: datetime | None = None,
    authorizer: Authorizer | None = None,
) -> SendExtraMessageResult:
    cleaned_file = file.strip() if file is not None else None
    cleaned_set = sticker_set.strip() if sticker_set is not None else None
    if bool(cleaned_file) == bool(cleaned_set):
        raise ValueError("provide exactly one of file or sticker_set")
    if cleaned_file is not None:
        p = Path(cleaned_file)
        if not p.is_file() or p.stat().st_size <= 0:
            raise ValueError(f"sticker file not found or empty: {cleaned_file}")
    if index < 0:
        raise ValueError("sticker index must be non-negative")
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)
    msg_id = await backend.send_sticker(
        chat_id=chat_id,
        file=cleaned_file,
        sticker_set=cleaned_set,
        index=index,
        emoji=emoji.strip() if emoji else None,
        topic_id=topic_id,
        reply_to_message_id=reply_to_message_id,
        silent=silent,
        schedule_at=schedule_at,
    )
    return SendExtraMessageResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        telegram_message_id=msg_id,
        kind="sticker",
        scheduled=schedule_at is not None,
        schedule_at=schedule_at.isoformat() if schedule_at is not None else None,
    )


class TelethonMessageExtrasBackend:
    """Telethon adapter implementing :class:`MessageExtrasBackend`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def transcribe_audio(
        self, *, chat_id: int, message_id: int
    ) -> TranscribeResult:
        from telethon.tl import functions

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            res = await self._client(
                functions.messages.TranscribeAudioRequest(peer=peer, msg_id=message_id)
            )
        except Exception as exc:
            if type(exc).__name__ == "PremiumAccountRequiredError":
                raise TranscriptionUnavailableError(
                    "Audio transcription requires Telegram Premium or remaining free quota."
                ) from exc
            raise translate_flood_wait(exc) from exc
        until_raw = getattr(res, "trial_remains_until_date", None)
        until_iso = (
            until_raw.isoformat()
            if isinstance(until_raw, datetime)
            else (str(until_raw) if until_raw is not None else None)
        )
        return TranscribeResult(
            telegram_chat_id=chat_id,
            telegram_message_id=message_id,
            transcription_id=getattr(res, "transcription_id", None),
            text=str(getattr(res, "text", "") or ""),
            pending=bool(getattr(res, "pending", False)),
            trial_remains_num=getattr(res, "trial_remains_num", None),
            trial_remains_until_date=until_iso,
        )

    async def list_scheduled_messages(
        self, *, chat_id: int, topic_id: int | None = None
    ) -> list[ScheduledMessageItem]:
        from telethon.tl import functions

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            res = await self._client(
                functions.messages.GetScheduledHistoryRequest(peer=peer, hash=0)
            )
        except Exception as exc:
            raise translate_flood_wait(exc) from exc
        items: list[ScheduledMessageItem] = []
        for msg in getattr(res, "messages", None) or ():
            reply = getattr(msg, "reply_to", None)
            top_id = getattr(reply, "reply_to_top_id", None) if reply is not None else None
            reply_id = getattr(reply, "reply_to_msg_id", None) if reply is not None else None
            if topic_id is not None and top_id != topic_id and reply_id != topic_id:
                continue
            date_val = getattr(msg, "date", None)
            date_iso = date_val.isoformat() if isinstance(date_val, datetime) else None
            media = getattr(msg, "media", None)
            items.append(
                ScheduledMessageItem(
                    message_id=int(getattr(msg, "id", 0)),
                    date=date_iso,
                    text=str(getattr(msg, "message", "") or ""),
                    media_type=type(media).__name__ if media is not None else None,
                    reply_to_message_id=reply_id,
                )
            )
        return items

    async def delete_scheduled_messages(
        self, *, chat_id: int, message_ids: tuple[int, ...]
    ) -> list[int]:
        from telethon.tl import functions

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            await self._client(
                functions.messages.DeleteScheduledMessagesRequest(
                    peer=peer, id=list(message_ids)
                )
            )
        except Exception as exc:
            raise translate_flood_wait(exc) from exc
        return list(message_ids)

    async def mark_messages_read(
        self,
        *,
        chat_id: int,
        topic_id: int | None = None,
        max_id: int | None = None,
        clear_mentions: bool = False,
        clear_reactions: bool = False,
    ) -> bool:
        from telethon.tl import functions

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            if topic_id is not None:
                await self._client(
                    functions.messages.ReadDiscussionRequest(
                        peer=peer,
                        msg_id=topic_id,
                        read_max_id=max_id if max_id is not None else 2147483647,
                    )
                )
                return True
            kwargs: dict[str, Any] = {}
            if max_id is not None:
                kwargs["max_id"] = max_id
            if clear_mentions:
                kwargs["clear_mentions"] = True
            if clear_reactions:
                kwargs["clear_reactions"] = True
            res = await self._client.send_read_acknowledge(peer, **kwargs)
            return bool(res) if res is not None else True
        except Exception as exc:
            raise translate_flood_wait(exc) from exc

    async def _send_media(
        self,
        *,
        chat_id: int,
        media: Any,
        topic_id: int | None,
        reply_to_message_id: int | None,
        silent: bool,
        schedule_at: datetime | None,
    ) -> int:
        reply_to = reply_to_message_id if reply_to_message_id is not None else topic_id
        kwargs: dict[str, Any] = {}
        if reply_to is not None:
            kwargs["reply_to"] = reply_to
        if silent:
            kwargs["silent"] = True
        if schedule_at is not None:
            kwargs["schedule"] = schedule_at
        try:
            sent = await call_with_chat_peer_fallback(
                self._client,
                chat_id,
                lambda target: self._client.send_file(target, media, **kwargs),
            )
        except Exception as exc:
            raise translate_flood_wait(exc) from exc
        return int(getattr(sent, "id", 0))

    async def send_poll(
        self,
        *,
        chat_id: int,
        question: str,
        options: tuple[str, ...],
        anonymous: bool = True,
        multiple_choice: bool = False,
        quiz: bool = False,
        correct_option: int | None = None,
        solution: str | None = None,
        close_period: int | None = None,
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int:
        from telethon.tl import types

        answers = [
            types.PollAnswer(
                text=types.TextWithEntities(text=opt, entities=[]),
                option=str(idx).encode("ascii"),
            )
            for idx, opt in enumerate(options)
        ]
        poll = types.Poll(
            id=0,
            question=types.TextWithEntities(text=question, entities=[]),
            answers=answers,
            hash=0,
            public_voters=not anonymous,
            multiple_choice=multiple_choice,
            quiz=quiz,
            close_period=close_period,
        )
        media = types.InputMediaPoll(
            poll=poll,
            correct_answers=[correct_option] if (quiz and correct_option is not None) else None,
            solution=solution if solution else None,
            solution_entities=[] if solution else None,
        )
        return await self._send_media(
            chat_id=chat_id,
            media=media,
            topic_id=topic_id,
            reply_to_message_id=reply_to_message_id,
            silent=silent,
            schedule_at=schedule_at,
        )

    async def send_location(
        self,
        *,
        chat_id: int,
        latitude: float,
        longitude: float,
        title: str | None = None,
        address: str | None = None,
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int:
        from telethon.tl import types

        geo = types.InputGeoPoint(lat=latitude, long=longitude)
        if title and address:
            media: Any = types.InputMediaVenue(
                geo_point=geo,
                title=title,
                address=address,
                provider="",
                venue_id="",
                venue_type="",
            )
        else:
            media = types.InputMediaGeoPoint(geo_point=geo)
        return await self._send_media(
            chat_id=chat_id,
            media=media,
            topic_id=topic_id,
            reply_to_message_id=reply_to_message_id,
            silent=silent,
            schedule_at=schedule_at,
        )

    async def send_contact(
        self,
        *,
        chat_id: int,
        phone_number: str,
        first_name: str,
        last_name: str = "",
        vcard: str = "",
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int:
        from telethon.tl import types

        media = types.InputMediaContact(
            phone_number=phone_number,
            first_name=first_name,
            last_name=last_name,
            vcard=vcard,
        )
        return await self._send_media(
            chat_id=chat_id,
            media=media,
            topic_id=topic_id,
            reply_to_message_id=reply_to_message_id,
            silent=silent,
            schedule_at=schedule_at,
        )

    async def send_sticker(
        self,
        *,
        chat_id: int,
        file: str | None = None,
        sticker_set: str | None = None,
        index: int = 0,
        emoji: str | None = None,
        topic_id: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
    ) -> int:
        from telethon.tl import functions, types

        media: Any = file
        if sticker_set is not None:
            try:
                result = await self._client(
                    functions.messages.GetStickerSetRequest(
                        stickerset=types.InputStickerSetShortName(short_name=sticker_set),
                        hash=0,
                    )
                )
            except Exception as exc:
                raise translate_flood_wait(exc) from exc
            documents = list(getattr(result, "documents", None) or ())
            if not documents:
                raise ValueError(f"sticker set '{sticker_set}' contains no stickers")
            candidates = documents
            if emoji:
                packs = getattr(result, "packs", None) or ()
                matching_ids: list[int] = []
                for pack in packs:
                    if getattr(pack, "emoticon", None) == emoji:
                        matching_ids.extend(getattr(pack, "documents", None) or ())
                if not matching_ids:
                    raise ValueError(
                        f"sticker set '{sticker_set}' has no sticker matching emoji {emoji!r}"
                    )
                doc_by_id = {getattr(doc, "id", None): doc for doc in documents}
                candidates = [doc_by_id[did] for did in matching_ids if did in doc_by_id]
            if index >= len(candidates):
                raise ValueError(
                    f"sticker index {index} out of range (set '{sticker_set}' has {len(candidates)} matching stickers)"
                )
            media = candidates[index]
        return await self._send_media(
            chat_id=chat_id,
            media=media,
            topic_id=topic_id,
            reply_to_message_id=reply_to_message_id,
            silent=silent,
            schedule_at=schedule_at,
        )

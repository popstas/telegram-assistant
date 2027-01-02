"""Telethon-backed message adapters.

Kept separate from :mod:`service` so the domain layer stays free of Telethon
imports. Two adapters live here:

* :class:`TelethonMessageReadBackend` — the get-recent read op, translating
  ``iter_messages`` into :class:`RecentMessage` rows.
* :class:`TelethonMessageBackend` — the write side (text, media, scheduled
  sends), implementing the :class:`MessageBackend` protocol.

``FloodWaitError`` is translated in both, never swallowed.
"""

from __future__ import annotations

import asyncio
import mimetypes
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from telegram_assistant.chats.telethon_backend import (
    TelethonChatInspectBackend,
    _usernames,
)
from telegram_assistant.messages import media_probe
from telegram_assistant.messages.lookup import LookedUpMessage, has_login
from telegram_assistant.messages.service import RecentMessage
from telegram_assistant.observability.logging import get_logger
from telegram_assistant.telegram_client.entities import (
    _is_entity_not_found_error,
    call_with_chat_peer_fallback,
    resolve_chat_input_entity,
)
from telegram_assistant.telegram_client.errors import (
    classify_account_safety_error,
    translate_rpc_error,
)

_log = get_logger(__name__)

if TYPE_CHECKING:
    from telegram_assistant.messages.media_download import (
        DownloadedMedia,
        MediaInfo,
    )
    from telegram_assistant.messages.rich_markdown import RichFile


def _media_summary(media: Any) -> str:
    """Return a short ``[type]`` summary for a media-only message."""
    if media is None:
        return ""
    name = type(media).__name__
    # Strip the common Telethon ``MessageMedia`` prefix for a tidy label
    # (``MessageMediaPhoto`` → ``photo``); fall back to the raw class name.
    if name.startswith("MessageMedia"):
        name = name[len("MessageMedia") :]
    return f"[{name.lower() or 'media'}]"


#: Appended to an article whose full body could not be fetched, so a reader of
#: the plain ``text`` sees it is cut short even without the ``rich_partial`` key.
RICH_PARTIAL_MARKER = "[…truncated: only the article preview could be read]"


async def _fetch_full_rich_message(client: Any, peer: Any, msg_id: int) -> Any | None:
    """Fetch an article's full body through ``messages.getRichMessage``.

    ``Message.rich_message`` on a long article arrives with ``part=True`` — a
    preview carrying only its first blocks; the whole body is a separate RPC.
    Returns the full ``RichMessage``, or ``None`` when the fetch fails or the
    reply carries none, in which case the caller renders the preview and flags
    it. A ``FloodWaitError`` is **not** swallowed: it propagates (translated by
    the caller's ``except``) so the throttle pauses the read instead of
    silently degrading every article to its preview.
    """
    from telegram_assistant.messages.rich_render import is_rich_message

    try:
        from telethon.tl.functions.messages import GetRichMessageRequest
    except ImportError:  # pragma: no cover - Telethon predating layer 227
        return None
    try:
        result = await client(GetRichMessageRequest(peer=peer, id=msg_id))
    except Exception as exc:
        if (
            type(exc).__name__
            in {
                "FloodWaitError",
                "FloodPremiumWaitError",
                "SlowModeWaitError",
                "PacedFloodWaitError",
            }
            or classify_account_safety_error(exc) is not None
        ):
            raise
        _log.warning(
            "rich message full body unavailable, rendering the preview",
            message_id=msg_id,
            reason=type(exc).__name__,
        )
        return None
    for message in getattr(result, "messages", None) or ():
        if int(getattr(message, "id", 0) or 0) != msg_id:
            continue
        rich = getattr(message, "rich_message", None)
        if is_rich_message(rich):
            return rich
    return None


async def _message_text(client: Any, peer: Any, msg: Any) -> tuple[str, bool, bool]:
    """Return ``(text, rich, rich_partial)`` for one read-side message.

    Plain messages keep the exact pre-existing mapping (``message``, else a
    ``[type]`` media summary). A rich message (an *article*) has an empty
    ``message`` and no ``media`` — its body is ``msg.rich_message`` — so it is
    rendered back to rich markdown; a ``part=True`` preview is first replaced
    by the full body (one ``messages.getRichMessage`` per truncated article).
    """
    from telegram_assistant.messages.rich_render import (
        is_rich_message,
        render_rich_message,
    )

    text = getattr(msg, "message", "") or ""
    if text:
        return text, False, False
    rich = getattr(msg, "rich_message", None)
    if is_rich_message(rich):
        partial = False
        if getattr(rich, "part", False):
            full = await _fetch_full_rich_message(
                client, peer, int(getattr(msg, "id", 0) or 0)
            )
            if full is not None:
                rich = full
            else:
                partial = True
        rendered = render_rich_message(rich)
        if partial:
            rendered = f"{rendered}\n\n{RICH_PARTIAL_MARKER}" if rendered else RICH_PARTIAL_MARKER
        return rendered, True, partial
    media = getattr(msg, "media", None)
    if media is not None:
        return _media_summary(media), False, False
    return "", False, False


class TelethonMessageReadBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`MessageReadBackend`."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def get_recent_messages(
        self, *, chat_id: int, limit: int = 5
    ) -> list[RecentMessage]:
        try:
            channel = await resolve_chat_input_entity(self._client, chat_id)
            out: list[RecentMessage] = []
            async for msg in self._client.iter_messages(channel, limit=limit):
                sender = getattr(msg, "sender", None)
                username = (
                    getattr(sender, "username", None) if sender is not None else None
                )
                reply_to = getattr(msg, "reply_to_msg_id", None)
                date = getattr(msg, "date", None)
                text, rich, rich_partial = await _message_text(
                    self._client, channel, msg
                )
                out.append(
                    RecentMessage(
                        id=int(getattr(msg, "id", 0)),
                        sender=username,
                        date=date.isoformat() if date is not None else None,
                        reply_to=int(reply_to) if reply_to else None,
                        text=text,
                        rich=rich,
                        rich_partial=rich_partial,
                    )
                )
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return out


def _attach_partial_sent_ids(
    exc: BaseException, partial_sent_ids: list[int]
) -> BaseException:
    """Attach ``partial_sent_ids`` onto ``exc``, wrapping only if attributes are read-only."""
    ids = list(partial_sent_ids)
    if not ids:
        return exc
    try:
        exc.partial_sent_ids = ids  # type: ignore[attr-defined]
        return exc
    except (AttributeError, TypeError):
        wrapped = RuntimeError(str(exc) or type(exc).__name__)
        wrapped.partial_sent_ids = ids  # type: ignore[attr-defined]
        return wrapped


def _telethon_parse_mode(parse_mode: str) -> str | None:
    """Map the domain ``parse_mode`` to Telethon's: ``plain`` is an explicit ``None``.

    Omitting the argument would leave the client default (markdown) in charge.
    """
    return None if parse_mode == "plain" else parse_mode


def _message_id(sent: Any) -> int:
    """Return the integer id of a single Telethon ``Message`` result."""
    raw_id = sent.id
    msg_id = int(raw_id)
    if msg_id <= 0:
        raise ValueError(f"Telethon returned invalid message id: {raw_id!r}")
    return msg_id


def _message_ids(sent: Any) -> int | list[int]:
    """Normalise a Telethon send result into one id or a list of ids.

    ``send_message`` returns a single ``Message``. ``send_file`` returns a
    single ``Message`` for one attachment and a ``list[Message]`` (an album)
    for several. The service layer turns a list into the album result shape.
    """
    if isinstance(sent, (list, tuple)):
        return [_message_id(m) for m in sent]
    return _message_id(sent)


def _forwarded_message_ids(sent: Any, source_message_ids: tuple[int, ...]) -> list[int]:
    """Normalise Telethon forward results and reject missing placeholders."""
    messages = list(sent) if isinstance(sent, (list, tuple)) else [sent]
    if len(messages) != len(source_message_ids):
        raise ValueError(
            "Telethon returned "
            f"{len(messages)} forwarded messages for "
            f"{len(source_message_ids)} source message ids"
        )

    forwarded: list[int] = []
    missing_sources: list[int] = []
    for source_id, message in zip(source_message_ids, messages, strict=True):
        if message is None:
            missing_sources.append(source_id)
            continue
        forwarded.append(_message_id(message))

    if missing_sources:
        raise ValueError(
            "source message ids without forwarded result: "
            f"{missing_sources}; forwarded target ids: {forwarded}"
        )
    return forwarded


def _import_rich_markdown_type() -> Any:
    """Return ``InputRichMessageMarkdown``, or ``None`` on an older Telethon.

    The rich-message constructor arrived in Telethon 1.44 (layer 227). Probing
    for it here — rather than importing at module level — keeps the whole
    adapter importable on an older build so only a rich send fails, and it
    fails with a version hint instead of an ImportError at startup.
    """
    from telethon.tl import types

    return getattr(types, "InputRichMessageMarkdown", None)


def _import_rich_file_types() -> tuple[Any, Any] | None:
    """Return ``(InputRichFilePhoto, InputRichFileDocument)``, or ``None``.

    Same version-tolerant probe as :func:`_import_rich_markdown_type` and for
    the same reason: the pair arrived with layer 227, and an older Telethon must
    fail only the send that needs them, with a version hint.
    """
    from telethon.tl import types

    photo = getattr(types, "InputRichFilePhoto", None)
    document = getattr(types, "InputRichFileDocument", None)
    if photo is None or document is None:
        return None
    return photo, document


#: Telegram's rejections when the chat forbids the media an article carries.
#: A rich send is all-or-nothing — there is no media-less half to fall back to
#: — so these are reported as-is, naming the chat, rather than retried plain.
_MEDIA_RIGHTS_ERRORS = frozenset(
    {
        "ChatSendMediaForbiddenError",
        "ChatSendPhotosForbiddenError",
        "ChatSendVideosForbiddenError",
        "ChatSendDocsForbiddenError",
        "ChatSendAudiosForbiddenError",
        "ChatSendGifsForbiddenError",
        "ChatSendVoicesForbiddenError",
    }
)

#: Telethon only generates a named class for the errors in its bundled list, and
#: ``CHAT_SEND_DOCS_FORBIDDEN`` / ``CHAT_SEND_AUDIOS_FORBIDDEN`` are not in the
#: 1.44 list — they arrive as a bare ``ForbiddenError`` whose class name matches
#: nothing above. Those two cover exactly the kinds local uploads added (a video
#: and a ``.gif`` are documents, and ``tg://audio`` is an audio document), so the
#: raw RPC string is checked as well: without it the send that this feature made
#: possible is the one that misses the rights mapping.
_MEDIA_RIGHTS_RPC_RE = re.compile(r"^CHAT_SEND_[A-Z]+_FORBIDDEN$")


def _translate_rich_send_error(exc: BaseException, *, chat_id: int) -> BaseException:
    """Translate a rich-send RPC error, media rights first, then FLOOD_WAIT.

    ``RichMediaForbidden`` is a ``ValueError``, so every surface's existing
    400 / exit-2 path carries the message — the operator needs to read "this
    chat forbids media", not a bare 500. An over-long media caption is a
    ``ValueError`` too, but deliberately *not* a rights error: telling an
    operator whose caption is a few characters long that the chat forbids media
    sends them to check admin rights instead of shortening the caption.
    """
    from telegram_assistant.messages.service import RichMediaForbidden

    name = type(exc).__name__
    rpc_code = getattr(exc, "message", None)
    if name in _MEDIA_RIGHTS_ERRORS or (
        isinstance(rpc_code, str) and _MEDIA_RIGHTS_RPC_RE.match(rpc_code)
    ):
        return RichMediaForbidden(
            f"chat {chat_id} does not allow the media in this rich message: "
            f"{name}: {exc}"
        )
    if name == "MediaCaptionTooLongError":
        return ValueError(
            f"a media caption in this rich message is too long: {name}: {exc}"
        )
    return translate_rpc_error(exc)


def _document_attributes(
    path: str,
    kind: str,
    *,
    probe: media_probe.MediaProbe | None,
    animated: bool = False,
    file_name: str | None = None,
    log_path: str | None = None,
    title: str | None = None,
) -> tuple[list[Any], str]:
    """Build the ``InputMediaUploadedDocument`` attributes for one uploaded file.

    Shared by rich-article uploads and plain ``--file`` audio sends (see
    :meth:`TelethonMessageBackend._prepare_plain_files`). *title* sets
    ``DocumentAttributeAudio.title`` for ``kind == "audio"``.

    This is the single place a video/audio/animation attribute is built.
    Telethon's ``utils.get_attributes()`` is still asked, but only for the
    filename attribute and the mime type: without a metadata library it returns
    a stub ``DocumentAttributeVideo(duration=0, w=1, h=1)`` for every mp4 and no
    ``DocumentAttributeAudio`` at all. Telegram repairs the metadata server-side
    for smaller uploads only (measured live: fine up to 6.30 MB, still stubbed
    from 12.72 MB up), and a client that receives 1x1 with no duration draws an
    empty rectangle.

    *probe* is supplied by the caller so one ``ffprobe`` run serves both this
    and the thumbnail. ``None`` means the probe failed: the pre-probe behaviour
    is kept — the stub for video, ``duration=0`` for audio, which is what makes
    ``tg://audio`` resolve at all — and a warning names the file.

    *animated* marks the document as an animation. It is driven by the source
    file being a ``.gif``, not by the mime type: by the time this runs the
    upload is already the converted mp4. *file_name* overrides the name derived
    from that temp file so the article shows the author's own name.

    *path* is what actually gets probed and uploaded — for a converted ``.gif``
    that is the temp mp4. *log_path* is the identity a warning names; it
    defaults to *path* but the caller passes the author's original file so a
    converted gif's probe failure is still traceable back to ``loop.gif``
    rather than a temp file that is gone by the time anyone reads the log.
    """
    from telethon import utils
    from telethon.tl import types

    if log_path is None:
        log_path = path
    raw_attributes, mime_type = utils.get_attributes(path)
    attributes = list(raw_attributes)
    if kind == "video":
        if probe is None:
            reason = "no_probe"
        elif not probe.has_video:
            reason = "no_video_stream"
        elif not (probe.width and probe.height):
            reason = "no_dimensions"
        else:
            reason = None
        if reason is None:
            attributes = [
                attr
                for attr in attributes
                if not isinstance(attr, types.DocumentAttributeVideo)
            ]
            attributes.append(
                types.DocumentAttributeVideo(
                    duration=round(probe.duration),
                    w=probe.width,
                    h=probe.height,
                    supports_streaming=True,
                )
            )
        else:
            _log.warning(
                "rich media video metadata unavailable, sending stub attributes",
                path=log_path,
                reason=reason,
            )
    elif kind == "audio":
        if probe is not None:
            attributes = [
                attr
                for attr in attributes
                if not isinstance(attr, types.DocumentAttributeAudio)
            ]
            attributes.append(
                types.DocumentAttributeAudio(
                    duration=round(probe.duration), title=title
                )
            )
        else:
            _log.warning(
                "rich media audio metadata unavailable, sending stub attributes",
                path=log_path,
                reason="no_probe",
            )
            if not any(
                isinstance(attr, types.DocumentAttributeAudio) for attr in attributes
            ):
                attributes.append(
                    types.DocumentAttributeAudio(duration=0, title=title)
                )
    if animated and not any(
        isinstance(attr, types.DocumentAttributeAnimated) for attr in attributes
    ):
        attributes.append(types.DocumentAttributeAnimated())
    if file_name is not None:
        attributes = [
            attr
            for attr in attributes
            if not isinstance(attr, types.DocumentAttributeFilename)
        ]
        attributes.append(types.DocumentAttributeFilename(file_name=file_name))
    return attributes, mime_type


def _extract_rich_message_id(result: Any, *, random_id: int | None = None) -> int | None:
    """Find the sent message's id in the raw ``messages.sendMessage`` result.

    ``UpdateMessageID`` is the reliable source — the spike saw it for both
    private and channel peers — with the ``UpdateNew*Message`` variants as a
    fallback for envelopes that omit it.

    An ``Updates`` container may carry updates unrelated to *this* request, so
    an ``UpdateMessageID`` is picked by the request's own ``random_id``
    (Telethon's own sender keys strictly on it). A *keyed* update that names a
    different ``random_id`` is another request's and is never used as a
    fallback: its id would be reported as ours and recorded in the
    ``SentMessageRegistry``, handing this session edit/delete rights over a
    message it did not send. An unkeyed entry — or any entry at all when this
    request's ``random_id`` could not be read — is still better than reporting a
    delivered article as failed.

    Telegram pairs each ``UpdateMessageID`` with the ``UpdateNew*Message`` for
    the *same* message, so the id of a foreign-keyed ``UpdateMessageID`` is
    excluded from the ``UpdateNew*Message`` scan too — otherwise the fallback
    would hand back the very id the ``random_id`` check just refused. Any other
    ``UpdateNew*Message`` may still be ours (our own ``UpdateMessageID`` could
    be missing from the envelope), so it is not a blanket refusal.

    The envelope itself varies: the spike saw a full ``Updates``, but the same
    request also answers with ``UpdateShort`` (one update under ``.update``)
    and with ``UpdateShortSentMessage``, which carries the new id on itself and
    no update list at all. Telethon's own high-level sender special-cases both,
    and this path bypasses it — missing them would report a *delivered* article
    as a failed send and lock the idempotency key on a terminal state. The bare
    ``result.id`` read is gated on that one type name: ``UpdateShortMessage`` and
    ``UpdateShortChatMessage`` are *incoming*-message envelopes that also carry
    an ``id``, and it belongs to someone else's message (Telethon's own
    extractor returns nothing for them for the same reason).
    """
    updates = getattr(result, "updates", None)
    if isinstance(updates, list):
        candidates = updates
    else:
        single = getattr(result, "update", None)
        candidates = [single] if single is not None else [result]
    message_ids = [
        (getattr(update, "random_id", None), getattr(update, "id", None))
        for update in candidates
        if type(update).__name__ == "UpdateMessageID"
    ]
    foreign_ids: set[int] = set()
    if random_id is not None:
        for update_random_id, message_id in message_ids:
            if message_id is None:
                continue
            if update_random_id == random_id:
                return int(message_id)
            if update_random_id is not None:
                foreign_ids.add(int(message_id))
    for update_random_id, message_id in message_ids:
        if random_id is not None and update_random_id is not None:
            # Keyed, and not ours — belongs to another request in the same
            # container. Fall through to the UpdateNew*Message scan instead.
            continue
        if message_id is not None:
            return int(message_id)
    for update in candidates:
        # ``UpdateNewScheduledMessage`` is the scheduled-send counterpart;
        # Telethon's own extractor handles all three.
        if type(update).__name__ in (
            "UpdateNewMessage",
            "UpdateNewChannelMessage",
            "UpdateNewScheduledMessage",
        ):
            message_id = getattr(getattr(update, "message", None), "id", None)
            if message_id is not None and int(message_id) not in foreign_ids:
                return int(message_id)
    # ``UpdateShortSentMessage``: no updates, no nested message — just the id.
    if type(result).__name__ == "UpdateShortSentMessage":
        own_id = getattr(result, "id", None)
        if isinstance(own_id, int) and own_id > 0:
            return own_id
    return None


def _extract_sent_media_id(result: Any, *, random_id: int | None = None) -> int:
    """Extract the sent message id from a raw ``messages.SendMediaRequest`` result."""
    msg_id = _extract_rich_message_id(result, random_id=random_id)
    if msg_id is not None and msg_id > 0:
        return msg_id
    raw_id = getattr(result, "id", None)
    if isinstance(raw_id, int) and raw_id > 0:
        return raw_id
    raise ValueError(
        f"SendMediaRequest returned no message id in {type(result).__name__}"
    )


def _extract_multi_media_ids(result: Any, *, random_ids: list[int]) -> list[int]:
    """Extract ordered message ids from a raw ``messages.SendMultiMediaRequest`` result."""
    if isinstance(result, (list, tuple)):
        return [_message_id(m) for m in result]
    updates = getattr(result, "updates", None)
    if isinstance(updates, list):
        candidates = updates
    else:
        single = getattr(result, "update", None)
        candidates = [single] if single is not None else [result]

    id_by_random: dict[int, int] = {}
    ordered_update_ids: list[int] = []
    for update in candidates:
        if type(update).__name__ == "UpdateMessageID":
            uid = getattr(update, "id", None)
            rid = getattr(update, "random_id", None)
            if uid is not None:
                int_uid = int(uid)
                ordered_update_ids.append(int_uid)
                if rid is not None:
                    id_by_random[int(rid)] = int_uid

    if random_ids and all(rid in id_by_random for rid in random_ids):
        return [id_by_random[rid] for rid in random_ids]
    if ordered_update_ids:
        return ordered_update_ids

    msg_ids: list[int] = []
    for update in candidates:
        if type(update).__name__ in (
            "UpdateNewMessage",
            "UpdateNewChannelMessage",
            "UpdateNewScheduledMessage",
        ):
            mid = getattr(getattr(update, "message", None), "id", None)
            if mid is not None:
                msg_ids.append(int(mid))
    if msg_ids:
        return msg_ids
    raise ValueError(
        f"SendMultiMediaRequest returned no message ids in {type(result).__name__}"
    )


class TelethonMessageBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`MessageBackend`.

    Handles text-only sends via ``send_message`` and attachment sends (single
    file or album) via ``send_file``. ``schedule_at`` defers delivery; ``text``
    doubles as the caption when attachments are present and may be empty for a
    media-only send. ``FloodWaitError`` is translated so the worker queue can
    pause-and-retry instead of marking the operation as a generic failure.

    A ``rich_markdown`` send (Telegram article) takes a separate path: the
    high-level ``client.send_message`` has no ``rich_message`` parameter, so it
    issues the raw ``messages.SendMessageRequest`` with an
    ``InputRichMessageMarkdown`` body. The server parses the markdown; nothing
    is validated or rewritten here beyond the domain-level checks.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        topic_id: int | None = None,
        files: tuple[str, ...] = (),
        schedule_at: datetime | None = None,
        reply_to_message_id: int | None = None,
        rich_markdown: str | None = None,
        rich_files: tuple[RichFile, ...] = (),
        parse_mode: str | None = None,
        silent: bool = False,
        link_preview: bool = True,
        voice_note: bool = False,
        video_note: bool = False,
        force_document: bool = False,
        spoiler: bool = False,
        invert_media: bool = False,
    ) -> int | list[int]:
        files = tuple(files)
        rich_files = tuple(rich_files)
        # ``reply_to`` carries either an explicit reply target or, in a forum,
        # the topic root. An explicit ``reply_to_message_id`` wins: replying to
        # a message inside a topic keeps the reply threaded in that topic.
        reply_to = (
            reply_to_message_id if reply_to_message_id is not None else topic_id
        )
        if rich_markdown is not None:
            if files:
                raise ValueError(
                    "rich_markdown cannot be combined with file attachments"
                )
            return await self._send_rich_message(
                chat_id=chat_id,
                rich_markdown=rich_markdown,
                rich_files=rich_files,
                topic_id=topic_id,
                schedule_at=schedule_at,
                reply_to_message_id=reply_to_message_id,
                silent=silent,
            )
        if rich_files:
            # The ids are only meaningful to the markdown that names them, so a
            # plain send with uploads attached is a caller bug, not something to
            # silently drop.
            raise ValueError("rich_files requires rich_markdown")
        temp_paths: list[Path] = []
        try:
            if files:
                if invert_media or (spoiler and (force_document or len(files) > 1)):
                    return await self._send_media_with_tl(
                        chat_id=chat_id,
                        text=text,
                        files=files,
                        topic_id=topic_id,
                        reply_to_message_id=reply_to_message_id,
                        schedule_at=schedule_at,
                        parse_mode=parse_mode,
                        silent=silent,
                        voice_note=voice_note,
                        video_note=video_note,
                        force_document=force_document,
                        spoiler=spoiler,
                        invert_media=invert_media,
                        temp_paths=temp_paths,
                    )
                kwargs: dict[str, Any] = {
                    # An empty caption must be ``None`` so Telethon doesn't send
                    # a stray empty-text message alongside the media.
                    "caption": text or None,
                }
                if reply_to is not None:
                    kwargs["reply_to"] = reply_to
                if schedule_at is not None:
                    kwargs["schedule"] = schedule_at
                if parse_mode is not None:
                    kwargs["parse_mode"] = _telethon_parse_mode(parse_mode)
                if silent:
                    kwargs["silent"] = True
                if force_document:
                    kwargs["force_document"] = True
                    prepared_files: Any = list(files)
                elif voice_note:
                    prepared_files = await self._prepare_voice_note(
                        files[0], temp_paths=temp_paths
                    )
                    kwargs["voice_note"] = True
                elif video_note:
                    prepared_files = await self._prepare_video_note(
                        files[0], spoiler=spoiler
                    )
                    kwargs["video_note"] = True
                elif spoiler:
                    # Pass a single InputMedia (NOT wrapped in a list) so Telethon
                    # calls SendMediaRequest directly instead of _send_album,
                    # which would strip spoiler=True in Telethon 1.46.
                    prepared_files = (await self._prepare_spoiler_files(files))[0]
                else:
                    prepared_files = await self._prepare_plain_files(files)
                max_album_items = 10
                if (
                    isinstance(prepared_files, list)
                    and len(prepared_files) > max_album_items
                ):
                    all_sent_ids: list[int] = []
                    try:
                        for chunk_start in range(
                            0, len(prepared_files), max_album_items
                        ):
                            chunk = prepared_files[
                                chunk_start : chunk_start + max_album_items
                            ]
                            chunk_kwargs = dict(kwargs)
                            if chunk_start > 0:
                                chunk_kwargs["caption"] = None
                            chunk_arg: Any = chunk[0] if len(chunk) == 1 else chunk
                            sent_chunk = await call_with_chat_peer_fallback(
                                self._client,
                                chat_id,
                                lambda target, ca=chunk_arg, kw=chunk_kwargs: self._client.send_file(
                                    target,
                                    ca,
                                    **kw,
                                ),
                            )
                            chunk_ids = _message_ids(sent_chunk)
                            if isinstance(chunk_ids, list):
                                all_sent_ids.extend(chunk_ids)
                            else:
                                all_sent_ids.append(chunk_ids)
                    except Exception as exc:
                        translated = translate_rpc_error(exc)
                        if all_sent_ids:
                            translated = _attach_partial_sent_ids(
                                translated, all_sent_ids
                            )
                        if translated is not exc:
                            raise translated from exc
                        raise
                    return all_sent_ids
                sent = await call_with_chat_peer_fallback(
                    self._client,
                    chat_id,
                    lambda target: self._client.send_file(
                        target,
                        prepared_files,
                        **kwargs,
                    ),
                )
            else:
                kwargs = {}
                if reply_to is not None:
                    kwargs["reply_to"] = reply_to
                if schedule_at is not None:
                    kwargs["schedule"] = schedule_at
                if parse_mode is not None:
                    kwargs["parse_mode"] = _telethon_parse_mode(parse_mode)
                if silent:
                    kwargs["silent"] = True
                if link_preview is False:
                    kwargs["link_preview"] = False
                sent = await call_with_chat_peer_fallback(
                    self._client,
                    chat_id,
                    lambda target: self._client.send_message(target, text, **kwargs),
                )
        except Exception as exc:
            translated = translate_rpc_error(exc)
            partial_ids = getattr(exc, "partial_sent_ids", None)
            if partial_ids and not getattr(translated, "partial_sent_ids", None):
                translated = _attach_partial_sent_ids(translated, list(partial_ids))
            if translated is not exc:
                raise translated from exc
            raise
        finally:
            for tmp in temp_paths:
                tmp.unlink(missing_ok=True)
        return _message_ids(sent)

    async def _parse_caption(
        self, text: str, parse_mode: str | None
    ) -> tuple[str, list[Any] | None]:
        """Parse caption text and formatting entities respecting ``parse_mode``."""
        if not text:
            return "", None
        if parse_mode == "plain":
            return text, None
        effective_parse_mode = (
            parse_mode
            if parse_mode is not None
            else getattr(self._client, "parse_mode", None)
        )
        if not effective_parse_mode:
            return text, None
        parse_fn = getattr(self._client, "_parse_message_text", None)
        if callable(parse_fn):
            parsed, entities = await parse_fn(text, effective_parse_mode)
            return str(parsed), list(entities) if entities else None
        from telethon import utils

        parser = utils.sanitize_parse_mode(effective_parse_mode)
        if not parser:
            return text, None
        parsed, entities = parser.parse(text)
        return str(parsed), list(entities) if entities else None

    async def _build_uploaded_media(
        self,
        path: str,
        *,
        spoiler: bool,
        force_document: bool,
        voice_note: bool,
        video_note: bool,
        temp_paths: list[Path],
    ) -> Any:
        """Upload ``path`` and build a TL ``InputMediaUploaded*`` object."""
        from telethon import utils
        from telethon.tl import types

        if voice_note:
            if not (isinstance(path, str) and Path(path).is_file()):
                file_to_media = getattr(self._client, "_file_to_media", None)
                if callable(file_to_media):
                    _, media, _ = await file_to_media(path, voice_note=True)
                    return media
            return await self._prepare_voice_note(path, temp_paths=temp_paths)
        if video_note:
            if not (isinstance(path, str) and Path(path).is_file()):
                file_to_media = getattr(self._client, "_file_to_media", None)
                if callable(file_to_media):
                    _, media, _ = await file_to_media(path, video_note=True)
                    if spoiler and hasattr(media, "spoiler"):
                        media.spoiler = True
                    return media
            return await self._prepare_video_note(
                path, spoiler=spoiler, force_upload=True
            )
        handle = await self._client.upload_file(path)
        is_local = isinstance(path, str) and Path(path).is_file()
        if not force_document and utils.is_image(path):
            return types.InputMediaUploadedPhoto(
                file=handle,
                spoiler=True if spoiler else None,
            )
        if force_document:
            attributes: list[Any] = [
                types.DocumentAttributeFilename(file_name=Path(path).name)
            ]
            mime_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
            thumb = None
        else:
            probe = (
                await asyncio.to_thread(media_probe.probe_media, path)
                if is_local
                else None
            )
            kind = (
                "video"
                if utils.is_video(path)
                else ("audio" if utils.is_audio(path) else "document")
            )
            if kind in ("video", "audio"):
                attributes, mime_type = _document_attributes(
                    path,
                    kind,
                    probe=probe,
                    title=Path(path).stem if kind == "audio" else None,
                )
            else:
                attributes = [
                    types.DocumentAttributeFilename(file_name=Path(path).name)
                ]
                mime_type = (
                    mimetypes.guess_type(path)[0] or "application/octet-stream"
                )
            thumb = None
            if is_local and kind == "video":
                thumb = await self._upload_video_thumbnail(
                    path=path, duration=probe.duration or 0.0 if probe else 0.0
                )
            elif is_local and kind == "audio" and probe is not None and probe.has_cover_art:
                thumb = await self._upload_audio_cover_art(path=path)
        return types.InputMediaUploadedDocument(
            file=handle,
            mime_type=mime_type,
            attributes=attributes,
            thumb=thumb,
            force_file=True if force_document else None,
            spoiler=True if spoiler else None,
        )

    async def _send_media_with_tl(
        self,
        *,
        chat_id: int,
        text: str,
        files: tuple[str, ...],
        topic_id: int | None,
        reply_to_message_id: int | None,
        schedule_at: datetime | None,
        parse_mode: str | None,
        silent: bool,
        voice_note: bool,
        video_note: bool,
        force_document: bool,
        spoiler: bool,
        invert_media: bool,
        temp_paths: list[Path],
    ) -> int | list[int]:
        """Send single media or album directly via TL ``SendMediaRequest`` / ``SendMultiMediaRequest``.

        Telethon 1.46's high-level ``send_file`` ignores ``invert_media`` and
        strips ``spoiler`` inside ``_send_album``. Calling the raw TL requests
        preserves both flags faithfully for single items and albums alike.
        """
        from telethon import utils
        from telethon.tl import functions, types

        peer = await resolve_chat_input_entity(self._client, chat_id)
        caption_text, msg_entities = await self._parse_caption(text, parse_mode)

        reply_to_obj: Any = None
        if reply_to_message_id is not None:
            reply_to_obj = types.InputReplyToMessage(
                reply_to_msg_id=reply_to_message_id, top_msg_id=topic_id
            )
        elif topic_id is not None:
            reply_to_obj = types.InputReplyToMessage(reply_to_msg_id=topic_id)

        if len(files) == 1:
            media = await self._build_uploaded_media(
                files[0],
                spoiler=spoiler,
                force_document=force_document,
                voice_note=voice_note,
                video_note=video_note,
                temp_paths=temp_paths,
            )
            send_req = functions.messages.SendMediaRequest(
                peer=peer,
                media=media,
                message=caption_text,
                entities=msg_entities,
                silent=silent or None,
                invert_media=invert_media or None,
                reply_to=reply_to_obj,
                schedule_date=schedule_at,
            )
            result = await self._client(send_req)
            return _extract_sent_media_id(
                result, random_id=getattr(send_req, "random_id", None)
            )

        # Telegram's SendMultiMediaRequest caps each album at 10 items. Split
        # larger batches into chunks of at most 10 (matching standard Telegram /
        # Telethon album splitting), placing the caption only on the first item
        # of the first chunk and sending any trailing 1-item chunk via
        # SendMediaRequest.
        max_album_items = 10
        all_sent_ids: list[int] = []
        try:
            for chunk_start in range(0, len(files), max_album_items):
                chunk = files[chunk_start : chunk_start + max_album_items]
                is_first_chunk = chunk_start == 0
                if len(chunk) == 1:
                    media = await self._build_uploaded_media(
                        chunk[0],
                        spoiler=spoiler,
                        force_document=force_document,
                        voice_note=False,
                        video_note=False,
                        temp_paths=temp_paths,
                    )
                    send_req = functions.messages.SendMediaRequest(
                        peer=peer,
                        media=media,
                        message=caption_text if is_first_chunk else "",
                        entities=msg_entities if is_first_chunk else None,
                        silent=silent or None,
                        invert_media=invert_media or None,
                        reply_to=reply_to_obj,
                        schedule_date=schedule_at,
                    )
                    result = await self._client(send_req)
                    all_sent_ids.append(
                        _extract_sent_media_id(
                            result, random_id=getattr(send_req, "random_id", None)
                        )
                    )
                    continue

                items: list[Any] = []
                random_ids: list[int] = []
                for idx, path in enumerate(chunk):
                    uploaded_media = await self._build_uploaded_media(
                        path,
                        spoiler=spoiler,
                        force_document=force_document,
                        voice_note=False,
                        video_note=False,
                        temp_paths=temp_paths,
                    )
                    uploaded_res = await self._client(
                        functions.messages.UploadMediaRequest(
                            peer=peer, media=uploaded_media
                        )
                    )
                    fm = utils.get_input_media(uploaded_res)
                    if spoiler:
                        fm.spoiler = True
                    single = types.InputSingleMedia(
                        media=fm,
                        message=caption_text if (is_first_chunk and idx == 0) else "",
                        entities=msg_entities if (is_first_chunk and idx == 0) else None,
                    )
                    items.append(single)
                    rid = getattr(single, "random_id", None)
                    if rid is not None:
                        random_ids.append(int(rid))

                multi_req = functions.messages.SendMultiMediaRequest(
                    peer=peer,
                    multi_media=items,
                    silent=silent or None,
                    invert_media=invert_media or None,
                    reply_to=reply_to_obj,
                    schedule_date=schedule_at,
                )
                result = await self._client(multi_req)
                all_sent_ids.extend(
                    _extract_multi_media_ids(result, random_ids=random_ids)
                )
        except Exception as exc:
            translated = translate_rpc_error(exc)
            if all_sent_ids:
                translated = _attach_partial_sent_ids(translated, all_sent_ids)
            if translated is not exc:
                raise translated from exc
            raise
        return all_sent_ids

    async def _prepare_voice_note(
        self, path: str, *, temp_paths: list[Path]
    ) -> Any:
        from telethon.tl import types

        if not (isinstance(path, str) and Path(path).is_file()):
            return path
        actual_path = path
        if Path(path).suffix.lower() not in (".ogg", ".oga", ".opus"):
            converted = await asyncio.to_thread(
                media_probe.convert_audio_to_voice_ogg, path
            )
            if converted is not None:
                temp_paths.append(converted)
                actual_path = str(converted)
        probe = await asyncio.to_thread(media_probe.probe_media, actual_path)
        duration = (
            max(1, int(round(probe.duration)))
            if probe is not None and probe.duration is not None and probe.duration > 0
            else 0
        )
        handle = await self._client.upload_file(actual_path)
        mime_type = "audio/ogg" if Path(actual_path).suffix.lower() in (".ogg", ".oga", ".opus") else (
            mimetypes.guess_type(actual_path)[0] or "audio/ogg"
        )
        return types.InputMediaUploadedDocument(
            file=handle,
            mime_type=mime_type,
            attributes=[types.DocumentAttributeAudio(duration=duration, voice=True)],
        )

    async def _prepare_video_note(
        self, path: str, *, spoiler: bool, force_upload: bool = False
    ) -> Any:
        from telethon.tl import types

        if not (isinstance(path, str) and Path(path).is_file()):
            return path
        if not spoiler and not force_upload:
            return path
        probe = await asyncio.to_thread(media_probe.probe_media, path)
        duration = float(probe.duration) if probe is not None and probe.duration else 0.0
        width = int(probe.width) if probe is not None and probe.width else 384
        height = int(probe.height) if probe is not None and probe.height else 384
        handle = await self._client.upload_file(path)
        thumb = await self._upload_video_thumbnail(path=path, duration=duration)
        return types.InputMediaUploadedDocument(
            file=handle,
            mime_type=mimetypes.guess_type(path)[0] or "video/mp4",
            attributes=[
                types.DocumentAttributeVideo(
                    duration=duration,
                    w=width,
                    h=height,
                    round_message=True,
                    supports_streaming=True,
                )
            ],
            thumb=thumb,
            spoiler=True if spoiler else None,
        )

    async def _prepare_spoiler_files(self, files: tuple[str, ...]) -> list[Any]:
        from telethon import utils
        from telethon.tl import types

        prepared: list[Any] = []
        for path in files:
            if not (isinstance(path, str) and Path(path).is_file()):
                prepared.append(path)
                continue
            handle = await self._client.upload_file(path)
            if utils.is_image(path):
                prepared.append(
                    types.InputMediaUploadedPhoto(file=handle, spoiler=True)
                )
                continue
            probe = await asyncio.to_thread(media_probe.probe_media, path)
            kind = "video" if utils.is_video(path) else ("audio" if utils.is_audio(path) else "document")
            if kind in ("video", "audio"):
                attributes, mime_type = _document_attributes(
                    path, kind, probe=probe, title=Path(path).stem if kind == "audio" else None
                )
            else:
                attributes = [types.DocumentAttributeFilename(file_name=Path(path).name)]
                mime_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
            thumb = None
            if kind == "video":
                thumb = await self._upload_video_thumbnail(
                    path=path, duration=probe.duration or 0.0 if probe else 0.0
                )
            elif kind == "audio" and probe is not None and probe.has_cover_art:
                thumb = await self._upload_audio_cover_art(path=path)
            prepared.append(
                types.InputMediaUploadedDocument(
                    file=handle,
                    mime_type=mime_type,
                    attributes=attributes,
                    thumb=thumb,
                    spoiler=True,
                )
            )
        return prepared

    async def _prepare_plain_files(self, files: tuple[str, ...]) -> list[Any]:
        """Replace each local audio file with a pre-built uploaded document.

        Without ``hachoir`` Telethon's ``utils.get_attributes()`` returns only a
        ``DocumentAttributeFilename`` for an ``.mp3``, so the clients show a
        bare file — no player, no duration. ``send_file(attributes=…)`` would
        fix a single file but is ignored for albums (``_send_album`` never
        forwards it), so every audio file is uploaded here and handed to
        ``send_file`` as an ``InputMediaUploadedDocument`` carrying the
        ``DocumentAttributeAudio`` built from ``ffprobe`` — one path for both a
        single file and an album. A failed probe sends ``duration=0`` with a
        warning, exactly like the rich path. Non-audio files (photos, videos,
        documents) pass through untouched as paths.
        """
        from telethon import utils
        from telethon.tl import types

        prepared: list[Any] = []
        for path in files:
            if not (isinstance(path, str) and utils.is_audio(path) and Path(path).is_file()):
                prepared.append(path)
                continue
            probe = await asyncio.to_thread(media_probe.probe_media, path)
            attributes, mime_type = _document_attributes(
                path, "audio", probe=probe, title=Path(path).stem
            )
            handle = await self._client.upload_file(path)
            thumb = None
            if probe is not None and probe.has_cover_art:
                thumb = await self._upload_audio_cover_art(path=path)
            prepared.append(
                types.InputMediaUploadedDocument(
                    file=handle,
                    mime_type=mime_type,
                    attributes=attributes,
                    thumb=thumb,
                )
            )
        return prepared

    async def _upload_rich_files(
        self,
        *,
        peer: Any,
        chat_id: int,
        rich_files: tuple[RichFile, ...],
        photo_type: Any,
        document_type: Any,
    ) -> list[Any]:
        """Upload each file once and wrap it as an ``InputRichFile``.

        The order is the markdown's, and the ``id`` is the one already written
        into the body's ``tg://photo?id=…`` reference — the domain decided both,
        including the ``kind``, because the scheme and the upload shape must
        agree (a photo named through ``tg://video`` fails
        ``RICH_MESSAGE_VIDEO_INVALID``).
        """
        from telethon import utils
        from telethon.tl import functions, types

        uploaded: list[Any] = []
        for rich_file in rich_files:
            source = Path(rich_file.path)
            is_gif = rich_file.kind == "video" and source.suffix.lower() == ".gif"
            temp_path: Path | None = None
            try:
                if is_gif:
                    # Outside the RPC try/except below: a conversion failure is
                    # bad input, not a Telegram rights or FLOOD_WAIT problem.
                    temp_path = await asyncio.to_thread(
                        media_probe.convert_gif_to_mp4, source
                    )
                upload_path = str(temp_path) if temp_path is not None else rich_file.path
                try:
                    handle = await self._client.upload_file(upload_path)
                    if rich_file.kind == "photo":
                        media: Any = types.InputMediaUploadedPhoto(file=handle)
                    else:
                        probe = await asyncio.to_thread(
                            media_probe.probe_media, upload_path
                        )
                        attributes, mime_type = _document_attributes(
                            upload_path,
                            rich_file.kind,
                            probe=probe,
                            animated=is_gif,
                            file_name=f"{source.stem}.mp4" if is_gif else None,
                            log_path=rich_file.path,
                        )
                        thumb = None
                        if rich_file.kind == "video":
                            thumb = await self._upload_video_thumbnail(
                                path=upload_path,
                                duration=probe.duration if probe is not None else 0.0,
                                log_path=rich_file.path,
                            )
                        elif rich_file.kind == "audio" and (
                            probe is not None and probe.has_cover_art
                        ):
                            thumb = await self._upload_audio_cover_art(
                                path=upload_path, log_path=rich_file.path
                            )
                        media = types.InputMediaUploadedDocument(
                            file=handle,
                            mime_type=mime_type,
                            attributes=attributes,
                            thumb=thumb,
                        )
                    # uploadMedia binds the upload to the destination peer, which
                    # is also where a media-rights rejection surfaces first.
                    result = await self._client(
                        functions.messages.UploadMediaRequest(peer=peer, media=media)
                    )
                    _log.info(
                        "rich media uploaded",
                        path=rich_file.path,
                        kind=rich_file.kind,
                        file_id=rich_file.id,
                        size_bytes=source.stat().st_size if source.exists() else None,
                        converted=is_gif,
                    )
                except Exception as exc:
                    raise _translate_rich_send_error(exc, chat_id=chat_id) from exc
            finally:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
            if rich_file.kind == "photo":
                uploaded.append(
                    photo_type(
                        id=rich_file.id,
                        photo=utils.get_input_photo(getattr(result, "photo", result)),
                    )
                )
            else:
                uploaded.append(
                    document_type(
                        id=rich_file.id,
                        document=utils.get_input_document(
                            getattr(result, "document", result)
                        ),
                    )
                )
        return uploaded

    async def _upload_video_thumbnail(
        self, *, path: str, duration: float, log_path: str | None = None
    ) -> Any:
        """Return an uploaded preview frame for *path*, or ``None``.

        Telegram's clients draw an empty rectangle for a video with no
        thumbnail, and the server only generates one for smaller uploads. A
        failure here is never a send failure — the article goes out without a
        preview and the reason is logged.

        *path* is what actually gets probed for a frame — for a converted
        ``.gif`` that is the temp mp4. *log_path* is the identity a warning
        names; it defaults to *path* but the caller passes the author's
        original file so the log stays traceable after the temp file is gone.
        """
        if log_path is None:
            log_path = path
        thumb_bytes = await asyncio.to_thread(
            media_probe.extract_thumbnail, path, duration=duration
        )
        return await self._upload_thumbnail_bytes(thumb_bytes, log_path=log_path)

    async def _upload_audio_cover_art(
        self, *, path: str, log_path: str | None = None
    ) -> Any:
        """Return the audio file's embedded artwork as an uploaded thumbnail.

        Telegram does not re-read an upload's ID3 tags, so without this the
        clients show a blank disc beside a track whose cover every desktop
        player displays. The caller only reaches here when the probe saw an
        ``attached_pic`` stream, so a failure below is a real extraction
        problem rather than "this mp3 has no artwork", and — like a video
        preview — it is logged and never fails the send.
        """
        if log_path is None:
            log_path = path
        thumb_bytes = await asyncio.to_thread(media_probe.extract_cover_art, path)
        return await self._upload_thumbnail_bytes(thumb_bytes, log_path=log_path)

    async def _upload_thumbnail_bytes(
        self, thumb_bytes: bytes | None, *, log_path: str
    ) -> Any:
        """Upload preview bytes, or return ``None`` — a preview is never worth
        failing a send over, so both halves only log."""
        if not thumb_bytes:
            _log.warning("rich media thumbnail could not be generated", path=log_path)
            return None
        try:
            return await self._client.upload_file(thumb_bytes, file_name="thumb.jpg")
        except Exception as exc:  # noqa: BLE001 - a preview is never worth the send
            _log.warning(
                "rich media thumbnail upload failed", path=log_path, error=str(exc)
            )
            return None

    async def _send_rich_message(
        self,
        *,
        chat_id: int,
        rich_markdown: str,
        topic_id: int | None,
        schedule_at: datetime | None,
        reply_to_message_id: int | None,
        rich_files: tuple[RichFile, ...] = (),
        silent: bool = False,
    ) -> int:
        from telegram_assistant.messages.service import (
            MessageSendUnconfirmed,
            RichMessageUnsupported,
        )

        rich_type = _import_rich_markdown_type()
        if rich_type is None:
            # Not MessageSendFailed: that class means "a previous attempt with
            # this idempotency key failed" and the surfaces render it as 409
            # previous_attempt_failed / exit 2, which would point the operator at
            # a prior attempt instead of at the Telethon version.
            raise RichMessageUnsupported(
                "rich message send requires telethon>=1.44 (layer 227); "
                "the installed Telethon has no InputRichMessageMarkdown"
            )

        file_types = _import_rich_file_types() if rich_files else None
        if rich_files and file_types is None:
            # Same taxonomy as the markdown probe: a deployment problem, never
            # MessageSendFailed. Nothing has been uploaded at this point.
            raise RichMessageUnsupported(
                "rich message media requires telethon>=1.44 (layer 227); "
                "the installed Telethon has no "
                "InputRichFilePhoto/InputRichFileDocument"
            )

        from telethon.tl.functions.messages import SendMessageRequest
        from telethon.tl.types import InputReplyToMessage

        kwargs: dict[str, Any] = {}
        if reply_to_message_id is not None:
            # Replying inside a forum topic: the topic root rides along as
            # ``top_msg_id`` so the reply stays in the topic.
            kwargs["reply_to"] = InputReplyToMessage(
                reply_to_msg_id=reply_to_message_id, top_msg_id=topic_id
            )
        elif topic_id is not None:
            kwargs["reply_to"] = InputReplyToMessage(reply_to_msg_id=topic_id)
        if schedule_at is not None:
            kwargs["schedule_date"] = schedule_at
        if silent:
            kwargs["silent"] = True

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
        except Exception as exc:
            raise translate_rpc_error(exc) from exc

        rich_kwargs: dict[str, Any] = {}
        if rich_files:
            photo_type, document_type = file_types  # type: ignore[misc]
            # Only set when there is something to upload: a media-less article
            # must still send ``files=None``, the pre-media shape.
            rich_kwargs["files"] = await self._upload_rich_files(
                peer=peer,
                chat_id=chat_id,
                rich_files=rich_files,
                photo_type=photo_type,
                document_type=document_type,
            )

        try:
            # Built up front so ``random_id`` (auto-filled by the constructor) can
            # be matched against the ``UpdateMessageID`` in the response.
            send = SendMessageRequest(
                peer=peer,
                # A rich message carries its body in ``rich_message``;
                # ``message`` must be empty.
                message="",
                rich_message=rich_type(markdown=rich_markdown, **rich_kwargs),
                **kwargs,
            )
            result = await self._client(send)
        except Exception as exc:
            raise _translate_rich_send_error(exc, chat_id=chat_id) from exc

        message_id = _extract_rich_message_id(
            result, random_id=getattr(send, "random_id", None)
        )
        if message_id is None:
            # The request itself succeeded, so the article may well be in the
            # chat — the service quarantines this as ``needs_review`` instead of
            # a terminal ``failed`` that would invite a duplicate re-send.
            raise MessageSendUnconfirmed(
                "rich message send returned no message id in "
                f"{type(result).__name__}"
            )
        return message_id


class TelethonDeleteBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`DeleteBackend`.

    Resolves the peer then calls ``delete_messages(entity, ids, revoke=...)``.
    ``revoke=True`` (the default) deletes for everyone; ``revoke=False`` removes
    only the technical account's local copy. ``FloodWaitError`` is translated so
    the worker queue can pause-and-retry rather than mark a generic failure.
    Returns the count of requested ids (Telegram does not report a per-id
    success vector, so a non-erroring call is treated as all-affected).
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def delete_messages(
        self, *, chat_id: int, message_ids: tuple[int, ...], revoke: bool = True
    ) -> int:
        message_ids = tuple(message_ids)
        try:
            entity = await resolve_chat_input_entity(self._client, chat_id)
            await self._client.delete_messages(
                entity, list(message_ids), revoke=revoke
            )
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return len(message_ids)


_EDIT_REJECTION_REASONS = {
    "MessageAuthorRequiredError": "not_own_message",
    "MessageEditTimeExpiredError": "edit_window_expired",
    "MessageNotModifiedError": "not_modified",
}


class TelethonEditBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`EditBackend`.

    Resolves the peer then calls ``edit_message(entity, message_id, text)``.
    Telegram's edit restrictions — editing another user's message
    (``MessageAuthorRequiredError``), the ~48h edit window having expired
    (``MessageEditTimeExpiredError``), or the text being unchanged
    (``MessageNotModifiedError``) — are translated into
    :class:`MessageEditRejected` so surfaces map them to 4xx rather than 500.
    ``FloodWaitError`` is translated so the worker queue can pause-and-retry.
    Returns the (stable) edited message id.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def edit_message(
        self, *, chat_id: int, message_id: int, text: str
    ) -> int:
        from telegram_assistant.messages.editing import MessageEditRejected

        try:
            entity = await resolve_chat_input_entity(self._client, chat_id)
            await self._client.edit_message(entity, message_id, text)
        except Exception as exc:
            reason = _EDIT_REJECTION_REASONS.get(type(exc).__name__)
            if reason is not None:
                raise MessageEditRejected(str(exc), reason=reason) from exc
            raise translate_rpc_error(exc) from exc
        return message_id


class TelethonReactionBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`ReactionBackend`.

    Translates a set/clear into a ``messages.SendReaction`` RPC. Setting passes
    a single :class:`ReactionEmoji`; clearing passes an explicit empty reaction
    vector so Telegram removes any existing reaction. ``FloodWaitError`` is translated so
    the worker queue can pause-and-retry rather than mark a generic failure.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def set_reaction(
        self, *, chat_id: int, message_id: int, emoji: str | None
    ) -> None:
        from telethon.tl.functions.messages import SendReactionRequest
        from telethon.tl.types import ReactionEmoji

        reaction = [ReactionEmoji(emoticon=emoji)] if emoji is not None else []
        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            await self._client(
                SendReactionRequest(
                    peer=peer,
                    msg_id=message_id,
                    reaction=reaction,
                )
            )
        except Exception as exc:
            raise translate_rpc_error(exc) from exc


class TelethonPinBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`PinBackend`.

    Resolves the peer then calls ``pin_message`` / ``unpin_message``. ``silent``
    suppresses the pin service notification and ``pm_oneside`` pins only on the
    acting side of a private chat. ``unpin_message`` with ``message_id=None``
    unpins every pinned message. ``FloodWaitError`` is translated so the worker
    queue can pause-and-retry rather than mark a generic failure.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def pin_message(
        self, *, chat_id: int, message_id: int, silent: bool, pm_oneside: bool
    ) -> None:
        try:
            entity = await resolve_chat_input_entity(self._client, chat_id)
            await self._client.pin_message(
                entity,
                message_id,
                notify=not silent,
                pm_oneside=pm_oneside,
            )
        except Exception as exc:
            raise translate_rpc_error(exc) from exc

    async def unpin_message(
        self, *, chat_id: int, message_id: int | None
    ) -> None:
        try:
            entity = await resolve_chat_input_entity(self._client, chat_id)
            await self._client.unpin_message(entity, message_id)
        except Exception as exc:
            raise translate_rpc_error(exc) from exc


class TelethonMediaDownloadBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`MediaDownloadBackend`.

    ``probe_media`` fetches the message and reports its media metadata (name,
    size, MIME) via Telethon's ``message.file`` without transferring bytes;
    ``None`` is returned for a text-only or missing message. ``download_media``
    fetches the message then calls ``download_media(msg, file=target_path)`` and
    reports the actually-written path/size/MIME. ``FloodWaitError`` is translated
    so the worker queue can pause-and-retry rather than mark a generic failure.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _get_message(self, chat_id: int, message_id: int) -> Any:
        entity = await resolve_chat_input_entity(self._client, chat_id)
        return await self._client.get_messages(entity, ids=message_id)

    async def probe_media(
        self, *, chat_id: int, message_id: int
    ) -> MediaInfo | None:
        from telegram_assistant.messages.media_download import MediaInfo

        try:
            msg = await self._get_message(chat_id, message_id)
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        if msg is None or getattr(msg, "media", None) is None:
            return None
        file = getattr(msg, "file", None)
        return MediaInfo(
            filename=getattr(file, "name", None) if file is not None else None,
            size=getattr(file, "size", None) if file is not None else None,
            mime=getattr(file, "mime_type", None) if file is not None else None,
        )

    async def download_media(
        self, *, chat_id: int, message_id: int, target_path: str
    ) -> DownloadedMedia:
        from telegram_assistant.messages.media_download import DownloadedMedia

        try:
            msg = await self._get_message(chat_id, message_id)
            if msg is None or getattr(msg, "media", None) is None:
                raise ValueError(
                    f"message {message_id} in chat {chat_id} has no downloadable media"
                )
            saved = await self._client.download_media(msg, file=target_path)
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        if saved is None:
            raise ValueError(
                f"download of message {message_id} in chat {chat_id} produced no file"
            )
        import os

        file = getattr(msg, "file", None)
        return DownloadedMedia(
            path=str(saved),
            size=os.path.getsize(saved),
            mime=getattr(file, "mime_type", None) if file is not None else None,
        )


#: Telegram caps a single ``messages.Search`` page at 100 rows.
_SEARCH_PAGE_SIZE = 100

#: Hard cap on ``messages.Search`` RPCs per call. Rows dropped by the *local*
#: filters (the private-chat sender filter, the exact date bounds) do not count
#: toward ``limit``, so without a cap a query whose matches are mostly filtered
#: out would page through a chat's entire match set — hundreds of sequential
#: RPCs and a self-inflicted FLOOD_WAIT. Returning a short result is the better
#: failure mode.
_SEARCH_MAX_PAGES = 20


def _search_usernames(result: Any) -> dict[int, str | None]:
    """Map ``sender_id -> username`` from a raw search result's envelope.

    Both ``users`` **and** ``chats`` are indexed: a broadcast post, an anonymous
    admin, or a channel-signed supergroup message reports the *channel* as its
    sender, and those senders only appear in ``chats``. Telethon marks channel
    sender ids (``-100…``), so chat entries are keyed the same way — that is
    what :func:`_search_sender` looks them up by.
    """
    from telethon import utils

    out: dict[int, str | None] = {}
    for user in getattr(result, "users", None) or ():
        user_id = getattr(user, "id", None)
        if user_id is None:
            continue
        out[int(user_id)] = getattr(user, "username", None)
    for chat in getattr(result, "chats", None) or ():
        chat_id = getattr(chat, "id", None)
        if chat_id is None:
            continue
        try:
            marked = int(utils.get_peer_id(chat))
        except (TypeError, ValueError):
            # A test double or an unknown entity shape: fall back to the bare id
            # rather than dropping the sender entirely.
            marked = int(chat_id)
        out[marked] = getattr(chat, "username", None)
    return out


def _search_sender(msg: Any, usernames: dict[int, str | None]) -> str | None:
    """Return the sender username for a raw search hit, if known.

    A message from ``messages.Search`` never goes through Telethon's
    ``_finish_init``, so ``msg.sender`` is normally ``None`` and the usernames
    have to come from the result envelope. The lookup keys on ``sender_id``,
    which ``Message.__init__`` derives from ``from_id``/``peer_id`` — unlike a
    bare ``from_id.user_id`` it also covers channel posts, anonymous admins and
    **incoming private messages** (layer 119+ drops ``from_id`` there), all of
    which would otherwise report no sender at all while ``messages recent``
    reports one for the very same message.
    """
    sender = getattr(msg, "sender", None)
    username = getattr(sender, "username", None) if sender is not None else None
    if username is not None:
        return username
    sender_id = getattr(msg, "sender_id", None)
    if sender_id is None:
        from_id = getattr(msg, "from_id", None)
        sender_id = getattr(from_id, "user_id", None) if from_id is not None else None
    if sender_id is None:
        return None
    return usernames.get(int(sender_id))


def _is_user_peer(peer: Any) -> bool:
    """Return ``True`` when ``peer`` addresses a 1:1 chat (a user or ourselves)."""
    from telethon.tl.types import InputPeerSelf, InputPeerUser, InputPeerUserFromMessage

    return isinstance(peer, InputPeerSelf | InputPeerUser | InputPeerUserFromMessage)


def _search_sender_id(msg: Any, *, self_id: int, peer_user_id: int) -> int | None:
    """Return the numeric sender of a raw private-chat hit.

    ``messages.Search`` rows are real Telethon ``Message`` objects, so
    ``sender_id`` is already derived from ``from_id``/``peer_id`` without any
    entity resolution. It stays ``None`` for *outgoing* private messages
    (layer 119+ drops ``from_id`` there), where the sender can only be us; an
    incoming one can only be the chat partner.
    """
    sender_id = getattr(msg, "sender_id", None)
    if sender_id is not None:
        return int(sender_id)
    return self_id if getattr(msg, "out", False) else peer_user_id


def _search_reply_to(msg: Any) -> int | None:
    """Return the replied-to message id of a raw search hit, if any."""
    reply_to = getattr(msg, "reply_to_msg_id", None)
    if reply_to is None:
        header = getattr(msg, "reply_to", None)
        reply_to = (
            getattr(header, "reply_to_msg_id", None) if header is not None else None
        )
    return int(reply_to) if reply_to else None


class TelethonSearchBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`SearchBackend`.

    Issues Telegram's server-side search as a single ``messages.Search`` RPC per
    page, carrying **all** filters at once — ``q``, ``from_id``, ``top_msg_id``
    and both date bounds — instead of composing ``iter_messages(search=…,
    reply_to=…)``, whose ``query`` + ``topic_id`` combination is unreliable.

    ``from_date``/``to_date`` (already validated and UTC-normalised by the
    domain) are pushed down as ``min_date``/``max_date``, widened by a second on
    each side because Telegram's own bounds are second-granular and exclusive in
    places; the inclusive check is then re-applied here (and again in the domain)
    so the contract stays ``from_date <= date <= to_date``.

    Pages are collected newest-first via ``offset_id`` until ``limit`` in-range
    rows are gathered, a page comes back empty, the offset stops advancing, the
    newest id in a page is not greater than the page size (ids start at 1, so
    nothing older can exist), or ``_SEARCH_MAX_PAGES`` RPCs have been spent
    (locally filtered rows do not count toward ``limit``, so the cap keeps a
    mostly-filtered query from walking a whole chat). A *short* page is
    deliberately **not** a stop condition: channels may omit undisplayable
    messages, so ``len(page) < page_size`` would silently truncate the result —
    Telethon's own iterator refuses the same shortcut. Message ids are deduped
    across pages, and ``MessageEmpty`` placeholders are skipped (they carry no
    text or date) while still advancing the offset. ``FloodWaitError`` is
    translated so the worker queue can pause-and-retry rather than mark a
    generic failure.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def search_messages(
        self,
        *,
        chat_id: int,
        query: str,
        from_user: str | int | None = None,
        limit: int = 20,
        topic_id: int | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
    ) -> list[RecentMessage]:
        from telethon.tl.functions.messages import SearchRequest
        from telethon.tl.types import InputMessagesFilterEmpty, MessageEmpty

        # Widen the server-side window by a second on each side; the exact
        # inclusive bounds are enforced below on the mapped rows.
        min_date = from_date - timedelta(seconds=1) if from_date is not None else None
        max_date = to_date + timedelta(seconds=1) if to_date is not None else None

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            from_peer = (
                await self._client.get_input_entity(from_user)
                if from_user is not None
                else None
            )
            # Telegram *ignores* `from_id` when the peer is a user, so a private
            # chat searched with a sender filter would come back with both
            # sides' messages. Drop the (useless) server-side filter there and
            # apply it locally instead, the way Telethon's own message iterator
            # does — otherwise the filter silently does nothing.
            local_from_id: int | None = None
            self_id = 0
            peer_user_id = 0
            if from_peer is not None and _is_user_peer(peer):
                from telethon.tl.types import InputPeerSelf

                self_id = int(getattr(await self._client.get_me(), "id", 0) or 0)
                peer_user_id = (
                    self_id
                    if isinstance(peer, InputPeerSelf)
                    else int(getattr(peer, "user_id", 0) or 0)
                )
                local_from_id = (
                    self_id
                    if isinstance(from_peer, InputPeerSelf)
                    else int(getattr(from_peer, "user_id", 0) or 0)
                )
                from_peer = None
                if local_from_id not in (self_id, peer_user_id):
                    # A 1:1 chat only ever has two senders, so a third party can
                    # match nothing. Answer without paging: the local filter
                    # would otherwise discard every row and we would walk the
                    # whole match set to return an empty list anyway.
                    return []
            # Rows dropped by the *local* filters below do not count toward
            # `limit`, so tying the wire page size to `limit` would shrink the
            # `_SEARCH_MAX_PAGES` budget to `limit * _SEARCH_MAX_PAGES`
            # messages: `--limit 1` on a 1:1 chat whose 20 newest matches are
            # ours would answer `[]` while `--limit 20` finds them, making the
            # result silently depend on `limit`. Page at full width whenever a
            # local filter can drop rows; `out[:limit]` stays the only
            # truncation, and the `page[0].id <= page_size` stop condition holds
            # for any page size.
            locally_filtered = (
                local_from_id is not None or from_date is not None or to_date is not None
            )
            page_size = (
                _SEARCH_PAGE_SIZE
                if locally_filtered
                else max(1, min(limit, _SEARCH_PAGE_SIZE))
            )
            out: list[RecentMessage] = []
            seen: set[int] = set()
            offset_id = 0
            pages = 0
            while len(out) < limit and pages < _SEARCH_MAX_PAGES:
                pages += 1
                result = await self._client(
                    SearchRequest(
                        peer=peer,
                        q=query,
                        filter=InputMessagesFilterEmpty(),
                        min_date=min_date,
                        max_date=max_date,
                        offset_id=offset_id,
                        add_offset=0,
                        limit=page_size,
                        max_id=0,
                        min_id=0,
                        hash=0,
                        from_id=from_peer,
                        top_msg_id=topic_id,
                    )
                )
                page = list(getattr(result, "messages", None) or ())
                if not page:
                    break
                usernames = _search_usernames(result)
                next_offset = offset_id
                for msg in page:
                    msg_id = int(getattr(msg, "id", 0))
                    if next_offset == 0 or 0 < msg_id < next_offset:
                        next_offset = msg_id
                    if msg_id in seen:
                        continue
                    seen.add(msg_id)
                    # A deleted/undisplayable slot: it has an id (so it already
                    # moved the offset above) but no text, date or media, and
                    # emitting it would spend a `limit` slot on an empty row.
                    if isinstance(msg, MessageEmpty):
                        continue
                    if local_from_id is not None and (
                        _search_sender_id(
                            msg, self_id=self_id, peer_user_id=peer_user_id
                        )
                        != local_from_id
                    ):
                        continue
                    date = getattr(msg, "date", None)
                    if from_date is not None or to_date is not None:
                        if date is None:
                            continue
                        stamp = date if date.tzinfo is not None else date.replace(tzinfo=UTC)
                        stamp = stamp.astimezone(UTC)
                        if from_date is not None and stamp < from_date:
                            continue
                        if to_date is not None and stamp > to_date:
                            continue
                    text, rich, rich_partial = await _message_text(
                        self._client, peer, msg
                    )
                    out.append(
                        RecentMessage(
                            id=msg_id,
                            sender=_search_sender(msg, usernames),
                            date=date.isoformat() if date is not None else None,
                            reply_to=_search_reply_to(msg),
                            text=text,
                            rich=rich,
                            rich_partial=rich_partial,
                        )
                    )
                    if len(out) >= limit:
                        break
                # An offset that did not move older would replay the same page.
                if next_offset == offset_id or next_offset <= 0:
                    break
                offset_id = next_offset
                # `len(page) < page_size` is *not* a safe end-of-history signal
                # — a channel may drop undisplayable messages from a full slice,
                # and stopping there would hide older in-range matches. The safe
                # equivalent (Telethon uses the same one): message ids start at
                # 1, so a page whose newest id is not above the page size has
                # nothing older behind it.
                if int(getattr(page[0], "id", 0) or 0) <= page_size:
                    break
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return out[:limit]


class TelethonForwardBackend:
    """Adapter from the Telethon ``TelegramClient`` to :class:`ForwardBackend`.

    Resolves both peers, then calls ``forward_messages(target, ids, from_peer)``.
    A single forwarded message comes back as one ``Message``; several come back
    as a ``list[Message]`` — both are normalised to a list of ids in request
    order. ``FloodWaitError`` is translated so the worker queue can
    pause-and-retry rather than mark a generic failure.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    async def forward_messages(
        self,
        *,
        from_chat_id: int,
        to_chat_id: int,
        message_ids: tuple[int, ...],
    ) -> list[int]:
        try:
            from_peer = await resolve_chat_input_entity(self._client, from_chat_id)
            to_peer = await resolve_chat_input_entity(self._client, to_chat_id)
            sent = await self._client.forward_messages(
                to_peer,
                list(message_ids),
                from_peer=from_peer,
            )
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return _forwarded_message_ids(sent, message_ids)


def _forum_topic_id(msg: Any) -> int | None:
    """The forum topic of a message; None outside a forum and in General."""
    header = getattr(msg, "reply_to", None)
    if not getattr(header, "forum_topic", False):
        return None
    return header.reply_to_top_id or header.reply_to_msg_id


class TelethonLookupBackend(TelethonChatInspectBackend):
    """``messages lookup``: ``inspect_chat`` plus what only an addressee needs."""

    async def resolve_login(self, login: str) -> int | None:
        """The bare id of whoever holds ``@login``; never a namesake chat."""
        try:
            entity = await self._client.get_entity(f"@{login}")
        except Exception as exc:
            if _is_entity_not_found_error(exc):
                return None
            raise translate_rpc_error(exc) from exc
        # When nobody holds the username Telethon falls back to a name match.
        names = (
            getattr(entity, "username", None),
            *_usernames(getattr(entity, "usernames", None)),
        )
        return int(entity.id) if has_login(login, names) else None

    async def shares_id(self, chat_id: int) -> bool:
        """Whether the session knows two kinds of peer under this bare id."""
        from telethon import utils
        from telethon.tl.types import PeerChannel, PeerChat, PeerUser

        # Stored rows by marked id: get_input_entity invents a basic group for any id.
        rows = [
            self._client.session.get_entity_rows_by_id(utils.get_peer_id(peer))
            for peer in (PeerUser(chat_id), PeerChat(chat_id), PeerChannel(chat_id))
        ]
        return sum(row is not None for row in rows) > 1

    async def get_message(
        self, *, chat_id: int, message_id: int
    ) -> LookedUpMessage | None:
        """One message of this chat, or None: deleted, or it is another chat's."""
        from telethon import utils

        try:
            peer = await resolve_chat_input_entity(self._client, chat_id)
            msg = await self._client.get_messages(peer, ids=message_id)
            # Private chats and basic groups share one id sequence, so the id
            # alone may name a message of some other chat.
            field = {"InputPeerChannel": "channel_id", "InputPeerChat": "chat_id"}.get(
                type(peer).__name__, "user_id"
            )
            if getattr(getattr(msg, "peer_id", None), field, None) != chat_id:
                return None
            sender = msg.sender or await msg.get_sender()
            # An outgoing private message names no sender: it can only be us.
            if sender is None and msg.out and field == "user_id":
                sender = await self._client.get_me()
            text, rich, _ = await _message_text(self._client, peer, msg)
        except Exception as exc:
            raise translate_rpc_error(exc) from exc
        return LookedUpMessage(
            id=int(msg.id),
            date=msg.date.isoformat() if msg.date else None,
            author=utils.get_display_name(sender) or None,
            # Not the "[photo]" stand-in: the kind goes in ``media``.
            text=text if rich or msg.message else "",
            media=_media_summary(msg.media)[1:-1] or None,
            topic_id=_forum_topic_id(msg),
        )


__all__ = [
    "TelethonLookupBackend",
    "TelethonMessageReadBackend",
    "TelethonMessageBackend",
    "TelethonDeleteBackend",
    "TelethonEditBackend",
    "TelethonReactionBackend",
    "TelethonPinBackend",
    "TelethonMediaDownloadBackend",
    "TelethonSearchBackend",
    "TelethonForwardBackend",
]

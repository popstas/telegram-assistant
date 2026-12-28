"""HTTP routes for sending messages and service commands."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, model_validator

from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.folders import (
    AmbiguousChatNameError,
    ChatNotFoundError,
    FolderBackend,
    FolderError,
    FolderIdMismatchError,
    FolderNotFoundError,
    resolve_chat_in_folder,
)
from telegram_assistant.http_api.access import (
    build_authorizer,
    delete_only_session_messages_default,
    edit_only_session_messages_default,
    resolve_entity_chat_id,
    sent_message_registry,
    translate_access_error,
    translate_flood_wait_http,
    translate_rate_limited_error,
    translate_safety_or_budget_error,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.messages import (
    AttachmentError,
    Base64Attachment,
    DeleteBackend,
    DeleteMessagesRequest,
    EditBackend,
    ForwardBackend,
    ForwardMessagesRequest,
    MassSendRequest,
    MediaDownloadBackend,
    MediaDownloadRequest,
    MessageBackend,
    MessageDeleteForbidden,
    MessageEditForbidden,
    MessageEditRejected,
    MessageEditRequest,
    MessageReadBackend,
    MessageSendFailed,
    MessageSendNeedsReview,
    MessageSendPending,
    Pacer,
    PinBackend,
    PinMessageRequest,
    ReactionBackend,
    RichMessageUnsupported,
    ScheduleError,
    SearchBackend,
    SendMessageRequest,
    SendReactionRequest,
    UnpinMessageRequest,
    delete_messages,
    download_media,
    edit_message,
    forward_messages,
    get_recent_messages,
    line_breaks_default,
    make_url_downloader,
    mass_send_message,
    media_grouping_default,
    normalize_search_range,
    pin_message,
    resolve_schedule_at,
    search_messages,
    send_message,
    set_message_reaction,
    spaced_paragraphs_default,
    unpin_message,
    validate_file_urls,
)
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    BudgetExceededError,
)
from telegram_assistant.topics import (
    AmbiguousTopicNameError,
    TopicBackend,
    TopicNotFoundError,
    resolve_topic_id_by_name,
)
from telegram_assistant.worker.queue import FloodWaitError


def _translate_flood_wait(exc: FloodWaitError) -> HTTPException:
    """Map FLOOD_WAIT to HTTP 429 with Retry-After and retry_after_seconds."""
    return translate_flood_wait_http(exc)


def _build_pin_pacer(request: Request) -> Pacer:
    """Pacer for pin/unpin.

    A disabled policy is expressed by the pacer itself (interval ``0`` skips the
    gate), not by returning ``None`` — the FLOOD_WAIT retry half applies either
    way. Reads the interval from the *current* config on every call so a hot-reloaded
    ``telegram.pin_min_interval_seconds`` applies without a restart. The gate
    store may be absent (unopenable DB) — the pacer is still built so FLOOD_WAIT
    retries apply, just without cross-process spacing.
    """
    config = getattr(request.app.state, "config", None)
    tg = getattr(config, "telegram", None) if config is not None else None
    interval = (
        float(getattr(tg, "pin_min_interval_seconds", 0.0) or 0.0)
        if tg is not None
        else 0.0
    )
    raw_inline = (
        getattr(tg, "http_max_inline_wait_seconds", 10.0)
        if tg is not None
        else 10.0
    )
    max_inline_wait = 10.0 if raw_inline is None else float(raw_inline)
    gate = getattr(request.app.state, "rate_gate_store", None)
    return Pacer(
        gate,
        min_interval_seconds=interval,
        max_inline_wait_seconds=max_inline_wait,
    )


class Base64AttachmentBody(BaseModel):
    """One inline base64 attachment ``{filename, mime, content_b64}``.

    ``filename`` is required (names the file and supplies the extension);
    ``content_b64`` is the standard base64 of the file bytes; ``mime`` is
    optional and validated against the allowed top-level types when present.
    Decoded content is bounded by the send path's base64 size limit (1 MB).
    """

    filename: str
    content_b64: str
    mime: str | None = None


class MessageSendBody(BaseModel):
    # ``text`` doubles as the caption and may be empty when attachments are
    # present (media-only send), so it is optional with an empty-string default.
    text: str = ""
    telegram_chat_id: int | None = None
    chat_name: str | None = None
    # Flexible entity reference (numeric id with/without -100, @username, t.me /
    # invite link, phone, or exact title) resolved via the shared resolver.
    entity: str | int | None = None
    folder_name: str | None = None
    folder_id: int | None = None
    telegram_topic_id: int | None = None
    topic_name: str | None = None
    operation_id: str | None = None
    # Attachments: HTTP accepts remote ``file_urls``. ``files`` is kept in the
    # model only to return a clear 400 for old callers; server-local paths are
    # not uploaded over HTTP.
    files: list[str] | None = None
    file_urls: list[str] | None = None
    # Inline base64 attachments (decoded to a temp file, sent, cleaned up).
    base64_files: list[Base64AttachmentBody] | None = None
    schedule_at: datetime | None = None
    delay_seconds: int | None = None
    # Thread the send as a reply to an existing message id (targeted only).
    reply_to_message_id: int | None = None
    # Send a Telegram rich message (article): markdown source parsed by the
    # server. Mutually exclusive with text/attachments and with mass mode; the
    # length bound lives in the domain layer (single source of truth).
    rich_markdown: str | None = None
    # Insert U+00A0 spacer paragraphs so the article is not rendered as a wall
    # of text. ``None`` means "not set" and defers to
    # ``telegram.defaults.rich_markdown_spaced_paragraphs`` (built-in: on); an
    # explicit value is only accepted alongside ``rich_markdown``.
    spaced_paragraphs: bool | None = None
    # Split each line of a paragraph into its own paragraph, so the single
    # newlines the author wrote are not folded into spaces by the server's
    # markdown parser. Same "``None`` means not set" rule as above, deferring to
    # ``telegram.defaults.rich_markdown_line_breaks`` (built-in: on).
    line_breaks: bool | None = None
    parse_mode: str | None = None
    silent: bool = False
    link_preview: bool = True
    voice_note: bool = False
    video_note: bool = False
    force_document: bool = False
    spoiler: bool = False
    invert_media: bool = False
    dry_run: bool = False

    @model_validator(mode="after")
    def _shape(self) -> MessageSendBody:
        has_chat_id = self.telegram_chat_id is not None
        has_chat_name = self.chat_name is not None
        has_entity = self.entity is not None
        has_folder = self.folder_name is not None
        has_topic_name = self.topic_name is not None
        has_topic_id = self.telegram_topic_id is not None

        has_attachments = bool(self.files or self.file_urls or self.base64_files)
        has_rich = self.rich_markdown is not None
        if has_rich:
            # The article body *is* the markdown; a caption or attachment
            # alongside it would be silently dropped by the server.
            if (self.text and self.text.strip()) or has_attachments:
                raise ValueError(
                    "rich_markdown cannot be combined with text or "
                    "files/file_urls/base64_files"
                )
        elif not (self.text and self.text.strip()) and not has_attachments:
            raise ValueError(
                "must provide non-empty text, rich_markdown, or at least one "
                "files/file_urls attachment"
            )
        if not has_rich and self.spaced_paragraphs is not None:
            # The knob only rewrites markdown before the server parses it;
            # accepting it for a plain send would silently do nothing.
            raise ValueError("spaced_paragraphs requires rich_markdown")
        if not has_rich and self.line_breaks is not None:
            raise ValueError("line_breaks requires rich_markdown")
        if self.schedule_at is not None and self.delay_seconds is not None:
            raise ValueError("provide only one of schedule_at or delay_seconds")
        if self.reply_to_message_id is not None and self.reply_to_message_id <= 0:
            raise ValueError("reply_to_message_id must be a positive integer")

        # ``entity`` is a direct chat reference, equivalent to telegram_chat_id
        # for shape purposes (no folder lookup needed).
        targeted_refs = sum([has_chat_id, has_chat_name, has_entity])

        # Valid call shapes:
        # 1. Targeted with explicit chat id   — telegram_chat_id, no chat_name/entity
        # 2. Targeted by entity reference     — entity, no chat_id/chat_name
        # 3. Targeted by chat name            — chat_name + folder_name
        # 4. Mass mode (folder + topic_name)  — folder + topic_name + no targeted ref
        if targeted_refs == 0:
            # Must be mass mode.
            if not (has_folder and has_topic_name):
                raise ValueError(
                    "must provide telegram_chat_id, entity, chat_name+folder_name, "
                    "or folder_name+topic_name (mass mode)"
                )
            if has_topic_id:
                raise ValueError(
                    "telegram_topic_id is not valid in mass mode; "
                    "use topic_name to resolve per chat"
                )
            if (
                has_attachments
                or has_rich
                or self.schedule_at is not None
                or self.delay_seconds is not None
                or self.reply_to_message_id is not None
            ):
                raise ValueError(
                    "files/file_urls/base64_files/rich_markdown/schedule_at/"
                    "delay_seconds/reply_to_message_id are only supported for "
                    "targeted sends, not mass mode"
                )
            return self

        if targeted_refs > 1:
            raise ValueError(
                "provide exactly one of telegram_chat_id, entity, or chat_name"
            )
        if has_chat_name and not has_folder:
            raise ValueError("chat_name requires folder_name")
        return self


class ReactionBody(BaseModel):
    """Set or clear an emoji reaction on one message in a target chat.

    The target is one of ``telegram_chat_id`` / ``entity`` / ``chat_name`` +
    ``folder_name`` (same shape as a targeted send). Provide exactly one of a
    non-empty ``emoji`` or ``clear=true``.
    """

    message_id: int
    emoji: str | None = None
    clear: bool = False
    telegram_chat_id: int | None = None
    entity: str | int | None = None
    chat_name: str | None = None
    folder_name: str | None = None
    folder_id: int | None = None

    @model_validator(mode="after")
    def _shape(self) -> ReactionBody:
        if self.message_id <= 0:
            raise ValueError("message_id must be a positive integer")
        has_emoji = bool(self.emoji and self.emoji.strip())
        if has_emoji and self.clear:
            raise ValueError("provide either emoji or clear, not both")
        if not has_emoji and not self.clear:
            raise ValueError("provide either an emoji to set or clear=true")
        refs = sum(
            [
                self.telegram_chat_id is not None,
                self.entity is not None,
                self.chat_name is not None,
            ]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of telegram_chat_id, entity, or chat_name"
            )
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class ForwardBody(BaseModel):
    """Forward one or more messages from a source chat into a target chat.

    The source is one of ``from_chat_id`` / ``from_entity``; the target is one
    of ``to_chat_id`` / ``to_entity``. ``message_ids`` must hold at least one
    positive id. Forwarding READ-gates the source and WRITE-gates the target.
    """

    message_ids: list[int]
    from_chat_id: int | None = None
    from_entity: str | int | None = None
    to_chat_id: int | None = None
    to_entity: str | int | None = None

    @model_validator(mode="after")
    def _shape(self) -> ForwardBody:
        if not self.message_ids:
            raise ValueError("message_ids must contain at least one id")
        if any(mid <= 0 for mid in self.message_ids):
            raise ValueError("every message_id must be a positive integer")
        source_refs = sum(
            [self.from_chat_id is not None, self.from_entity is not None]
        )
        if source_refs != 1:
            raise ValueError(
                "provide exactly one of from_chat_id or from_entity"
            )
        target_refs = sum(
            [self.to_chat_id is not None, self.to_entity is not None]
        )
        if target_refs != 1:
            raise ValueError("provide exactly one of to_chat_id or to_entity")
        return self


class DeleteBody(BaseModel):
    """Delete one or more messages from a target chat (DELETE-gated).

    The target is one of ``telegram_chat_id`` / ``entity`` / ``chat_name`` +
    ``folder_name`` (same shape as a targeted send). ``message_ids`` must hold at
    least one positive id. ``revoke`` defaults to ``True`` (delete for everyone).
    ``dry_run`` resolves + authorizes (and runs the session-limit check) without
    deleting; ``force`` is carried for surface consistency with the project's
    ``--force`` convention.
    """

    message_ids: list[int]
    revoke: bool = True
    dry_run: bool = False
    force: bool = False
    telegram_chat_id: int | None = None
    entity: str | int | None = None
    chat_name: str | None = None
    folder_name: str | None = None
    folder_id: int | None = None

    @model_validator(mode="after")
    def _shape(self) -> DeleteBody:
        if not self.message_ids:
            raise ValueError("message_ids must contain at least one id")
        if any(mid <= 0 for mid in self.message_ids):
            raise ValueError("every message_id must be a positive integer")
        refs = sum(
            [
                self.telegram_chat_id is not None,
                self.entity is not None,
                self.chat_name is not None,
            ]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of telegram_chat_id, entity, or chat_name"
            )
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class EditBody(BaseModel):
    """Edit the text/caption of one already-sent message (WRITE-gated).

    The target is one of ``telegram_chat_id`` / ``entity`` / ``chat_name`` +
    ``folder_name`` (same shape as a targeted send). ``message_id`` must be a
    positive id and ``text`` the new non-empty text. ``dry_run`` resolves +
    authorizes (and runs the session-limit check) without editing. Honors
    ``telegram.access.edit_only_session_messages`` (default true): only messages
    this server process sent may be edited.
    """

    message_id: int
    text: str
    dry_run: bool = False
    telegram_chat_id: int | None = None
    entity: str | int | None = None
    chat_name: str | None = None
    folder_name: str | None = None
    folder_id: int | None = None

    @model_validator(mode="after")
    def _shape(self) -> EditBody:
        if self.message_id <= 0:
            raise ValueError("message_id must be a positive integer")
        if not self.text or not self.text.strip():
            raise ValueError("text must be a non-empty string")
        refs = sum(
            [
                self.telegram_chat_id is not None,
                self.entity is not None,
                self.chat_name is not None,
            ]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of telegram_chat_id, entity, or chat_name"
            )
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class PinBody(BaseModel):
    """Pin one message in a target chat (WRITE-gated).

    The target is one of ``telegram_chat_id`` / ``entity`` / ``chat_name`` +
    ``folder_name`` (same shape as a targeted send). ``silent`` suppresses the
    pin service notification; ``pm_oneside`` pins only on the acting side of a
    private chat. ``dry_run`` resolves + authorizes without pinning.
    """

    message_id: int
    silent: bool = False
    pm_oneside: bool = False
    dry_run: bool = False
    telegram_chat_id: int | None = None
    entity: str | int | None = None
    chat_name: str | None = None
    folder_name: str | None = None
    folder_id: int | None = None

    @model_validator(mode="after")
    def _shape(self) -> PinBody:
        if self.message_id <= 0:
            raise ValueError("message_id must be a positive integer")
        refs = sum(
            [
                self.telegram_chat_id is not None,
                self.entity is not None,
                self.chat_name is not None,
            ]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of telegram_chat_id, entity, or chat_name"
            )
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class UnpinBody(BaseModel):
    """Unpin one message (or all) in a target chat (WRITE-gated).

    The target is one of ``telegram_chat_id`` / ``entity`` / ``chat_name`` +
    ``folder_name``. Provide either a positive ``message_id`` (unpin one) or
    ``unpin_all=true`` (unpin every pinned message), not both. ``dry_run``
    resolves + authorizes without unpinning.
    """

    message_id: int | None = None
    unpin_all: bool = False
    dry_run: bool = False
    telegram_chat_id: int | None = None
    entity: str | int | None = None
    chat_name: str | None = None
    folder_name: str | None = None
    folder_id: int | None = None

    @model_validator(mode="after")
    def _shape(self) -> UnpinBody:
        has_id = self.message_id is not None
        if has_id and self.unpin_all:
            raise ValueError("provide either message_id or unpin_all, not both")
        if not has_id and not self.unpin_all:
            raise ValueError("provide a message_id to unpin or unpin_all=true")
        if has_id and self.message_id <= 0:  # type: ignore[operator]
            raise ValueError("message_id must be a positive integer")
        refs = sum(
            [
                self.telegram_chat_id is not None,
                self.entity is not None,
                self.chat_name is not None,
            ]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of telegram_chat_id, entity, or chat_name"
            )
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class DownloadBody(BaseModel):
    """Download the media of one existing message to a server-side file (READ).

    The target is one of ``telegram_chat_id`` / ``entity`` / ``chat_name`` +
    ``folder_name`` (same shape as ``recent``). ``message_id`` must be a
    positive id. ``out_dir`` is an optional server-side directory the original
    filename is joined into; it is confined to ``telegram.download_root``
    (default: the system temp directory) — a relative value is resolved inside
    the root and one escaping it is rejected (400), so a READ-only caller
    cannot pick an arbitrary write location. When omitted the root itself is
    used. The response returns the saved path + size/mime (no bytes are
    streamed in this iteration). ``max_bytes`` optionally caps the download;
    ``dry_run`` resolves + authorizes + probes the media without transferring.
    """

    message_id: int
    out_dir: str | None = None
    max_bytes: int | None = None
    dry_run: bool = False
    telegram_chat_id: int | None = None
    entity: str | int | None = None
    chat_name: str | None = None
    folder_name: str | None = None
    folder_id: int | None = None

    @model_validator(mode="after")
    def _shape(self) -> DownloadBody:
        if self.message_id <= 0:
            raise ValueError("message_id must be a positive integer")
        if self.max_bytes is not None and self.max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        refs = sum(
            [
                self.telegram_chat_id is not None,
                self.entity is not None,
                self.chat_name is not None,
            ]
        )
        if refs != 1:
            raise ValueError(
                "provide exactly one of telegram_chat_id, entity, or chat_name"
            )
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


def _message_backend_or_503(request: Request) -> MessageBackend:
    factory = getattr(request.app.state, "message_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram message backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram message backend is not available",
        )
    return backend


def _reaction_backend_or_503(request: Request) -> ReactionBackend:
    factory = getattr(request.app.state, "reaction_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram reaction backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram reaction backend is not available",
        )
    return backend


def _forward_backend_or_503(request: Request) -> ForwardBackend:
    factory = getattr(request.app.state, "forward_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram forward backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram forward backend is not available",
        )
    return backend


def _delete_backend_or_503(request: Request) -> DeleteBackend:
    factory = getattr(request.app.state, "delete_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram delete backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram delete backend is not available",
        )
    return backend


def _edit_backend_or_503(request: Request) -> EditBackend:
    factory = getattr(request.app.state, "edit_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram edit backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram edit backend is not available",
        )
    return backend


def _pin_backend_or_503(request: Request) -> PinBackend:
    factory = getattr(request.app.state, "pin_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram pin backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram pin backend is not available",
        )
    return backend


def _download_backend_or_503(request: Request) -> MediaDownloadBackend:
    factory = getattr(request.app.state, "download_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram download backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram download backend is not available",
        )
    return backend


def _resolve_download_dir(request: Request, out_dir: str | None) -> str:
    """Confine a remote ``messages download`` target dir to the download root.

    Remote callers (HTTP/MCP) only need READ on the source chat; they must not
    be able to pick an arbitrary write location on the server. The allowed root
    is ``telegram.download_root`` (default: the system temp dir). ``None`` lands
    directly in the root; an explicit ``out_dir`` is joined into the root when
    relative, resolved to an absolute path, and must stay inside the root, else
    :class:`ValueError` (→ 400). The CLI is not routed through this helper.

    Both sides are resolved with :func:`os.path.realpath`, so a symlink inside
    the root cannot be used to step out of it (the default root is the system
    temp dir, which is world-writable on a normal host). ``realpath`` on the
    root also handles a ``download_root`` that is itself reached via a symlink.
    """
    config = getattr(request.app.state, "config", None)
    configured = getattr(getattr(config, "telegram", None), "download_root", None)
    root_abs = os.path.realpath(configured or tempfile.gettempdir())
    if out_dir is None:
        return root_abs
    candidate = out_dir if os.path.isabs(out_dir) else os.path.join(root_abs, out_dir)
    candidate_abs = os.path.realpath(candidate)
    if candidate_abs != root_abs and not candidate_abs.startswith(root_abs + os.sep):
        raise ValueError(
            "out_dir must be within the configured download root"
        )
    return candidate_abs


def _topic_backend_optional(request: Request) -> TopicBackend | None:
    factory = getattr(request.app.state, "topic_backend_factory", None)
    if factory is None:
        return None
    return factory(request)


def _folder_backend_or_503(request: Request) -> FolderBackend:
    factory = getattr(request.app.state, "folder_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram folder backend is not configured",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram folder backend is not available",
        )
    return backend


def _folder_backend_optional(request: Request) -> FolderBackend | None:
    factory = getattr(request.app.state, "folder_backend_factory", None)
    if factory is None:
        return None
    return factory(request)


def _read_backend_or_503(request: Request) -> MessageReadBackend:
    factory = getattr(request.app.state, "message_read_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram message-read backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram message-read backend is not available",
        )
    return backend


def _search_backend_or_503(request: Request) -> SearchBackend:
    factory = getattr(request.app.state, "search_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram message-search backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram message-search backend is not available",
        )
    return backend


def _store_or_503(request: Request) -> OperationStore:
    store = getattr(request.app.state, "operation_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Operation store is not configured",
        )
    return store


def _translate_folder_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FolderNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, FolderIdMismatchError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, AmbiguousChatNameError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "ambiguous_chat_name",
                "chat_name": exc.chat_name,
                "folder_name": exc.folder_name,
                "matches": exc.matches,
            },
        )
    if isinstance(exc, ChatNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
    )


def _rate_gate_and_account(request: Request) -> tuple[Any | None, str | None]:
    rate_gate = getattr(request.app.state, "rate_gate_store", None)
    config = getattr(request.app.state, "config", None)
    account_id = getattr(config, "account_id", None) if config is not None else None
    return rate_gate, account_id


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.post("/messages")
    async def send(body: MessageSendBody, request: Request) -> dict[str, Any]:
        backend = _message_backend_or_503(request)
        store = _store_or_503(request)

        is_mass = (
            body.telegram_chat_id is None
            and body.chat_name is None
            and body.entity is None
            and body.folder_name is not None
            and body.topic_name is not None
        )

        rate_gate, account_id = _rate_gate_and_account(request)
        if is_mass:
            topic_backend = _topic_backend_optional(request)
            if topic_backend is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Telegram topic backend is not available for mass send",
                )
            folder_backend = _folder_backend_or_503(request)
            authorizer = build_authorizer(request, folder_backend=folder_backend)
            try:
                result = await mass_send_message(
                    message_backend=backend,
                    topic_backend=topic_backend,
                    folder_backend=folder_backend,
                    store=store,
                    request=MassSendRequest(
                        folder_name=body.folder_name or "",
                        topic_name=body.topic_name or "",
                        text=body.text,
                        folder_id=body.folder_id,
                        operation_id=body.operation_id,
                        dry_run=body.dry_run,
                    ),
                    authorizer=authorizer,
                    sent_registry=sent_message_registry(request),
                    rate_gate=rate_gate,
                    account_id=account_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except (BudgetExceededError, AccountSafetyError) as exc:
                translated = translate_safety_or_budget_error(exc)
                assert translated is not None
                raise translated from exc
            except FloodWaitError as exc:
                raise translate_rate_limited_error(exc) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc

            payload = result.to_dict()
            payload["mode"] = "mass"
            return payload

        # Targeted send: resolve chat_id (and topic_id if topic_name given).
        if body.entity is not None:
            telegram_chat_id = await resolve_entity_chat_id(request, body.entity)
            chat_name_for_log: str | None = None
        elif body.telegram_chat_id is not None:
            telegram_chat_id = body.telegram_chat_id
            chat_name_for_log = None
        else:
            folder_backend = _folder_backend_or_503(request)
            try:
                chat = await resolve_chat_in_folder(
                    folder_backend,
                    folder_name=body.folder_name or "",
                    chat_name=body.chat_name or "",
                    folder_id=body.folder_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except FloodWaitError as exc:
                raise translate_rate_limited_error(exc) from exc
            telegram_chat_id = chat.chat_id
            chat_name_for_log = chat.title

        telegram_topic_id = body.telegram_topic_id
        topic_name_for_log: str | None = None
        if telegram_topic_id is None and body.topic_name is not None:
            topic_backend = _topic_backend_optional(request)
            if topic_backend is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Telegram topic backend is not available for topic_name resolution",
                )
            try:
                telegram_topic_id = await resolve_topic_id_by_name(
                    backend=topic_backend,
                    telegram_chat_id=telegram_chat_id,
                    topic_name=body.topic_name,
                )
            except AmbiguousTopicNameError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "error": "ambiguous_topic_name",
                        "topic_name": exc.topic_name,
                        "telegram_chat_id": exc.telegram_chat_id,
                        "matches": exc.matches,
                    },
                ) from exc
            except TopicNotFoundError as exc:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
                ) from exc
            except FloodWaitError as exc:
                raise translate_rate_limited_error(exc) from exc
            topic_name_for_log = body.topic_name

        try:
            resolved_schedule_at = resolve_schedule_at(
                schedule_at=body.schedule_at,
                delay_seconds=body.delay_seconds,
            )
        except ScheduleError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        files = tuple(body.files or ())
        if files:
            try:
                await authorizer.require(telegram_chat_id, AccessLevel.WRITE)
            except AccessDenied as exc:
                raise translate_access_error(exc) from exc
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "HTTP server-local files are not supported; use file_urls "
                    "with http(s) URLs"
                ),
            )

        file_urls = tuple(body.file_urls or ())
        try:
            validate_file_urls(file_urls)
        except AttachmentError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        base64_files = tuple(
            Base64Attachment(
                filename=att.filename,
                content_b64=att.content_b64,
                mime=att.mime,
            )
            for att in (body.base64_files or ())
        )

        domain_request = SendMessageRequest(
            telegram_chat_id=telegram_chat_id,
            text=body.text,
            telegram_topic_id=telegram_topic_id,
            operation_id=body.operation_id,
            chat_name=chat_name_for_log,
            topic_name=topic_name_for_log,
            files=files,
            file_urls=file_urls,
            base64_files=base64_files,
            schedule_at=resolved_schedule_at,
            reply_to_message_id=body.reply_to_message_id,
            rich_markdown=body.rich_markdown,
            line_breaks=(
                body.line_breaks
                if body.line_breaks is not None
                else line_breaks_default(getattr(request.app.state, "config", None))
            ),
            spaced_paragraphs=(
                body.spaced_paragraphs
                if body.spaced_paragraphs is not None
                else spaced_paragraphs_default(
                    getattr(request.app.state, "config", None)
                )
            ),
            # Local media is CLI-only, but grouping applies to https media in a
            # remote caller's article just the same — it is a config decision
            # here, with no per-group override on this surface.
            media_grouping=media_grouping_default(
                getattr(request.app.state, "config", None)
            ),
            parse_mode=body.parse_mode,
            silent=body.silent,
            link_preview=body.link_preview,
            voice_note=body.voice_note,
            video_note=body.video_note,
            force_document=body.force_document,
            spoiler=body.spoiler,
            invert_media=body.invert_media,
            dry_run=body.dry_run,
        )

        try:
            result, op = await send_message(
                backend=backend,
                store=store,
                request=domain_request,
                authorizer=authorizer,
                sent_registry=sent_message_registry(request),
                downloader=(
                    make_url_downloader(
                        fetcher=getattr(
                            request.app.state, "attachment_fetcher", None
                        )
                    )
                    if file_urls and not body.dry_run
                    else None
                ),
                rate_gate=rate_gate,
                account_id=account_id,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_rate_limited_error(exc) from exc
        except MessageSendPending as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "pending", "message": str(exc)},
            ) from exc
        except MessageSendNeedsReview as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": "needs_review", "message": str(exc)},
            ) from exc
        except MessageSendFailed as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": "previous_attempt_failed", "message": str(exc)},
            ) from exc
        except RichMessageUnsupported as exc:
            # A deployment problem, not a bad request: 500, but with the version
            # hint in the body. Without this the bare RuntimeError would surface
            # as Starlette's empty 500 and the caller would never learn that the
            # fix is upgrading Telethon.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "error": "rich_message_unsupported",
                    "message": str(exc),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        payload = result.to_dict()
        payload["operation_id"] = op.id if op is not None else None
        payload["operation_status"] = op.status.value if op is not None else "dry_run"
        payload["mode"] = "targeted"
        return payload

    @router.post("/messages/reactions")
    async def react(body: ReactionBody, request: Request) -> dict[str, Any]:
        """Set or clear an emoji reaction on a message (WRITE-gated)."""
        backend = _reaction_backend_or_503(request)

        if body.entity is not None:
            telegram_chat_id = await resolve_entity_chat_id(request, body.entity)
            chat_name_for_log: str | None = None
        elif body.telegram_chat_id is not None:
            telegram_chat_id = body.telegram_chat_id
            chat_name_for_log = None
        else:
            folder_backend = _folder_backend_or_503(request)
            try:
                chat = await resolve_chat_in_folder(
                    folder_backend,
                    folder_name=body.folder_name or "",
                    chat_name=body.chat_name or "",
                    folder_id=body.folder_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except FloodWaitError as exc:
                raise _translate_flood_wait(exc) from exc
            telegram_chat_id = chat.chat_id
            chat_name_for_log = chat.title

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await set_message_reaction(
                backend,
                request=SendReactionRequest(
                    telegram_chat_id=telegram_chat_id,
                    message_id=body.message_id,
                    emoji=body.emoji,
                    clear=body.clear,
                    chat_name=chat_name_for_log,
                ),
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return result.to_dict()

    @router.post("/messages/forward")
    async def forward(body: ForwardBody, request: Request) -> dict[str, Any]:
        """Forward messages from a source chat to a target chat.

        READ-gated on the source, WRITE-gated on the target.
        """
        backend = _forward_backend_or_503(request)

        if body.from_entity is not None:
            from_chat_id = await resolve_entity_chat_id(request, body.from_entity)
        else:
            from_chat_id = body.from_chat_id  # type: ignore[assignment]
        if body.to_entity is not None:
            to_chat_id = await resolve_entity_chat_id(request, body.to_entity)
        else:
            to_chat_id = body.to_chat_id  # type: ignore[assignment]

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await forward_messages(
                backend,
                request=ForwardMessagesRequest(
                    from_chat_id=from_chat_id,
                    to_chat_id=to_chat_id,
                    message_ids=tuple(body.message_ids),
                ),
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return result.to_dict()

    @router.post("/messages/delete")
    async def delete(body: DeleteBody, request: Request) -> dict[str, Any]:
        """Delete messages from a chat (DELETE-gated).

        Honors ``telegram.access.delete_only_session_messages`` (default true):
        when active, only messages this server process sent can be deleted.
        """
        backend = _delete_backend_or_503(request)

        if body.entity is not None:
            telegram_chat_id = await resolve_entity_chat_id(request, body.entity)
            chat_name_for_log: str | None = None
        elif body.telegram_chat_id is not None:
            telegram_chat_id = body.telegram_chat_id
            chat_name_for_log = None
        else:
            folder_backend = _folder_backend_or_503(request)
            try:
                chat = await resolve_chat_in_folder(
                    folder_backend,
                    folder_name=body.folder_name or "",
                    chat_name=body.chat_name or "",
                    folder_id=body.folder_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except FloodWaitError as exc:
                raise _translate_flood_wait(exc) from exc
            telegram_chat_id = chat.chat_id
            chat_name_for_log = chat.title

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            # Resolving the delete-only flag may consult folder memberships,
            # which can raise FloodWaitError; keep it inside the try so it maps
            # to 502.
            only_session = await authorizer.delete_only_session_messages(
                telegram_chat_id,
                default=delete_only_session_messages_default(request),
            )
            result = await delete_messages(
                backend,
                request=DeleteMessagesRequest(
                    telegram_chat_id=telegram_chat_id,
                    message_ids=tuple(body.message_ids),
                    revoke=body.revoke,
                    dry_run=body.dry_run,
                    force=body.force,
                    chat_name=chat_name_for_log,
                ),
                authorizer=authorizer,
                sent_registry=sent_message_registry(request),
                only_session_messages=only_session,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except MessageDeleteForbidden as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "delete_forbidden",
                    "message": str(exc),
                    "message_ids": exc.message_ids,
                },
            ) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return result.to_dict()

    @router.post("/messages/edit")
    async def edit(body: EditBody, request: Request) -> dict[str, Any]:
        """Edit the text/caption of a sent message (WRITE-gated).

        Honors ``telegram.access.edit_only_session_messages`` (default true):
        when active, only messages this server process sent can be edited.
        """
        backend = _edit_backend_or_503(request)

        if body.entity is not None:
            telegram_chat_id = await resolve_entity_chat_id(request, body.entity)
            chat_name_for_log: str | None = None
        elif body.telegram_chat_id is not None:
            telegram_chat_id = body.telegram_chat_id
            chat_name_for_log = None
        else:
            folder_backend = _folder_backend_or_503(request)
            try:
                chat = await resolve_chat_in_folder(
                    folder_backend,
                    folder_name=body.folder_name or "",
                    chat_name=body.chat_name or "",
                    folder_id=body.folder_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except FloodWaitError as exc:
                raise _translate_flood_wait(exc) from exc
            telegram_chat_id = chat.chat_id
            chat_name_for_log = chat.title

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            # Resolving the edit-only flag may consult folder memberships, which
            # can raise FloodWaitError; keep it inside the try so it maps to 502.
            only_session = await authorizer.edit_only_session_messages(
                telegram_chat_id,
                default=edit_only_session_messages_default(request),
            )
            result = await edit_message(
                backend,
                request=MessageEditRequest(
                    telegram_chat_id=telegram_chat_id,
                    message_id=body.message_id,
                    text=body.text,
                    dry_run=body.dry_run,
                    chat_name=chat_name_for_log,
                ),
                authorizer=authorizer,
                sent_registry=sent_message_registry(request),
                only_session_messages=only_session,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except MessageEditForbidden as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "edit_forbidden",
                    "message": str(exc),
                    "message_id": exc.message_id,
                },
            ) from exc
        except MessageEditRejected as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": "edit_rejected",
                    "reason": exc.reason,
                    "message": str(exc),
                },
            ) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return result.to_dict()

    @router.post("/messages/pin")
    async def pin(body: PinBody, request: Request) -> dict[str, Any]:
        """Pin a message in a target chat (WRITE-gated)."""
        backend = _pin_backend_or_503(request)

        if body.entity is not None:
            telegram_chat_id = await resolve_entity_chat_id(request, body.entity)
            chat_name_for_log: str | None = None
        elif body.telegram_chat_id is not None:
            telegram_chat_id = body.telegram_chat_id
            chat_name_for_log = None
        else:
            folder_backend = _folder_backend_or_503(request)
            try:
                chat = await resolve_chat_in_folder(
                    folder_backend,
                    folder_name=body.folder_name or "",
                    chat_name=body.chat_name or "",
                    folder_id=body.folder_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except FloodWaitError as exc:
                raise _translate_flood_wait(exc) from exc
            telegram_chat_id = chat.chat_id
            chat_name_for_log = chat.title

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await pin_message(
                backend,
                request=PinMessageRequest(
                    telegram_chat_id=telegram_chat_id,
                    message_id=body.message_id,
                    silent=body.silent,
                    pm_oneside=body.pm_oneside,
                    dry_run=body.dry_run,
                    chat_name=chat_name_for_log,
                ),
                authorizer=authorizer,
                pacer=_build_pin_pacer(request),
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return result.to_dict()

    @router.post("/messages/download")
    async def download(body: DownloadBody, request: Request) -> dict[str, Any]:
        """Download the media of an existing message to a server-side file (READ).

        The response reports the server-side saved path plus size/mime; no
        bytes are streamed back in this iteration.
        """
        backend = _download_backend_or_503(request)

        if body.entity is not None:
            telegram_chat_id = await resolve_entity_chat_id(request, body.entity)
            chat_name_for_log: str | None = None
        elif body.telegram_chat_id is not None:
            telegram_chat_id = body.telegram_chat_id
            chat_name_for_log = None
        else:
            folder_backend = _folder_backend_or_503(request)
            try:
                chat = await resolve_chat_in_folder(
                    folder_backend,
                    folder_name=body.folder_name or "",
                    chat_name=body.chat_name or "",
                    folder_id=body.folder_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except FloodWaitError as exc:
                raise _translate_flood_wait(exc) from exc
            telegram_chat_id = chat.chat_id
            chat_name_for_log = chat.title

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            out_dir = _resolve_download_dir(request, body.out_dir)
            result = await download_media(
                backend,
                request=MediaDownloadRequest(
                    telegram_chat_id=telegram_chat_id,
                    message_id=body.message_id,
                    out_dir=out_dir,
                    max_bytes=body.max_bytes,
                    dry_run=body.dry_run,
                    chat_name=chat_name_for_log,
                ),
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return result.to_dict()

    @router.post("/messages/unpin")
    async def unpin(body: UnpinBody, request: Request) -> dict[str, Any]:
        """Unpin a message (or all pinned messages) in a chat (WRITE-gated)."""
        backend = _pin_backend_or_503(request)

        if body.entity is not None:
            telegram_chat_id = await resolve_entity_chat_id(request, body.entity)
            chat_name_for_log: str | None = None
        elif body.telegram_chat_id is not None:
            telegram_chat_id = body.telegram_chat_id
            chat_name_for_log = None
        else:
            folder_backend = _folder_backend_or_503(request)
            try:
                chat = await resolve_chat_in_folder(
                    folder_backend,
                    folder_name=body.folder_name or "",
                    chat_name=body.chat_name or "",
                    folder_id=body.folder_id,
                )
            except FolderError as exc:
                raise _translate_folder_error(exc) from exc
            except FloodWaitError as exc:
                raise _translate_flood_wait(exc) from exc
            telegram_chat_id = chat.chat_id
            chat_name_for_log = chat.title

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await unpin_message(
                backend,
                request=UnpinMessageRequest(
                    telegram_chat_id=telegram_chat_id,
                    message_id=None if body.unpin_all else body.message_id,
                    dry_run=body.dry_run,
                    chat_name=chat_name_for_log,
                ),
                authorizer=authorizer,
                pacer=_build_pin_pacer(request),
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return result.to_dict()

    @router.get("/messages/recent")
    async def recent(
        request: Request,
        chat_id: int | None = None,
        entity: str | None = None,
        limit: int = 5,
        minutes: int | None = None,
    ) -> dict[str, Any]:
        """Return up to ``limit`` recent messages (READ-gated).

        Accepts either a numeric ``chat_id`` or a flexible ``entity`` reference
        (resolved via the shared resolver). The op requires READ on the resolved
        chat; an unpermitted chat returns 403. ``minutes`` optionally restricts
        the result to messages newer than ``now - minutes`` (composed with
        ``limit``).
        """
        if (chat_id is None) == (entity is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide exactly one of chat_id or entity",
            )
        if limit <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="limit must be a positive integer",
            )
        if minutes is not None and minutes <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="minutes must be a positive integer",
            )

        backend = _read_backend_or_503(request)
        if entity is not None:
            resolved_chat_id = await resolve_entity_chat_id(request, entity)
        else:
            resolved_chat_id = chat_id  # type: ignore[assignment]

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            messages = await get_recent_messages(
                backend=backend,
                chat_id=resolved_chat_id,
                limit=limit,
                minutes=minutes,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return {
            "telegram_chat_id": resolved_chat_id,
            "limit": limit,
            "minutes": minutes,
            "count": len(messages),
            "messages": [m.to_dict() for m in messages],
        }

    @router.get("/messages/search")
    async def search(
        request: Request,
        query: str,
        chat_id: int | None = None,
        entity: str | None = None,
        from_user: str | None = None,
        limit: int = 20,
        minutes: int | None = None,
        topic_id: int | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
    ) -> dict[str, Any]:
        """Text-search a chat's messages, newest-first (READ-gated).

        Accepts either a numeric ``chat_id`` or a flexible ``entity`` reference
        (resolved via the shared resolver). ``query`` is required. The op
        requires READ on the resolved chat; an unpermitted chat returns 403.
        ``from_user`` optionally narrows to one sender, ``topic_id`` scopes the
        search to one forum topic, and ``minutes`` restricts the result to
        messages newer than ``now - minutes`` (composed with ``limit``).

        ``from_date``/``to_date`` are the fixed-range alternative to ``minutes``
        (ISO-8601, both required together, must carry a timezone, inclusive).
        Range validation is the shared domain one
        (:func:`normalize_search_range`), so a naive/one-sided/inverted range or
        one combined with ``minutes`` is a 400 with the same message on every
        surface. The response echoes the bounds normalised to UTC.
        """
        if (chat_id is None) == (entity is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide exactly one of chat_id or entity",
            )
        if not query or not query.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="query must be a non-empty string",
            )
        if limit <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="limit must be a positive integer",
            )
        if minutes is not None and minutes <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="minutes must be a positive integer",
            )
        # Validated before the backend/entity lookup: a bad range must not cost
        # a Telegram round-trip.
        try:
            applied_range = normalize_search_range(
                from_date=from_date, to_date=to_date, minutes=minutes
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        backend = _search_backend_or_503(request)
        if entity is not None:
            resolved_chat_id = await resolve_entity_chat_id(request, entity)
        else:
            resolved_chat_id = chat_id  # type: ignore[assignment]

        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            messages = await search_messages(
                backend=backend,
                chat_id=resolved_chat_id,
                query=query,
                from_user=from_user,
                limit=limit,
                minutes=minutes,
                topic_id=topic_id,
                from_date=from_date,
                to_date=to_date,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except FloodWaitError as exc:
            raise _translate_flood_wait(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

        return {
            "telegram_chat_id": resolved_chat_id,
            "query": query,
            "from_user": from_user,
            "limit": limit,
            "minutes": minutes,
            "topic_id": topic_id,
            "from_date": (
                applied_range[0].isoformat() if applied_range is not None else None
            ),
            "to_date": (
                applied_range[1].isoformat() if applied_range is not None else None
            ),
            "count": len(messages),
            "messages": [m.to_dict() for m in messages],
        }

    return router

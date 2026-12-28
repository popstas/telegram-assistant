"""HTTP routes for read-only chat metadata (the ``chats`` domain).

One route, ``GET /telegram/chats/inspect``, exposing
:func:`telegram_assistant.chats.inspect_chat`. The reference handling, the READ
gate wiring and the domain call live in :func:`inspect_chat_for_request`, which
the MCP tool ``telegram_chats_inspect`` calls verbatim — the two remote surfaces
must not be able to drift apart on which references they accept or on whether
``raw`` reaches the domain op.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, SecretStr, model_validator

from telegram_assistant.access import AccessDenied
from telegram_assistant.chats import (
    ChatInspectBackend,
    ChatManageBackend,
    ChatTtlBackend,
    SetTtlRequest,
    decode_chat_photo_base64,
    delete_chat,
    delete_chat_photo,
    edit_chat_about,
    get_admin_log,
    get_future_creator_after_leave,
    inspect_chat,
    leave_chat,
    migrate_chat_to_supergroup,
    parse_ttl,
    set_chat_archived,
    set_chat_photo,
    set_chat_settings,
    set_chat_ttl,
    set_default_banned_rights,
    transfer_chat_ownership,
)
from telegram_assistant.entities import AmbiguousEntityError, EntityNotFoundError
from telegram_assistant.folders import FolderBackend
from telegram_assistant.http_api.access import (
    build_authorizer,
    resolver_optional,
    translate_access_error,
    translate_entity_error,
    translate_flood_wait_http,
    translate_safety_or_budget_error,
)
from telegram_assistant.http_api.auth import BearerAuth
from telegram_assistant.http_api.topics import _resolve_chat_id_generic
from telegram_assistant.messages.pacing import Pacer
from telegram_assistant.telegram_client.errors import (
    AccountSafetyError,
    BudgetExceededError,
)
from telegram_assistant.worker.queue import FloodWaitError

#: Why a remote caller may not ask for the serialized Telethon objects. The
#: curated payload is designed to be enough; ``raw`` carries considerably more
#: (a legacy group's whole member roster via ``ChatFull.participants``, a user's
#: business location and stories), and this project already keeps local-only
#: capabilities off the remote surfaces — ``scan_media`` resolves server-side
#: paths for the CLI alone, ``messages download --out`` is unconfined only there.
RAW_REJECTED_MESSAGE = (
    "raw is CLI-only: the serialized entity/Full objects are never returned "
    "over HTTP or MCP; run `telegram-assistant chats inspect --raw` locally"
)


def _chat_inspect_backend_or_503(request: Request) -> ChatInspectBackend:
    """Resolve the chat-inspect backend, or raise 503.

    Two stages like every sibling helper: no factory at all means nobody wired
    one (only a test opts out); a factory returning ``None`` is the production
    case where the Telethon client is not connected yet.
    """
    factory = getattr(request.app.state, "chat_inspect_backend_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram chat-inspect backend is not configured (session may be unauthorized)",
        )
    backend = factory(request)
    if backend is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram chat-inspect backend is not available",
        )
    return backend


def _folder_backend_optional(request: Request) -> FolderBackend | None:
    factory = getattr(request.app.state, "folder_backend_factory", None)
    if factory is None:
        return None
    return factory(request)


def _chat_manage_backend_or_503(request: Request) -> ChatManageBackend:
    factory = getattr(request.app.state, "chat_manage_backend_factory", None)
    if factory is not None:
        backend = factory(request)
        if backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram chat-manage backend is not available",
            )
        return backend
    manager = getattr(request.app.state, "session_manager", None)
    client = getattr(manager, "_client", None) if manager is not None else None
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram chat-manage backend is not configured (session may be unauthorized)",
        )
    from telegram_assistant.chats.telethon_backend import TelethonChatManageBackend

    return TelethonChatManageBackend(client)


def _chat_ttl_backend_or_503(request: Request) -> ChatTtlBackend:
    factory = getattr(request.app.state, "chat_ttl_backend_factory", None)
    if factory is not None:
        backend = factory(request)
        if backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram chat-TTL backend is not available",
            )
        return backend
    manager = getattr(request.app.state, "session_manager", None)
    client = getattr(manager, "_client", None) if manager is not None else None
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram chat-TTL backend is not configured (session may be unauthorized)",
        )
    from telegram_assistant.chats.telethon_backend import TelethonChatTtlBackend

    return TelethonChatTtlBackend(client)


def _build_ttl_pacer(request: Request) -> Pacer | None:
    config = getattr(request.app.state, "config", None)
    tg = getattr(config, "telegram", None) if config is not None else None
    if tg is None:
        return None
    interval = float(getattr(tg, "ttl_min_interval_seconds", 0.0) or 0.0)
    if interval <= 0.0:
        return None
    max_wait = float(getattr(tg, "ttl_max_flood_wait_seconds", 3600.0) or 3600.0)
    retries = int(getattr(tg, "ttl_max_flood_wait_retries", 5) or 5)
    jitter_ratio = float(getattr(tg, "pacing_jitter_ratio", 0.0) or 0.0)
    raw_inline = getattr(tg, "http_max_inline_wait_seconds", 10.0)
    max_inline_wait = 10.0 if raw_inline is None else float(raw_inline)
    rate_gate = getattr(request.app.state, "rate_gate_store", None)
    return Pacer(
        rate_gate,
        min_interval_seconds=interval,
        max_flood_wait_seconds=max_wait,
        max_flood_wait_retries=retries,
        jitter_ratio=jitter_ratio,
        max_inline_wait_seconds=max_inline_wait,
    )


class _ChatTargetBody(BaseModel):
    chat_id: int | None = None
    telegram_chat_id: int | None = None
    chat_name: str | None = None
    entity: str | int | None = None
    folder_name: str | None = None
    folder_id: int | None = None
    dry_run: bool = False

    @property
    def effective_chat_id(self) -> int | None:
        return self.telegram_chat_id if self.telegram_chat_id is not None else self.chat_id

    @model_validator(mode="after")
    def _validate_target(self) -> _ChatTargetBody:
        if (
            self.chat_id is not None
            and self.telegram_chat_id is not None
            and self.chat_id != self.telegram_chat_id
        ):
            raise ValueError("provide either chat_id or telegram_chat_id, not both")
        refs = sum(
            [
                self.effective_chat_id is not None,
                self.chat_name is not None,
                self.entity is not None,
            ]
        )
        if refs != 1:
            raise ValueError("provide exactly one of chat_id, chat_name, or entity")
        if self.chat_name is not None and self.folder_name is None:
            raise ValueError("chat_name requires folder_name")
        return self


class ChatAboutBody(_ChatTargetBody):
    about: str = ""


class ChatLeaveBody(_ChatTargetBody):
    force: bool = False


class ChatSettingsBody(_ChatTargetBody):
    model_config = ConfigDict(extra="forbid")
    slowmode_seconds: int | None = None
    noforwards: bool | None = None
    hidden_prehistory: bool | None = None
    participants_hidden: bool | None = None
    antispam: bool | None = None
    join_to_send: bool | None = None
    join_request: bool | None = None
    forum_enabled: bool | None = None
    view_forum_as_messages: bool | None = None
    signatures_enabled: bool | None = None
    profiles_enabled: bool | None = None
    discussion_group: str | int | None = None
    unlink_discussion_group: bool = False


class ChatTransferOwnershipBody(_ChatTargetBody):
    model_config = ConfigDict(hide_input_in_errors=True)
    user: str | int
    password: SecretStr | None = None
    force: bool = False


class ChatPhotoSetBody(_ChatTargetBody):
    photo_base64: str | None = None
    photo_path: str | None = None
    filename: str = "chat_photo.jpg"


class ChatPhotoDeleteBody(_ChatTargetBody):
    pass


class ChatDeleteBody(_ChatTargetBody):
    force: bool = False


class ChatMigrateBody(_ChatTargetBody):
    force: bool = False


class ChatDefaultRightsBody(_ChatTargetBody):
    model_config = ConfigDict(extra="forbid")
    allow_send_messages: bool | None = None
    allow_send_media: bool | None = None
    allow_send_stickers: bool | None = None
    allow_send_gifs: bool | None = None
    allow_send_games: bool | None = None
    allow_send_inline: bool | None = None
    allow_embed_links: bool | None = None
    allow_send_polls: bool | None = None
    allow_change_info: bool | None = None
    allow_invite_users: bool | None = None
    allow_pin_messages: bool | None = None
    allow_manage_topics: bool | None = None
    allow_send_photos: bool | None = None
    allow_send_videos: bool | None = None
    allow_send_audios: bool | None = None
    allow_send_docs: bool | None = None
    allow_send_voices: bool | None = None
    allow_send_roundvideos: bool | None = None
    allow_send_plain: bool | None = None
    allow_send_reactions: bool | None = None
    allow_edit_rank: bool | None = None
    allow_manage_linked_peers: bool | None = None


class ChatArchiveBody(_ChatTargetBody):
    archived: bool = True


class ChatTtlBody(_ChatTargetBody):
    ttl: str | int


def validate_chat_inspect_args(
    *,
    chat_id: int | None,
    chat_name: str | None,
    entity: str | int | None,
    folder_name: str | None,
    raw: bool,
) -> None:
    """Reject a malformed remote chats-inspect request (raises ``ValueError``).

    ``raw`` is checked **first**, and rejected rather than ignored: a silently
    dropped ``raw=true`` is indistinguishable from an empty raw payload, so the
    caller would never learn the flag went nowhere. Checking it before the
    reference rules also means the message names the real problem even when the
    request is malformed in two ways at once.

    The reference rules mirror ``PinBody._shape``: exactly one of ``chat_id`` /
    ``chat_name`` / ``entity``, and ``chat_name`` needs ``folder_name`` (there
    is no config-derived folder default on the remote surfaces — that is a CLI
    convenience).
    """
    if raw:
        raise ValueError(RAW_REJECTED_MESSAGE)
    refs = sum([chat_id is not None, chat_name is not None, entity is not None])
    if refs != 1:
        raise ValueError("provide exactly one of chat_id, chat_name, or entity")
    if chat_name is not None and folder_name is None:
        raise ValueError("chat_name requires folder_name")


def _annotate_retry_after(exc: FloodWaitError) -> FloodWaitError:
    """Give an *unpaced* flood-wait the retry fields the surfaces report.

    ``messages pin``/``unpin`` run behind a pacer, so what reaches their
    surfaces is a ``PacedFloodWaitError`` already carrying
    ``retry_after_seconds``/``retry_at`` — the two fields
    :func:`retry_after_details` reads and that both surfaces echo (HTTP also as
    the standard ``Retry-After`` header). ``chats inspect`` is a one-shot read
    with no pacer, so its adapter surfaces a bare ``FloodWaitError`` whose wait
    window lives on ``.seconds`` only. Copying it across lets the *same*
    mapping produce the same payload here rather than a second, poorer one —
    the caller of a read op needs to know when to come back just as much.
    """
    if getattr(exc, "retry_after_seconds", None) is None:
        seconds = float(getattr(exc, "seconds", 0.0) or 0.0)
        exc.retry_after_seconds = seconds  # type: ignore[attr-defined]
        exc.retry_at = time.time() + seconds  # type: ignore[attr-defined]
    return exc


async def inspect_chat_for_request(
    request: Request,
    *,
    chat_id: int | None = None,
    chat_name: str | None = None,
    entity: str | int | None = None,
    folder_name: str | None = None,
    folder_id: int | None = None,
    raw: bool = False,
) -> dict[str, Any]:
    """Resolve the chat reference, gate READ, and return the inspect payload.

    Shared by the HTTP route and the MCP tool. It raises rather than mapping,
    so each surface applies its own taxonomy: ``ValueError`` for malformed
    input, ``HTTPException`` for the 503/404/409 resolution failures,
    ``AccessDenied`` for a denied chat, and ``FloodWaitError`` (already carrying
    retry-after) for a throttle.

    ``raw`` is only ever *rejected* here; the domain call passes ``raw=False``
    unconditionally, so no remote caller's flag can reach the serializer.
    """
    validate_chat_inspect_args(
        chat_id=chat_id,
        chat_name=chat_name,
        entity=entity,
        folder_name=folder_name,
        raw=raw,
    )
    backend = _chat_inspect_backend_or_503(request)
    try:
        # The annotation covers *reference resolution* too, not just the domain
        # call: the ``entity`` probe (``get_entity`` plus the exact-title
        # ``iter_dialogs`` scan) and the ``chat_name`` branch's
        # ``list_folders()`` are classic FLOOD_WAIT sources, and their adapters
        # raise the same bare ``FloodWaitError`` carrying only ``.seconds``.
        # Annotating only the ``inspect_chat`` call left half the surface
        # answering 502 with no ``Retry-After``/``retry_after_seconds`` at all.
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=chat_id,
            chat_name=chat_name,
            entity=entity,
            folder_name=folder_name,
            folder_id=folder_id,
            request=request,
            translate_flood_wait=False,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        info = await inspect_chat(
            backend=backend,
            chat_id=resolved_chat_id,
            raw=False,
            authorizer=authorizer,
        )
    except FloodWaitError as exc:
        _annotate_retry_after(exc)
        raise
    return info.to_dict()


def build_router() -> APIRouter:
    router = APIRouter(dependencies=[BearerAuth])

    @router.get("/chats/inspect")
    async def chats_inspect(
        request: Request,
        chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        raw: bool = False,
    ) -> dict[str, Any]:
        """Read one chat's metadata: TTL, description, counts, rights (READ-gated).

        Target the chat with exactly one of ``chat_id``, ``entity``, or
        ``chat_name`` (which requires ``folder_name``, optionally cross-checked
        by ``folder_id``) — the same set the CLI takes. ``raw`` is accepted only
        so it can be rejected with 400: the serialized Telethon objects are
        CLI-only. The body is the domain payload verbatim.
        """
        try:
            return await inspect_chat_for_request(
                request,
                chat_id=chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                raw=raw,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    @router.post("/chats/about")
    async def chats_about(body: ChatAboutBody, request: Request) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await edit_chat_about(
                resolved_chat_id,
                body.about,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/chats/leave")
    async def chats_leave(body: ChatLeaveBody, request: Request) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await leave_chat(
                resolved_chat_id,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/chats/settings")
    async def chats_settings(
        body: ChatSettingsBody, request: Request
    ) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await set_chat_settings(
                resolved_chat_id,
                backend=backend,
                slowmode_seconds=body.slowmode_seconds,
                noforwards=body.noforwards,
                hidden_prehistory=body.hidden_prehistory,
                participants_hidden=body.participants_hidden,
                antispam=body.antispam,
                join_to_send=body.join_to_send,
                join_request=body.join_request,
                forum_enabled=body.forum_enabled,
                view_forum_as_messages=body.view_forum_as_messages,
                signatures_enabled=body.signatures_enabled,
                profiles_enabled=body.profiles_enabled,
                discussion_group=body.discussion_group,
                unlink_discussion_group=body.unlink_discussion_group,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver_optional(request),
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (AmbiguousEntityError, EntityNotFoundError) as exc:
            translated = translate_entity_error(exc)
            assert translated is not None
            raise translated from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/chats/default-rights")
    async def chats_default_rights(
        body: ChatDefaultRightsBody, request: Request
    ) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await set_default_banned_rights(
                resolved_chat_id,
                backend=backend,
                allow_send_messages=body.allow_send_messages,
                allow_send_media=body.allow_send_media,
                allow_send_stickers=body.allow_send_stickers,
                allow_send_gifs=body.allow_send_gifs,
                allow_send_games=body.allow_send_games,
                allow_send_inline=body.allow_send_inline,
                allow_embed_links=body.allow_embed_links,
                allow_send_polls=body.allow_send_polls,
                allow_change_info=body.allow_change_info,
                allow_invite_users=body.allow_invite_users,
                allow_pin_messages=body.allow_pin_messages,
                allow_manage_topics=body.allow_manage_topics,
                allow_send_photos=body.allow_send_photos,
                allow_send_videos=body.allow_send_videos,
                allow_send_audios=body.allow_send_audios,
                allow_send_docs=body.allow_send_docs,
                allow_send_voices=body.allow_send_voices,
                allow_send_roundvideos=body.allow_send_roundvideos,
                allow_send_plain=body.allow_send_plain,
                allow_send_reactions=body.allow_send_reactions,
                allow_edit_rank=body.allow_edit_rank,
                allow_manage_linked_peers=body.allow_manage_linked_peers,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/chats/archive")
    async def chats_archive(
        body: ChatArchiveBody, request: Request
    ) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await set_chat_archived(
                resolved_chat_id,
                backend=backend,
                archived=body.archived,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.get("/chats/admin-log")
    async def chats_admin_log(
        request: Request,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        query: str = "",
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        if (
            chat_id is not None
            and telegram_chat_id is not None
            and chat_id != telegram_chat_id
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide either chat_id or telegram_chat_id, not both",
            )
        eff_chat_id = telegram_chat_id if telegram_chat_id is not None else chat_id
        try:
            validate_chat_inspect_args(
                chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                raw=False,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=eff_chat_id,
            chat_name=chat_name,
            entity=entity,
            folder_name=folder_name,
            folder_id=folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await get_admin_log(
                resolved_chat_id,
                backend=backend,
                query=query,
                limit=limit,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    @router.post("/chats/ttl")
    async def chats_ttl(body: ChatTtlBody, request: Request) -> dict[str, Any]:
        try:
            period = (
                int(body.ttl)
                if isinstance(body.ttl, int) and not isinstance(body.ttl, bool)
                else parse_ttl(str(body.ttl))
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        backend = _chat_ttl_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await set_chat_ttl(
                backend=backend,
                request=SetTtlRequest(
                    telegram_chat_id=resolved_chat_id,
                    period=period,
                    chat_name=body.chat_name or (str(body.entity) if body.entity is not None else None),
                ),
                authorizer=authorizer,
                pacer=_build_ttl_pacer(request),
                dry_run=body.dry_run,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    @router.post("/chats/transfer-ownership")
    async def chats_transfer_ownership(
        body: ChatTransferOwnershipBody, request: Request
    ) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        raw_password = (
            body.password.get_secret_value() if body.password is not None else None
        )
        try:
            result = await transfer_chat_ownership(
                resolved_chat_id,
                body.user,
                password=raw_password,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.get("/chats/future-creator")
    async def chats_future_creator(
        request: Request,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        if (
            chat_id is not None
            and telegram_chat_id is not None
            and chat_id != telegram_chat_id
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="provide either chat_id or telegram_chat_id, not both",
            )
        eff_chat_id = telegram_chat_id if telegram_chat_id is not None else chat_id
        try:
            validate_chat_inspect_args(
                chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                raw=False,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=eff_chat_id,
            chat_name=chat_name,
            entity=entity,
            folder_name=folder_name,
            folder_id=folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await get_future_creator_after_leave(
                resolved_chat_id,
                backend=backend,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result.to_dict()

    @router.post("/chats/photo")
    async def chats_set_photo(
        body: ChatPhotoSetBody, request: Request
    ) -> dict[str, Any]:
        if body.photo_path is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="HTTP server-local photo_path is not supported; pass photo_base64",
            )
        try:
            raw_bytes, clean_name = decode_chat_photo_base64(
                body.photo_base64 or "", filename=body.filename
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await set_chat_photo(
                resolved_chat_id,
                photo_bytes=raw_bytes,
                filename=clean_name,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/chats/photo/delete")
    async def chats_delete_photo(
        body: ChatPhotoDeleteBody, request: Request
    ) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await delete_chat_photo(
                resolved_chat_id,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/chats/delete")
    async def chats_delete(
        body: ChatDeleteBody, request: Request
    ) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await delete_chat(
                resolved_chat_id,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    @router.post("/chats/migrate-to-supergroup")
    async def chats_migrate_to_supergroup(
        body: ChatMigrateBody, request: Request
    ) -> dict[str, Any]:
        backend = _chat_manage_backend_or_503(request)
        resolved_chat_id = await _resolve_chat_id_generic(
            telegram_chat_id=body.effective_chat_id,
            chat_name=body.chat_name,
            entity=body.entity,
            folder_name=body.folder_name,
            folder_id=body.folder_id,
            request=request,
        )
        authorizer = build_authorizer(
            request, folder_backend=_folder_backend_optional(request)
        )
        try:
            result = await migrate_chat_to_supergroup(
                resolved_chat_id,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
        except AccessDenied as exc:
            raise translate_access_error(exc) from exc
        except (BudgetExceededError, AccountSafetyError) as exc:
            translated = translate_safety_or_budget_error(exc)
            assert translated is not None
            raise translated from exc
        except FloodWaitError as exc:
            raise translate_flood_wait_http(_annotate_retry_after(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        return result if isinstance(result, dict) else result.to_dict()

    return router

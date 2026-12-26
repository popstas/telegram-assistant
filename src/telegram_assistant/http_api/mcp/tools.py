"""Telegram operation tools for the optional FastMCP surface."""

from __future__ import annotations

import inspect
import json
import math
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from types import SimpleNamespace
from typing import Any, Literal, NoReturn

from fastapi import HTTPException, status
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import ConfigDict, ValidationError

from telegram_assistant import __version__
from telegram_assistant.access import AccessDenied, AccessLevel
from telegram_assistant.bots import add_bot_to_chat, bind_bot_command
from telegram_assistant.chats import (
    SetTtlRequest,
    decode_chat_photo_base64,
    delete_chat,
    delete_chat_photo,
    edit_chat_about,
    get_admin_log,
    get_future_creator_after_leave,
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
from telegram_assistant.contacts import (
    add_contact,
    delete_contacts,
    list_contacts,
)
from telegram_assistant.entities import AmbiguousEntityError, EntityNotFoundError
from telegram_assistant.folders import (
    AmbiguousChatNameError,
    ChatNotFoundError,
    FolderError,
    FolderIdMismatchError,
    FolderNotFoundError,
    FolderPeerFailureError,
    add_chat_to_folder,
    folder_unread,
    inspect_folder,
    remove_chat_from_folder,
    resolve_chat_in_folder,
)
from telegram_assistant.groups import (
    ContactSpec,
    GroupCreateFailed,
    GroupCreateNeedsReview,
    GroupCreatePending,
    GroupCreateRequest,
    GroupLayoutSetFailed,
    GroupLayoutSetNeedsReview,
    GroupLayoutSetPending,
    GroupRenameFailed,
    GroupRenameNeedsReview,
    GroupRenamePending,
    GroupRenameRequest,
    LayoutSetRequest,
    create_group,
    get_topics_layout,
    rename_group,
    set_topics_layout,
)
from telegram_assistant.groups.service import (
    BackfillReserveAdminsRequest,
    BackfillReserveBotsRequest,
    backfill_reserve_admins,
    backfill_reserve_bots,
)
from telegram_assistant.health import collect_health
from telegram_assistant.http_api.access import (
    build_authorizer,
    delete_only_session_messages_default,
    edit_only_session_messages_default,
    resolve_entity_chat_id,
    resolver_optional,
    sent_message_registry,
    translate_access_error,
    translate_entity_error,
)
from telegram_assistant.http_api.bots import (
    BotAddBody,
    BotBindBody,
    _bot_backend_or_503,
)
from telegram_assistant.http_api.chats import (
    ChatAboutBody,
    ChatArchiveBody,
    ChatDefaultRightsBody,
    ChatDeleteBody,
    ChatLeaveBody,
    ChatMigrateBody,
    ChatPhotoDeleteBody,
    ChatPhotoSetBody,
    ChatSettingsBody,
    ChatTransferOwnershipBody,
    ChatTtlBody,
    _build_ttl_pacer,
    _chat_manage_backend_or_503,
    _chat_ttl_backend_or_503,
    inspect_chat_for_request,
    validate_chat_inspect_args,
)
from telegram_assistant.http_api.chats import (
    _folder_backend_optional as _chat_folder_backend_optional,
)
from telegram_assistant.http_api.contacts import (
    ContactAddBody,
    ContactDeleteBody,
    _contacts_backend_or_503,
)
from telegram_assistant.http_api.contacts import (
    _folder_backend_optional as _contacts_folder_backend_optional,
)
from telegram_assistant.http_api.folders import AddChatRequest
from telegram_assistant.http_api.groups import (
    BackfillAdminsBody,
    BackfillBotsBody,
    ContactBody,
    GroupCreateBody,
    _bound_backfill_delays,
    _build_group_pacer,
    translate_safety_or_budget_error,
)
from telegram_assistant.http_api.groups import (
    _backends_or_503 as _group_backends_or_503,
)
from telegram_assistant.http_api.groups import (
    _store_or_503 as _group_store_or_503,
)
from telegram_assistant.http_api.invites import (
    HandleAllJoinRequestsBody,
    HandleJoinRequestBody,
    InviteCheckBody,
    InviteCreateBody,
    InviteDeleteRevokedBody,
    InviteEditBody,
    InviteJoinBody,
    InviteRevokeBody,
    _build_invite_pacer,
    _invite_backend_or_503,
)
from telegram_assistant.http_api.invites import (
    _folder_backend_optional as _invite_folder_backend_optional,
)
from telegram_assistant.http_api.mcp.watcher_tools import register_watcher_mcp_tools
from telegram_assistant.http_api.members import (
    BulkMemberAddBody,
    BulkMemberItemBody,
    BulkMemberRemoveBody,
    BulkMemberRemoveItemBody,
    MemberDemoteBody,
    MemberPromoteBody,
    MemberRestrictBody,
    MemberSetRankBody,
    MemberUnbanBody,
    _build_member_pacer,
    _member_backend_or_503,
    _member_list_backend_or_503,
    _member_remove_backend_or_503,
    _protected_users_for_request,
    translate_member_error,
)
from telegram_assistant.http_api.members import (
    _folder_backend_optional as _member_folder_backend_optional,
)
from telegram_assistant.http_api.members import (
    _store_or_503 as _member_store_or_503,
)
from telegram_assistant.http_api.members import (
    _worker_queue_for_request as _member_worker_queue_for_request,
)
from telegram_assistant.http_api.messages import (
    DeleteBody,
    DownloadBody,
    EditBody,
    ForwardBody,
    MessageSendBody,
    PinBody,
    ReactionBody,
    UnpinBody,
    _build_pin_pacer,
    _delete_backend_or_503,
    _download_backend_or_503,
    _edit_backend_or_503,
    _forward_backend_or_503,
    _message_backend_or_503,
    _pin_backend_or_503,
    _reaction_backend_or_503,
    _read_backend_or_503,
    _resolve_download_dir,
    _search_backend_or_503,
)
from telegram_assistant.http_api.messages import (
    _folder_backend_optional as _message_folder_backend_optional,
)
from telegram_assistant.http_api.messages import (
    _folder_backend_or_503 as _message_folder_backend_or_503,
)
from telegram_assistant.http_api.messages import (
    _store_or_503 as _message_store_or_503,
)
from telegram_assistant.http_api.messages import (
    _topic_backend_optional as _message_topic_backend_optional,
)
from telegram_assistant.http_api.messages import (
    _translate_folder_error as _message_translate_folder_error,
)
from telegram_assistant.http_api.notifications import (
    MuteBody,
    UnmuteBody,
)
from telegram_assistant.http_api.notifications import (
    _backend_or_503 as _notification_backend_or_503,
)
from telegram_assistant.http_api.notifications import (
    _folder_backend_optional as _notification_folder_backend_optional,
)
from telegram_assistant.http_api.notifications import (
    _resolve_target as _notification_resolve_target,
)
from telegram_assistant.http_api.stories import require_account_level_access
from telegram_assistant.http_api.topics import (
    BulkTopicItemBody,
    TopicCloseBody,
    TopicCreateBody,
    TopicEditBody,
    TopicOpenBody,
    TopicPinBody,
    TopicToggleGeneralBody,
    _enforce_write,
    _resolve_chat_id,
    _resolve_chat_id_generic,
    _topic_backend_or_503,
    _validate_chat_ref,
)
from telegram_assistant.http_api.topics import (
    _folder_backend_optional as _topic_folder_backend_optional,
)
from telegram_assistant.http_api.topics import (
    _store_or_503 as _topic_store_or_503,
)
from telegram_assistant.http_api.topics import (
    _worker_queue_for_request as _topic_worker_queue_for_request,
)
from telegram_assistant.invites import (
    check_invite_link,
    create_invite_link,
    delete_revoked_invite_links,
    edit_invite_link,
    get_primary_invite_link,
    handle_all_join_requests,
    handle_join_request,
    join_by_invite_link,
    list_invite_importers,
    list_invite_links,
    list_join_requests,
    revoke_invite_link,
)
from telegram_assistant.invites.service import _UNSET
from telegram_assistant.members import (
    DEFAULT_MEMBER_LIST_LIMIT,
    BulkMemberAddFailed,
    BulkMemberAddNeedsReview,
    BulkMemberAddPending,
    BulkMemberAddRequest,
    BulkMemberItem,
    BulkMemberRemoveFailed,
    BulkMemberRemoveItem,
    BulkMemberRemoveNeedsReview,
    BulkMemberRemovePending,
    BulkMemberRemoveRequest,
    bulk_add_members,
    bulk_remove_members,
    list_members,
)
from telegram_assistant.members.service import (
    ProtectedAccountError,
    check_protected_member,
    demote_member,
    promote_member,
    restrict_member,
    set_member_rank,
    unban_member,
)
from telegram_assistant.messages import (
    AttachmentError,
    Base64Attachment,
    DeleteMessagesRequest,
    ForwardMessagesRequest,
    MassSendRequest,
    MediaDownloadRequest,
    MessageDeleteForbidden,
    MessageEditForbidden,
    MessageEditRejected,
    MessageEditRequest,
    MessageSendFailed,
    MessageSendNeedsReview,
    MessageSendPending,
    PinMessageRequest,
    ScheduleError,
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
    retry_after_details,
    search_messages,
    send_message,
    set_message_reaction,
    spaced_paragraphs_default,
    unpin_message,
    validate_file_urls,
)
from telegram_assistant.notifications import MuteRequest, mute_chat, unmute_chat
from telegram_assistant.persistence.models import OperationStatus
from telegram_assistant.persistence.store import (
    IdempotencyConflictError,
    OperationNotFoundError,
    OperationStore,
)
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    RoleSelectionError,
    has_account_registry,
    resolve_account,
)
from telegram_assistant.telegram_client.roles import request_fingerprint
from telegram_assistant.telegram_client.session import SessionLockError
from telegram_assistant.topics import (
    AmbiguousTopicNameError,
    BulkTopicCreateFailed,
    BulkTopicCreateNeedsReview,
    BulkTopicCreatePending,
    BulkTopicCreateRequest,
    BulkTopicItem,
    TopicCloseFailed,
    TopicCloseNeedsReview,
    TopicClosePending,
    TopicCloseRequest,
    TopicCreateFailed,
    TopicCreateNeedsReview,
    TopicCreatePending,
    TopicCreateRequest,
    TopicNotFoundError,
    TopicOpenFailed,
    TopicOpenNeedsReview,
    TopicOpenPending,
    TopicOpenRequest,
    TopicRenameFailed,
    TopicRenameNeedsReview,
    TopicRenamePending,
    TopicRenameRequest,
    bulk_create_topics,
    close_topic,
    create_topic,
    delete_topic,
    edit_topic,
    list_topics,
    open_topic,
    pin_topic,
    rename_topic,
    resolve_topic_id_by_name,
    set_general_topic_hidden,
)
from telegram_assistant.worker.queue import FloodWaitError

AppStateProvider = Callable[[], Any]
MCP_ADMIN_SCOPE = "telegram:admin"


class McpToolError(RuntimeError):
    """JSON-encoded MCP tool error payload."""


class _McpRequest:
    """Minimal request adapter for existing request-scoped HTTP helpers."""

    def __init__(self, state: Any) -> None:
        self.app = SimpleNamespace(state=state)


READ_LOCAL = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
READ_TELEGRAM = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
WRITE_IDEMPOTENT = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
WRITE_NONDESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
WRITE_DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=True,
    openWorldHint=True,
)


_selected_state: ContextVar[Any | None] = ContextVar("mcp_account_state", default=None)


def _request(provider: AppStateProvider) -> _McpRequest:
    selected = _selected_state.get()
    return _McpRequest(selected if selected is not None else provider())


def _status_error_code(status_code: int) -> str:
    return {
        status.HTTP_400_BAD_REQUEST: "invalid_request",
        status.HTTP_403_FORBIDDEN: "access_denied",
        status.HTTP_404_NOT_FOUND: "not_found",
        status.HTTP_409_CONFLICT: "conflict",
        status.HTTP_422_UNPROCESSABLE_CONTENT: "invite_only_violation",
        status.HTTP_429_TOO_MANY_REQUESTS: "rate_limited",
        status.HTTP_502_BAD_GATEWAY: "needs_review",
        status.HTTP_503_SERVICE_UNAVAILABLE: "backend_unavailable",
    }.get(status_code, "tool_error")


def _raise_tool_error(
    *,
    code: str,
    status_code: int,
    message: str,
    detail: Any | None = None,
) -> NoReturn:
    payload = {
        "error": code,
        "status": status_code,
        "message": message,
    }
    if detail is not None:
        payload["detail"] = detail
    raise McpToolError(json.dumps(payload, sort_keys=True, default=str))


def _require_mcp_scope(scope: str) -> None:
    token = get_access_token()
    if token is None or scope not in token.scopes:
        _raise_tool_error(
            code="insufficient_scope",
            status_code=status.HTTP_403_FORBIDDEN,
            message=f"Required scope: {scope}",
        )


def _resolve_legacy_chat_id(
    *,
    chat_id: int | None,
    telegram_chat_id: int | None,
) -> int | None:
    if chat_id is not None and telegram_chat_id is not None and chat_id != telegram_chat_id:
        raise ValueError("provide either chat_id or telegram_chat_id, not both")
    return telegram_chat_id if telegram_chat_id is not None else chat_id


def _raise_from_http(exc: HTTPException) -> NoReturn:
    detail = exc.detail
    code = _status_error_code(exc.status_code)
    message = str(detail)
    if isinstance(detail, dict):
        code = str(detail.get("error") or code)
        message = str(detail.get("message") or detail)
    _raise_tool_error(
        code=code,
        status_code=exc.status_code,
        message=message,
        detail=detail,
    )


def _raise_from_exception(exc: Exception) -> NoReturn:
    if isinstance(exc, McpToolError):
        raise exc
    if isinstance(exc, SessionLockError):
        _raise_tool_error(
            code="session_locked",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message=str(exc),
        )
    if isinstance(exc, HTTPException):
        _raise_from_http(exc)
    if isinstance(exc, ValidationError):
        from telegram_assistant.http_api.app import (
            format_validation_error_message,
            redact_validation_errors,
        )

        redacted_errors = redact_validation_errors(exc.errors())
        _raise_tool_error(
            code="invalid_request",
            status_code=status.HTTP_400_BAD_REQUEST,
            message=format_validation_error_message(redacted_errors),
            detail=redacted_errors,
        )
    translated = translate_access_error(exc)
    if translated is not None:
        _raise_from_http(translated)
    translated = translate_entity_error(exc)
    if translated is not None:
        _raise_from_http(translated)
    translated = translate_safety_or_budget_error(exc)
    if translated is not None:
        _raise_from_http(translated)
    translated = translate_member_error(exc)
    if translated is not None:
        _raise_from_http(translated)
    if isinstance(exc, ProtectedAccountError):
        _raise_tool_error(
            code="protected_accounts",
            status_code=status.HTTP_409_CONFLICT,
            message=str(exc),
        )
    if isinstance(exc, FolderNotFoundError | ChatNotFoundError | EntityNotFoundError):
        _raise_tool_error(
            code="not_found",
            status_code=status.HTTP_404_NOT_FOUND,
            message=str(exc),
        )
    if isinstance(
        exc,
        FolderIdMismatchError
        | AmbiguousChatNameError
        | AmbiguousEntityError
        | AmbiguousTopicNameError,
    ):
        detail: dict[str, Any] = {"message": str(exc)}
        code = "conflict"
        if isinstance(exc, AmbiguousChatNameError):
            code = "ambiguous_chat_name"
            detail.update(
                {
                    "chat_name": exc.chat_name,
                    "folder_name": exc.folder_name,
                    "matches": exc.matches,
                }
            )
        if isinstance(exc, AmbiguousEntityError):
            code = "ambiguous_entity"
            detail.update({"entity": exc.ref, "matches": exc.matches})
        if isinstance(exc, AmbiguousTopicNameError):
            code = "ambiguous_topic_name"
            detail.update(
                {
                    "topic_name": exc.topic_name,
                    "telegram_chat_id": exc.telegram_chat_id,
                    "matches": exc.matches,
                }
            )
        _raise_tool_error(
            code=code,
            status_code=status.HTTP_409_CONFLICT,
            message=str(exc),
            detail=detail,
        )
    if isinstance(exc, TopicNotFoundError):
        _raise_tool_error(
            code="not_found",
            status_code=status.HTTP_404_NOT_FOUND,
            message=str(exc),
        )
    if isinstance(exc, FloodWaitError):
        retry_after = getattr(exc, "retry_after_seconds", None) or getattr(
            exc, "seconds", None
        )
        fw_detail = retry_after_details(exc) or {}
        if retry_after is not None:
            fw_detail["retry_after_seconds"] = float(retry_after)
        _raise_tool_error(
            code="rate_limited",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            message=str(exc),
            detail=fw_detail or None,
        )
    if isinstance(exc, FolderPeerFailureError):
        _raise_tool_error(
            code="needs_review",
            status_code=status.HTTP_502_BAD_GATEWAY,
            message=str(exc),
            detail=retry_after_details(exc),
        )
    if isinstance(exc, IdempotencyConflictError):
        _raise_tool_error(
            code="idempotency_conflict",
            status_code=status.HTTP_409_CONFLICT,
            message=str(exc),
        )
    if isinstance(exc, OperationNotFoundError):
        _raise_tool_error(
            code="not_found",
            status_code=status.HTTP_404_NOT_FOUND,
            message=f"operation {exc} not found",
        )
    if isinstance(
        exc,
        GroupCreatePending
        | GroupLayoutSetPending
        | GroupRenamePending
        | MessageSendPending
        | TopicCreatePending
        | BulkTopicCreatePending
        | TopicClosePending
        | TopicOpenPending
        | TopicRenamePending
        | BulkMemberAddPending
        | BulkMemberRemovePending,
    ):
        _raise_tool_error(
            code="pending",
            status_code=status.HTTP_409_CONFLICT,
            message=str(exc),
        )
    if isinstance(
        exc,
        GroupCreateFailed
        | GroupLayoutSetFailed
        | GroupRenameFailed
        | MessageSendFailed
        | TopicCreateFailed
        | BulkTopicCreateFailed
        | TopicCloseFailed
        | TopicOpenFailed
        | TopicRenameFailed
        | BulkMemberAddFailed
        | BulkMemberRemoveFailed,
    ):
        _raise_tool_error(
            code="previous_attempt_failed",
            status_code=status.HTTP_409_CONFLICT,
            message=str(exc),
        )
    if isinstance(
        exc,
        GroupCreateNeedsReview
        | GroupLayoutSetNeedsReview
        | GroupRenameNeedsReview
        | MessageSendNeedsReview
        | TopicCreateNeedsReview
        | BulkTopicCreateNeedsReview
        | TopicCloseNeedsReview
        | TopicOpenNeedsReview
        | TopicRenameNeedsReview
        | BulkMemberAddNeedsReview
        | BulkMemberRemoveNeedsReview,
    ):
        _raise_tool_error(
            code="needs_review",
            status_code=status.HTTP_502_BAD_GATEWAY,
            message=str(exc),
        )
    if isinstance(exc, FolderError):
        translated = _message_translate_folder_error(exc)
        _raise_from_http(translated)
    if isinstance(exc, AccessDenied):
        translated = translate_access_error(exc)
        assert translated is not None
        _raise_from_http(translated)
    if isinstance(exc, MessageDeleteForbidden):
        _raise_tool_error(
            code="delete_forbidden",
            status_code=status.HTTP_403_FORBIDDEN,
            message=str(exc),
            detail={"message_ids": exc.message_ids},
        )
    if isinstance(exc, MessageEditForbidden):
        _raise_tool_error(
            code="edit_forbidden",
            status_code=status.HTTP_403_FORBIDDEN,
            message=str(exc),
            detail={"message_id": exc.message_id},
        )
    if isinstance(exc, MessageEditRejected):
        _raise_tool_error(
            code="edit_rejected",
            status_code=status.HTTP_400_BAD_REQUEST,
            message=str(exc),
            detail={"reason": exc.reason},
        )
    if isinstance(exc, AttachmentError | ScheduleError | ValueError):
        _raise_tool_error(
            code="invalid_request",
            status_code=status.HTTP_400_BAD_REQUEST,
            message=str(exc),
        )
    _raise_tool_error(
        code="tool_error",
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        message=str(exc),
    )


def _store_or_unavailable(request: _McpRequest) -> OperationStore:
    store = getattr(request.app.state, "operation_store", None)
    if store is None:
        _raise_tool_error(
            code="backend_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            message="Operation store is not configured",
        )
    return store


def _operation_summary(store: OperationStore, operation_id: str) -> dict[str, Any]:
    op = store.get_operation(operation_id)
    items = store.list_items(op.id)
    by_status: dict[str, int] = {}
    for item in items:
        by_status[item.status.value] = by_status.get(item.status.value, 0) + 1
    payload = op.to_dict()
    payload["items"] = {
        "total": len(items),
        "by_status": by_status,
        "needs_review": [
            {
                "id": item.id,
                "idempotency_key": item.idempotency_key,
                "error": item.error,
            }
            for item in items
            if item.status is OperationStatus.NEEDS_REVIEW
        ],
    }
    return payload


def _retry_operation(store: OperationStore, operation_id: str, *, dry_run: bool) -> dict[str, Any]:
    op = store.get_operation(operation_id)
    if op.status is OperationStatus.COMPLETED:
        _raise_tool_error(
            code="invalid_request",
            status_code=status.HTTP_400_BAD_REQUEST,
            message=f"operation {operation_id} is completed; nothing to retry",
        )

    if dry_run:
        items = store.list_items(operation_id)
        eligible = [
            item
            for item in items
            if item.status in (OperationStatus.FAILED, OperationStatus.NEEDS_REVIEW)
        ]
        would_reset_operation = op.status is not OperationStatus.PENDING
        planned_actions: list[str] = []
        if would_reset_operation:
            planned_actions.append(
                f"reset operation {operation_id} from {op.status.value} to pending"
            )
        for item in eligible:
            planned_actions.append(
                f"reset item {item.id} (key={item.idempotency_key!r}, "
                f"status={item.status.value}) to pending"
            )
        if not planned_actions:
            planned_actions.append(f"no-op: nothing to reset for operation {operation_id}")
        return {
            "status": "dry_run",
            "dry_run": True,
            "command": "operations.retry",
            "would": (
                f"reset operation {operation_id} "
                f"(and {len(eligible)} item(s)) for retry"
            ),
            "resolved": {
                "operation_id": operation_id,
                "operation_status": op.status.value,
                "operation_type": op.type,
                "would_reset_operation": would_reset_operation,
                "items_to_reset": [
                    {
                        "id": item.id,
                        "idempotency_key": item.idempotency_key,
                        "status": item.status.value,
                        "error": item.error,
                    }
                    for item in eligible
                ],
            },
            "planned_actions": planned_actions,
            "warnings": (
                [
                    f"operation {operation_id} is already pending and has no "
                    "failed/needs_review items; retry would be a no-op"
                ]
                if op.status is OperationStatus.PENDING and not eligible
                else []
            ),
        }

    reset_items = store.reset_items_for_retry(operation_id)
    if op.status is not OperationStatus.PENDING:
        store.reset_operation_for_retry(operation_id)
    return {
        "operation_id": operation_id,
        "operation_reset": op.status is not OperationStatus.PENDING,
        "items_reset": [item.id for item in reset_items],
    }


async def _resolve_message_send(
    request: _McpRequest, body: MessageSendBody
) -> dict[str, Any]:
    backend = _message_backend_or_503(request)  # type: ignore[arg-type]
    store = _message_store_or_503(request)  # type: ignore[arg-type]

    is_mass = (
        body.telegram_chat_id is None
        and body.chat_name is None
        and body.entity is None
        and body.folder_name is not None
        and body.topic_name is not None
    )
    if is_mass:
        topic_backend = _message_topic_backend_optional(request)  # type: ignore[arg-type]
        if topic_backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram topic backend is not available for mass send",
            )
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        authorizer = build_authorizer(request, folder_backend=folder_backend)  # type: ignore[arg-type]
        cfg_for_gate = getattr(request.app.state, "config", None)
        rate_gate = getattr(request.app.state, "rate_gate_store", None)
        account_id = getattr(cfg_for_gate, "account_id", None) if cfg_for_gate is not None else None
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
            ),
            authorizer=authorizer,
            sent_registry=sent_message_registry(request),  # type: ignore[arg-type]
            rate_gate=rate_gate,
            account_id=account_id,
        )
        payload = result.to_dict()
        payload["mode"] = "mass"
        return payload

    if body.entity is not None:
        telegram_chat_id = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
        chat_name_for_log: str | None = None
    elif body.telegram_chat_id is not None:
        telegram_chat_id = body.telegram_chat_id
        chat_name_for_log = None
    else:
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
        telegram_chat_id = chat.chat_id
        chat_name_for_log = chat.title

    telegram_topic_id = body.telegram_topic_id
    topic_name_for_log: str | None = None
    if telegram_topic_id is None and body.topic_name is not None:
        topic_backend = _message_topic_backend_optional(request)  # type: ignore[arg-type]
        if topic_backend is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Telegram topic backend is not available for topic_name resolution",
            )
        telegram_topic_id = await resolve_topic_id_by_name(
            backend=topic_backend,
            telegram_chat_id=telegram_chat_id,
            topic_name=body.topic_name,
        )
        topic_name_for_log = body.topic_name

    resolved_schedule_at = resolve_schedule_at(
        schedule_at=body.schedule_at,
        delay_seconds=body.delay_seconds,
    )
    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
    files = tuple(body.files or ())
    if files:
        await authorizer.require(telegram_chat_id, AccessLevel.WRITE)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "MCP server-local files are not supported; use file_urls "
                "with http(s) URLs"
            ),
        )
    file_urls = tuple(body.file_urls or ())
    validate_file_urls(file_urls)

    base64_files = tuple(
        Base64Attachment(
            filename=att.filename,
            content_b64=att.content_b64,
            mime=att.mime,
        )
        for att in (body.base64_files or ())
    )

    result, op = await send_message(
        backend=backend,
        store=store,
        request=SendMessageRequest(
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
            spaced_paragraphs=(
                body.spaced_paragraphs
                if body.spaced_paragraphs is not None
                else spaced_paragraphs_default(
                    getattr(request.app.state, "config", None)
                )
            ),
            line_breaks=(
                body.line_breaks
                if body.line_breaks is not None
                else line_breaks_default(getattr(request.app.state, "config", None))
            ),
            # Grouping of consecutive media applies to a remote caller's
            # https-media article too; the per-group override is CLI-only.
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
        ),
        authorizer=authorizer,
        sent_registry=sent_message_registry(request),  # type: ignore[arg-type]
        downloader=make_url_downloader() if file_urls else None,
        rate_gate=getattr(request.app.state, "rate_gate_store", None),
        account_id=(
            getattr(getattr(request.app.state, "config", None), "account_id", None)
        ),
    )
    payload = result.to_dict()
    payload["operation_id"] = op.id
    payload["operation_status"] = op.status.value
    payload["mode"] = "targeted"
    return payload


async def _resolve_reaction(request: _McpRequest, body: ReactionBody) -> dict[str, Any]:
    backend = _reaction_backend_or_503(request)  # type: ignore[arg-type]
    if body.entity is not None:
        telegram_chat_id = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
        chat_name_for_log: str | None = None
    elif body.telegram_chat_id is not None:
        telegram_chat_id = body.telegram_chat_id
        chat_name_for_log = None
    else:
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
        telegram_chat_id = chat.chat_id
        chat_name_for_log = chat.title
    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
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
    return result.to_dict()


async def _resolve_forward(request: _McpRequest, body: ForwardBody) -> dict[str, Any]:
    backend = _forward_backend_or_503(request)  # type: ignore[arg-type]
    from_chat_id = (
        await resolve_entity_chat_id(request, body.from_entity)  # type: ignore[arg-type]
        if body.from_entity is not None
        else body.from_chat_id
    )
    to_chat_id = (
        await resolve_entity_chat_id(request, body.to_entity)  # type: ignore[arg-type]
        if body.to_entity is not None
        else body.to_chat_id
    )
    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
    result = await forward_messages(
        backend,
        request=ForwardMessagesRequest(
            from_chat_id=from_chat_id,  # type: ignore[arg-type]
            to_chat_id=to_chat_id,  # type: ignore[arg-type]
            message_ids=tuple(body.message_ids),
        ),
        authorizer=authorizer,
    )
    return result.to_dict()


async def _resolve_delete(request: _McpRequest, body: DeleteBody) -> dict[str, Any]:
    backend = _delete_backend_or_503(request)  # type: ignore[arg-type]
    if body.entity is not None:
        telegram_chat_id = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
        chat_name_for_log: str | None = None
    elif body.telegram_chat_id is not None:
        telegram_chat_id = body.telegram_chat_id
        chat_name_for_log = None
    else:
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
        telegram_chat_id = chat.chat_id
        chat_name_for_log = chat.title

    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
    only_session = await authorizer.delete_only_session_messages(
        telegram_chat_id,
        default=delete_only_session_messages_default(request),  # type: ignore[arg-type]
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
        sent_registry=sent_message_registry(request),  # type: ignore[arg-type]
        only_session_messages=only_session,
    )
    return result.to_dict()


async def _resolve_edit(request: _McpRequest, body: EditBody) -> dict[str, Any]:
    backend = _edit_backend_or_503(request)  # type: ignore[arg-type]
    if body.entity is not None:
        telegram_chat_id = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
        chat_name_for_log: str | None = None
    elif body.telegram_chat_id is not None:
        telegram_chat_id = body.telegram_chat_id
        chat_name_for_log = None
    else:
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
        telegram_chat_id = chat.chat_id
        chat_name_for_log = chat.title

    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
    only_session = await authorizer.edit_only_session_messages(
        telegram_chat_id,
        default=edit_only_session_messages_default(request),  # type: ignore[arg-type]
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
        sent_registry=sent_message_registry(request),  # type: ignore[arg-type]
        only_session_messages=only_session,
    )
    return result.to_dict()


async def _resolve_pin(request: _McpRequest, body: PinBody) -> dict[str, Any]:
    backend = _pin_backend_or_503(request)  # type: ignore[arg-type]
    if body.entity is not None:
        telegram_chat_id = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
        chat_name_for_log: str | None = None
    elif body.telegram_chat_id is not None:
        telegram_chat_id = body.telegram_chat_id
        chat_name_for_log = None
    else:
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
        telegram_chat_id = chat.chat_id
        chat_name_for_log = chat.title

    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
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
        pacer=_build_pin_pacer(request),  # type: ignore[arg-type]
    )
    return result.to_dict()


async def _resolve_unpin(request: _McpRequest, body: UnpinBody) -> dict[str, Any]:
    backend = _pin_backend_or_503(request)  # type: ignore[arg-type]
    if body.entity is not None:
        telegram_chat_id = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
        chat_name_for_log: str | None = None
    elif body.telegram_chat_id is not None:
        telegram_chat_id = body.telegram_chat_id
        chat_name_for_log = None
    else:
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
        telegram_chat_id = chat.chat_id
        chat_name_for_log = chat.title

    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
    result = await unpin_message(
        backend,
        request=UnpinMessageRequest(
            telegram_chat_id=telegram_chat_id,
            message_id=None if body.unpin_all else body.message_id,
            dry_run=body.dry_run,
            chat_name=chat_name_for_log,
        ),
        authorizer=authorizer,
        pacer=_build_pin_pacer(request),  # type: ignore[arg-type]
    )
    return result.to_dict()


async def _resolve_download(
    request: _McpRequest, body: DownloadBody
) -> dict[str, Any]:
    backend = _download_backend_or_503(request)  # type: ignore[arg-type]
    if body.entity is not None:
        telegram_chat_id = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
        chat_name_for_log: str | None = None
    elif body.telegram_chat_id is not None:
        telegram_chat_id = body.telegram_chat_id
        chat_name_for_log = None
    else:
        folder_backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=body.folder_name or "",
            chat_name=body.chat_name or "",
            folder_id=body.folder_id,
        )
        telegram_chat_id = chat.chat_id
        chat_name_for_log = chat.title

    authorizer = build_authorizer(
        request, folder_backend=_message_folder_backend_optional(request)  # type: ignore[arg-type]
    )
    out_dir = _resolve_download_dir(request, body.out_dir)  # type: ignore[arg-type]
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
    return result.to_dict()


def register_telegram_tools(server: FastMCP[Any], provider: AppStateProvider) -> None:
    """Register all telegram_-prefixed tools on ``server``."""

    def account_tool(**options):
        extra_args: Literal["forbid", "ignore"] | None = options.pop("extra_args", None)
        hide_input_in_errors: bool | None = options.pop("hide_input_in_errors", None)

        def decorate(function):
            signature = inspect.signature(function, eval_str=True)
            parameters = [
                *signature.parameters.values(),
                *(
                    inspect.Parameter(
                        name, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None
                    )
                    for name in ("account_id", "role", "request_id")
                ),
            ]
            name = options.get("name", function.__name__)
            operation_tool = name.startswith("telegram_operations_")
            local_tool = operation_tool or name == "telegram_health"
            admin_tool = operation_tool or name in {
                "telegram_profile_set_username",
                "telegram_profile_update",
                "telegram_profile_set_photo",
                "telegram_profile_delete_photo",
                "telegram_invites_join",
                "telegram_contacts_add",
                "telegram_contacts_delete",
            }
            annotations = options.get("annotations")
            write = annotations is not None and annotations.readOnlyHint is False
            is_mutating_tool = (
                not getattr(annotations, "readOnlyHint", False)
                and not local_tool
                and name != "telegram_messages_download"
            )

            def _quarantine_from_store(store_obj: Any, target_account: str) -> dict[str, Any] | None:
                if store_obj is None:
                    return None
                get_fn = getattr(store_obj, "get_quarantine", None)
                if not callable(get_fn):
                    return None
                try:
                    return get_fn(target_account)
                except Exception:
                    return None

            def _find_quarantine(
                target_account: str,
                *,
                root: Any,
                runtime: Any,
                registry: Any,
                state: Any = None,
            ) -> dict[str, Any] | None:
                for candidate_state in (root, state):
                    if candidate_state is None:
                        continue
                    record = _quarantine_from_store(
                        getattr(candidate_state, "rate_gate_store", None),
                        target_account,
                    )
                    if record is not None:
                        return record
                apps_map = getattr(runtime, "_apps", None) if runtime is not None else None
                if isinstance(apps_map, dict):
                    child_app = apps_map.get(target_account)
                    if child_app is not None:
                        record = _quarantine_from_store(
                            getattr(getattr(child_app, "state", None), "rate_gate_store", None),
                            target_account,
                        )
                        if record is not None:
                            return record
                get_reg = getattr(registry, "get_quarantine", None) if registry is not None else None
                if callable(get_reg):
                    try:
                        return get_reg(
                            target_account,
                            database_path=getattr(runtime, "database_path", None),
                        )
                    except Exception:
                        return None
                return None

            def _raise_if_quarantined(target_account: str, record: dict[str, Any] | None) -> None:
                if record is None:
                    return
                until_ts = record.get("until_ts")
                retry_after = (
                    max(1, int(math.ceil(float(until_ts) - time.time())))
                    if until_ts is not None
                    else None
                )
                reason = str(record.get("reason") or "quarantined")
                detail: dict[str, Any] = {
                    "error": "account_quarantined",
                    "account_id": target_account,
                    "reason": reason,
                }
                if retry_after is not None:
                    detail["retry_after_seconds"] = retry_after
                _raise_tool_error(
                    code="account_quarantined",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    message=f"Account '{target_account}' is quarantined: {reason}",
                    detail=detail,
                )

            @wraps(function)
            async def selected_call(*args, account_id=None, role=None, request_id=None, **kwargs):
                root = provider()
                selected = account_id
                try:
                    if admin_tool:
                        _require_mcp_scope(MCP_ADMIN_SCOPE)
                    config = root.config
                    runtime = getattr(root, "account_runtime", None)
                    bound = None
                    if write or is_mutating_tool:
                        bound = signature.bind(*args, **kwargs)
                        bound.apply_defaults()
                    is_dry_run = bound is not None and bound.arguments.get("dry_run") is True
                    if account_id is not None and (role is not None or request_id is not None):
                        raise RoleSelectionError("account_id is mutually exclusive with role and request_id")
                    if request_id is not None and role is None and not operation_tool:
                        raise RoleSelectionError("request_id requires role")
                    if role is not None or request_id is not None:
                        if runtime is None:
                            raise HTTPException(503, "Account runtime is unavailable")
                        if operation_tool:
                            if request_id is None:
                                raise RoleSelectionError("Operation tools require account_id or a bound request_id")
                            assignment = await runtime.role_assignment(request_id, role=role)
                            selected = assignment.account_id
                        else:
                            fingerprint = None
                            if write and request_id is not None and bound is not None:
                                fingerprint = request_fingerprint("mcp", name, bound.arguments)
                            selected = await runtime.resolve_role(
                                role, request_id, write=write, fingerprint=fingerprint
                            )
                    else:
                        if write and len(config.accounts) > 1 and account_id is None:
                            raise ValueError(
                                "Specify account_id explicitly for a multi-account mutation or select a role"
                            )
                        selected, _ = resolve_account(config, account_id)

                    registry = getattr(runtime, "registry", None)
                    if is_mutating_tool and not is_dry_run and role is None and request_id is None:
                        _raise_if_quarantined(
                            selected,
                            _find_quarantine(
                                selected,
                                root=root,
                                runtime=runtime,
                                registry=registry,
                            ),
                        )

                    # Keep injected single-account backends and their lifecycle intact.
                    if has_account_registry(config) or (
                        registry is not None and has_account_registry(registry.config)
                    ):
                        if runtime is None:
                            raise HTTPException(503, "Account runtime is unavailable")
                        if local_tool or role is not None:
                            state = await runtime.get_state(selected, connect=False)
                        else:
                            state = await runtime.get_state(selected)
                    else:
                        state = root
                    if is_mutating_tool and not is_dry_run and role is None and request_id is None:
                        _raise_if_quarantined(
                            selected,
                            _quarantine_from_store(
                                getattr(state, "rate_gate_store", None),
                                selected,
                            ),
                        )
                    token = _selected_state.set(state)
                    try:
                        result = await function(*args, **kwargs)
                    finally:
                        _selected_state.reset(token)
                    return {**result, "account_id": selected}
                except Exception as exc:
                    try:
                        if isinstance(exc, RoleSelectionError):
                            selected = exc.account_id or selected
                            _raise_from_http(HTTPException(exc.status_code, detail=exc.detail()))
                        _raise_from_exception(exc)
                    except McpToolError as error:
                        payload = json.loads(str(error))
                        payload["account_id"] = selected
                        raise McpToolError(
                            json.dumps(payload, sort_keys=True, default=str)
                        ) from exc

            selected_call.__signature__ = signature.replace(parameters=parameters)
            registered = server.tool(**options)(selected_call)

            from telegram_assistant.http_api.app import is_secret_field_name

            should_hide_input = (
                bool(hide_input_in_errors)
                if hide_input_in_errors is not None
                else any(is_secret_field_name(p) for p in signature.parameters)
            )
            if extra_args is not None or should_hide_input:
                tool_obj = server._tool_manager.get_tool(name)
                if tool_obj is not None:
                    cfg_kwargs: dict[str, Any] = {"arbitrary_types_allowed": True}
                    if extra_args is not None:
                        cfg_kwargs["extra"] = extra_args
                    if should_hide_input:
                        cfg_kwargs["hide_input_in_errors"] = True
                    old_model = tool_obj.fn_metadata.arg_model
                    new_model = type(
                        old_model.__name__,
                        (old_model,),
                        {"model_config": ConfigDict(**cfg_kwargs)},
                    )
                    tool_obj.fn_metadata.arg_model = new_model
                    tool_obj.parameters = new_model.model_json_schema(by_alias=True)

            return registered

        return decorate

    @server.tool(name="telegram_accounts_list", annotations=READ_LOCAL, structured_output=True)
    async def telegram_accounts_list() -> dict[str, Any]:
        """List configured account IDs and labels without connecting or exposing credentials."""
        return {"accounts": AccountRegistry(provider().config).list_accounts()}

    @account_tool(
        name="telegram_health",
        annotations=READ_LOCAL,
        structured_output=True,
    )
    async def telegram_health() -> dict[str, Any]:
        """Return the assistant health report."""
        request = _request(provider)
        try:
            report = await collect_health(
                request.app.state.config,
                session_manager=request.app.state.session_manager,
                database_path=request.app.state.database_path,
            )
            payload: dict[str, Any] = report.to_dict()
            payload["version"] = __version__
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_recent",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_messages_recent(
        chat_id: int | None = None,
        entity: str | None = None,
        limit: int = 5,
        minutes: int | None = None,
    ) -> dict[str, Any]:
        """Return recent messages from a chat.

        ``minutes`` optionally restricts the result to messages newer than
        ``now - minutes`` (composed with ``limit``).
        """
        request = _request(provider)
        try:
            if (chat_id is None) == (entity is None):
                raise ValueError("provide exactly one of chat_id or entity")
            backend = _read_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = (
                await resolve_entity_chat_id(request, entity)  # type: ignore[arg-type]
                if entity is not None
                else chat_id
            )
            authorizer = build_authorizer(
                request,
                folder_backend=_message_folder_backend_optional(request),  # type: ignore[arg-type]
            )
            messages = await get_recent_messages(
                backend=backend,
                chat_id=resolved_chat_id,  # type: ignore[arg-type]
                limit=limit,
                minutes=minutes,
                authorizer=authorizer,
            )
            return {
                "telegram_chat_id": resolved_chat_id,
                "limit": limit,
                "minutes": minutes,
                "count": len(messages),
                "messages": [message.to_dict() for message in messages],
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_search",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_messages_search(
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
        """Text-search a chat's messages, newest-first (READ).

        ``query`` is required. ``from_user`` optionally narrows to one sender,
        ``topic_id`` scopes the search to one forum topic, and ``minutes``
        restricts the result to messages newer than ``now - minutes`` (composed
        with ``limit``).

        ``from_date``/``to_date`` are the fixed-range alternative to ``minutes``:
        both required together, timezone-aware, inclusive, and validated by the
        shared domain rules. The result echoes them normalised to UTC.
        """
        request = _request(provider)
        try:
            if (chat_id is None) == (entity is None):
                raise ValueError("provide exactly one of chat_id or entity")
            # Validated before the backend lookup so a bad range never reaches
            # Telegram; the same ValueError text every surface reports.
            applied_range = normalize_search_range(
                from_date=from_date, to_date=to_date, minutes=minutes
            )
            backend = _search_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = (
                await resolve_entity_chat_id(request, entity)  # type: ignore[arg-type]
                if entity is not None
                else chat_id
            )
            authorizer = build_authorizer(
                request,
                folder_backend=_message_folder_backend_optional(request),  # type: ignore[arg-type]
            )
            messages = await search_messages(
                backend=backend,
                chat_id=resolved_chat_id,  # type: ignore[arg-type]
                query=query,
                from_user=from_user,
                limit=limit,
                minutes=minutes,
                topic_id=topic_id,
                from_date=from_date,
                to_date=to_date,
                authorizer=authorizer,
            )
            return {
                "telegram_chat_id": resolved_chat_id,
                "query": query,
                "from_user": from_user,
                "limit": limit,
                "minutes": minutes,
                "topic_id": topic_id,
                "from_date": (
                    applied_range[0].isoformat()
                    if applied_range is not None
                    else None
                ),
                "to_date": (
                    applied_range[1].isoformat()
                    if applied_range is not None
                    else None
                ),
                "count": len(messages),
                "messages": [message.to_dict() for message in messages],
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_send",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_messages_send(
        text: str = "",
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        telegram_topic_id: int | None = None,
        topic_name: str | None = None,
        operation_id: str | None = None,
        file_urls: list[str] | None = None,
        base64_files: list[dict[str, Any]] | None = None,
        schedule_at: datetime | None = None,
        delay_seconds: int | None = None,
        reply_to_message_id: int | None = None,
        rich_markdown: str | None = None,
        spaced_paragraphs: bool | None = None,
        line_breaks: bool | None = None,
        parse_mode: str | None = None,
        silent: bool = False,
        link_preview: bool = True,
        voice_note: bool = False,
        video_note: bool = False,
        force_document: bool = False,
        spoiler: bool = False,
        invert_media: bool = False,
    ) -> dict[str, Any]:
        """Send a message to a chat (targeted by ``entity`` or ``telegram_chat_id``).

        ``base64_files`` are inline attachments ``[{filename, mime, content_b64}]``
        decoded to a temp file and sent (max 1 MB each); ``file_urls`` carry
        http(s) URLs downloaded server-side before the send. Chat targeting goes
        through the entity resolver; folder/chat-name and server-local ``files``
        are not part of the MCP surface.

        ``rich_markdown`` sends a Telegram rich message (article) instead: the
        markdown source (headings, tables, quotes, fenced code, media by public
        https URL; up to 32 768 chars) is parsed by the server. It is mutually
        exclusive with ``text`` and the attachment fields, and composes with
        ``telegram_topic_id``/``reply_to_message_id``/``schedule_at``.

        ``spaced_paragraphs`` (rich sends only — an error without
        ``rich_markdown``) inserts a U+00A0 spacer paragraph between paragraphs
        and before headings, so the article is not rendered as a wall of text.
        Leave it unset to follow the server default (normally on); pass
        ``false`` to keep the author's own spacing. That switches off the
        spacer pass only — consecutive media blocks are still grouped into
        ``<tg-collage>``/``<tg-slideshow>`` per the server's
        ``rich_markdown_grouping`` setting, which this surface cannot override.
        ``line_breaks`` (rich sends only — an error without ``rich_markdown``)
        splits each line of a paragraph into its own paragraph, so the single
        newlines the author wrote survive instead of being folded into spaces by
        the server's markdown parser. Leave it unset to follow the server
        default (normally on).

        Non-fatal notes about the article (block/media budget) come back in the
        result's ``warnings``.
        """
        request = _request(provider)
        try:
            body = MessageSendBody(
                text=text,
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                telegram_topic_id=telegram_topic_id,
                topic_name=topic_name,
                operation_id=operation_id,
                file_urls=file_urls,
                base64_files=base64_files,
                schedule_at=schedule_at,
                delay_seconds=delay_seconds,
                reply_to_message_id=reply_to_message_id,
                rich_markdown=rich_markdown,
                spaced_paragraphs=spaced_paragraphs,
                line_breaks=line_breaks,
                parse_mode=parse_mode,
                silent=silent,
                link_preview=link_preview,
                voice_note=voice_note,
                video_note=video_note,
                force_document=force_document,
                spoiler=spoiler,
                invert_media=invert_media,
            )
            return await _resolve_message_send(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_forward",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_messages_forward(
        message_ids: list[int],
        from_chat_id: int | None = None,
        from_entity: str | int | None = None,
        to_chat_id: int | None = None,
        to_entity: str | int | None = None,
    ) -> dict[str, Any]:
        """Forward messages from one chat to another."""
        request = _request(provider)
        try:
            body = ForwardBody(
                message_ids=message_ids,
                from_chat_id=from_chat_id,
                from_entity=from_entity,
                to_chat_id=to_chat_id,
                to_entity=to_entity,
            )
            return await _resolve_forward(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_react",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_messages_react(
        message_id: int,
        emoji: str | None = None,
        clear: bool = False,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Set or clear an emoji reaction on a message."""
        request = _request(provider)
        try:
            body = ReactionBody(
                message_id=message_id,
                emoji=emoji,
                clear=clear,
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
            )
            return await _resolve_reaction(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_delete",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_messages_delete(
        message_ids: list[int],
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        revoke: bool = True,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Delete messages from a chat (DELETE-gated).

        Honors ``telegram.access.delete_only_session_messages`` (default true):
        when active, only messages this server process sent can be deleted.
        """
        request = _request(provider)
        try:
            body = DeleteBody(
                message_ids=message_ids,
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
                revoke=revoke,
                dry_run=dry_run,
                force=force,
            )
            return await _resolve_delete(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_edit",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_messages_edit(
        message_id: int,
        text: str,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Edit the text/caption of a sent message (WRITE-gated).

        Honors ``telegram.access.edit_only_session_messages`` (default true):
        when active, only messages this server process sent can be edited.
        """
        request = _request(provider)
        try:
            body = EditBody(
                message_id=message_id,
                text=text,
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            return await _resolve_edit(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_pin",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_messages_pin(
        message_id: int,
        silent: bool = False,
        pm_oneside: bool = False,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Pin a message in a target chat (WRITE-gated).

        ``silent`` suppresses the pin service notification; ``pm_oneside`` pins
        only on the acting side of a private chat.
        """
        request = _request(provider)
        try:
            body = PinBody(
                message_id=message_id,
                silent=silent,
                pm_oneside=pm_oneside,
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            return await _resolve_pin(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_unpin",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_messages_unpin(
        message_id: int | None = None,
        unpin_all: bool = False,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Unpin a message (or all pinned messages) in a chat (WRITE-gated).

        Provide either a positive ``message_id`` (unpin one) or
        ``unpin_all=true`` (unpin every pinned message).
        """
        request = _request(provider)
        try:
            body = UnpinBody(
                message_id=message_id,
                unpin_all=unpin_all,
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            return await _resolve_unpin(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_download",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_messages_download(
        message_id: int,
        out_dir: str | None = None,
        max_bytes: int | None = None,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Download the media of an existing message to a server-side file (READ).

        Reading the source message is READ-gated, but the tool writes a local
        file (a non-destructive side effect), so it is not annotated read-only.
        ``out_dir`` is an optional server-side directory confined to
        ``telegram.download_root`` (defaults to the system temp directory) — a
        value escaping the root is rejected, so a READ-only identity cannot pick
        an arbitrary write location; the response reports the saved path plus
        size/mime. No bytes are streamed back in this iteration.
        """
        request = _request(provider)
        try:
            body = DownloadBody(
                message_id=message_id,
                out_dir=out_dir,
                max_bytes=max_bytes,
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            return await _resolve_download(request, body)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_groups_create",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_groups_create(
        title: str,
        external_ref: int | str | None = None,
        planfix_task_id: int | str | None = None,
        about: str | None = None,
        admins: list[str] | None = None,
        members: list[str] | None = None,
        managers: list[str] | None = None,
        contacts: list[dict[str, str]] | None = None,
        reserve_admins: list[str] | None = None,
        reserve_members: list[str] | None = None,
        skip_reserve: bool = False,
        enable_topics: bool | None = None,
        topics_layout: Literal["list", "tabs"] | None = None,
        create_invite_link: bool | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        skip_folder: bool = False,
        invite_only: bool | None = None,
    ) -> dict[str, Any]:
        """Create a Telegram supergroup.

        ``contacts`` is an optional list of ``{"phone", "name"}`` entries: each
        is imported into the account's Telegram contacts (the phone is
        normalised) and then added as a regular member — use it for users only
        reachable by phone number.
        """
        request = _request(provider)
        try:
            body = GroupCreateBody(
                title=title,
                external_ref=external_ref,
                planfix_task_id=planfix_task_id,
                about=about,
                admins=admins or [],
                members=members or [],
                managers=managers or [],
                contacts=[ContactBody(**c) for c in (contacts or [])],
                reserve_admins=reserve_admins,
                reserve_members=reserve_members,
                skip_reserve=skip_reserve,
                enable_topics=enable_topics,
                topics_layout=topics_layout,
                create_invite_link=create_invite_link,
                folder_name=folder_name,
                folder_id=folder_id,
                skip_folder=skip_folder,
                invite_only=invite_only,
            )
            config = request.app.state.config
            backend, folder_backend = _group_backends_or_503(request)  # type: ignore[arg-type]
            store = _group_store_or_503(request)  # type: ignore[arg-type]
            if not body.skip_folder and folder_backend is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=(
                        "Telegram folder backend is not available; "
                        "set skip_folder=true to create the group without folder placement"
                    ),
                )
            result, op = await create_group(
                backend=backend,
                folder_backend=folder_backend,
                store=store,
                config=config.telegram,
                request=GroupCreateRequest(
                    title=body.title,
                    external_ref=body.effective_external_ref,
                    about=body.about,
                    admins=body.admins,
                    members=body.members,
                    managers=body.managers,
                    contacts=[
                        ContactSpec(phone=c.phone, name=c.name)
                        for c in body.contacts
                    ],
                    reserve_admins=body.reserve_admins,
                    reserve_members=body.reserve_members,
                    skip_reserve=body.skip_reserve,
                    enable_topics=body.enable_topics,
                    topics_layout=body.topics_layout,
                    create_invite_link=body.create_invite_link,
                    folder_name=body.folder_name,
                    folder_id=body.folder_id,
                    skip_folder=body.skip_folder,
                    invite_only=body.invite_only,
                ),
                plugins=getattr(request.app.state, "plugin_registry", None),
                authorizer=build_authorizer(request, folder_backend=folder_backend),  # type: ignore[arg-type]
                pacer=_build_group_pacer(request),  # type: ignore[arg-type]
                rate_gate=getattr(request.app.state, "rate_gate_store", None),
                account_id=getattr(config, "account_id", None),
            )
            payload = result.to_dict()
            payload["operation_id"] = op.id
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_layout",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_layout(
        chat_id: int,
        layout: Literal["list", "tabs"] | None = None,
    ) -> dict[str, Any]:
        """Read or set a group's forum topics layout."""
        request = _request(provider)
        try:
            backend, folder_backend = _group_backends_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(request, folder_backend=folder_backend)  # type: ignore[arg-type]
            if layout is None:
                await authorizer.require(chat_id, AccessLevel.READ)
                current = await get_topics_layout(
                    backend=backend,
                    telegram_chat_id=chat_id,
                )
                return {"chat_id": chat_id, "layout": current}
            await authorizer.require(chat_id, AccessLevel.WRITE)
            store = _group_store_or_503(request)  # type: ignore[arg-type]
            config = getattr(request.app.state, "config", None)
            result, op = await set_topics_layout(
                backend=backend,
                store=store,
                request=LayoutSetRequest(
                    telegram_chat_id=chat_id,
                    layout=layout,
                ),
                rate_gate=getattr(request.app.state, "rate_gate_store", None),
                account_id=getattr(config, "account_id", None),
            )
            payload = result.to_dict()
            payload["operation_id"] = op.id
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_groups_rename",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_groups_rename(
        new_title: str,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Rename a Telegram supergroup (WRITE-gated, idempotent by target title)."""
        request = _request(provider)
        try:
            _validate_chat_ref(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
            )
            # Reuse the group backend factory: rename is a thin WRITE op on the
            # supergroup, so no dedicated rename backend is warranted.
            backend, folder_backend = _group_backends_or_503(request)  # type: ignore[arg-type]
            store = _group_store_or_503(request)  # type: ignore[arg-type]
            chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(request, folder_backend=folder_backend)  # type: ignore[arg-type]
            config = getattr(request.app.state, "config", None)
            result, op = await rename_group(
                backend=backend,
                store=store,
                request=GroupRenameRequest(
                    telegram_chat_id=chat_id,
                    new_title=new_title,
                    reason=reason,
                ),
                authorizer=authorizer,
                rate_gate=getattr(request.app.state, "rate_gate_store", None),
                account_id=getattr(config, "account_id", None),
            )
            payload = result.to_dict()
            payload["operation_id"] = op.id
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_create",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_create(
        topic_name: str,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        external_ref: int | str | None = None,
        planfix_task_id: int | str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Create a forum topic in a Telegram group."""
        request = _request(provider)
        try:
            body = TopicCreateBody(
                topic_name=topic_name,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                external_ref=external_ref,
                planfix_task_id=planfix_task_id,
                message=message,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            store = _topic_store_or_503(request)  # type: ignore[arg-type]
            chat_id = await _resolve_chat_id(body, request)  # type: ignore[arg-type]
            await _enforce_write(request, chat_id)  # type: ignore[arg-type]
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result, op = await create_topic(
                backend=backend,
                store=store,
                request=TopicCreateRequest(
                    telegram_chat_id=chat_id,
                    topic_name=body.topic_name,
                    external_ref=body.effective_external_ref,
                    message=body.message,
                ),
                plugins=request.app.state.plugin_registry,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            payload = result.to_dict()
            payload["operation_id"] = op.id
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_bulk_create",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_bulk_create(
        items: list[dict[str, Any]],
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        continue_on_error: bool = True,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Create several forum topics in a Telegram group."""
        request = _request(provider)
        try:
            _validate_chat_ref(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
            )
            parsed_items = [BulkTopicItemBody(**item) for item in items]
            body_items = [
                BulkTopicItem(
                    topic_name=item.topic_name,
                    external_ref=item.effective_external_ref,
                    message=item.message,
                )
                for item in parsed_items
            ]
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            store = _topic_store_or_503(request)  # type: ignore[arg-type]
            chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            await _enforce_write(request, chat_id)  # type: ignore[arg-type]
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result, op = await bulk_create_topics(
                backend=backend,
                store=store,
                queue=_topic_worker_queue_for_request(request),  # type: ignore[arg-type]
                request=BulkTopicCreateRequest(
                    telegram_chat_id=chat_id,
                    items=tuple(body_items),
                    continue_on_error=continue_on_error,
                    operation_id=operation_id,
                ),
                plugins=request.app.state.plugin_registry,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            payload = result.to_dict()
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_close",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_topics_close(
        topic_id: int | None = None,
        topic_name: str | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Close a forum topic."""
        request = _request(provider)
        try:
            if (topic_id is None) == (topic_name is None):
                raise ValueError("provide exactly one of topic_id or topic_name")
            if topic_id is not None and topic_id <= 0:
                raise ValueError("topic_id must be a positive integer")
            body = TopicCloseBody(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                reason=reason,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            store = _topic_store_or_503(request)  # type: ignore[arg-type]
            chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.telegram_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            await _enforce_write(request, chat_id)  # type: ignore[arg-type]
            effective_topic_id = (
                topic_id
                if topic_id is not None
                else await resolve_topic_id_by_name(
                    backend=backend,
                    telegram_chat_id=chat_id,
                    topic_name=topic_name or "",
                )
            )
            cfg_for_gate = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(cfg_for_gate, "account_id", None) if cfg_for_gate is not None else None
            result, op = await close_topic(
                backend=backend,
                store=store,
                request=TopicCloseRequest(
                    telegram_chat_id=chat_id,
                    telegram_topic_id=effective_topic_id,
                    reason=body.reason,
                ),
                rate_gate=rate_gate,
                account_id=account_id,
            )
            payload = result.to_dict()
            payload["operation_id"] = op.id
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_open",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_open(
        topic_id: int | None = None,
        topic_name: str | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Reopen a closed forum topic."""
        request = _request(provider)
        try:
            if (topic_id is None) == (topic_name is None):
                raise ValueError("provide exactly one of topic_id or topic_name")
            if topic_id is not None and topic_id <= 0:
                raise ValueError("topic_id must be a positive integer")
            body = TopicOpenBody(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                reason=reason,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            store = _topic_store_or_503(request)  # type: ignore[arg-type]
            chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.telegram_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            await _enforce_write(request, chat_id)  # type: ignore[arg-type]
            effective_topic_id = (
                topic_id
                if topic_id is not None
                else await resolve_topic_id_by_name(
                    backend=backend,
                    telegram_chat_id=chat_id,
                    topic_name=topic_name or "",
                )
            )
            cfg_for_gate = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(cfg_for_gate, "account_id", None) if cfg_for_gate is not None else None
            result, op = await open_topic(
                backend=backend,
                store=store,
                request=TopicOpenRequest(
                    telegram_chat_id=chat_id,
                    telegram_topic_id=effective_topic_id,
                    reason=body.reason,
                ),
                rate_gate=rate_gate,
                account_id=account_id,
            )
            payload = result.to_dict()
            payload["operation_id"] = op.id
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_rename",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_rename(
        new_title: str,
        topic_id: int | None = None,
        topic_name: str | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Rename a forum topic (WRITE-gated, idempotent by target title)."""
        request = _request(provider)
        try:
            if (topic_id is None) == (topic_name is None):
                raise ValueError("provide exactly one of topic_id or topic_name")
            if topic_id is not None and topic_id <= 0:
                raise ValueError("topic_id must be a positive integer")
            _validate_chat_ref(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            store = _topic_store_or_503(request)  # type: ignore[arg-type]
            chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            await _enforce_write(request, chat_id)  # type: ignore[arg-type]
            effective_topic_id = (
                topic_id
                if topic_id is not None
                else await resolve_topic_id_by_name(
                    backend=backend,
                    telegram_chat_id=chat_id,
                    topic_name=topic_name or "",
                )
            )
            cfg_for_gate = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(cfg_for_gate, "account_id", None) if cfg_for_gate is not None else None
            result, op = await rename_topic(
                backend=backend,
                store=store,
                request=TopicRenameRequest(
                    telegram_chat_id=chat_id,
                    telegram_topic_id=effective_topic_id,
                    new_title=new_title,
                    reason=reason,
                ),
                rate_gate=rate_gate,
                account_id=account_id,
            )
            payload = result.to_dict()
            payload["operation_id"] = op.id
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_list",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_members_list(
        chat_id: int | None = None,
        entity: str | None = None,
        limit: int = DEFAULT_MEMBER_LIST_LIMIT,
        query: str | None = None,
        filter: str = "all",
        user: str | None = None,
    ) -> dict[str, Any]:
        """List a chat's participants, or check whether one user is a member.

        ``user`` answers membership for a single user with one request (and is
        mutually exclusive with ``query``) — use it to check many chats cheaply.
        ``filter`` is one of ``all``, ``admins``, ``bots``.
        """
        request = _request(provider)
        try:
            if (chat_id is None) == (entity is None):
                raise ValueError("provide exactly one of chat_id or entity")
            backend = _member_list_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = (
                await resolve_entity_chat_id(request, entity)  # type: ignore[arg-type]
                if entity is not None
                else chat_id
            )
            authorizer = build_authorizer(
                request,
                folder_backend=_member_folder_backend_optional(request),  # type: ignore[arg-type]
            )
            result = await list_members(
                backend=backend,
                chat_id=resolved_chat_id,  # type: ignore[arg-type]
                limit=limit,
                query=query,
                filter=filter,
                user=user,
                authorizer=authorizer,
            )
            return {
                "telegram_chat_id": resolved_chat_id,
                "limit": limit,
                "query": query,
                "filter": filter,
                **result.to_dict(),
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_inspect",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_chats_inspect(
        chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        raw: bool = False,
    ) -> dict[str, Any]:
        """Read one chat's metadata: TTL, description, counts, rights (READ-gated).

        Answers "what is this chat" for every peer kind with one flat payload —
        auto-delete ``ttl_period``, ``about``, member counts, slow mode,
        restrictions, our own rights — so a caller can read a field without
        branching on whether the target is a supergroup, a channel or a private
        chat. Target it with exactly one of ``chat_id``, ``entity``, or
        ``chat_name`` (which requires ``folder_name``, optionally cross-checked
        by ``folder_id``). It never writes: there is no way to *change* any of
        these settings through this tool.

        ``raw`` is accepted only so it can be rejected — the serialized Telethon
        objects are CLI-only, and silently dropping the flag would look like an
        empty raw payload.
        """
        request = _request(provider)
        try:
            return await inspect_chat_for_request(
                request,  # type: ignore[arg-type]
                chat_id=chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                raw=raw,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_add",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_members_add(
        items: list[dict[str, Any]],
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        continue_on_error: bool = True,
        operation_id: str | None = None,
        add_admins: bool = False,
        rank: str = "admin",
        invite_only: bool | None = None,
        invite_link: str | None = None,
        invite_link_fallback: bool = False,
    ) -> dict[str, Any]:
        """Add members to a Telegram group."""
        request = _request(provider)
        try:
            body = BulkMemberAddBody(
                items=[
                    BulkMemberItemBody(**{"add_admins": add_admins, "rank": rank, **item})
                    if isinstance(item, dict)
                    else BulkMemberItemBody(**item)
                    for item in items
                ],
                continue_on_error=continue_on_error,
                operation_id=operation_id,
                invite_only=invite_only,
                invite_link=invite_link,
                invite_link_fallback=invite_link_fallback,
            )
            eff_chat_id = _resolve_legacy_chat_id(
                chat_id=chat_id, telegram_chat_id=telegram_chat_id
            )
            _validate_chat_ref(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
            )
            backend = _member_backend_or_503(request)  # type: ignore[arg-type]
            store = _member_store_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            tg_config = getattr(config, "telegram", None) if config is not None else None
            plugins = getattr(request.app.state, "plugin_registry", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result, op = await bulk_add_members(
                backend=backend,
                store=store,
                queue=_member_worker_queue_for_request(request),  # type: ignore[arg-type]
                request=BulkMemberAddRequest(
                    telegram_chat_id=resolved_chat_id,
                    items=tuple(
                        BulkMemberItem(
                            user=item.user,
                            role=item.role,
                            add_admins=item.add_admins,
                            rank=item.rank,
                        )
                        for item in body.items
                    ),
                    continue_on_error=body.continue_on_error,
                    operation_id=body.operation_id,
                    invite_link=body.invite_link,
                    invite_link_fallback=body.invite_link_fallback,
                ),
                authorizer=build_authorizer(
                    request,
                    folder_backend=_member_folder_backend_optional(request),  # type: ignore[arg-type]
                ),
                config=tg_config,
                plugins=plugins,
                invite_only=body.invite_only,
                pacer=_build_member_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
                invite_link=body.invite_link,
            )
            payload = result.to_dict()
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_remove",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_members_remove(
        items: list[dict[str, str]],
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        mode: str = "ban_unban",
        continue_on_error: bool = True,
        operation_id: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Remove members from a Telegram group."""
        request = _request(provider)
        try:
            body = BulkMemberRemoveBody(
                items=[BulkMemberRemoveItemBody(**item) for item in items],
                mode=mode,
                continue_on_error=continue_on_error,
                operation_id=operation_id,
                force=force,
            )
            eff_chat_id = _resolve_legacy_chat_id(
                chat_id=chat_id, telegram_chat_id=telegram_chat_id
            )
            _validate_chat_ref(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
            )
            backend = _member_remove_backend_or_503(request)  # type: ignore[arg-type]
            store = _member_store_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request,
                folder_backend=_member_folder_backend_optional(request),  # type: ignore[arg-type]
            )
            await authorizer.require(resolved_chat_id, AccessLevel.WRITE)
            if not body.force:
                protected = _protected_users_for_request(request)  # type: ignore[arg-type]
                if protected:
                    blocked: list[str] = []
                    for item in body.items:
                        try:
                            await check_protected_member(
                                item.user,
                                protected,
                                force=False,
                                action="remove",
                                dry_run=False,
                                backend=backend,
                            )
                        except ProtectedAccountError:
                            blocked.append(item.user)
                        except ValueError:
                            continue
                    if blocked:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail={
                                "error": "protected_accounts",
                                "message": (
                                    "refusing to remove protected accounts "
                                    "without force=true"
                                ),
                                "users": blocked,
                            },
                        )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result, op = await bulk_remove_members(
                backend=backend,
                store=store,
                queue=_member_worker_queue_for_request(request),  # type: ignore[arg-type]
                request=BulkMemberRemoveRequest(
                    telegram_chat_id=resolved_chat_id,
                    items=tuple(
                        BulkMemberRemoveItem(user=item.user) for item in body.items
                    ),
                    mode=body.mode,
                    continue_on_error=body.continue_on_error,
                    operation_id=body.operation_id,
                ),
                authorizer=authorizer,
                pacer=_build_member_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
            )
            payload = result.to_dict()
            payload["operation_status"] = op.status.value
            return payload
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_folders_inspect",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_folders_inspect(
        folder_name: str,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Inspect a Telegram folder and its chats."""
        request = _request(provider)
        try:
            backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(request, folder_backend=backend)  # type: ignore[arg-type]
            # Mirror of the HTTP route: resolve first so the READ gate sees the
            # folder's own id and a `folder_id:` rule grants an inspect by name.
            try:
                snapshot = await inspect_folder(
                    backend,
                    folder_name=folder_name,
                    folder_id=folder_id,
                )
            except (FolderNotFoundError, FolderIdMismatchError):
                # Mirror of the HTTP route: a resolution failure must not
                # outrank the denial, or an ungranted caller can tell present
                # folders (403) from absent ones (404) and drive a
                # dialog-filter RPC per probe. The gate runs on the requested
                # *name* only: the caller-supplied `folder_id` is unverified
                # here, so applying a `folder_id:` rule to it would let READ on
                # one folder unlock probing every other title.
                await authorizer.require_folder(folder_name, AccessLevel.READ)
                raise
            await authorizer.require_folder(
                snapshot.folder_name,
                AccessLevel.READ,
                folder_id=snapshot.folder_id,
            )
            return snapshot.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_folders_add_chat",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_folders_add_chat(
        folder_name: str,
        chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Add a chat to a Telegram folder."""
        request = _request(provider)
        try:
            body = AddChatRequest(
                chat_id=chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_id=folder_id,
            )
            backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(request, folder_backend=backend)  # type: ignore[arg-type]
            if body.entity is not None:
                chat_ref: str | int = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
            elif body.chat_id is not None:
                chat_ref = body.chat_id
            else:
                try:
                    resolved = await resolve_chat_in_folder(
                        backend,
                        folder_name=folder_name,
                        chat_name=body.chat_name or "",
                        folder_id=body.folder_id,
                    )
                except (FolderNotFoundError, FolderIdMismatchError):
                    await authorizer.require_folder(folder_name, AccessLevel.WRITE)
                    raise
                except (ChatNotFoundError, AmbiguousChatNameError):
                    snapshot = await inspect_folder(
                        backend, folder_name=folder_name, folder_id=body.folder_id
                    )
                    await authorizer.require_folder(
                        snapshot.folder_name,
                        AccessLevel.WRITE,
                        folder_id=snapshot.folder_id,
                    )
                    raise
                chat_ref = resolved.chat_id
            return await add_chat_to_folder(
                backend,
                folder_name=folder_name,
                chat_ref=chat_ref,
                folder_id=body.folder_id,
                authorizer=authorizer,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_folders_remove_chat",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_folders_remove_chat(
        folder_name: str,
        chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Remove a chat from a Telegram folder."""
        request = _request(provider)
        try:
            body = AddChatRequest(
                chat_id=chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_id=folder_id,
            )
            backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(request, folder_backend=backend)  # type: ignore[arg-type]
            if body.entity is not None:
                chat_ref: str | int = await resolve_entity_chat_id(request, body.entity)  # type: ignore[arg-type]
            elif body.chat_id is not None:
                chat_ref = body.chat_id
            else:
                try:
                    resolved = await resolve_chat_in_folder(
                        backend,
                        folder_name=folder_name,
                        chat_name=body.chat_name or "",
                        folder_id=body.folder_id,
                    )
                except (FolderNotFoundError, FolderIdMismatchError):
                    await authorizer.require_folder(folder_name, AccessLevel.WRITE)
                    raise
                except (ChatNotFoundError, AmbiguousChatNameError):
                    snapshot = await inspect_folder(
                        backend, folder_name=folder_name, folder_id=body.folder_id
                    )
                    await authorizer.require_folder(
                        snapshot.folder_name,
                        AccessLevel.WRITE,
                        folder_id=snapshot.folder_id,
                    )
                    raise
                chat_ref = resolved.chat_id
            return await remove_chat_from_folder(
                backend,
                folder_name=folder_name,
                chat_ref=chat_ref,
                folder_id=body.folder_id,
                authorizer=authorizer,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_notifications_mute",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_notifications_mute(
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        duration_hours: int | None = None,
    ) -> dict[str, Any]:
        """Mute a chat's notifications."""
        request = _request(provider)
        try:
            body = MuteBody(
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
                duration_hours=duration_hours,
            )
            backend = _notification_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id, chat_name_for_log = await _notification_resolve_target(
                request, body  # type: ignore[arg-type]
            )
            result = await mute_chat(
                backend,
                request=MuteRequest(
                    telegram_chat_id=resolved_chat_id,
                    duration_hours=body.duration_hours,
                    chat_name=chat_name_for_log,
                ),
                authorizer=build_authorizer(
                    request,
                    folder_backend=_notification_folder_backend_optional(request),  # type: ignore[arg-type]
                ),
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_notifications_unmute",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_notifications_unmute(
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Unmute a chat's notifications."""
        request = _request(provider)
        try:
            body = UnmuteBody(
                telegram_chat_id=telegram_chat_id,
                entity=entity,
                chat_name=chat_name,
                folder_name=folder_name,
                folder_id=folder_id,
            )
            backend = _notification_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id, chat_name_for_log = await _notification_resolve_target(
                request, body  # type: ignore[arg-type]
            )
            result = await unmute_chat(
                backend,
                request=MuteRequest(
                    telegram_chat_id=resolved_chat_id,
                    chat_name=chat_name_for_log,
                ),
                authorizer=build_authorizer(
                    request,
                    folder_backend=_notification_folder_backend_optional(request),  # type: ignore[arg-type]
                ),
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_operations_status",
        annotations=READ_LOCAL,
        structured_output=True,
    )
    async def telegram_operations_status(operation_id: str) -> dict[str, Any]:
        """Inspect a persisted operation."""
        request = _request(provider)
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            return _operation_summary(_store_or_unavailable(request), operation_id)
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_operations_retry",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_operations_retry(
        operation_id: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Reset a failed or needs-review operation for retry."""
        request = _request(provider)
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            return _retry_operation(
                _store_or_unavailable(request),
                operation_id,
                dry_run=dry_run,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_groups_backfill_admins",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_groups_backfill_admins(
        chat_ids: list[int] | None = None,
        reserve_admins: list[str] | None = None,
        dry_run: bool = False,
        step_delay_seconds: float | None = None,
        group_delay_seconds: float | None = None,
        jitter_ratio: float | None = None,
        rank: str = "admin",
    ) -> dict[str, Any]:
        """Backfill missing reserve_admins with add_admins=true across groups."""
        request = _request(provider)
        try:
            body = BackfillAdminsBody(
                chat_ids=chat_ids,
                reserve_admins=reserve_admins,
                dry_run=dry_run,
                step_delay_seconds=step_delay_seconds,
                group_delay_seconds=group_delay_seconds,
                jitter_ratio=jitter_ratio,
                rank=rank,
            )
            config = request.app.state.config
            backend, folder_backend = _group_backends_or_503(request)  # type: ignore[arg-type]
            store = getattr(request.app.state, "operation_store", None)
            if body.chat_ids is None and store is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Operation store is not configured",
                )
            member_list_factory = getattr(
                request.app.state, "member_list_backend_factory", None
            )
            member_list_backend = (
                member_list_factory(request)
                if member_list_factory is not None
                else None
            )
            authorizer = build_authorizer(request, folder_backend=folder_backend)  # type: ignore[arg-type]
            pacer = _build_member_pacer(request)  # type: ignore[arg-type]
            eff_step, eff_group = _bound_backfill_delays(
                request,  # type: ignore[arg-type]
                dry_run=body.dry_run,
                step_delay_seconds=body.step_delay_seconds,
                group_delay_seconds=body.group_delay_seconds,
                pacer=pacer,
                tg_config=config.telegram,
            )
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None)
            result = await backfill_reserve_admins(
                backend=backend,
                config=config.telegram,
                store=store,
                member_list_backend=member_list_backend,
                request=BackfillReserveAdminsRequest(
                    reserve_admins=body.reserve_admins,
                    chat_ids=body.chat_ids,
                    dry_run=body.dry_run,
                    step_delay_seconds=eff_step,
                    group_delay_seconds=eff_group,
                    jitter_ratio=body.jitter_ratio,
                    rank=body.rank,
                ),
                authorizer=authorizer,
                pacer=pacer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_list",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_topics_list(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        query: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List forum topics in a Telegram supergroup (READ-gated)."""
        request = _request(provider)
        try:
            if limit < 1 or limit > 500:
                raise ValueError("limit must be between 1 and 500")
            eff_chat_id = _resolve_legacy_chat_id(
                chat_id=chat_id, telegram_chat_id=telegram_chat_id
            )
            _validate_chat_ref(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_topic_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            topics = await list_topics(
                resolved_chat_id,
                backend=backend,
                query=query,
                limit=limit,
                authorizer=authorizer,
            )
            return {
                "telegram_chat_id": resolved_chat_id,
                "count": len(topics),
                "topics": [t.to_dict() for t in topics],
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_pin",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_pin(
        topic_id: int,
        pinned: bool = True,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Pin or unpin a forum topic in a Telegram supergroup (WRITE-gated)."""
        request = _request(provider)
        try:
            body = TopicPinBody(
                topic_id=topic_id,
                pinned=pinned,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_topic_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result = await pin_topic(
                resolved_chat_id,
                body.topic_id,
                backend=backend,
                pinned=body.pinned,
                dry_run=body.dry_run,
                authorizer=authorizer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_delete",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_topics_delete(
        topic_id: int,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Permanently delete a forum topic and its message history (requires force=True, DELETE-gated)."""
        request = _request(provider)
        try:
            if topic_id <= 0:
                raise ValueError("topic_id must be a positive integer")
            eff_chat_id = _resolve_legacy_chat_id(
                chat_id=chat_id, telegram_chat_id=telegram_chat_id
            )
            _validate_chat_ref(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_topic_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result = await delete_topic(
                resolved_chat_id,
                topic_id,
                force=force,
                backend=backend,
                dry_run=dry_run,
                authorizer=authorizer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_edit_about",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_chats_edit_about(
        about: str = "",
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Update a chat's description/about text (WRITE-gated, no-op if unchanged)."""
        request = _request(provider)
        try:
            body = ChatAboutBody(
                about=about,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await edit_chat_about(
                resolved_chat_id,
                body.about,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_leave",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_chats_leave(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Leave a supergroup, channel, or basic group (WRITE-gated; requires force=True if creator)."""
        request = _request(provider)
        try:
            body = ChatLeaveBody(
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                force=force,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await leave_chat(
                resolved_chat_id,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_settings",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_chats_settings(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        slowmode_seconds: int | None = None,
        noforwards: bool | None = None,
        hidden_prehistory: bool | None = None,
        participants_hidden: bool | None = None,
        antispam: bool | None = None,
        join_to_send: bool | None = None,
        join_request: bool | None = None,
        forum_enabled: bool | None = None,
        view_forum_as_messages: bool | None = None,
        signatures_enabled: bool | None = None,
        profiles_enabled: bool | None = None,
        discussion_group: str | int | None = None,
        unlink_discussion_group: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Toggle slowmode, noforwards, pre-history, participants_hidden, antispam, join_to_send, join_request, forum_enabled, view_forum_as_messages, signatures, or discussion group."""
        request = _request(provider)
        try:
            body = ChatSettingsBody(
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                slowmode_seconds=slowmode_seconds,
                noforwards=noforwards,
                hidden_prehistory=hidden_prehistory,
                participants_hidden=participants_hidden,
                antispam=antispam,
                join_to_send=join_to_send,
                join_request=join_request,
                forum_enabled=forum_enabled,
                view_forum_as_messages=view_forum_as_messages,
                signatures_enabled=signatures_enabled,
                profiles_enabled=profiles_enabled,
                discussion_group=discussion_group,
                unlink_discussion_group=unlink_discussion_group,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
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
                resolver=resolver_optional(request),  # type: ignore[arg-type]
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_set_ttl",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_chats_set_ttl(
        ttl: str | int,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Set or clear a chat's auto-delete TTL period (WRITE-gated, paced)."""
        request = _request(provider)
        try:
            body = ChatTtlBody(
                ttl=ttl,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            period = (
                int(body.ttl)
                if isinstance(body.ttl, int) and not isinstance(body.ttl, bool)
                else parse_ttl(str(body.ttl))
            )
            backend = _chat_ttl_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await set_chat_ttl(
                backend=backend,
                request=SetTtlRequest(
                    telegram_chat_id=resolved_chat_id,
                    period=period,
                    chat_name=(
                        body.chat_name
                        or (str(body.entity) if body.entity is not None else None)
                    ),
                ),
                authorizer=authorizer,
                pacer=_build_ttl_pacer(request),  # type: ignore[arg-type]
                dry_run=body.dry_run,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_demote",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_members_demote(
        user: str,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        rank: str = "",
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Revoke admin privileges for a member without removing them (WRITE-gated)."""
        request = _request(provider)
        try:
            body = MemberDemoteBody(
                user=user,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                rank=rank,
                force=force,
                dry_run=dry_run,
            )
            backend = _member_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            protected = _protected_users_for_request(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_member_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await demote_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                rank=body.rank,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_restrict",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_members_restrict(
        user: str,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        until_date: datetime | int | None = None,
        restrict_send_messages: bool = True,
        restrict_send_media: bool = True,
        restrict_send_stickers: bool = True,
        restrict_send_gifs: bool = True,
        restrict_send_games: bool = True,
        restrict_send_inline: bool = True,
        restrict_embed_links: bool = True,
        restrict_send_polls: bool = True,
        restrict_change_info: bool = False,
        restrict_invite_users: bool = False,
        restrict_pin_messages: bool = False,
        restrict_manage_topics: bool = False,
        restrict_send_photos: bool | None = None,
        restrict_send_videos: bool | None = None,
        restrict_send_roundvideos: bool | None = None,
        restrict_send_audios: bool | None = None,
        restrict_send_voices: bool | None = None,
        restrict_send_docs: bool | None = None,
        restrict_send_plain: bool | None = None,
        restrict_edit_rank: bool = False,
        restrict_send_reactions: bool = False,
        restrict_manage_linked_peers: bool = False,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Restrict or mute a member's permissions without kicking them (WRITE-gated).

        WARNING — POLARITY: Every ``restrict_*`` boolean permission flag follows
        Telegram's ``ChatBannedRights`` polarity: ``True`` RESTRICTS/FORBIDS
        that action and ``False`` ALLOWS it (the opposite of
        ``telegram_chats_default_rights`` ``allow_*`` flags).
        """
        request = _request(provider)
        try:
            body = MemberRestrictBody(
                user=user,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                until_date=until_date,
                restrict_send_messages=restrict_send_messages,
                restrict_send_media=restrict_send_media,
                restrict_send_stickers=restrict_send_stickers,
                restrict_send_gifs=restrict_send_gifs,
                restrict_send_games=restrict_send_games,
                restrict_send_inline=restrict_send_inline,
                restrict_embed_links=restrict_embed_links,
                restrict_send_polls=restrict_send_polls,
                restrict_change_info=restrict_change_info,
                restrict_invite_users=restrict_invite_users,
                restrict_pin_messages=restrict_pin_messages,
                restrict_manage_topics=restrict_manage_topics,
                restrict_send_photos=restrict_send_photos,
                restrict_send_videos=restrict_send_videos,
                restrict_send_roundvideos=restrict_send_roundvideos,
                restrict_send_audios=restrict_send_audios,
                restrict_send_voices=restrict_send_voices,
                restrict_send_docs=restrict_send_docs,
                restrict_send_plain=restrict_send_plain,
                restrict_edit_rank=restrict_edit_rank,
                restrict_send_reactions=restrict_send_reactions,
                restrict_manage_linked_peers=restrict_manage_linked_peers,
                force=force,
                dry_run=dry_run,
            )
            backend = _member_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            protected = _protected_users_for_request(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_member_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await restrict_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                until_date=body.until_date,
                send_messages=body.restrict_send_messages,
                send_media=body.restrict_send_media,
                send_stickers=body.restrict_send_stickers,
                send_gifs=body.restrict_send_gifs,
                send_games=body.restrict_send_games,
                send_inline=body.restrict_send_inline,
                embed_links=body.restrict_embed_links,
                send_polls=body.restrict_send_polls,
                change_info=body.restrict_change_info,
                invite_users=body.restrict_invite_users,
                pin_messages=body.restrict_pin_messages,
                manage_topics=body.restrict_manage_topics,
                send_photos=body.restrict_send_photos,
                send_videos=body.restrict_send_videos,
                send_roundvideos=body.restrict_send_roundvideos,
                send_audios=body.restrict_send_audios,
                send_voices=body.restrict_send_voices,
                send_docs=body.restrict_send_docs,
                send_plain=body.restrict_send_plain,
                edit_rank=body.restrict_edit_rank,
                send_reactions=body.restrict_send_reactions,
                manage_linked_peers=body.restrict_manage_linked_peers,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_unban",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_members_unban(
        user: str,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Lift a ban or restrictions for a user in a chat (WRITE-gated)."""
        request = _request(provider)
        try:
            body = MemberUnbanBody(
                user=user,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _member_remove_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            authorizer = build_authorizer(
                request, folder_backend=_member_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await unban_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                dry_run=body.dry_run,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_folders_unread",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_folders_unread(
        folder_name: str,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Read the unread state of every chat in a Telegram folder (READ-gated)."""
        request = _request(provider)
        try:
            backend = _message_folder_backend_or_503(request)  # type: ignore[arg-type]
            unread_factory = getattr(
                request.app.state, "folder_unread_backend_factory", None
            )
            unread_backend: Any = (
                unread_factory(request) if unread_factory is not None else backend
            )
            if unread_backend is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Telegram folder backend is not available",
                )
            authorizer = build_authorizer(request, folder_backend=backend)  # type: ignore[arg-type]
            try:
                snapshot = await folder_unread(
                    unread_backend,
                    folder_name=folder_name,
                    folder_id=folder_id,
                )
            except (FolderNotFoundError, FolderIdMismatchError):
                await authorizer.require_folder(folder_name, AccessLevel.READ)
                raise
            await authorizer.require_folder(
                snapshot.folder_name,
                AccessLevel.READ,
                folder_id=snapshot.folder_id,
            )
            return snapshot.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_create",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_invites_create(
        chat_id: int | None = None,
        entity: str | int | None = None,
        title: str | None = None,
        expire_seconds: int | None = None,
        usage_limit: int | None = None,
        request_needed: bool = False,
        revoke_permanent: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Create a new invite link for a chat (WRITE-gated)."""
        request = _request(provider)
        try:
            body = InviteCreateBody(
                chat_id=chat_id,
                entity=entity,
                title=title,
                expire_seconds=expire_seconds,
                usage_limit=usage_limit,
                request_needed=request_needed,
                revoke_permanent=revoke_permanent,
                dry_run=dry_run,
            )
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            result = await create_invite_link(
                body.chat_ref,
                backend=backend,
                title=body.title,
                expire_seconds=body.expire_seconds,
                usage_limit=body.usage_limit,
                request_needed=body.request_needed,
                revoke_permanent=body.revoke_permanent,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_list",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_invites_list(
        chat_id: int | None = None,
        entity: str | int | None = None,
        revoked: bool = False,
        limit: int = 50,
        admin: str | int | None = None,
        all_admins: bool = False,
    ) -> dict[str, Any]:
        """List exported invite links for a chat (READ-gated)."""
        request = _request(provider)
        try:
            if (chat_id is None) == (entity is None):
                raise ValueError("provide exactly one of chat_id or entity")
            if limit < 1 or limit > 100:
                raise ValueError("limit must be between 1 and 100")
            chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            invites = await list_invite_links(
                chat_ref,
                backend=backend,
                revoked=revoked,
                limit=limit,
                admin_ref=admin,
                all_admins=all_admins,
                authorizer=authorizer,
                resolver=resolver,
            )
            return {
                "count": len(invites),
                "revoked": revoked,
                "invites": [inv.to_dict() for inv in invites],
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_edit",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_invites_edit(
        link: str,
        chat_id: int | None = None,
        entity: str | int | None = None,
        title: str | None = None,
        expire_seconds: int | None = None,
        usage_limit: int | None = None,
        request_needed: bool | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Edit metadata on an existing invite link (WRITE-gated)."""
        request = _request(provider)
        try:
            body = InviteEditBody(
                chat_id=chat_id,
                entity=entity,
                link=link,
                title=title,
                expire_seconds=expire_seconds,
                usage_limit=usage_limit,
                request_needed=request_needed,
                dry_run=dry_run,
            )
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            result = await edit_invite_link(
                body.chat_ref,
                body.link,
                backend=backend,
                title=body.title if title is not None else _UNSET,
                expire_seconds=(
                    body.expire_seconds if expire_seconds is not None else _UNSET
                ),
                usage_limit=(
                    body.usage_limit if usage_limit is not None else _UNSET
                ),
                request_needed=(
                    body.request_needed if request_needed is not None else _UNSET
                ),
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_revoke",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_invites_revoke(
        link: str,
        chat_id: int | None = None,
        entity: str | int | None = None,
        delete: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Revoke and optionally delete an exported invite link (WRITE-gated)."""
        request = _request(provider)
        try:
            body = InviteRevokeBody(
                chat_id=chat_id,
                entity=entity,
                link=link,
                delete=delete,
                dry_run=dry_run,
            )
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            result = await revoke_invite_link(
                body.chat_ref,
                body.link,
                backend=backend,
                delete=body.delete,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_check",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_invites_check(
        link_or_hash: str,
    ) -> dict[str, Any]:
        """Preview a Telegram invite link or hash without joining."""
        request = _request(provider)
        try:
            body = InviteCheckBody(link_or_hash=link_or_hash)
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            await require_account_level_access(
                request,  # type: ignore[arg-type]
                authorizer=authorizer,
                backend=backend,
                level=AccessLevel.READ,
            )
            preview = await check_invite_link(body.link_or_hash, backend=backend)
            return preview.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_join",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_invites_join(
        link_or_hash: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Join a Telegram chat using an invite link or hash (idempotent, telegram:admin scope required)."""
        request = _request(provider)
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            config = getattr(request.app.state, "config", None)
            tg = getattr(config, "telegram", None) if config is not None else None
            if not bool(getattr(tg, "allow_remote_invite_join", False)):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        "Remote /invites/join is disabled by default; "
                        "set telegram.allow_remote_invite_join: true to enable"
                    ),
                )
            body = InviteJoinBody(link_or_hash=link_or_hash, dry_run=dry_run)
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            await require_account_level_access(
                request,  # type: ignore[arg-type]
                authorizer=authorizer,
                backend=backend,
                level=AccessLevel.WRITE,
            )
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result = await join_by_invite_link(
                body.link_or_hash,
                backend=backend,
                dry_run=body.dry_run,
                pacer=_build_invite_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_requests",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_invites_requests(
        chat_id: int | None = None,
        entity: str | int | None = None,
        link: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List pending join requests for a chat (READ-gated)."""
        request = _request(provider)
        try:
            if (chat_id is None) == (entity is None):
                raise ValueError("provide exactly one of chat_id or entity")
            if limit < 1 or limit > 100:
                raise ValueError("limit must be between 1 and 100")
            chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            requests_list = await list_join_requests(
                chat_ref,
                backend=backend,
                link=link,
                limit=limit,
                authorizer=authorizer,
                resolver=resolver,
            )
            return {
                "count": len(requests_list),
                "requests": [req.to_dict() for req in requests_list],
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_handle_request",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_invites_handle_request(
        user_ref: str | int,
        approved: bool,
        chat_id: int | None = None,
        entity: str | int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Approve or decline a pending join request in a chat (WRITE-gated)."""
        request = _request(provider)
        try:
            body = HandleJoinRequestBody(
                chat_id=chat_id,
                entity=entity,
                user_ref=user_ref,
                approved=approved,
                dry_run=dry_run,
            )
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            result = await handle_join_request(
                body.chat_ref,
                body.user_ref,
                backend=backend,
                approved=body.approved,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_contacts_list",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_contacts_list() -> dict[str, Any]:
        """List saved Telegram contacts without exposing phone numbers."""
        request = _request(provider)
        try:
            backend = _contacts_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_contacts_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            await require_account_level_access(
                request,  # type: ignore[arg-type]
                authorizer=authorizer,
                backend=backend,
                level=AccessLevel.READ,
            )
            contacts = await list_contacts(backend=backend)
            return {
                "count": len(contacts),
                "contacts": [c.to_dict() for c in contacts],
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_contacts_add",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_contacts_add(
        user_ref: str | int,
        first_name: str | None = None,
        last_name: str = "",
        add_phone_privacy_exception: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Add an existing Telegram user by @username or user_id as a contact. Requires telegram:admin scope."""
        request = _request(provider)
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            body = ContactAddBody(
                user_ref=user_ref,
                first_name=first_name,
                last_name=last_name,
                add_phone_privacy_exception=add_phone_privacy_exception,
                dry_run=dry_run,
            )
            backend = _contacts_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_contacts_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            await require_account_level_access(
                request,  # type: ignore[arg-type]
                authorizer=authorizer,
                backend=backend,
                level=AccessLevel.WRITE,
            )
            result = await add_contact(
                body.user_ref,
                backend=backend,
                first_name=body.first_name,
                last_name=body.last_name,
                add_phone_privacy_exception=body.add_phone_privacy_exception,
                dry_run=body.dry_run,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_contacts_delete",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_contacts_delete(
        user_refs: list[str | int],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete one or more Telegram contacts by @username or user_id. Requires telegram:admin scope."""
        request = _request(provider)
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            body = ContactDeleteBody(user_refs=user_refs, dry_run=dry_run)
            backend = _contacts_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_contacts_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            await require_account_level_access(
                request,  # type: ignore[arg-type]
                authorizer=authorizer,
                backend=backend,
                level=AccessLevel.DELETE,
            )
            result = await delete_contacts(
                body.user_refs,
                backend=backend,
                dry_run=body.dry_run,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_bots_add",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_bots_add(
        bot: str | int,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        start_param: str | None = None,
        as_admin: bool = False,
        change_info: bool = False,
        post_messages: bool = False,
        edit_messages: bool = False,
        delete_messages: bool = False,
        ban_users: bool = True,
        invite_users: bool = True,
        pin_messages: bool = True,
        manage_topics: bool = True,
        manage_call: bool = False,
        add_admins: bool = False,
        anonymous: bool = False,
        other: bool = False,
        post_stories: bool = False,
        edit_stories: bool = False,
        delete_stories: bool = False,
        manage_direct_messages: bool = False,
        manage_ranks: bool = False,
        manage_linked_peers: bool = False,
        manage_welcome_messages: bool = False,
        rank: str = "bot",
        invite_only: bool | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Add a verified Telegram bot to a chat, optionally promoting it to admin (WRITE-gated)."""
        request = _request(provider)
        try:
            body = BotAddBody(
                bot=bot,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                start_param=start_param,
                as_admin=as_admin,
                change_info=change_info,
                post_messages=post_messages,
                edit_messages=edit_messages,
                delete_messages=delete_messages,
                ban_users=ban_users,
                invite_users=invite_users,
                pin_messages=pin_messages,
                manage_topics=manage_topics,
                manage_call=manage_call,
                add_admins=add_admins,
                anonymous=anonymous,
                other=other,
                post_stories=post_stories,
                edit_stories=edit_stories,
                delete_stories=delete_stories,
                manage_direct_messages=manage_direct_messages,
                manage_ranks=manage_ranks,
                manage_linked_peers=manage_linked_peers,
                manage_welcome_messages=manage_welcome_messages,
                rank=rank,
                invite_only=invite_only,
                dry_run=dry_run,
            )
            backend = _bot_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            tg_config = getattr(config, "telegram", None) if config is not None else None
            plugins = getattr(request.app.state, "plugin_registry", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            authorizer = build_authorizer(
                request, folder_backend=_member_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            result = await add_bot_to_chat(
                resolved_chat_id,
                body.bot,
                backend=backend,
                start_param=body.start_param,
                as_admin=body.as_admin,
                change_info=body.change_info,
                post_messages=body.post_messages,
                edit_messages=body.edit_messages,
                delete_messages=body.delete_messages,
                ban_users=body.ban_users,
                invite_users=body.invite_users,
                pin_messages=body.pin_messages,
                manage_topics=body.manage_topics,
                manage_call=body.manage_call,
                add_admins=body.add_admins,
                anonymous=body.anonymous,
                other=body.other,
                post_stories=body.post_stories,
                edit_stories=body.edit_stories,
                delete_stories=body.delete_stories,
                manage_direct_messages=body.manage_direct_messages,
                manage_ranks=body.manage_ranks,
                manage_linked_peers=body.manage_linked_peers,
                manage_welcome_messages=body.manage_welcome_messages,
                rank=body.rank,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
                config=tg_config,
                plugins=plugins,
                invite_only=body.invite_only,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_bots_bind",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_bots_bind(
        command: str,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        topic_id: int | None = None,
        topic_name: str | None = None,
        bot: str | None = None,
        wait_seconds: float = 5.0,
        cleanup: bool = False,
        cleanup_delay_seconds: float = 0.0,
        cleanup_jitter_ratio: float = 0.0,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Send a bot slash command in a chat/topic, inspect the reply, and optionally clean up (WRITE-gated)."""
        request = _request(provider)
        try:
            body = BotBindBody(
                command=command,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                topic_id=topic_id,
                topic_name=topic_name,
                bot=bot,
                wait_seconds=wait_seconds,
                cleanup=cleanup,
                cleanup_delay_seconds=cleanup_delay_seconds,
                cleanup_jitter_ratio=cleanup_jitter_ratio,
                dry_run=dry_run,
            )
            backend = _bot_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            plugins = getattr(request.app.state, "plugin_registry", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            authorizer = build_authorizer(
                request, folder_backend=_member_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            topic_backend = _message_topic_backend_optional(request)  # type: ignore[arg-type]
            result = await bind_bot_command(
                resolved_chat_id,
                body.command,
                backend=backend,
                topic_id=body.topic_id,
                topic_name=body.topic_name,
                bot_ref=body.bot,
                wait_seconds=body.wait_seconds,
                cleanup=body.cleanup,
                cleanup_delay_seconds=body.cleanup_delay_seconds,
                cleanup_jitter_ratio=body.cleanup_jitter_ratio,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
                topic_backend=topic_backend,
                config=config,
                plugins=plugins,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_promote",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_members_promote(
        user: str,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        change_info: bool = True,
        post_messages: bool = False,
        edit_messages: bool = False,
        delete_messages: bool = True,
        ban_users: bool = True,
        invite_users: bool = True,
        pin_messages: bool = True,
        manage_topics: bool = True,
        manage_call: bool = True,
        add_admins: bool = False,
        anonymous: bool = False,
        other: bool = True,
        post_stories: bool = False,
        edit_stories: bool = False,
        delete_stories: bool = False,
        manage_direct_messages: bool = False,
        manage_ranks: bool = False,
        manage_linked_peers: bool = False,
        manage_welcome_messages: bool = False,
        rank: str = "admin",
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Promote a member to admin with granular ChatAdminRights (WRITE-gated)."""
        request = _request(provider)
        try:
            body = MemberPromoteBody(
                user=user,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                change_info=change_info,
                post_messages=post_messages,
                edit_messages=edit_messages,
                delete_messages=delete_messages,
                ban_users=ban_users,
                invite_users=invite_users,
                pin_messages=pin_messages,
                manage_topics=manage_topics,
                manage_call=manage_call,
                add_admins=add_admins,
                anonymous=anonymous,
                other=other,
                post_stories=post_stories,
                edit_stories=edit_stories,
                delete_stories=delete_stories,
                manage_direct_messages=manage_direct_messages,
                manage_ranks=manage_ranks,
                manage_linked_peers=manage_linked_peers,
                manage_welcome_messages=manage_welcome_messages,
                rank=rank,
                force=force,
                dry_run=dry_run,
            )
            backend = _member_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            protected = _protected_users_for_request(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_member_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await promote_member(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                change_info=body.change_info,
                post_messages=body.post_messages,
                edit_messages=body.edit_messages,
                delete_messages=body.delete_messages,
                ban_users=body.ban_users,
                invite_users=body.invite_users,
                pin_messages=body.pin_messages,
                manage_topics=body.manage_topics,
                manage_call=body.manage_call,
                add_admins=body.add_admins,
                anonymous=body.anonymous,
                other=body.other,
                post_stories=body.post_stories,
                edit_stories=body.edit_stories,
                delete_stories=body.delete_stories,
                manage_direct_messages=body.manage_direct_messages,
                manage_ranks=body.manage_ranks,
                manage_linked_peers=body.manage_linked_peers,
                manage_welcome_messages=body.manage_welcome_messages,
                rank=body.rank,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_members_set_rank",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_members_set_rank(
        user: str,
        rank: str = "",
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Set or clear a custom participant rank/title in a chat (WRITE-gated)."""
        request = _request(provider)
        try:
            body = MemberSetRankBody(
                user=user,
                rank=rank,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                force=force,
                dry_run=dry_run,
            )
            backend = _member_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            protected = _protected_users_for_request(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_member_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await set_member_rank(
                backend=backend,
                chat_id=resolved_chat_id,
                user=body.user,
                rank=body.rank,
                dry_run=body.dry_run,
                protected_users=protected,
                force=body.force,
                authorizer=authorizer,
                pacer=_build_member_pacer(request),  # type: ignore[arg-type]
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_groups_backfill_bots",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_groups_backfill_bots(
        chat_ids: list[int] | None = None,
        reserve_bots: list[str] | None = None,
        as_admin: bool = False,
        dry_run: bool = False,
        step_delay_seconds: float | None = None,
        group_delay_seconds: float | None = None,
        jitter_ratio: float | None = None,
        rank: str = "bot",
    ) -> dict[str, Any]:
        """Backfill missing configured reserve bots/members across created supergroups."""
        request = _request(provider)
        try:
            body = BackfillBotsBody(
                chat_ids=chat_ids,
                reserve_bots=reserve_bots,
                as_admin=as_admin,
                dry_run=dry_run,
                step_delay_seconds=step_delay_seconds,
                group_delay_seconds=group_delay_seconds,
                jitter_ratio=jitter_ratio,
                rank=rank,
            )
            config = request.app.state.config
            backend, folder_backend = _group_backends_or_503(request)  # type: ignore[arg-type]
            store = getattr(request.app.state, "operation_store", None)
            if body.chat_ids is None and store is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Operation store is not configured",
                )
            member_list_factory = getattr(
                request.app.state, "member_list_backend_factory", None
            )
            member_list_backend = (
                member_list_factory(request)
                if member_list_factory is not None
                else None
            )
            authorizer = build_authorizer(request, folder_backend=folder_backend)  # type: ignore[arg-type]
            pacer = _build_member_pacer(request)  # type: ignore[arg-type]
            eff_step, eff_group = _bound_backfill_delays(
                request,  # type: ignore[arg-type]
                dry_run=body.dry_run,
                step_delay_seconds=body.step_delay_seconds,
                group_delay_seconds=body.group_delay_seconds,
                pacer=pacer,
                tg_config=config.telegram,
            )
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None)
            result = await backfill_reserve_bots(
                backend=backend,
                config=config.telegram,
                store=store,
                member_list_backend=member_list_backend,
                request=BackfillReserveBotsRequest(
                    reserve_bots=body.reserve_bots,
                    chat_ids=body.chat_ids,
                    dry_run=body.dry_run,
                    step_delay_seconds=eff_step,
                    group_delay_seconds=eff_group,
                    jitter_ratio=body.jitter_ratio,
                    as_admin=body.as_admin,
                    rank=body.rank,
                ),
                authorizer=authorizer,
                pacer=pacer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_default_rights",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_chats_default_rights(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        allow_send_messages: bool | None = None,
        allow_send_media: bool | None = None,
        allow_send_stickers: bool | None = None,
        allow_send_gifs: bool | None = None,
        allow_send_games: bool | None = None,
        allow_send_inline: bool | None = None,
        allow_embed_links: bool | None = None,
        allow_send_polls: bool | None = None,
        allow_change_info: bool | None = None,
        allow_invite_users: bool | None = None,
        allow_pin_messages: bool | None = None,
        allow_manage_topics: bool | None = None,
        allow_send_photos: bool | None = None,
        allow_send_videos: bool | None = None,
        allow_send_audios: bool | None = None,
        allow_send_docs: bool | None = None,
        allow_send_voices: bool | None = None,
        allow_send_roundvideos: bool | None = None,
        allow_send_plain: bool | None = None,
        allow_send_reactions: bool | None = None,
        allow_edit_rank: bool | None = None,
        allow_manage_linked_peers: bool | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Update default member permissions for a chat (WRITE-gated, preserves unspecified flags)."""
        request = _request(provider)
        try:
            body = ChatDefaultRightsBody(
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                allow_send_messages=allow_send_messages,
                allow_send_media=allow_send_media,
                allow_send_stickers=allow_send_stickers,
                allow_send_gifs=allow_send_gifs,
                allow_send_games=allow_send_games,
                allow_send_inline=allow_send_inline,
                allow_embed_links=allow_embed_links,
                allow_send_polls=allow_send_polls,
                allow_change_info=allow_change_info,
                allow_invite_users=allow_invite_users,
                allow_pin_messages=allow_pin_messages,
                allow_manage_topics=allow_manage_topics,
                allow_send_photos=allow_send_photos,
                allow_send_videos=allow_send_videos,
                allow_send_audios=allow_send_audios,
                allow_send_docs=allow_send_docs,
                allow_send_voices=allow_send_voices,
                allow_send_roundvideos=allow_send_roundvideos,
                allow_send_plain=allow_send_plain,
                allow_send_reactions=allow_send_reactions,
                allow_edit_rank=allow_edit_rank,
                allow_manage_linked_peers=allow_manage_linked_peers,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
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
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_archive",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_chats_archive(
        archived: bool = True,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Archive or unarchive a chat (WRITE-gated)."""
        request = _request(provider)
        try:
            body = ChatArchiveBody(
                archived=archived,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await set_chat_archived(
                resolved_chat_id,
                backend=backend,
                archived=body.archived,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_admin_log",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_chats_admin_log(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        """Read recent admin-log audit events for a supergroup or channel (READ-gated)."""
        request = _request(provider)
        try:
            eff_chat_id = _resolve_legacy_chat_id(
                chat_id=chat_id, telegram_chat_id=telegram_chat_id
            )
            validate_chat_inspect_args(
                chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                raw=False,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await get_admin_log(
                resolved_chat_id,
                backend=backend,
                query=query,
                limit=limit,
                authorizer=authorizer,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_transfer_ownership",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
        hide_input_in_errors=True,
    )
    async def telegram_chats_transfer_ownership(
        user: str | int,
        password: str | None = None,
        force: bool = False,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Transfer supergroup/group ownership to another user (requires force=True and 2FA password, DELETE-gated)."""
        request = _request(provider)
        try:
            body = ChatTransferOwnershipBody(
                user=user,
                password=password,  # type: ignore[arg-type]
                force=force,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            raw_password = (
                body.password.get_secret_value() if body.password is not None else None
            )
            result = await transfer_chat_ownership(
                resolved_chat_id,
                body.user,
                password=raw_password,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_future_creator",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_chats_future_creator(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Query which member Telegram would promote to owner if the creator leaves (READ-gated)."""
        request = _request(provider)
        try:
            eff_chat_id = _resolve_legacy_chat_id(
                chat_id=chat_id, telegram_chat_id=telegram_chat_id
            )
            validate_chat_inspect_args(
                chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                raw=False,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=eff_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await get_future_creator_after_leave(
                resolved_chat_id,
                backend=backend,
                authorizer=authorizer,
            )
            return result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_set_photo",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_chats_set_photo(
        photo_base64: str,
        filename: str = "chat_photo.jpg",
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Set or replace a supergroup/group avatar photo from base64 image data (WRITE-gated)."""
        request = _request(provider)
        try:
            body = ChatPhotoSetBody(
                photo_base64=photo_base64,
                filename=filename,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            raw_bytes, clean_name = decode_chat_photo_base64(
                body.photo_base64 or "", filename=body.filename
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await set_chat_photo(
                resolved_chat_id,
                photo_bytes=raw_bytes,
                filename=clean_name,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_delete_photo",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_chats_delete_photo(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Remove a supergroup/group avatar photo (WRITE-gated)."""
        request = _request(provider)
        try:
            body = ChatPhotoDeleteBody(
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await delete_chat_photo(
                resolved_chat_id,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_delete",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_chats_delete(
        force: bool = False,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Permanently delete a supergroup/channel or basic group for all members (requires force=True, DELETE-gated)."""
        request = _request(provider)
        try:
            body = ChatDeleteBody(
                force=force,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await delete_chat(
                resolved_chat_id,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_chats_migrate_to_supergroup",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_chats_migrate_to_supergroup(
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Irreversibly upgrade a legacy basic group to a supergroup (requires force=True, WRITE-gated)."""
        request = _request(provider)
        try:
            body = ChatMigrateBody(
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                force=force,
                dry_run=dry_run,
            )
            backend = _chat_manage_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_chat_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            result = await migrate_chat_to_supergroup(
                resolved_chat_id,
                force=body.force,
                backend=backend,
                dry_run=body.dry_run,
                authorizer=authorizer,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_toggle_general",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_toggle_general(
        hidden: bool,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Hide or show the General forum topic (topic_id=1) (WRITE-gated)."""
        request = _request(provider)
        try:
            body = TopicToggleGeneralBody(
                hidden=hidden,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                dry_run=dry_run,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_topic_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result = await set_general_topic_hidden(
                resolved_chat_id,
                backend=backend,
                hidden=body.hidden,
                dry_run=body.dry_run,
                authorizer=authorizer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_topics_edit",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
    )
    async def telegram_topics_edit(
        topic_id: int,
        chat_id: int | None = None,
        telegram_chat_id: int | None = None,
        chat_name: str | None = None,
        entity: str | int | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        title: str | None = None,
        icon_emoji_id: int | None = None,
        closed: bool | None = None,
        hidden: bool | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Edit a forum topic's title, custom emoji icon, closed, or hidden state (WRITE-gated)."""
        request = _request(provider)
        try:
            body = TopicEditBody(
                topic_id=topic_id,
                chat_id=chat_id,
                telegram_chat_id=telegram_chat_id,
                chat_name=chat_name,
                entity=entity,
                folder_name=folder_name,
                folder_id=folder_id,
                title=title,
                icon_emoji_id=icon_emoji_id,
                closed=closed,
                hidden=hidden,
                dry_run=dry_run,
            )
            backend = _topic_backend_or_503(request)  # type: ignore[arg-type]
            resolved_chat_id = await _resolve_chat_id_generic(
                telegram_chat_id=body.effective_chat_id,
                chat_name=body.chat_name,
                entity=body.entity,
                folder_name=body.folder_name,
                folder_id=body.folder_id,
                request=request,  # type: ignore[arg-type]
            )
            authorizer = build_authorizer(
                request, folder_backend=_topic_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            config = getattr(request.app.state, "config", None)
            rate_gate = getattr(request.app.state, "rate_gate_store", None)
            account_id = getattr(config, "account_id", None) if config is not None else None
            result = await edit_topic(
                resolved_chat_id,
                body.topic_id,
                backend=backend,
                title=body.title,
                icon_emoji_id=body.icon_emoji_id,
                closed=body.closed,
                hidden=body.hidden,
                dry_run=body.dry_run,
                authorizer=authorizer,
                rate_gate=rate_gate,
                account_id=account_id,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_primary",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_invites_primary(
        chat_id: int | None = None,
        entity: str | int | None = None,
    ) -> dict[str, Any]:
        """Read the primary permanent invite link for a chat (READ-gated)."""
        request = _request(provider)
        try:
            if (chat_id is None) == (entity is None):
                raise ValueError("provide exactly one of chat_id or entity")
            chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            info = await get_primary_invite_link(
                chat_ref,
                backend=backend,
                authorizer=authorizer,
                resolver=resolver,
            )
            return info.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_importers",
        annotations=READ_TELEGRAM,
        structured_output=True,
    )
    async def telegram_invites_importers(
        chat_id: int | None = None,
        entity: str | int | None = None,
        link: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List users who joined a chat via invite links (READ-gated)."""
        request = _request(provider)
        try:
            if (chat_id is None) == (entity is None):
                raise ValueError("provide exactly one of chat_id or entity")
            if limit < 1 or limit > 100:
                raise ValueError("limit must be between 1 and 100")
            chat_ref: int | str = chat_id if chat_id is not None else entity  # type: ignore[assignment]
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            items = await list_invite_importers(
                chat_ref,
                backend=backend,
                link=link,
                limit=limit,
                authorizer=authorizer,
                resolver=resolver,
            )
            return {
                "count": len(items),
                "importers": [item.to_dict() for item in items],
            }
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_delete_revoked",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_invites_delete_revoked(
        chat_id: int | None = None,
        entity: str | int | None = None,
        admin: str | int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Bulk-delete all revoked invite links for a chat (WRITE-gated)."""
        request = _request(provider)
        try:
            body = InviteDeleteRevokedBody(
                chat_id=chat_id,
                entity=entity,
                admin=admin,
                dry_run=dry_run,
            )
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            result = await delete_revoked_invite_links(
                body.chat_ref,
                backend=backend,
                admin_ref=body.admin,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_invites_handle_all_requests",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
    )
    async def telegram_invites_handle_all_requests(
        approved: bool,
        chat_id: int | None = None,
        entity: str | int | None = None,
        link: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Bulk-approve or bulk-decline all pending join requests in a chat (WRITE-gated)."""
        request = _request(provider)
        try:
            body = HandleAllJoinRequestsBody(
                chat_id=chat_id,
                entity=entity,
                approved=approved,
                link=link,
                dry_run=dry_run,
            )
            backend = _invite_backend_or_503(request)  # type: ignore[arg-type]
            authorizer = build_authorizer(
                request, folder_backend=_invite_folder_backend_optional(request)  # type: ignore[arg-type]
            )
            resolver = resolver_optional(request)  # type: ignore[arg-type]
            result = await handle_all_join_requests(
                body.chat_ref,
                backend=backend,
                approved=body.approved,
                link=body.link,
                dry_run=body.dry_run,
                authorizer=authorizer,
                resolver=resolver,
            )
            return result if isinstance(result, dict) else result.to_dict()
        except Exception as exc:
            _raise_from_exception(exc)

    from telegram_assistant.http_api.mcp.account_admin import register_account_tools
    from telegram_assistant.http_api.mcp.extra_tools import register_extra_telegram_tools
    register_account_tools(server, provider, account_tool)
    register_extra_telegram_tools(server, provider, account_tool)
    register_watcher_mcp_tools(server, provider)

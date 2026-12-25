"""Topic-creation domain shared by HTTP, CLI, and worker.

The :func:`create_topic` function is the single source of truth for the
"create a single forum topic in an existing supergroup" workflow. It handles
topic creation, first-message logic, and idempotency.

Idempotency keys (per the plan's Technical Details):

* ``external_ref`` when present
* ``telegram_chat_id + topic_name`` otherwise

First-message logic, in order:

* ``message`` if provided, otherwise the duplicated topic name — this is the
  *surviving* first message
* when a plugin provides a service message (e.g. ``/task {external_ref}``), the
  plugin posts it as a *second* message via ``after_topic_create`` and, if
  configured, cleans it up — so the surviving first message above is what stays
  visible in the topic
"""

from __future__ import annotations

import inspect
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from telegram_assistant.access.service import AccessLevel, Authorizer
from telegram_assistant.entities.service import EntityResolver
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.observability.logging import get_logger
from telegram_assistant.persistence import idempotency
from telegram_assistant.persistence.models import (
    OperationItemRecord,
    OperationRecord,
    OperationStatus,
)
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    PeerFloodAccountError,
    raise_if_quarantined,
)
from telegram_assistant.worker.queue import (
    BulkItemSpec,
    FloodWaitError,
    WorkerQueue,
)

logger = get_logger(__name__)


class _SafetyAbortSignal(BaseException):
    """Internal control-flow signal to abort ``WorkerQueue.run_bulk`` immediately.

    Inherits from ``BaseException`` (not ``Exception``) so ``WorkerQueue``
    cannot treat an account-level safety incident (``PEER_FLOOD``, frozen,
    banned) as a per-item failure and keep hammering Telegram.
    """

    def __init__(self, error: AccountSafetyError, item_key: str) -> None:
        super().__init__(str(error))
        self.error = error
        self.item_key = item_key


def _alert_type_for_safety_error(exc: AccountSafetyError) -> AlertType:
    if isinstance(exc, PeerFloodAccountError):
        return AlertType.ACCOUNT_PEER_FLOOD
    if isinstance(exc, AccountFrozenError):
        return AlertType.ACCOUNT_FROZEN
    if isinstance(exc, AccountBannedError):
        return AlertType.ACCOUNT_BANNED
    return AlertType.ACCOUNT_FROZEN


def _mark_aborted_item_needs_review(
    store: OperationStore,
    operation_id: str,
    item_key: str,
    reason: str,
) -> None:
    """Transition the aborted pending item (if present) to ``needs_review``."""
    for item in store.list_items(operation_id):
        if item.idempotency_key == item_key and item.status is OperationStatus.PENDING:
            store.mark_item_needs_review(item.id, reason)
            break


async def _record_safety_incident(
    exc: AccountSafetyError,
    *,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    chat_id: int | None = None,
    operation_id: str | None = None,
    operation: str = "topics",
) -> None:
    """Record account quarantine in ``rate_gate`` and emit alert to ``alert_sink``."""
    acct = exc.account_id or account_id or "default"
    if rate_gate is not None:
        record_fn = getattr(rate_gate, "record_quarantine", None)
        if record_fn is not None:
            until_ts = (
                time.time() + float(exc.quarantine_seconds)
                if exc.quarantine_seconds is not None
                else None
            )
            try:
                record_fn(acct, exc.code, until_ts)
            except Exception:
                logger.warning(
                    "failed to record quarantine",
                    account_id=acct,
                    reason=exc.code,
                )
    if alert_sink is not None:
        emit_fn = getattr(alert_sink, "emit", None)
        if emit_fn is not None:
            event = AlertEvent(
                type=_alert_type_for_safety_error(exc),
                message=f"Account safety incident ({exc.code}) on account={acct}: {exc}",
                severity="error",
                context={
                    "account_id": acct,
                    "code": exc.code,
                    "quarantine_seconds": exc.quarantine_seconds,
                    "chat_id": chat_id,
                    "operation_id": operation_id,
                    "operation": operation,
                },
            )
            try:
                await emit_fn(event)
            except Exception:
                logger.warning(
                    "failed to emit safety alert",
                    account_id=acct,
                    code=exc.code,
                )


class TopicError(RuntimeError):
    """Base class for topic-creation failures surfaced to callers."""


class TopicCreateFailed(TopicError):
    """A previous attempt with this idempotency key already failed."""


class TopicCreatePending(TopicError):
    """A concurrent attempt with this idempotency key is still in flight."""


class TopicCreateNeedsReview(TopicError):
    """A previous attempt resulted in ``needs_review`` and must not auto-retry."""


class BulkTopicCreateFailed(TopicError):
    """A previous bulk-create attempt with this ``operation_id`` already failed."""


class BulkTopicCreatePending(TopicError):
    """A concurrent bulk-create attempt with this ``operation_id`` is in flight."""


class TopicCloseFailed(TopicError):
    """A previous close attempt with this idempotency key already failed."""


class TopicClosePending(TopicError):
    """A concurrent close attempt with this idempotency key is in flight."""


class TopicCloseNeedsReview(TopicError):
    """A previous close attempt resulted in needs_review."""


class TopicOpenFailed(TopicError):
    """A previous open attempt with this idempotency key already failed."""


class TopicOpenPending(TopicError):
    """A concurrent open attempt with this idempotency key is in flight."""


class TopicOpenNeedsReview(TopicError):
    """A previous open attempt resulted in needs_review."""


class TopicRenameFailed(TopicError):
    """A previous rename attempt with this idempotency key already failed."""


class TopicRenamePending(TopicError):
    """A concurrent rename attempt with this idempotency key is in flight."""


class TopicRenameNeedsReview(TopicError):
    """A previous rename attempt resulted in needs_review."""


class AmbiguousTopicNameError(TopicError):
    """More than one topic in the chat shares the requested name."""

    def __init__(self, *, topic_name: str, telegram_chat_id: int, matches: list[int]) -> None:
        super().__init__(
            f"topic name {topic_name!r} matches {len(matches)} topics in chat "
            f"{telegram_chat_id}: {matches!r}"
        )
        self.topic_name = topic_name
        self.telegram_chat_id = telegram_chat_id
        self.matches = list(matches)


class TopicNotFoundError(TopicError):
    """No topic with the requested name exists in the chat."""


class BulkTopicCreateNeedsReview(TopicError):
    """A previous bulk-create attempt ended in needs_review; operator must
    reset via ``operations retry`` to resume.
    """


@dataclass(frozen=True)
class TopicCreateRequest:
    """Input shape shared by HTTP, CLI, and tests."""

    telegram_chat_id: int
    topic_name: str
    external_ref: int | str | None = None
    message: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "topic_name": self.topic_name,
            "external_ref": self.external_ref,
            "message": self.message,
        }


@dataclass(frozen=True)
class TopicCreateResult:
    """Result returned by both the live execution and a replay."""

    telegram_chat_id: int
    telegram_topic_id: int
    topic_name: str
    external_ref: int | str | None
    first_message_kind: str
    first_message_text: str | None
    telegram_message_id: int | None
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "topic_name": self.topic_name,
            "external_ref": self.external_ref,
            "first_message_kind": self.first_message_kind,
            "first_message_text": self.first_message_text,
            "telegram_message_id": self.telegram_message_id,
            "replayed": self.replayed,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TopicCreateResult:
        return cls(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            telegram_topic_id=int(payload["telegram_topic_id"]),
            topic_name=str(payload["topic_name"]),
            # Legacy records persisted ``planfix_task_id``; accept both on read.
            external_ref=payload.get("external_ref", payload.get("planfix_task_id")),
            first_message_kind=str(payload.get("first_message_kind", "")),
            first_message_text=payload.get("first_message_text"),
            telegram_message_id=(
                int(payload["telegram_message_id"])
                if payload.get("telegram_message_id") is not None
                else None
            ),
            replayed=True,
        )


@dataclass(frozen=True)
class TopicSummary:
    """One topic surfaced by :meth:`TopicBackend.list_topics`."""

    topic_id: int
    title: str
    closed: bool = False
    pinned: bool = False
    hidden: bool = False
    icon_color: int | None = None
    icon_emoji_id: int | None = None
    unread_count: int = 0

    @property
    def id(self) -> int:
        return self.topic_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.topic_id,
            "topic_id": self.topic_id,
            "title": self.title,
            "closed": self.closed,
            "pinned": self.pinned,
            "hidden": self.hidden,
            "icon_color": self.icon_color,
            "icon_emoji_id": self.icon_emoji_id,
            "unread_count": self.unread_count,
        }


class TopicBackend(Protocol):
    """Telethon-facing operations needed to create a forum topic.

    Tests inject a fake; production wires this to a Telethon adapter.
    """

    async def create_topic(self, *, chat_id: int, name: str) -> int:
        ...

    async def send_message(
        self, *, chat_id: int, text: str, topic_id: int | None = None
    ) -> int:
        ...

    async def close_topic(self, *, chat_id: int, topic_id: int) -> None:
        ...

    async def open_topic(self, *, chat_id: int, topic_id: int) -> None:
        ...

    async def rename_topic(self, *, chat_id: int, topic_id: int, title: str) -> None:
        ...

    async def get_recent_messages(
        self, *, chat_id: int, limit: int, topic_id: int | None = None
    ) -> list[dict[str, Any]]:
        ...

    async def delete_messages(
        self, *, chat_id: int, message_ids: Sequence[int]
    ) -> None:
        ...

    async def list_topics(
        self,
        *,
        chat_id: int,
        query: str | None = None,
        limit: int | None = None,
    ) -> list[TopicSummary]:
        ...

    async def pin_topic(self, *, chat_id: int, topic_id: int, pinned: bool) -> None:
        ...

    async def delete_topic(self, *, chat_id: int, topic_id: int) -> None:
        ...

    async def set_general_topic_hidden(self, *, chat_id: int, hidden: bool) -> None:
        ...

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
        ...


def _first_message(
    *,
    request: TopicCreateRequest,
    plugins: PluginRegistry,
) -> tuple[str, str, bool]:
    """Decide the *surviving* first message and return ``(kind, text, task_pending)``.

    The surviving first message is the explicit ``message`` if provided, else
    the duplicated topic name. ``task_pending`` is ``True`` when a plugin
    provides a service message (e.g. ``/task``) for this topic — in that case
    the plugin posts (and optionally cleans up) that service message as a
    *second* message via ``after_topic_create``, leaving the surviving message
    visible.

    * ``("message", <message>, task_pending)`` when an explicit ``message`` is provided
    * ``("topic_name", <topic_name>, task_pending)`` otherwise
    """
    task = plugins.topic_first_message(external_ref=request.external_ref)
    task_pending = task is not None
    if request.message is not None and request.message.strip():
        return "message", request.message, task_pending
    return "topic_name", request.topic_name, task_pending


async def _execute_create(
    *,
    backend: TopicBackend,
    request: TopicCreateRequest,
    plugins: PluginRegistry,
    on_side_effect_start: Callable[[], None] | None = None,
    on_topic_created: Callable[[int], None] | None = None,
) -> TopicCreateResult:
    topic_id = await backend.create_topic(
        chat_id=request.telegram_chat_id, name=request.topic_name
    )
    # Mark side effects started AFTER create_topic succeeds: a FloodWaitError
    # from CreateForumTopicRequest means Telegram rejected the call without
    # creating a topic, so the pending op can be deleted and retried after 429.
    if on_side_effect_start is not None:
        on_side_effect_start()
    if on_topic_created is not None:
        on_topic_created(topic_id)

    kind, text, task_pending = _first_message(request=request, plugins=plugins)
    message_id: int | None = None
    try:
        # The surviving first message (topic name or explicit message). When a
        # plugin posts a `/task` message afterwards, this is what stays visible.
        message_id = await backend.send_message(
            chat_id=request.telegram_chat_id,
            text=text,
            topic_id=topic_id,
        )
    except (FloodWaitError, AccountSafetyError):
        # When this function runs under the queue's bulk handler, FLOOD_WAIT
        # must propagate so the queue can pause-and-retry the whole item
        # instead of silently producing a topic without its first message;
        # AccountSafetyError must propagate so callers abort and quarantine.
        raise
    except Exception:
        # First-message failure is non-fatal — the topic itself was created.
        # The caller can resend manually. We record the attempt without a
        # message id so the result still reflects which branch ran.
        message_id = None

    if task_pending:
        # Delegate the plugin service message (e.g. `/task <ref>`) and its
        # cleanup to the active plugins. Best-effort: the plugin swallows its
        # own failures into `skipped`, mirroring `after_group_create`.
        skipped: list[dict[str, Any]] = []
        await plugins.after_topic_create(
            backend=backend,
            chat_id=request.telegram_chat_id,
            topic_id=topic_id,
            external_ref=request.external_ref,
            skipped=skipped,
        )
        if skipped:
            logger.debug(
                "topic post-create skipped",
                chat_id=request.telegram_chat_id,
                topic_id=topic_id,
                items=skipped,
            )

    return TopicCreateResult(
        telegram_chat_id=request.telegram_chat_id,
        telegram_topic_id=topic_id,
        topic_name=request.topic_name,
        external_ref=request.external_ref,
        first_message_kind=kind,
        first_message_text=text,
        telegram_message_id=message_id,
    )


async def create_topic(
    *,
    backend: TopicBackend,
    store: OperationStore,
    request: TopicCreateRequest,
    plugins: PluginRegistry | None = None,
    authorizer: Authorizer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> tuple[TopicCreateResult, OperationRecord]:
    """Create a forum topic, or replay the saved result for the same key.

    State machine transitions identical to :func:`create_group`:

    * `completed`     → return saved result with ``replayed=True``
    * `failed`        → raise :class:`TopicCreateFailed`
    * `needs_review`  → raise :class:`TopicCreateNeedsReview`
    * `pending`       → raise :class:`TopicCreatePending`
    """
    if plugins is None:
        plugins = PluginRegistry()
    if not request.topic_name.strip():
        raise ValueError("topic create requires non-empty topic_name")

    raise_if_quarantined(rate_gate, account_id)

    # Creating a topic is a WRITE op on the host chat.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)

    key = idempotency.topic_create_key(
        external_ref=request.external_ref,
        telegram_chat_id=request.telegram_chat_id,
        topic_name=request.topic_name,
    )
    begin = store.begin_operation(
        operation_type=idempotency.TOPIC_CREATE,
        idempotency_key=key,
        request_payload=request.to_payload(),
    )

    if not begin.created:
        op = begin.operation
        if op.status is OperationStatus.COMPLETED:
            payload = op.result_payload or {}
            return TopicCreateResult.from_dict(payload), op
        if op.status is OperationStatus.FAILED:
            raise TopicCreateFailed(op.error or "previous attempt failed")
        if op.status is OperationStatus.NEEDS_REVIEW:
            raise TopicCreateNeedsReview(
                op.error or "previous attempt needs review"
            )
        raise TopicCreatePending(
            f"operation {op.id} is still pending; retry via 'operations retry'"
        )

    operation_id = begin.operation.id
    side_effect_started = False
    created_topic_id: int | None = None

    def _mark_side_effect_started() -> None:
        nonlocal side_effect_started
        side_effect_started = True

    def _on_topic_created(topic_id: int) -> None:
        nonlocal created_topic_id
        created_topic_id = topic_id
        if hasattr(store, "update_operation_result"):
            store.update_operation_result(
                operation_id,
                {
                    "telegram_chat_id": request.telegram_chat_id,
                    "telegram_topic_id": topic_id,
                    "partial": True,
                },
            )

    try:
        result = await _execute_create(
            backend=backend,
            request=request,
            plugins=plugins,
            on_side_effect_start=_mark_side_effect_started,
            on_topic_created=_on_topic_created,
        )
    except AccountSafetyError as exc:
        topic_suffix = (
            f" (topic_id={created_topic_id})"
            if created_topic_id is not None
            else ""
        )
        store.mark_needs_review(
            operation_id,
            f"account safety error ({exc.code}) during topic create{topic_suffix}: {exc}",
        )
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=operation_id,
            operation="create_topic",
        )
        raise
    except FloodWaitError as exc:
        if not side_effect_started:
            if hasattr(store, "delete_operation"):
                store.delete_operation(operation_id)
            raise
        topic_suffix = (
            f" (topic_id={created_topic_id})"
            if created_topic_id is not None
            else ""
        )
        # The topic itself was already created before a post-create RPC hit
        # FLOOD_WAIT — mark needs_review so an operator can inspect it.
        store.mark_needs_review(
            operation_id, f"FLOOD_WAIT during topic create{topic_suffix}: {exc}"
        )
        raise TopicCreateNeedsReview(str(exc)) from exc
    except TopicError:
        raise
    except Exception as exc:
        store.fail_operation(operation_id, str(exc))
        raise

    op = store.complete_operation(operation_id, result.to_dict())
    return result, op


# ---------------------------------------------------------------------------
# Bulk topic creation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BulkTopicItem:
    """One row inside a bulk topic-create request."""

    topic_name: str
    external_ref: int | str | None = None
    message: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "topic_name": self.topic_name,
            "external_ref": self.external_ref,
            "message": self.message,
        }


@dataclass(frozen=True)
class BulkTopicCreateRequest:
    """Input to :func:`bulk_create_topics`."""

    telegram_chat_id: int
    items: Sequence[BulkTopicItem]
    continue_on_error: bool = True
    operation_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "items": [it.to_payload() for it in self.items],
            "continue_on_error": self.continue_on_error,
            "operation_id": self.operation_id,
        }


@dataclass(frozen=True)
class BulkTopicItemResult:
    """One row in the aggregated response.

    ``status`` is one of ``created`` | ``existed`` | ``failed`` |
    ``needs_review`` | ``skipped``. ``existed`` is a per-bulk replay (same
    ``operation_id`` re-issued) of a previously-completed item.
    """

    status: str
    topic_name: str
    external_ref: int | str | None
    telegram_topic_id: int | None = None
    first_message_kind: str | None = None
    first_message_text: str | None = None
    telegram_message_id: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "topic_name": self.topic_name,
            "external_ref": self.external_ref,
            "telegram_topic_id": self.telegram_topic_id,
            "first_message_kind": self.first_message_kind,
            "first_message_text": self.first_message_text,
            "telegram_message_id": self.telegram_message_id,
            "error": self.error,
        }


@dataclass(frozen=True)
class BulkTopicCreateResult:
    """Aggregated outcome of :func:`bulk_create_topics`."""

    operation_id: str
    telegram_chat_id: int
    created: int
    existed: int
    failed: int
    needs_review: int
    skipped: int
    items: list[BulkTopicItemResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "telegram_chat_id": self.telegram_chat_id,
            "created": self.created,
            "existed": self.existed,
            "failed": self.failed,
            "needs_review": self.needs_review,
            "skipped": self.skipped,
            "items": [it.to_dict() for it in self.items],
        }


def _bulk_parent_key(operation_id: str | None) -> tuple[str, str]:
    """Return ``(key, effective_id)`` for the bulk parent row.

    Callers supplying an explicit ``operation_id`` get idempotent replay
    against that id; otherwise we mint a fresh one so each call is independent.
    """
    if operation_id is not None and str(operation_id).strip():
        oid = str(operation_id).strip()
    else:
        oid = uuid.uuid4().hex
    return f"{idempotency.TOPIC_BULK_CREATE}:id={oid}", oid


def _item_status(record: OperationItemRecord | None, was_existing: bool) -> str:
    """Map an item record to the response-side status string."""
    if record is None:
        return "skipped"
    if record.status is OperationStatus.COMPLETED:
        return "existed" if was_existing else "created"
    if record.status is OperationStatus.FAILED:
        return "failed"
    if record.status is OperationStatus.NEEDS_REVIEW:
        return "needs_review"
    return "skipped"


def _build_item_result(
    *,
    item_input: BulkTopicItem,
    record: OperationItemRecord | None,
    was_existing: bool,
) -> BulkTopicItemResult:
    status = _item_status(record, was_existing)
    if record is None:
        return BulkTopicItemResult(
            status=status,
            topic_name=item_input.topic_name,
            external_ref=item_input.external_ref,
        )
    if record.status is OperationStatus.COMPLETED:
        payload = record.result_payload or {}
        return BulkTopicItemResult(
            status=status,
            topic_name=item_input.topic_name,
            external_ref=item_input.external_ref,
            telegram_topic_id=(
                int(payload["telegram_topic_id"])
                if payload.get("telegram_topic_id") is not None
                else None
            ),
            first_message_kind=payload.get("first_message_kind"),
            first_message_text=payload.get("first_message_text"),
            telegram_message_id=(
                int(payload["telegram_message_id"])
                if payload.get("telegram_message_id") is not None
                else None
            ),
        )
    return BulkTopicItemResult(
        status=status,
        topic_name=item_input.topic_name,
        external_ref=item_input.external_ref,
        error=record.error,
    )


def _replay_bulk(
    *,
    parent_op: OperationRecord,
    specs: Sequence[BulkItemSpec],
    request: BulkTopicCreateRequest,
    store: OperationStore,
) -> BulkTopicCreateResult:
    """Reconstruct the aggregated response from saved item state.

    Used when a previous bulk with the same ``operation_id`` already
    completed — we never touch Telegram, just rebuild the response.
    """
    items_by_key = {
        rec.idempotency_key: rec for rec in store.list_items(parent_op.id)
    }
    item_results: list[BulkTopicItemResult] = []
    counts = {"created": 0, "existed": 0, "failed": 0, "needs_review": 0, "skipped": 0}
    for spec, item_input in zip(specs, request.items, strict=True):
        rec = items_by_key.get(spec.idempotency_key)
        # On replay everything that's completed is reported as `existed` so
        # the caller can tell the rerun apart from the original.
        built = _build_item_result(
            item_input=item_input, record=rec, was_existing=True
        )
        item_results.append(built)
        counts[built.status] = counts.get(built.status, 0) + 1
    return BulkTopicCreateResult(
        operation_id=parent_op.id,
        telegram_chat_id=request.telegram_chat_id,
        created=counts["created"],
        existed=counts["existed"],
        failed=counts["failed"],
        needs_review=counts["needs_review"],
        skipped=counts["skipped"],
        items=item_results,
    )


async def bulk_create_topics(
    *,
    backend: TopicBackend,
    store: OperationStore,
    queue: WorkerQueue,
    request: BulkTopicCreateRequest,
    plugins: PluginRegistry | None = None,
    authorizer: Authorizer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> tuple[BulkTopicCreateResult, OperationRecord]:
    """Create many forum topics under one parent operation.

    The parent operation is keyed by ``request.operation_id`` if supplied (so
    the same bulk can be retried idempotently), otherwise a fresh UUID. Each
    item is persisted under ``operation_items`` keyed by
    ``bulk_item_key(parent_op.id, topic_create_key(...))`` so a restart
    resumes exactly where the previous run left off.

    Per-item first-message logic mirrors :func:`create_topic`: the surviving
    first message is the explicit ``message`` else the topic name; when a plugin
    applies it posts (and optionally cleans up) its ``/task <id>`` service
    message as a second message via ``after_topic_create``.
    """
    if plugins is None:
        plugins = PluginRegistry()
    if not request.items:
        raise ValueError("bulk topic create requires at least one item")
    for it in request.items:
        if not it.topic_name.strip():
            raise ValueError("bulk topic create requires non-empty topic_name per item")

    raise_if_quarantined(rate_gate, account_id)

    # The whole bulk targets one chat — gate it once with WRITE up front.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)

    parent_key, _ = _bulk_parent_key(request.operation_id)
    begin = store.begin_operation(
        operation_type=idempotency.TOPIC_BULK_CREATE,
        idempotency_key=parent_key,
        request_payload=request.to_payload(),
    )
    parent_op = begin.operation

    # Compute per-item specs once — needed both for replay reconstruction and
    # for the queue's run_bulk.
    specs: list[BulkItemSpec] = []
    for it in request.items:
        per_key = idempotency.topic_create_key(
            external_ref=it.external_ref,
            telegram_chat_id=request.telegram_chat_id,
            topic_name=it.topic_name,
        )
        bulk_key = idempotency.bulk_item_key(
            operation_id=parent_op.id, per_item_key=per_key
        )
        specs.append(
            BulkItemSpec(
                idempotency_key=bulk_key,
                payload={
                    "telegram_chat_id": request.telegram_chat_id,
                    "topic_name": it.topic_name,
                    "external_ref": it.external_ref,
                    "message": it.message,
                },
            )
        )

    if not begin.created:
        # Existing parent — mirror the single-topic state machine.
        if parent_op.status is OperationStatus.COMPLETED:
            return (
                _replay_bulk(
                    parent_op=parent_op,
                    specs=specs,
                    request=request,
                    store=store,
                ),
                parent_op,
            )
        if parent_op.status is OperationStatus.FAILED:
            raise BulkTopicCreateFailed(parent_op.error or "previous bulk failed")
        if parent_op.status is OperationStatus.NEEDS_REVIEW:
            raise BulkTopicCreateNeedsReview(
                parent_op.error or "previous bulk needs review"
            )
        # PENDING → fall through and resume work below.

    # Snapshot which items were already completed BEFORE this call, so we can
    # distinguish "existed" (replay from a prior run with the same
    # operation_id) from "created" (executed in this run).
    pre_existing_completed = {
        it.idempotency_key
        for it in store.list_items(parent_op.id)
        if it.status is OperationStatus.COMPLETED
    }

    async def _handler(spec: BulkItemSpec) -> dict[str, Any]:
        payload = spec.payload
        item_request = TopicCreateRequest(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            topic_name=str(payload["topic_name"]),
            # Legacy persisted specs used ``planfix_task_id``; accept both.
            external_ref=payload.get("external_ref", payload.get("planfix_task_id")),
            message=payload.get("message"),
        )
        # Bypass create_topic() here: a FLOOD_WAIT from the backend must
        # propagate up to the queue, but create_topic()'s broad
        # `except Exception` would mark the per-topic operation `failed`
        # instead. Calling the executor directly keeps the queue in charge
        # of FLOOD_WAIT handling.
        try:
            result = await _execute_create(
                backend=backend, request=item_request, plugins=plugins
            )
        except AccountSafetyError as exc:
            raise _SafetyAbortSignal(exc, spec.idempotency_key) from exc
        return result.to_dict()

    try:
        item_records = await queue.run_bulk(
            parent_op.id,
            specs,
            _handler,
            stop_on_failure=not request.continue_on_error,
        )
    except _SafetyAbortSignal as sig:
        safety_exc = sig.error
        _mark_aborted_item_needs_review(
            store, parent_op.id, sig.item_key, str(safety_exc)
        )
        store.mark_needs_review(
            parent_op.id,
            f"bulk_topic_create aborted due to {safety_exc.code}: {safety_exc}",
        )
        await _record_safety_incident(
            safety_exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=parent_op.id,
            operation="bulk_create_topics",
        )
        raise safety_exc from None

    # Build the aggregated response. run_bulk may have returned fewer records
    # than specs when stop_on_failure short-circuited the loop; for items it
    # never reached we report `skipped`.
    records_by_key: dict[str, OperationItemRecord] = {
        rec.idempotency_key: rec for rec in item_records
    }
    item_results: list[BulkTopicItemResult] = []
    counts = {"created": 0, "existed": 0, "failed": 0, "needs_review": 0, "skipped": 0}
    for spec, item_input in zip(specs, request.items, strict=True):
        rec = records_by_key.get(spec.idempotency_key)
        was_existing = spec.idempotency_key in pre_existing_completed
        built = _build_item_result(
            item_input=item_input, record=rec, was_existing=was_existing
        )
        item_results.append(built)
        counts[built.status] = counts.get(built.status, 0) + 1

    # Decide the parent operation's final status. ``completed`` only when no
    # item ended in failed/needs_review and nothing was skipped by
    # stop_on_failure. Otherwise ``needs_review`` so the operator inspects via
    # `operations status`.
    parent_payload = {
        "telegram_chat_id": request.telegram_chat_id,
        "counts": counts,
        "operation_id": parent_op.id,
    }
    if counts["failed"] == 0 and counts["needs_review"] == 0 and counts["skipped"] == 0:
        final_parent = store.complete_operation(parent_op.id, parent_payload)
    else:
        # Surface the situation to operators without auto-retry.
        final_parent = store.mark_needs_review(
            parent_op.id,
            f"bulk_topic_create finished with "
            f"failed={counts['failed']}, "
            f"needs_review={counts['needs_review']}, "
            f"skipped={counts['skipped']}",
        )

    aggregated = BulkTopicCreateResult(
        operation_id=parent_op.id,
        telegram_chat_id=request.telegram_chat_id,
        created=counts["created"],
        existed=counts["existed"],
        failed=counts["failed"],
        needs_review=counts["needs_review"],
        skipped=counts["skipped"],
        items=item_results,
    )
    return aggregated, final_parent


# ---------------------------------------------------------------------------
# Close topic
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TopicCloseRequest:
    """Input shape for :func:`close_topic`."""

    telegram_chat_id: int
    telegram_topic_id: int
    reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TopicCloseResult:
    """Result returned by both the live execution and a replay."""

    telegram_chat_id: int
    telegram_topic_id: int
    status: str
    reason: str | None = None
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "status": self.status,
            "reason": self.reason,
            "replayed": self.replayed,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TopicCloseResult:
        return cls(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            telegram_topic_id=int(payload["telegram_topic_id"]),
            status=str(payload.get("status", "closed")),
            reason=payload.get("reason"),
            replayed=True,
        )


@dataclass(frozen=True)
class TopicOpenRequest:
    """Input shape for :func:`open_topic`."""

    telegram_chat_id: int
    telegram_topic_id: int
    reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TopicOpenResult:
    """Result returned by both the live execution and a replay."""

    telegram_chat_id: int
    telegram_topic_id: int
    status: str
    reason: str | None = None
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "status": self.status,
            "reason": self.reason,
            "replayed": self.replayed,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TopicOpenResult:
        return cls(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            telegram_topic_id=int(payload["telegram_topic_id"]),
            status=str(payload.get("status", "open")),
            reason=payload.get("reason"),
            replayed=True,
        )


async def resolve_topic_id_by_name(
    *,
    backend: TopicBackend,
    telegram_chat_id: int,
    topic_name: str,
) -> int:
    """Look up a single topic by exact title within a chat.

    Ambiguous matches raise :class:`AmbiguousTopicNameError` so the caller can
    disambiguate, rather than silently picking one. Missing topics raise
    :class:`TopicNotFoundError`.
    """
    if not topic_name.strip():
        raise ValueError("topic resolution requires non-empty topic_name")
    summaries = await backend.list_topics(chat_id=telegram_chat_id)
    matches = [t for t in summaries if t.title == topic_name]
    if not matches:
        raise TopicNotFoundError(
            f"topic {topic_name!r} not found in chat {telegram_chat_id}"
        )
    if len(matches) > 1:
        raise AmbiguousTopicNameError(
            topic_name=topic_name,
            telegram_chat_id=telegram_chat_id,
            matches=[t.topic_id for t in matches],
        )
    return matches[0].topic_id


async def close_topic(
    *,
    backend: TopicBackend,
    store: OperationStore,
    request: TopicCloseRequest,
    authorizer: Authorizer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> tuple[TopicCloseResult, OperationRecord]:
    """Close a forum topic.

    A direct, non-idempotent state-setter: there is no operation-store dedup or
    replay, so every call executes against Telegram and the topic can be closed,
    reopened, and closed again freely. A repeat is harmless because the Telethon
    backend treats Telegram's ``TOPIC_NOT_MODIFIED`` (topic already in the
    requested state) as a successful no-op. A fresh audit operation is recorded
    per call under a unique key. The topic and its history are never deleted —
    closing only flips the ``closed`` flag.
    """
    if request.telegram_topic_id <= 0:
        raise ValueError("close_topic requires a positive telegram_topic_id")

    raise_if_quarantined(rate_gate, account_id)

    # Closing a topic is a WRITE op on the host chat.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)

    # No idempotency: a unique key per call means begin_operation always creates
    # a fresh audit row and can never dedup, replay, or latch into a 409.
    begin = store.begin_operation(
        operation_type=idempotency.TOPIC_CLOSE,
        idempotency_key=uuid.uuid4().hex,
        request_payload=request.to_payload(),
    )

    operation_id = begin.operation.id
    try:
        await backend.close_topic(
            chat_id=request.telegram_chat_id,
            topic_id=request.telegram_topic_id,
        )
    except AccountSafetyError as exc:
        store.mark_needs_review(
            operation_id,
            f"account safety error ({exc.code}) during topic close: {exc}",
        )
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=operation_id,
            operation="close_topic",
        )
        raise
    except FloodWaitError as exc:
        # Same reasoning as create_topic: FLOOD_WAIT must not lock the
        # idempotency key into a terminal failure. Promote to needs_review so
        # the operator can retry once the window expires.
        store.mark_needs_review(
            operation_id, f"FLOOD_WAIT during topic close: {exc}"
        )
        raise TopicCloseNeedsReview(str(exc)) from exc
    except TopicError:
        raise
    except Exception as exc:
        store.fail_operation(operation_id, str(exc))
        raise

    result = TopicCloseResult(
        telegram_chat_id=request.telegram_chat_id,
        telegram_topic_id=request.telegram_topic_id,
        status="closed",
        reason=request.reason,
    )
    op = store.complete_operation(operation_id, result.to_dict())
    return result, op


async def open_topic(
    *,
    backend: TopicBackend,
    store: OperationStore,
    request: TopicOpenRequest,
    authorizer: Authorizer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> tuple[TopicOpenResult, OperationRecord]:
    """Reopen a closed forum topic.

    The mirror of :func:`close_topic`: a direct, non-idempotent state-setter.
    Every call executes against Telegram (``TOPIC_NOT_MODIFIED`` — topic already
    open — is treated as a successful no-op by the backend), with a fresh audit
    operation recorded per call under a unique key; there is no store-level
    dedup, replay, or 409 latch. Opening only flips the topic's ``closed`` flag
    back to ``False``; the topic and its history are untouched.
    """
    if request.telegram_topic_id <= 0:
        raise ValueError("open_topic requires a positive telegram_topic_id")

    raise_if_quarantined(rate_gate, account_id)

    # Opening a topic is a WRITE op on the host chat.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)

    # No idempotency: a unique key per call means begin_operation always creates
    # a fresh audit row and can never dedup, replay, or latch into a 409.
    begin = store.begin_operation(
        operation_type=idempotency.TOPIC_OPEN,
        idempotency_key=uuid.uuid4().hex,
        request_payload=request.to_payload(),
    )

    operation_id = begin.operation.id
    try:
        await backend.open_topic(
            chat_id=request.telegram_chat_id,
            topic_id=request.telegram_topic_id,
        )
    except AccountSafetyError as exc:
        store.mark_needs_review(
            operation_id,
            f"account safety error ({exc.code}) during topic open: {exc}",
        )
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=operation_id,
            operation="open_topic",
        )
        raise
    except FloodWaitError as exc:
        # Same reasoning as create_topic: FLOOD_WAIT must not lock the
        # idempotency key into a terminal failure. Promote to needs_review so
        # the operator can retry once the window expires.
        store.mark_needs_review(
            operation_id, f"FLOOD_WAIT during topic open: {exc}"
        )
        raise TopicOpenNeedsReview(str(exc)) from exc
    except TopicError:
        raise
    except Exception as exc:
        store.fail_operation(operation_id, str(exc))
        raise

    result = TopicOpenResult(
        telegram_chat_id=request.telegram_chat_id,
        telegram_topic_id=request.telegram_topic_id,
        status="open",
        reason=request.reason,
    )
    op = store.complete_operation(operation_id, result.to_dict())
    return result, op


# ---------------------------------------------------------------------------
# Rename topic
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TopicRenameRequest:
    """Input shape for :func:`rename_topic`."""

    telegram_chat_id: int
    telegram_topic_id: int
    new_title: str
    reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "new_title": self.new_title,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TopicRenameResult:
    """Result returned by both the live execution and a replay."""

    telegram_chat_id: int
    telegram_topic_id: int
    old_title: str | None
    new_title: str
    status: str = "renamed"
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "old_title": self.old_title,
            "new_title": self.new_title,
            "status": self.status,
            "replayed": self.replayed,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TopicRenameResult:
        return cls(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            telegram_topic_id=int(payload["telegram_topic_id"]),
            old_title=payload.get("old_title"),
            new_title=str(payload["new_title"]),
            status=str(payload.get("status", "renamed")),
            replayed=True,
        )


async def rename_topic(
    *,
    backend: TopicBackend,
    store: OperationStore,
    request: TopicRenameRequest,
    authorizer: Authorizer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> tuple[TopicRenameResult, OperationRecord]:
    """Rename a forum topic, or replay the saved result for the same key.

    Idempotency key: ``topic_rename:chat={id}:topic={tid}:title={new_title}``.
    Re-running the same rename replays the completed operation without touching
    Telegram; a different target title is a fresh operation keyed under the new
    title.

    State machine transitions mirror :func:`close_topic`:

    * `completed`    → return saved result with ``replayed=True``
    * `failed`       → raise :class:`TopicRenameFailed`
    * `needs_review` → raise :class:`TopicRenameNeedsReview`
    * `pending`      → raise :class:`TopicRenamePending`
    """
    if request.telegram_topic_id <= 0:
        raise ValueError("rename_topic requires a positive telegram_topic_id")
    if not request.new_title.strip():
        raise ValueError("rename_topic requires a non-empty new_title")

    raise_if_quarantined(rate_gate, account_id)

    # Renaming a topic is a WRITE op on the host chat.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)

    key = idempotency.topic_rename_key(
        telegram_chat_id=request.telegram_chat_id,
        telegram_topic_id=request.telegram_topic_id,
        new_title=request.new_title,
    )
    begin = store.begin_operation(
        operation_type=idempotency.TOPIC_RENAME,
        idempotency_key=key,
        request_payload=request.to_payload(),
    )

    if not begin.created:
        op = begin.operation
        if op.status is OperationStatus.COMPLETED:
            payload = op.result_payload or {}
            return TopicRenameResult.from_dict(payload), op
        if op.status is OperationStatus.FAILED:
            raise TopicRenameFailed(op.error or "previous attempt failed")
        if op.status is OperationStatus.NEEDS_REVIEW:
            raise TopicRenameNeedsReview(op.error or "previous attempt needs review")
        raise TopicRenamePending(
            f"operation {op.id} is still pending; retry via 'operations retry'"
        )

    operation_id = begin.operation.id
    try:
        await backend.rename_topic(
            chat_id=request.telegram_chat_id,
            topic_id=request.telegram_topic_id,
            title=request.new_title.strip(),
        )
    except AccountSafetyError as exc:
        store.mark_needs_review(
            operation_id,
            f"account safety error ({exc.code}) during topic rename: {exc}",
        )
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=operation_id,
            operation="rename_topic",
        )
        raise
    except FloodWaitError as exc:
        # FLOOD_WAIT must not lock the idempotency key into a terminal failure —
        # promote to needs_review so an operator can `operations retry`.
        store.mark_needs_review(
            operation_id, f"FLOOD_WAIT during topic rename: {exc}"
        )
        raise TopicRenameNeedsReview(str(exc)) from exc
    except TopicError:
        raise
    except Exception as exc:
        store.fail_operation(operation_id, str(exc))
        raise

    result = TopicRenameResult(
        telegram_chat_id=request.telegram_chat_id,
        telegram_topic_id=request.telegram_topic_id,
        old_title=None,
        new_title=request.new_title.strip(),
        status="renamed",
    )
    op = store.complete_operation(operation_id, result.to_dict())
    return result, op


# ---------------------------------------------------------------------------
# List, pin, and delete topics
# ---------------------------------------------------------------------------


def _topic_dry_run_envelope(
    *,
    command: str,
    would: str,
    resolved: dict[str, Any],
    planned_actions: list[str],
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "status": "dry_run",
        "dry_run": True,
        "command": command,
        "would": would,
        "resolved": resolved,
        "planned_actions": planned_actions,
        "warnings": list(warnings or []),
    }


async def _resolve_topic_chat_id(
    chat_ref: int | str,
    resolver: EntityResolver | None,
) -> int:
    if isinstance(chat_ref, bool):
        raise ValueError("chat_ref must be an integer chat_id or non-empty string")
    if isinstance(chat_ref, int):
        return chat_ref
    text = str(chat_ref).strip()
    if not text:
        raise ValueError("chat_ref must not be empty")
    if text.lstrip("-").isdigit():
        return int(text)
    if resolver is None:
        raise ValueError(
            f"cannot resolve non-numeric chat_ref {chat_ref!r} without an EntityResolver"
        )
    resolved = await resolver.resolve(text)
    return resolved.chat_id


@dataclass(frozen=True)
class TopicPinResult:
    """Outcome of :func:`pin_topic`."""

    telegram_chat_id: int
    telegram_topic_id: int
    pinned: bool
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "pinned": self.pinned,
            "status": self.status,
        }


@dataclass(frozen=True)
class TopicDeleteResult:
    """Outcome of :func:`delete_topic`."""

    telegram_chat_id: int
    telegram_topic_id: int
    deleted: bool = True
    status: str = "deleted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "deleted": self.deleted,
            "status": self.status,
        }


@dataclass(frozen=True)
class TopicGeneralVisibilityResult:
    """Outcome of :func:`set_general_topic_hidden`."""

    telegram_chat_id: int
    telegram_topic_id: int
    hidden: bool
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "hidden": self.hidden,
            "status": self.status,
        }


@dataclass(frozen=True)
class TopicEditResult:
    """Outcome of :func:`edit_topic`."""

    telegram_chat_id: int
    telegram_topic_id: int
    title: str | None = None
    icon_emoji_id: int | None = None
    closed: bool | None = None
    hidden: bool | None = None
    applied: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "telegram_topic_id": self.telegram_topic_id,
            "title": self.title,
            "icon_emoji_id": self.icon_emoji_id,
            "closed": self.closed,
            "hidden": self.hidden,
            "applied": list(self.applied),
        }


async def list_topics(
    chat_ref: int | str,
    *,
    backend: TopicBackend,
    query: str | None = None,
    limit: int = 100,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
) -> list[TopicSummary]:
    """List forum topics in ``chat_ref`` (READ-gated)."""
    if limit <= 0:
        raise ValueError("limit must be a positive integer")

    chat_id = await _resolve_topic_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.READ)

    cleaned_query = query.strip() if query is not None and query.strip() else None
    params = inspect.signature(backend.list_topics).parameters
    kwargs: dict[str, Any] = {"chat_id": chat_id}
    supports_query = "query" in params
    supports_limit = "limit" in params
    if supports_query:
        kwargs["query"] = cleaned_query
    if supports_limit:
        kwargs["limit"] = limit

    topics = list(await backend.list_topics(**kwargs))
    if cleaned_query is not None and not supports_query:
        needle = cleaned_query.lower()
        topics = [t for t in topics if needle in t.title.lower()]
    if not supports_limit:
        topics = topics[:limit]
    return topics


async def pin_topic(
    chat_ref: int | str,
    topic_id: int,
    *,
    backend: TopicBackend,
    pinned: bool,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> TopicPinResult | dict[str, Any]:
    """Pin or unpin a forum topic in ``chat_ref`` (WRITE-gated)."""
    if isinstance(topic_id, bool) or topic_id <= 0:
        raise ValueError("pin_topic requires a positive topic_id")
    if not dry_run:
        raise_if_quarantined(rate_gate, account_id)

    chat_id = await _resolve_topic_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    action = "pin" if pinned else "unpin"
    if dry_run:
        return _topic_dry_run_envelope(
            command="topics.pin",
            would=f"{action.capitalize()} topic {topic_id} in chat {chat_id}",
            resolved={
                "telegram_chat_id": chat_id,
                "telegram_topic_id": topic_id,
                "pinned": pinned,
            },
            planned_actions=[f"{action} forum topic {topic_id} in chat {chat_id}"],
        )

    try:
        await backend.pin_topic(chat_id=chat_id, topic_id=topic_id, pinned=pinned)
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="pin_topic",
        )
        raise
    return TopicPinResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        pinned=pinned,
        status="pinned" if pinned else "unpinned",
    )


async def delete_topic(
    chat_ref: int | str,
    topic_id: int,
    *,
    force: bool = False,
    backend: TopicBackend,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> TopicDeleteResult | dict[str, Any]:
    """Permanently delete a forum topic and its history (DELETE-gated)."""
    if isinstance(topic_id, bool) or topic_id <= 0:
        raise ValueError("delete_topic requires a positive topic_id")
    if not dry_run:
        raise_if_quarantined(rate_gate, account_id)

    chat_id = await _resolve_topic_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.DELETE)

    if dry_run:
        warnings = [
            "deleting a topic permanently erases all topic history",
        ]
        if not force:
            warnings.append("force=True is required to execute topic deletion")
        return _topic_dry_run_envelope(
            command="topics.delete",
            would=f"Delete topic {topic_id} and its message history in chat {chat_id}",
            resolved={
                "telegram_chat_id": chat_id,
                "telegram_topic_id": topic_id,
                "force": bool(force),
            },
            planned_actions=[
                f"delete forum topic {topic_id} history in chat {chat_id}"
            ],
            warnings=warnings,
        )

    if not force:
        raise ValueError(
            "delete_topic permanently erases all topic history; pass force=True to proceed"
        )

    try:
        await backend.delete_topic(chat_id=chat_id, topic_id=topic_id)
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="delete_topic",
        )
        raise
    return TopicDeleteResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        deleted=True,
        status="deleted",
    )


async def set_general_topic_hidden(
    chat_ref: int | str,
    *,
    backend: TopicBackend,
    hidden: bool,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> TopicGeneralVisibilityResult | dict[str, Any]:
    """Hide or unhide the General forum topic (id=1) in ``chat_ref`` (WRITE-gated)."""
    if not isinstance(hidden, bool):
        raise ValueError("hidden must be a boolean")
    if not dry_run:
        raise_if_quarantined(rate_gate, account_id)

    chat_id = await _resolve_topic_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    action = "hide" if hidden else "unhide"
    if dry_run:
        return _topic_dry_run_envelope(
            command="topics.set_general_hidden",
            would=f"{action.capitalize()} General topic (id=1) in chat {chat_id}",
            resolved={
                "telegram_chat_id": chat_id,
                "telegram_topic_id": 1,
                "hidden": hidden,
            },
            planned_actions=[f"{action} General forum topic (id=1) in chat {chat_id}"],
        )

    try:
        await backend.set_general_topic_hidden(chat_id=chat_id, hidden=hidden)
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="set_general_topic_hidden",
        )
        raise
    return TopicGeneralVisibilityResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=1,
        hidden=hidden,
        status="hidden" if hidden else "visible",
    )


async def edit_topic(
    chat_ref: int | str,
    topic_id: int,
    *,
    backend: TopicBackend,
    title: str | None = None,
    icon_emoji_id: int | None = None,
    closed: bool | None = None,
    hidden: bool | None = None,
    dry_run: bool = False,
    authorizer: Authorizer | None = None,
    resolver: EntityResolver | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> TopicEditResult | dict[str, Any]:
    """Edit a forum topic's title, icon emoji, closed, and/or hidden state (WRITE-gated)."""
    if isinstance(topic_id, bool) or topic_id <= 0:
        raise ValueError("edit_topic requires a positive topic_id")
    cleaned_title = title.strip() if title is not None else None
    if title is not None and not cleaned_title:
        raise ValueError("edit_topic requires a non-empty title when provided")
    if icon_emoji_id is not None and (
        isinstance(icon_emoji_id, bool) or icon_emoji_id < 0
    ):
        raise ValueError("icon_emoji_id must be a non-negative integer")
    if closed is not None and not isinstance(closed, bool):
        raise ValueError("closed must be a boolean")
    if hidden is not None and not isinstance(hidden, bool):
        raise ValueError("hidden must be a boolean")

    updates: tuple[tuple[str, Any, str], ...] = (
        ("title", cleaned_title, f"rename topic {topic_id} in chat {{chat_id}} to {cleaned_title!r}"),
        ("icon_emoji_id", icon_emoji_id, f"set icon_emoji_id={icon_emoji_id} on topic {topic_id} in chat {{chat_id}}"),
        ("closed", closed, f"set closed={closed} on topic {topic_id} in chat {{chat_id}}"),
        ("hidden", hidden, f"set hidden={hidden} on topic {topic_id} in chat {{chat_id}}"),
    )
    applied_fields = tuple(name for name, val, _ in updates if val is not None)
    if not applied_fields:
        raise ValueError(
            "edit_topic requires at least one of title, icon_emoji_id, closed, or hidden"
        )
    if not dry_run:
        raise_if_quarantined(rate_gate, account_id)

    chat_id = await _resolve_topic_chat_id(chat_ref, resolver)
    if authorizer is not None:
        await authorizer.require(chat_id, AccessLevel.WRITE)

    if dry_run:
        planned = [
            tpl.format(chat_id=chat_id)
            for _, val, tpl in updates
            if val is not None
        ]
        return _topic_dry_run_envelope(
            command="topics.edit",
            would=f"Edit topic {topic_id} in chat {chat_id}",
            resolved={
                "telegram_chat_id": chat_id,
                "telegram_topic_id": topic_id,
                "title": cleaned_title,
                "icon_emoji_id": icon_emoji_id,
                "closed": closed,
                "hidden": hidden,
            },
            planned_actions=planned,
        )

    try:
        await backend.edit_topic(
            chat_id=chat_id,
            topic_id=topic_id,
            title=cleaned_title,
            icon_emoji_id=icon_emoji_id,
            closed=closed,
            hidden=hidden,
        )
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=chat_id,
            operation="edit_topic",
        )
        raise
    return TopicEditResult(
        telegram_chat_id=chat_id,
        telegram_topic_id=topic_id,
        title=cleaned_title,
        icon_emoji_id=icon_emoji_id,
        closed=closed,
        hidden=hidden,
        applied=applied_fields,
    )

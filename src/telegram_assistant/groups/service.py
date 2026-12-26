"""Group-creation domain shared by HTTP, CLI, and worker.

The :func:`create_group` function is the single source of truth for the
"create a Telegram supergroup" workflow. It orchestrates the supergroup
creation, member/admin/reserve population, invite-link creation, and folder
placement. Integration-specific side effects (e.g. a ``/task <id>`` service
message) are delegated to the optional plugin layer via
:meth:`PluginRegistry.after_group_create`, so the core stays integration-free.

Idempotency is anchored at the persistence layer: the operation key is derived
from ``external_ref`` if present, otherwise the exact ``title``. A replay of a
completed call returns the saved result without touching Telegram.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from telegram_assistant.access.service import AccessDenied, AccessLevel, Authorizer
from telegram_assistant.config.models import TelegramConfig, TopicsLayout
from telegram_assistant.folders.service import (
    FolderBackend,
    FolderError,
    FolderPeerFailureError,
    resolve_folder,
)
from telegram_assistant.groups.answers import answer, normalize_lang
from telegram_assistant.members.listing import NON_MEMBER_ROLES, MemberListBackend
from telegram_assistant.members.service import (
    MemberAlreadyPresentError,
    looks_like_phone,
    normalize_phone,
    normalize_user_ref,
)
from telegram_assistant.messages.pacing import (
    PacedFloodWaitError,
    Pacer,
    SleepFn,
    sleep_step,
)
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.persistence import idempotency
from telegram_assistant.persistence.models import (
    OperationRecord,
    OperationStatus,
)
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    BudgetExceededError,
    InviteOnlyViolationError,
    PeerFloodAccountError,
    raise_if_quarantined,
)
from telegram_assistant.worker.queue import FloodWaitError

logger = logging.getLogger(__name__)


class GroupError(RuntimeError):
    """Base class for group-creation failures surfaced to callers."""


class GroupCreateFailed(GroupError):
    """A previous attempt with this idempotency key already failed."""


class GroupCreatePending(GroupError):
    """A concurrent attempt with this idempotency key is still in flight."""


class GroupCreateNeedsReview(GroupError):
    """A previous attempt resulted in ``needs_review`` and must not auto-retry."""


class GroupLayoutSetFailed(GroupError):
    """A previous layout-set attempt with this idempotency key already failed."""


class GroupLayoutSetPending(GroupError):
    """A concurrent layout-set attempt with this idempotency key is in flight."""


class GroupLayoutSetNeedsReview(GroupError):
    """A previous layout-set attempt resulted in needs_review."""


class GroupRenameFailed(GroupError):
    """A previous rename attempt with this idempotency key already failed."""


class GroupRenamePending(GroupError):
    """A concurrent rename attempt with this idempotency key is in flight."""


class GroupRenameNeedsReview(GroupError):
    """A previous rename attempt resulted in needs_review."""


def _layout_to_tabs(layout: str) -> bool:
    """Map the public ``"list" | "tabs"`` string to the Telethon ``tabs`` flag."""
    if layout == "tabs":
        return True
    if layout == "list":
        return False
    raise ValueError(f"unknown topics layout {layout!r}; expected 'list' or 'tabs'")


def _tabs_to_layout(tabs: bool) -> TopicsLayout:
    """Inverse of :func:`_layout_to_tabs`."""
    return "tabs" if tabs else "list"


@dataclass(frozen=True)
class ContactSpec:
    """A user identified by phone + name, imported to contacts before adding.

    A bare Telegram user id only resolves once the account has seen the user.
    Supplying ``phone`` + ``name`` lets group create import the user into the
    account's Telegram contacts first (which caches them), so the subsequent
    chat-add resolves. ``phone`` is normalised via
    :func:`telegram_assistant.members.service.normalize_phone`.
    """

    phone: str
    name: str

    def to_payload(self) -> dict[str, Any]:
        return {"phone": self.phone, "name": self.name}


@dataclass(frozen=True)
class GroupCreateRequest:
    """Input shape shared by HTTP, CLI, and tests."""

    title: str
    external_ref: int | str | None = None
    about: str | None = None
    admins: Sequence[str] = ()
    members: Sequence[str] = ()
    managers: Sequence[str] = ()
    contacts: Sequence[ContactSpec] = ()
    reserve_admins: Sequence[str] | None = None
    reserve_members: Sequence[str] | None = None
    skip_reserve: bool = False
    enable_topics: bool | None = None
    topics_layout: TopicsLayout | None = None
    create_invite_link: bool | None = None
    folder_name: str | None = None
    folder_id: int | None = None
    skip_folder: bool = False
    lang: str | None = None
    telegram_id: int | str | None = None
    invite_only: bool | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "external_ref": self.external_ref,
            "about": self.about,
            "admins": list(self.admins),
            "members": list(self.members),
            "managers": list(self.managers),
            "contacts": [c.to_payload() for c in self.contacts],
            "reserve_admins": (
                list(self.reserve_admins) if self.reserve_admins is not None else None
            ),
            "reserve_members": (
                list(self.reserve_members) if self.reserve_members is not None else None
            ),
            "skip_reserve": self.skip_reserve,
            "enable_topics": self.enable_topics,
            "topics_layout": self.topics_layout,
            "create_invite_link": self.create_invite_link,
            "folder_name": self.folder_name,
            "folder_id": self.folder_id,
            "skip_folder": self.skip_folder,
            "lang": self.lang,
            "telegram_id": self.telegram_id,
            "invite_only": self.invite_only,
        }


@dataclass(frozen=True)
class GroupCreateResult:
    """Result returned by both the live execution and a replay."""

    telegram_chat_id: int
    title: str
    external_ref: int | str | None
    invite_link: str | None
    folder_id: int | None
    folder_name: str | None
    topics_enabled: bool
    admins_added: list[str] = field(default_factory=list)
    members_added: list[str] = field(default_factory=list)
    admins_promoted: list[str] = field(default_factory=list)
    contacts_imported: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    task_message_sent: bool = False
    replayed: bool = False
    answer: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "title": self.title,
            "external_ref": self.external_ref,
            "invite_link": self.invite_link,
            "folder_id": self.folder_id,
            "folder_name": self.folder_name,
            "topics_enabled": self.topics_enabled,
            "admins_added": list(self.admins_added),
            "members_added": list(self.members_added),
            "admins_promoted": list(self.admins_promoted),
            "contacts_imported": list(self.contacts_imported),
            "skipped": list(self.skipped),
            "task_message_sent": self.task_message_sent,
            "replayed": self.replayed,
            "answer": self.answer,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> GroupCreateResult:
        return cls(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            title=str(payload["title"]),
            # Legacy records persisted ``planfix_task_id``; accept both on read.
            external_ref=payload.get("external_ref", payload.get("planfix_task_id")),
            invite_link=payload.get("invite_link"),
            folder_id=payload.get("folder_id"),
            folder_name=payload.get("folder_name"),
            topics_enabled=bool(payload.get("topics_enabled", False)),
            admins_added=list(payload.get("admins_added") or []),
            members_added=list(payload.get("members_added") or []),
            admins_promoted=list(payload.get("admins_promoted") or []),
            contacts_imported=list(payload.get("contacts_imported") or []),
            skipped=list(payload.get("skipped") or []),
            task_message_sent=bool(payload.get("task_message_sent", False)),
            replayed=True,
            answer=str(payload.get("answer") or ""),
        )


class GroupBackend(Protocol):
    """Telethon-facing operations needed to build a client supergroup.

    Tests inject a fake; production wires this to a Telethon-specific adapter.
    Each method is a thin verb so the domain function stays pure orchestration.
    """

    async def create_supergroup(
        self,
        *,
        title: str,
        about: str | None,
        enable_topics: bool,
    ) -> int:
        ...

    async def add_member(self, *, chat_id: int, user: str) -> None:
        ...

    async def import_contact(
        self, *, phone: str, first_name: str, last_name: str = ""
    ) -> int | None:
        """Import a phone contact; return the resolved Telegram user id.

        Returns ``None`` when the phone has no associated Telegram account
        (nothing to add). Importing caches the user so a subsequent
        ``add_member`` by numeric id resolves.
        """
        ...

    async def promote_admin(self, *, chat_id: int, user: str) -> None:
        ...

    async def create_invite_link(self, *, chat_id: int) -> str:
        ...

    async def send_message(self, *, chat_id: int, text: str) -> int:
        ...

    async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
        ...

    async def set_title(self, *, chat_id: int, title: str) -> None:
        ...

    async def get_topics_layout(self, *, chat_id: int) -> bool:
        ...

    async def chat_exists(self, *, chat_id: int) -> bool:
        ...

    async def set_default_permissions(
        self,
        *,
        chat_id: int,
        allow_create_topics: bool,
        allow_pin_messages: bool,
    ) -> None:
        ...

    async def get_recent_messages(
        self, *, chat_id: int, limit: int
    ) -> list[dict[str, Any]]:
        """Return up to ``limit`` recent messages, newest first.

        Each entry is ``{"id", "sender_username", "reply_to_msg_id", "text"}``;
        ``sender_username`` and ``reply_to_msg_id`` may be ``None``.
        """
        ...

    async def delete_messages(
        self, *, chat_id: int, message_ids: Sequence[int]
    ) -> None:
        ...


def _resolved_reserves(
    explicit: Sequence[str] | None,
    *,
    fallback: Sequence[str],
    skip: bool,
) -> list[str]:
    """Combine explicit overrides with configured defaults.

    ``explicit=None`` means "use the configured defaults" so a caller that does
    not pass anything still gets reserves; an empty list ``[]`` means "do not
    add any from this category". ``skip=True`` zeroes both.
    """
    if skip:
        return []
    if explicit is None:
        return list(fallback)
    return list(explicit)


def _drop_blank(items: Sequence[str]) -> list[str]:
    """Drop ``None`` and blank/whitespace-only user references.

    A stray empty string in ``members``/``admins``/reserves (common when a
    Planfix scenario interpolates a missing field) must not crash the create —
    it is silently skipped rather than passed down to the backend.
    """
    return [item for item in items if item is not None and str(item).strip()]


def _dedupe(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def destination_folder(
    *, config: TelegramConfig, request: GroupCreateRequest
) -> tuple[str, int | None]:
    """Return the ``(folder_name, folder_id)`` a new group will be placed into.

    The configured ``default_chat_folder.folder_id`` describes *the default
    folder only*, so it may be used as the ``resolve_folder`` cross-check when
    the request targets that same folder — whether by naming nothing at all or
    by naming it explicitly. A request naming a *different* folder must not
    inherit that id: ``resolve_folder`` would then compare the named folder
    against an id belonging to another one and raise
    :class:`FolderIdMismatchError` (in ``_execute_create`` that happens after
    the supergroup exists, leaving it unplaced in ``needs_review``).

    One helper so the WRITE gate, the actual placement, and the CLI ``--dry-run``
    preview all resolve the same destination — a gate that disagreed with the
    placement would deny creates that would have worked (or vice versa).
    """
    default = config.default_chat_folder
    folder_name = request.folder_name or default.folder_name
    folder_id = request.folder_id
    if folder_id is None and folder_name == default.folder_name:
        folder_id = default.folder_id
    return folder_name, folder_id


async def _require_destination_write(
    *,
    authorizer: Authorizer,
    folder_backend: FolderBackend | None,
    config: TelegramConfig,
    request: GroupCreateRequest,
) -> str:
    """Gate group create on WRITE for its destination folder; return that name.

    The request's ``folder_id`` is **unverified input** — nothing proved it
    belongs to the folder the request *names*. Handing it straight to a
    ``folder_id:`` rule would let a caller granted WRITE on one folder id create
    and fully populate a group by naming any *other* folder: the gate passes,
    the supergroup is created with members, admins and an invite link, and only
    then does ``resolve_folder`` raise :class:`FolderIdMismatchError`, leaving
    the chat in ``needs_review``. This is the same hazard the ``folders
    inspect`` surfaces fence off.

    So the first check trusts only *config-derived* identity: the operator's own
    ``default_chat_folder.folder_id``, which describes the default folder alone
    and is therefore used exactly when the destination **is** that folder.

    Only if that denies do we resolve the named folder and re-gate on the
    snapshot's **own** id and name, so a ``folder_id:`` rule still grants a
    create requested by name (the caller need not repeat the id). A resolution
    failure never outranks the denial — reporting it would hand back the
    folder-exists/absent distinction the fence exists to withhold — so the
    original :class:`AccessDenied` is raised instead.
    """
    folder_name, _ = destination_folder(config=config, request=request)
    default = config.default_chat_folder
    trusted_folder_id = (
        default.folder_id if folder_name == default.folder_name else None
    )
    try:
        await authorizer.require_folder(
            folder_name, AccessLevel.WRITE, folder_id=trusted_folder_id
        )
        return folder_name
    except AccessDenied as denial:
        if folder_backend is None:
            raise
        try:
            snapshot = await resolve_folder(
                folder_backend,
                folder_name=folder_name,
                folder_id=request.folder_id,
            )
        except FolderError:
            raise denial from None
        await authorizer.require_folder(
            snapshot.folder_name,
            AccessLevel.WRITE,
            folder_id=snapshot.folder_id,
        )
        return folder_name


def _require_wildcard_write(authorizer: Authorizer) -> None:
    """Require an explicit wildcard ``all: true`` WRITE grant for ``skip_folder=True``."""
    if not authorizer.enabled:
        return
    access_cfg = getattr(authorizer, "_config", None)
    default_caps: set[AccessLevel] = set()
    if access_cfg is not None:
        for rule in getattr(access_cfg, "rules", ()):
            if getattr(rule, "all", False):
                for perm in rule.effective_permissions:
                    default_caps.add(AccessLevel[perm.upper()])
    if AccessLevel.WRITE not in default_caps:
        raise AccessDenied(
            chat_ref="skip_folder",
            required_level=AccessLevel.WRITE,
            granted_caps=default_caps,
            matched_rule="all" if default_caps else None,
        )


def _pacer_max_inline_wait(pacer: Pacer | None) -> float | None:
    if pacer is None:
        return None
    val = getattr(pacer, "max_inline_wait_seconds", None)
    if val is None:
        val = getattr(pacer, "_max_inline_wait", None)
    return None if val is None else float(val)


async def _call_pacer_run(
    pacer: Pacer | None,
    key: str,
    op: Callable[[], Any],
    *,
    consume_budget: bool = True,
) -> Any:
    """Run ``op`` via ``pacer`` when present, supporting legacy fakes without ``consume_budget``."""
    if pacer is None:
        return await op()
    if consume_budget:
        return await pacer.run(key, op)
    params = inspect.signature(pacer.run).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if accepts_varkw or "consume_budget" in params:
        return await pacer.run(key, op, consume_budget=False)
    return await pacer.run(key, op)


def _resolve_client_telegram_id(value: int | str | None) -> str | None:
    """Return the client's Telegram id as a canonical string, or ``None``.

    The Planfix integration sends ``telegram_id`` as ``"0"`` (often wrapped as
    ``["0"]``) to mean "no telegram id". A valid Telegram user id is a positive
    integer, so treat ``0``, negative, blank, or non-numeric values as
    **absent** — this is what makes the phone-without-telegram_id warning fire
    instead of trying to add user ``0``.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = int(text)
    except ValueError:
        return None
    if numeric <= 0:
        return None
    return str(numeric)


def _safe_normalize_user(value: str) -> str | None:
    try:
        return normalize_user_ref(value).value
    except ValueError:
        return None


def _is_invite_only(request: GroupCreateRequest, config: TelegramConfig) -> bool:
    if request.invite_only is not None:
        return bool(request.invite_only)
    return bool(getattr(config, "invite_only", False))


def _validate_invite_only(
    *,
    request: GroupCreateRequest,
    config: TelegramConfig,
    plugins: PluginRegistry,
) -> bool:
    """Enforce Handoff §1 ``invite_only`` rules before touching Telegram.

    Returns ``True`` when ``invite_only`` is active and the request passes
    validation, ``False`` when ``invite_only`` is inactive. Raises
    :class:`InviteOnlyViolationError` (a ``ValueError`` subclass) when any
    non-reserve human ``members``, ``managers``, ``admins``, ``contacts``, or
    ``telegram_id`` is present.
    """
    if not _is_invite_only(request, config):
        return False

    allowed: set[str] = set()
    allowed_sources: list[str] = [
        *config.reserve_admins,
        *config.reserve_members,
        *plugins.protected_accounts(),
    ]
    if request.reserve_admins is not None:
        allowed_sources.extend(request.reserve_admins)
    if request.reserve_members is not None:
        allowed_sources.extend(request.reserve_members)
    for item in _drop_blank(allowed_sources):
        norm = _safe_normalize_user(item)
        if norm is not None:
            allowed.add(norm)

    violations: list[str] = []
    if request.contacts:
        violations.append(
            f"contacts ({len(request.contacts)} phone contact(s); "
            "contacts.ImportContacts is disabled in invite_only mode)"
        )
    if _resolve_client_telegram_id(request.telegram_id) is not None:
        violations.append(f"telegram_id={request.telegram_id!r}")

    for field_name, entries in (
        ("members", request.members),
        ("managers", request.managers),
        ("admins", request.admins),
    ):
        disallowed: list[str] = []
        for entry in _drop_blank(entries):
            norm = _safe_normalize_user(entry)
            if norm is None or norm not in allowed:
                disallowed.append(entry)
        if disallowed:
            violations.append(f"{field_name}={disallowed!r}")

    if violations:
        raise InviteOnlyViolationError(
            "invite_only mode is enabled: refusing to programmatically add human "
            f"participants ({'; '.join(violations)}). Only configured reserve "
            "accounts and bots may be added; invite people via the group's invite link."
        )
    return True


async def _call_promote_admin(
    backend: Any,
    *,
    chat_id: int,
    user: str,
    add_admins: bool = False,
    rank: str = "admin",
) -> None:
    """Invoke ``backend.promote_admin``, passing optional kwargs only if supported."""
    params = inspect.signature(backend.promote_admin).parameters
    accepts_varkw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    kwargs: dict[str, Any] = {"chat_id": chat_id, "user": user}
    if accepts_varkw or "add_admins" in params:
        kwargs["add_admins"] = add_admins
    if accepts_varkw or "rank" in params:
        kwargs["rank"] = rank
    await backend.promote_admin(**kwargs)


def _alert_type_for_safety_error(exc: AccountSafetyError) -> AlertType:
    if isinstance(exc, PeerFloodAccountError):
        return AlertType.ACCOUNT_PEER_FLOOD
    if isinstance(exc, AccountFrozenError):
        return AlertType.ACCOUNT_FROZEN
    if isinstance(exc, AccountBannedError):
        return AlertType.ACCOUNT_BANNED
    return AlertType.ACCOUNT_FROZEN


async def _record_safety_incident(
    exc: AccountSafetyError,
    *,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    chat_id: int | None = None,
    operation_id: str | None = None,
    operation: str = "groups",
) -> None:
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
                    "failed to record quarantine for account=%s reason=%s",
                    acct,
                    exc.code,
                    exc_info=True,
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
                    "failed to emit safety alert for account=%s code=%s",
                    acct,
                    exc.code,
                    exc_info=True,
                )


async def _execute_create(
    *,
    backend: GroupBackend,
    folder_backend: FolderBackend | None,
    request: GroupCreateRequest,
    config: TelegramConfig,
    plugins: PluginRegistry,
    pacer: Pacer | None = None,
    account_id: str | None = None,
    sleep: SleepFn | None = None,
    _side_effect_state: dict[str, Any] | None = None,
    on_group_created: Callable[[int], None] | None = None,
) -> GroupCreateResult:
    invite_only = _validate_invite_only(
        request=request, config=config, plugins=plugins
    )

    enable_topics = (
        request.enable_topics
        if request.enable_topics is not None
        else config.defaults.enable_topics
    )
    create_link = (
        True
        if invite_only
        else (
            request.create_invite_link
            if request.create_invite_link is not None
            else config.defaults.create_invite_link
        )
    )

    step_delay = float(getattr(config, "group_create_step_delay_seconds", 0.0) or 0.0)
    jitter_ratio = float(getattr(config, "pacing_jitter_ratio", 0.0) or 0.0)

    async def _step_pause() -> None:
        if step_delay > 0.0:
            await sleep_step(step_delay, jitter_ratio, sleep=sleep)

    # Normalise contact phones up front: a malformed phone is bad input, so it
    # must abort before any supergroup is created (not leave a half-built chat).
    normalized_contacts: list[tuple[str, str]] = (
        []
        if invite_only
        else [(normalize_phone(c.phone), c.name) for c in request.contacts]
    )

    # A plugin-provided postfix is a presentation concern only: it lands on the
    # Telegram title but never enters the idempotency key (keyed on raw
    # request.title), so replays of the same external_ref still match.
    effective_title = f"{request.title}{plugins.title_postfix()}"

    has_enable_forum = hasattr(backend, "enable_forum")

    async def _do_create_supergroup() -> int:
        return await backend.create_supergroup(
            title=effective_title,
            about=request.about,
            enable_topics=False if has_enable_forum else enable_topics,
        )

    if pacer is not None:
        chat_id = await pacer.run(
            f"group_create:{account_id or 'default'}",
            _do_create_supergroup,
        )
    else:
        chat_id = await _do_create_supergroup()

    # Only mark side effects started AFTER CreateChannel succeeds: a
    # FloodWaitError from the creating RPC itself means Telegram rejected the
    # call without creating a group, so the caller can safely retry after 429.
    # Persist the newly created chat_id immediately so any subsequent failure
    # exposes which chat was left partially configured.
    if _side_effect_state is not None:
        _side_effect_state["started"] = True
        _side_effect_state["chat_id"] = chat_id
    if on_group_created is not None:
        on_group_created(chat_id)

    if enable_topics and has_enable_forum:
        await _step_pause()
        await backend.enable_forum(chat_id=chat_id)

    skipped: list[dict[str, Any]] = []

    # Open up default member permissions right after creation so ordinary
    # members can create topics and pin messages. Best-effort: a FLOOD_WAIT
    # or account safety error still surfaces, while any other failure must not
    # abort the create (the chat already exists).
    await _step_pause()
    perms = config.defaults.default_member_permissions
    try:
        await backend.set_default_permissions(
            chat_id=chat_id,
            allow_create_topics=perms.create_topics,
            allow_pin_messages=perms.pin_messages,
        )
    except (FloodWaitError, AccountSafetyError):
        raise
    except Exception as exc:
        logger.warning(
            "post-create set_default_permissions failed for chat %s: %s",
            chat_id,
            exc,
        )
        skipped.append(
            {"step": "set_default_permissions", "reason": str(exc)}
        )

    if enable_topics:
        await _step_pause()
        layout = request.topics_layout or config.defaults.topics_layout
        try:
            await backend.set_topics_layout(
                chat_id=chat_id, tabs=_layout_to_tabs(layout)
            )
        except (FloodWaitError, AccountSafetyError):
            # FLOOD_WAIT or account safety error on a soft-preference call must
            # not be swallowed.
            raise
        except Exception as exc:
            # The chat is already created and the layout default is a soft
            # preference — don't fail the create. The operator can retry via
            # `groups set-layout` later, which carries its own idempotency row.
            logger.warning(
                "post-create set_topics_layout failed for chat %s (layout=%s): %s",
                chat_id,
                layout,
                exc,
            )

    reserve_admins = _resolved_reserves(
        request.reserve_admins,
        fallback=config.reserve_admins,
        skip=request.skip_reserve,
    )
    reserve_members = _resolved_reserves(
        request.reserve_members,
        fallback=config.reserve_members,
        skip=request.skip_reserve,
    )

    # Import phone+name contacts before population. Disabled in invite_only mode.
    contacts_imported: list[dict[str, Any]] = []
    contact_user_ids: list[str] = []
    if not invite_only:
        for phone, name in normalized_contacts:
            await _step_pause()
            record: dict[str, Any] = {"phone": phone, "name": name, "user_id": None}
            try:
                user_id = await backend.import_contact(
                    phone=phone, first_name=name, last_name=""
                )
            except (FloodWaitError, AccountSafetyError):
                raise
            except Exception as exc:
                record["status"] = "error"
                record["reason"] = str(exc)
                contacts_imported.append(record)
                skipped.append(
                    {"step": "import_contact", "phone": phone, "reason": str(exc)}
                )
                continue
            if user_id is None:
                record["status"] = "no_account"
                contacts_imported.append(record)
                skipped.append(
                    {
                        "step": "import_contact",
                        "phone": phone,
                        "reason": "no_telegram_account",
                    }
                )
                continue
            record["status"] = "imported"
            record["user_id"] = user_id
            contacts_imported.append(record)
            contact_user_ids.append(str(user_id))

    # Resolve how the client member (``members[0]``) is connected. When it is a
    # phone-style reference the client cannot be added by phone alone:
    #   * with a ``telegram_id`` filled, substitute the numeric id so the normal
    #     add loop connects the client → "client added" answer;
    #   * without one, drop the client member (the group is still created) and
    #     record the skip → phone-without-telegram_id warning answer.
    # A non-phone client (e.g. ``@user``) is left untouched → plain "created".
    effective_members = list(request.members)
    answer_key = "group_created"
    substituted_client_id: str | None = None
    if effective_members and looks_like_phone(str(effective_members[0])):
        client_ref = effective_members[0]
        telegram_id = _resolve_client_telegram_id(request.telegram_id)
        if telegram_id:
            effective_members[0] = telegram_id
            substituted_client_id = telegram_id
            answer_key = "group_created_client_added"
        else:
            effective_members = effective_members[1:]
            skipped.append(
                {
                    "step": "client_invite",
                    "user": client_ref,
                    "reason": "phone_without_telegram_id",
                }
            )
            answer_key = "client_phone_no_telegram_id"

    # Decision log to diagnose the phone-without-telegram_id warning in the live
    # integration: shows whether the first member was seen as a phone, whether a
    # telegram_id was supplied, and which answer branch was chosen.
    first_member = str(request.members[0]) if request.members else None
    logger.info(
        "group create client-member decision: members=%d first=%r "
        "is_phone=%s telegram_id_present=%s answer_key=%s",
        len(request.members),
        first_member,
        bool(first_member and looks_like_phone(first_member)),
        _resolve_client_telegram_id(request.telegram_id) is not None,
        answer_key,
    )

    # Build the ordered population plan, deduping users that appear in multiple
    # buckets so we never invite the same handle twice. Imported contacts go
    # first so their resolved ids are added before the named handles.
    all_members = _dedupe(
        _drop_blank(
            [
                *contact_user_ids,
                *effective_members,
                *request.managers,
                *reserve_members,
                *request.admins,
                *reserve_admins,
            ]
        )
    )
    members_added: list[str] = []
    for user in all_members:
        await _step_pause()
        try:
            await backend.add_member(chat_id=chat_id, user=user)
        except (FloodWaitError, AccountSafetyError):
            # FLOOD_WAIT or account safety error during population must surface
            # immediately rather than getting silently dropped into `skipped`.
            raise
        except MemberAlreadyPresentError:
            # Already in the chat — record as present so subsequent admin
            # promotion still runs instead of skipping with `not_in_chat`.
            members_added.append(user)
            continue
        except Exception as exc:
            skipped.append(
                {"step": "add_member", "user": user, "reason": str(exc)}
            )
            continue
        members_added.append(user)

    # We optimistically set "client added" when substituting the numeric id.
    # If that add did not land (privacy restriction, invalid id), don't claim
    # the client was added — the failed add is already recorded in `skipped`.
    if (
        answer_key == "group_created_client_added"
        and substituted_client_id not in members_added
    ):
        answer_key = "group_created"

    # Handoff §2: pool reserve admins receive ``add_admins=True`` so surviving
    # pool accounts can appoint replacement admins if the group creator is
    # frozen/banned. Regular human admins keep ``add_admins=False``.
    reserve_admin_keys: set[str] = set()
    for ra in _drop_blank(reserve_admins):
        norm = _safe_normalize_user(ra)
        if norm is not None:
            reserve_admin_keys.add(norm)

    admins_promoted: list[str] = []
    for admin in _dedupe(_drop_blank([*request.admins, *reserve_admins])):
        if admin not in members_added:
            # We never managed to add this user, so promoting them would
            # certainly fail. Record the skip and move on.
            skipped.append(
                {"step": "promote_admin", "user": admin, "reason": "not_in_chat"}
            )
            continue
        await _step_pause()
        norm_admin = _safe_normalize_user(admin)
        is_reserve_admin = norm_admin is not None and norm_admin in reserve_admin_keys
        try:
            await _call_promote_admin(
                backend,
                chat_id=chat_id,
                user=admin,
                add_admins=is_reserve_admin,
            )
        except (FloodWaitError, AccountSafetyError):
            raise
        except Exception as exc:
            skipped.append(
                {"step": "promote_admin", "user": admin, "reason": str(exc)}
            )
            continue
        admins_promoted.append(admin)

    invite_link: str | None = None
    if create_link:
        await _step_pause()
        try:
            invite_link = await backend.create_invite_link(chat_id=chat_id)
        except (FloodWaitError, AccountSafetyError):
            raise
        except Exception as exc:
            skipped.append(
                {"step": "create_invite_link", "reason": str(exc)}
            )

    folder_id: int | None = None
    folder_name: str | None = None
    if not request.skip_folder:
        await _step_pause()
        target_folder_name, target_folder_id = destination_folder(
            config=config, request=request
        )
        # The supergroup was already created above, so any folder-related
        # failure (missing folder, mid-mutation error, missing backend)
        # leaves a half-applied change on Telegram's side — surface it as
        # needs_review so the operator can finish placing the chat by hand.
        if folder_backend is None:
            raise FolderPeerFailureError(
                f"folder backend is unavailable; group {chat_id} was created but "
                f"could not be placed into folder {target_folder_name!r}"
            )
        try:
            snapshot = await resolve_folder(
                folder_backend,
                folder_name=target_folder_name,
                folder_id=target_folder_id,
            )
            await folder_backend.add_chat_to_folder(snapshot.folder_id, chat_id)
        except (FolderPeerFailureError, AccountSafetyError):
            raise
        except FolderError as exc:
            raise FolderPeerFailureError(
                f"group {chat_id} was created but folder placement failed: {exc}"
            ) from exc
        except Exception as exc:
            raise FolderPeerFailureError(
                f"failed to add chat {chat_id} to folder {target_folder_name!r}: "
                f"{exc}"
            ) from exc
        folder_id = snapshot.folder_id
        folder_name = snapshot.folder_name

    # Delegate post-create side effects (service messages, welcome cleanup) to
    # the active plugins. With no plugin enabled this is a no-op and the core
    # stays integration-free. Best-effort: failures land in `skipped`.
    task_message_sent = await plugins.after_group_create(
        backend=backend,
        chat_id=chat_id,
        external_ref=request.external_ref,
        members_added=members_added,
        skipped=skipped,
    )

    answer_text = answer(
        normalize_lang(request.lang), answer_key, title=effective_title
    )

    return GroupCreateResult(
        telegram_chat_id=chat_id,
        title=effective_title,
        external_ref=request.external_ref,
        invite_link=invite_link,
        folder_id=folder_id,
        folder_name=folder_name,
        topics_enabled=enable_topics,
        admins_added=list(request.admins),
        members_added=members_added,
        admins_promoted=admins_promoted,
        contacts_imported=contacts_imported,
        skipped=skipped,
        task_message_sent=task_message_sent,
        answer=answer_text,
    )


async def create_group(
    *,
    backend: GroupBackend,
    folder_backend: FolderBackend | None,
    store: OperationStore,
    config: TelegramConfig,
    request: GroupCreateRequest,
    plugins: PluginRegistry | None = None,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    sleep: SleepFn | None = None,
) -> tuple[GroupCreateResult, OperationRecord]:
    """Create a group, or replay the saved result for the same idempotency key.

    The state machine lives in :class:`OperationStore`; this function only
    drives the transitions:

    * `completed` → return the saved result with ``replayed=True``
    * `failed` → raise :class:`GroupCreateFailed`
    * `needs_review` → raise :class:`GroupCreateNeedsReview`
    * `pending` (from a parallel call) → raise :class:`GroupCreatePending`
    * new row → run the live workflow, transition to `completed`/`failed`/
      `needs_review` depending on the outcome
    """
    if plugins is None:
        plugins = PluginRegistry()
    if not request.title.strip() and request.external_ref is None:
        raise ValueError("group create requires external_ref or non-empty title")

    # Enforce Handoff §1 invite_only rules up front — before opening an
    # operation row or touching Telegram.
    _validate_invite_only(request=request, config=config, plugins=plugins)

    # Validate contact phones up front: a malformed phone is bad input and must
    # fail before we create an operation row or touch Telegram.
    for contact in request.contacts:
        normalize_phone(contact.phone)

    # Reject quarantined accounts up front before opening any pending operation
    # row or touching Telegram.
    raise_if_quarantined(rate_gate, account_id)

    # Group create is gated by WRITE on the destination folder (the place the
    # new chat will land). Checked up front so a denied create never reaches the
    # operation store or Telegram. ``skip_folder`` creates an unplaced chat with
    # no destination folder to gate on, so under an active access policy it
    # requires an explicit wildcard ``all: true`` WRITE grant.
    if authorizer is not None:
        if request.skip_folder:
            if authorizer.enabled:
                _require_wildcard_write(authorizer)
        else:
            # Same destination as the placement below (see `destination_folder`),
            # but the request's own `folder_id` is never trusted to satisfy a
            # `folder_id:` rule — see `_require_destination_write`.
            await _require_destination_write(
                authorizer=authorizer,
                folder_backend=folder_backend,
                config=config,
                request=request,
            )

    key = idempotency.group_create_key(
        external_ref=request.external_ref, title=request.title
    )
    begin = store.begin_operation(
        operation_type=idempotency.GROUP_CREATE,
        idempotency_key=key,
        request_payload=request.to_payload(),
    )

    if not begin.created:
        op = begin.operation
        if op.status is OperationStatus.COMPLETED:
            payload = op.result_payload or {}
            saved_chat_id = payload.get("telegram_chat_id")
            # Before replaying, confirm the saved chat still exists on Telegram.
            # If it was manually deleted out-of-band, the saved result points at
            # a dead chat — drop the stale operation and fall through to a fresh
            # create instead of handing back a chat id that no longer resolves.
            try:
                still_exists = (
                    saved_chat_id is not None
                    and await backend.chat_exists(chat_id=int(saved_chat_id))
                )
            except AccountSafetyError as exc:
                await _record_safety_incident(
                    exc,
                    rate_gate=rate_gate,
                    alert_sink=alert_sink,
                    account_id=account_id,
                    chat_id=int(saved_chat_id) if saved_chat_id is not None else None,
                    operation_id=op.id,
                    operation="create_group_replay_check",
                )
                raise
            except FloodWaitError:
                # Read-only existence probe hit FLOOD_WAIT; leave the original
                # completed operation untouched and re-raise so HTTP/MCP return
                # 429 + Retry-After instead of 502 needs_review.
                raise
            if still_exists:
                # Replaying a prior completed operation (idempotency key =
                # planfix_task_id or title). The answer/skipped come from the
                # stored result, NOT from a fresh phone/telegram_id evaluation —
                # a row created before the answer field has answer="".
                logger.info(
                    "group create replaying completed operation %s (key=%r); "
                    "returning stored answer=%r",
                    op.id,
                    op.idempotency_key,
                    payload.get("answer", ""),
                )
                return GroupCreateResult.from_dict(payload), op
            logger.warning(
                "saved chat %s for operation %s no longer exists; dropping the "
                "stale operation and re-creating the group",
                saved_chat_id,
                op.id,
            )
            store.delete_operation(op.id)
            begin = store.begin_operation(
                operation_type=idempotency.GROUP_CREATE,
                idempotency_key=key,
                request_payload=request.to_payload(),
            )
        elif op.status is OperationStatus.FAILED:
            raise GroupCreateFailed(op.error or "previous attempt failed")
        elif op.status is OperationStatus.NEEDS_REVIEW:
            raise GroupCreateNeedsReview(
                op.error or "previous attempt needs review"
            )
        else:
            # pending: another request is already in flight (or a previous run
            # crashed before transitioning). We don't auto-retry from this
            # surface; callers can `operations retry`.
            raise GroupCreatePending(
                f"operation {op.id} is still pending; retry via 'operations retry'"
            )

    operation_id = begin.operation.id
    side_effect_state: dict[str, Any] = {"started": False, "chat_id": None}

    def _on_group_created(created_chat_id: int) -> None:
        if hasattr(store, "update_operation_result"):
            store.update_operation_result(
                operation_id,
                {"telegram_chat_id": created_chat_id, "partial": True},
            )

    try:
        result = await _execute_create(
            backend=backend,
            folder_backend=folder_backend,
            request=request,
            config=config,
            plugins=plugins,
            pacer=pacer,
            account_id=account_id,
            sleep=sleep,
            _side_effect_state=side_effect_state,
            on_group_created=_on_group_created,
        )
    except BudgetExceededError:
        # Budget check fires before any Telegram RPC — drop the just-opened
        # pending row so the caller can retry once the quota window opens.
        store.delete_operation(operation_id)
        raise
    except AccountSafetyError as exc:
        created_chat_id = side_effect_state.get("chat_id")
        if not side_effect_state["started"]:
            if hasattr(store, "delete_operation"):
                store.delete_operation(operation_id)
        else:
            chat_suffix = (
                f" (chat_id={created_chat_id})"
                if created_chat_id is not None
                else ""
            )
            store.mark_needs_review(
                operation_id,
                f"account safety error ({exc.code}) during group create{chat_suffix}: {exc}",
            )
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=created_chat_id,
            operation_id=operation_id,
            operation="create_group",
        )
        raise
    except FolderPeerFailureError as exc:
        op = store.mark_needs_review(operation_id, str(exc))
        raise GroupCreateNeedsReview(str(exc)) from exc
    except FloodWaitError as exc:
        if not side_effect_state["started"]:
            store.delete_operation(operation_id)
            raise
        created_chat_id = side_effect_state.get("chat_id")
        chat_suffix = (
            f" (chat_id={created_chat_id})"
            if created_chat_id is not None
            else ""
        )
        # The supergroup is already live on Telegram by the time post-create
        # setup hits FLOOD_WAIT. Marking the operation `failed` would leave a
        # half-configured chat with no clear path forward; promote it to
        # `needs_review` while preserving the persisted `telegram_chat_id`.
        op = store.mark_needs_review(
            operation_id,
            f"FLOOD_WAIT during group population{chat_suffix}: {exc}",
        )
        raise GroupCreateNeedsReview(str(exc)) from exc
    except GroupError:
        raise
    except Exception as exc:
        store.fail_operation(operation_id, str(exc))
        raise
    finally:
        # The new chat lands in a folder, so the persistent folder-membership
        # cache (shared across processes) no longer describes reality — a
        # follow-up call gated by a ``folder:`` rule would otherwise be denied
        # until the TTL expired. Also on the failure paths: placement may have
        # applied before the error surfaced.
        if authorizer is not None and not request.skip_folder:
            authorizer.invalidate_folder_memberships()

    client_unconnected = any(
        entry.get("step") == "client_invite"
        and entry.get("reason") == "phone_without_telegram_id"
        for entry in result.skipped
    )
    if client_unconnected:
        # Product decision: the phone-without-telegram_id warning is NOT cached.
        # The client could not be connected and the warning asks the operator to
        # fill telegram_id and resend the SAME task — so we drop the operation
        # row to keep the idempotency key free for that retry instead of
        # replaying the warning forever. (The group was still created; a retry
        # without telegram_id simply warns again — accepted trade-off.)
        logger.info(
            "group create not caching phone-without-telegram_id outcome for "
            "operation %s (key=%r); idempotency key left free for retry",
            operation_id,
            begin.operation.idempotency_key,
        )
        store.delete_operation(operation_id)
        return result, begin.operation

    op = store.complete_operation(operation_id, result.to_dict())
    return result, op


# ---------------------------------------------------------------------------
# Topics layout (list / tabs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LayoutSetRequest:
    """Input shape for :func:`set_topics_layout`."""

    telegram_chat_id: int
    layout: TopicsLayout

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "layout": self.layout,
        }


@dataclass(frozen=True)
class LayoutSetResult:
    """Result returned by :func:`set_topics_layout` and its replay path."""

    telegram_chat_id: int
    layout: TopicsLayout
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "layout": self.layout,
            "replayed": self.replayed,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> LayoutSetResult:
        layout = payload.get("layout", "list")
        if layout not in ("list", "tabs"):
            raise ValueError(f"unknown layout {layout!r} in saved payload")
        return cls(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            layout=layout,
            replayed=True,
        )


async def set_topics_layout(
    *,
    backend: GroupBackend,
    store: OperationStore,
    request: LayoutSetRequest,
    authorizer: Authorizer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> tuple[LayoutSetResult, OperationRecord]:
    """Set the topics layout for an existing forum chat, idempotently.

    Idempotency key: ``group_layout_set:{chat_id}:{layout}``. Re-setting the
    same layout twice replays the completed operation without touching
    Telegram. Switching layouts (`list` <-> `tabs`) creates a new operation
    row keyed under the new layout value, so each direction has its own
    history.
    """
    if request.layout not in ("list", "tabs"):
        raise ValueError(
            f"set_topics_layout layout must be 'list' or 'tabs', got {request.layout!r}"
        )

    raise_if_quarantined(rate_gate, account_id)

    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)

    key = idempotency.group_layout_set_key(
        telegram_chat_id=request.telegram_chat_id,
        layout=request.layout,
    )
    begin = store.begin_operation(
        operation_type=idempotency.GROUP_LAYOUT_SET,
        idempotency_key=key,
        request_payload=request.to_payload(),
    )

    if not begin.created:
        op = begin.operation
        if op.status is OperationStatus.COMPLETED:
            payload = op.result_payload or {}
            return LayoutSetResult.from_dict(payload), op
        if op.status is OperationStatus.FAILED:
            raise GroupLayoutSetFailed(op.error or "previous attempt failed")
        if op.status is OperationStatus.NEEDS_REVIEW:
            raise GroupLayoutSetNeedsReview(
                op.error or "previous attempt needs review"
            )
        raise GroupLayoutSetPending(
            f"operation {op.id} is still pending; retry via 'operations retry'"
        )

    operation_id = begin.operation.id
    try:
        await backend.set_topics_layout(
            chat_id=request.telegram_chat_id,
            tabs=_layout_to_tabs(request.layout),
        )
    except AccountSafetyError as exc:
        if hasattr(store, "delete_operation"):
            store.delete_operation(operation_id)
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=operation_id,
            operation="set_topics_layout",
        )
        raise
    except FloodWaitError:
        # Single-RPC layout update rejected before side effect — drop the
        # pending row so retry works cleanly and HTTP/MCP return 429.
        store.delete_operation(operation_id)
        raise
    except GroupError:
        raise
    except Exception as exc:
        store.fail_operation(operation_id, str(exc))
        raise

    result = LayoutSetResult(
        telegram_chat_id=request.telegram_chat_id,
        layout=request.layout,
    )
    op = store.complete_operation(operation_id, result.to_dict())
    return result, op


async def get_topics_layout(
    *,
    backend: GroupBackend,
    telegram_chat_id: int,
    authorizer: Authorizer | None = None,
) -> TopicsLayout:
    """Return the current topics layout for ``telegram_chat_id``.

    Pure read — does not touch :class:`OperationStore`.
    """
    if authorizer is not None:
        await authorizer.require(telegram_chat_id, AccessLevel.READ)
    tabs = await backend.get_topics_layout(chat_id=telegram_chat_id)
    return _tabs_to_layout(bool(tabs))


# ---------------------------------------------------------------------------
# Group rename
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GroupRenameRequest:
    """Input shape for :func:`rename_group`."""

    telegram_chat_id: int
    new_title: str
    reason: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "new_title": self.new_title,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class GroupRenameResult:
    """Result returned by both the live execution and a replay."""

    telegram_chat_id: int
    old_title: str | None
    new_title: str
    status: str = "renamed"
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "telegram_chat_id": self.telegram_chat_id,
            "old_title": self.old_title,
            "new_title": self.new_title,
            "status": self.status,
            "replayed": self.replayed,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> GroupRenameResult:
        return cls(
            telegram_chat_id=int(payload["telegram_chat_id"]),
            old_title=payload.get("old_title"),
            new_title=str(payload["new_title"]),
            status=str(payload.get("status", "renamed")),
            replayed=True,
        )


async def rename_group(
    *,
    backend: GroupBackend,
    store: OperationStore,
    request: GroupRenameRequest,
    authorizer: Authorizer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
) -> tuple[GroupRenameResult, OperationRecord]:
    """Rename an existing supergroup, or replay the saved result for the same key.

    Idempotency key: ``group_rename:chat={id}:title={new_title}``. Re-running the
    same rename replays the completed operation without touching Telegram; a
    different target title is a fresh operation keyed under the new title.

    State machine transitions mirror :func:`set_topics_layout`:

    * `completed`    → return saved result with ``replayed=True``
    * `failed`       → raise :class:`GroupRenameFailed`
    * `needs_review` → raise :class:`GroupRenameNeedsReview`
    * `pending`      → raise :class:`GroupRenamePending`
    """
    if not request.new_title.strip():
        raise ValueError("rename_group requires a non-empty new_title")

    raise_if_quarantined(rate_gate, account_id)

    # Renaming a group is a WRITE op on the chat itself.
    if authorizer is not None:
        await authorizer.require(request.telegram_chat_id, AccessLevel.WRITE)

    key = idempotency.group_rename_key(
        telegram_chat_id=request.telegram_chat_id,
        new_title=request.new_title,
    )
    begin = store.begin_operation(
        operation_type=idempotency.GROUP_RENAME,
        idempotency_key=key,
        request_payload=request.to_payload(),
    )

    if not begin.created:
        op = begin.operation
        if op.status is OperationStatus.COMPLETED:
            payload = op.result_payload or {}
            return GroupRenameResult.from_dict(payload), op
        if op.status is OperationStatus.FAILED:
            raise GroupRenameFailed(op.error or "previous attempt failed")
        if op.status is OperationStatus.NEEDS_REVIEW:
            raise GroupRenameNeedsReview(op.error or "previous attempt needs review")
        raise GroupRenamePending(
            f"operation {op.id} is still pending; retry via 'operations retry'"
        )

    operation_id = begin.operation.id
    try:
        await backend.set_title(
            chat_id=request.telegram_chat_id,
            title=request.new_title.strip(),
        )
    except AccountSafetyError as exc:
        if hasattr(store, "delete_operation"):
            store.delete_operation(operation_id)
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            chat_id=request.telegram_chat_id,
            operation_id=operation_id,
            operation="rename_group",
        )
        raise
    except FloodWaitError:
        # Single-RPC rename rejected before side effect — drop the pending row
        # so the deterministic idempotency key stays free and HTTP/MCP return 429.
        store.delete_operation(operation_id)
        raise
    except GroupError:
        raise
    except Exception as exc:
        store.fail_operation(operation_id, str(exc))
        raise

    result = GroupRenameResult(
        telegram_chat_id=request.telegram_chat_id,
        old_title=None,
        new_title=request.new_title.strip(),
        status="renamed",
    )
    op = store.complete_operation(operation_id, result.to_dict())
    return result, op


# ---------------------------------------------------------------------------
# Handoff §2: Backfill pool reserve admins across created groups
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BackfillReserveAdminsRequest:
    """Input for :func:`backfill_reserve_admins`.

    When ``chat_ids`` is ``None``, target chat IDs are read from completed
    ``group_create`` rows in :class:`OperationStore`. When ``reserve_admins``
    is ``None``, ``config.reserve_admins`` is used.
    """

    reserve_admins: Sequence[str] | None = None
    chat_ids: Sequence[int] | None = None
    dry_run: bool = False
    step_delay_seconds: float | None = None
    group_delay_seconds: float | None = None
    jitter_ratio: float | None = None
    rank: str = "admin"


@dataclass(frozen=True)
class BackfillGroupEntry:
    """Per-(chat, reserve_admin) outcome from :func:`backfill_reserve_admins`."""

    telegram_chat_id: int
    user: str
    action: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "telegram_chat_id": self.telegram_chat_id,
            "user": self.user,
            "action": self.action,
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(frozen=True)
class BackfillReserveAdminsResult:
    """Aggregated outcome of :func:`backfill_reserve_admins`."""

    dry_run: bool
    chats_checked: int
    reserve_admins: list[str]
    added_and_promoted: int
    promoted: int
    already_admin: int
    would_change: int
    skipped: int
    failed: int
    entries: list[BackfillGroupEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "chats_checked": self.chats_checked,
            "reserve_admins": list(self.reserve_admins),
            "added_and_promoted": self.added_and_promoted,
            "promoted": self.promoted,
            "already_admin": self.already_admin,
            "would_change": self.would_change,
            "skipped": self.skipped,
            "failed": self.failed,
            "entries": [e.to_dict() for e in self.entries],
        }


def _completed_group_chat_ids_from_store(store: OperationStore) -> list[int]:
    """Read unique ``telegram_chat_id`` values from completed ``group_create`` ops."""
    with store._connect() as conn:
        rows = conn.execute(
            """
            SELECT result_payload FROM operations
             WHERE type = ? AND status = ?
             ORDER BY created_at ASC
            """,
            (idempotency.GROUP_CREATE, OperationStatus.COMPLETED.value),
        ).fetchall()
    seen: set[int] = set()
    chat_ids: list[int] = []
    for row in rows:
        raw_payload = row["result_payload"]
        if not raw_payload:
            continue
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            continue
        chat_id = payload.get("telegram_chat_id")
        if chat_id is None:
            continue
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            continue
        if cid not in seen:
            seen.add(cid)
            chat_ids.append(cid)
    return chat_ids


def _resolve_backfill_chat_ids(
    chat_ids: Sequence[int] | None,
    store: OperationStore | None,
    *,
    caller: str,
) -> list[int]:
    if chat_ids is not None:
        seen_ids: set[int] = set()
        resolved: list[int] = []
        for cid in chat_ids:
            val = int(cid)
            if val not in seen_ids:
                seen_ids.add(val)
                resolved.append(val)
        return resolved
    if store is None:
        raise ValueError(f"{caller} requires either request.chat_ids or store")
    return _completed_group_chat_ids_from_store(store)


def _resolve_backfill_pacing(
    *,
    step_delay_seconds: float | None,
    group_delay_seconds: float | None,
    jitter_ratio: float | None,
    config: TelegramConfig,
) -> tuple[float, float, float]:
    step_delay = (
        float(step_delay_seconds)
        if step_delay_seconds is not None
        else float(getattr(config, "group_create_step_delay_seconds", 0.0) or 0.0)
    )
    group_delay = (
        float(group_delay_seconds)
        if group_delay_seconds is not None
        else float(getattr(config, "group_create_min_interval_seconds", 0.0) or 0.0)
    )
    jitter = (
        float(jitter_ratio)
        if jitter_ratio is not None
        else float(getattr(config, "pacing_jitter_ratio", 0.0) or 0.0)
    )
    return step_delay, group_delay, jitter


async def backfill_reserve_admins(
    *,
    backend: GroupBackend,
    config: TelegramConfig,
    store: OperationStore | None = None,
    member_list_backend: MemberListBackend | None = None,
    request: BackfillReserveAdminsRequest | None = None,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    sleep: SleepFn | None = None,
) -> BackfillReserveAdminsResult:
    """Backfill missing pool ``reserve_admins`` with ``add_admins=True`` across groups.

    Reads target chat IDs from completed ``group_create`` operations in ``store``
    (or from explicit ``request.chat_ids``). For each chat and reserve admin:

    * Checks membership/admin status via ``member_list_backend.get_participant``
      (when provided) so existing admins/creators are untouched.
    * Adds missing users and promotes them with ``add_admins=True`` (so surviving
      pool accounts can appoint replacement admins if the group creator is banned).
    * Supports ``dry_run=True`` to preview planned changes without mutating Telegram.
    * Applies configurable step/group pacing between groups.
    * Aborts immediately on :class:`AccountSafetyError` (recording quarantine and
      emitting an alert if configured).
    """
    req = request if request is not None else BackfillReserveAdminsRequest()
    if not req.dry_run:
        raise_if_quarantined(rate_gate, account_id)
    target_admins = _dedupe(
        _drop_blank(
            req.reserve_admins if req.reserve_admins is not None else config.reserve_admins
        )
    )
    chat_ids = _resolve_backfill_chat_ids(
        req.chat_ids, store, caller="backfill_reserve_admins"
    )

    if not target_admins or not chat_ids:
        return BackfillReserveAdminsResult(
            dry_run=req.dry_run,
            chats_checked=len(chat_ids),
            reserve_admins=list(target_admins),
            added_and_promoted=0,
            promoted=0,
            already_admin=0,
            would_change=0,
            skipped=0,
            failed=0,
            entries=[],
        )

    step_delay, group_delay, jitter_ratio = _resolve_backfill_pacing(
        step_delay_seconds=req.step_delay_seconds,
        group_delay_seconds=req.group_delay_seconds,
        jitter_ratio=req.jitter_ratio,
        config=config,
    )
    pacing_key = f"backfill_reserve_admins:{account_id or 'default'}"
    max_inline_wait = _pacer_max_inline_wait(pacer)
    if max_inline_wait is not None and not req.dry_run:
        if req.group_delay_seconds is not None and group_delay > max_inline_wait:
            raise PacedFloodWaitError(
                group_delay,
                retry_after_seconds=group_delay,
                scope=pacing_key,
                reason=(
                    f"group_delay_seconds ({group_delay:.0f}s) exceeds max "
                    f"inline wait ({max_inline_wait:.0f}s)"
                ),
            )
        if req.step_delay_seconds is not None and step_delay > max_inline_wait:
            raise PacedFloodWaitError(
                step_delay,
                retry_after_seconds=step_delay,
                scope=pacing_key,
                reason=(
                    f"step_delay_seconds ({step_delay:.0f}s) exceeds max "
                    f"inline wait ({max_inline_wait:.0f}s)"
                ),
            )
        if req.group_delay_seconds is None:
            if float(getattr(pacer, "_min_interval", 0.0) or 0.0) > 0.0:
                group_delay = 0.0
            elif group_delay > max_inline_wait:
                group_delay = max_inline_wait
        if req.step_delay_seconds is None and step_delay > max_inline_wait:
            step_delay = max_inline_wait

    list_backend: Any = member_list_backend
    if list_backend is None and hasattr(backend, "get_participant"):
        list_backend = backend

    entries: list[BackfillGroupEntry] = []
    counts = {
        "added_and_promoted": 0,
        "promoted": 0,
        "already_admin": 0,
        "would_change": 0,
        "skipped": 0,
        "failed": 0,
    }

    async def _run_paced(op: Any, *, consume_budget: bool = True) -> Any:
        return await _call_pacer_run(
            pacer, pacing_key, op, consume_budget=consume_budget
        )

    try:
        for group_idx, chat_id in enumerate(chat_ids):
            if group_idx > 0 and not req.dry_run and group_delay > 0.0:
                await sleep_step(group_delay, jitter_ratio, sleep=sleep)

            if authorizer is not None:
                await authorizer.require(chat_id, AccessLevel.WRITE)

            if hasattr(backend, "chat_exists"):
                exists = await backend.chat_exists(chat_id=chat_id)
                if not exists:
                    for admin in target_admins:
                        entries.append(
                            BackfillGroupEntry(
                                telegram_chat_id=chat_id,
                                user=admin,
                                action="skipped",
                                error="chat_not_found",
                            )
                        )
                        counts["skipped"] += 1
                    continue

            for admin in target_admins:
                participant = None
                if list_backend is not None:
                    participant = await list_backend.get_participant(
                        chat_id=chat_id, user=admin
                    )

                if participant is not None and participant.role in {"creator", "admin"}:
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=admin,
                            action="already_admin",
                        )
                    )
                    counts["already_admin"] += 1
                    continue

                in_chat = (
                    participant is not None
                    and participant.role not in NON_MEMBER_ROLES
                )

                if req.dry_run:
                    action = "would_promote" if in_chat else "would_add_and_promote"
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=admin,
                            action=action,
                        )
                    )
                    counts["would_change"] += 1
                    continue

                added_now = False
                if not in_chat:
                    try:
                        await _run_paced(
                            lambda cid=chat_id, u=admin: backend.add_member(
                                chat_id=cid, user=u
                            )
                        )
                        added_now = True
                    except (AccountSafetyError, BudgetExceededError, FloodWaitError):
                        raise
                    except MemberAlreadyPresentError:
                        added_now = False
                    except Exception as exc:
                        entries.append(
                            BackfillGroupEntry(
                                telegram_chat_id=chat_id,
                                user=admin,
                                action="failed",
                                error=f"add_member failed: {exc}",
                            )
                        )
                        counts["failed"] += 1
                        continue
                    if step_delay > 0.0:
                        await sleep_step(step_delay, jitter_ratio, sleep=sleep)

                try:
                    await _run_paced(
                        lambda cid=chat_id, u=admin: _call_promote_admin(
                            backend,
                            chat_id=cid,
                            user=u,
                            add_admins=True,
                            rank=req.rank,
                        ),
                        consume_budget=in_chat,
                    )
                except (AccountSafetyError, BudgetExceededError, FloodWaitError):
                    raise
                except Exception as exc:
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=admin,
                            action="failed",
                            error=f"promote_admin failed: {exc}",
                        )
                    )
                    counts["failed"] += 1
                    continue

                if added_now:
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=admin,
                            action="added_and_promoted",
                        )
                    )
                    counts["added_and_promoted"] += 1
                else:
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=admin,
                            action="promoted",
                        )
                    )
                    counts["promoted"] += 1
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            operation="backfill_reserve_admins",
        )
        raise

    return BackfillReserveAdminsResult(
        dry_run=req.dry_run,
        chats_checked=len(chat_ids),
        reserve_admins=list(target_admins),
        added_and_promoted=counts["added_and_promoted"],
        promoted=counts["promoted"],
        already_admin=counts["already_admin"],
        would_change=counts["would_change"],
        skipped=counts["skipped"],
        failed=counts["failed"],
        entries=entries,
    )


@dataclass(frozen=True)
class BackfillReserveBotsRequest:
    """Input for :func:`backfill_reserve_bots`.

    When ``chat_ids`` is ``None``, target chat IDs are read from completed
    ``group_create`` rows in :class:`OperationStore`. When ``reserve_bots``
    is ``None``, ``config.reserve_members`` is used.
    """

    reserve_bots: Sequence[str] | None = None
    chat_ids: Sequence[int] | None = None
    dry_run: bool = False
    step_delay_seconds: float | None = None
    group_delay_seconds: float | None = None
    jitter_ratio: float | None = None
    as_admin: bool = False
    rank: str = "bot"


@dataclass(frozen=True)
class BackfillReserveBotsResult:
    """Aggregated outcome of :func:`backfill_reserve_bots`."""

    dry_run: bool
    chats_checked: int
    reserve_bots: list[str]
    added: int
    already_member: int
    would_change: int
    skipped: int
    failed: int
    entries: list[BackfillGroupEntry] = field(default_factory=list)
    promoted: int = 0
    added_and_promoted: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "chats_checked": self.chats_checked,
            "reserve_bots": list(self.reserve_bots),
            "added": self.added,
            "already_member": self.already_member,
            "would_change": self.would_change,
            "skipped": self.skipped,
            "failed": self.failed,
            "promoted": self.promoted,
            "added_and_promoted": self.added_and_promoted,
            "entries": [e.to_dict() for e in self.entries],
        }


async def backfill_reserve_bots(
    *,
    backend: GroupBackend,
    config: TelegramConfig,
    store: OperationStore | None = None,
    member_list_backend: MemberListBackend | None = None,
    request: BackfillReserveBotsRequest | None = None,
    authorizer: Authorizer | None = None,
    pacer: Pacer | None = None,
    rate_gate: Any | None = None,
    alert_sink: Any | None = None,
    account_id: str | None = None,
    sleep: SleepFn | None = None,
) -> BackfillReserveBotsResult:
    """Backfill missing configured ``reserve_members`` (e.g. ``@planfix_bot``) across groups."""
    req = request if request is not None else BackfillReserveBotsRequest()
    if not req.dry_run:
        raise_if_quarantined(rate_gate, account_id)
    target_bots = _dedupe(
        _drop_blank(
            req.reserve_bots if req.reserve_bots is not None else config.reserve_members
        )
    )
    chat_ids = _resolve_backfill_chat_ids(
        req.chat_ids, store, caller="backfill_reserve_bots"
    )

    if not target_bots or not chat_ids:
        return BackfillReserveBotsResult(
            dry_run=req.dry_run,
            chats_checked=len(chat_ids),
            reserve_bots=list(target_bots),
            added=0,
            already_member=0,
            would_change=0,
            skipped=0,
            failed=0,
            entries=[],
            promoted=0,
            added_and_promoted=0,
        )

    step_delay, group_delay, jitter_ratio = _resolve_backfill_pacing(
        step_delay_seconds=req.step_delay_seconds,
        group_delay_seconds=req.group_delay_seconds,
        jitter_ratio=req.jitter_ratio,
        config=config,
    )
    pacing_key = f"backfill_reserve_bots:{account_id or 'default'}"
    max_inline_wait = _pacer_max_inline_wait(pacer)
    if max_inline_wait is not None and not req.dry_run:
        if req.group_delay_seconds is not None and group_delay > max_inline_wait:
            raise PacedFloodWaitError(
                group_delay,
                retry_after_seconds=group_delay,
                scope=pacing_key,
                reason=(
                    f"group_delay_seconds ({group_delay:.0f}s) exceeds max "
                    f"inline wait ({max_inline_wait:.0f}s)"
                ),
            )
        if req.step_delay_seconds is not None and step_delay > max_inline_wait:
            raise PacedFloodWaitError(
                step_delay,
                retry_after_seconds=step_delay,
                scope=pacing_key,
                reason=(
                    f"step_delay_seconds ({step_delay:.0f}s) exceeds max "
                    f"inline wait ({max_inline_wait:.0f}s)"
                ),
            )
        if req.group_delay_seconds is None:
            if float(getattr(pacer, "_min_interval", 0.0) or 0.0) > 0.0:
                group_delay = 0.0
            elif group_delay > max_inline_wait:
                group_delay = max_inline_wait
        if req.step_delay_seconds is None and step_delay > max_inline_wait:
            step_delay = max_inline_wait

    list_backend: Any = member_list_backend
    if list_backend is None and hasattr(backend, "get_participant"):
        list_backend = backend

    entries: list[BackfillGroupEntry] = []
    counts = {
        "added": 0,
        "already_member": 0,
        "would_change": 0,
        "skipped": 0,
        "failed": 0,
        "promoted": 0,
        "added_and_promoted": 0,
    }

    async def _run_paced(op: Any, *, consume_budget: bool = True) -> Any:
        return await _call_pacer_run(
            pacer, pacing_key, op, consume_budget=consume_budget
        )

    try:
        for group_idx, chat_id in enumerate(chat_ids):
            if group_idx > 0 and not req.dry_run and group_delay > 0.0:
                await sleep_step(group_delay, jitter_ratio, sleep=sleep)

            if authorizer is not None:
                await authorizer.require(chat_id, AccessLevel.WRITE)

            if hasattr(backend, "chat_exists"):
                exists = await backend.chat_exists(chat_id=chat_id)
                if not exists:
                    for bot in target_bots:
                        entries.append(
                            BackfillGroupEntry(
                                telegram_chat_id=chat_id,
                                user=bot,
                                action="skipped",
                                error="chat_not_found",
                            )
                        )
                        counts["skipped"] += 1
                    continue

            mutated_in_chat = 0
            for bot in target_bots:
                participant = None
                if list_backend is not None:
                    participant = await list_backend.get_participant(
                        chat_id=chat_id, user=bot
                    )

                in_chat = (
                    participant is not None
                    and participant.role not in NON_MEMBER_ROLES
                )
                is_admin = participant is not None and participant.role in {
                    "creator",
                    "admin",
                }

                if in_chat and (not req.as_admin or is_admin):
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=bot,
                            action="already_member",
                        )
                    )
                    counts["already_member"] += 1
                    continue

                if req.dry_run:
                    if req.as_admin:
                        action = (
                            "would_promote" if in_chat else "would_add_and_promote"
                        )
                    else:
                        action = "would_add"
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=bot,
                            action=action,
                        )
                    )
                    counts["would_change"] += 1
                    continue

                if mutated_in_chat > 0 and step_delay > 0.0:
                    await sleep_step(step_delay, jitter_ratio, sleep=sleep)

                added_now = False
                if not in_chat:
                    try:
                        await _run_paced(
                            lambda cid=chat_id, u=bot: backend.add_member(
                                chat_id=cid, user=u
                            )
                        )
                        added_now = True
                        mutated_in_chat += 1
                    except (AccountSafetyError, BudgetExceededError, FloodWaitError):
                        raise
                    except MemberAlreadyPresentError:
                        added_now = False
                    except Exception as exc:
                        entries.append(
                            BackfillGroupEntry(
                                telegram_chat_id=chat_id,
                                user=bot,
                                action="failed",
                                error=f"add_member failed: {exc}",
                            )
                        )
                        counts["failed"] += 1
                        continue

                if not req.as_admin:
                    if added_now:
                        entries.append(
                            BackfillGroupEntry(
                                telegram_chat_id=chat_id,
                                user=bot,
                                action="added",
                            )
                        )
                        counts["added"] += 1
                    else:
                        entries.append(
                            BackfillGroupEntry(
                                telegram_chat_id=chat_id,
                                user=bot,
                                action="already_member",
                            )
                        )
                        counts["already_member"] += 1
                    continue

                if added_now and step_delay > 0.0:
                    await sleep_step(step_delay, jitter_ratio, sleep=sleep)

                try:
                    await _run_paced(
                        lambda cid=chat_id, u=bot: _call_promote_admin(
                            backend,
                            chat_id=cid,
                            user=u,
                            add_admins=False,
                            rank=req.rank,
                        ),
                        consume_budget=in_chat,
                    )
                    mutated_in_chat += 1
                except (AccountSafetyError, BudgetExceededError, FloodWaitError):
                    raise
                except Exception as exc:
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=bot,
                            action="failed",
                            error=f"promote_admin failed: {exc}",
                        )
                    )
                    counts["failed"] += 1
                    continue

                if added_now:
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=bot,
                            action="added_and_promoted",
                        )
                    )
                    counts["added_and_promoted"] += 1
                else:
                    entries.append(
                        BackfillGroupEntry(
                            telegram_chat_id=chat_id,
                            user=bot,
                            action="promoted",
                        )
                    )
                    counts["promoted"] += 1
    except AccountSafetyError as exc:
        await _record_safety_incident(
            exc,
            rate_gate=rate_gate,
            alert_sink=alert_sink,
            account_id=account_id,
            operation="backfill_reserve_bots",
        )
        raise

    return BackfillReserveBotsResult(
        dry_run=req.dry_run,
        chats_checked=len(chat_ids),
        reserve_bots=list(target_bots),
        added=counts["added"],
        already_member=counts["already_member"],
        would_change=counts["would_change"],
        skipped=counts["skipped"],
        failed=counts["failed"],
        entries=entries,
        promoted=counts["promoted"],
        added_and_promoted=counts["added_and_promoted"],
    )

"""Tests for Track A Handoff & Anti-Ban domain fixes (groups, members, planfix).

Covers:
  * Handoff §1 ``invite_only`` enforcement in ``groups/service.py``,
    ``groups/telethon_backend.py``, and ``members/service.py``.
  * Handoff §2 ``add_admins=True`` for reserve admins, granular rights,
    ``demote_admin``, and ``backfill_reserve_admins`` (live, dry-run,
    OperationStore discovery, pacing, authorizer, safety abort).
  * ``missing_invitees`` detection in both group and member Telethon backends.
  * Anti-ban step pacing & Pacer budgets inside ``create_group``.
  * Access-control enforcement on ``get_topics_layout`` / ``set_topics_layout``.
  * Critical anti-ban fix: ``PeerFloodError`` removed from privacy errors;
    ``AccountSafetyError`` immediately aborts ``bulk_add_members`` /
    ``bulk_remove_members``, records quarantine, and emits alerts.
  * Member moderation ops: ``promote_member``, ``demote_member``,
    ``restrict_member`` (read-only without kick), ``unban_member`` with
    ``dry_run`` and ``Authorizer``.
  * Bulk pacing and ``invite_link`` fallback hint on privacy-restricted users.
  * Planfix delayed cleanup (``cleanup_delay_seconds`` / ``cleanup_jitter_ratio``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import (
    AccessConfig,
    AccessRule,
    PlanfixPluginConfig,
)
from telegram_assistant.entities import ResolvedEntity
from telegram_assistant.folders import FolderChat, FolderSnapshot
from telegram_assistant.groups.service import (
    BackfillReserveAdminsRequest,
    ContactSpec,
    GroupCreateRequest,
    InviteOnlyViolationError,
    LayoutSetRequest,
    backfill_reserve_admins,
    create_group,
    get_topics_layout,
    set_topics_layout,
)
from telegram_assistant.groups.telethon_backend import TelethonGroupBackend
from telegram_assistant.members.listing import MemberListResult, Participant
from telegram_assistant.members.service import (
    BulkMemberAddRequest,
    BulkMemberItem,
    BulkMemberRemoveItem,
    BulkMemberRemoveRequest,
    MemberAlreadyPresentError,
    MemberPrivacyError,
    ProtectedAccountError,
    bulk_add_members,
    bulk_remove_members,
    demote_member,
    promote_member,
    restrict_member,
    unban_member,
)
from telegram_assistant.members.telethon_backend import (
    _PRIVACY_RPC_ERRORS,
    TelethonMemberBackend,
)
from telegram_assistant.messages.pacing import Pacer
from telegram_assistant.observability.alerts import AlertEvent, AlertType
from telegram_assistant.persistence import OperationStatus, OperationStore
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.plugins import PluginRegistry, build_registry
from telegram_assistant.plugins.planfix import PlanfixPlugin
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    BudgetExceededError,
    PeerFloodAccountError,
)
from telegram_assistant.worker import WorkerQueue

# ---------------------------------------------------------------------------
# Helpers & fakes
# ---------------------------------------------------------------------------


class _FakeAlertSink:
    def __init__(self) -> None:
        self.events: list[AlertEvent] = []

    async def emit(self, event: AlertEvent) -> None:
        self.events.append(event)


class _FakeResolver:
    def __init__(self, mapping: dict[object, int]) -> None:
        self._mapping = mapping

    async def resolve(self, ref: object) -> ResolvedEntity:
        if ref in self._mapping:
            cid = self._mapping[ref]
            return ResolvedEntity(
                chat_id=cid, title=f"Chat {cid}", kind="supergroup"
            )
        raise LookupError(f"unknown {ref!r}")


class _FakeFolderBackend:
    def __init__(self, folders: list[FolderSnapshot] | None = None) -> None:
        self._folders = (
            folders
            if folders is not None
            else [FolderSnapshot(folder_id=2, folder_name="Planfix clients", chats=[])]
        )
        self.added: list[tuple[int, int]] = []

    async def list_folders(self) -> list[FolderSnapshot]:
        return [
            FolderSnapshot(
                folder_id=f.folder_id, folder_name=f.folder_name, chats=list(f.chats)
            )
            for f in self._folders
        ]

    async def resolve_chat(self, chat_ref: str | int) -> FolderChat:
        if isinstance(chat_ref, int):
            return FolderChat(chat_id=chat_ref, title=f"Chat {chat_ref}")
        raise LookupError(f"unknown {chat_ref!r}")

    async def add_chat_to_folder(self, folder_id: int, chat_id: int) -> None:
        self.added.append((folder_id, chat_id))


class _RichGroupBackend:
    """GroupBackend recording ``add_admins``/``rank`` and simulating errors."""

    def __init__(
        self,
        *,
        chat_id: int = -100500,
        invite_link: str = "https://t.me/+safeinvite",
        fail_on_add: dict[str, BaseException] | None = None,
        fail_on_promote: dict[str, BaseException] | None = None,
        existing_chats: set[int] | None = None,
    ) -> None:
        self._chat_id = chat_id
        self._invite_link = invite_link
        self._fail_on_add = fail_on_add or {}
        self._fail_on_promote = fail_on_promote or {}
        self._existing_chats = existing_chats
        self.created: list[dict[str, Any]] = []
        self.added: list[tuple[int, str]] = []
        self.promoted: list[dict[str, Any]] = []
        self.imported: list[tuple[str, str, str]] = []
        self.invite_calls: list[int] = []
        self.current_tabs = False

    async def create_supergroup(
        self, *, title: str, about: str | None, enable_topics: bool
    ) -> int:
        self.created.append(
            {"title": title, "about": about, "enable_topics": enable_topics}
        )
        return self._chat_id

    async def add_member(self, *, chat_id: int, user: str) -> None:
        if user in self._fail_on_add:
            raise self._fail_on_add[user]
        self.added.append((chat_id, user))

    async def import_contact(
        self, *, phone: str, first_name: str, last_name: str = ""
    ) -> int | None:
        self.imported.append((phone, first_name, last_name))
        return 777

    async def promote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        add_admins: bool = False,
        rank: str = "admin",
    ) -> None:
        if user in self._fail_on_promote:
            raise self._fail_on_promote[user]
        self.promoted.append(
            {"chat_id": chat_id, "user": user, "add_admins": add_admins, "rank": rank}
        )

    async def create_invite_link(self, *, chat_id: int) -> str:
        self.invite_calls.append(chat_id)
        return self._invite_link

    async def send_message(self, *, chat_id: int, text: str) -> int:
        return 10

    async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
        self.current_tabs = tabs

    async def get_topics_layout(self, *, chat_id: int) -> bool:
        return self.current_tabs

    async def set_title(self, *, chat_id: int, title: str) -> None:
        return None

    async def chat_exists(self, *, chat_id: int) -> bool:
        if self._existing_chats is None:
            return True
        return chat_id in self._existing_chats

    async def set_default_permissions(
        self, *, chat_id: int, allow_create_topics: bool, allow_pin_messages: bool
    ) -> None:
        return None

    async def get_recent_messages(
        self, *, chat_id: int, limit: int
    ) -> list[dict[str, Any]]:
        return []

    async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
        return None


class _FakeMemberListBackend:
    """Returns configured Participant records per (chat_id, normalized_user)."""

    def __init__(self, participants: dict[tuple[int, str], Participant]) -> None:
        self._participants = participants

    async def list_participants(
        self, *, chat_id: int, limit: int, query: str | None, filter: str
    ) -> MemberListResult:
        raise NotImplementedError

    async def get_participant(self, *, chat_id: int, user: str) -> Participant | None:
        return self._participants.get((chat_id, user.lower()))


class _FakeTelethonClient:
    """Minimal Telethon client stand-in for backend unit tests."""

    def __init__(
        self,
        *,
        response: Any = None,
        responses: list[Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self._response = response
        self._responses = list(responses) if responses is not None else None
        self._error = error
        self.calls: list[Any] = []
        self.entities: list[Any] = []

    async def get_input_entity(self, ref: Any) -> Any:
        self.entities.append(ref)
        return SimpleNamespace(ref=ref)

    async def __call__(self, request: Any) -> Any:
        self.calls.append(request)
        if self._error is not None:
            raise self._error
        if self._responses is not None and self._responses:
            return self._responses.pop(0)
        return self._response


class _FakeMemberBackend:
    def __init__(
        self,
        *,
        privacy_for: set[str] | None = None,
        already_present: set[str] | None = None,
        fail_add: dict[str, BaseException] | None = None,
        fail_ban: dict[str, BaseException] | None = None,
        invite_link: str = "https://t.me/+fallbacklink",
    ) -> None:
        self._privacy = privacy_for or set()
        self._already = already_present or set()
        self._fail_add = fail_add or {}
        self._fail_ban = fail_ban or {}
        self._invite_link = invite_link
        self.added: list[tuple[int, str]] = []
        self.promoted: list[dict[str, Any]] = []
        self.demoted: list[tuple[int, str, str]] = []
        self.restricted: list[dict[str, Any]] = []
        self.banned: list[tuple[int, str]] = []
        self.unbanned: list[tuple[int, str]] = []
        self.invite_link_calls: list[int] = []

    async def add_member(self, *, chat_id: int, user: str) -> None:
        if user in self._fail_add:
            raise self._fail_add[user]
        if user in self._privacy:
            raise MemberPrivacyError(f"privacy restricted for {user}")
        if user in self._already:
            raise MemberAlreadyPresentError(f"already in chat {user}")
        self.added.append((chat_id, user))

    async def promote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        add_admins: bool = False,
        rank: str = "admin",
    ) -> None:
        self.promoted.append(
            {"chat_id": chat_id, "user": user, "add_admins": add_admins, "rank": rank}
        )

    async def demote_admin(self, *, chat_id: int, user: str, rank: str = "") -> None:
        self.demoted.append((chat_id, user, rank))

    async def restrict_member(self, **kwargs: Any) -> None:
        self.restricted.append(kwargs)

    async def ban_member(self, *, chat_id: int, user: str) -> None:
        if user in self._fail_ban:
            raise self._fail_ban[user]
        self.banned.append((chat_id, user))

    async def unban_member(self, *, chat_id: int, user: str) -> None:
        self.unbanned.append((chat_id, user))

    async def create_invite_link(self, *, chat_id: int) -> str:
        self.invite_link_calls.append(chat_id)
        return self._invite_link


def _make_queue(store: OperationStore) -> WorkerQueue:
    async def _no_sleep(_seconds: float) -> None:
        return None

    return WorkerQueue(
        store,
        max_parallel=1,
        flood_wait_safety_margin_seconds=1.0,
        sleep=_no_sleep,
    )


def _make_authorizer(chat_id: int, permission: str) -> Authorizer:
    policy = AccessConfig(rules=[AccessRule(chat="allowed_chat", permission=permission)])
    return Authorizer(policy, resolver=_FakeResolver({"allowed_chat": chat_id}))


# ---------------------------------------------------------------------------
# 1. Handoff §1: invite_only enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_kwargs,expected_fragment",
    [
        ({"members": ["@client_human"]}, "members="),
        ({"managers": ["@manager_human"]}, "managers="),
        ({"admins": ["@admin_human"]}, "admins="),
        (
            {"contacts": [ContactSpec(phone="+79222222222", name="Иван")]},
            "ImportContacts is disabled",
        ),
        ({"telegram_id": "123456789"}, "telegram_id="),
    ],
)
async def test_groups_invite_only_rejects_humans_before_touching_telegram(
    minimal_config_yaml: str,
    tmp_path: Path,
    bad_kwargs: dict[str, Any],
    expected_fragment: str,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.invite_only = True
    store = OperationStore(tmp_path / "state.db")
    backend = _RichGroupBackend()
    folder_backend = _FakeFolderBackend()

    request = GroupCreateRequest(title="Client Safe", external_ref=101, **bad_kwargs)
    with pytest.raises(InviteOnlyViolationError, match=expected_fragment):
        await create_group(
            backend=backend,
            folder_backend=folder_backend,
            store=store,
            config=cfg.telegram,
            plugins=build_registry(cfg),
            request=request,
        )

    assert backend.created == []
    assert backend.imported == []
    assert backend.added == []
    # Idempotency row was NOT created on validation error.
    assert store.find_by_idempotency_key("group_create:external_ref=101") is None


async def test_groups_invite_only_allows_reserves_bots_and_forces_invite_link(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.invite_only = True
    cfg.telegram.defaults.create_invite_link = False
    store = OperationStore(tmp_path / "state.db")
    backend = _RichGroupBackend()
    folder_backend = _FakeFolderBackend()

    # Configured bot (@planfix_bot) in members + telegram_id="0" (meaning absent)
    # + explicit create_invite_link=False -> must succeed AND force invite link!
    request = GroupCreateRequest(
        title="Invite Only Client",
        external_ref=102,
        members=["@planfix_bot", "   "],
        telegram_id="0",
        create_invite_link=False,
    )
    result, op = await create_group(
        backend=backend,
        folder_backend=folder_backend,
        store=store,
        config=cfg.telegram,
        plugins=build_registry(cfg),
        request=request,
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.invite_link == "https://t.me/+safeinvite"
    assert backend.invite_calls == [-100500]
    assert backend.imported == []
    assert set(result.members_added) == {"@planfix_bot", "@reserve_account"}


async def test_groups_invite_only_via_request_param_overrides_config(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    assert cfg.telegram.invite_only is False
    store = OperationStore(tmp_path / "state.db")
    backend = _RichGroupBackend()

    with pytest.raises(InviteOnlyViolationError):
        await create_group(
            backend=backend,
            folder_backend=_FakeFolderBackend(),
            store=store,
            config=cfg.telegram,
            plugins=build_registry(cfg),
            request=GroupCreateRequest(
                title="Req InviteOnly", members=["@stranger"], invite_only=True
            ),
        )
    assert backend.created == []


async def test_telethon_group_backend_disables_import_contact_in_invite_only() -> None:
    client = _FakeTelethonClient()
    backend = TelethonGroupBackend(client, invite_only=True)

    with pytest.raises(ValueError, match="ImportContacts is disabled"):
        await backend.import_contact(phone="+79222222222", first_name="Ivan")
    assert client.calls == []


async def test_bulk_add_members_invite_only_rejects_humans_allows_reserves(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.invite_only = True
    store = OperationStore(tmp_path / "state.db")
    queue = _make_queue(store)
    backend = _FakeMemberBackend()

    with pytest.raises(ValueError, match="invite_only"):
        await bulk_add_members(
            backend=backend,
            store=store,
            queue=queue,
            request=BulkMemberAddRequest(
                telegram_chat_id=-100,
                items=(BulkMemberItem(user="@client_human"),),
            ),
            config=cfg.telegram,
            plugins=build_registry(cfg),
        )
    assert backend.added == []

    # Reserve admin + configured bot are allowed even in invite_only mode.
    result, op = await bulk_add_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-100,
            items=(
                BulkMemberItem(user="@reserve_account", role="admin", add_admins=True),
                BulkMemberItem(user="@planfix_bot"),
            ),
        ),
        config=cfg.telegram,
        plugins=build_registry(cfg),
    )
    assert op.status is OperationStatus.COMPLETED
    assert result.added == 2
    assert backend.promoted == [
        {
            "chat_id": -100,
            "user": "@reserve_account",
            "add_admins": True,
            "rank": "admin",
        }
    ]


# ---------------------------------------------------------------------------
# 2. Handoff §2: add_admins=True for reserve admins, granular rights, demote
# ---------------------------------------------------------------------------


async def test_create_group_gives_add_admins_true_only_to_reserve_admins(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.reserve_admins = ["@pool_acc_1", "@pool_acc_2"]
    store = OperationStore(tmp_path / "state.db")
    backend = _RichGroupBackend()

    result, op = await create_group(
        backend=backend,
        folder_backend=_FakeFolderBackend(),
        store=store,
        config=cfg.telegram,
        plugins=PluginRegistry(),
        request=GroupCreateRequest(
            title="Pool Rights Test",
            admins=["@human_admin"],
        ),
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.admins_promoted == ["@human_admin", "@pool_acc_1", "@pool_acc_2"]
    by_user = {p["user"]: p["add_admins"] for p in backend.promoted}
    assert by_user == {
        "@human_admin": False,
        "@pool_acc_1": True,
        "@pool_acc_2": True,
    }


async def test_telethon_group_backend_promote_and_demote_admin_rights() -> None:
    client = _FakeTelethonClient()
    backend = TelethonGroupBackend(client)

    await backend.promote_admin(
        chat_id=-10099,
        user="@pool2",
        add_admins=True,
        rank="pool-admin",
        post_messages=True,
        manage_topics=True,
    )
    req = client.calls[0]
    assert req.rank == "pool-admin"
    assert req.admin_rights.add_admins is True
    assert req.admin_rights.post_messages is True
    assert req.admin_rights.manage_topics is True

    await backend.demote_admin(chat_id=-10099, user="@pool2")
    demote_req = client.calls[1]
    assert demote_req.rank == ""
    assert demote_req.admin_rights.add_admins is False
    assert demote_req.admin_rights.change_info is False
    assert demote_req.admin_rights.delete_messages is False
    assert demote_req.admin_rights.ban_users is False
    assert demote_req.admin_rights.invite_users is False
    assert demote_req.admin_rights.manage_topics is False


# ---------------------------------------------------------------------------
# 3. Handoff §2: backfill_reserve_admins
# ---------------------------------------------------------------------------


async def test_backfill_reserve_admins_reads_store_and_promotes_missing(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.reserve_admins = ["@pool1", "@pool2"]
    store = OperationStore(tmp_path / "state.db")

    # Seed two completed group_create ops and one failed op (which must be ignored).
    b1 = store.begin_operation(
        operation_type="group_create",
        idempotency_key="group_create:external_ref=1",
        request_payload={"title": "G1"},
    )
    store.complete_operation(b1.operation.id, {"telegram_chat_id": -1001, "title": "G1"})

    b2 = store.begin_operation(
        operation_type="group_create",
        idempotency_key="group_create:external_ref=2",
        request_payload={"title": "G2"},
    )
    store.complete_operation(b2.operation.id, {"telegram_chat_id": -1002, "title": "G2"})

    b3 = store.begin_operation(
        operation_type="group_create",
        idempotency_key="group_create:external_ref=3",
        request_payload={"title": "G3"},
    )
    store.fail_operation(b3.operation.id, "failed")

    # Chat -1001: @pool1 is already admin; @pool2 is not in chat.
    # Chat -1002: @pool1 is member (not admin); @pool2 left the chat.
    list_backend = _FakeMemberListBackend(
        {
            (-1001, "@pool1"): Participant(1, "pool1", "P1", None, False, "admin"),
            (-1002, "@pool1"): Participant(1, "pool1", "P1", None, False, "member"),
            (-1002, "@pool2"): Participant(2, "pool2", "P2", None, False, "left"),
        }
    )
    backend = _RichGroupBackend()
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    # First: dry_run=True previews without mutating or sleeping.
    dry_res = await backfill_reserve_admins(
        backend=backend,
        config=cfg.telegram,
        store=store,
        member_list_backend=list_backend,
        request=BackfillReserveAdminsRequest(dry_run=True, group_delay_seconds=5.0),
        sleep=_fake_sleep,
    )
    assert dry_res.dry_run is True
    assert dry_res.chats_checked == 2
    assert dry_res.already_admin == 1
    assert dry_res.would_change == 3
    assert backend.added == []
    assert backend.promoted == []
    assert sleeps == []
    assert [(e.telegram_chat_id, e.user, e.action) for e in dry_res.entries] == [
        (-1001, "@pool1", "already_admin"),
        (-1001, "@pool2", "would_add_and_promote"),
        (-1002, "@pool1", "would_promote"),
        (-1002, "@pool2", "would_add_and_promote"),
    ]

    # Now live run with group_delay_seconds=5.0 and step_delay_seconds=1.5.
    live_res = await backfill_reserve_admins(
        backend=backend,
        config=cfg.telegram,
        store=store,
        member_list_backend=list_backend,
        request=BackfillReserveAdminsRequest(
            dry_run=False,
            group_delay_seconds=5.0,
            step_delay_seconds=1.5,
        ),
        sleep=_fake_sleep,
    )
    assert live_res.dry_run is False
    assert live_res.already_admin == 1
    assert live_res.promoted == 1
    assert live_res.added_and_promoted == 2
    assert live_res.failed == 0
    assert backend.added == [(-1001, "@pool2"), (-1002, "@pool2")]
    assert backend.promoted == [
        {"chat_id": -1001, "user": "@pool2", "add_admins": True, "rank": "admin"},
        {"chat_id": -1002, "user": "@pool1", "add_admins": True, "rank": "admin"},
        {"chat_id": -1002, "user": "@pool2", "add_admins": True, "rank": "admin"},
    ]
    # 1.5s after add in -1001, 5.0s between -1001 and -1002, 1.5s after add in -1002.
    assert sleeps == [1.5, 5.0, 1.5]


async def test_backfill_reserve_admins_aborts_on_safety_error_and_quarantines(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.reserve_admins = ["@pool_new"]
    backend = _RichGroupBackend(
        fail_on_add={"@pool_new": PeerFloodAccountError("PEER_FLOOD", account_id="acc1")}
    )
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()

    with pytest.raises(PeerFloodAccountError):
        await backfill_reserve_admins(
            backend=backend,
            config=cfg.telegram,
            request=BackfillReserveAdminsRequest(chat_ids=[-1001, -1002, -1003]),
            rate_gate=rate_gate,
            alert_sink=alerts,
            account_id="acc1",
        )

    assert rate_gate.is_quarantined("acc1") is True
    assert len(alerts.events) == 1
    assert alerts.events[0].type is AlertType.ACCOUNT_PEER_FLOOD


# ---------------------------------------------------------------------------
# 4. missing_invitees inspection (groups + members Telethon backends)
# ---------------------------------------------------------------------------


async def test_group_backend_add_member_checks_missing_invitees() -> None:
    invited_missing = SimpleNamespace(
        updates=None,
        missing_invitees=[
            SimpleNamespace(user_id=999, premium_would_allow_invite=True)
        ],
    )
    backend = TelethonGroupBackend(_FakeTelethonClient(response=invited_missing))

    with pytest.raises(MemberPrivacyError, match="missing_invitees.*premium_would_allow_invite"):
        await backend.invite_user(chat_id=-1001, user="@private_user")

    # Empty missing_invitees succeeds cleanly.
    invited_ok = SimpleNamespace(updates=None, missing_invitees=[])
    ok_backend = TelethonGroupBackend(_FakeTelethonClient(response=invited_ok))
    await ok_backend.add_member(chat_id=-1001, user="@open_user")


async def test_member_backend_add_member_checks_missing_invitees(
    tmp_path: Path,
) -> None:
    invited_missing = SimpleNamespace(
        updates=None,
        missing_invitees=[SimpleNamespace(user_id=555, premium_would_allow_invite=False)],
    )
    backend = TelethonMemberBackend(_FakeTelethonClient(response=invited_missing))
    store = OperationStore(tmp_path / "state.db")
    queue = _make_queue(store)

    result, op = await bulk_add_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberAddRequest(
            telegram_chat_id=-1001,
            items=(BulkMemberItem(user="@ghost_privacy"),),
            invite_link="https://t.me/+use-this-link",
        ),
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.added == 0
    assert result.privacy == 1
    assert result.items[0].status == "privacy"
    assert "missing_invitees" in (result.items[0].error or "")
    assert result.items[0].invite_link == "https://t.me/+use-this-link"


# ---------------------------------------------------------------------------
# 5. Anti-ban pacing inside create_group & TelethonGroupBackend.create_supergroup
# ---------------------------------------------------------------------------


async def test_create_group_step_delay_and_pacer_budget(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.group_create_step_delay_seconds = 1.25
    store = OperationStore(tmp_path / "state.db")
    rate_gate = RateGateStore(tmp_path / "gate.db")
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    pacer = Pacer(
        rate_gate,
        min_interval_seconds=0.0,
        hourly_limit=1,
        daily_limit=1,
        sleep=_fake_sleep,
        clock=lambda: 1000.0,
    )
    backend = _RichGroupBackend()
    result, op = await create_group(
        backend=backend,
        folder_backend=_FakeFolderBackend(),
        store=store,
        config=cfg.telegram,
        plugins=PluginRegistry(),
        request=GroupCreateRequest(title="Paced Group", external_ref=501),
        pacer=pacer,
        account_id="acc1",
        sleep=_fake_sleep,
    )

    assert op.status is OperationStatus.COMPLETED
    assert result.telegram_chat_id == -100500
    # Steps: set_default_permissions, set_topics_layout, 2x add_member,
    # 1x promote_admin, create_invite_link, add_chat_to_folder -> 7 pauses.
    assert len(sleeps) >= 6
    assert all(s == pytest.approx(1.25) for s in sleeps)

    # Second group hits the hourly budget=1 -> raises BudgetExceededError and
    # leaves the idempotency row deleted so a later retry can succeed.
    with pytest.raises(BudgetExceededError):
        await create_group(
            backend=backend,
            folder_backend=_FakeFolderBackend(),
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(title="Second Group", external_ref=502),
            pacer=pacer,
            account_id="acc1",
            sleep=_fake_sleep,
        )
    assert store.find_by_idempotency_key("group_create:external_ref=502") is None


async def test_telethon_group_backend_pauses_before_toggle_forum() -> None:
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    create_resp = SimpleNamespace(chats=[SimpleNamespace(id=12345)])
    client = _FakeTelethonClient(responses=[create_resp, None])
    backend = TelethonGroupBackend(
        client, step_delay_seconds=2.0, jitter_ratio=0.0, sleep=_fake_sleep
    )
    chat_id = await backend.create_supergroup(
        title="Forum", about=None, enable_topics=True
    )
    assert chat_id == 12345
    assert sleeps == [2.0]


async def test_create_group_safety_error_not_swallowed_into_skipped(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    store = OperationStore(tmp_path / "state.db")
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()
    backend = _RichGroupBackend(
        fail_on_add={
            "@reserve_account": AccountFrozenError(
                "FROZEN_METHOD_INVALID", account_id="acc_frozen"
            )
        }
    )

    with pytest.raises(AccountFrozenError):
        await create_group(
            backend=backend,
            folder_backend=_FakeFolderBackend(),
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(title="Frozen Create", external_ref=700),
            rate_gate=rate_gate,
            alert_sink=alerts,
            account_id="acc_frozen",
        )

    op = store.find_by_idempotency_key("group_create:external_ref=700")
    assert op is not None and op.status is OperationStatus.NEEDS_REVIEW
    assert rate_gate.is_quarantined("acc_frozen") is True
    assert len(alerts.events) == 1
    assert alerts.events[0].type is AlertType.ACCOUNT_FROZEN


# ---------------------------------------------------------------------------
# 6. Security fix: Authorizer enforcement on layout endpoints
# ---------------------------------------------------------------------------


async def test_layout_endpoints_enforce_read_and_write_authorizer(
    tmp_path: Path,
) -> None:
    store = OperationStore(tmp_path / "state.db")
    backend = _RichGroupBackend()

    read_only_auth = _make_authorizer(chat_id=42, permission="read")
    # Allowed chat READ succeeds
    assert (
        await get_topics_layout(
            backend=backend, telegram_chat_id=42, authorizer=read_only_auth
        )
        == "list"
    )
    # Disallowed chat READ denied
    with pytest.raises(AccessDenied):
        await get_topics_layout(
            backend=backend, telegram_chat_id=999, authorizer=read_only_auth
        )
    # READ-only chat denied for set_topics_layout (WRITE required), no op stored
    with pytest.raises(AccessDenied):
        await set_topics_layout(
            backend=backend,
            store=store,
            request=LayoutSetRequest(telegram_chat_id=42, layout="tabs"),
            authorizer=read_only_auth,
        )
    assert store.find_by_idempotency_key("group_layout_set:chat=42:layout=tabs") is None

    # WRITE-granted chat succeeds
    write_auth = _make_authorizer(chat_id=42, permission="write")
    result, op = await set_topics_layout(
        backend=backend,
        store=store,
        request=LayoutSetRequest(telegram_chat_id=42, layout="tabs"),
        authorizer=write_auth,
    )
    assert op.status is OperationStatus.COMPLETED
    assert result.layout == "tabs"


# ---------------------------------------------------------------------------
# 7. CRITICAL ANTI-BAN FIX: PeerFloodError & AccountSafetyError in members
# ---------------------------------------------------------------------------


def test_peer_flood_removed_from_privacy_rpc_errors() -> None:
    assert "PeerFloodError" not in _PRIVACY_RPC_ERRORS


@pytest.mark.parametrize(
    "exc_name,exc_msg,expected_cls",
    [
        ("PeerFloodError", "Too many requests (PEER_FLOOD)", PeerFloodAccountError),
        ("RPCError", "FROZEN_METHOD_INVALID", AccountFrozenError),
        ("UserDeactivatedBanError", "USER_DEACTIVATED_BAN", AccountBannedError),
    ],
)
async def test_telethon_member_backend_classifies_account_safety_errors(
    exc_name: str,
    exc_msg: str,
    expected_cls: type[Exception],
) -> None:
    exc_cls = type(exc_name, (Exception,), {})
    client = _FakeTelethonClient(error=exc_cls(exc_msg))
    backend = TelethonMemberBackend(
        client, account_id="acc_worker", peer_flood_quarantine_seconds=3600
    )

    with pytest.raises(expected_cls) as exc_info:
        await backend.add_member(chat_id=-1001, user="@someone")
    assert getattr(exc_info.value, "account_id", None) == "acc_worker"


@pytest.mark.parametrize(
    "safety_err,expected_alert_type",
    [
        (
            PeerFloodAccountError("PEER_FLOOD", account_id="acc_pf", quarantine_seconds=86400),
            AlertType.ACCOUNT_PEER_FLOOD,
        ),
        (
            AccountFrozenError("FROZEN_METHOD_INVALID", account_id="acc_fr"),
            AlertType.ACCOUNT_FROZEN,
        ),
        (
            AccountBannedError("USER_DEACTIVATED_BAN", account_id="acc_bn"),
            AlertType.ACCOUNT_BANNED,
        ),
    ],
)
async def test_bulk_add_aborts_immediately_on_safety_error_even_with_continue_on_error(
    tmp_path: Path,
    safety_err: AccountSafetyError,
    expected_alert_type: AlertType,
) -> None:
    store = OperationStore(tmp_path / "state.db")
    queue = _make_queue(store)
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()
    backend = _FakeMemberBackend(fail_add={"@second": safety_err})

    with pytest.raises(type(safety_err)):
        await bulk_add_members(
            backend=backend,
            store=store,
            queue=queue,
            request=BulkMemberAddRequest(
                telegram_chat_id=-1001,
                items=(
                    BulkMemberItem(user="@first"),
                    BulkMemberItem(user="@second"),
                    BulkMemberItem(user="@third"),
                    BulkMemberItem(user="@fourth"),
                ),
                continue_on_error=True,
                operation_id="op-safety-abort",
            ),
            rate_gate=rate_gate,
            alert_sink=alerts,
        )

    # CRITICAL: @third and @fourth were NEVER attempted!
    assert backend.added == [(-1001, "@first")]
    op = store.find_by_idempotency_key("member_bulk_add:id=op-safety-abort")
    assert op is not None and op.status is OperationStatus.NEEDS_REVIEW
    assert safety_err.account_id is not None
    assert rate_gate.is_quarantined(safety_err.account_id) is True
    assert len(alerts.events) == 1
    assert alerts.events[0].type is expected_alert_type


async def test_bulk_remove_aborts_immediately_on_safety_error(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "state.db")
    queue = _make_queue(store)
    rate_gate = RateGateStore(tmp_path / "gate.db")
    alerts = _FakeAlertSink()
    backend = _FakeMemberBackend(
        fail_ban={"@second": AccountFrozenError("FROZEN_METHOD_INVALID", account_id="acc_rm")}
    )

    with pytest.raises(AccountFrozenError):
        await bulk_remove_members(
            backend=backend,
            store=store,
            queue=queue,
            request=BulkMemberRemoveRequest(
                telegram_chat_id=-1001,
                items=(
                    BulkMemberRemoveItem(user="@first"),
                    BulkMemberRemoveItem(user="@second"),
                    BulkMemberRemoveItem(user="@third"),
                ),
                continue_on_error=True,
                operation_id="op-rm-safety",
            ),
            rate_gate=rate_gate,
            alert_sink=alerts,
        )

    # @third was NEVER attempted!
    assert backend.banned == [(-1001, "@first")]
    assert rate_gate.is_quarantined("acc_rm") is True
    assert len(alerts.events) == 1
    assert alerts.events[0].type is AlertType.ACCOUNT_FROZEN


# ---------------------------------------------------------------------------
# 8. Moderation ops: promote, demote, restrict (no kick), unban
# ---------------------------------------------------------------------------


async def test_telethon_member_backend_promote_demote_and_restrict() -> None:
    client = _FakeTelethonClient()
    backend = TelethonMemberBackend(client)

    await backend.promote_admin(
        chat_id=-1001, user="@alice", add_admins=True, rank="lead"
    )
    promote_req = client.calls[0]
    assert promote_req.admin_rights.add_admins is True
    assert promote_req.rank == "lead"

    await backend.demote_admin(chat_id=-1001, user="@alice")
    demote_req = client.calls[1]
    assert demote_req.admin_rights.add_admins is False
    assert demote_req.admin_rights.ban_users is False
    assert demote_req.rank == ""

    until = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    await backend.restrict_member(
        chat_id=-1001, user="@noisy", until_date=until, send_messages=True
    )
    restrict_req = client.calls[2]
    # Must NOT kick: view_messages stays False!
    assert restrict_req.banned_rights.view_messages is False
    assert restrict_req.banned_rights.send_messages is True
    assert restrict_req.banned_rights.until_date == until


async def test_member_moderation_service_dry_run_and_authorizer() -> None:
    backend = _FakeMemberBackend()
    read_auth = _make_authorizer(chat_id=42, permission="read")
    write_auth = _make_authorizer(chat_id=42, permission="write")

    # Denied with READ-only authorizer (even on dry_run!)
    for fn in (promote_member, demote_member, restrict_member, unban_member):
        with pytest.raises(AccessDenied):
            await fn(
                backend=backend,
                chat_id=42,
                user="@bob",
                dry_run=True,
                authorizer=read_auth,
            )

    # Dry-run with WRITE authorizer does NOT touch backend
    r_prom = await promote_member(
        backend=backend,
        chat_id=42,
        user="@bob",
        add_admins=True,
        rank="mod",
        dry_run=True,
        authorizer=write_auth,
    )
    r_dem = await demote_member(
        backend=backend, chat_id=42, user="@bob", dry_run=True, authorizer=write_auth
    )
    r_res = await restrict_member(
        backend=backend, chat_id=42, user="@bob", dry_run=True, authorizer=write_auth
    )
    r_unb = await unban_member(
        backend=backend, chat_id=42, user="@bob", dry_run=True, authorizer=write_auth
    )
    assert [r_prom.action, r_dem.action, r_res.action, r_unb.action] == [
        "would_promote",
        "would_demote",
        "would_restrict",
        "would_unban",
    ]
    assert backend.promoted == []
    assert backend.demoted == []
    assert backend.restricted == []
    assert backend.unbanned == []

    # Live calls execute cleanly
    assert (
        await promote_member(
            backend=backend,
            chat_id=42,
            user="Bob",
            add_admins=True,
            rank="mod",
            authorizer=write_auth,
        )
    ).action == "promoted"
    assert (
        await demote_member(
            backend=backend, chat_id=42, user="Bob", authorizer=write_auth
        )
    ).action == "demoted"
    assert (
        await restrict_member(
            backend=backend, chat_id=42, user="Bob", authorizer=write_auth
        )
    ).action == "restricted"
    assert (
        await unban_member(
            backend=backend, chat_id=42, user="Bob", authorizer=write_auth
        )
    ).action == "unbanned"

    assert backend.promoted == [
        {"chat_id": 42, "user": "@bob", "add_admins": True, "rank": "mod"}
    ]
    assert backend.demoted == [(42, "@bob", "")]
    assert len(backend.restricted) == 1
    assert backend.unbanned == [(42, "@bob")]


# ---------------------------------------------------------------------------
# 9. Bulk member pacing & invite_link fallback hint
# ---------------------------------------------------------------------------


async def test_bulk_add_pacing_and_lazy_invite_link_fallback_and_replay(
    tmp_path: Path,
) -> None:
    store = OperationStore(tmp_path / "state.db")
    queue = _make_queue(store)
    backend = _FakeMemberBackend(
        privacy_for={"@priv1", "@priv2"},
        invite_link="https://t.me/+lazy-link",
    )
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    req = BulkMemberAddRequest(
        telegram_chat_id=-1009,
        items=(
            BulkMemberItem(user="@open"),
            BulkMemberItem(user="@priv1"),
            BulkMemberItem(user="@priv2"),
        ),
        operation_id="op-fallback-pace",
        invite_link_fallback=True,
    )
    res, op = await bulk_add_members(
        backend=backend,
        store=store,
        queue=queue,
        request=req,
        step_delay_seconds=3.0,
        sleep=_fake_sleep,
    )

    assert op.status is OperationStatus.COMPLETED
    assert res.added == 1
    assert res.privacy == 2
    # Invite link fetched lazily ONCE and reused for both privacy items.
    assert backend.invite_link_calls == [-1009]
    assert res.items[0].invite_link is None
    assert res.items[1].invite_link == "https://t.me/+lazy-link"
    assert res.items[2].invite_link == "https://t.me/+lazy-link"
    assert res.items[1].to_dict()["invite_link"] == "https://t.me/+lazy-link"
    assert "invite_link" not in res.items[0].to_dict()
    # Inter-member delay called between items (2 pauses for 3 items).
    assert sleeps == [3.0, 3.0]

    # Replay preserves the invite_link hint from SQLite without hitting backend.
    replayed, _ = await bulk_add_members(
        backend=_FakeMemberBackend(),
        store=store,
        queue=queue,
        request=req,
    )
    assert replayed.items[1].invite_link == "https://t.me/+lazy-link"
    assert replayed.items[2].invite_link == "https://t.me/+lazy-link"


async def test_bulk_remove_inter_member_pacing(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "state.db")
    queue = _make_queue(store)
    backend = _FakeMemberBackend()
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    res, op = await bulk_remove_members(
        backend=backend,
        store=store,
        queue=queue,
        request=BulkMemberRemoveRequest(
            telegram_chat_id=-1009,
            items=(
                BulkMemberRemoveItem(user="@a"),
                BulkMemberRemoveItem(user="@b"),
            ),
            operation_id="op-rm-pace",
        ),
        step_delay_seconds=2.5,
        sleep=_fake_sleep,
    )
    assert op.status is OperationStatus.COMPLETED
    assert res.removed == 2
    assert sleeps == [2.5]


# ---------------------------------------------------------------------------
# 10. Planfix delayed cleanup (Handoff §3)
# ---------------------------------------------------------------------------


async def test_planfix_cleanup_delays_before_deleting_when_configured() -> None:
    events: list[str] = []

    async def _fake_sleep(sec: float) -> None:
        events.append(f"sleep:{sec:.2f}")

    class _RecordingCleanupBackend:
        async def send_message(
            self, *, chat_id: int, text: str, topic_id: int | None = None
        ) -> int:
            events.append(f"send:{text}")
            return 200

        async def get_recent_messages(
            self, *, chat_id: int, limit: int, topic_id: int | None = None
        ) -> list[dict[str, Any]]:
            return [
                {
                    "id": 199,
                    "sender_username": "planfix_bot",
                    "reply_to_msg_id": None,
                    "text": "welcome",
                },
                {
                    "id": 200,
                    "sender_username": "me",
                    "reply_to_msg_id": None,
                    "text": "/task 77",
                },
                {
                    "id": 201,
                    "sender_username": "planfix_bot",
                    "reply_to_msg_id": 200,
                    "text": "linked",
                },
            ]

        async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
            events.append(f"delete:{sorted(int(m) for m in message_ids)}")

    plugin = PlanfixPlugin(
        PlanfixPluginConfig(
            enabled=True,
            cleanup_messages=True,
            task_reply_wait_seconds=0,
            cleanup_delay_seconds=12.0,
            cleanup_jitter_ratio=0.0,
        ),
        sleep=_fake_sleep,
    )

    skipped: list[dict[str, Any]] = []
    sent = await plugin.after_group_create(
        backend=_RecordingCleanupBackend(),
        chat_id=-1001,
        external_ref=77,
        members_added=["@planfix_bot"],
        skipped=skipped,
    )
    assert sent is True
    assert skipped == []
    assert events == ["send:/task 77", "sleep:12.00", "delete:[199, 200, 201]"]

    # Also verify topic cleanup uses the same delay with jitter=0.2 in range [9.6, 14.4].
    events.clear()
    jitter_plugin = PlanfixPlugin(
        PlanfixPluginConfig(
            enabled=True,
            cleanup_messages=True,
            task_reply_wait_seconds=0,
            cleanup_delay_seconds=10.0,
            cleanup_jitter_ratio=0.2,
        ),
        sleep=_fake_sleep,
    )
    sent_topic = await jitter_plugin.after_topic_create(
        backend=_RecordingCleanupBackend(),
        chat_id=-1001,
        topic_id=55,
        external_ref=77,
        skipped=[],
    )
    assert sent_topic is True
    assert events[0] == "send:/task 77"
    assert events[1].startswith("sleep:")
    slept = float(events[1].split(":", 1)[1])
    assert 8.0 <= slept <= 12.0
    assert events[2] == "delete:[199, 200, 201]"


async def test_planfix_cleanup_zero_delay_does_not_sleep() -> None:
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    class _Backend:
        async def send_message(self, *, chat_id: int, text: str) -> int:
            return 10

        async def get_recent_messages(
            self, *, chat_id: int, limit: int
        ) -> list[dict[str, Any]]:
            return [
                {
                    "id": 11,
                    "sender_username": "planfix_bot",
                    "reply_to_msg_id": 10,
                    "text": "ok",
                }
            ]

        async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
            return None

    plugin = PlanfixPlugin(
        PlanfixPluginConfig(
            enabled=True,
            cleanup_messages=True,
            task_reply_wait_seconds=0,
            cleanup_delay_seconds=0.0,
        ),
        sleep=_fake_sleep,
    )
    assert (
        await plugin.after_group_create(
            backend=_Backend(),
            chat_id=-1001,
            external_ref=1,
            members_added=["@planfix_bot"],
            skipped=[],
        )
        is True
    )
    assert sleeps == []


async def test_demote_and_restrict_enforce_protected_user_set_and_bulk_add_raises_invite_only_error(
    minimal_config_yaml: str,
    tmp_path: Path,
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.invite_only = True
    cfg.telegram.reserve_admins = ["@reserve_admin"]

    class _ModerationBackend:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def demote_admin(self, *, chat_id: int, user: str, rank: str = "") -> None:
            self.calls.append(f"demote:{user}")

        async def restrict_member(self, *, chat_id: int, user: str, **kwargs: Any) -> None:
            self.calls.append(f"restrict:{user}")

        async def add_member(self, *, chat_id: int, user: str) -> None:
            return None

    backend = _ModerationBackend()
    protected = {"@reserve_admin", "@planfix_bot"}

    # Dry-run includes warning for protected account
    dry_demote = await demote_member(
        backend=backend,
        chat_id=-1001,
        user="@Reserve_Admin",
        dry_run=True,
        protected_users=protected,
    )
    assert dry_demote.action == "would_demote"
    assert dry_demote.details.get("warnings")

    dry_restrict = await restrict_member(
        backend=backend,
        chat_id=-1001,
        user="@planfix_bot",
        dry_run=True,
        protected_users=protected,
    )
    assert dry_restrict.action == "would_restrict"
    assert dry_restrict.details.get("warnings")

    # Live call without force raises ProtectedAccountError (a ValueError subclass)
    with pytest.raises(ProtectedAccountError, match="force=True"):
        await demote_member(
            backend=backend,
            chat_id=-1001,
            user="@reserve_admin",
            protected_users=protected,
        )
    with pytest.raises(ProtectedAccountError, match="force=True"):
        await restrict_member(
            backend=backend,
            chat_id=-1001,
            user="@planfix_bot",
            protected_users=protected,
        )
    assert backend.calls == []

    # force=True proceeds cleanly
    await demote_member(
        backend=backend,
        chat_id=-1001,
        user="@reserve_admin",
        protected_users=protected,
        force=True,
    )
    await restrict_member(
        backend=backend,
        chat_id=-1001,
        user="@planfix_bot",
        protected_users=protected,
        force=True,
    )
    assert backend.calls == ["demote:@reserve_admin", "restrict:@planfix_bot"]

    # bulk_add_members raises InviteOnlyViolationError when invite_only=True
    store = OperationStore(tmp_path / "members.db")
    queue = _make_queue(store)
    with pytest.raises(InviteOnlyViolationError, match="invite_only"):
        await bulk_add_members(
            backend=backend,
            store=store,
            queue=queue,
            config=cfg.telegram,
            request=BulkMemberAddRequest(
                telegram_chat_id=-1001,
                items=(BulkMemberItem(user="@client_user"),),
            ),
        )

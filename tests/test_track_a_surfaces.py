"""Offline surface tests for Track A (HTTP routes, CLI commands, MCP tools, and regressions)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from telegram_assistant.chats import ChatManageBackend, ChatTtlBackend
from telegram_assistant.cli import main as cli_main
from telegram_assistant.config import load_config, load_config_from_text
from telegram_assistant.contacts import (
    ContactAddResult,
    ContactDeleteResult,
    ContactInfo,
    ContactsBackend,
)
from telegram_assistant.folders import ChatUnread, FolderChat, FolderPeers, FolderSnapshot
from telegram_assistant.http_api import create_app
from telegram_assistant.invites import (
    HandleJoinRequestResult,
    InviteBackend,
    InviteLinkInfo,
    InviteLinkRevokeResult,
    InvitePreview,
    JoinByInviteResult,
    JoinRequestInfo,
)
from telegram_assistant.members import Participant
from telegram_assistant.persistence import OperationStore, idempotency
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    BudgetExceededError,
    PeerFloodAccountError,
)
from telegram_assistant.topics import TopicSummary

AUTH_HEADERS = {"Authorization": "Bearer secret_token"}


def _write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yml"
    path.write_text(body, encoding="utf-8")
    return path


def _last_json_line(stdout: str) -> dict[str, Any]:
    return json.loads(stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Offline fake backends
# ---------------------------------------------------------------------------


class FakeFolderBackend:
    def __init__(
        self,
        *,
        folders: list[FolderSnapshot] | None = None,
        folder_peers: list[FolderPeers] | None = None,
        unread_chats: list[ChatUnread] | None = None,
    ) -> None:
        self._folders = folders if folders is not None else [
            FolderSnapshot(
                folder_id=2,
                folder_name="Planfix clients",
                chats=[
                    FolderChat(chat_id=1001, title="Allowed Client"),
                    FolderChat(chat_id=-1002, title="Another Client"),
                ],
            )
        ]
        self._folder_peers = folder_peers if folder_peers is not None else [
            FolderPeers(folder_id=2, folder_name="Planfix clients", peers=[1001, -1002])
        ]
        self._unread_chats = unread_chats if unread_chats is not None else [
            ChatUnread(chat_id=1001, title="Allowed Client", unread_count=3, unread_mark=False, archived=False),
            ChatUnread(chat_id=-1002, title="Another Client", unread_count=0, unread_mark=False, archived=False),
        ]
        self.added_to_folder: list[tuple[int, int]] = []

    async def list_folders(self) -> list[FolderSnapshot]:
        return list(self._folders)

    async def resolve_chat(self, chat_ref: str | int) -> FolderChat:
        return FolderChat(chat_id=int(chat_ref) if str(chat_ref).lstrip("-").isdigit() else 1001, title="Allowed Client")

    async def add_chat_to_folder(self, folder_id: int, chat_id: int) -> None:
        self.added_to_folder.append((folder_id, chat_id))

    async def remove_chat_from_folder(self, folder_id: int, chat_id: int) -> None:
        return None

    async def list_folder_peers(self) -> list[FolderPeers]:
        return list(self._folder_peers)

    async def peer_dialogs(self, peers: list[Any]) -> list[ChatUnread]:
        return list(self._unread_chats)


class FakeInviteBackend(InviteBackend):
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    async def create_invite_link(
        self,
        *,
        chat_id: int,
        title: str | None = None,
        expire_date: datetime | None = None,
        usage_limit: int | None = None,
        request_needed: bool = False,
        revoke_permanent: bool = False,
    ) -> InviteLinkInfo:
        if self.error is not None:
            raise self.error
        self.calls.append(
            (
                "create_invite_link",
                {
                    "chat_id": chat_id,
                    "title": title,
                    "expire_date": expire_date,
                    "usage_limit": usage_limit,
                    "request_needed": request_needed,
                    "revoke_permanent": revoke_permanent,
                },
            )
        )
        return InviteLinkInfo(
            link="https://t.me/+NewInvite123",
            title=title,
            usage_limit=usage_limit,
            request_needed=request_needed,
            expire_date=expire_date,
        )

    async def list_invite_links(
        self,
        *,
        chat_id: int,
        revoked: bool = False,
        limit: int = 50,
    ) -> list[InviteLinkInfo]:
        self.calls.append(
            ("list_invite_links", {"chat_id": chat_id, "revoked": revoked, "limit": limit})
        )
        return [
            InviteLinkInfo(
                link="https://t.me/+Listed123",
                title="Listed",
                revoked=revoked,
                usage=1,
            )
        ]

    async def edit_invite_link(
        self,
        *,
        chat_id: int,
        link: str,
        title: str | None = None,
        expire_date: datetime | None = None,
        usage_limit: int | None = None,
        request_needed: bool | None = None,
    ) -> InviteLinkInfo:
        self.calls.append(
            (
                "edit_invite_link",
                {
                    "chat_id": chat_id,
                    "link": link,
                    "title": title,
                    "expire_date": expire_date,
                    "usage_limit": usage_limit,
                    "request_needed": request_needed,
                },
            )
        )
        return InviteLinkInfo(
            link=link,
            title=title,
            usage_limit=usage_limit,
            request_needed=bool(request_needed),
        )

    async def revoke_invite_link(
        self,
        *,
        chat_id: int,
        link: str,
        delete: bool = False,
    ) -> InviteLinkRevokeResult:
        self.calls.append(
            ("revoke_invite_link", {"chat_id": chat_id, "link": link, "delete": delete})
        )
        return InviteLinkRevokeResult(chat_id=chat_id, link=link, revoked=True, deleted=delete)

    async def check_invite_link(self, *, invite_hash: str) -> InvitePreview:
        self.calls.append(("check_invite_link", {"invite_hash": invite_hash}))
        return InvitePreview(invite_hash=invite_hash, title="Preview Chat", chat_id=1001)

    async def join_by_invite_link(self, *, invite_hash: str) -> JoinByInviteResult:
        self.calls.append(("join_by_invite_link", {"invite_hash": invite_hash}))
        return JoinByInviteResult(status="joined", chat_id=1001, title="Joined Chat")

    async def list_join_requests(
        self,
        *,
        chat_id: int,
        link: str | None = None,
        limit: int = 50,
    ) -> list[JoinRequestInfo]:
        self.calls.append(
            ("list_join_requests", {"chat_id": chat_id, "link": link, "limit": limit})
        )
        return [
            JoinRequestInfo(
                user_id=777,
                username="applicant",
                first_name="Alice",
                date=datetime(2026, 12, 1, tzinfo=UTC),
            )
        ]

    async def handle_join_request(
        self,
        *,
        chat_id: int,
        user_ref: str | int,
        approved: bool,
    ) -> HandleJoinRequestResult:
        self.calls.append(
            (
                "handle_join_request",
                {"chat_id": chat_id, "user_ref": user_ref, "approved": approved},
            )
        )
        return HandleJoinRequestResult(
            chat_id=chat_id,
            user_ref=user_ref,
            approved=approved,
            status="approved" if approved else "declined",
        )


class FakeContactsBackend(ContactsBackend):
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_contacts(self) -> list[ContactInfo]:
        self.calls.append(("list_contacts", {}))
        return [
            ContactInfo(user_id=101, username="alice", first_name="Alice", mutual=True)
        ]

    async def add_contact(
        self,
        *,
        user_ref: str | int,
        first_name: str | None = None,
        last_name: str = "",
        add_phone_privacy_exception: bool = False,
    ) -> ContactAddResult:
        self.calls.append(
            (
                "add_contact",
                {
                    "user_ref": user_ref,
                    "first_name": first_name,
                    "last_name": last_name,
                    "add_phone_privacy_exception": add_phone_privacy_exception,
                },
            )
        )
        return ContactAddResult(
            user_id=202,
            username=str(user_ref).lstrip("@") if isinstance(user_ref, str) else None,
            first_name=first_name or "User",
            last_name=last_name,
            added=True,
        )

    async def delete_contacts(self, *, user_refs: Any) -> ContactDeleteResult:
        refs = list(user_refs)
        self.calls.append(("delete_contacts", {"user_refs": refs}))
        return ContactDeleteResult(
            deleted_user_ids=[202 for _ in refs],
            requested_count=len(refs),
            deleted_count=len(refs),
        )


class FakeGroupBackend:
    def __init__(
        self,
        *,
        forum_tabs: bool = False,
        participants: dict[tuple[int, str], Participant] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.forum_tabs = forum_tabs
        self.participants = participants or {}
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def create_supergroup(
        self, *, title: str, about: str | None, enable_topics: bool
    ) -> int:
        if self.error is not None:
            raise self.error
        self.calls.append(
            ("create_supergroup", {"title": title, "about": about, "enable_topics": enable_topics})
        )
        return -100555

    async def add_member(self, *, chat_id: int, user: str) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("add_member", {"chat_id": chat_id, "user": user}))

    async def import_contact(
        self, *, phone: str, first_name: str, last_name: str = ""
    ) -> int | None:
        self.calls.append(("import_contact", {"phone": phone, "first_name": first_name}))
        return 999

    async def promote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        add_admins: bool = False,
        rank: str = "admin",
    ) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(
            (
                "promote_admin",
                {"chat_id": chat_id, "user": user, "add_admins": add_admins, "rank": rank},
            )
        )

    async def create_invite_link(self, *, chat_id: int) -> str:
        self.calls.append(("create_invite_link", {"chat_id": chat_id}))
        return "https://t.me/+GroupInvite"

    async def send_message(self, *, chat_id: int, text: str) -> int:
        self.calls.append(("send_message", {"chat_id": chat_id, "text": text}))
        return 1

    async def set_topics_layout(self, *, chat_id: int, tabs: bool) -> None:
        self.calls.append(("set_topics_layout", {"chat_id": chat_id, "tabs": tabs}))
        self.forum_tabs = tabs

    async def get_topics_layout(self, *, chat_id: int) -> bool:
        self.calls.append(("get_topics_layout", {"chat_id": chat_id}))
        return self.forum_tabs

    async def set_title(self, *, chat_id: int, title: str) -> None:
        self.calls.append(("set_title", {"chat_id": chat_id, "title": title}))

    async def chat_exists(self, *, chat_id: int) -> bool:
        return True

    async def set_default_permissions(
        self, *, chat_id: int, allow_create_topics: bool, allow_pin_messages: bool
    ) -> None:
        self.calls.append(("set_default_permissions", {"chat_id": chat_id}))

    async def get_recent_messages(self, *, chat_id: int, limit: int) -> list[dict[str, Any]]:
        return []

    async def delete_messages(self, *, chat_id: int, message_ids: Any) -> None:
        return None

    async def get_participant(self, *, chat_id: int, user: str) -> Participant | None:
        return self.participants.get((chat_id, user))


class FakeMemberBackend:
    def __init__(self, *, error: Exception | None = None, privacy_users: set[str] | None = None) -> None:
        self.error = error
        self.privacy_users = privacy_users or set()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def add_member(self, *, chat_id: int, user: str) -> None:
        if self.error is not None:
            raise self.error
        if user in self.privacy_users:
            from telegram_assistant.members import MemberPrivacyError

            raise MemberPrivacyError(f"privacy blocks {user}")
        self.calls.append(("add_member", {"chat_id": chat_id, "user": user}))

    async def promote_admin(
        self,
        *,
        chat_id: int,
        user: str,
        add_admins: bool = False,
        rank: str = "admin",
    ) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(
            (
                "promote_admin",
                {"chat_id": chat_id, "user": user, "add_admins": add_admins, "rank": rank},
            )
        )

    async def demote_admin(self, *, chat_id: int, user: str, rank: str = "") -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("demote_admin", {"chat_id": chat_id, "user": user, "rank": rank}))

    async def restrict_member(self, **kwargs: Any) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("restrict_member", kwargs))

    async def unban_member(self, *, chat_id: int, user: str) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("unban_member", {"chat_id": chat_id, "user": user}))

    async def remove_member(self, *, chat_id: int, user: str, mode: str) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("remove_member", {"chat_id": chat_id, "user": user, "mode": mode}))


class FakeTopicBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.topics = [
            TopicSummary(topic_id=10, title="General", pinned=False),
            TopicSummary(topic_id=11, title="Billing Support", pinned=True),
        ]

    async def list_topics(
        self, *, chat_id: int, query: str | None = None, limit: int | None = None
    ) -> list[TopicSummary]:
        self.calls.append(("list_topics", {"chat_id": chat_id, "query": query, "limit": limit}))
        items = list(self.topics)
        if query:
            items = [t for t in items if query.lower() in t.title.lower()]
        return items[:limit] if limit is not None else items

    async def pin_topic(self, *, chat_id: int, topic_id: int, pinned: bool) -> None:
        self.calls.append(("pin_topic", {"chat_id": chat_id, "topic_id": topic_id, "pinned": pinned}))

    async def delete_topic(self, *, chat_id: int, topic_id: int) -> None:
        self.calls.append(("delete_topic", {"chat_id": chat_id, "topic_id": topic_id}))


class FakeChatManageBackend(ChatManageBackend):
    def __init__(self, *, current_about: str = "Old about") -> None:
        self.current_about = current_about
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get_chat_about(self, *, chat_id: int) -> str | None:
        return self.current_about

    async def edit_chat_about(self, *, chat_id: int, about: str) -> None:
        self.calls.append(("edit_chat_about", {"chat_id": chat_id, "about": about}))
        self.current_about = about

    async def leave_chat(self, *, chat_id: int) -> None:
        self.calls.append(("leave_chat", {"chat_id": chat_id}))

    async def set_slowmode(self, *, chat_id: int, seconds: int) -> None:
        self.calls.append(("set_slowmode", {"chat_id": chat_id, "seconds": seconds}))

    async def set_noforwards(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_noforwards", {"chat_id": chat_id, "enabled": enabled}))

    async def set_hidden_prehistory(self, *, chat_id: int, enabled: bool) -> None:
        self.calls.append(("set_hidden_prehistory", {"chat_id": chat_id, "enabled": enabled}))


class FakeChatTtlBackend(ChatTtlBackend):
    def __init__(self, *, current_ttl: int | None = 0) -> None:
        self.current_ttl = current_ttl
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get_ttl(self, *, chat_id: int) -> int | None:
        self.calls.append(("get_ttl", {"chat_id": chat_id}))
        return self.current_ttl

    async def set_ttl(self, *, chat_id: int, period: int) -> None:
        self.calls.append(("set_ttl", {"chat_id": chat_id, "period": period}))
        self.current_ttl = period


class FakeEntityResolver:
    async def resolve(self, ref: str | int) -> Any:
        target_id = int(ref) if isinstance(ref, int) or str(ref).lstrip("-").isdigit() else 1001

        class _Resolved:
            chat_id = target_id
            title = "Resolved"

        return _Resolved()


# ---------------------------------------------------------------------------
# HTTP tests: invites, contacts, groups, members, topics, chats, folders
# ---------------------------------------------------------------------------


def _build_http_client(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    access_rules: list[dict[str, Any]] | None = None,
    invite_backend: FakeInviteBackend | None = None,
    contacts_backend: FakeContactsBackend | None = None,
    group_backend: FakeGroupBackend | None = None,
    member_backend: FakeMemberBackend | None = None,
    topic_backend: FakeTopicBackend | None = None,
    chat_manage_backend: FakeChatManageBackend | None = None,
    chat_ttl_backend: FakeChatTtlBackend | None = None,
    folder_backend: FakeFolderBackend | None = None,
    store: OperationStore | None = None,
) -> tuple[TestClient, Any]:
    raw = yaml.safe_load(minimal_config_yaml)
    if access_rules is not None:
        raw["telegram"]["access"] = {"rules": access_rules}
    config = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "state.db"
    op_store = store or OperationStore(db_path)
    fb = folder_backend or FakeFolderBackend()
    app = create_app(
        config,
        database_path=db_path,
        operation_store=op_store,
        folder_backend_factory=lambda _req: fb,
        group_backend_factory=(lambda _req: group_backend) if group_backend is not None else None,
        member_backend_factory=(lambda _req: member_backend) if member_backend is not None else None,
        topic_backend_factory=(lambda _req: topic_backend) if topic_backend is not None else None,
        invite_backend_factory=(lambda _req: invite_backend) if invite_backend is not None else None,
        contacts_backend_factory=(lambda _req: contacts_backend) if contacts_backend is not None else None,
        chat_manage_backend_factory=(lambda _req: chat_manage_backend) if chat_manage_backend is not None else None,
        chat_ttl_backend_factory=(lambda _req: chat_ttl_backend) if chat_ttl_backend is not None else None,
        resolver_factory=lambda _req: FakeEntityResolver(),
    )
    return TestClient(app), app


def test_http_invites_routes_and_dry_run(minimal_config_yaml: str, tmp_path: Path) -> None:
    inv = FakeInviteBackend()
    client, app = _build_http_client(
        minimal_config_yaml,
        tmp_path,
        access_rules=[
            {"chat": 1001, "permissions": ["read", "write"]},
            {"chat": 555001, "permissions": ["read", "write"]},
        ],
        invite_backend=inv,
    )
    app.state.config = app.state.config.model_copy(
        update={
            "telegram": app.state.config.telegram.model_copy(update={"user_id": 555001})
        }
    )

    r_create_dry = client.post(
        "/telegram/invites/create",
        json={"chat_id": 1001, "title": "Team", "dry_run": True},
        headers=AUTH_HEADERS,
    )
    assert r_create_dry.status_code == 200, r_create_dry.text
    assert r_create_dry.json()["dry_run"] is True
    assert inv.calls == []

    r_create = client.post(
        "/telegram/invites/create",
        json={"chat_id": 1001, "title": "Team", "expire_seconds": 3600, "usage_limit": 5, "request_needed": True},
        headers=AUTH_HEADERS,
    )
    assert r_create.status_code == 200, r_create.text
    assert r_create.json()["link"] == "https://t.me/+NewInvite123"

    r_list = client.get("/telegram/invites/list?chat_id=1001&revoked=true", headers=AUTH_HEADERS)
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 1
    assert r_list.json()["revoked"] is True

    # Missing chat ref -> 400
    assert client.get("/telegram/invites/list", headers=AUTH_HEADERS).status_code == 400

    r_edit = client.post(
        "/telegram/invites/edit",
        json={"chat_id": 1001, "link": "https://t.me/+NewInvite123", "title": "Renamed"},
        headers=AUTH_HEADERS,
    )
    assert r_edit.status_code == 200
    assert r_edit.json()["title"] == "Renamed"

    r_revoke = client.post(
        "/telegram/invites/revoke",
        json={"chat_id": 1001, "link": "https://t.me/+NewInvite123", "delete": True},
        headers=AUTH_HEADERS,
    )
    assert r_revoke.status_code == 200
    assert r_revoke.json()["deleted"] is True

    r_check = client.post(
        "/telegram/invites/check",
        json={"link_or_hash": "https://t.me/+AbCdEf123"},
        headers=AUTH_HEADERS,
    )
    assert r_check.status_code == 200
    assert r_check.json()["invite_hash"] == "AbCdEf123"

    # /invites/join disabled by default (403); enabled when allow_remote_invite_join=True
    r_join_disabled = client.post(
        "/telegram/invites/join",
        json={"link_or_hash": "https://t.me/+AbCdEf123"},
        headers=AUTH_HEADERS,
    )
    assert r_join_disabled.status_code == 403

    class _AttrProxy:
        def __init__(self, wrapped: Any, **overrides: Any) -> None:
            self._wrapped = wrapped
            self._overrides = overrides

        def __getattr__(self, name: str) -> Any:
            if name in self._overrides:
                return self._overrides[name]
            return getattr(self._wrapped, name)

    orig_cfg = app.state.config
    app.state.config = _AttrProxy(
        orig_cfg,
        telegram=_AttrProxy(orig_cfg.telegram, allow_remote_invite_join=True),
    )
    try:
        r_join = client.post(
            "/telegram/invites/join",
            json={"link_or_hash": "https://t.me/+AbCdEf123"},
            headers=AUTH_HEADERS,
        )
        assert r_join.status_code == 200
        assert r_join.json()["status"] == "joined"
    finally:
        app.state.config = orig_cfg

    r_reqs = client.get("/telegram/invites/join-requests?chat_id=1001", headers=AUTH_HEADERS)
    assert r_reqs.status_code == 200
    assert r_reqs.json()["count"] == 1

    r_handle = client.post(
        "/telegram/invites/join-requests/handle",
        json={"chat_id": 1001, "user_ref": "@applicant", "approved": True},
        headers=AUTH_HEADERS,
    )
    assert r_handle.status_code == 200
    assert r_handle.json()["status"] == "approved"

    # Access denied on ungranted chat -> 403
    r_denied = client.get("/telegram/invites/list?chat_id=-9999", headers=AUTH_HEADERS)
    assert r_denied.status_code == 403


def test_http_contacts_routes(minimal_config_yaml: str, tmp_path: Path) -> None:
    contacts = FakeContactsBackend()
    client, _ = _build_http_client(minimal_config_yaml, tmp_path, contacts_backend=contacts)

    r_list = client.get("/telegram/contacts", headers=AUTH_HEADERS)
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 1
    assert "phone" not in r_list.json()["contacts"][0]

    # Phone number rejected with 400
    r_phone = client.post(
        "/telegram/contacts/add",
        json={"user_ref": "+79991112233"},
        headers=AUTH_HEADERS,
    )
    assert r_phone.status_code == 400

    r_add_dry = client.post(
        "/telegram/contacts/add",
        json={"user_ref": "@bob_user", "first_name": "Bob", "dry_run": True},
        headers=AUTH_HEADERS,
    )
    assert r_add_dry.status_code == 200
    assert r_add_dry.json()["dry_run"] is True

    r_add = client.post(
        "/telegram/contacts/add",
        json={"user_ref": "@bob_user", "first_name": "Bob"},
        headers=AUTH_HEADERS,
    )
    assert r_add.status_code == 200
    assert r_add.json()["added"] is True

    r_del = client.post(
        "/telegram/contacts/delete",
        json={"user_refs": ["@bob_user"]},
        headers=AUTH_HEADERS,
    )
    assert r_del.status_code == 200
    assert r_del.json()["deleted_count"] == 1


def test_http_groups_invite_only_safety_budget_backfill_and_layout_auth(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    gb = FakeGroupBackend(
        participants={(1001, "@reserve_account"): Participant(user_id=10, username="reserve_account", first_name="Reserve", last_name=None, is_bot=False, role="member")}
    )
    client, app = _build_http_client(
        minimal_config_yaml,
        tmp_path,
        access_rules=[{"chat": 1003, "permission": "read"}, {"folder": "Planfix clients", "permission": "write"}],
        group_backend=gb,
    )

    # invite_only=True rejects human invitees with 422 before creating group
    r_viol = client.post(
        "/telegram/groups",
        json={"title": "Client Chat", "members": ["@client_human"], "invite_only": True},
        headers=AUTH_HEADERS,
    )
    assert r_viol.status_code == 422, r_viol.text
    assert r_viol.json()["detail"]["error"] == "invite_only_violation"
    assert gb.calls == []

    # invite_only=True with only reserves succeeds and creates invite link
    r_ok = client.post(
        "/telegram/groups",
        json={"title": "Client Chat", "invite_only": True, "external_ref": "ext-1"},
        headers=AUTH_HEADERS,
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["invite_link"] == "https://t.me/+GroupInvite"

    # Authorizer enforcement on GET/POST /groups/layout
    assert client.get("/telegram/groups/layout?chat_id=-9999", headers=AUTH_HEADERS).status_code == 403
    assert client.get("/telegram/groups/layout?chat_id=1003", headers=AUTH_HEADERS).status_code == 200
    # 1003 only has READ, so POST layout must fail 403
    assert (
        client.post(
            "/telegram/groups/layout",
            json={"chat_id": 1003, "layout": "tabs"},
            headers=AUTH_HEADERS,
        ).status_code
        == 403
    )

    # backfill-admins: needs WRITE on 1001; give write rule via new client and test dry_run + live
    gb2 = FakeGroupBackend(
        participants={(1001, "@reserve_account"): Participant(user_id=10, username="reserve_account", first_name="Reserve", last_name=None, is_bot=False, role="member")}
    )
    client2, _ = _build_http_client(
        minimal_config_yaml,
        tmp_path / "bf",
        access_rules=[{"chat": 1001, "permissions": ["read", "write"]}],
        group_backend=gb2,
    )
    r_bf_dry = client2.post(
        "/telegram/groups/backfill-admins",
        json={"chat_ids": [1001], "dry_run": True},
        headers=AUTH_HEADERS,
    )
    assert r_bf_dry.status_code == 200, r_bf_dry.text
    assert r_bf_dry.json()["would_change"] == 1

    r_bf = client2.post(
        "/telegram/groups/backfill-admins",
        json={"chat_ids": [1001], "rank": "reserve"},
        headers=AUTH_HEADERS,
    )
    assert r_bf.status_code == 200, r_bf.text
    assert r_bf.json()["promoted"] == 1
    assert ("promote_admin", {"chat_id": 1001, "user": "@reserve_account", "add_admins": True, "rank": "reserve"}) in gb2.calls

    # Safety/budget error mappings (429 / 503)
    for err, expected_status in (
        (BudgetExceededError(scope="group_create", window="daily", limit=3, retry_after_seconds=120.0), 429),
        (PeerFloodAccountError("peer flood", account_id="default", quarantine_seconds=3600), 429),
        (AccountFrozenError("frozen", account_id="default"), 503),
        (AccountBannedError("banned", account_id="default"), 503),
    ):
        err_gb = FakeGroupBackend(error=err)
        err_client, _ = _build_http_client(
            minimal_config_yaml,
            tmp_path / f"err_{expected_status}_{err.__class__.__name__}",
            group_backend=err_gb,
        )
        resp = err_client.post(
            "/telegram/groups",
            json={"title": "Err Chat", "skip_reserve": True},
            headers=AUTH_HEADERS,
        )
        assert resp.status_code == expected_status, resp.text
        if expected_status == 429:
            assert "Retry-After" in resp.headers


def test_http_members_bulk_add_and_moderation_routes(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    mb = FakeMemberBackend(privacy_users={"@private_user"})
    client, _ = _build_http_client(
        minimal_config_yaml,
        tmp_path,
        access_rules=[{"chat": 1001, "permissions": ["read", "write"]}],
        member_backend=mb,
    )

    r_bulk = client.post(
        "/telegram/groups/1001/members/bulk-add",
        json={
            "items": [
                {"user": "@admin_user", "role": "admin", "add_admins": True, "rank": "lead"},
                {"user": "@private_user", "role": "member"},
            ],
            "invite_only": False,
            "invite_link": "https://t.me/+Fallback",
            "invite_link_fallback": True,
        },
        headers=AUTH_HEADERS,
    )
    assert r_bulk.status_code == 200, r_bulk.text
    body = r_bulk.json()
    assert body["added"] == 1
    assert body["privacy"] == 1
    assert body["items"][1]["invite_link"] == "https://t.me/+Fallback"
    assert (
        "promote_admin",
        {"chat_id": 1001, "user": "@admin_user", "add_admins": True, "rank": "lead"},
    ) in mb.calls

    # Demote / Restrict / Unban (+ dry_run)
    assert (
        client.post(
            "/telegram/members/demote",
            json={"chat_id": 1001, "user": "@admin_user", "dry_run": True},
            headers=AUTH_HEADERS,
        ).json()["action"]
        == "would_demote"
    )
    r_demote = client.post(
        "/telegram/members/demote",
        json={"chat_id": 1001, "user": "@admin_user", "rank": "former"},
        headers=AUTH_HEADERS,
    )
    assert r_demote.status_code == 200
    assert r_demote.json()["action"] == "demoted"

    r_restrict = client.post(
        "/telegram/members/restrict",
        json={"chat_id": 1001, "user": "@noisy", "until_date": 1800000000, "restrict_send_messages": True},
        headers=AUTH_HEADERS,
    )
    assert r_restrict.status_code == 200
    assert r_restrict.json()["action"] == "restricted"

    r_unban = client.post(
        "/telegram/members/unban",
        json={"chat_id": 1001, "user": "@noisy"},
        headers=AUTH_HEADERS,
    )
    assert r_unban.status_code == 200
    assert r_unban.json()["action"] == "unbanned"

    # Safety error mapping on member moderation
    mb_flood = FakeMemberBackend(error=PeerFloodAccountError("flood", account_id="default"))
    c_flood, _ = _build_http_client(
        minimal_config_yaml, tmp_path / "mflood", member_backend=mb_flood
    )
    r_flood = c_flood.post(
        "/telegram/members/demote",
        json={"chat_id": 1001, "user": "@admin_user"},
        headers=AUTH_HEADERS,
    )
    assert r_flood.status_code == 429
    assert r_flood.json()["detail"]["error"] == "account_peer_flood"


def test_http_topics_chats_and_folders_unread_routes(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    tb = FakeTopicBackend()
    cm = FakeChatManageBackend(current_about="Old")
    ct = FakeChatTtlBackend(current_ttl=0)
    fb = FakeFolderBackend()
    client, _ = _build_http_client(
        minimal_config_yaml,
        tmp_path,
        access_rules=[
            {"chat": 1001, "permissions": ["read", "write", "delete"]},
            {"folder": "Planfix clients", "permission": "read"},
        ],
        topic_backend=tb,
        chat_manage_backend=cm,
        chat_ttl_backend=ct,
        folder_backend=fb,
    )

    # Topics list / pin / delete
    r_tlist = client.get("/telegram/topics/list?chat_id=1001&query=Billing", headers=AUTH_HEADERS)
    assert r_tlist.status_code == 200
    assert r_tlist.json()["count"] == 1
    assert r_tlist.json()["topics"][0]["topic_id"] == 11

    r_tpin = client.post(
        "/telegram/topics/pin",
        json={"chat_id": 1001, "topic_id": 10, "pinned": True},
        headers=AUTH_HEADERS,
    )
    assert r_tpin.status_code == 200
    assert r_tpin.json()["status"] == "pinned"

    assert (
        client.delete("/telegram/topics/0?chat_id=1001", headers=AUTH_HEADERS).status_code == 400
    )
    r_tdel_query = client.delete(
        "/telegram/topics/10?chat_id=1001&dry_run=true", headers=AUTH_HEADERS
    )
    assert r_tdel_query.status_code == 200
    assert r_tdel_query.json()["dry_run"] is True

    assert (
        client.request(
            "DELETE",
            "/telegram/topics/10",
            json={"chat_id": 1001},
            headers=AUTH_HEADERS,
        ).status_code
        == 400
    )
    r_tdel_body = client.request(
        "DELETE",
        "/telegram/topics/10",
        json={"chat_id": 1001, "force": True},
        headers=AUTH_HEADERS,
    )
    assert r_tdel_body.status_code == 200
    assert r_tdel_body.json()["deleted"] is True

    # Chats about / leave / settings / ttl
    r_about = client.post(
        "/telegram/chats/about",
        json={"chat_id": 1001, "about": "New description"},
        headers=AUTH_HEADERS,
    )
    assert r_about.status_code == 200
    assert r_about.json()["changed"] is True

    r_settings = client.post(
        "/telegram/chats/settings",
        json={"chat_id": 1001, "slowmode_seconds": 30, "noforwards": True, "hidden_prehistory": True},
        headers=AUTH_HEADERS,
    )
    assert r_settings.status_code == 200
    assert set(r_settings.json()["applied"]) == {"slowmode_seconds", "noforwards", "hidden_prehistory"}

    r_ttl = client.post(
        "/telegram/chats/ttl",
        json={"chat_id": 1001, "ttl": "7d"},
        headers=AUTH_HEADERS,
    )
    assert r_ttl.status_code == 200
    assert r_ttl.json()["ttl_period"] == 7 * 86400

    r_leave = client.post(
        "/telegram/chats/leave",
        json={"chat_id": 1001},
        headers=AUTH_HEADERS,
    )
    assert r_leave.status_code == 200
    assert r_leave.json()["left"] is True

    # Folders unread + Authorizer check
    r_unread = client.get("/telegram/folders/Planfix%20clients/unread", headers=AUTH_HEADERS)
    assert r_unread.status_code == 200
    assert r_unread.json()["unread_chats"] == 1

    r_unread_denied = client.get("/telegram/folders/Private/unread", headers=AUTH_HEADERS)
    assert r_unread_denied.status_code == 403


# ---------------------------------------------------------------------------
# CLI tests: Track A commands + dry-run + --role single-connect + auto_post_login
# ---------------------------------------------------------------------------


def _patch_cli_manager_factory(monkeypatch: pytest.MonkeyPatch, config: Any, store: OperationStore | None = None):
    class _Mgr:
        _client = None

        async def disconnect(self) -> None:
            return None

    return config, _Mgr(), store


def test_cli_track_a_groups_invites_contacts_topics_chats_members(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_config(tmp_path, minimal_config_yaml)
    config = load_config(cfg_path)
    store = OperationStore(tmp_path / "cli.db")

    gb = FakeGroupBackend(
        participants={(1001, "@reserve_account"): Participant(user_id=10, username="reserve_account", first_name="Reserve", last_name=None, is_bot=False, role="member")}
    )
    fb = FakeFolderBackend()
    inv = FakeInviteBackend()
    contacts = FakeContactsBackend()
    tb = FakeTopicBackend()
    cm = FakeChatManageBackend(current_about="Old")
    mb = FakeMemberBackend()
    resolver = FakeEntityResolver()

    class _Mgr:
        _client = None

        async def disconnect(self) -> None:
            return None

    async def _open_group():
        return gb, fb

    async def _open_topic():
        return tb, fb

    async def _open_member():
        return mb, fb

    async def _open_chat():
        return cm, fb, resolver

    async def _open_invite():
        return inv, fb, resolver

    async def _open_contacts():
        return contacts

    monkeypatch.setattr(cli_main, "_build_group_backends", lambda _p: (config, _Mgr(), store, _open_group))
    monkeypatch.setattr(cli_main, "_build_topic_backends", lambda _p: (config, _Mgr(), store, _open_topic))
    monkeypatch.setattr(cli_main, "_build_member_backends", lambda _p: (config, _Mgr(), store, _open_member))
    monkeypatch.setattr(cli_main, "_build_chat_manage_backends", lambda _p: (config, _Mgr(), _open_chat))
    monkeypatch.setattr(cli_main, "_build_invite_backends", lambda _p: (config, _Mgr(), _open_invite))
    monkeypatch.setattr(cli_main, "_build_contacts_backend", lambda _p: (config, _Mgr(), _open_contacts))

    runner = CliRunner()

    # groups create --invite-only rejects --member on dry-run & live
    r_inv_fail = runner.invoke(
        cli_main.app,
        ["groups", "create", "--title", "C", "--member", "@client", "--invite-only", "--dry-run", "-c", str(cfg_path)],
    )
    assert r_inv_fail.exit_code != 0

    r_inv_ok = runner.invoke(
        cli_main.app,
        ["groups", "create", "--title", "C", "--invite-only", "--dry-run", "-c", str(cfg_path)],
    )
    assert r_inv_ok.exit_code == 0, r_inv_ok.output

    # groups backfill-admins (--dry-run and live)
    r_bf_dry = runner.invoke(
        cli_main.app,
        ["groups", "backfill-admins", "--chat-id", "1001", "--dry-run", "-c", str(cfg_path)],
    )
    assert r_bf_dry.exit_code == 0, r_bf_dry.output
    assert _last_json_line(r_bf_dry.stdout)["would_change"] == 1

    r_bf = runner.invoke(
        cli_main.app,
        ["groups", "backfill-admins", "--chat-id", "1001", "-c", str(cfg_path)],
    )
    assert r_bf.exit_code == 0, r_bf.output
    assert _last_json_line(r_bf.stdout)["promoted"] == 1

    # invites commands (+ dry-run)
    for args, check in [
        (["invites", "create", "--chat-id", "1001", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["invites", "create", "--chat-id", "1001", "--title", "L", "-c", str(cfg_path)], lambda p: p["link"] == "https://t.me/+NewInvite123"),
        (["invites", "list", "--chat-id", "1001", "-c", str(cfg_path)], lambda p: p["count"] == 1),
        (["invites", "edit", "--chat-id", "1001", "--link", "https://t.me/+NewInvite123", "--title", "E", "-c", str(cfg_path)], lambda p: p["title"] == "E"),
        (["invites", "revoke", "--chat-id", "1001", "--link", "https://t.me/+NewInvite123", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["invites", "check", "--link", "https://t.me/+AbCdEf123", "-c", str(cfg_path)], lambda p: p["invite_hash"] == "AbCdEf123"),
        (["invites", "join", "--link", "https://t.me/+AbCdEf123", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["invites", "requests", "--chat-id", "1001", "-c", str(cfg_path)], lambda p: p["count"] == 1),
        (["invites", "approve", "--chat-id", "1001", "--user", "@applicant", "-c", str(cfg_path)], lambda p: p["status"] == "approved"),
        (["invites", "decline", "--chat-id", "1001", "--user", "@applicant", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
    ]:
        res = runner.invoke(cli_main.app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"
        assert check(_last_json_line(res.stdout))

    # contacts commands (+ dry-run + phone rejection)
    assert runner.invoke(
        cli_main.app, ["contacts", "add", "--user", "+79991112233", "-c", str(cfg_path)]
    ).exit_code != 0
    for args, check in [
        (["contacts", "list", "-c", str(cfg_path)], lambda p: p["count"] == 1),
        (["contacts", "add", "--user", "@bob_user", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["contacts", "add", "--user", "@bob_user", "--first-name", "Bob", "-c", str(cfg_path)], lambda p: p["added"] is True),
        (["contacts", "delete", "--user", "@bob_user", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["contacts", "delete", "--user", "@bob_user", "-c", str(cfg_path)], lambda p: p["deleted_count"] == 1),
    ]:
        res = runner.invoke(cli_main.app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"
        assert check(_last_json_line(res.stdout))

    # topics list/pin/delete
    for args, check in [
        (["topics", "list", "--chat-id", "1001", "-c", str(cfg_path)], lambda p: p["count"] == 2),
        (["topics", "pin", "--chat-id", "1001", "--topic-id", "10", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["topics", "pin", "--chat-id", "1001", "--topic-id", "10", "-c", str(cfg_path)], lambda p: p["status"] == "pinned"),
        (["topics", "delete", "--chat-id", "1001", "--topic-id", "10", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["topics", "delete", "--chat-id", "1001", "--topic-id", "10", "--force", "-c", str(cfg_path)], lambda p: p["deleted"] is True),
    ]:
        res = runner.invoke(cli_main.app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"
        assert check(_last_json_line(res.stdout))

    # chats edit-about / leave / settings
    for args, check in [
        (["chats", "edit-about", "--chat-id", "1001", "--about", "New", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["chats", "edit-about", "--chat-id", "1001", "--about", "New", "-c", str(cfg_path)], lambda p: p["changed"] is True),
        (["chats", "settings", "--chat-id", "1001", "--slowmode", "10", "--noforwards", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["chats", "settings", "--chat-id", "1001", "--slowmode", "10", "--noforwards", "-c", str(cfg_path)], lambda p: "slowmode_seconds" in p["applied"]),
        (["chats", "leave", "--chat-id", "1001", "--dry-run", "-c", str(cfg_path)], lambda p: p["dry_run"] is True),
        (["chats", "leave", "--chat-id", "1001", "-c", str(cfg_path)], lambda p: p["left"] is True),
    ]:
        res = runner.invoke(cli_main.app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"
        assert check(_last_json_line(res.stdout))

    # members demote / restrict / unban + bulk-add Track A flags
    r_bulk_cli = runner.invoke(
        cli_main.app,
        [
            "members",
            "bulk-add",
            "--chat-id",
            "1001",
            "--admin",
            "@adm1",
            "--add-admins",
            "--rank",
            "lead",
            "--no-invite-only",
            "--invite-link",
            "https://t.me/+CliFallback",
            "-c",
            str(cfg_path),
        ],
    )
    assert r_bulk_cli.exit_code == 0, r_bulk_cli.output
    assert _last_json_line(r_bulk_cli.stdout)["added"] == 1
    assert (
        "promote_admin",
        {"chat_id": 1001, "user": "@adm1", "add_admins": True, "rank": "lead"},
    ) in mb.calls

    for args, check in [
        (["members", "demote", "--chat-id", "1001", "--user", "@adm", "--dry-run", "-c", str(cfg_path)], lambda p: p["action"] == "would_demote"),
        (["members", "demote", "--chat-id", "1001", "--user", "@adm", "-c", str(cfg_path)], lambda p: p["action"] == "demoted"),
        (["members", "restrict", "--chat-id", "1001", "--user", "@usr", "--until", "1800000000", "--dry-run", "-c", str(cfg_path)], lambda p: p["action"] == "would_restrict"),
        (["members", "restrict", "--chat-id", "1001", "--user", "@usr", "-c", str(cfg_path)], lambda p: p["action"] == "restricted"),
        (["members", "unban", "--chat-id", "1001", "--user", "@usr", "--dry-run", "-c", str(cfg_path)], lambda p: p["action"] == "would_unban"),
        (["members", "unban", "--chat-id", "1001", "--user", "@usr", "-c", str(cfg_path)], lambda p: p["action"] == "unbanned"),
    ]:
        res = runner.invoke(cli_main.app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"
        assert check(_last_json_line(res.stdout))

    # groups backfill-admins from OperationStore (omitting --chat-id)
    begin = store.begin_operation(
        operation_type=idempotency.GROUP_CREATE,
        idempotency_key="group_create:ext=bf-store",
        request_payload={"title": "Stored"},
    )
    store.complete_operation(begin.operation.id, {"telegram_chat_id": 1001})
    r_bf_store = runner.invoke(
        cli_main.app,
        ["groups", "backfill-admins", "--dry-run", "-c", str(cfg_path)],
    )
    assert r_bf_store.exit_code == 0, r_bf_store.output
    assert _last_json_line(r_bf_store.stdout)["chats_checked"] >= 1

    # groups get-layout / set-layout CLI Authorizer enforcement
    raw_restricted = yaml.safe_load(minimal_config_yaml)
    raw_restricted["telegram"]["access"] = {"rules": [{"chat": 1001, "permission": "read"}]}
    restricted_dir = tmp_path / "restricted"
    restricted_dir.mkdir(parents=True, exist_ok=True)
    cfg_restricted_path = _write_config(restricted_dir, yaml.safe_dump(raw_restricted))
    cfg_restricted = load_config(cfg_restricted_path)
    monkeypatch.setattr(cli_main, "_build_group_backends", lambda _p: (cfg_restricted, _Mgr(), store, _open_group))
    assert (
        runner.invoke(
            cli_main.app, ["groups", "get-layout", "--chat-id", "-9999", "-c", str(cfg_restricted_path)]
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            cli_main.app,
            ["groups", "set-layout", "--chat-id", "1001", "--layout", "tabs", "-c", str(cfg_restricted_path)],
        ).exit_code
        != 0
    )


def test_cli_role_single_connect_and_auto_post_login_false(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["auto_post_login"] = True
    raw["accounts"] = {
        name: {
            **raw["telegram"],
            "session_path": str(tmp_path / name / "session"),
            "auto_post_login": True,
        }
        for name in ("primary", "reserve")
    }
    raw["roles"] = {"worker": ["primary", "reserve"]}
    raw["default_account"] = "primary"
    cfg_path = _write_config(tmp_path, yaml.safe_dump(raw))

    events: list[tuple[str, str, bool | None]] = []

    class _FakeClient:
        def __init__(self, session_path: str, auto_post_login: bool | None = None) -> None:
            self.session_path = session_path
            self.account = Path(session_path).parent.name
            self.auto_post_login = auto_post_login
            self._connected = False

        def is_connected(self) -> bool:
            return self._connected

        async def connect(self) -> None:
            self._connected = True
            events.append(("connect", self.account, self.auto_post_login))
            if self.account == "primary":
                raise ConnectionError("primary down")

        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            return type("Me", (), {"id": 123, "username": self.account, "phone": None, "first_name": "R", "last_name": None})()

        async def disconnect(self) -> None:
            if self._connected:
                self._connected = False
                events.append(("disconnect", self.account, self.auto_post_login))

        async def __call__(self, request: Any) -> Any:
            return type("Resp", (), {"chats": [], "users": [], "topics": []})()

    from telegram_assistant.telegram_client import session as session_mod
    from telegram_assistant.telegram_client import session_import as import_mod

    def _fake_create_client(session_path: str, api_id: int, api_hash: str, **kwargs: Any) -> _FakeClient:
        return _FakeClient(session_path, auto_post_login=kwargs.get("auto_post_login"))

    monkeypatch.setattr(import_mod, "create_session_client", _fake_create_client)
    # Also verify single-connect through TelethonSessionManager directly with _default_factory intact
    monkeypatch.setattr(session_mod, "_REAL_DEFAULT_FACTORY", session_mod._default_factory)

    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        ["--role", "worker", "health", "-c", str(cfg_path)],
    )
    assert res.exit_code == 0, res.output

    reserve_connects = [e for e in events if e[0] == "connect" and e[1] == "reserve"]
    reserve_disconnects = [e for e in events if e[0] == "disconnect" and e[1] == "reserve"]
    assert len(reserve_connects) == 1, f"expected single connect for winning role account, got {events}"
    assert len(reserve_disconnects) == 1, f"expected single disconnect for winning role account, got {events}"
    assert all(e[2] is False for e in events), f"expected auto_post_login=False for all short CLI calls, got {events}"

    # Also verify --role WRITE command (with --request-id) does a single connect/disconnect
    events.clear()
    res_write = runner.invoke(
        cli_main.app,
        [
            "--role",
            "worker",
            "--request-id",
            "req-contacts-dry",
            "contacts",
            "add",
            "--user",
            "@bob_user",
            "--dry-run",
            "-c",
            str(cfg_path),
        ],
    )
    assert res_write.exit_code == 0, res_write.output
    assert len([e for e in events if e[0] == "connect" and e[1] == "reserve"]) == 1
    assert len([e for e in events if e[0] == "disconnect" and e[1] == "reserve"]) == 1
    assert all(e[2] is False for e in events)

    # Direct check on _build_session_manager without --role
    mgr = cli_main._build_session_manager(cfg_path)
    assert mgr.config.auto_post_login is False


# ---------------------------------------------------------------------------
# MCP tests: all Track A tools, safety/budget translation, watcher, disabled_tools
# ---------------------------------------------------------------------------


def _build_mcp_test_app(
    minimal_config_yaml: str,
    tmp_path: Path,
    *,
    access_rules: list[dict[str, Any]] | None = None,
    invite_backend: FakeInviteBackend | None = None,
    contacts_backend: FakeContactsBackend | None = None,
    group_backend: FakeGroupBackend | None = None,
    member_backend: FakeMemberBackend | None = None,
    topic_backend: FakeTopicBackend | None = None,
    chat_manage_backend: FakeChatManageBackend | None = None,
    chat_ttl_backend: FakeChatTtlBackend | None = None,
    folder_backend: FakeFolderBackend | None = None,
) -> Any:
    raw = yaml.safe_load(minimal_config_yaml)
    if access_rules is not None:
        raw["telegram"]["access"] = {"rules": access_rules}
    config = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "mcp_state.db"
    fb = folder_backend or FakeFolderBackend()
    return create_app(
        config,
        database_path=db_path,
        operation_store=OperationStore(db_path),
        folder_backend_factory=lambda _req: fb,
        group_backend_factory=(lambda _req: group_backend) if group_backend is not None else None,
        member_backend_factory=(lambda _req: member_backend) if member_backend is not None else None,
        topic_backend_factory=(lambda _req: topic_backend) if topic_backend is not None else None,
        invite_backend_factory=(lambda _req: invite_backend) if invite_backend is not None else None,
        contacts_backend_factory=(lambda _req: contacts_backend) if contacts_backend is not None else None,
        chat_manage_backend_factory=(lambda _req: chat_manage_backend) if chat_manage_backend is not None else None,
        chat_ttl_backend_factory=(lambda _req: chat_ttl_backend) if chat_ttl_backend is not None else None,
        resolver_factory=lambda _req: FakeEntityResolver(),
    )


def _parse_mcp_tool_error(exc: Exception) -> dict[str, Any]:
    text = str(exc)
    idx = text.find("{")
    assert idx != -1, f"expected JSON error payload in ToolError, got {text!r}"
    return json.loads(text[idx:])


@pytest.mark.asyncio
async def test_mcp_track_a_tools_and_safety_budget_translation(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

    from telegram_assistant.http_api.mcp import configure_mcp_tools

    inv = FakeInviteBackend()
    contacts = FakeContactsBackend()
    gb = FakeGroupBackend(
        participants={
            (1001, "@reserve_account"): Participant(
                user_id=10,
                username="reserve_account",
                first_name="Reserve",
                last_name=None,
                is_bot=False,
                role="member",
            )
        }
    )
    mb = FakeMemberBackend(privacy_users={"@private_user"})
    tb = FakeTopicBackend()
    cm = FakeChatManageBackend(current_about="Old")
    ct = FakeChatTtlBackend(current_ttl=0)
    fb = FakeFolderBackend()

    app = _build_mcp_test_app(
        minimal_config_yaml,
        tmp_path,
        access_rules=[
            {"chat": 1001, "permissions": ["read", "write", "delete"]},
            {"chat": 555001, "permissions": ["read", "write", "delete"]},
            {"folder": "Planfix clients", "permissions": ["read", "write"]},
        ],
        invite_backend=inv,
        contacts_backend=contacts,
        group_backend=gb,
        member_backend=mb,
        topic_backend=tb,
        chat_manage_backend=cm,
        chat_ttl_backend=ct,
        folder_backend=fb,
    )
    app.state.config = app.state.config.model_copy(
        update={
            "telegram": app.state.config.telegram.model_copy(update={"user_id": 555001})
        }
    )
    server = FastMCP("track-a-test")
    configure_mcp_tools(server, lambda: app.state, [])

    async def _call(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        tool = server._tool_manager.get_tool(name)
        assert tool is not None, f"missing MCP tool: {name}"
        return await tool.run(args or {})

    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken

    # Invites (8)
    assert (await _call("telegram_invites_create", {"chat_id": 1001, "title": "Team"}))["link"] == "https://t.me/+NewInvite123"
    assert (await _call("telegram_invites_list", {"chat_id": 1001}))["count"] == 1
    assert (await _call("telegram_invites_edit", {"chat_id": 1001, "link": "https://t.me/+NewInvite123", "title": "Edited"}))["title"] == "Edited"
    assert (await _call("telegram_invites_revoke", {"chat_id": 1001, "link": "https://t.me/+NewInvite123", "delete": True}))["deleted"] is True
    assert (await _call("telegram_invites_check", {"link_or_hash": "https://t.me/+Hash999"}))["invite_hash"] == "Hash999"

    with pytest.raises(ToolError, match="insufficient_scope"):
        await _call("telegram_invites_join", {"link_or_hash": "https://t.me/+Hash999"})
    admin_tok = auth_context_var.set(
        AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=["telegram:admin"]))
    )
    try:
        # Disabled by default unless telegram.allow_remote_invite_join is true
        with pytest.raises(ToolError, match="allow_remote_invite_join"):
            await _call("telegram_invites_join", {"link_or_hash": "https://t.me/+Hash999"})
        orig_cfg = app.state.config
        app.state.config = orig_cfg.model_copy(
            update={
                "telegram": orig_cfg.telegram.model_copy(
                    update={"allow_remote_invite_join": True}
                )
            }
        )
        try:
            assert (await _call("telegram_invites_join", {"link_or_hash": "https://t.me/+Hash999"}))["status"] == "joined"
        finally:
            app.state.config = orig_cfg
    finally:
        auth_context_var.reset(admin_tok)

    assert (await _call("telegram_invites_requests", {"chat_id": 1001}))["count"] == 1
    assert (await _call("telegram_invites_handle_request", {"chat_id": 1001, "user_ref": "@applicant", "approved": True}))["status"] == "approved"

    # Contacts (3): list is READ-gated; add/delete require telegram:admin scope
    assert (await _call("telegram_contacts_list"))["count"] == 1
    with pytest.raises(ToolError, match="insufficient_scope"):
        await _call("telegram_contacts_add", {"user_ref": "@bob_user", "first_name": "Bob"})
    with pytest.raises(ToolError, match="insufficient_scope"):
        await _call("telegram_contacts_delete", {"user_refs": ["@bob_user"]})
    admin_tok = auth_context_var.set(
        AuthenticatedUser(AccessToken(token="t", client_id="c", scopes=["telegram:admin"]))
    )
    try:
        assert (await _call("telegram_contacts_add", {"user_ref": "@bob_user", "first_name": "Bob"}))["added"] is True
        assert (await _call("telegram_contacts_delete", {"user_refs": ["@bob_user"]}))["deleted_count"] == 1
    finally:
        auth_context_var.reset(admin_tok)

    # Topics (3)
    assert (await _call("telegram_topics_list", {"chat_id": 1001, "query": "Billing"}))["count"] == 1
    assert (await _call("telegram_topics_pin", {"chat_id": 1001, "topic_id": 10, "pinned": True}))["status"] == "pinned"
    with pytest.raises(ToolError, match="force=True"):
        await _call("telegram_topics_delete", {"chat_id": 1001, "topic_id": 10})
    assert (await _call("telegram_topics_delete", {"chat_id": 1001, "topic_id": 10, "force": True}))["deleted"] is True

    # Chats (4)
    assert (await _call("telegram_chats_edit_about", {"chat_id": 1001, "about": "Updated"}))["changed"] is True
    assert (await _call("telegram_chats_settings", {"chat_id": 1001, "slowmode_seconds": 10, "noforwards": True}))["applied"] == ["slowmode_seconds", "noforwards"]
    assert (await _call("telegram_chats_set_ttl", {"chat_id": 1001, "ttl": "7d"}))["ttl_period"] == 7 * 86400
    assert (await _call("telegram_chats_leave", {"chat_id": 1001}))["left"] is True

    # Folders (1)
    assert (await _call("telegram_folders_unread", {"folder_name": "Planfix clients"}))["unread_chats"] == 1

    # Groups: backfill_admins + updated telegram_groups_create(invite_only)
    bf = await _call("telegram_groups_backfill_admins", {"chat_ids": [1001], "rank": "reserve"})
    assert bf["promoted"] == 1

    with pytest.raises(ToolError) as exc_info:
        await _call(
            "telegram_groups_create",
            {"title": "Client", "members": ["@human"], "invite_only": True},
        )
    err_payload = _parse_mcp_tool_error(exc_info.value)
    assert err_payload["status"] == 422
    assert err_payload["error"] == "invite_only_violation"

    created = await _call(
        "telegram_groups_create",
        {"title": "Client", "invite_only": True, "external_ref": "mcp-ext-1"},
    )
    assert created["invite_link"] == "https://t.me/+GroupInvite"

    # Members: updated telegram_members_add + demote/restrict/unban
    added = await _call(
        "telegram_members_add",
        {
            "telegram_chat_id": 1001,
            "items": [
                {"user": "@adm1", "role": "admin"},
                {"user": "@private_user", "role": "member"},
            ],
            "add_admins": True,
            "rank": "lead",
            "invite_only": False,
            "invite_link": "https://t.me/+McpFallback",
            "invite_link_fallback": True,
        },
    )
    assert added["added"] == 1
    assert added["privacy"] == 1
    assert added["items"][1]["invite_link"] == "https://t.me/+McpFallback"

    assert (await _call("telegram_members_demote", {"chat_id": 1001, "user": "@adm1"}))["action"] == "demoted"
    assert (await _call("telegram_members_restrict", {"chat_id": 1001, "user": "@usr", "until_date": 1800000000}))["action"] == "restricted"
    assert (await _call("telegram_members_unban", {"chat_id": 1001, "user": "@usr"}))["action"] == "unbanned"

    # Safety/budget error translation in MCP
    for err, expected_status, expected_code in (
        (BudgetExceededError(scope="group_create", window="daily", limit=2, retry_after_seconds=60.0), 429, "budget_exceeded"),
        (PeerFloodAccountError("flood", account_id="default", quarantine_seconds=3600), 429, "account_peer_flood"),
        (AccountFrozenError("frozen", account_id="default"), 503, "account_frozen"),
        (AccountBannedError("banned", account_id="default"), 503, "account_banned"),
    ):
        err_app = _build_mcp_test_app(
            minimal_config_yaml,
            tmp_path / f"mcp_err_{expected_code}",
            group_backend=FakeGroupBackend(error=err),
            folder_backend=fb,
        )
        err_server = FastMCP("err-test")
        configure_mcp_tools(err_server, lambda _s=err_app.state: _s, [])
        tool = err_server._tool_manager.get_tool("telegram_groups_create")
        assert tool is not None
        with pytest.raises(ToolError) as err_exc:
            await tool.run({"title": "Err", "skip_reserve": True})
        payload = _parse_mcp_tool_error(err_exc.value)
        assert payload["status"] == expected_status
        assert payload["error"] == expected_code


@pytest.mark.asyncio
async def test_mcp_watcher_tools_and_disabled_tools_pruning(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    from mcp.server.fastmcp import FastMCP

    from telegram_assistant.http_api.mcp import configure_mcp_tools
    from telegram_assistant.watcher import WatcherStore, access_fingerprint

    app = _build_mcp_test_app(minimal_config_yaml, tmp_path)
    fp = access_fingerprint(app.state.config.telegram.access)
    store = WatcherStore(app.state.database_path, enable_fts=False)
    store.set_status(
        role="default",
        account_id="default",
        status="running",
        health_state="healthy",
        last_rx_at="2026-12-01T12:00:00Z",
    )
    e1_id, _, _ = store.append_event(
        account_id="default",
        role="default",
        chat_id=1001,
        message_id=101,
        kind="message.new",
        payload={"text": "first event"},
        policy_fingerprint=fp,
        topic_id=10,
        actor_id=42,
        occurred_at="2026-12-01T12:00:00Z",
    )
    e2_id, _, _ = store.append_event(
        account_id="default",
        role="default",
        chat_id=1001,
        message_id=102,
        kind="message.new",
        payload={"text": "second event"},
        policy_fingerprint=fp,
        topic_id=10,
        actor_id=42,
        occurred_at="2026-12-01T12:01:00Z",
    )

    server = FastMCP("watcher-mcp-test")
    configure_mcp_tools(server, lambda: app.state, [])

    async def _call(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        tool = server._tool_manager.get_tool(name)
        assert tool is not None
        return await tool.run(args or {})

    status_res = await _call("telegram_watcher_status")
    assert status_res["watchers"][0]["status"] == "running"

    events_res = await _call("telegram_watcher_events", {"consumer_id": "agent-a"})
    assert len(events_res["events"]) == 2

    ack_res = await _call(
        "telegram_watcher_ack",
        {"consumer_id": "agent-a", "last_event_id": e1_id},
    )
    assert ack_res["last_event_id"] == e1_id

    after_ack = await _call("telegram_watcher_events", {"consumer_id": "agent-a"})
    assert [ev["id"] for ev in after_ack["events"]] == [e2_id]

    # disabled_tools pruning: exact name + wildcard prefixes (telegram_invites_*, telegram_watcher_*)
    configure_mcp_tools(
        server,
        lambda: app.state,
        ["telegram_contacts_delete", "telegram_invites_*", "telegram_watcher_*"],
    )
    remaining = {t.name for t in await server.list_tools()}
    assert "telegram_contacts_delete" not in remaining
    assert "telegram_contacts_list" in remaining
    assert not any(name.startswith("telegram_invites_") for name in remaining)
    assert not any(name.startswith("telegram_watcher_") for name in remaining)

    # Re-calling with empty disabled_tools restores pruned tools
    configure_mcp_tools(server, lambda: app.state, [])
    restored = {t.name for t in await server.list_tools()}
    assert {
        "telegram_contacts_delete",
        "telegram_invites_create",
        "telegram_watcher_status",
        "telegram_watcher_events",
        "telegram_watcher_ack",
    } <= restored


def test_track_a_http_safety_and_protected_member_error_mapping(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    cfg = load_config_from_text(minimal_config_yaml)
    cfg.telegram.reserve_admins = ["@reserve_admin"]

    class _SafetyInviteBackend(FakeInviteBackend):
        async def create_invite_link(self, **kwargs: Any) -> InviteLinkInfo:
            raise PeerFloodAccountError("PEER_FLOOD", account_id="default", quarantine_seconds=3600)

    class _SafetyContactsBackend(FakeContactsBackend):
        async def list_contacts(self) -> list[ContactInfo]:
            raise AccountFrozenError("FROZEN_METHOD_INVALID", account_id="default")

    class _SafetyTopicBackend(FakeTopicBackend):
        async def list_topics(self, **kwargs: Any) -> list[TopicSummary]:
            raise AccountBannedError("USER_DEACTIVATED_BAN", account_id="default")

    class _SafetyChatManageBackend(FakeChatManageBackend):
        async def edit_chat_about(self, **kwargs: Any) -> None:
            raise BudgetExceededError(scope="chat", window="hourly", limit=1, retry_after_seconds=30.0)

    app = create_app(
        cfg,
        database_path=tmp_path / "safety_http.db",
        folder_backend_factory=lambda _req: FakeFolderBackend(),
        member_backend_factory=lambda _req: FakeMemberBackend(),
        invite_backend_factory=lambda _req: _SafetyInviteBackend(),
        contacts_backend_factory=lambda _req: _SafetyContactsBackend(),
        topic_backend_factory=lambda _req: _SafetyTopicBackend(),
        chat_manage_backend_factory=lambda _req: _SafetyChatManageBackend(),
    )
    client = TestClient(app)

    assert (
        client.post(
            "/telegram/invites/create",
            headers=AUTH_HEADERS,
            json={"chat_id": 1001, "title": "t"},
        ).status_code
        == 429
    )
    assert client.get("/telegram/contacts", headers=AUTH_HEADERS).status_code == 503
    assert (
        client.get("/telegram/topics/list", headers=AUTH_HEADERS, params={"chat_id": 1001}).status_code
        == 503
    )
    assert (
        client.post(
            "/telegram/chats/about",
            headers=AUTH_HEADERS,
            json={"chat_id": 1001, "about": "new"},
        ).status_code
        == 429
    )

    # ProtectedAccountError returns 409 on demote & restrict unless force=True
    r_demote = client.post(
        "/telegram/members/demote",
        headers=AUTH_HEADERS,
        json={"chat_id": 1001, "user": "@reserve_admin"},
    )
    assert r_demote.status_code == 409
    assert r_demote.json()["detail"]["error"] == "protected_accounts"

    r_restrict = client.post(
        "/telegram/members/restrict",
        headers=AUTH_HEADERS,
        json={"chat_id": 1001, "user": "@reserve_admin"},
    )
    assert r_restrict.status_code == 409
    assert r_restrict.json()["detail"]["error"] == "protected_accounts"

    assert (
        client.post(
            "/telegram/members/demote",
            headers=AUTH_HEADERS,
            json={"chat_id": 1001, "user": "@reserve_admin", "force": True},
        ).status_code
        == 200
    )


def test_cli_profile_dialogs_uses_shared_role_runner_loop(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    base = yaml.safe_load(minimal_config_yaml)
    base["accounts"] = {
        "reader": {**base["telegram"], "session_path": str(tmp_path / "reader.session")},
    }
    base["roles"] = {"watcher": ["reader"]}
    base["default_account"] = "reader"
    cfg_path = _write_config(tmp_path, yaml.safe_dump(base))

    seen_loops: list[asyncio.AbstractEventLoop] = []

    class _LoopBoundClient:
        async def is_user_authorized(self) -> bool:
            seen_loops.append(asyncio.get_running_loop())
            return True

        async def get_me(self) -> Any:
            seen_loops.append(asyncio.get_running_loop())
            return type(
                "Me",
                (),
                {"id": 123, "username": "reader_u", "first_name": "Reader", "last_name": None},
            )()

    class _FakeRoleManager:
        def __init__(self) -> None:
            self.is_connected = False
            self._client = _LoopBoundClient()
            self.disconnect_calls = 0

        async def get_client(self, **kwargs: Any) -> _LoopBoundClient:
            self.is_connected = True
            seen_loops.append(asyncio.get_running_loop())
            return self._client

        async def disconnect(self) -> None:
            self.disconnect_calls += 1
            self.is_connected = False

    fake_mgr = _FakeRoleManager()

    monkeypatch.setattr(
        "telegram_assistant.telegram_client.accounts.AccountRegistry.get_existing_manager",
        lambda self, aid: fake_mgr,
    )

    async def _fake_resolve_role(
        self: Any, role: str, request_id: str | None = None, **kwargs: Any
    ) -> str:
        await fake_mgr.get_client()
        return "reader"

    monkeypatch.setattr(
        "telegram_assistant.telegram_client.accounts.AccountRegistry.resolve_role",
        _fake_resolve_role,
    )

    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        ["--role", "watcher", "profile", "get", "--config", str(cfg_path)],
    )
    assert res.exit_code == 0, res.output
    data = _last_json_line(res.output)
    assert data["account_id"] == "reader"
    assert data["username"] == "reader_u"
    # Probe and profile get ran on the exact same runner loop!
    assert len(seen_loops) >= 3
    assert len(set(seen_loops)) == 1

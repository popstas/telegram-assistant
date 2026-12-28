"""Unit tests for the invites domain, Telethon adapter, and standalone HTTP router."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.config.models import AccessConfig, AccessRule
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.http_api.invites import build_router
from telegram_assistant.invites import (
    DeleteRevokedInvitesResult,
    HandleAllJoinRequestsResult,
    HandleJoinRequestResult,
    InviteImporterInfo,
    InviteLinkInfo,
    InviteLinkRevokeResult,
    InvitePreview,
    JoinByInviteResult,
    JoinRequestInfo,
    TelethonInviteBackend,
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
    parse_invite_hash,
    revoke_invite_link,
)
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    PeerFloodAccountError,
)
from telegram_assistant.worker.queue import FloodWaitError
from tests.test_dry_run_contract import assert_dry_run_envelope


class _FakeResolver:
    def __init__(self, mapping: dict[str, int]) -> None:
        self._mapping = mapping

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        key = str(ref)
        if key not in self._mapping:
            raise ValueError(f"unknown ref {ref}")
        return ResolvedEntity(chat_id=self._mapping[key], title=key, kind="supergroup")


class _FakeInviteBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_with: Exception | None = None
        self.join_result = JoinByInviteResult(
            status="joined", already_member=False, chat_id=1001, title="Test Group"
        )
        self.preview_result = InvitePreview(
            invite_hash="AbCdEf123456",
            title="Test Group",
            participants_count=12,
            already_member=False,
            request_needed=True,
        )

    def _check_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    async def create_invite_link(self, **kwargs: Any) -> InviteLinkInfo:
        self._check_fail()
        self.calls.append(("create", kwargs))
        return InviteLinkInfo(
            link="https://t.me/+AbCdEf123456",
            title=kwargs.get("title"),
            expire_date=kwargs.get("expire_date"),
            usage_limit=kwargs.get("usage_limit"),
            request_needed=bool(kwargs.get("request_needed")),
        )

    async def list_invite_links(self, **kwargs: Any) -> list[InviteLinkInfo]:
        self._check_fail()
        self.calls.append(("list", kwargs))
        return [
            InviteLinkInfo(
                link="https://t.me/+AbCdEf123456",
                title="Onboarding",
                revoked=bool(kwargs.get("revoked")),
            )
        ]

    async def edit_invite_link(self, **kwargs: Any) -> InviteLinkInfo:
        self._check_fail()
        self.calls.append(("edit", kwargs))
        return InviteLinkInfo(
            link=kwargs["link"],
            title=kwargs.get("title"),
            usage_limit=kwargs.get("usage_limit"),
            request_needed=bool(kwargs.get("request_needed")),
        )

    async def revoke_invite_link(self, **kwargs: Any) -> InviteLinkRevokeResult:
        self._check_fail()
        self.calls.append(("revoke", kwargs))
        return InviteLinkRevokeResult(
            chat_id=kwargs["chat_id"],
            link=kwargs["link"],
            revoked=True,
            deleted=bool(kwargs.get("delete")),
        )

    async def check_invite_link(self, **kwargs: Any) -> InvitePreview:
        self._check_fail()
        self.calls.append(("check", kwargs))
        return self.preview_result

    async def join_by_invite_link(self, **kwargs: Any) -> JoinByInviteResult:
        self._check_fail()
        self.calls.append(("join", kwargs))
        return self.join_result

    async def list_join_requests(self, **kwargs: Any) -> list[JoinRequestInfo]:
        self._check_fail()
        self.calls.append(("list_join_requests", kwargs))
        return [
            JoinRequestInfo(
                user_id=777,
                username="candidate",
                first_name="Alice",
                about="Let me in",
            )
        ]

    async def handle_join_request(self, **kwargs: Any) -> HandleJoinRequestResult:
        self._check_fail()
        self.calls.append(("handle_join_request", kwargs))
        approved = bool(kwargs["approved"])
        return HandleJoinRequestResult(
            chat_id=kwargs["chat_id"],
            user_ref=kwargs["user_ref"],
            approved=approved,
            status="approved" if approved else "declined",
        )

    async def get_primary_invite_link(self, **kwargs: Any) -> InviteLinkInfo:
        self._check_fail()
        self.calls.append(("get_primary", kwargs))
        return InviteLinkInfo(
            link="https://t.me/+PrimaryLink99",
            permanent=True,
            revoked=False,
        )

    async def list_invite_importers(self, **kwargs: Any) -> list[InviteImporterInfo]:
        self._check_fail()
        self.calls.append(("list_invite_importers", kwargs))
        return [
            InviteImporterInfo(
                user_id=888,
                username="joined_user",
                first_name="Bob",
                requested=False,
                approved_by=10,
            )
        ]

    async def delete_revoked_invite_links(
        self, **kwargs: Any
    ) -> DeleteRevokedInvitesResult:
        self._check_fail()
        self.calls.append(("delete_revoked", kwargs))
        return DeleteRevokedInvitesResult(
            chat_id=kwargs["chat_id"],
            admin_ref=kwargs.get("admin_ref"),
            deleted=True,
        )

    async def handle_all_join_requests(
        self, **kwargs: Any
    ) -> HandleAllJoinRequestsResult:
        self._check_fail()
        self.calls.append(("handle_all_join_requests", kwargs))
        approved = bool(kwargs["approved"])
        return HandleAllJoinRequestsResult(
            chat_id=kwargs["chat_id"],
            approved=approved,
            status="approved" if approved else "declined",
            link=kwargs.get("link"),
        )


class _LegacyInviteBackend:
    """Minimal fake matching pre-extension InviteBackend signature."""

    def __init__(self, links: list[InviteLinkInfo] | None = None) -> None:
        self.links = links or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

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
        return list(self.links)


# ---------------------------------------------------------------------------
# parse_invite_hash
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://t.me/+AbCdEf123456", "AbCdEf123456"),
        ("http://t.me/+AbCdEf123456/", "AbCdEf123456"),
        ("t.me/+AbCdEf_12-34", "AbCdEf_12-34"),
        ("https://telegram.me/+AbCdEf123456", "AbCdEf123456"),
        ("https://t.me/joinchat/LegacyHash99", "LegacyHash99"),
        ("t.me/joinchat/LegacyHash99", "LegacyHash99"),
        ("tg://join?invite=AbCdEf123456", "AbCdEf123456"),
        ("+AbCdEf123456", "AbCdEf123456"),
        ("AbCdEf123456", "AbCdEf123456"),
    ],
)
def test_parse_invite_hash_valid_forms(raw: str, expected: str) -> None:
    assert parse_invite_hash(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "https://t.me/some_username",
        "https://example.com/+AbCdEf123456",
        "tg://resolve?domain=foo",
        "short",
        "https://t.me/+bad!hash",
    ],
)
def test_parse_invite_hash_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_invite_hash(bad)


# ---------------------------------------------------------------------------
# Service operations + Authorizer + Dry-run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_invite_link_requires_write_and_supports_dry_run() -> None:
    backend = _FakeInviteBackend()
    read_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    with pytest.raises(AccessDenied):
        await create_invite_link(100, backend=backend, authorizer=read_only)
    assert backend.calls == []

    writer = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    dry = await create_invite_link(
        "Client Chat",
        backend=backend,
        title="Onboarding",
        expire_seconds=3600,
        usage_limit=5,
        request_needed=True,
        revoke_permanent=True,
        dry_run=True,
        authorizer=writer,
        resolver=_FakeResolver({"Client Chat": -100555}),
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="invites.create",
        resolved_keys=("chat_id", "title", "expire_seconds", "usage_limit"),
    )
    assert dry["resolved"]["chat_id"] == -100555
    assert len(dry["warnings"]) == 2
    assert backend.calls == []

    created = await create_invite_link(
        -100555,
        backend=backend,
        title="Onboarding",
        expire_seconds=600,
        usage_limit=3,
        authorizer=writer,
    )
    assert isinstance(created, InviteLinkInfo)
    assert created.link == "https://t.me/+AbCdEf123456"
    assert created.title == "Onboarding"
    assert backend.calls[0][0] == "create"
    assert isinstance(backend.calls[0][1]["expire_date"], datetime)


@pytest.mark.asyncio
async def test_list_invite_links_requires_read() -> None:
    backend = _FakeInviteBackend()
    write_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    with pytest.raises(AccessDenied):
        await list_invite_links(-1001, backend=backend, authorizer=write_only)

    reader = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    links = await list_invite_links(
        -1001, backend=backend, revoked=True, limit=10, authorizer=reader
    )
    assert len(links) == 1
    assert links[0].revoked is True
    assert backend.calls == [("list", {"chat_id": -1001, "revoked": True, "limit": 10})]


@pytest.mark.asyncio
async def test_edit_and_revoke_invite_link_validation_and_dry_run() -> None:
    backend = _FakeInviteBackend()
    with pytest.raises(ValueError, match="at least one"):
        await edit_invite_link(-1001, "https://t.me/+AbCdEf123456", backend=backend)

    dry_edit = await edit_invite_link(
        -1001,
        "https://t.me/+AbCdEf123456",
        backend=backend,
        title="Updated",
        dry_run=True,
    )
    assert isinstance(dry_edit, dict)
    assert_dry_run_envelope(dry_edit, command="invites.edit", resolved_keys=("chat_id", "changes"))
    # Dry-run must not leak raw invite link in planned_actions.
    assert all("AbCdEf123456" not in line for line in dry_edit["planned_actions"])
    assert backend.calls == []

    edited = await edit_invite_link(
        -1001,
        "https://t.me/+AbCdEf123456",
        backend=backend,
        title="Updated",
        usage_limit=2,
    )
    assert isinstance(edited, InviteLinkInfo)
    assert edited.title == "Updated"

    dry_revoke = await revoke_invite_link(
        -1001,
        "https://t.me/+AbCdEf123456",
        backend=backend,
        delete=True,
        dry_run=True,
    )
    assert isinstance(dry_revoke, dict)
    assert_dry_run_envelope(
        dry_revoke, command="invites.revoke", resolved_keys=("chat_id", "delete")
    )
    assert len(dry_revoke["planned_actions"]) == 2

    revoked = await revoke_invite_link(
        -1001,
        "https://t.me/+AbCdEf123456",
        backend=backend,
        delete=True,
    )
    assert isinstance(revoked, InviteLinkRevokeResult)
    assert revoked.revoked is True
    assert revoked.deleted is True


@pytest.mark.asyncio
async def test_check_and_join_by_invite_link() -> None:
    backend = _FakeInviteBackend()
    preview = await check_invite_link("https://t.me/+AbCdEf123456", backend=backend)
    assert preview.title == "Test Group"
    assert preview.request_needed is True
    assert backend.calls[-1] == ("check", {"invite_hash": "AbCdEf123456"})

    dry_join = await join_by_invite_link(
        "t.me/joinchat/AbCdEf123456", backend=backend, dry_run=True
    )
    assert isinstance(dry_join, dict)
    assert_dry_run_envelope(
        dry_join, command="invites.join", resolved_keys=("link_valid", "hash_length")
    )
    # No join call during dry-run.
    assert [c[0] for c in backend.calls] == ["check"]

    joined = await join_by_invite_link("https://t.me/+AbCdEf123456", backend=backend)
    assert isinstance(joined, JoinByInviteResult)
    assert joined.status == "joined"
    assert joined.chat_id == 1001


@pytest.mark.asyncio
async def test_join_requests_list_and_handle_access_and_dry_run() -> None:
    backend = _FakeInviteBackend()
    read_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    reqs = await list_join_requests(-1001, backend=backend, authorizer=read_only)
    assert len(reqs) == 1
    assert reqs[0].user_id == 777

    with pytest.raises(AccessDenied):
        await handle_join_request(
            -1001, "@candidate", backend=backend, approved=True, authorizer=read_only
        )

    writer = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    dry = await handle_join_request(
        -1001,
        "777",
        backend=backend,
        approved=False,
        dry_run=True,
        authorizer=writer,
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="invites.handle_join_request",
        resolved_keys=("chat_id", "user_ref", "approved"),
    )
    assert dry["resolved"]["user_ref"] == 777

    res = await handle_join_request(
        -1001, "@candidate", backend=backend, approved=True, authorizer=writer
    )
    assert isinstance(res, HandleJoinRequestResult)
    assert res.status == "approved"


# ---------------------------------------------------------------------------
# TelethonInviteBackend tests (offline fake Telethon client)
# ---------------------------------------------------------------------------


class _FakeTelethonClient:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.requests: list[Any] = []
        self.peer_lookups: list[Any] = []

    async def get_input_entity(self, ref: Any) -> Any:
        self.peer_lookups.append(ref)
        return type("InputPeerChannel", (), {"channel_id": abs(int(ref)) if isinstance(ref, int) else 99, "access_hash": 1})()

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        return self._handler(request)


@pytest.mark.asyncio
async def test_telethon_invite_backend_join_handles_already_member_idempotently() -> None:
    from telethon.tl import types

    class UserAlreadyParticipantError(Exception):
        message = "USER_ALREADY_PARTICIPANT"

    channel = types.Channel(
        id=1234567890,
        title="Existing Group",
        photo=types.ChatPhotoEmpty(),
        date=datetime.now(UTC),
        megagroup=True,
    )

    def _handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "ImportChatInviteRequest":
            raise UserAlreadyParticipantError("already in group")
        if name == "CheckChatInviteRequest":
            return types.ChatInviteAlready(chat=channel)
        raise AssertionError(f"unexpected request {name}")

    client = _FakeTelethonClient(_handler)
    backend = TelethonInviteBackend(client)

    result = await backend.join_by_invite_link(invite_hash="AbCdEf123456")
    assert result.status == "already_member"
    assert result.already_member is True
    assert result.chat_id == -1001234567890
    assert result.title == "Existing Group"


@pytest.mark.asyncio
async def test_telethon_invite_backend_join_handles_request_sent_and_direct_chat_invite_already() -> None:
    from telethon.tl import types

    class InviteRequestSentError(Exception):
        message = "INVITE_REQUEST_SENT"

    client = _FakeTelethonClient(lambda _req: (_ for _ in ()).throw(InviteRequestSentError()))
    backend = TelethonInviteBackend(client)
    res = await backend.join_by_invite_link(invite_hash="AbCdEf123456")
    assert res.status == "join_request_sent"
    assert res.request_needed is True
    assert res.already_member is False

    basic_chat = types.Chat(
        id=888,
        title="Direct Already",
        photo=types.ChatPhotoEmpty(),
        participants_count=5,
        date=datetime.now(UTC),
        version=0,
    )
    client2 = _FakeTelethonClient(lambda _req: types.ChatInviteAlready(chat=basic_chat))
    backend2 = TelethonInviteBackend(client2)
    res2 = await backend2.join_by_invite_link(invite_hash="AbCdEf123456")
    assert res2.status == "already_member"
    assert res2.already_member is True
    assert res2.chat_id == -888


@pytest.mark.asyncio
async def test_telethon_invite_backend_crud_and_flood_wait() -> None:
    exported = type(
        "ChatInviteExported",
        (),
        {
            "link": "https://t.me/+NewLink1234",
            "title": "Team",
            "admin_id": 10,
            "date": datetime.now(UTC),
            "expire_date": None,
            "usage_limit": 5,
            "usage": 0,
            "requested": 0,
            "revoked": False,
            "permanent": False,
            "request_needed": False,
        },
    )()

    def _handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "ExportChatInviteRequest":
            return exported
        if name == "GetExportedChatInvitesRequest":
            return type("ExportedChatInvites", (), {"invites": [exported]})()
        if name == "EditExportedChatInviteRequest":
            return type("ExportedChatInvite", (), {"invite": exported})()
        if name == "DeleteExportedChatInviteRequest":
            return True
        if name == "CheckChatInviteRequest":
            return type(
                "ChatInvite",
                (),
                {
                    "title": "Preview Chat",
                    "about": "Desc",
                    "participants_count": 20,
                    "request_needed": True,
                    "channel": True,
                    "broadcast": False,
                    "megagroup": True,
                },
            )()
        if name == "GetChatInviteImportersRequest":
            importer = type(
                "ChatInviteImporter",
                (),
                {"user_id": 42, "date": datetime.now(UTC), "about": "hi", "via_chatlist": False},
            )()
            user = type("User", (), {"id": 42, "username": "u42", "first_name": "U", "last_name": "42"})()
            return type("ChatInviteImporters", (), {"importers": [importer], "users": [user]})()
        if name == "HideChatJoinRequestRequest":
            return type("Updates", (), {})()
        raise AssertionError(f"unexpected request {name}")

    client = _FakeTelethonClient(_handler)
    backend = TelethonInviteBackend(client)

    created = await backend.create_invite_link(chat_id=-1001, title="Team", usage_limit=5)
    assert created.link == "https://t.me/+NewLink1234"

    listed = await backend.list_invite_links(chat_id=-1001, revoked=False, limit=10)
    assert len(listed) == 1

    edited = await backend.edit_invite_link(chat_id=-1001, link=created.link, title="Team 2")
    assert edited.link == created.link

    revoked = await backend.revoke_invite_link(chat_id=-1001, link=created.link, delete=True)
    assert revoked.revoked is True and revoked.deleted is True

    preview = await backend.check_invite_link(invite_hash="NewLink1234")
    assert preview.title == "Preview Chat"
    assert preview.request_needed is True

    reqs = await backend.list_join_requests(chat_id=-1001, limit=10)
    assert len(reqs) == 1 and reqs[0].username == "u42"

    handled = await backend.handle_join_request(chat_id=-1001, user_ref="@u42", approved=True)
    assert handled.status == "approved"

    # FloodWait translation
    class _FakeFlood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"FLOOD_WAIT_{seconds}")
            self.seconds = seconds

    _FakeFlood.__name__ = "FloodWaitError"
    flood_client = _FakeTelethonClient(lambda _req: (_ for _ in ()).throw(_FakeFlood(12)))
    flood_backend = TelethonInviteBackend(flood_client)
    with pytest.raises(FloodWaitError) as exc_info:
        await flood_backend.check_invite_link(invite_hash="NewLink1234")
    assert exc_info.value.seconds == 12.0


# ---------------------------------------------------------------------------
# Standalone FastAPI router tests (http_api/invites.py)
# ---------------------------------------------------------------------------


def _build_invites_app(
    backend: _FakeInviteBackend | None,
    *,
    access: AccessConfig | None = None,
    allow_remote_invite_join: bool = False,
) -> FastAPI:
    app = FastAPI()
    app.state.config = SimpleNamespace(
        http=SimpleNamespace(bearer_token="secret-token"),
        telegram=SimpleNamespace(
            access=access, allow_remote_invite_join=allow_remote_invite_join
        ),
    )
    if backend is not None:
        app.state.invite_backend_factory = lambda _req: backend
    app.include_router(build_router())
    return app


def test_invites_http_router_auth_endpoints_and_errors() -> None:
    backend = _FakeInviteBackend()
    app = _build_invites_app(backend)
    client = TestClient(app)
    headers = {"Authorization": "Bearer secret-token"}

    # Auth required
    assert client.post("/telegram/invites/check", json={"link_or_hash": "https://t.me/+AbCdEf123456"}).status_code == 401

    # Create
    r = client.post(
        "/telegram/invites/create",
        headers=headers,
        json={"chat_id": -1001, "title": "Sales", "usage_limit": 10},
    )
    assert r.status_code == 200
    assert r.json()["link"] == "https://t.me/+AbCdEf123456"

    # List
    r = client.get("/telegram/invites/list?chat_id=-1001", headers=headers)
    assert r.status_code == 200
    assert r.json()["count"] == 1

    # Edit
    r = client.post(
        "/telegram/invites/edit",
        headers=headers,
        json={"chat_id": -1001, "link": "https://t.me/+AbCdEf123456", "title": "New"},
    )
    assert r.status_code == 200

    # Revoke
    r = client.post(
        "/telegram/invites/revoke",
        headers=headers,
        json={"chat_id": -1001, "link": "https://t.me/+AbCdEf123456", "delete": True},
    )
    assert r.status_code == 200
    assert r.json()["deleted"] is True

    # Check + Join
    r = client.post(
        "/telegram/invites/check",
        headers=headers,
        json={"link_or_hash": "https://t.me/+AbCdEf123456"},
    )
    assert r.status_code == 200
    assert r.json()["title"] == "Test Group"

    # Join is 403 by default unless telegram.allow_remote_invite_join is true
    r_disabled = client.post(
        "/telegram/invites/join",
        headers=headers,
        json={"link_or_hash": "https://t.me/+AbCdEf123456", "dry_run": True},
    )
    assert r_disabled.status_code == 403

    join_enabled_app = _build_invites_app(backend, allow_remote_invite_join=True)
    join_enabled_client = TestClient(join_enabled_app)
    r = join_enabled_client.post(
        "/telegram/invites/join",
        headers=headers,
        json={"link_or_hash": "https://t.me/+AbCdEf123456", "dry_run": True},
    )
    assert r.status_code == 200
    assert_dry_run_envelope(r.json(), command="invites.join")

    # Join requests list + handle
    r = client.get("/telegram/invites/join-requests?chat_id=-1001", headers=headers)
    assert r.status_code == 200
    assert r.json()["count"] == 1

    r = client.post(
        "/telegram/invites/join-requests/handle",
        headers=headers,
        json={"chat_id": -1001, "user_ref": 777, "approved": True},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "approved"

    # FloodWait -> 429 with Retry-After
    backend.fail_with = FloodWaitError(15.0)
    r = client.post(
        "/telegram/invites/check",
        headers=headers,
        json={"link_or_hash": "https://t.me/+AbCdEf123456"},
    )
    assert r.status_code == 429
    assert r.headers["Retry-After"] == "15"

    # Access denied -> 403
    denied_app = _build_invites_app(_FakeInviteBackend(), access=AccessConfig(rules=[]))
    denied_client = TestClient(denied_app)
    r = denied_client.get("/telegram/invites/list?chat_id=-1001", headers=headers)
    assert r.status_code == 403

    # Unavailable backend -> 503
    no_backend_app = _build_invites_app(None)
    no_backend_client = TestClient(no_backend_app)
    r = no_backend_client.post(
        "/telegram/invites/check",
        headers=headers,
        json={"link_or_hash": "https://t.me/+AbCdEf123456"},
    )
    assert r.status_code == 503


# ---------------------------------------------------------------------------
# Extended invite & join-request service + Telethon backend tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_primary_invite_link_auth_and_legacy_fallback() -> None:
    backend = _FakeInviteBackend()
    write_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )
    with pytest.raises(AccessDenied):
        await get_primary_invite_link(-1001, backend=backend, authorizer=write_only)
    assert backend.calls == []

    reader = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    primary = await get_primary_invite_link(
        "Client Chat",
        backend=backend,
        authorizer=reader,
        resolver=_FakeResolver({"Client Chat": -100555}),
    )
    assert primary.link == "https://t.me/+PrimaryLink99"
    assert primary.permanent is True
    assert backend.calls == [("get_primary", {"chat_id": -100555})]

    # Legacy backend without get_primary_invite_link falls back to list_invite_links.
    legacy = _LegacyInviteBackend(
        links=[
            InviteLinkInfo(link="https://t.me/+Temp1", permanent=False, revoked=False),
            InviteLinkInfo(link="https://t.me/+RevokedPerm", permanent=True, revoked=True),
            InviteLinkInfo(link="https://t.me/+ActivePerm", permanent=True, revoked=False),
        ]
    )
    found = await get_primary_invite_link(-1001, backend=legacy, authorizer=reader)  # type: ignore[arg-type]
    assert found.link == "https://t.me/+ActivePerm"

    legacy_empty = _LegacyInviteBackend(
        links=[InviteLinkInfo(link="https://t.me/+TempOnly", permanent=False, revoked=False)]
    )
    with pytest.raises(ValueError, match="no active primary invite link"):
        await get_primary_invite_link(-1001, backend=legacy_empty, authorizer=reader)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_list_invite_links_admin_options_validation_and_compat() -> None:
    backend = _FakeInviteBackend()
    reader = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )

    with pytest.raises(ValueError, match="mutually exclusive"):
        await list_invite_links(
            -1001, backend=backend, admin_ref="@alice", all_admins=True, authorizer=reader
        )
    with pytest.raises(ValueError, match="must not be empty"):
        await list_invite_links(-1001, backend=backend, admin_ref="   ")
    with pytest.raises(ValueError, match="positive integer"):
        await list_invite_links(-1001, backend=backend, admin_ref=0)

    await list_invite_links(
        -1001, backend=backend, admin_ref="42", authorizer=reader
    )
    assert backend.calls[-1] == (
        "list",
        {"chat_id": -1001, "revoked": False, "limit": 50, "admin_ref": 42, "all_admins": False},
    )

    await list_invite_links(-1001, backend=backend, all_admins=True, authorizer=reader)
    assert backend.calls[-1] == (
        "list",
        {"chat_id": -1001, "revoked": False, "limit": 50, "admin_ref": None, "all_admins": True},
    )

    legacy = _LegacyInviteBackend()
    # Default call still works on legacy backends without admin_ref / all_admins.
    await list_invite_links(-1001, backend=legacy, authorizer=reader)  # type: ignore[arg-type]
    assert len(legacy.calls) == 1
    with pytest.raises(NotImplementedError):
        await list_invite_links(-1001, backend=legacy, admin_ref="@alice")  # type: ignore[arg-type]
    with pytest.raises(NotImplementedError):
        await list_invite_links(-1001, backend=legacy, all_admins=True)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_list_invite_importers_delete_revoked_and_handle_all_service() -> None:
    backend = _FakeInviteBackend()
    read_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["read"])])
    )
    write_only = Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permissions=["write"])])
    )

    # list_invite_importers: READ-gated
    with pytest.raises(AccessDenied):
        await list_invite_importers(-1001, backend=backend, authorizer=write_only)
    with pytest.raises(ValueError, match="limit must be a positive integer"):
        await list_invite_importers(-1001, backend=backend, limit=0)

    importers = await list_invite_importers(
        -1001,
        backend=backend,
        link=" https://t.me/+AbCdEf123456 ",
        limit=25,
        authorizer=read_only,
    )
    assert len(importers) == 1
    assert isinstance(importers[0], JoinRequestInfo)
    assert isinstance(importers[0], InviteImporterInfo)
    assert importers[0].approved_by == 10
    assert backend.calls[-1] == (
        "list_invite_importers",
        {"chat_id": -1001, "link": "https://t.me/+AbCdEf123456", "limit": 25},
    )

    # delete_revoked_invite_links: WRITE-gated + dry_run
    with pytest.raises(AccessDenied):
        await delete_revoked_invite_links(-1001, backend=backend, authorizer=read_only)

    dry_del = await delete_revoked_invite_links(
        -1001,
        backend=backend,
        admin_ref="99",
        dry_run=True,
        authorizer=write_only,
    )
    assert isinstance(dry_del, dict)
    assert_dry_run_envelope(
        dry_del,
        command="invites.delete_revoked",
        resolved_keys=("chat_id", "admin_ref"),
    )
    assert dry_del["resolved"]["admin_ref"] == 99

    del_res = await delete_revoked_invite_links(
        -1001, backend=backend, admin_ref="@admin1", authorizer=write_only
    )
    assert isinstance(del_res, DeleteRevokedInvitesResult)
    assert del_res.deleted is True
    assert del_res.admin_ref == "@admin1"

    # handle_all_join_requests: WRITE-gated + dry_run
    with pytest.raises(AccessDenied):
        await handle_all_join_requests(
            -1001, backend=backend, approved=True, authorizer=read_only
        )

    dry_all = await handle_all_join_requests(
        -1001,
        backend=backend,
        approved=False,
        link="https://t.me/+SecretLink",
        dry_run=True,
        authorizer=write_only,
    )
    assert isinstance(dry_all, dict)
    assert_dry_run_envelope(
        dry_all,
        command="invites.handle_all_join_requests",
        resolved_keys=("chat_id", "approved", "has_link_filter"),
    )
    assert dry_all["resolved"]["has_link_filter"] is True
    assert all("SecretLink" not in line for line in dry_all["planned_actions"])

    all_res = await handle_all_join_requests(
        -1001,
        backend=backend,
        approved=True,
        link=" https://t.me/+AbCdEf123456 ",
        authorizer=write_only,
    )
    assert isinstance(all_res, HandleAllJoinRequestsResult)
    assert all_res.status == "approved"
    assert all_res.link == "https://t.me/+AbCdEf123456"


@pytest.mark.asyncio
async def test_telethon_backend_get_primary_invite_link_paths() -> None:
    now = datetime.now(UTC)

    # Path 1: permanent=True active link returned by GetExportedChatInvitesRequest
    perm_inv = SimpleNamespace(
        link="https://t.me/+PermDirect",
        title="Primary",
        admin_id=1,
        date=now,
        expire_date=None,
        usage_limit=None,
        usage=3,
        requested=0,
        revoked=False,
        permanent=True,
        request_needed=False,
    )
    temp_inv = SimpleNamespace(
        link="https://t.me/+Temp",
        title="Temp",
        admin_id=1,
        date=now,
        expire_date=None,
        usage_limit=5,
        usage=1,
        requested=0,
        revoked=False,
        permanent=False,
        request_needed=False,
    )

    def _direct_handler(req: Any) -> Any:
        if type(req).__name__ == "GetExportedChatInvitesRequest":
            return SimpleNamespace(invites=[temp_inv, perm_inv])
        raise AssertionError(f"unexpected request {type(req).__name__}")

    backend1 = TelethonInviteBackend(_FakeTelethonClient(_direct_handler))
    res1 = await backend1.get_primary_invite_link(chat_id=-1001)
    assert res1.link == "https://t.me/+PermDirect"
    assert res1.permanent is True

    # Path 2: no permanent link in GetExportedChatInvitesRequest -> GetFullChannelRequest fallback
    def _full_channel_handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "GetExportedChatInvitesRequest":
            return SimpleNamespace(invites=[temp_inv])
        if name == "GetFullChannelRequest":
            return SimpleNamespace(
                full_chat=SimpleNamespace(
                    exported_invite=SimpleNamespace(
                        link="https://t.me/+FromFullChannel",
                        admin_id=9,
                        date=now,
                        permanent=True,
                        revoked=False,
                    )
                )
            )
        raise AssertionError(f"unexpected request {name}")

    backend2 = TelethonInviteBackend(_FakeTelethonClient(_full_channel_handler))
    res2 = await backend2.get_primary_invite_link(chat_id=-1001)
    assert res2.link == "https://t.me/+FromFullChannel"

    # Path 3: basic group InputPeerChat -> GetFullChatRequest fallback
    class _BasicGroupClient(_FakeTelethonClient):
        async def get_input_entity(self, ref: Any) -> Any:
            self.peer_lookups.append(ref)
            return type("InputPeerChat", (), {"chat_id": abs(int(ref))})()

    def _full_chat_handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "GetExportedChatInvitesRequest":
            return SimpleNamespace(invites=[])
        if name == "GetFullChatRequest":
            assert req.chat_id == 444
            return SimpleNamespace(
                full_chat=SimpleNamespace(
                    exported_invite=SimpleNamespace(
                        link="https://t.me/+FromFullChat",
                        admin_id=2,
                        date=now,
                        permanent=True,
                        revoked=False,
                    )
                )
            )
        raise AssertionError(f"unexpected request {name}")

    backend3 = TelethonInviteBackend(_BasicGroupClient(_full_chat_handler))
    res3 = await backend3.get_primary_invite_link(chat_id=444)
    assert res3.link == "https://t.me/+FromFullChat"

    # Path 4: neither has an active primary link -> ValueError
    def _empty_handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "GetExportedChatInvitesRequest":
            return SimpleNamespace(invites=[])
        if name == "GetFullChannelRequest":
            return SimpleNamespace(
                full_chat=SimpleNamespace(
                    exported_invite=SimpleNamespace(
                        link="https://t.me/+RevokedFull",
                        revoked=True,
                    )
                )
            )
        raise AssertionError(f"unexpected request {name}")

    backend4 = TelethonInviteBackend(_FakeTelethonClient(_empty_handler))
    with pytest.raises(ValueError, match="no active primary invite link"):
        await backend4.get_primary_invite_link(chat_id=-1001)


@pytest.mark.asyncio
async def test_telethon_backend_list_invite_links_pagination_admin_ref_and_all_admins() -> None:
    base_time = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def _make_invite(idx: int, admin_id: int = 10) -> Any:
        return SimpleNamespace(
            link=f"https://t.me/+Link{admin_id}_{idx}",
            title=f"T{idx}",
            admin_id=admin_id,
            date=base_time - timedelta(minutes=idx),
            revoked=False,
            permanent=False,
            request_needed=False,
        )

    # 1) Cursor pagination across 2 pages (limit=150 -> batches 100 then 50) + admin_ref coercion
    page1 = [_make_invite(i, admin_id=77) for i in range(100)]
    # Overlap last item of page1 to verify deduping by link
    page2 = [page1[-1]] + [_make_invite(i, admin_id=77) for i in range(100, 149)]
    page3 = [_make_invite(149, admin_id=77)]

    seen_invite_reqs: list[Any] = []

    def _paged_handler(req: Any) -> Any:
        assert type(req).__name__ == "GetExportedChatInvitesRequest"
        seen_invite_reqs.append(req)
        if req.offset_link is None:
            return SimpleNamespace(invites=page1)
        if len(seen_invite_reqs) == 2:
            assert req.limit == 50
            assert req.offset_date == page1[-1].date
            assert req.offset_link == page1[-1].link
            return SimpleNamespace(invites=page2)
        assert req.limit == 1
        return SimpleNamespace(invites=page3)

    paged_client = _FakeTelethonClient(_paged_handler)
    paged_backend = TelethonInviteBackend(paged_client)
    res = await paged_backend.list_invite_links(chat_id=-1001, limit=150, admin_ref="77")
    assert len(res) == 150
    assert len({inv.link for inv in res}) == 150
    assert seen_invite_reqs[0].limit == 100
    assert 77 in paged_client.peer_lookups  # coerced from "77" -> int 77

    # 2) all_admins=True: fetches GetAdminsWithInvitesRequest and dedupes across admins up to limit
    admin_requests: list[Any] = []

    def _all_admins_handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "GetAdminsWithInvitesRequest":
            return SimpleNamespace(
                admins=[
                    SimpleNamespace(admin_id=10, invites_count=2, revoked_invites_count=0),
                    SimpleNamespace(admin_id=20, invites_count=2, revoked_invites_count=0),
                ],
                users=[
                    SimpleNamespace(id=10, access_hash=111),
                    # admin 20 omits access_hash to test fallback to get_input_entity
                    SimpleNamespace(id=20),
                ],
            )
        if name == "GetExportedChatInvitesRequest":
            admin_requests.append(req)
            aid = getattr(req.admin_id, "user_id", None) or getattr(req.admin_id, "channel_id", None)
            if aid == 10:
                return SimpleNamespace(
                    invites=[_make_invite(1, admin_id=10), _make_invite(2, admin_id=10)]
                )
            return SimpleNamespace(
                invites=[
                    _make_invite(2, admin_id=10),  # duplicate link across admins
                    _make_invite(3, admin_id=20),
                    _make_invite(4, admin_id=20),
                ]
            )
        raise AssertionError(f"unexpected request {name}")

    all_client = _FakeTelethonClient(_all_admins_handler)
    all_backend = TelethonInviteBackend(all_client)
    all_links = await all_backend.list_invite_links(chat_id=-1001, all_admins=True, limit=3)
    assert [inv.link for inv in all_links] == [
        "https://t.me/+Link10_1",
        "https://t.me/+Link10_2",
        "https://t.me/+Link20_3",
    ]
    assert 20 in all_client.peer_lookups

    # 3) all_admins=True handles missing/empty admins cleanly
    empty_admins_client = _FakeTelethonClient(
        lambda _req: SimpleNamespace(admins=[], users=[])
    )
    assert await TelethonInviteBackend(empty_admins_client).list_invite_links(
        chat_id=-1001, all_admins=True
    ) == []

    missing_admins_client = _FakeTelethonClient(lambda _req: SimpleNamespace())
    assert await TelethonInviteBackend(missing_admins_client).list_invite_links(
        chat_id=-1001, all_admins=True
    ) == []


@pytest.mark.asyncio
async def test_telethon_backend_importers_delete_revoked_handle_all_and_safety_errors() -> None:
    base_time = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)

    # 1) list_invite_importers with cursor pagination (limit=120 -> 100 + 20)
    def _make_imp(uid: int) -> tuple[Any, Any]:
        imp = SimpleNamespace(
            user_id=uid,
            date=base_time - timedelta(seconds=uid),
            about=None,
            via_chatlist=False,
            requested=False,
            approved_by=900,
        )
        user = SimpleNamespace(
            id=uid,
            access_hash=uid * 10,
            username=f"user_{uid}",
            first_name=f"F{uid}",
            last_name=None,
        )
        return imp, user

    imp_calls: list[Any] = []

    def _importers_handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "GetChatInviteImportersRequest":
            imp_calls.append(req)
            assert req.requested is False
            assert req.link == "https://t.me/+TrackMe"
            if req.offset_date is None:
                batch = [_make_imp(i) for i in range(1, 101)]
            else:
                assert req.limit == 20
                assert getattr(req.offset_user, "user_id", None) == 100
                batch = [_make_imp(i) for i in range(101, 121)]
            return SimpleNamespace(
                importers=[p[0] for p in batch],
                users=[p[1] for p in batch],
            )
        if name == "DeleteRevokedExportedChatInvitesRequest":
            return True
        if name == "HideAllChatJoinRequestsRequest":
            return SimpleNamespace()
        raise AssertionError(f"unexpected request {name}")

    client = _FakeTelethonClient(_importers_handler)
    backend = TelethonInviteBackend(client)

    importers = await backend.list_invite_importers(
        chat_id=-1001, link="https://t.me/+TrackMe", limit=120
    )
    assert len(importers) == 120
    assert len(imp_calls) == 2
    assert importers[0].user_id == 1
    assert importers[0].approved_by == 900
    assert importers[0].requested is False
    assert importers[-1].user_id == 120

    # 2) delete_revoked_invite_links: InputUserSelf default + explicit admin_ref
    del_self = await backend.delete_revoked_invite_links(chat_id=-1001)
    assert del_self.deleted is True
    del_self_req = [r for r in client.requests if type(r).__name__ == "DeleteRevokedExportedChatInvitesRequest"][-1]
    assert type(del_self_req.admin_id).__name__ == "InputUserSelf"

    del_admin = await backend.delete_revoked_invite_links(chat_id=-1001, admin_ref="555")
    assert del_admin.deleted is True and del_admin.admin_ref == "555"
    assert 555 in client.peer_lookups

    # 3) handle_all_join_requests: approve & decline with link filter
    res_all = await backend.handle_all_join_requests(
        chat_id=-1001, approved=False, link="https://t.me/+TrackMe"
    )
    assert res_all.status == "declined"
    assert res_all.approved is False
    assert res_all.link == "https://t.me/+TrackMe"
    hide_all_req = [r for r in client.requests if type(r).__name__ == "HideAllChatJoinRequestsRequest"][-1]
    assert hide_all_req.approved is False
    assert hide_all_req.link == "https://t.me/+TrackMe"

    # 4) AccountSafetyError + FloodWaitError translation on new Telethon methods
    class _PeerFloodError(Exception):
        message = "PEER_FLOOD"

    _PeerFloodError.__name__ = "PeerFloodError"

    class _FrozenError(Exception):
        message = "FROZEN_METHOD_INVALID"

    class _BannedError(Exception):
        message = "USER_DEACTIVATED_BAN"

    class _Flood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"FLOOD_WAIT_{seconds}")
            self.seconds = seconds

    _Flood.__name__ = "FloodWaitError"

    for exc_factory, expected_cls in [
        (_PeerFloodError, PeerFloodAccountError),
        (_FrozenError, AccountFrozenError),
        (_BannedError, AccountBannedError),
        (lambda: _Flood(9), FloodWaitError),
    ]:
        err_backend = TelethonInviteBackend(
            _FakeTelethonClient(lambda _req, ef=exc_factory: (_ for _ in ()).throw(ef()))
        )
        with pytest.raises(expected_cls):
            await err_backend.list_invite_links(chat_id=-1001, all_admins=True)
        with pytest.raises(expected_cls):
            await err_backend.list_invite_importers(chat_id=-1001)
        with pytest.raises(expected_cls):
            await err_backend.delete_revoked_invite_links(chat_id=-1001)
        with pytest.raises(expected_cls):
            await err_backend.handle_all_join_requests(chat_id=-1001, approved=True)
        with pytest.raises(expected_cls):
            await err_backend.get_primary_invite_link(chat_id=-1001)

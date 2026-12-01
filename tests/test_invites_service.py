"""Unit tests for the invites domain, Telethon adapter, and standalone HTTP router."""

from __future__ import annotations

from datetime import UTC, datetime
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
    HandleJoinRequestResult,
    InviteLinkInfo,
    InviteLinkRevokeResult,
    InvitePreview,
    JoinByInviteResult,
    JoinRequestInfo,
    TelethonInviteBackend,
    check_invite_link,
    create_invite_link,
    edit_invite_link,
    handle_join_request,
    join_by_invite_link,
    list_invite_links,
    list_join_requests,
    parse_invite_hash,
    revoke_invite_link,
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
    class UserAlreadyParticipantError(Exception):
        message = "USER_ALREADY_PARTICIPANT"

    class ChatInviteAlready:
        def __init__(self) -> None:
            self.chat = type("Channel", (), {"id": 5555, "title": "Existing Group", "participants_count": 4})()

    def _handler(req: Any) -> Any:
        name = type(req).__name__
        if name == "ImportChatInviteRequest":
            raise UserAlreadyParticipantError("already in group")
        if name == "CheckChatInviteRequest":
            return ChatInviteAlready()
        raise AssertionError(f"unexpected request {name}")

    client = _FakeTelethonClient(_handler)
    backend = TelethonInviteBackend(client)

    result = await backend.join_by_invite_link(invite_hash="AbCdEf123456")
    assert result.status == "already_member"
    assert result.already_member is True
    assert result.chat_id == 5555
    assert result.title == "Existing Group"


@pytest.mark.asyncio
async def test_telethon_invite_backend_join_handles_request_sent_and_direct_chat_invite_already() -> None:
    class InviteRequestSentError(Exception):
        message = "INVITE_REQUEST_SENT"

    client = _FakeTelethonClient(lambda _req: (_ for _ in ()).throw(InviteRequestSentError()))
    backend = TelethonInviteBackend(client)
    res = await backend.join_by_invite_link(invite_hash="AbCdEf123456")
    assert res.status == "join_request_sent"
    assert res.request_needed is True
    assert res.already_member is False

    class ChatInviteAlready:
        chat = type("Channel", (), {"id": 888, "title": "Direct Already"})()

    client2 = _FakeTelethonClient(lambda _req: ChatInviteAlready())
    backend2 = TelethonInviteBackend(client2)
    res2 = await backend2.join_by_invite_link(invite_hash="AbCdEf123456")
    assert res2.status == "already_member"
    assert res2.already_member is True
    assert res2.chat_id == 888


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
) -> FastAPI:
    app = FastAPI()
    app.state.config = SimpleNamespace(
        http=SimpleNamespace(bearer_token="secret-token"),
        telegram=SimpleNamespace(access=access),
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

    r = client.post(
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

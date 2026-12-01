"""Unit tests for the safe contacts domain, Telethon adapter, and HTTP router."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from telegram_assistant.contacts import (
    ContactAddResult,
    ContactDeleteResult,
    ContactInfo,
    TelethonContactsBackend,
    add_contact,
    delete_contacts,
    list_contacts,
    normalize_contact_user_ref,
)
from telegram_assistant.http_api.contacts import build_router
from telegram_assistant.worker.queue import FloodWaitError
from tests.test_dry_run_contract import assert_dry_run_envelope


class _FakeContactsBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_with: Exception | None = None

    def _check_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    async def list_contacts(self) -> list[ContactInfo]:
        self._check_fail()
        self.calls.append(("list", {}))
        return [
            ContactInfo(
                user_id=101,
                username="pool_worker_1",
                first_name="Pool",
                last_name="Worker",
                mutual=True,
            ),
            ContactInfo(
                user_id=102,
                username="pool_reserve_1",
                first_name="Reserve",
                mutual=False,
            ),
        ]

    async def add_contact(
        self,
        *,
        user_ref: str | int,
        first_name: str | None = None,
        last_name: str = "",
        add_phone_privacy_exception: bool = False,
    ) -> ContactAddResult:
        self._check_fail()
        self.calls.append(
            (
                "add",
                {
                    "user_ref": user_ref,
                    "first_name": first_name,
                    "last_name": last_name,
                    "add_phone_privacy_exception": add_phone_privacy_exception,
                },
            )
        )
        return ContactAddResult(
            user_id=101,
            username="pool_worker_1" if isinstance(user_ref, str) else None,
            first_name=first_name or "Pool",
            last_name=last_name,
            mutual=True,
            added=True,
        )

    async def delete_contacts(
        self, *, user_refs: Sequence[str | int]
    ) -> ContactDeleteResult:
        self._check_fail()
        self.calls.append(("delete", {"user_refs": list(user_refs)}))
        ids = [i + 100 for i in range(len(user_refs))]
        return ContactDeleteResult(
            deleted_user_ids=ids,
            requested_count=len(user_refs),
            deleted_count=len(ids),
        )


# ---------------------------------------------------------------------------
# User reference validation (anti-scraping enforcement)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("@alice_bot", "@alice_bot"),
        ("alice_bot", "@alice_bot"),
        (123456789, 123456789),
        ("123456789", 123456789),
    ],
)
def test_normalize_contact_user_ref_accepts_safe_refs(
    raw: str | int, expected: str | int
) -> None:
    assert normalize_contact_user_ref(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "+79991234567",
        "+1 (555) 010-9999",
        "",
        "   ",
        0,
        -100123456,
        "-100123456",
        True,
        "ab",
        "bad user!",
    ],
)
def test_normalize_contact_user_ref_rejects_phones_and_invalid(bad: Any) -> None:
    with pytest.raises(ValueError):
        normalize_contact_user_ref(bad)


# ---------------------------------------------------------------------------
# Service operations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_contacts_returns_safe_fields_without_phone() -> None:
    backend = _FakeContactsBackend()
    contacts = await list_contacts(backend=backend)
    assert len(contacts) == 2
    payload = contacts[0].to_dict()
    assert payload == {
        "user_id": 101,
        "username": "pool_worker_1",
        "first_name": "Pool",
        "last_name": "Worker",
        "mutual": True,
    }
    assert "phone" not in payload


@pytest.mark.asyncio
async def test_add_contact_rejects_phone_and_supports_dry_run() -> None:
    backend = _FakeContactsBackend()
    with pytest.raises(ValueError, match="phone numbers are not allowed"):
        await add_contact("+79991112233", backend=backend)
    assert backend.calls == []

    dry = await add_contact(
        "pool_worker_1",
        backend=backend,
        first_name="Pool",
        last_name="One",
        add_phone_privacy_exception=True,
        dry_run=True,
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry,
        command="contacts.add",
        resolved_keys=("user_ref", "first_name", "last_name"),
    )
    assert dry["resolved"]["user_ref"] == "@pool_worker_1"
    assert backend.calls == []

    added = await add_contact(
        "@pool_worker_1",
        backend=backend,
        first_name="Pool",
        last_name="One",
    )
    assert isinstance(added, ContactAddResult)
    assert added.added is True
    assert added.mutual is True
    assert backend.calls[0][0] == "add"


@pytest.mark.asyncio
async def test_delete_contacts_deduplicates_and_supports_dry_run() -> None:
    backend = _FakeContactsBackend()
    with pytest.raises(ValueError, match="at least one"):
        await delete_contacts([], backend=backend)

    with pytest.raises(ValueError, match="phone numbers"):
        await delete_contacts(["@alice_ok", "+79990001122"], backend=backend)

    dry = await delete_contacts(
        ["@Alice_Ok", "alice_ok", 555],
        backend=backend,
        dry_run=True,
    )
    assert isinstance(dry, dict)
    assert_dry_run_envelope(
        dry, command="contacts.delete", resolved_keys=("user_refs", "count")
    )
    assert dry["resolved"]["count"] == 2
    assert backend.calls == []

    res = await delete_contacts(["@Alice_Ok", "alice_ok", 555], backend=backend)
    assert isinstance(res, ContactDeleteResult)
    assert res.requested_count == 2
    assert res.deleted_count == 2


# ---------------------------------------------------------------------------
# TelethonContactsBackend tests (verifies AddContactRequest, NEVER ImportContacts)
# ---------------------------------------------------------------------------


class _FakeTelethonContactsClient:
    def __init__(self, handler: Any | None = None) -> None:
        self._handler = handler
        self.requests: list[Any] = []
        self.entity_is_channel = False

    async def get_entity(self, ref: Any) -> Any:
        if self.entity_is_channel:
            return type("Channel", (), {"id": 999, "title": "Not a User"})()
        return type(
            "User",
            (),
            {
                "id": 700,
                "username": "pool_acct",
                "first_name": "Pool",
                "last_name": "Account",
                "mutual_contact": True,
            },
        )()

    async def get_input_entity(self, entity: Any) -> Any:
        if self.entity_is_channel:
            return type("InputPeerChannel", (), {"channel_id": 999})()
        uid = getattr(entity, "id", None) or (entity if isinstance(entity, int) else 700)
        return type("InputPeerUser", (), {"user_id": int(uid), "access_hash": 123})()

    async def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        if self._handler is not None:
            return self._handler(request)
        name = type(request).__name__
        assert name != "ImportContactsRequest", "ImportContactsRequest must never be called"
        if name == "GetContactsRequest":
            c = type("Contact", (), {"user_id": 700, "mutual": True})()
            u = type(
                "User",
                (),
                {
                    "id": 700,
                    "username": "pool_acct",
                    "first_name": "Pool",
                    "last_name": "Account",
                    "phone": "+79990000000",
                    "mutual_contact": True,
                },
            )()
            return type("Contacts", (), {"contacts": [c], "users": [u]})()
        if name == "AddContactRequest":
            u = type("User", (), {"id": 700, "username": "pool_acct", "mutual_contact": True})()
            return type("Updates", (), {"users": [u]})()
        if name == "DeleteContactsRequest":
            return type("Updates", (), {})()
        raise AssertionError(f"unexpected request {name}")


@pytest.mark.asyncio
async def test_telethon_contacts_backend_uses_add_contact_not_import_contacts() -> None:
    client = _FakeTelethonContactsClient()
    backend = TelethonContactsBackend(client)

    listed = await backend.list_contacts()
    assert len(listed) == 1
    assert listed[0].user_id == 700
    assert listed[0].mutual is True
    assert "phone" not in listed[0].to_dict()

    added = await backend.add_contact(user_ref="@pool_acct", first_name=None, last_name="Team")
    assert added.user_id == 700
    assert added.first_name == "Pool"
    assert added.last_name == "Team"
    assert type(client.requests[-1]).__name__ == "AddContactRequest"
    assert client.requests[-1].phone == ""

    deleted = await backend.delete_contacts(user_refs=[700])
    assert deleted.deleted_user_ids == [700]
    assert type(client.requests[-1]).__name__ == "DeleteContactsRequest"


@pytest.mark.asyncio
async def test_telethon_contacts_backend_rejects_non_user_and_translates_flood_wait() -> None:
    client = _FakeTelethonContactsClient()
    client.entity_is_channel = True
    backend = TelethonContactsBackend(client)

    with pytest.raises(ValueError, match="did not resolve to a Telegram user"):
        await backend.add_contact(user_ref="@some_channel")

    class _FakeFlood(Exception):
        def __init__(self, seconds: int) -> None:
            super().__init__(f"FLOOD_WAIT_{seconds}")
            self.seconds = seconds

    _FakeFlood.__name__ = "FloodWaitError"
    flood_client = _FakeTelethonContactsClient(
        handler=lambda _req: (_ for _ in ()).throw(_FakeFlood(9))
    )
    flood_backend = TelethonContactsBackend(flood_client)
    with pytest.raises(FloodWaitError) as exc_info:
        await flood_backend.list_contacts()
    assert exc_info.value.seconds == 9.0


# ---------------------------------------------------------------------------
# Standalone FastAPI router tests (http_api/contacts.py)
# ---------------------------------------------------------------------------


def _build_contacts_app(backend: _FakeContactsBackend | None) -> FastAPI:
    app = FastAPI()
    app.state.config = SimpleNamespace(
        http=SimpleNamespace(bearer_token="secret-token"),
    )
    if backend is not None:
        app.state.contacts_backend_factory = lambda _req: backend
    app.include_router(build_router())
    return app


def test_contacts_http_router_endpoints_and_errors() -> None:
    backend = _FakeContactsBackend()
    client = TestClient(_build_contacts_app(backend))
    headers = {"Authorization": "Bearer secret-token"}

    assert client.get("/telegram/contacts").status_code == 401

    r = client.get("/telegram/contacts", headers=headers)
    assert r.status_code == 200
    assert r.json()["count"] == 2
    assert "phone" not in r.json()["contacts"][0]

    # Phone number rejected with 400
    r = client.post(
        "/telegram/contacts/add",
        headers=headers,
        json={"user_ref": "+79991112233"},
    )
    assert r.status_code == 400

    # Dry-run add
    r = client.post(
        "/telegram/contacts/add",
        headers=headers,
        json={"user_ref": "@pool_worker_1", "dry_run": True},
    )
    assert r.status_code == 200
    assert_dry_run_envelope(r.json(), command="contacts.add")

    # Live add + delete
    r = client.post(
        "/telegram/contacts/add",
        headers=headers,
        json={"user_ref": "@pool_worker_1", "first_name": "Pool"},
    )
    assert r.status_code == 200
    assert r.json()["added"] is True

    r = client.post(
        "/telegram/contacts/delete",
        headers=headers,
        json={"user_refs": ["@pool_worker_1"]},
    )
    assert r.status_code == 200
    assert r.json()["deleted_count"] == 1

    # FloodWait -> 429
    backend.fail_with = FloodWaitError(20.0)
    r = client.get("/telegram/contacts", headers=headers)
    assert r.status_code == 429
    assert r.headers["Retry-After"] == "20"

    # Unavailable -> 503
    no_backend_client = TestClient(_build_contacts_app(None))
    assert no_backend_client.get("/telegram/contacts", headers=headers).status_code == 503


def test_contacts_normalize_rejects_leading_zero_and_formatted_phones() -> None:
    from telegram_assistant.contacts.service import normalize_contact_user_ref

    assert normalize_contact_user_ref(1234567890) == 1234567890
    assert normalize_contact_user_ref("1234567890") == 1234567890
    assert normalize_contact_user_ref("alice_example") == "@alice_example"

    for bad in ("0079991234567", "012345", "8 (999) 123-45-67", "7-999-123-45-67", "+79991234567"):
        with pytest.raises(ValueError, match="phone numbers are not allowed"):
            normalize_contact_user_ref(bad)

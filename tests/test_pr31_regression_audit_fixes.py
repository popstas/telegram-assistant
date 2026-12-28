"""Regression tests for the PR #31 cross-module audit fixes."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from telegram_assistant.config import load_config, load_config_from_text
from telegram_assistant.groups import GroupCreateNeedsReview, GroupCreateRequest, create_group
from telegram_assistant.http_api.app import create_app
from telegram_assistant.http_api.groups import translate_safety_or_budget_error
from telegram_assistant.http_api.members import MemberRestrictBody
from telegram_assistant.messages import (
    PacedFloodWaitError,
    Pacer,
    SendMessageRequest,
    send_message,
)
from telegram_assistant.messages.telethon_backend import TelethonMessageBackend
from telegram_assistant.persistence import OperationStatus, OperationStore, RateGateStore
from telegram_assistant.plugins import PluginRegistry
from telegram_assistant.telegram_client.errors import (
    AccountFrozenError,
    BudgetExceededError,
)
from telegram_assistant.worker.queue import FloodWaitError

# ---------------------------------------------------------------------------
# 1. Pacer.run() must NOT burn hourly/daily budget on max_inline_wait_seconds 429
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pacer_inline_wait_rejection_never_consumes_budget(tmp_path: Path) -> None:
    db_path = tmp_path / "gate.db"
    store = RateGateStore(db_path)
    now = 1000.0

    async def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    pacer = Pacer(
        store,
        min_interval_seconds=5.0,
        max_inline_wait_seconds=10.0,
        hourly_limit=2,
        daily_limit=3,
        sleep=fake_sleep,
        clock=lambda: now,
    )

    # Gate is blocked for 60s (> 10s inline wait cap).
    store.block_until("group_create:acc1", now + 60.0)

    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        return "ok"

    # Repeated inline-wait rejections must NEVER insert into operation_budgets.
    for offset in (0.0, 5.0, 10.0, 15.0):
        now = 1000.0 + offset
        with pytest.raises(PacedFloodWaitError) as exc_info:
            await pacer.run("group_create:acc1", op)
        assert exc_info.value.attempts == 0
    assert calls == 0

    with sqlite3.connect(store._database_path) as conn:
        budget_rows = conn.execute("SELECT COUNT(*) FROM operation_budgets").fetchone()[0]
    assert budget_rows == 0

    # After cooldown expires, the full hourly=2 quota is still available.
    now = 1065.0
    assert await pacer.run("group_create:acc1", op) == "ok"
    assert await pacer.run("group_create:acc1", op) == "ok"
    assert calls == 2

    # 3rd call hits hourly_limit=2 BEFORE advancing the rate_gate slot.
    peek_before = store.peek("group_create:acc1")
    with pytest.raises(BudgetExceededError) as budget_exc:
        await pacer.run("group_create:acc1", op)
    assert budget_exc.value.window == "hourly"
    assert store.peek("group_create:acc1") == peek_before


# ---------------------------------------------------------------------------
# 2. MemberRestrictBody rejects unknown bare fields (e.g. send_messages) with 422
# ---------------------------------------------------------------------------


def test_member_restrict_body_forbids_unknown_bare_fields(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        MemberRestrictBody(chat_id=-1001, user="@u1", send_messages=False)  # type: ignore[call-arg]

    cfg = load_config_from_text(minimal_config_yaml)
    called: list[Any] = []

    class _Backend:
        async def restrict_member(self, **kwargs: Any) -> None:
            called.append(kwargs)

    app = create_app(
        cfg,
        database_path=tmp_path / "m.db",
        member_backend_factory=lambda _r: _Backend(),
    )
    client = TestClient(app)
    resp = client.post(
        "/telegram/members/restrict",
        headers={"Authorization": f"Bearer {cfg.http.bearer_token}"},
        json={"chat_id": -1001, "user": "@u1", "send_messages": False},
    )
    assert resp.status_code == 422
    assert called == []


# ---------------------------------------------------------------------------
# 3. Quarantine middleware & MCP checks + Retry-After on any AccountSafetyError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_quarantine_http_allows_readonly_post_and_dry_run_and_mcp_blocks(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    raw["telegram"]["download_root"] = str(dl_dir)
    raw["mcp"] = {
        "enabled": True,
        "server_url": "https://tg.example.test/mcp",
        "issuer_url": "https://tg.example.test",
        "google_client_id": "cid",
        "google_client_secret": "csec",
        "allowed_emails": ["owner@example.test"],
        "allowed_redirect_hosts": ["client.example"],
        "signing_secret": "local-token-signing-secret-with-32-chars",
    }
    cfg = load_config_from_text(yaml.safe_dump(raw))
    db_path = tmp_path / "q.db"

    from telegram_assistant.messages.media_download import DownloadedMedia, MediaInfo

    class _FakeBackends:
        async def check_invite_link(self, *, invite_hash: str) -> Any:
            return SimpleNamespace(
                invite_hash=invite_hash,
                title="Test",
                is_chat=True,
                is_channel=False,
                is_broadcast=False,
                is_public=False,
                is_request_needed=False,
                participants_count=5,
                to_dict=lambda: {"invite_hash": invite_hash, "valid": True},
            )

        async def probe_media(self, *, chat_id: int, message_id: int) -> MediaInfo:
            return MediaInfo(filename="a.jpg", size=10, mime="image/jpeg")

        async def download_media(
            self, *, chat_id: int, message_id: int, target_path: str
        ) -> DownloadedMedia:
            Path(target_path).write_bytes(b"0123456789")
            return DownloadedMedia(path=target_path, size=10, mime="image/jpeg")

        async def transcribe_audio(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                to_dict=lambda: {"text": "hello", "pending": False}
            )

        async def restrict_member(self, **kwargs: Any) -> None:
            return None

        async def demote_admin(self, **kwargs: Any) -> None:
            return None

        async def edit_about(self, **kwargs: Any) -> None:
            return None

    fake = _FakeBackends()
    fake_client = SimpleNamespace(
        is_user_authorized=lambda: asyncio.sleep(0, result=True),
    )

    class _Mgr:
        is_connected = True

        async def get_client(self) -> Any:
            return fake_client

        def record_authorized(self, _ok: bool) -> None:
            return None

    app = create_app(
        cfg,
        session_manager=_Mgr(),  # type: ignore[arg-type]
        database_path=db_path,
        invite_backend_factory=lambda _r: fake,
        download_backend_factory=lambda _r: fake,
        member_backend_factory=lambda _r: fake,
        chat_manage_backend_factory=lambda _r: fake,
    )
    app.state.message_extras_backend = fake
    app.state.rate_gate_store.record_quarantine("default", "account_frozen", time.time() + 600)

    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Read-only POST paths must succeed even when quarantined
        r_check = await client.post(
            "/telegram/invites/check",
            headers=hdr,
            json={"link_or_hash": "https://t.me/+abcdefghij"},
        )
        assert r_check.status_code == 200, r_check.text

        r_dl = await client.post(
            "/telegram/messages/download",
            headers=hdr,
            json={"telegram_chat_id": -1001, "message_id": 5, "dry_run": False},
        )
        assert r_dl.status_code == 200, r_dl.text

        r_tr = await client.post(
            "/telegram/messages/transcribe",
            headers=hdr,
            json={"telegram_chat_id": -1001, "message_id": 5},
        )
        assert r_tr.status_code == 200, r_tr.text

        # dry_run: true must bypass quarantine and replay body properly
        r_dry = await client.post(
            "/telegram/members/demote",
            headers=hdr,
            json={"chat_id": -1001, "user": "@u1", "dry_run": True},
        )
        assert r_dry.status_code == 200, r_dry.text
        assert r_dry.json()["dry_run"] is True

        # Non-dry-run mutation must be rejected with 503 account_quarantined
        r_live = await client.post(
            "/telegram/members/demote",
            headers=hdr,
            json={"chat_id": -1001, "user": "@u1", "dry_run": False},
        )
        assert r_live.status_code == 503
        assert r_live.json()["error"] == "account_quarantined"

    # MCP blocks quarantined non-dry-run mutations across domains (chats, etc.)
    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None
    with pytest.raises(Exception, match="account_quarantined") as mcp_exc:
        await fastmcp.call_tool(
            "telegram_chats_edit_about",
            {"chat_id": -1001, "about": "new about"},
        )
    assert '"status": 503' in str(mcp_exc.value)

    # MCP dry_run=True is allowed while quarantined
    dry_res = await fastmcp.call_tool(
        "telegram_chats_edit_about",
        {"chat_id": -1001, "about": "new about", "dry_run": True},
    )
    assert dry_res is not None

    # translate_safety_or_budget_error attaches Retry-After on ANY AccountSafetyError
    frozen = AccountFrozenError("frozen", account_id="acc1", quarantine_seconds=3600)
    http_exc = translate_safety_or_budget_error(frozen)
    assert http_exc is not None
    assert http_exc.status_code == 503
    assert http_exc.headers == {"Retry-After": "3600"}


# ---------------------------------------------------------------------------
# 4 & 5. Backfill member pacer, 429 + ceil Retry-After, MCP 429, side_effect_state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_backfill_uses_member_pacer_and_surfaces_429_ceil_and_side_effect_state(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["group_create_min_interval_seconds"] = 300.0
    raw["telegram"]["invite_min_interval_seconds"] = 5.0
    raw["telegram"]["invite_daily_limit"] = 50
    raw["telegram"]["reserve_admins"] = ["@reserve_admin"]
    raw["telegram"]["reserve_members"] = ["@helper_bot"]
    raw["mcp"] = {
        "enabled": True,
        "server_url": "https://tg.example.test/mcp",
        "issuer_url": "https://tg.example.test",
        "google_client_id": "cid",
        "google_client_secret": "csec",
        "allowed_emails": ["owner@example.test"],
        "allowed_redirect_hosts": ["client.example"],
        "signing_secret": "local-token-signing-secret-with-32-chars",
    }
    cfg = load_config_from_text(yaml.safe_dump(raw))

    captured_pacers: list[Pacer] = []
    orig_run = Pacer.run

    async def _recording_run(self: Pacer, key: str, op: Any) -> Any:
        captured_pacers.append(self)
        return await orig_run(self, key, op)

    monkeypatch.setattr(Pacer, "run", _recording_run)

    class _GroupAndMemberBackend:
        async def chat_exists(self, *, chat_id: int) -> bool:
            return True

        async def get_participant(self, *, chat_id: int, user: str) -> Any:
            return None

        async def add_member(self, *, chat_id: int, user: str) -> None:
            return None

        async def promote_admin(self, *, chat_id: int, user: str, **kwargs: Any) -> None:
            return None

        async def rename_group(self, *, chat_id: int, new_title: str) -> None:
            raise FloodWaitError(4.2)

    backend = _GroupAndMemberBackend()
    app = create_app(
        cfg,
        database_path=tmp_path / "bf.db",
        group_backend_factory=lambda _r: backend,
        member_list_backend_factory=lambda _r: backend,
    )
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_ba = await client.post(
            "/telegram/groups/backfill-admins",
            headers=hdr,
            json={"chat_ids": [-1001], "step_delay_seconds": 0.0},
        )
        assert r_ba.status_code == 200, r_ba.text
        assert captured_pacers[-1]._min_interval == pytest.approx(5.0)
        assert captured_pacers[-1]._daily_limit == 50
        assert captured_pacers[-1]._max_inline_wait == pytest.approx(10.0)

        # Clear gate so next backfill doesn't wait 5s inline
        with sqlite3.connect(app.state.rate_gate_store._database_path) as conn:
            conn.execute("DELETE FROM rate_gate")
            conn.commit()

        r_bb = await client.post(
            "/telegram/groups/backfill-bots",
            headers=hdr,
            json={"chat_ids": [-1002], "step_delay_seconds": 0.0},
        )
        assert r_bb.status_code == 200, r_bb.text
        assert captured_pacers[-1]._min_interval == pytest.approx(5.0)

    # MCP backfill-admins & backfill-bots also use member pacer (5.0s, not 300.0s)
    with sqlite3.connect(app.state.rate_gate_store._database_path) as conn:
        conn.execute("DELETE FROM rate_gate")
        conn.commit()
    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None
    await fastmcp.call_tool(
        "telegram_groups_backfill_admins", {"chat_ids": [-1003], "step_delay_seconds": 0.0}
    )
    assert captured_pacers[-1]._min_interval == pytest.approx(5.0)

    # MCP FloodWaitError -> 429 rate_limited with retry_after_seconds (domain FloodWaitError)
    class _FloodPinBackend:
        async def pin_message(self, **_kw: Any) -> None:
            raise FloodWaitError(12.2)

        async def unpin_message(self, **_kw: Any) -> None:
            raise FloodWaitError(12.2)

    app.state.pin_backend_factory = lambda _r: _FloodPinBackend()
    with pytest.raises(Exception) as fw_exc:
        await fastmcp.call_tool(
            "telegram_messages_pin", {"telegram_chat_id": -1001, "message_id": 5}
        )
    payload = json.loads(str(fw_exc.value).split(": ", 1)[1])
    assert payload["error"] == "rate_limited"
    assert payload["status"] == 429
    # pin pacer margin is 5.0 -> 12.2 + 5.0 = 17.2
    assert payload["detail"]["retry_after_seconds"] == pytest.approx(17.2)

    # HTTP stories FloodWaitError -> 429 + ceil Retry-After + retry_after_seconds
    class _FloodStories:
        async def list_stories(self, *, peer_id: int | None = None) -> list[Any]:
            raise FloodWaitError(12.2)

    app.state.stories_backend = _FloodStories()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_st = await client.get("/telegram/stories", headers=hdr)
        assert r_st.status_code == 429
        assert r_st.headers["Retry-After"] == "13"
        assert r_st.json()["detail"]["retry_after_seconds"] == pytest.approx(12.2)

    # side_effect_state: creating RPC FloodWaitError deletes op (429 retryable),
    # while post-creation PacedFloodWaitError(attempts=0) marks needs_review with chat_id
    store = OperationStore(tmp_path / "se.db")

    class _PreCreatePacedFloodGroupBackend:
        async def create_supergroup(self, **kwargs: Any) -> int:
            raise PacedFloodWaitError(10.0, retry_after_seconds=15.0, attempts=0)

    with pytest.raises(PacedFloodWaitError):
        await create_group(
            backend=_PreCreatePacedFloodGroupBackend(),  # type: ignore[arg-type]
            folder_backend=None,
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(title="SE", external_ref=9001, skip_folder=True),
        )
    assert store.find_by_idempotency_key("group_create:external_ref=9001") is None

    class _PostCreatePacedFloodGroupBackend:
        async def create_supergroup(self, **kwargs: Any) -> int:
            return -1009002

        async def enable_forum(self, *, chat_id: int) -> None:
            raise PacedFloodWaitError(10.0, retry_after_seconds=15.0, attempts=0)

    with pytest.raises(GroupCreateNeedsReview):
        await create_group(
            backend=_PostCreatePacedFloodGroupBackend(),  # type: ignore[arg-type]
            folder_backend=None,
            store=store,
            config=cfg.telegram,
            plugins=PluginRegistry(),
            request=GroupCreateRequest(
                title="SE2", external_ref=9002, enable_topics=True, skip_folder=True
            ),
        )
    op = store.find_by_idempotency_key("group_create:external_ref=9002")
    assert op is not None
    assert op.status is OperationStatus.NEEDS_REVIEW
    assert op.result_payload == {"telegram_chat_id": -1009002, "partial": True}

    class _SendRpcPacedFloodMsgBackend:
        async def send_message(self, **kwargs: Any) -> int:
            raise PacedFloodWaitError(10.0, retry_after_seconds=15.0, attempts=0)

    with pytest.raises(PacedFloodWaitError):
        await send_message(
            backend=_SendRpcPacedFloodMsgBackend(),  # type: ignore[arg-type]
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="hi", operation_id="op-se-msg"
            ),
        )
    assert (
        store.find_by_idempotency_key("message_send:chat=-1001:topic=-:id=op-se-msg")
        is None
    )


# ---------------------------------------------------------------------------
# 6. Single-account lifespan drains background_tasks BEFORE disconnect()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_account_lifespan_drains_background_tasks_before_disconnect(
    minimal_config_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_assistant.http_api import app as app_mod

    events: list[str] = []

    class _FakeManager:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def get_client(self) -> Any:
            return SimpleNamespace(
                is_user_authorized=lambda: asyncio.sleep(0, result=True),
            )

        async def disconnect(self) -> None:
            events.append("disconnect")

    monkeypatch.setattr(app_mod, "TelethonSessionManager", _FakeManager)
    cfg = load_config_from_text(minimal_config_yaml)
    app = create_app(cfg, database_path=tmp_path / "life.db")

    async def _bg_worker() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append("bg_cancelled")
            raise

    async with app.router.lifespan_context(app):
        task = asyncio.create_task(_bg_worker())
        app.state.background_tasks.add(task)
        await asyncio.sleep(0)

    assert events == ["bg_cancelled", "disconnect"]


# ---------------------------------------------------------------------------
# 7. _parse_caption parse_mode, force_document+spoiler, invert_media non-file, entity="me" stories
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telethon_backend_spoiler_invert_media_and_parse_mode_edge_cases(
    tmp_path: Path,
) -> None:
    from telethon.tl import functions, types

    doc_path = tmp_path / "sample.bin"
    doc_path.write_bytes(b"binary-content")

    sent_requests: list[Any] = []

    class _FakeClient:
        parse_mode = "md"

        async def get_input_entity(self, peer: Any) -> Any:
            return types.InputPeerChannel(channel_id=abs(int(peer)), access_hash=1)

        async def upload_file(self, path: Any, **kwargs: Any) -> Any:
            return types.InputFile(id=1, parts=1, name=Path(str(path)).name, md5_checksum="")

        async def _parse_message_text(self, text: str, parse_mode: str) -> tuple[str, list[Any]]:
            return f"PARSED[{parse_mode}]:{text}", [types.MessageEntityBold(offset=0, length=4)]

        async def _file_to_media(self, file: Any, **kwargs: Any) -> tuple[Any, Any, bool]:
            return None, types.InputMediaDocumentExternal(url=str(file)), False

        async def send_file(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("send_file should not be used when force_document+spoiler")

        async def __call__(self, req: Any) -> Any:
            sent_requests.append(req)
            return types.UpdateShortSentMessage(
                id=777, pts=1, pts_count=1, date=1700000000, out=True
            )

    backend = TelethonMessageBackend(_FakeClient())

    # 1) _parse_caption inherits client.parse_mode when parse_mode is None
    parsed_text, entities = await backend._parse_caption("**bold**", None)
    assert parsed_text == "PARSED[md]:**bold**"
    assert entities is not None and len(entities) == 1

    # 2) single file with force_document=True + spoiler=True routes via SendMediaRequest keeping spoiler
    msg_id = await backend.send_message(
        chat_id=-1001,
        text="**doc**",
        files=(str(doc_path),),
        force_document=True,
        spoiler=True,
    )
    assert msg_id == 777
    req1 = sent_requests[-1]
    assert isinstance(req1, functions.messages.SendMediaRequest)
    assert req1.media.force_file is True
    assert req1.media.spoiler is True
    assert req1.message == "PARSED[md]:**doc**"

    # 3) invert_media=True + voice_note=True + non-file URL falls back to _file_to_media
    msg_id2 = await backend.send_message(
        chat_id=-1001,
        text="voice",
        files=("https://example.test/voice.ogg",),
        voice_note=True,
        invert_media=True,
    )
    assert msg_id2 == 777
    req2 = sent_requests[-1]
    assert isinstance(req2, functions.messages.SendMediaRequest)
    assert isinstance(req2.media, types.InputMediaDocumentExternal)
    assert req2.invert_media is True


def test_mcp_stories_entity_me_and_self_uid_require_admin_scope(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    raw = yaml.safe_load(minimal_config_yaml)
    raw["mcp"] = {
        "enabled": True,
        "server_url": "https://tg.example.test/mcp",
        "issuer_url": "https://tg.example.test",
        "google_client_id": "cid",
        "google_client_secret": "csec",
        "allowed_emails": ["owner@example.test"],
        "allowed_redirect_hosts": ["client.example"],
        "signing_secret": "local-token-signing-secret-with-32-chars",
    }
    cfg = load_config_from_text(yaml.safe_dump(raw))

    class _FakeStoriesClient:
        async def is_user_authorized(self) -> bool:
            return True

        async def get_me(self) -> Any:
            return SimpleNamespace(id=555001, username="myself")

        async def get_entity(self, ref: Any) -> Any:
            if ref in ("@myself", 555001, "555001"):
                return SimpleNamespace(id=555001, username="myself")
            return SimpleNamespace(id=-1001, title="Channel")

        async def get_input_entity(self, ref: Any) -> Any:
            return ref

        async def upload_file(self, path: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(id=1)

        async def __call__(self, req: Any) -> Any:
            return SimpleNamespace(updates=[SimpleNamespace(story=SimpleNamespace(id=10))])

    fake_stories_client = _FakeStoriesClient()
    app = create_app(
        cfg,
        database_path=tmp_path / "st.db",
        session_manager=SimpleNamespace(
            _client=fake_stories_client,
            get_client=lambda: asyncio.sleep(0, result=fake_stories_client),
        ),  # type: ignore[arg-type]
    )
    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None
    b64_jpg = base64.b64encode(b"\xff\xd8\xff\xe0").decode("ascii")
    non_admin = AuthenticatedUser(
        AccessToken(token="t", client_id="c", scopes=["telegram:read", "telegram:write"])
    )

    async def _run() -> None:
        tok = auth_context_var.set(non_admin)
        try:
            for ref_args in (
                {"entity": "me"},
                {"entity": "SELF"},
                {"telegram_chat_id": 555001},
                {"entity": "@myself"},
            ):
                with pytest.raises(Exception, match="insufficient_scope"):
                    await fastmcp.call_tool(
                        "telegram_stories_send",
                        {"file_base64": b64_jpg, "filename": "s.jpg", **ref_args},
                    )
                with pytest.raises(Exception, match="insufficient_scope"):
                    await fastmcp.call_tool(
                        "telegram_stories_delete",
                        {"story_ids": [1], **ref_args},
                    )
        finally:
            auth_context_var.reset(tok)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Dynamic sibling protection + bulk_remove null-safety + safe template values
# ---------------------------------------------------------------------------


def test_dynamic_sibling_protection_and_safe_template_defaults(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    db_path = tmp_path / "dyn.db"
    cfg = load_config_from_text(minimal_config_yaml)

    class _NoopMemberBackend:
        async def ban_member(self, **kwargs: Any) -> None:
            return None

        async def unban_member(self, **kwargs: Any) -> None:
            return None

    app = create_app(
        cfg,
        database_path=db_path,
        member_backend_factory=lambda _r: _NoopMemberBackend(),
    )
    # Record a sibling identity AFTER create_app() has finished initializing state!
    app.state.rate_gate_store.record_account_identity(
        "sibling_acc", user_id=999001, username="later_sibling"
    )
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {cfg.http.bearer_token}"}
    r = client.post(
        "/telegram/groups/-1001/members/bulk-remove",
        headers=hdr,
        json={"items": [{"user": "@Later_Sibling"}]},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "protected_accounts"

    # bulk_remove with config.telegram=None and plugin_registry=None still protects extra_protected
    from telegram_assistant.http_api.members import _protected_users_for_request

    assert "@extra_service_bot" not in _protected_users_for_request(
        SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config=None)))  # type: ignore[arg-type]
    )
    assert "@extra_service_bot" in _protected_users_for_request(
        SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    config=None,
                    plugin_registry=None,
                    extra_protected_accounts={"@extra_service_bot"},
                )
            )
        )  # type: ignore[arg-type]
    )
    app.state.config = SimpleNamespace(http=cfg.http)
    app.state.plugin_registry = None
    app.state.extra_protected_accounts = {"@extra_service_bot"}
    r_noconfig = client.post(
        "/telegram/groups/-1001/members/bulk-remove",
        headers=hdr,
        json={"items": [{"user": "@extra_service_bot"}]},
    )
    assert r_noconfig.status_code == 409
    assert r_noconfig.json()["detail"]["error"] == "protected_accounts"

    # Safe templates have realistic 60s / 5 / 20 / 5s / 50 defaults
    docs_dir = Path(__file__).resolve().parent.parent / "docs"
    for name in ("config.safe-2account.example.yml", "config.safe-multiaccount.example.yml"):
        tmpl = load_config(docs_dir / name)
        assert tmpl.telegram.group_create_min_interval_seconds == 60.0
        assert tmpl.telegram.group_create_hourly_limit == 5
        assert tmpl.telegram.group_create_daily_limit == 20
        assert tmpl.telegram.invite_min_interval_seconds == 5.0
        assert tmpl.telegram.invite_daily_limit == 50
        assert tmpl.telegram.http_max_inline_wait_seconds == 10.0


def test_http_max_inline_wait_seconds_configurable_across_all_http_pacers(
    minimal_config_yaml: str, tmp_path: Path
) -> None:
    from telegram_assistant.http_api.chats import _build_ttl_pacer
    from telegram_assistant.http_api.groups import _build_group_pacer
    from telegram_assistant.http_api.invites import _build_invite_pacer
    from telegram_assistant.http_api.members import _build_member_pacer
    from telegram_assistant.http_api.messages import _build_pin_pacer

    for target_wait in (2.5, 0.0):
        raw = yaml.safe_load(minimal_config_yaml)
        raw["telegram"].update(
            {
                "group_create_min_interval_seconds": 60.0,
                "invite_min_interval_seconds": 5.0,
                "ttl_min_interval_seconds": 5.0,
                "http_max_inline_wait_seconds": target_wait,
            }
        )
        cfg = load_config_from_text(yaml.safe_dump(raw))
        req = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    config=cfg,
                    rate_gate_store=RateGateStore(tmp_path / f"gate_{target_wait}.db"),
                )
            )
        )
        for builder in (
            _build_group_pacer,
            _build_member_pacer,
            _build_invite_pacer,
            _build_ttl_pacer,
            _build_pin_pacer,
        ):
            pacer = builder(req)  # type: ignore[arg-type]
            assert pacer is not None
            assert pacer._max_inline_wait == target_wait

"""Comprehensive tests for extended messages send options, messages extras, profile editing, and stories."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from telethon.tl import functions, types

from telegram_assistant.access import AccessDenied, Authorizer
from telegram_assistant.account_operations import (
    delete_profile_photo,
    set_profile_photo,
    update_profile,
)
from telegram_assistant.config import load_config_from_text
from telegram_assistant.config.models import (
    AccessConfig,
    AccessRule,
    AppConfig,
)
from telegram_assistant.http_api.app import create_app
from telegram_assistant.messages import (
    SendMessageRequest,
    TelethonMessageExtrasBackend,
    TranscriptionUnavailableError,
    delete_scheduled_messages,
    list_scheduled_messages,
    mark_messages_read,
    normalize_parse_mode,
    send_contact,
    send_location,
    send_message,
    send_poll,
    send_sticker,
    transcribe_audio,
)
from telegram_assistant.messages.telethon_backend import TelethonMessageBackend
from telegram_assistant.persistence.store import OperationStore
from telegram_assistant.stories import (
    TelethonStoriesBackend,
    delete_stories,
    list_stories,
    send_story,
)


def _allow_all_authorizer() -> Authorizer:
    return Authorizer(
        AccessConfig(
            rules=[
                AccessRule(all=True, permission="read"),
                AccessRule(all=True, permission="write"),
                AccessRule(all=True, permission="delete"),
            ]
        )
    )


def _read_only_authorizer() -> Authorizer:
    return Authorizer(
        AccessConfig(rules=[AccessRule(all=True, permission="read")])
    )


def _test_config(tmp_path: Path) -> AppConfig:
    session_path = (tmp_path / "test.session").as_posix()
    return load_config_from_text(
        f"""
telegram:
  api_id: 12345
  api_hash: test-api-hash
  session_path: "{session_path}"
  default_chat_folder:
    folder_name: Clients
  access:
    rules:
      - all: true
        permission: read
      - all: true
        permission: write
      - all: true
        permission: delete
http:
  host: 127.0.0.1
  port: 8000
  bearer_token: test-token-123456
mcp:
  enabled: true
  server_url: "https://mcp.example.test/mcp"
  issuer_url: "https://mcp.example.test"
  google_client_id: "google-client-id"
  google_client_secret: "google-client-secret"
  allowed_emails:
    - "owner@example.test"
  allowed_redirect_hosts:
    - "client.example"
  signing_secret: "local-token-signing-secret-with-32-chars"
"""
    )


class _RecordingBackend:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> int:
        self.calls.append(kwargs)
        return 777


class _FakeTelethonClient:
    def __init__(self) -> None:
        self.sent_messages: list[tuple[Any, Any, dict[str, Any]]] = []
        self.sent_files: list[tuple[Any, Any, dict[str, Any]]] = []
        self.rpc_calls: list[Any] = []
        self.read_acks: list[tuple[Any, dict[str, Any]]] = []
        self.uploaded: list[str] = []
        self.next_rpc_result: Any = None
        self.rpc_error: Exception | None = None

    async def is_user_authorized(self) -> bool:
        return True

    async def get_me(self) -> Any:
        return SimpleNamespace(id=42, username="demo_user", first_name="Alex", last_name="Ops")

    async def get_input_entity(self, peer: Any) -> Any:
        return types.InputPeerChannel(channel_id=abs(int(peer)) if isinstance(peer, int) else 1, access_hash=1)

    async def upload_file(self, path: Any, **kwargs: Any) -> Any:
        self.uploaded.append(str(path))
        return types.InputFile(id=1, parts=1, name=Path(str(path)).name, md5_checksum="")

    async def send_message(self, entity: Any, text: str, **kwargs: Any) -> Any:
        self.sent_messages.append((entity, text, kwargs))
        return SimpleNamespace(id=101)

    async def send_file(self, entity: Any, file: Any, **kwargs: Any) -> Any:
        self.sent_files.append((entity, file, kwargs))
        return SimpleNamespace(id=202)

    async def send_read_acknowledge(self, entity: Any, **kwargs: Any) -> bool:
        self.read_acks.append((entity, kwargs))
        return True

    async def __call__(self, req: Any) -> Any:
        self.rpc_calls.append(req)
        if self.rpc_error is not None:
            raise self.rpc_error
        if callable(self.next_rpc_result):
            return self.next_rpc_result(req)
        return self.next_rpc_result


# ---------------------------------------------------------------------------
# 1. Extended messages send options (domain + Telethon backend)
# ---------------------------------------------------------------------------


def test_normalize_parse_mode() -> None:
    assert normalize_parse_mode(None) is None
    assert normalize_parse_mode("plain") == "plain"
    assert normalize_parse_mode("md") == "md"
    assert normalize_parse_mode("MARKDOWN") == "md"
    assert normalize_parse_mode("html") == "html"
    with pytest.raises(ValueError, match="unsupported parse_mode"):
        normalize_parse_mode("rst")


async def test_send_message_forwards_new_options_only_when_non_default(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "ops.db")
    backend = _RecordingBackend()

    # Plain default send passes no extra kwargs (backwards compatible)
    await send_message(
        backend=backend,
        store=store,
        request=SendMessageRequest(telegram_chat_id=-1001, text="hello"),
        authorizer=_allow_all_authorizer(),
    )
    assert backend.calls[-1] == {
        "chat_id": -1001,
        "text": "hello",
        "topic_id": None,
    }

    # Text with parse_mode, silent, link_preview=False
    await send_message(
        backend=backend,
        store=store,
        request=SendMessageRequest(
            telegram_chat_id=-1001,
            text="**bold**",
            parse_mode="markdown",
            silent=True,
            link_preview=False,
        ),
        authorizer=_allow_all_authorizer(),
    )
    assert backend.calls[-1]["parse_mode"] == "md"
    assert backend.calls[-1]["silent"] is True
    assert backend.calls[-1]["link_preview"] is False

    # Voice note validation
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"OggS\x00\x02")
    await send_message(
        backend=backend,
        store=store,
        request=SendMessageRequest(
            telegram_chat_id=-1001,
            text="",
            files=(str(audio),),
            voice_note=True,
            silent=True,
        ),
        authorizer=_allow_all_authorizer(),
    )
    assert backend.calls[-1]["voice_note"] is True
    assert backend.calls[-1]["silent"] is True


async def test_send_message_option_validation_rejects_conflicts(tmp_path: Path) -> None:
    store = OperationStore(tmp_path / "ops.db")
    backend = _RecordingBackend()
    f1 = tmp_path / "a.ogg"
    f2 = tmp_path / "b.ogg"
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")

    with pytest.raises(ValueError, match="mutually exclusive"):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="", files=(str(f1),), voice_note=True, video_note=True
            ),
        )
    with pytest.raises(ValueError, match="exactly one attachment"):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="", files=(str(f1), str(f2)), voice_note=True
            ),
        )
    with pytest.raises(ValueError, match="spoiler cannot be combined with voice_note"):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="", files=(str(f1),), voice_note=True, spoiler=True
            ),
        )
    with pytest.raises(ValueError, match="parse_mode cannot be combined with rich_markdown"):
        await send_message(
            backend=backend,
            store=store,
            request=SendMessageRequest(
                telegram_chat_id=-1001, text="", rich_markdown="# Title", parse_mode="html"
            ),
        )


async def test_telethon_backend_voice_video_note_spoiler_and_parse_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from telegram_assistant.messages import media_probe

    monkeypatch.setattr(media_probe, "probe_media", lambda p: SimpleNamespace(duration=4.2, width=384, height=384, has_cover_art=False))
    monkeypatch.setattr(media_probe, "extract_thumbnail", lambda p, duration=0.0: None)

    client = _FakeTelethonClient()
    backend = TelethonMessageBackend(client)

    # Voice note (.ogg -> DocumentAttributeAudio(voice=True))
    ogg = tmp_path / "voice.ogg"
    ogg.write_bytes(b"OggS")
    await backend.send_message(chat_id=-1001, text="", files=(str(ogg),), voice_note=True, silent=True)
    _, media, kwargs = client.sent_files[-1]
    assert isinstance(media, types.InputMediaUploadedDocument)
    assert isinstance(media.attributes[0], types.DocumentAttributeAudio)
    assert media.attributes[0].voice is True
    assert media.attributes[0].duration == 4
    assert kwargs["voice_note"] is True
    assert kwargs["silent"] is True

    # Video note with spoiler
    mp4 = tmp_path / "circle.mp4"
    mp4.write_bytes(b"mp4")
    await backend.send_message(chat_id=-1001, text="", files=(str(mp4),), video_note=True, spoiler=True)
    _, media, kwargs = client.sent_files[-1]
    assert isinstance(media, types.InputMediaUploadedDocument)
    assert media.spoiler is True
    assert media.attributes[0].round_message is True
    assert kwargs["video_note"] is True

    # Single photo with spoiler (no invert_media): passed as single InputMedia, NOT a list!
    jpg = tmp_path / "pic.jpg"
    jpg.write_bytes(b"\xff\xd8\xff")
    await backend.send_message(
        chat_id=-1001,
        text="hidden",
        files=(str(jpg),),
        spoiler=True,
    )
    _, single_media, kwargs = client.sent_files[-1]
    assert isinstance(single_media, types.InputMediaUploadedPhoto)
    assert single_media.spoiler is True

    # Photo with spoiler + invert_media + parse_mode uses SendMediaRequest directly
    client.next_rpc_result = lambda req: types.Updates(
        updates=[types.UpdateMessageID(id=303, random_id=req.random_id)],
        users=[],
        chats=[],
        date=datetime.now(UTC),
        seq=0,
    )
    msg_id = await backend.send_message(
        chat_id=-1001,
        text="<b>top</b>",
        files=(str(jpg),),
        spoiler=True,
        invert_media=True,
        parse_mode="html",
    )
    assert msg_id == 303
    send_media_req = client.rpc_calls[-1]
    assert isinstance(send_media_req, functions.messages.SendMediaRequest)
    assert isinstance(send_media_req.media, types.InputMediaUploadedPhoto)
    assert send_media_req.media.spoiler is True
    assert send_media_req.invert_media is True
    assert send_media_req.message == "top"
    assert send_media_req.entities == [types.MessageEntityBold(offset=0, length=3)]
    assert bytes(send_media_req)  # real Telethon 1.46 TL serialization

    # Album with spoiler + invert_media uses UploadMediaRequest + SendMultiMediaRequest
    jpg2 = tmp_path / "pic2.jpg"
    jpg2.write_bytes(b"\xff\xd8\xff\xe0")

    def _album_rpc(req: Any) -> Any:
        if isinstance(req, functions.messages.UploadMediaRequest):
            return types.MessageMediaPhoto(
                photo=types.Photo(
                    id=500 + len(client.rpc_calls),
                    access_hash=1,
                    file_reference=b"ref",
                    date=datetime.now(UTC),
                    sizes=[],
                    dc_id=1,
                )
            )
        if isinstance(req, functions.messages.SendMultiMediaRequest):
            return types.Updates(
                updates=[
                    types.UpdateMessageID(id=400 + i, random_id=item.random_id)
                    for i, item in enumerate(req.multi_media)
                ],
                users=[],
                chats=[],
                date=datetime.now(UTC),
                seq=0,
            )
        raise AssertionError(f"unexpected rpc {type(req).__name__}")

    client.next_rpc_result = _album_rpc
    album_ids = await backend.send_message(
        chat_id=-1001,
        text="**album**",
        files=(str(jpg), str(jpg2)),
        spoiler=True,
        invert_media=True,
        parse_mode="md",
    )
    assert album_ids == [400, 401]
    multi_req = client.rpc_calls[-1]
    assert isinstance(multi_req, functions.messages.SendMultiMediaRequest)
    assert multi_req.invert_media is True
    assert len(multi_req.multi_media) == 2
    assert all(isinstance(it.media, types.InputMediaPhoto) and it.media.spoiler is True for it in multi_req.multi_media)
    assert multi_req.multi_media[0].message == "album"
    assert multi_req.multi_media[0].entities == [types.MessageEntityBold(offset=0, length=5)]
    assert multi_req.multi_media[1].message == ""
    assert bytes(multi_req)  # real Telethon 1.46 TL serialization
    client.next_rpc_result = None

    # Force document passes raw path + force_document=True
    mp3 = tmp_path / "track.mp3"
    mp3.write_bytes(b"ID3")
    await backend.send_message(chat_id=-1001, text="", files=(str(mp3),), force_document=True)
    _, media_list, kwargs = client.sent_files[-1]
    assert media_list == [str(mp3)]
    assert kwargs["force_document"] is True

    # Text with parse_mode + silent + link_preview=False
    await backend.send_message(
        chat_id=-1001, text="*hi*", parse_mode="md", silent=True, link_preview=False
    )
    _, text, kwargs = client.sent_messages[-1]
    assert text == "*hi*"
    assert kwargs == {"parse_mode": "md", "silent": True, "link_preview": False}


# ---------------------------------------------------------------------------
# 2. Messages extras (transcribe, scheduled, mark-read, poll, location, contact, sticker)
# ---------------------------------------------------------------------------


async def test_messages_extras_telethon_backend(tmp_path: Path) -> None:
    client = _FakeTelethonClient()
    backend = TelethonMessageExtrasBackend(client)
    auth = _allow_all_authorizer()

    # Transcribe
    client.next_rpc_result = SimpleNamespace(
        transcription_id=99, text="hello world", pending=False, trial_remains_num=2, trial_remains_until_date=None
    )
    tr = await transcribe_audio(backend=backend, chat_id=-1001, message_id=55, authorizer=auth)
    assert tr.text == "hello world"
    assert isinstance(client.rpc_calls[-1], functions.messages.TranscribeAudioRequest)

    # Transcribe premium error
    class PremiumAccountRequiredError(Exception):
        pass

    client.rpc_error = PremiumAccountRequiredError("premium")
    with pytest.raises(TranscriptionUnavailableError):
        await transcribe_audio(backend=backend, chat_id=-1001, message_id=55, authorizer=auth)
    client.rpc_error = None

    # Scheduled list + topic filter
    client.next_rpc_result = SimpleNamespace(
        messages=[
            SimpleNamespace(id=10, date=datetime(2026, 12, 20, 10, 0, tzinfo=UTC), message="A", media=None, reply_to=SimpleNamespace(reply_to_top_id=5, reply_to_msg_id=5)),
            SimpleNamespace(id=11, date=datetime(2026, 12, 20, 11, 0, tzinfo=UTC), message="B", media=None, reply_to=None),
        ]
    )
    sched = await list_scheduled_messages(backend=backend, chat_id=-1001, topic_id=5, authorizer=auth)
    assert len(sched.messages) == 1
    assert sched.messages[0].message_id == 10

    # Scheduled delete (DELETE-gated)
    with pytest.raises(AccessDenied):
        await delete_scheduled_messages(
            backend=backend, chat_id=-1001, message_ids=[10], authorizer=_read_only_authorizer()
        )
    deleted = await delete_scheduled_messages(
        backend=backend, chat_id=-1001, message_ids=[10, 10, 11], authorizer=auth
    )
    assert deleted.deleted_ids == (10, 11)
    assert isinstance(client.rpc_calls[-1], functions.messages.DeleteScheduledMessagesRequest)

    # Mark read (chat + forum topic)
    await mark_messages_read(backend=backend, chat_id=-1001, max_id=50, clear_mentions=True, authorizer=auth)
    assert client.read_acks[-1][1] == {"max_id": 50, "clear_mentions": True}
    await mark_messages_read(backend=backend, chat_id=-1001, topic_id=7, max_id=80, authorizer=auth)
    assert isinstance(client.rpc_calls[-1], functions.messages.ReadDiscussionRequest)

    # Send quiz poll (verifies Layer 233 InputMediaPoll._bytes() serialization!)
    res_poll = await send_poll(
        backend=backend,
        chat_id=-1001,
        question="2+2?",
        options=["3", "4"],
        quiz=True,
        correct_option=1,
        solution="Basic arithmetic",
        close_period=30,
        authorizer=auth,
    )
    assert res_poll.kind == "poll"
    poll_media = client.sent_files[-1][1]
    assert isinstance(poll_media, types.InputMediaPoll)
    assert bytes(poll_media)  # exercises Layer 233 _bytes() assertion!

    # Send location & venue
    res_loc = await send_location(backend=backend, chat_id=-1001, latitude=55.75, longitude=37.61, authorizer=auth)
    assert res_loc.kind == "location"
    assert isinstance(client.sent_files[-1][1], types.InputMediaGeoPoint)

    res_venue = await send_location(
        backend=backend, chat_id=-1001, latitude=55.75, longitude=37.61, title="Office", address="Main St 1", authorizer=auth
    )
    assert res_venue.kind == "venue"
    assert isinstance(client.sent_files[-1][1], types.InputMediaVenue)

    # Send contact
    res_contact = await send_contact(
        backend=backend, chat_id=-1001, phone_number="+15550001111", first_name="Sam", last_name="Ops", authorizer=auth
    )
    assert res_contact.kind == "contact"
    assert isinstance(client.sent_files[-1][1], types.InputMediaContact)

    # Send sticker by set + emoji
    doc1 = SimpleNamespace(id=501)
    doc2 = SimpleNamespace(id=502)
    client.next_rpc_result = SimpleNamespace(
        documents=[doc1, doc2],
        packs=[SimpleNamespace(emoticon="🔥", documents=[502])],
    )
    res_st = await send_sticker(
        backend=backend, chat_id=-1001, sticker_set="demo_pack", emoji="🔥", authorizer=auth
    )
    assert res_st.kind == "sticker"
    assert client.sent_files[-1][1] is doc2

    # Send sticker by local file
    webp = tmp_path / "s.webp"
    webp.write_bytes(b"RIFF")
    res_st_file = await send_sticker(backend=backend, chat_id=-1001, file=str(webp), authorizer=auth)
    assert res_st_file.kind == "sticker"
    assert client.sent_files[-1][1] == str(webp)


# ---------------------------------------------------------------------------
# 3. Profile editing + Stories domain
# ---------------------------------------------------------------------------


async def test_profile_update_and_photos(tmp_path: Path) -> None:
    client = _FakeTelethonClient()
    client.next_rpc_result = SimpleNamespace(id=42, username="demo_user", first_name="New", last_name="Name")

    dry = await update_profile(client, first_name="New", about="Bio", dry_run=True)
    assert dry["status"] == "dry_run"
    assert not client.rpc_calls

    res = await update_profile(client, first_name="New", last_name="Name", about="Bio")
    assert res["first_name"] == "New"
    assert res["about"] == "Bio"
    assert isinstance(client.rpc_calls[-1], functions.account.UpdateProfileRequest)

    avatar = tmp_path / "avatar.jpg"
    avatar.write_bytes(b"\xff\xd8\xff")
    client.next_rpc_result = SimpleNamespace(photo=SimpleNamespace(id=888))
    photo_res = await set_profile_photo(client, str(avatar))
    assert photo_res["updated"] is True
    assert photo_res["photo_id"] == 888
    assert isinstance(client.rpc_calls[-1], functions.photos.UploadProfilePhotoRequest)

    client.next_rpc_result = SimpleNamespace(
        photos=[SimpleNamespace(id=888, access_hash=11, file_reference=b"ref")]
    )
    del_res = await delete_profile_photo(client)
    assert del_res["deleted"] is True
    assert del_res["deleted_ids"] == [888]
    assert isinstance(client.rpc_calls[-1], functions.photos.DeletePhotosRequest)


async def test_stories_domain_and_backend(tmp_path: Path) -> None:
    client = _FakeTelethonClient()
    backend = TelethonStoriesBackend(client)
    auth = _allow_all_authorizer()

    client.next_rpc_result = SimpleNamespace(
        stories=SimpleNamespace(
            stories=[
                SimpleNamespace(
                    id=12,
                    date=datetime(2026, 12, 15, 8, 0, tzinfo=UTC),
                    expire_date=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
                    caption="Launch",
                    pinned=True,
                    noforwards=False,
                    media=types.MessageMediaPhoto(),
                    views=SimpleNamespace(views_count=7),
                )
            ]
        )
    )
    listed = await list_stories(backend=backend, peer_id=None, authorizer=auth)
    assert len(listed.stories) == 1
    assert listed.stories[0].story_id == 12
    assert listed.stories[0].views_count == 7

    img = tmp_path / "story.jpg"
    img.write_bytes(b"\xff\xd8\xff")
    client.next_rpc_result = SimpleNamespace(updates=[SimpleNamespace(story=SimpleNamespace(id=34))])
    sent = await send_story(
        backend=backend,
        file=str(img),
        caption="Hello",
        privacy="contacts",
        pinned=True,
        period=86400,
        authorizer=auth,
    )
    assert sent.story_id == 34
    assert isinstance(client.rpc_calls[-1], functions.stories.SendStoryRequest)

    client.next_rpc_result = [34]
    deleted = await delete_stories(backend=backend, story_ids=[34], authorizer=auth)
    assert deleted.deleted_ids == (34,)
    assert isinstance(client.rpc_calls[-1], functions.stories.DeleteStoriesRequest)


# ---------------------------------------------------------------------------
# 4. HTTP + MCP surface wiring smoke tests
# ---------------------------------------------------------------------------


def test_http_and_mcp_expose_all_new_endpoints_and_tools(tmp_path: Path) -> None:
    client_fake = _FakeTelethonClient()
    client_fake.next_rpc_result = SimpleNamespace(
        stories=SimpleNamespace(stories=[]),
        messages=[],
        transcription_id=1,
        text="ok",
        pending=False,
        trial_remains_num=None,
        trial_remains_until_date=None,
    )
    cfg = _test_config(tmp_path)
    app = create_app(cfg, database_path=tmp_path / "ops.db")
    app.state.message_extras_backend = TelethonMessageExtrasBackend(client_fake)
    app.state.stories_backend = TelethonStoriesBackend(client_fake)

    headers = {"Authorization": "Bearer test-token-123456"}
    with TestClient(app) as http:
        r1 = http.post(
            "/telegram/messages/transcribe",
            json={"telegram_chat_id": -1001, "message_id": 5},
            headers=headers,
        )
        assert r1.status_code == 200
        assert r1.json()["text"] == "ok"

        r2 = http.get(
            "/telegram/messages/scheduled",
            params={"telegram_chat_id": -1001},
            headers=headers,
        )
        assert r2.status_code == 200
        assert r2.json()["count"] == 0

        r3 = http.post(
            "/telegram/messages/poll",
            json={"telegram_chat_id": -1001, "question": "Go?", "options": ["Yes", "No"]},
            headers=headers,
        )
        assert r3.status_code == 200
        assert r3.json()["kind"] == "poll"

        r4 = http.post(
            "/telegram/messages/location",
            json={"telegram_chat_id": -1001, "latitude": 10.0, "longitude": 20.0},
            headers=headers,
        )
        assert r4.status_code == 200
        assert r4.json()["kind"] == "location"

        r5 = http.post(
            "/telegram/messages/contact",
            json={"telegram_chat_id": -1001, "phone_number": "+15550009999", "first_name": "Ada"},
            headers=headers,
        )
        assert r5.status_code == 200
        assert r5.json()["kind"] == "contact"

        r6 = http.post(
            "/telegram/messages/mark-read",
            json={"telegram_chat_id": -1001, "max_id": 99},
            headers=headers,
        )
        assert r6.status_code == 200
        assert r6.json()["marked"] is True

        r7 = http.get("/telegram/stories", headers=headers)
        assert r7.status_code == 200
        assert r7.json()["count"] == 0

    # Verify all 14 new MCP tools are registered
    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None
    tools = asyncio.run(fastmcp.list_tools())
    tool_names = {t.name for t in tools}
    expected_new = {
        "telegram_messages_transcribe",
        "telegram_messages_scheduled_list",
        "telegram_messages_scheduled_delete",
        "telegram_messages_mark_read",
        "telegram_messages_send_poll",
        "telegram_messages_send_location",
        "telegram_messages_send_contact",
        "telegram_messages_send_sticker",
        "telegram_profile_update",
        "telegram_profile_set_photo",
        "telegram_profile_delete_photo",
        "telegram_stories_list",
        "telegram_stories_send",
        "telegram_stories_delete",
    }
    assert expected_new.issubset(tool_names)
    assert len(tool_names) == 94

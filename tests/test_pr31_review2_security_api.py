"""Regression tests for PR #31 re-review security & API fixes (Items 11, 12, 13, 17)."""

from __future__ import annotations

import asyncio
import base64
import os
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from telegram_assistant.config import load_config_from_text
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.http_api.app import create_app
from telegram_assistant.messages import TelethonMessageExtrasBackend
from telegram_assistant.messages.downloads import (
    DownloadError,
    _make_pinned_transport,
    _normalize_host_key,
    download_url_to_temp,
    validate_download_url,
)
from telegram_assistant.stories import TelethonStoriesBackend

_B64_JPG = base64.b64encode(b"\xff\xd8\xff\xe0story").decode("ascii")
_AUTH_HDR = {"Authorization": "Bearer test-token-123456"}


def _config_with_access(
    tmp_path: Path,
    *,
    access: dict[str, Any] | None = None,
    include_mcp: bool = True,
) -> Any:
    raw: dict[str, Any] = {
        "telegram": {
            "api_id": 12345,
            "api_hash": "test-api-hash",
            "session_path": (tmp_path / "test.session").as_posix(),
            "default_chat_folder": {"folder_name": "Clients"},
        },
        "http": {
            "host": "127.0.0.1",
            "port": 8000,
            "bearer_token": "test-token-123456",
        },
    }
    if access is not None:
        raw["telegram"]["access"] = access
    if include_mcp:
        raw["mcp"] = {
            "enabled": True,
            "server_url": "https://mcp.example.test/mcp",
            "issuer_url": "https://mcp.example.test",
            "google_client_id": "cid",
            "google_client_secret": "csec",
            "allowed_emails": ["owner@example.test"],
            "allowed_redirect_hosts": ["client.example"],
            "signing_secret": "local-token-signing-secret-with-32-chars",
        }
    return load_config_from_text(yaml.safe_dump(raw))


class _FakeStoriesClient:
    def __init__(self, *, self_uid: int | None = 555001) -> None:
        self.self_uid = self_uid
        self.rpc_calls: list[Any] = []

    async def is_user_authorized(self) -> bool:
        return True

    async def get_me(self) -> Any:
        if self.self_uid is None:
            raise RuntimeError("get_me unavailable")
        return SimpleNamespace(id=self.self_uid, username="myself")

    async def get_input_entity(self, peer: Any) -> Any:
        return peer

    async def upload_file(self, path: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(id=1)

    async def send_file(self, entity: Any, file: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(id=101)

    async def __call__(self, req: Any) -> Any:
        self.rpc_calls.append(req)
        name = type(req).__name__
        if name == "GetPeerStoriesRequest":
            return SimpleNamespace(stories=SimpleNamespace(stories=[]))
        if name == "DeleteStoriesRequest":
            return list(getattr(req, "id", [1]))
        return SimpleNamespace(updates=[SimpleNamespace(story=SimpleNamespace(id=42))])


class _FakeResolver:
    def __init__(self, mapping: dict[str, int]) -> None:
        self._mapping = mapping

    @staticmethod
    def _bare_id(raw_id: int) -> int:
        text = str(raw_id)
        if text.startswith("-100") and text[4:].isdigit():
            return int(text[4:])
        return abs(raw_id)

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        key = str(ref).strip()
        if key in self._mapping:
            cid = self._mapping[key]
            return ResolvedEntity(
                chat_id=self._bare_id(cid),
                title=key,
                kind="user" if cid > 0 else "channel",
            )
        if key.lower() in self._mapping:
            cid = self._mapping[key.lower()]
            return ResolvedEntity(
                chat_id=self._bare_id(cid),
                title=key,
                kind="user" if cid > 0 else "channel",
            )
        cid = int(key)
        return ResolvedEntity(
            chat_id=self._bare_id(cid),
            title=key,
            kind="user" if cid > 0 else "channel",
        )


# ---------------------------------------------------------------------------
# Item 11: HTTP stories authorization for account-level stories
# ---------------------------------------------------------------------------


def test_http_stories_deny_by_default_blocks_account_level_stories(
    tmp_path: Path,
) -> None:
    fake_client = _FakeStoriesClient(self_uid=555001)
    cfg = _config_with_access(tmp_path, access={"rules": []})
    app = create_app(
        cfg,
        database_path=tmp_path / "stories_deny.db",
        resolver_factory=lambda _r: _FakeResolver(
            {"me": 555001, "self": 555001, "@myself": 555001, "-1001": -1001}
        ),
    )
    app.state.stories_backend = TelethonStoriesBackend(fake_client)

    fetcher_called = False

    async def _recording_fetcher(url: str, timeout: float):
        nonlocal fetcher_called
        fetcher_called = True
        yield b"data"

    app.state.attachment_fetcher = _recording_fetcher

    with TestClient(app) as http:
        assert http.get("/telegram/stories", headers=_AUTH_HDR).status_code == 403
        r_send = http.post(
            "/telegram/stories/send",
            json={"file_base64": _B64_JPG, "filename": "s.jpg"},
            headers=_AUTH_HDR,
        )
        assert r_send.status_code == 403
        assert r_send.json()["detail"]["error"] == "access_denied"

        # file_url must be blocked BEFORE any outbound fetch
        r_url = http.post(
            "/telegram/stories/send",
            json={"file_url": "https://cdn.example.test/s.jpg"},
            headers=_AUTH_HDR,
        )
        assert r_url.status_code == 403
        assert fetcher_called is False

        r_del = http.request(
            "DELETE",
            "/telegram/stories",
            json={"story_ids": [1]},
            headers=_AUTH_HDR,
        )
        assert r_del.status_code == 403

        # entity="me", "SELF", whitespace, and explicit self UID all blocked with 403
        for target in (
            {"entity": "me"},
            {"entity": "SELF"},
            {"entity": "   "},
            {"telegram_chat_id": 555001},
        ):
            assert (
                http.post(
                    "/telegram/stories/send",
                    json={"file_base64": _B64_JPG, "filename": "s.jpg", **target},
                    headers=_AUTH_HDR,
                ).status_code
                == 403
            )
            assert (
                http.request(
                    "DELETE",
                    "/telegram/stories",
                    json={"story_ids": [1], **target},
                    headers=_AUTH_HDR,
                ).status_code
                == 403
            )

    assert fake_client.rpc_calls == []


def test_http_stories_channel_only_rule_blocks_self_even_without_get_me(
    tmp_path: Path,
) -> None:
    for self_uid in (555001, None):
        fake_client = _FakeStoriesClient(self_uid=self_uid)
        cfg = _config_with_access(
            tmp_path,
            access={
                "rules": [
                    {"chat": -1001, "permissions": ["read", "write", "delete"]}
                ]
            },
        )
        app = create_app(
            cfg,
            database_path=tmp_path / f"stories_ch_{self_uid}.db",
            resolver_factory=lambda _r: _FakeResolver({"-1001": -1001, "555001": 555001}),
        )
        app.state.stories_backend = TelethonStoriesBackend(fake_client)

        with TestClient(app) as http:
            # Account-level stories denied (403)
            assert http.get("/telegram/stories", headers=_AUTH_HDR).status_code == 403
            assert (
                http.post(
                    "/telegram/stories/send",
                    json={"file_base64": _B64_JPG, "filename": "s.jpg"},
                    headers=_AUTH_HDR,
                ).status_code
                == 403
            )
            assert (
                http.request(
                    "DELETE",
                    "/telegram/stories",
                    json={"story_ids": [1]},
                    headers=_AUTH_HDR,
                ).status_code
                == 403
            )

            # Authorized channel -1001 succeeds (200)
            assert (
                http.get(
                    "/telegram/stories",
                    params={"telegram_chat_id": -1001},
                    headers=_AUTH_HDR,
                ).status_code
                == 200
            )
            assert (
                http.post(
                    "/telegram/stories/send",
                    json={
                        "file_base64": _B64_JPG,
                        "filename": "s.jpg",
                        "telegram_chat_id": -1001,
                    },
                    headers=_AUTH_HDR,
                ).status_code
                == 200
            )
            assert (
                http.request(
                    "DELETE",
                    "/telegram/stories",
                    json={"story_ids": [1], "telegram_chat_id": -1001},
                    headers=_AUTH_HDR,
                ).status_code
                == 200
            )


def test_http_stories_read_only_wildcard_and_explicit_self_rule_and_allow_all(
    tmp_path: Path,
) -> None:
    # 1) Read-only wildcard allows GET /stories, denies send/delete
    fake_client = _FakeStoriesClient(self_uid=555001)
    cfg_ro = _config_with_access(
        tmp_path,
        access={"rules": [{"all": True, "permissions": ["read"]}]},
    )
    app_ro = create_app(cfg_ro, database_path=tmp_path / "ro.db")
    app_ro.state.stories_backend = TelethonStoriesBackend(fake_client)
    with TestClient(app_ro) as http:
        assert http.get("/telegram/stories", headers=_AUTH_HDR).status_code == 200
        assert (
            http.post(
                "/telegram/stories/send",
                json={"file_base64": _B64_JPG, "filename": "s.jpg"},
                headers=_AUTH_HDR,
            ).status_code
            == 403
        )
        assert (
            http.request(
                "DELETE",
                "/telegram/stories",
                json={"story_ids": [1]},
                headers=_AUTH_HDR,
            ).status_code
            == 403
        )

    # 2) Explicit rule for self user ID allows list/send/delete
    cfg_self = _config_with_access(
        tmp_path,
        access={
            "rules": [{"chat": 555001, "permissions": ["read", "write", "delete"]}]
        },
    )
    app_self = create_app(
        cfg_self,
        database_path=tmp_path / "self.db",
        resolver_factory=lambda _r: _FakeResolver({"555001": 555001}),
    )
    app_self.state.stories_backend = TelethonStoriesBackend(fake_client)
    with TestClient(app_self) as http:
        assert http.get("/telegram/stories", headers=_AUTH_HDR).status_code == 200
        assert (
            http.post(
                "/telegram/stories/send",
                json={"file_base64": _B64_JPG, "filename": "s.jpg"},
                headers=_AUTH_HDR,
            ).status_code
            == 200
        )
        assert (
            http.request(
                "DELETE",
                "/telegram/stories",
                json={"story_ids": [1]},
                headers=_AUTH_HDR,
            ).status_code
            == 200
        )

    # 3) No access policy (allow-all) permits account-level stories
    cfg_all = _config_with_access(tmp_path, access=None)
    app_all = create_app(cfg_all, database_path=tmp_path / "all.db")
    app_all.state.stories_backend = TelethonStoriesBackend(fake_client)
    with TestClient(app_all) as http:
        assert http.get("/telegram/stories", headers=_AUTH_HDR).status_code == 200
        assert (
            http.post(
                "/telegram/stories/send",
                json={"file_base64": _B64_JPG, "filename": "s.jpg"},
                headers=_AUTH_HDR,
            ).status_code
            == 200
        )


# ---------------------------------------------------------------------------
# Item 12: SSRF protection for file_url downloads
# ---------------------------------------------------------------------------


def _fake_getaddrinfo(mapping: dict[str, list[str]]):
    def _resolve(host: str, port: int, *args: Any, **kwargs: Any):
        key = host.lower().rstrip(".")
        if key not in mapping:
            raise socket.gaierror(f"name not found: {host}")
        results = []
        for ip in mapping[key]:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            results.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return results

    return _resolve


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/secret.png",
        "http://localhost/secret.png",
        "http://sub.localhost/secret.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal.png",
        "http://172.16.0.1/internal.png",
        "http://192.168.1.1/internal.png",
        "http://100.64.0.1/cgnat.png",
        "http://0.0.0.0/unspec.png",
        "http://224.0.0.1/mcast.png",
        "http://[::1]/secret.png",
        "http://[::ffff:127.0.0.1]/secret.png",
        "http://[::ffff:10.0.0.1]/secret.png",
        "http://[fe80::1]/secret.png",
        "http://[fc00::1]/secret.png",
        "file:///etc/passwd",
        "ftp://public.example/file.png",
    ],
)
async def test_ssrf_blocks_direct_disallowed_urls(bad_url: str) -> None:
    called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=b"leaked")

    transport = httpx.MockTransport(_handler)
    with pytest.raises(DownloadError):
        await download_url_to_temp(bad_url, transport=transport)
    assert called is False


@pytest.mark.asyncio
async def test_ssrf_blocks_dns_resolving_to_private_or_mixed_ips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo(
            {
                "rebind.example": ["127.0.0.1"],
                "mixed.example": ["93.184.216.34", "10.0.0.5"],
                "mapped.example": ["::ffff:169.254.169.254"],
            }
        ),
    )
    for host in ("rebind.example", "mixed.example", "mapped.example"):
        with pytest.raises(DownloadError):
            await validate_download_url(f"https://{host}/img.png")


@pytest.mark.asyncio
async def test_ssrf_blocks_redirects_to_internal_targets_and_allows_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_getaddrinfo(
            {
                "public.example": ["93.184.216.34"],
                "cdn.example": ["93.184.216.34"],
                "internal.example": ["10.0.0.9"],
            }
        ),
    )

    # 1) Redirect from public URL to 127.0.0.1 must be blocked before connecting to 127.0.0.1
    seen_urls: list[str] = []

    def _redir_to_loopback(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})
        return httpx.Response(200, content=b"INTERNAL_SECRET")

    with pytest.raises(DownloadError):
        await download_url_to_temp(
            "https://public.example/start.jpg",
            transport=httpx.MockTransport(_redir_to_loopback),
        )
    assert seen_urls == ["https://public.example/start.jpg"]

    # 2) Redirect to hostname resolving to 10.0.0.9 must be blocked
    seen_urls.clear()

    def _redir_to_private_dns(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"Location": "https://internal.example/meta"})
        return httpx.Response(200, content=b"INTERNAL_SECRET")

    with pytest.raises(DownloadError):
        await download_url_to_temp(
            "https://public.example/start.jpg",
            transport=httpx.MockTransport(_redir_to_private_dns),
        )
    assert seen_urls == ["https://public.example/start.jpg"]

    # 3) Redirect to file:// must be blocked
    def _redir_to_file(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "file:///etc/passwd"})

    with pytest.raises(DownloadError):
        await download_url_to_temp(
            "https://public.example/start.jpg",
            transport=httpx.MockTransport(_redir_to_file),
        )

    # 4) Excessive redirect hops (> 5) must be rejected
    def _redir_loop(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://public.example/loop"})

    with pytest.raises(DownloadError, match="too many redirects"):
        await download_url_to_temp(
            "https://public.example/loop",
            transport=httpx.MockTransport(_redir_loop),
        )

    # 5) Public URL -> valid public redirect -> succeeds cleanly
    def _valid_public_redirect(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"Location": "https://cdn.example/final.jpg"})
        return httpx.Response(200, content=b"\xff\xd8\xffPUBLIC_OK")

    path = await download_url_to_temp(
        "https://public.example/start.jpg",
        transport=httpx.MockTransport(_valid_public_redirect),
    )
    try:
        assert os.path.isfile(path)
        with open(path, "rb") as fh:
            assert fh.read() == b"\xff\xd8\xffPUBLIC_OK"
    finally:
        os.unlink(path)


@pytest.mark.asyncio
async def test_ssrf_rejects_explicit_port_zero_and_normalizes_idna_pinned_ips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpcore

    # Explicit port 0 must be rejected (not coerced to default port 80/443)
    for bad_url in (
        "http://93.184.216.34:0/a.png",
        "https://public.example:0/a.png",
    ):
        with pytest.raises(DownloadError, match="invalid URL port"):
            await download_url_to_temp(
                bad_url,
                transport=httpx.MockTransport(
                    lambda _req: (_ for _ in ()).throw(AssertionError("must not connect"))
                ),
            )

    # Unicode IDN host and its ASCII punycode form normalize to the same pinned_ips key
    assert _normalize_host_key("bücher.example") == "xn--bcher-kva.example"
    assert _normalize_host_key("XN--BCHER-KVA.EXAMPLE.") == "xn--bcher-kva.example"

    pinned_ips: dict[str, list[str]] = {
        _normalize_host_key("bücher.example"): ["93.184.216.34"]
    }
    transport = _make_pinned_transport(pinned_ips)
    backend = transport._pool._network_backend

    dialed: list[tuple[str, int]] = []

    async def _fake_connect_tcp(
        self: Any,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        dialed.append((host, port))
        return SimpleNamespace()

    def _forbid_dns(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("socket.getaddrinfo must not be called for pinned IDN host")

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", _fake_connect_tcp)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)

    await backend.connect_tcp("xn--bcher-kva.example", 443)
    assert dialed == [("93.184.216.34", 443)]


def test_http_stories_and_stickers_return_400_on_ssrf_file_url(tmp_path: Path) -> None:
    fake_client = _FakeStoriesClient(self_uid=555001)
    cfg = _config_with_access(tmp_path, access=None)
    app = create_app(cfg, database_path=tmp_path / "ssrf_http.db")
    app.state.stories_backend = TelethonStoriesBackend(fake_client)
    app.state.message_extras_backend = TelethonMessageExtrasBackend(fake_client)

    with TestClient(app) as http:
        for bad_url in (
            "http://127.0.0.1/secret.jpg",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:127.0.0.1]/secret.jpg",
        ):
            r_story = http.post(
                "/telegram/stories/send",
                json={"file_url": bad_url},
                headers=_AUTH_HDR,
            )
            assert r_story.status_code == 400
            r_sticker = http.post(
                "/telegram/messages/sticker",
                json={"telegram_chat_id": -1001, "file_url": bad_url},
                headers=_AUTH_HDR,
            )
            assert r_sticker.status_code == 400


# ---------------------------------------------------------------------------
# Item 13: 2FA password must never be echoed in HTTP 422 or MCP validation errors
# ---------------------------------------------------------------------------


def test_transfer_ownership_validation_errors_never_leak_password_http_and_mcp(
    tmp_path: Path,
) -> None:
    secret = "my-super-secret-2fa-password-98765"
    cfg = _config_with_access(tmp_path, access=None)
    app = create_app(cfg, database_path=tmp_path / "secret_422.db")

    with TestClient(app) as http:
        # 1) Missing chat target -> model_validator fails -> 422 must redact password
        r1 = http.post(
            "/telegram/chats/transfer-ownership",
            json={"user": "@new_owner", "password": secret},
            headers=_AUTH_HDR,
        )
        assert r1.status_code == 422
        assert secret not in r1.text
        detail1 = r1.json()["detail"]
        assert isinstance(detail1, list) and len(detail1) >= 1
        assert detail1[0]["input"]["password"] == "[REDACTED]"

        # 2) Missing required `user` -> 422 must redact password
        r2 = http.post(
            "/telegram/chats/transfer-ownership",
            json={"chat_id": -1001, "password": secret},
            headers=_AUTH_HDR,
        )
        assert r2.status_code == 422
        assert secret not in r2.text

        # 3) Wrong type for `password` itself -> 422 must redact `input`
        r3 = http.post(
            "/telegram/chats/transfer-ownership",
            json={"chat_id": -1001, "user": "@new_owner", "password": [secret]},
            headers=_AUTH_HDR,
        )
        assert r3.status_code == 422
        assert secret not in r3.text
        assert r3.json()["detail"][0]["input"] == "[REDACTED]"

        # 4) Malformed JSON carrying password -> 422 must redact password
        r4 = http.post(
            "/telegram/chats/transfer-ownership",
            content=f'{{"user": "@new_owner", "password": "{secret}", broken}}',
            headers={**_AUTH_HDR, "Content-Type": "application/json"},
        )
        assert r4.status_code == 422
        assert secret not in r4.text

    # MCP validation errors (both inside ChatTransferOwnershipBody and FastMCP arg_model)
    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None

    async def _run_mcp_secret_checks() -> None:
        # A) Missing chat target -> fails inside ChatTransferOwnershipBody -> _raise_from_exception
        with pytest.raises(Exception) as exc1:
            await fastmcp.call_tool(
                "telegram_chats_transfer_ownership",
                {"user": "@new_owner", "password": secret},
            )
        assert secret not in str(exc1.value)

        # B) Missing required `user` -> fails inside FastMCP arg_model validation
        with pytest.raises(Exception) as exc2:
            await fastmcp.call_tool(
                "telegram_chats_transfer_ownership",
                {"password": secret},
            )
        assert secret not in str(exc2.value)

        # C) Invalid `chat_id` type -> fails inside FastMCP arg_model validation
        with pytest.raises(Exception) as exc3:
            await fastmcp.call_tool(
                "telegram_chats_transfer_ownership",
                {"user": "@new_owner", "chat_id": "not-an-int", "password": secret},
            )
        assert secret not in str(exc3.value)

        # D) Invalid `password` type -> fails inside FastMCP arg_model validation
        with pytest.raises(Exception) as exc4:
            await fastmcp.call_tool(
                "telegram_chats_transfer_ownership",
                {"user": "@new_owner", "chat_id": -1001, "password": [secret]},
            )
        assert secret not in str(exc4.value)

    asyncio.run(_run_mcp_secret_checks())


# ---------------------------------------------------------------------------
# Item 17: MCP telegram_members_restrict rejects unknown / legacy flags
# ---------------------------------------------------------------------------


def test_mcp_members_restrict_rejects_unknown_and_legacy_flags(tmp_path: Path) -> None:
    recorded: list[dict[str, Any]] = []

    class _FakeMemberBackend:
        async def restrict_member(self, **kwargs: Any) -> None:
            recorded.append(kwargs)

    cfg = _config_with_access(tmp_path, access=None)
    app = create_app(
        cfg,
        database_path=tmp_path / "restrict_extra.db",
        member_backend_factory=lambda _r: _FakeMemberBackend(),
    )

    # HTTP returns 422 on unknown/legacy flags
    with TestClient(app) as http:
        r_legacy = http.post(
            "/telegram/members/restrict",
            json={"chat_id": -1001, "user": "@u1", "send_messages": False},
            headers=_AUTH_HDR,
        )
        assert r_legacy.status_code == 422
        r_unknown = http.post(
            "/telegram/members/restrict",
            json={"chat_id": -1001, "user": "@u1", "unknown_flag": True},
            headers=_AUTH_HDR,
        )
        assert r_unknown.status_code == 422
    assert recorded == []

    # MCP rejects unknown/legacy flags and advertises additionalProperties=False
    fastmcp = app.state.mcp_fastmcp_server
    assert fastmcp is not None

    async def _run_mcp_restrict_checks() -> None:
        tools = {t.name: t for t in await fastmcp.list_tools()}
        schema = tools["telegram_members_restrict"].inputSchema
        assert schema.get("additionalProperties") is False

        with pytest.raises(Exception, match="send_messages|Extra inputs are not permitted"):
            await fastmcp.call_tool(
                "telegram_members_restrict",
                {"chat_id": -1001, "user": "@u1", "send_messages": False},
            )

        with pytest.raises(Exception, match="unknown_flag|Extra inputs are not permitted"):
            await fastmcp.call_tool(
                "telegram_members_restrict",
                {"chat_id": -1001, "user": "@u1", "unknown_flag": True},
            )
        assert recorded == []

        # Valid restrict_* flag succeeds and forwards to backend
        await fastmcp.call_tool(
            "telegram_members_restrict",
            {
                "chat_id": -1001,
                "user": "@u1",
                "restrict_send_messages": False,
                "restrict_embed_links": False,
            },
        )
        assert len(recorded) == 1
        assert recorded[0]["send_messages"] is False
        assert recorded[0]["embed_links"] is False

    asyncio.run(_run_mcp_restrict_checks())

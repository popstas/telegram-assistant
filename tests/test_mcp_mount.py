"""Tests for the FastMCP streamable-HTTP mount."""

from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi.testclient import TestClient

from telegram_assistant.config import load_config_from_text
from telegram_assistant.http_api import create_app
from telegram_assistant.http_api.mcp import GoogleIdentity
from telegram_assistant.telegram_client.session import SessionState


class FakeGoogleOidcProvider:
    def __init__(self) -> None:
        self.identity = GoogleIdentity(
            subject="google-sub",
            email="owner@example.test",
        )

    def authorization_url(self, *, state: str, redirect_uri: str) -> str:
        return redirect_uri + "?" + urlencode({"code": "fake-google-code", "state": state})

    async def authenticate(self, *, code: str, redirect_uri: str) -> GoogleIdentity:
        return self.identity


class FakeSessionManager:
    _client = None

    async def state(self, *, quiet: bool = False) -> SessionState:
        return SessionState(
            authorized=False,
            account_label="telegram-assistant-main",
            session_path="/data/telegram-assistant.session",
        )


def _enabled_mcp_yaml(
    minimal_config_yaml: str,
    *,
    server_url: str = "http://testserver/mcp",
    issuer_url: str = "http://testserver",
    required_scopes: tuple[str, ...] = ("mcp", "telegram:read"),
    access_token_ttl_seconds: int = 600,
    admin: str = "",
    disabled_tools: tuple[str, ...] = (),
) -> str:
    scopes_yaml = "\n".join(f'    - "{scope}"' for scope in required_scopes)
    disabled_yaml = ""
    if disabled_tools:
        entries = "\n".join(f'    - "{name}"' for name in disabled_tools)
        disabled_yaml = f"  disabled_tools:\n{entries}\n"
    return (
        minimal_config_yaml
        + f"""

mcp:
  enabled: true
  server_url: "{server_url}"
  issuer_url: "{issuer_url}"
  google_client_id: "google-client-id"
  google_client_secret: "google-client-secret"
  allowed_emails:
    - "owner@example.test"
  allowed_redirect_hosts:
    - "client.example"
{admin.rstrip()}
  required_scopes:
{scopes_yaml}
  access_token_ttl_seconds: {access_token_ttl_seconds}
  refresh_token_ttl_seconds: 1200
  signing_secret: "local-token-signing-secret-with-32-chars"
{disabled_yaml}"""
    )


def _client(minimal_config_yaml: str) -> TestClient:
    config = load_config_from_text(_enabled_mcp_yaml(minimal_config_yaml))
    app = create_app(
        config,
        session_manager=FakeSessionManager(),  # type: ignore[arg-type]
        mcp_google_provider=FakeGoogleOidcProvider(),
    )
    return TestClient(app)


def _client_for_config(config_yaml: str) -> TestClient:
    app = create_app(
        load_config_from_text(config_yaml),
        session_manager=FakeSessionManager(),  # type: ignore[arg-type]
        mcp_google_provider=FakeGoogleOidcProvider(),
    )
    return TestClient(app)


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _register_client(client: TestClient, *, scope: str = "mcp telegram:read") -> str:
    response = client.post(
        "/register",
        json={
            "client_name": "MCP test client",
            "redirect_uris": ["http://client.example/callback"],
            "scope": scope,
        },
    )
    assert response.status_code == 201
    return response.json()["client_id"]


def _authorize_and_get_code(
    client: TestClient,
    client_id: str,
    *,
    scope: str = "mcp telegram:read",
    verifier: str = "test-code-verifier",
) -> str:
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "http://client.example/callback",
            "scope": scope,
            "resource": "http://testserver/mcp",
            "state": "client-state",
            "code_challenge": _code_challenge(verifier),
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302

    callback = client.get(response.headers["location"], follow_redirects=False)
    assert callback.status_code == 302
    query = parse_qs(urlsplit(callback.headers["location"]).query)
    return query["code"][0]


def _mint_token(
    client: TestClient,
    *,
    scope: str = "mcp telegram:read",
    verifier: str = "test-code-verifier",
) -> str:
    client_id = _register_client(client, scope=scope)
    code = _authorize_and_get_code(
        client,
        client_id,
        scope=scope,
        verifier=verifier,
    )
    response = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": "http://client.example/callback",
            "resource": "http://testserver/mcp",
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 200
    return response.json()["access_token"]


def _mcp_headers(token: str | None = None) -> dict[str, str]:
    headers = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _initialize_payload(request_id: int = 1) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "mcp-test", "version": "1.0"},
        },
    }


def _list_tools(client: TestClient, token: str) -> dict[str, dict[str, object]]:
    client.post(
        "/mcp",
        json=_initialize_payload(),
        headers=_mcp_headers(token),
    )
    client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=_mcp_headers(token),
    )
    tools = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        headers=_mcp_headers(token),
    )
    assert tools.status_code == 200
    return {tool["name"]: tool for tool in tools.json()["result"]["tools"]}


EXPECTED_TOOL_NAMES = {
    "telegram_profile_get",
    "telegram_profile_set_username",
    "telegram_profile_update",
    "telegram_profile_set_photo",
    "telegram_profile_delete_photo",
    "telegram_stories_list",
    "telegram_stories_send",
    "telegram_stories_delete",
    "telegram_dialogs_recent",
    "telegram_accounts_list",
    "telegram_bots_add",
    "telegram_bots_bind",
    "telegram_chats_admin_log",
    "telegram_chats_archive",
    "telegram_chats_default_rights",
    "telegram_chats_delete",
    "telegram_chats_delete_photo",
    "telegram_chats_edit_about",
    "telegram_chats_future_creator",
    "telegram_chats_inspect",
    "telegram_chats_leave",
    "telegram_chats_migrate_to_supergroup",
    "telegram_chats_set_photo",
    "telegram_chats_set_ttl",
    "telegram_chats_settings",
    "telegram_chats_transfer_ownership",
    "telegram_contacts_add",
    "telegram_contacts_delete",
    "telegram_contacts_list",
    "telegram_folders_add_chat",
    "telegram_folders_inspect",
    "telegram_folders_remove_chat",
    "telegram_folders_unread",
    "telegram_groups_backfill_admins",
    "telegram_groups_backfill_bots",
    "telegram_groups_create",
    "telegram_groups_rename",
    "telegram_health",
    "telegram_invites_check",
    "telegram_invites_create",
    "telegram_invites_delete_revoked",
    "telegram_invites_edit",
    "telegram_invites_handle_all_requests",
    "telegram_invites_handle_request",
    "telegram_invites_importers",
    "telegram_invites_join",
    "telegram_invites_list",
    "telegram_invites_primary",
    "telegram_invites_requests",
    "telegram_invites_revoke",
    "telegram_members_add",
    "telegram_members_demote",
    "telegram_members_list",
    "telegram_members_promote",
    "telegram_members_remove",
    "telegram_members_restrict",
    "telegram_members_set_rank",
    "telegram_members_unban",
    "telegram_messages_delete",
    "telegram_messages_download",
    "telegram_messages_edit",
    "telegram_messages_forward",
    "telegram_messages_mark_read",
    "telegram_messages_pin",
    "telegram_messages_react",
    "telegram_messages_recent",
    "telegram_messages_scheduled_delete",
    "telegram_messages_scheduled_list",
    "telegram_messages_search",
    "telegram_messages_send",
    "telegram_messages_send_contact",
    "telegram_messages_send_location",
    "telegram_messages_send_poll",
    "telegram_messages_send_sticker",
    "telegram_messages_transcribe",
    "telegram_messages_unpin",
    "telegram_notifications_mute",
    "telegram_notifications_unmute",
    "telegram_operations_retry",
    "telegram_operations_status",
    "telegram_topics_bulk_create",
    "telegram_topics_close",
    "telegram_topics_create",
    "telegram_topics_delete",
    "telegram_topics_edit",
    "telegram_topics_layout",
    "telegram_topics_list",
    "telegram_topics_open",
    "telegram_topics_pin",
    "telegram_topics_rename",
    "telegram_topics_toggle_general",
    "telegram_watcher_ack",
    "telegram_watcher_events",
    "telegram_watcher_status",
}


def test_mcp_enabled_allows_browser_cors_preflight(minimal_config_yaml: str) -> None:
    with _client(minimal_config_yaml) as client:
        response = client.options(
            "/.well-known/oauth-authorization-server",
            headers={
                "Origin": "http://localhost:6274",
                "Access-Control-Request-Method": "GET",
            },
        )

        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "*"
        assert "GET" in response.headers["access-control-allow-methods"]

        token_preflight = client.options(
            "/token",
            headers={
                "Origin": "http://localhost:6274",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert token_preflight.status_code == 200
        assert token_preflight.headers["access-control-allow-origin"] == "*"


def test_mcp_allows_public_host_when_bound_to_localhost(
    minimal_config_yaml: str,
) -> None:
    config_yaml = _enabled_mcp_yaml(
        minimal_config_yaml.replace('host: "0.0.0.0"', 'host: "127.0.0.1"'),
        server_url="https://telegram-assistant.pc-virt.popstas.pro/mcp",
        issuer_url="https://telegram-assistant.pc-virt.popstas.pro",
    )

    with _client_for_config(config_yaml) as client:
        transport_security = (
            client.app.state.mcp_fastmcp_server.settings.transport_security
        )

    assert transport_security is not None
    assert "telegram-assistant.pc-virt.popstas.pro" in transport_security.allowed_hosts


def test_mcp_mount_is_absent_when_disabled(minimal_config_yaml: str) -> None:
    config = load_config_from_text(minimal_config_yaml)
    client = TestClient(create_app(config, session_manager=FakeSessionManager()))  # type: ignore[arg-type]

    response = client.post(
        "/mcp",
        json=_initialize_payload(),
        headers=_mcp_headers(),
    )

    assert response.status_code == 404


def test_mcp_initialize_and_tools_list_are_reachable_with_token(
    minimal_config_yaml: str,
) -> None:
    with _client(minimal_config_yaml) as client:
        token = _mint_token(client)

        initialize = client.post(
            "/mcp",
            json=_initialize_payload(),
            headers=_mcp_headers(token),
        )
        assert initialize.status_code == 200
        assert initialize.json()["result"]["serverInfo"]["name"] == "telegram-assistant"

        initialized = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=_mcp_headers(token),
        )
        assert initialized.status_code == 202

        tools = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=_mcp_headers(token),
        )
        assert tools.status_code == 200
        listed = {tool["name"]: tool for tool in tools.json()["result"]["tools"]}
        assert set(listed) == EXPECTED_TOOL_NAMES
        assert listed["telegram_messages_recent"]["annotations"]["readOnlyHint"] is True
        assert listed["telegram_messages_send"]["annotations"]["idempotentHint"] is True
        assert listed["telegram_folders_remove_chat"]["annotations"]["destructiveHint"] is True


def test_mcp_mount_rejects_missing_invalid_expired_and_wrong_audience_tokens(
    minimal_config_yaml: str,
) -> None:
    with _client(minimal_config_yaml) as client:
        valid_token = _mint_token(client)
        server = client.app.state.mcp_oauth_server
        claims = server.validate_access_token(valid_token)

        expired_token = server._encode_signed_token(  # noqa: SLF001
            {
                "typ": "access",
                "iss": claims.issuer,
                "sub": claims.subject,
                "aud": claims.audience,
                "iat": claims.issued_at,
                "exp": claims.issued_at - 1,
                "client_id": claims.client_id,
                "email": claims.email,
                "scope": " ".join(claims.scopes),
            }
        )
        wrong_audience_token = server._encode_signed_token(  # noqa: SLF001
            {
                "typ": "access",
                "iss": claims.issuer,
                "sub": claims.subject,
                "aud": "http://testserver/other",
                "iat": claims.issued_at,
                "exp": claims.expires_at,
                "client_id": claims.client_id,
                "email": claims.email,
                "scope": " ".join(claims.scopes),
            }
        )

        cases = [
            (None, 401),
            ("not-a-token", 401),
            (expired_token, 401),
            (wrong_audience_token, 401),
        ]
        for token, expected_status in cases:
            response = client.post(
                "/mcp",
                json=_initialize_payload(),
                headers=_mcp_headers(token),
            )
            assert response.status_code == expected_status
            assert response.json()["error"] == "invalid_token"


def test_mcp_mount_rejects_insufficient_scope_token(
    minimal_config_yaml: str,
) -> None:
    with _client(minimal_config_yaml) as client:
        token = _mint_token(client, scope="mcp")

        response = client.post(
            "/mcp",
            json=_initialize_payload(),
            headers=_mcp_headers(token),
        )

        assert response.status_code == 403
        assert response.json()["error"] == "insufficient_scope"


def test_mcp_enabled_keeps_health_open_and_telegram_bearer_auth_unchanged(
    minimal_config_yaml: str,
) -> None:
    with _client(minimal_config_yaml) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        missing = client.get("/telegram/whoami")
        assert missing.status_code == 401

        wrong = client.get(
            "/telegram/whoami",
            headers={"Authorization": "Bearer wrong"},
        )
        assert wrong.status_code == 403

        accepted = client.get(
            "/telegram/whoami",
            headers={"Authorization": "Bearer secret_token"},
        )
        assert accepted.status_code == 200
        assert accepted.json() == {"status": "authenticated"}


def test_messages_send_tool_drops_legacy_targeting_args(
    minimal_config_yaml: str,
) -> None:
    with _client(minimal_config_yaml) as client:
        token = _mint_token(client)
        listed = _list_tools(client, token)

    send_schema = listed["telegram_messages_send"]["inputSchema"]
    properties = set(send_schema["properties"])
    for removed in ("chat_name", "folder_name", "folder_id", "files"):
        assert removed not in properties
    for kept in ("text", "telegram_chat_id", "entity", "file_urls", "base64_files",
                 "reply_to_message_id", "rich_markdown"):
        assert kept in properties


def test_disabled_tools_prune_prefixes_and_exact_names(
    minimal_config_yaml: str,
) -> None:
    config_yaml = _enabled_mcp_yaml(
        minimal_config_yaml,
        disabled_tools=("telegram_groups_*", "telegram_topics_*", "telegram_health"),
    )
    with _client_for_config(config_yaml) as client:
        token = _mint_token(client)
        listed = _list_tools(client, token)

    names = set(listed)
    assert "telegram_health" not in names
    assert not any(name.startswith("telegram_groups_") for name in names)
    assert not any(name.startswith("telegram_topics_") for name in names)
    # Unrelated tools remain available.
    assert "telegram_messages_send" in names
    assert "telegram_messages_delete" in names


def test_empty_disabled_tools_exposes_full_set(minimal_config_yaml: str) -> None:
    with _client(minimal_config_yaml) as client:
        token = _mint_token(client)
        listed = _list_tools(client, token)

    assert set(listed) == EXPECTED_TOOL_NAMES


def test_messages_send_tool_cannot_claim_human_approval(
    minimal_config_yaml: str,
) -> None:
    with _client(minimal_config_yaml) as client:
        token = _mint_token(client)
        listed = _list_tools(client, token)

    properties = listed["telegram_messages_send"]["inputSchema"]["properties"]
    assert "approved" not in str(properties)

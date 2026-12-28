from types import SimpleNamespace

import httpx
import pytest

from telegram_assistant.config import load_config_from_text
from telegram_assistant.http_api.app import create_app
from tests.test_mcp_accounts import make_server


@pytest.fixture
def profile_service(minimal_config_yaml, tmp_path):
    config = load_config_from_text(minimal_config_yaml)

    class Client:
        writes = []
        user = SimpleNamespace(id=42, username="oldname", first_name="Test", last_name=None)

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return self.user

        async def __call__(self, request):
            if type(request).__name__ == "CheckUsernameRequest":
                return True
            self.writes.append(request.username)
            self.user = SimpleNamespace(
                id=42, username=request.username, first_name="Test", last_name=None
            )
            return self.user

        async def iter_dialogs(self, limit):
            for item in []:
                yield item

    client = Client()

    class Manager:
        async def get_client(self, **kwargs):
            return client

    app = create_app(config, session_manager=Manager(), database_path=tmp_path / "state.db")
    return app, config, client


async def test_profile_http_auth_dryrun_update_and_dialogs(profile_service):
    app, config, telegram = profile_service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/telegram/profile")).status_code == 401
        headers = {"Authorization": f"Bearer {config.http.bearer_token}"}
        profile = await client.get("/telegram/profile", headers=headers)
        assert profile.json()["id"] == 42
        preview = await client.post(
            "/telegram/profile/username",
            headers=headers,
            json={"username": "newname", "dry_run": True},
        )
        assert preview.status_code == 200 and not telegram.writes
        result = await client.post(
            "/telegram/profile/username", headers=headers, json={"username": "newname"}
        )
        assert result.json()["username"] == "newname"
        assert telegram.writes == ["newname"]
        dialogs = await client.get("/telegram/dialogs/recent", headers=headers)
        assert dialogs.status_code == 200 and dialogs.json()["dialogs"] == []


async def test_mcp_profile_and_dialog_tools_use_shared_operations(profile_service, monkeypatch):
    from telegram_assistant.http_api.mcp import tools

    app, config, telegram = profile_service
    monkeypatch.setattr(tools, "_require_mcp_scope", lambda scope: None)
    server = make_server(
        config, **{key: value for key, value in app.state._state.items() if key != "config"}
    )
    profile = server._tool_manager.get_tool("telegram_profile_get")
    assert profile is not None
    assert (await profile.run({}))["id"] == 42
    mutation = server._tool_manager.get_tool("telegram_profile_set_username")
    assert (await mutation.run({"username": "othername", "dry_run": True}))["status"] == "dry_run"
    assert not telegram.writes
    dialogs = server._tool_manager.get_tool("telegram_dialogs_recent")
    assert (await dialogs.run({}))["returned"] == 0


async def test_watcher_diagnostics_are_authenticated_and_offline(profile_service):
    app, config, _ = profile_service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/watcher/status")).status_code == 401
        headers = {"Authorization": f"Bearer {config.http.bearer_token}"}
        assert (await client.get("/watcher/status", headers=headers)).json() == {"watchers": []}
        assert (await client.get("/watcher/events", headers=headers)).json()["events"] == []

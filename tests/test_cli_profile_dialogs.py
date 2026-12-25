import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from telegram_assistant.cli import main


@pytest.fixture
def harness(monkeypatch, tmp_path, minimal_config_yaml):
    import yaml

    from telegram_assistant.cli.profile_dialogs import dialogs_app, profile_app

    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {"work": {**raw["telegram"], "session_path": str(tmp_path / "work.session")}}
    config = tmp_path / "config.yml"
    config.write_text(yaml.safe_dump(raw))
    app = typer.Typer()
    app.callback()(main.select_account)
    app.add_typer(profile_app, name="profile")
    app.add_typer(dialogs_app, name="dialogs")

    class Client:
        authorized = True
        available = True
        calls = []
        dialogs = []
        reads = []
        me = SimpleNamespace(id=42, username="oldname", first_name="A", last_name=None)

        async def is_user_authorized(self):
            return self.authorized

        async def get_me(self):
            return self.me

        async def __call__(self, request):
            self.calls.append(request)
            if type(request).__name__ == "CheckUsernameRequest":
                return self.available
            self.me = SimpleNamespace(
                id=42, username=request.username, first_name="A", last_name=None
            )
            return self.me

        async def iter_dialogs(self, limit):
            for d in self.dialogs[:limit]:
                yield d

        async def get_entity(self, peer):
            return SimpleNamespace(id=1, first_name="allowed")

        async def get_input_entity(self, chat_id):
            return chat_id

        async def iter_messages(self, chat_id, limit):
            self.reads.append(chat_id)
            yield SimpleNamespace(
                id=5,
                message="hello",
                date=datetime(2026, 1, 1, tzinfo=UTC),
                out=True,
                sender_id=3,
                media=None,
            )

    client = Client()
    client.config_path = config
    managers = []

    class Manager:
        def __init__(self, config, **_kwargs):
            self.session = config.session_path
            self.disconnected = False
            managers.append(self)

        async def get_client(self):
            return client

        async def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr(main, "TelethonSessionManager", Manager)

    def run(*args):
        return CliRunner().invoke(app, ["--account", "work", *args, "--config", str(config)])

    return run, client, managers


def test_profile_get_selected_account(harness):
    run, client, managers = harness
    result = run("profile", "get")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["username"] == "oldname"
    assert managers[0].session.endswith("work.session")
    assert managers[0].disconnected


def test_profile_set_and_noop(harness):
    run, client, managers = harness
    result = run("profile", "set-username", "--username", "@newname")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["username"] == "newname"
    assert len(client.calls) == 1
    result = run("profile", "set-username", "--username", "NEWNAME")
    assert result.exit_code == 0, result.output
    assert len(client.calls) == 1


def test_profile_dry_run_checks_availability_without_write(harness):
    run, client, _ = harness
    result = run("profile", "set-username", "--username", "newname", "--dry-run")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["status"] == "dry_run" and data["dry_run"] is True
    assert data["command"] == "profile.set_username"
    assert all(key in data for key in ("would", "resolved", "planned_actions", "warnings"))
    assert [type(x).__name__ for x in client.calls] == ["CheckUsernameRequest"]
    client.available = False
    result = run("profile", "set-username", "--username", "othername", "--dry-run")
    assert result.exit_code != 0


def test_unauthorized_disconnects_without_login(harness):
    run, client, managers = harness
    client.authorized = False
    result = run("profile", "get")
    assert result.exit_code != 0
    assert "not authorized" in result.output
    assert managers[0].disconnected


def test_dialog_limits_before_connect(harness):
    run, _, managers = harness
    for args in [("--limit", "0"), ("--limit", "101"), ("--messages", "-1"), ("--messages", "21")]:
        assert run("dialogs", "recent", *args).exit_code != 0
    assert not managers


def test_dialogs_gate_service_and_preserve_unread(harness, monkeypatch):
    from telegram_assistant.access import AccessDenied

    run, client, managers = harness
    client.dialogs = [
        SimpleNamespace(id=1, name="allowed", unread_count=4),
        SimpleNamespace(id=2, name="secret", unread_count=8),
        SimpleNamespace(id=777000, name="Telegram", unread_count=1),
    ]

    class Authorizer:
        async def allows(self, chat_id, level):
            return chat_id != 2

        async def require(self, chat_id, level):
            if chat_id == 2:
                raise AccessDenied(chat_ref=chat_id, required_level=level)

    monkeypatch.setattr(main, "_cli_authorizer", lambda *args, **kwargs: Authorizer())
    result = run("dialogs", "recent")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [d["id"] for d in data["dialogs"]] == [1, 777000]
    assert data["dialogs"][0]["unread_count"] == 4
    assert data["dialogs"][0]["messages"][0]["text"] == "hello"
    assert data["dialogs"][1]["service_notifications"] is True
    assert "secret" not in result.output
    assert client.reads == [1]
    assert managers[0].disconnected


def test_dialogs_zero_messages_do_not_read(harness):
    run, client, _ = harness
    client.dialogs = [SimpleNamespace(id=1, name="allowed", unread_count=2)]
    result = run("dialogs", "recent", "--messages", "0")
    assert result.exit_code == 0, result.output
    assert not client.reads


def test_invalid_username_rejected_before_connection(harness):
    run, _, managers = harness
    assert run("profile", "set-username", "--username", "x!").exit_code != 0
    assert not managers


def test_write_failure_disconnects(harness, monkeypatch):
    run, client, managers = harness

    async def fail(self, request):
        raise RuntimeError("write failed")

    monkeypatch.setattr(type(client), "__call__", fail)
    result = run("profile", "set-username", "--username", "newname")
    assert result.exit_code != 0
    assert "write failed" in result.output
    assert managers[0].disconnected


def test_dialogs_do_not_log_denied_chat(harness):
    import yaml

    run, client, _ = harness
    config = yaml.safe_load(client.config_path.read_text())
    config["accounts"]["work"]["access"] = {"rules": [{"chat": 1, "permission": "read"}]}
    client.config_path.write_text(yaml.safe_dump(config))
    client.dialogs = [
        SimpleNamespace(id=1, name="allowed", unread_count=1),
        SimpleNamespace(id=987654321, name="private denied title", unread_count=5),
    ]
    result = run("dialogs", "recent", "--messages", "0")
    assert result.exit_code == 0, result.output
    assert [item["id"] for item in json.loads(result.stdout)["dialogs"]] == [1]
    assert "987654321" not in result.output
    assert "private denied title" not in result.output

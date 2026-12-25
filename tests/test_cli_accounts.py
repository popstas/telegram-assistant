import json

import yaml
from typer.testing import CliRunner

from telegram_assistant.cli.main import app


def test_account_list_is_offline_and_secret_free(tmp_path, minimal_config_yaml):
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {"work": {**raw["telegram"], "session_path": str(tmp_path / "work.session")}}
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump(raw))
    result = CliRunner().invoke(app, ["accounts", "list", "--config", str(path)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["accounts"][0]["account_id"] == "work"
    assert "telegram_api_hash" not in result.output


def test_global_account_unknown_exits_without_connect(tmp_path, minimal_config_yaml):
    path = tmp_path / "config.yml"
    path.write_text(minimal_config_yaml)
    result = CliRunner().invoke(app, ["--account", "missing", "auth", "--config", str(path)])
    assert result.exit_code == 2
    assert "Unknown account" in result.output


def test_invocation_account_does_not_leak(tmp_path, minimal_config_yaml):
    path = tmp_path / "config.yml"
    path.write_text(minimal_config_yaml)
    runner = CliRunner()
    runner.invoke(app, ["--account", "missing", "auth", "--config", str(path)])
    result = runner.invoke(app, ["accounts", "list", "--config", str(path)])
    assert result.exit_code == 0


def test_auth_local_account_selects_exact_session(tmp_path, minimal_config_yaml, monkeypatch):
    from types import SimpleNamespace

    import telegram_assistant.cli.main as cli

    raw = yaml.safe_load(minimal_config_yaml)
    session = str(tmp_path / "work" / "session.session")
    raw["accounts"] = {"work": {**raw["telegram"], "session_path": session}}
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump(raw))
    seen = []

    class Manager:
        def __init__(self, config, **_kwargs):
            seen.append(config.session_path)

        async def state(self):
            return SimpleNamespace(
                authorized=True,
                me=SimpleNamespace(id=42),
                account_label="work",
                session_path=session,
            )

        async def disconnect(self):
            pass

    monkeypatch.setattr(cli, "TelethonSessionManager", Manager)
    result = CliRunner().invoke(app, ["auth", "--account", "work", "--config", str(path)])
    assert result.exit_code == 0, result.output
    assert seen == [session]


def test_access_add_detaches_yaml_shared_rules(tmp_path, minimal_config_yaml):
    import yaml

    raw = yaml.safe_load(minimal_config_yaml)
    raw["telegram"]["access"] = {"rules": [{"all": True, "permission": "read"}]}
    raw["accounts"] = {
        "work": {**raw["telegram"], "session_path": str(tmp_path / "work.session")},
        "watcher": {**raw["telegram"], "session_path": str(tmp_path / "watcher.session")},
    }
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    result = CliRunner().invoke(
        app,
        [
            "--account",
            "work",
            "access",
            "add",
            "--all",
            "--permission",
            "write",
            "--config",
            str(path),
        ],
    )
    assert result.exit_code == 0, result.output
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert len(saved["accounts"]["work"]["access"]["rules"]) == 2
    assert saved["accounts"]["watcher"]["access"]["rules"] == [{"all": True, "permission": "read"}]
    assert saved["telegram"]["access"]["rules"] == [{"all": True, "permission": "read"}]

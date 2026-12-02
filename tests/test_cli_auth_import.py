import json
import re

import pytest
import yaml
from typer.testing import CliRunner

from telegram_assistant.cli.main import app
from tests.test_session_import import make_session

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def configured(tmp_path, minimal_config_yaml):
    raw = yaml.safe_load(minimal_config_yaml)
    target = tmp_path / "work" / "session.session"
    raw["accounts"] = {"work": {**raw["telegram"], "session_path": str(target)}}
    path = tmp_path / "config.yml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path, target


def test_cli_imports_pair_without_telegram_connection(tmp_path, minimal_config_yaml, monkeypatch):
    import telegram_assistant.cli.main as cli

    path, target = configured(tmp_path, minimal_config_yaml)
    source = tmp_path / "source.session"
    make_session(source)
    source.with_suffix(".json").write_text(json.dumps({"app_id": 123, "app_hash": "private-hash"}))

    def unexpected(*args, **kwargs):
        raise AssertionError("Offline import opened a Telegram connection")

    monkeypatch.setattr(cli, "TelethonSessionManager", unexpected)
    result = CliRunner().invoke(
        app,
        [
            "auth",
            "--account",
            "work",
            "--method",
            "session",
            "--source",
            str(source),
            "--config",
            str(path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert target.exists()
    assert "private-hash" not in result.output
    assert "imported" in result.output.lower()
    assert "work" in result.output


def test_cli_import_dry_run_leaves_destination_absent(tmp_path, minimal_config_yaml):
    path, target = configured(tmp_path, minimal_config_yaml)
    source = tmp_path / "source.session"
    make_session(source)
    result = CliRunner().invoke(
        app,
        [
            "--account",
            "work",
            "auth",
            "--method",
            "session",
            "--source",
            str(source),
            "--dry-run",
            "--config",
            str(path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert not target.parent.exists()


def test_cli_rejects_import_flags_for_code_login(tmp_path, minimal_config_yaml):
    path, _ = configured(tmp_path, minimal_config_yaml)
    source = tmp_path / "source.session"
    make_session(source)
    result = CliRunner().invoke(app, ["auth", "--source", str(source), "--config", str(path)])
    assert result.exit_code == 2
    assert "--method" in _plain(result.output)


def test_code_login_disconnects_after_failure(tmp_path, minimal_config_yaml, monkeypatch):
    from types import SimpleNamespace

    import telegram_assistant.cli.main as cli

    path, _ = configured(tmp_path, minimal_config_yaml)
    closed = []

    class Manager:
        async def state(self):
            return SimpleNamespace(authorized=False, account_label="work", session_path="session")

        async def interactive_login(self):
            raise ValueError("Invalid login code")

        async def disconnect(self):
            closed.append(True)

    monkeypatch.setattr(cli, "_build_session_manager", lambda config: Manager())
    result = CliRunner().invoke(app, ["auth", "--account", "work", "--config", str(path)])
    assert result.exit_code == 1
    assert closed == [True]


def test_code_login_dry_run_requires_import_method(tmp_path, minimal_config_yaml):
    path, target = configured(tmp_path, minimal_config_yaml)
    result = CliRunner().invoke(app, ["auth", "--dry-run", "--config", str(path)])
    assert result.exit_code == 2
    assert "require --method" in _plain(result.output)
    assert not target.exists()


def test_import_dry_run_uses_shared_cli_envelope(tmp_path, minimal_config_yaml):
    from tests.test_dry_run_contract import assert_dry_run_envelope

    path, _ = configured(tmp_path, minimal_config_yaml)
    source = tmp_path / "source.session"
    make_session(source)
    result = CliRunner().invoke(
        app,
        [
            "auth",
            "--method",
            "session",
            "--source",
            str(source),
            "--dry-run",
            "--config",
            str(path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert_dry_run_envelope(
        json.loads(result.output), command="auth.import", resolved_keys=["account_id", "method"]
    )


def test_cli_imports_passcode_tdata_without_network(tmp_path, minimal_config_yaml):
    import asyncio

    pytest.importorskip("opentele2")
    from opentele2.api import API, UseCurrentSession
    from opentele2.tl import TelegramClient

    from telegram_assistant.telegram_client.session_import import load_session_profile

    source = tmp_path / "source.session"
    make_session(source)

    async def build_tdata():
        client = TelegramClient(str(source), api=API.TelegramDesktop)
        client.UserId = 12345
        try:
            return await client.ToTDesktop(UseCurrentSession)
        finally:
            client.session.close()

    desktop = asyncio.run(build_tdata())
    folder = tmp_path / "tdata"
    desktop.SaveTData(str(folder), passcode="private-passcode")
    config, target = configured(tmp_path, minimal_config_yaml)
    result = CliRunner().invoke(
        app,
        [
            "auth",
            "--account",
            "work",
            "--method",
            "tdata",
            "--source",
            str(folder),
            "--tdata-account",
            "0",
            "--tdata-passcode",
            "--config",
            str(config),
        ],
        input="private-passcode\n",
    )
    assert result.exit_code == 0, result.output
    assert target.exists()
    assert "private-passcode" not in result.output
    assert load_session_profile(target)["lang_pack"] == "tdesktop"

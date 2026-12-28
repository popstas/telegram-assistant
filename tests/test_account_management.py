import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from telegram_assistant.account_management import add_account, modify_account


def bootstrap(tmp_path, name="first"):
    secret = tmp_path / "hash.txt"
    secret.write_text("secret-value", encoding="utf-8")
    config = tmp_path / "config.yml"
    result = asyncio.run(
        add_account(
            name,
            config=config,
            accounts_dir=tmp_path / "accounts",
            api_id=123,
            api_hash_file=secret,
        )
    )
    return config, result


def test_bootstrap_lifecycle_and_dry_run(tmp_path):
    config, result = bootstrap(tmp_path)
    before = config.read_bytes()
    response = modify_account("disable", "first", config=config, dry_run=True)
    assert response["status"] == "dry_run"
    assert config.read_bytes() == before
    modify_account("disable", "first", config=config)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["accounts"]["first"]["enabled"] is False
    assert data["default_account"] is None
    with pytest.raises(ValueError, match="disabled"):
        modify_account("set-default", "first", config=config)
    modify_account("enable", "first", config=config)
    modify_account("set-default", "first", config=config)
    modify_account("remove", "first", config=config)
    assert Path(result["storage_path"]).exists()
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["account_registry_enabled"] is True
    assert data["accounts"] == {}
    assert data["retired_account_ids"] == ["first"]
    with pytest.raises(ValueError, match="retired"):
        asyncio.run(add_account("first", config=config, accounts_dir=tmp_path / "other"))
    assert "secret-value" not in json.dumps(result)


def test_dry_run_bootstrap_has_no_writes(tmp_path):
    secret = tmp_path / "hash.txt"
    secret.write_text("secret", encoding="utf-8")
    config = tmp_path / "nested" / "config.yml"
    storage = tmp_path / "store"
    result = asyncio.run(
        add_account(
            "a", config=config, accounts_dir=storage, api_id=1, api_hash_file=secret, dry_run=True
        )
    )
    assert result["dry_run"]
    assert not config.parent.exists()
    assert not storage.exists()


def test_aliased_profiles_are_independent(tmp_path):
    config, _ = bootstrap(tmp_path)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["accounts"]["second"] = dict(data["accounts"]["first"], session_path="other.session")
    data["accounts"]["first"]["reserve_members"] = ["member"]
    data["accounts"]["second"]["reserve_members"] = data["accounts"]["first"]["reserve_members"]
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    modify_account("disable", "first", config=config)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["accounts"]["second"]["enabled"] is True
    assert data["accounts"]["second"]["reserve_members"] == ["member"]


def test_concurrent_additions_keep_both(tmp_path):
    config, _ = bootstrap(tmp_path)

    def add(name):
        return asyncio.run(add_account(name, config=config, accounts_dir=tmp_path / "accounts"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len(list(pool.map(add, ["second", "third"]))) == 2
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert set(data["accounts"]) == {"first", "second", "third"}


def test_import_bundle_and_rollback(tmp_path, monkeypatch):
    from telegram_assistant.telegram_client import session_import

    config, _ = bootstrap(tmp_path)
    source = tmp_path / "bundle"
    source.mkdir()
    session = source / "source.session"
    session.write_bytes(b"synthetic")
    (source / "source.json").write_text('{"api_id": 9, "api_hash": "private"}', encoding="utf-8")
    (source / "extra.txt").write_text("original", encoding="utf-8")
    monkeypatch.setattr(session_import, "_sqlite_format", lambda path: "telethon")

    async def fail(*args, **kwargs):
        raise ValueError("Import failed")

    monkeypatch.setattr(session_import, "import_session", fail)
    before = config.read_bytes()
    with pytest.raises(ValueError, match="Import failed"):
        asyncio.run(
            add_account("broken", config=config, accounts_dir=tmp_path / "accounts", source=source)
        )
    assert config.read_bytes() == before
    assert not (tmp_path / "accounts" / "broken").exists()
    assert not list((tmp_path / "accounts").glob(".account-*"))

    async def succeed(src, dest, **kwargs):
        dest.write_bytes(b"runtime")
        return {}

    monkeypatch.setattr(session_import, "import_session", succeed)
    asyncio.run(
        add_account("copy", config=config, accounts_dir=tmp_path / "accounts", source=source)
    )
    originals = tmp_path / "accounts" / "copy" / "originals"
    assert {p.name for p in originals.iterdir()} == {"source.session", "source.json", "extra.txt"}
    assert session.read_bytes() == b"synthetic"
    assert (tmp_path / "accounts" / "copy" / "session.session").read_bytes() == b"runtime"


def test_real_telethon_session_onboarding(tmp_path):
    from telethon.crypto import AuthKey
    from telethon.sessions import SQLiteSession

    config, _ = bootstrap(tmp_path)
    source = tmp_path / "input.session"
    session = SQLiteSession(str(source))
    session.set_dc(2, "149.154.167.51", 443)
    session.auth_key = AuthKey(bytes(range(256)))
    session.save()
    session.close()
    source.with_suffix(".json").write_text('{"id": 123}', encoding="utf-8")
    result = asyncio.run(
        add_account("imported", config=config, accounts_dir=tmp_path / "accounts", source=source)
    )
    copied = SQLiteSession(result["session_path"])
    try:
        assert copied.dc_id == 2
        assert copied.auth_key.key == bytes(range(256))
    finally:
        copied.close()


def test_cli_does_not_echo_invalid_metadata(tmp_path):
    from typer.testing import CliRunner

    from telegram_assistant.cli.accounts import accounts_app

    config, _ = bootstrap(tmp_path)
    source = tmp_path / "bad.json"
    source.write_text('{"api_hash":"super-secret",', encoding="utf-8")
    result = CliRunner().invoke(
        accounts_app,
        [
            "add",
            "--id",
            "bad",
            "--source",
            str(source),
            "--config",
            str(config),
            "--accounts-dir",
            str(tmp_path / "accounts"),
        ],
    )
    assert result.exit_code == 2
    assert "super-secret" not in result.output


def test_assigned_account_must_be_unassigned_before_removal(tmp_path):
    config, _ = bootstrap(tmp_path)
    modify_account("assign-role", "first", role="worker", config=config)
    with pytest.raises(ValueError, match="unassign"):
        modify_account("remove", "first", config=config)
    modify_account("unassign-role", "first", role="worker", config=config)
    modify_account("remove", "first", config=config)


def test_async_concurrent_imports_do_not_block_event_loop(tmp_path, monkeypatch):
    from telegram_assistant.telegram_client import session_import

    config, _ = bootstrap(tmp_path)
    source = tmp_path / "input.session"
    source.write_bytes(b"synthetic")

    async def importer(src, dest, **kwargs):
        await asyncio.sleep(0.01)
        dest.write_bytes(b"session")

    monkeypatch.setattr(session_import, "import_session", importer)

    async def run():
        return await asyncio.wait_for(
            asyncio.gather(
                *(
                    add_account(
                        name, config=config, accounts_dir=tmp_path / "accounts", source=source
                    )
                    for name in ("second", "third")
                )
            ),
            timeout=3,
        )

    assert len(asyncio.run(run())) == 2


async def test_new_config_uses_standard_app_id_json_aliases(tmp_path):
    import json

    from telegram_assistant.account_management import add_account
    from tests.test_session_import import make_session

    source = tmp_path / "source.session"
    make_session(source)
    metadata = source.with_suffix(".json")
    metadata.write_text(json.dumps({"app_id": 123, "app_hash": "test-hash"}))
    config = tmp_path / "new.yml"
    result = await add_account(
        "first",
        config=config,
        source=source,
        metadata_path=metadata,
        accounts_dir=tmp_path / "accounts",
        dry_run=True,
    )
    assert result["status"] == "dry_run"
    assert not config.exists()


def test_legacy_account_is_preserved_when_adding_profile(tmp_path):
    from telegram_assistant.config import load_config
    from telegram_assistant.telegram_client.accounts import resolve_account

    config, _ = bootstrap(tmp_path)
    raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    raw.pop("accounts")
    raw.pop("account_registry_enabled")
    raw.pop("default_account")
    raw["roles"] = {"worker": ["default"]}
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    before = load_config(config)
    old_id, old_config = resolve_account(before)
    with pytest.raises(ValueError, match="legacy account"):
        asyncio.run(add_account("default", config=config, accounts_dir=tmp_path / "other"))
    asyncio.run(add_account("new", config=config, accounts_dir=tmp_path / "accounts"))
    after = load_config(config)
    selected, selected_config = resolve_account(after)
    assert selected == old_id == "default"
    assert selected_config.telegram.session_path == old_config.telegram.session_path
    assert selected_config._operation_database_path == old_config._operation_database_path
    assert after.roles == {"worker": ["default"]}
    assert set(after.accounts) == {"default", "new"}
    assert resolve_account(after, "new")[1].telegram.session_path != old_config.telegram.session_path


def test_access_change_and_remove_are_serialized(tmp_path):
    import threading

    from telegram_assistant.account_management import append_access_rule

    config, _ = bootstrap(tmp_path)
    asyncio.run(add_account("second", config=config, accounts_dir=tmp_path / "accounts"))
    gate = threading.Barrier(2)

    def access():
        gate.wait()
        return append_access_rule({"all": True, "permission": "read"},
                                  account_id="first", config=config)

    def remove():
        gate.wait()
        return modify_account("remove", "second", config=config)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(access), pool.submit(remove)]
        for future in futures:
            future.result(timeout=5)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert "second" not in data["accounts"]
    assert "second" in data["retired_account_ids"]
    assert data["accounts"]["first"]["access"]["rules"] == [{"all": True, "permission": "read"}]


def test_unassign_role_does_not_mutate_aliased_role(tmp_path):
    config, _ = bootstrap(tmp_path)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    members = ["first"]
    data["roles"] = {"one": members, "two": members}
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    modify_account("unassign-role", "first", role="one", config=config)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["roles"] == {"two": ["first"]}


def test_access_add_rejects_role_even_on_dry_run(tmp_path):
    from typer.testing import CliRunner

    from telegram_assistant.cli.main import app

    config, _ = bootstrap(tmp_path)
    for options in ([], ["--dry-run"]):
        result = CliRunner().invoke(app, ["--role", "worker", "access", "add", "--all",
                                          "--config", str(config), *options])
        assert result.exit_code == 2
        assert "without a role" in result.output


async def test_source_bundle_cannot_contain_destination_storage(tmp_path):
    from telegram_assistant.account_management import add_account
    with pytest.raises(ValueError,match='outside'):
        await add_account('test',source=tmp_path,accounts_dir=tmp_path/'accounts',config=tmp_path/'config.yml',dry_run=True)
    assert not (tmp_path/'accounts').exists()


def test_async_concurrent_imports_single_worker_executor_no_deadlock(tmp_path, monkeypatch):
    from telegram_assistant.telegram_client import session_import

    config, _ = bootstrap(tmp_path)
    source = tmp_path / "input.session"
    source.write_bytes(b"synthetic")

    async def importer(src, dest, **kwargs):
        await asyncio.sleep(0.02)
        dest.write_bytes(b"session")

    monkeypatch.setattr(session_import, "import_session", importer)

    async def run():
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as pool:
            loop.set_default_executor(pool)
            return await asyncio.wait_for(
                asyncio.gather(
                    *(
                        add_account(
                            name,
                            config=config,
                            accounts_dir=tmp_path / "accounts",
                            source=source,
                        )
                        for name in ("second", "third")
                    )
                ),
                timeout=3,
            )

    assert len(asyncio.run(run())) == 2
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert set(data["accounts"]) == {"first", "second", "third"}


def test_add_account_default_storage_is_relative_to_config_dir_not_cwd(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "deploy" / "data"
    cfg_dir.mkdir(parents=True)
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    secret = tmp_path / "hash.txt"
    secret.write_text("secret-value", encoding="utf-8")
    config = cfg_dir / "config.yml"

    monkeypatch.chdir(other_cwd)
    result = asyncio.run(
        add_account(
            "worker1",
            config=config,
            api_id=123,
            api_hash_file=secret,
        )
    )
    expected_dir = (cfg_dir / "accounts" / "worker1").resolve()
    assert Path(result["storage_path"]) == expected_dir
    assert Path(result["session_path"]) == expected_dir / "session.session"
    assert expected_dir.is_dir()
    assert not (other_cwd / "accounts").exists()


def test_round_trip_preserves_comments_blank_lines_anchors_and_isolates_merge_mutations(
    tmp_path: Path,
) -> None:
    from telegram_assistant.account_management import append_access_rule
    from telegram_assistant.config import load_config

    config = tmp_path / "config.yml"
    config.write_text(
        """# Top-level deployment comment
telegram: &base_telegram
  api_id: 12345  # inline api_id comment
  api_hash: "shared-secret-hash"
  session_path: "data/default.session"
  main_account_label: "Base"
  default_chat_folder:
    folder_name: "Clients"
  access:
    rules:
      - folder: "Clients"
        permission: read

# Accounts section comment
accounts:
  creator:
    <<: *base_telegram
    enabled: true
    session_path: "data/creator.session"  # creator session
  worker:
    <<: *base_telegram
    enabled: true
    session_path: "data/worker.session"

default_account: worker

http:
  bearer_token: "test-bearer-token"
""",
        encoding="utf-8",
    )

    modify_account("disable", "creator", config=config)
    modify_account("enable", "creator", config=config)
    modify_account("set-default", "creator", config=config)
    modify_account("assign-role", "creator", role="ops", config=config)
    modify_account("unassign-role", "creator", role="ops", config=config)
    asyncio.run(add_account("third", config=config, accounts_dir=tmp_path / "accounts"))
    append_access_rule({"chat": -1001, "permission": "write"}, account_id="creator", config=config)
    modify_account("remove", "third", config=config)

    rendered = config.read_text(encoding="utf-8")
    assert "# Top-level deployment comment" in rendered
    assert "# inline api_id comment" in rendered
    assert "# Accounts section comment" in rendered
    assert "# creator session" in rendered
    assert "&base_telegram" in rendered
    assert "<<: *base_telegram" in rendered
    assert "\n\n# Accounts section comment" in rendered

    parsed = load_config(config)
    assert parsed.accounts["creator"].access is not None
    assert len(parsed.accounts["creator"].access.rules) == 2
    # Shared anchor and sibling account were NOT mutated by creator's access rule
    assert parsed.telegram.access is not None
    assert len(parsed.telegram.access.rules) == 1
    assert parsed.accounts["worker"].access is not None
    assert len(parsed.accounts["worker"].access.rules) == 1

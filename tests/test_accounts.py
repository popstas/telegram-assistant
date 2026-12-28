import asyncio

import pytest

from telegram_assistant.config import load_config_from_text
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    AccountSelectionError,
    resolve_account,
)


def configured(yaml):
    config = load_config_from_text(yaml)
    raw = config.telegram.model_dump()
    raw["session_path"] = "data/work/session.session"
    return type(config).model_validate({**config.model_dump(), "accounts": {"work": raw}})


def test_legacy_account(minimal_config_yaml):
    config = load_config_from_text(minimal_config_yaml)
    account_id, selected = resolve_account(config)
    assert account_id == "default"
    assert selected.telegram == config.telegram


@pytest.mark.parametrize("account_id", ["", " ", "\t"])
def test_empty_account_never_falls_back_to_default(minimal_config_yaml, account_id):
    config = configured(minimal_config_yaml).model_copy(update={"default_account": "work"})
    with pytest.raises(AccountSelectionError, match="empty"):
        resolve_account(config, account_id)


def test_named_selection_and_errors(minimal_config_yaml):
    config = configured(minimal_config_yaml)
    account_id, selected = resolve_account(config, "work")
    assert account_id == "work"
    assert selected.telegram.session_path == "data/work/session.session"
    with pytest.raises(AccountSelectionError, match="Unknown"):
        resolve_account(config, "missing")


@pytest.mark.asyncio
async def test_registry_lazy_and_concurrent(minimal_config_yaml):
    config = configured(minimal_config_yaml)
    created = []

    class Client:
        connects = 0

        async def connect(self):
            self.connects += 1
            await asyncio.sleep(0)

        async def disconnect(self):
            pass

    def factory(*args, **kwargs):
        client = Client()
        created.append(client)
        return client

    registry = AccountRegistry(config, client_factory=factory)
    assert registry.list_accounts()[0]["account_id"] == "work"
    assert not created
    manager = registry.get_manager("work")
    clients = await asyncio.gather(*(manager.get_client() for _ in range(10)))
    assert len(created) == 1
    assert len({id(client) for client in clients}) == 1
    assert created[0].connects == 1
    await registry.disconnect()


def test_selection_ambiguity_disabled_and_default(minimal_config_yaml):
    config = configured(minimal_config_yaml)
    other = config.accounts["work"].model_copy(
        update={"session_path": "data/personal/session.session"}
    )
    config = config.model_copy(update={"accounts": {**config.accounts, "personal": other}})
    with pytest.raises(AccountSelectionError, match="ambiguous"):
        resolve_account(config)
    assert (
        resolve_account(config.model_copy(update={"default_account": "personal"}))[0] == "personal"
    )
    disabled = other.model_copy(update={"enabled": False})
    config = config.model_copy(
        update={"accounts": {"work": config.accounts["work"], "personal": disabled}}
    )
    with pytest.raises(AccountSelectionError, match="disabled"):
        resolve_account(config, "personal")
    assert resolve_account(config)[0] == "work"


@pytest.mark.asyncio
async def test_disconnect_continues_after_failure(minimal_config_yaml):
    config = configured(minimal_config_yaml)
    other = config.accounts["work"].model_copy(
        update={"session_path": "data/personal/session.session"}
    )
    config = config.model_copy(update={"accounts": {**config.accounts, "personal": other}})
    closed = []

    class Client:
        def __init__(self, path):
            self.path = path

        async def connect(self):
            pass

        async def disconnect(self):
            closed.append(self.path)
            if "work" in self.path:
                raise RuntimeError("disconnect failed")

    registry = AccountRegistry(config, client_factory=lambda path, *args, **kwargs: Client(path))
    await registry.get_manager("work").get_client()
    await registry.get_manager("personal").get_client()
    with pytest.raises(ExceptionGroup):
        await registry.disconnect()
    assert len(closed) == 2


def test_resolved_identity_and_operation_path(minimal_config_yaml):
    config = configured(minimal_config_yaml)
    _, effective = resolve_account(config, "work")
    assert effective.account_id == "work"
    assert effective._operation_database_path.endswith("state.db")
    assert effective._operation_database_path != "data/work/state.db"
    assert config.account_id == "default"


def test_config_rejects_telethon_session_path_aliases(minimal_config_yaml, tmp_path):
    import yaml

    from telegram_assistant.config import ConfigError

    raw = yaml.safe_load(minimal_config_yaml)
    first = {**raw["telegram"], "session_path": str(tmp_path / "same")}
    second = {**raw["telegram"], "session_path": str(tmp_path / "same.session")}
    raw["accounts"] = {"first": first, "second": second}
    with pytest.raises(ConfigError, match="distinct"):
        load_config_from_text(yaml.safe_dump(raw))


@pytest.mark.asyncio
async def test_shutdown_disconnects_accounts_concurrently(minimal_config_yaml):
    config = configured(minimal_config_yaml)
    personal = config.accounts["work"].model_copy(
        update={"session_path": "data/personal/session.session"}
    )
    config = config.model_copy(update={"accounts": {**config.accounts, "personal": personal}})
    both_closing = asyncio.Event()
    closing = set()

    class Client:
        def __init__(self, path, *args, **kwargs):
            self.path = path

        async def connect(self):
            pass

        async def disconnect(self):
            closing.add(self.path)
            if len(closing) == 2:
                both_closing.set()
            await asyncio.wait_for(both_closing.wait(), 1)

    registry = AccountRegistry(config, client_factory=Client)
    await registry.get_manager("work").get_client()
    await registry.get_manager("personal").get_client()
    await registry.disconnect()
    assert len(closing) == 2


@pytest.mark.asyncio
async def test_session_manager_refuses_in_progress_import(minimal_config_yaml, tmp_path):
    from telegram_assistant.telegram_client.session import TelethonSessionManager

    config = load_config_from_text(minimal_config_yaml)
    config.telegram.session_path = str(tmp_path / "account")
    (tmp_path / "account.session.import-lock").mkdir()

    def factory(*args, **kwargs):
        raise AssertionError("Opened a session while import is in progress")

    manager = TelethonSessionManager(config.telegram, client_factory=factory)
    with pytest.raises(RuntimeError, match="import"):
        await manager.get_client()


@pytest.mark.asyncio
async def test_client_reconnects_after_transport_disconnect(minimal_config_yaml):
    config = configured(minimal_config_yaml)

    class Client:
        connected = False
        connects = 0

        def is_connected(self):
            return self.connected

        async def connect(self):
            self.connected = True
            self.connects += 1

        async def disconnect(self):
            self.connected = False

    client = Client()
    registry = AccountRegistry(config, client_factory=lambda *args, **kwargs: client)
    manager = registry.get_manager("work")
    await manager.get_client()
    client.connected = False
    assert await manager.get_client() is client
    assert client.connects == 2
    await registry.disconnect()


def test_catalog_default_matches_only_enabled_profile(minimal_config_yaml):
    config = configured(minimal_config_yaml)
    disabled = config.accounts["work"].model_copy(
        update={"enabled": False, "session_path": "data/disabled/session.session"}
    )
    config = config.model_copy(update={"accounts": {**config.accounts, "disabled": disabled}})
    accounts = AccountRegistry(config).list_accounts()
    assert [account["account_id"] for account in accounts if account["default"]] == ["work"]

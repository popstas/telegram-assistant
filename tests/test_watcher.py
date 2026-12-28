import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from telegram_assistant.config import load_config_from_text
from telegram_assistant.watcher import WatcherStore, WatcherSupervisor


def test_journal_deduplicates_namespaces_retention_and_cursor(tmp_path):
    store = WatcherStore(tmp_path / "journal.db", retain=2)
    first = store.append("first", "watcher", 10, 1, "new", {"text": "one"})
    assert store.append("first", "watcher", 10, 1, "new", {"text": "one"}) == first
    store.append("second", "watcher", 10, 1, "new", {"text": "one"})
    last = store.append("first", "watcher", 10, 2, "edited", {"text": "two"})
    assert len(WatcherStore(store.path, retain=2).events()["events"]) == 2
    result = store.events(account_id="first")
    assert result["next_cursor"] == last
    assert len(result["events"]) == 1
    assert store.events(after=first)["cursor_gap"] is True


@pytest.mark.asyncio
async def test_supervisor_records_allowed_events_and_replaces_account(
    tmp_path, minimal_config_yaml
):
    config = load_config_from_text(minimal_config_yaml)
    profile = config.telegram.model_dump()
    from telegram_assistant.config.models import AppConfig

    config = AppConfig.model_validate(
        {
            **config.model_dump(),
            "accounts": {
                key: {
                    **profile,
                    "session_path": str(tmp_path / key / "session.session"),
                    "access": {
                        "rules": [
                            {"chat": 10, "permission": "read"},
                            {"chat": 777000, "permission": "read"},
                        ]
                    },
                }
                for key in ["one", "two"]
            },
            "roles": {"watcher": ["one", "two"]},
            "watcher": {"enabled": True, "poll_interval_seconds": 0.02},
        }
    )

    class Client:
        healthy = True

        def __init__(self):
            self.handlers = []

        async def get_entity(self, peer):
            return SimpleNamespace(id=peer.user_id, first_name="Allowed", username=None)

        async def is_user_authorized(self):
            return self.healthy

        def add_event_handler(self, callback, builder):
            self.handlers.append((callback, builder))

        def remove_event_handler(self, callback, builder):
            self.handlers.remove((callback, builder))

        async def catch_up(self):
            pass

    clients = {key: Client() for key in ["one", "two"]}

    class Runtime:
        invalid = False

        def _check_available(self):
            if self.invalid:
                raise RuntimeError("restart required")

        managers = {}

        def get_manager(self, key):
            if key not in self.managers:

                class Manager:
                    hook = None

                    def configure_watcher(self, hook):
                        self.hook = hook

                    async def get_client(self, **kwargs):
                        if self.hook and not clients[key].handlers:
                            await self.hook(clients[key])
                        return clients[key]

                    async def disconnect(self):
                        pass

                self.managers[key] = Manager()
            return self.managers[key]

        class Registry:
            def resolve(self, key):
                return key, config.model_copy(update={"telegram": config.accounts[key]})

        registry = Registry()

        async def resolve_role(self, role, **kwargs):
            return next(key for key in ["one", "two"] if clients[key].healthy)

    runtime = Runtime()
    watcher = WatcherSupervisor(config, runtime, tmp_path / "journal.db")

    async def until(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)

    await watcher.start()
    try:
        await until(lambda: len(clients["one"].handlers) == 3)
        handler = clients["one"].handlers[0][0]
        message = SimpleNamespace(
            id=1, message="hello", date=datetime.now(UTC), out=False, media=None
        )
        await handler(SimpleNamespace(chat_id=10, message=message))
        await handler(SimpleNamespace(chat_id=99, message=message))
        await handler(SimpleNamespace(chat_id=777000, message=message))
        await watcher.drain()
        recorded = watcher.store.events()["events"]
        assert [row["chat_id"] for row in recorded] == [10, 777000]
        assert recorded[1]["payload"]["text"] is None
        clients["one"].healthy = False
        await until(lambda: len(clients["two"].handlers) == 3)
        assert clients["one"].handlers == []
        runtime.invalid = True
        with pytest.raises(RuntimeError):
            await clients["two"].handlers[0][0](SimpleNamespace(chat_id=10, message=message))
    finally:
        await watcher.stop()
    assert not clients["one"].handlers and not clients["two"].handlers
    assert watcher.store.status()["watchers"][0]["status"] == "stopped"


@pytest.mark.asyncio
async def test_disabled_watcher_creates_no_database(tmp_path, minimal_config_yaml):
    config = load_config_from_text(minimal_config_yaml)
    supervisor = WatcherSupervisor(config, None, tmp_path / "journal.db")
    await supervisor.start()
    await supervisor.stop()
    assert not (tmp_path / "journal.db").exists()


def test_journal_visibility_tracks_current_policy_and_enabled_state(tmp_path, minimal_config_yaml):
    from telegram_assistant.watcher import access_fingerprint, allowed_events

    config = load_config_from_text(minimal_config_yaml)
    store = WatcherStore(tmp_path / "journal.db")
    store.append(
        "default",
        "watcher",
        10,
        1,
        "new",
        {"text": "private"},
        policy_fingerprint=access_fingerprint(config.telegram.access),
    )
    assert len(allowed_events(store, config)["events"]) == 1
    from telegram_assistant.config.models import AccessConfig

    changed = config.model_copy(deep=True)
    changed.telegram.access = AccessConfig(rules=[])
    assert allowed_events(store, changed)["events"] == []
    removed = config.model_copy(update={"account_registry_enabled": True, "accounts": {}})
    assert allowed_events(store, removed)["events"] == []


def test_foreground_watcher_detects_config_change(tmp_path, minimal_config_yaml):
    import yaml

    from telegram_assistant.watcher import WatcherSupervisor

    config = load_config_from_text(minimal_config_yaml)
    path = tmp_path / "config.yml"
    path.write_text(minimal_config_yaml)

    class Runtime:
        changed = False

        def invalidate(self, new):
            self.changed = True

    runtime = Runtime()
    supervisor = WatcherSupervisor(config, runtime, tmp_path / "journal.db", config_path=path)
    assert supervisor._check_config()
    data = yaml.safe_load(minimal_config_yaml)
    data["telegram"]["access"] = {"rules": []}
    path.write_text(yaml.safe_dump(data))
    assert not supervisor._check_config()
    assert runtime.changed


def test_watcher_rejects_global_role_before_reading_journal(monkeypatch):
    from typer.testing import CliRunner

    from telegram_assistant.cli import watcher
    from telegram_assistant.cli.main import app

    def forbidden(*args, **kwargs):
        raise AssertionError("The role selector was silently ignored")

    monkeypatch.setattr(watcher, "_store", forbidden)
    result = CliRunner().invoke(app, ["--role", "watcher", "watcher", "events"])
    assert result.exit_code == 2, result.output


async def test_watcher_configures_recovery_and_handlers_before_connect(
    tmp_path, minimal_config_yaml, monkeypatch
):
    from telegram_assistant.telegram_client import session_import
    from telegram_assistant.telegram_client.session import TelethonSessionManager

    order = []

    class Client:
        async def connect(self):
            order.append("connect")
            assert order == ["handlers", "connect"]

        async def disconnect(self):
            pass

    def factory(*args, **kwargs):
        assert kwargs["catch_up"] is True
        return Client()

    monkeypatch.setattr(session_import, "create_session_client", factory)
    config = load_config_from_text(minimal_config_yaml)
    config.telegram.session_path = str(tmp_path / "session")
    manager = TelethonSessionManager(config.telegram)

    async def attach(client):
        order.append("handlers")

    manager.configure_watcher(attach)
    await manager.get_client()
    await manager.disconnect()
    assert order == ["handlers", "connect"]


async def test_archive_rechecks_current_read_and_reports_unavailable(
    tmp_path, minimal_config_yaml, monkeypatch
):
    import telegram_assistant.watcher as module
    from telegram_assistant.config.models import AccessConfig, AccessRule

    config = load_config_from_text(minimal_config_yaml)
    config.telegram.access = AccessConfig(
        rules=[AccessRule.model_validate({"all": True, "permission": "read"})]
    )
    store = WatcherStore(tmp_path / "journal.db")
    store.append(
        "default",
        "watcher",
        10,
        1,
        "new",
        {"text": "secret"},
        policy_fingerprint=module.access_fingerprint(config.telegram.access),
    )

    class Client:
        authorized = True

        async def is_user_authorized(self):
            return self.authorized

    client = Client()

    class Manager:
        async def get_client(self, **kwargs):
            return client

    class Runtime:
        class Registry:
            def resolve(self, account):
                return account, config

        registry = Registry()

        def _check_available(self):
            pass

        def get_manager(self, account):
            return Manager()

    class Authorizer:
        allowed = True

        def __init__(self, *args, **kwargs):
            pass

        async def allows(self, *args):
            return self.allowed

    monkeypatch.setattr(module, "Authorizer", Authorizer)
    assert len((await module.read_authorized_events(store, config, Runtime()))["events"]) == 1
    Authorizer.allowed = False
    assert (await module.read_authorized_events(store, config, Runtime()))["events"] == []
    client.authorized = False
    with pytest.raises(module.WatcherAccessUnavailable):
        await module.read_authorized_events(store, config, Runtime())

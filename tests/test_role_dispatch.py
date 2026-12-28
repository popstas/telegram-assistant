import asyncio
from types import SimpleNamespace

import pytest
import yaml
from telethon import TelegramClient
from telethon.errors import FloodWaitError as TelethonFloodWaitError
from telethon.tl.functions.updates import GetStateRequest

from telegram_assistant.config import ConfigError, load_config_from_text
from telegram_assistant.telegram_client.accounts import (
    AccountRegistry,
    AccountSelectionError,
    probe_role_manager,
)
from telegram_assistant.worker.queue import FloodWaitError


@pytest.fixture
def role_raw_config(minimal_config_yaml, tmp_path):
    raw = yaml.safe_load(minimal_config_yaml)
    raw["accounts"] = {
        account_id: {
            **raw["telegram"],
            "session_path": str(tmp_path / account_id / "session.session"),
            "enabled": account_id != "disabled",
        }
        for account_id in ("disabled", "primary", "reserve")
    }
    return raw


@pytest.mark.parametrize(
    "roles",
    [
        {"invalid/role": ["primary"]},
        {"worker": []},
        {"worker": ["primary", "primary"]},
        {"worker": ["unknown"]},
    ],
)
def test_invalid_role_pools_are_rejected(role_raw_config, roles):
    role_raw_config["roles"] = roles
    with pytest.raises(ConfigError, match=r"Role"):
        load_config_from_text(yaml.safe_dump(role_raw_config))


def test_watcher_cannot_start_without_configured_pool(role_raw_config):
    role_raw_config["watcher"] = {"enabled": True}
    with pytest.raises(ConfigError, match="Watcher role"):
        load_config_from_text(yaml.safe_dump(role_raw_config))


def test_legacy_config_can_define_default_account_as_role_member(minimal_config_yaml):
    config = load_config_from_text(minimal_config_yaml + "\nroles: {watcher: [default]}")
    assert config.roles == {"watcher": ["default"]}


def test_managed_empty_registry_does_not_restore_legacy_account(minimal_config_yaml):
    config = load_config_from_text(minimal_config_yaml + "\naccount_registry_enabled: true")
    registry = AccountRegistry(config)
    assert registry.list_accounts() == []
    with pytest.raises(AccountSelectionError, match="No enabled"):
        registry.resolve()


def test_retired_account_id_cannot_be_reused(role_raw_config):
    role_raw_config["retired_account_ids"] = ["primary"]
    with pytest.raises(ConfigError, match="cannot be reused"):
        load_config_from_text(yaml.safe_dump(role_raw_config))


@pytest.fixture
def role_config(role_raw_config):
    role_raw_config["roles"] = {
        "creator": ["primary"],
        "worker": ["disabled", "primary", "reserve"],
    }
    return load_config_from_text(yaml.safe_dump(role_raw_config))


@pytest.mark.asyncio
async def test_fallback_is_before_binding_and_never_switches_a_bound_request(role_config, tmp_path):
    db = tmp_path / "state.db"
    registry = AccountRegistry(role_config)
    calls = []
    authorized = {"primary": False, "reserve": True}

    async def probe(account_id):
        calls.append(account_id)
        return authorized[account_id]

    assert (
        await registry.resolve_role(
            "worker",
            "request-1",
            write=True,
            database_path=db,
            probe=probe,
            fingerprint="message-1",
        )
        == "reserve"
    )
    assert calls == ["primary", "reserve"]
    calls.clear()
    authorized.update(primary=True, reserve=False)

    with pytest.raises(AccountSelectionError, match="needs review"):
        await registry.resolve_role(
            "worker",
            "request-1",
            write=True,
            database_path=db,
            probe=probe,
            fingerprint="message-1",
        )
    assert calls == ["reserve"]
    assert (await registry.role_assignment("request-1", database_path=db)).account_id == "reserve"
    assert await registry.resolve_role("worker", database_path=db, probe=probe) == "primary"


@pytest.mark.asyncio
async def test_conflicting_role_and_intent_reject_before_probe(role_config, tmp_path):
    db = tmp_path / "state.db"
    registry = AccountRegistry(role_config)

    async def authorized(account_id):
        return account_id == "primary"

    async def disallowed_probe(account_id):
        raise AssertionError(f"Unexpected probe of {account_id}")

    await registry.resolve_role(
        "worker",
        "request-1",
        write=True,
        database_path=db,
        probe=authorized,
        fingerprint="message-1",
    )
    for role, fingerprint in [("creator", "message-1"), ("worker", "message-2")]:
        with pytest.raises(AccountSelectionError, match="already bound"):
            await registry.resolve_role(
                role,
                "request-1",
                write=True,
                database_path=db,
                probe=disallowed_probe,
                fingerprint=fingerprint,
            )


@pytest.mark.asyncio
async def test_concurrent_registries_use_one_committed_account(role_config, tmp_path):
    db = tmp_path / "state.db"
    primary = AccountRegistry(role_config)
    reserve = AccountRegistry(role_config)
    primary_probing = asyncio.Event()
    reserve_bound = asyncio.Event()

    async def probe_primary(account_id):
        if account_id == "primary":
            primary_probing.set()
            await reserve_bound.wait()
        return True

    async def probe_reserve(account_id):
        return account_id == "reserve"

    first = asyncio.create_task(
        primary.resolve_role(
            "worker", "request-1", write=True, database_path=db, probe=probe_primary
        )
    )
    await asyncio.wait_for(primary_probing.wait(), 2)
    assert (
        await reserve.resolve_role(
            "worker",
            "request-1",
            write=True,
            database_path=db,
            probe=probe_reserve,
        )
        == "reserve"
    )
    reserve_bound.set()
    assert await first == "reserve"
    assert (await primary.role_assignment("request-1", database_path=db)).account_id == "reserve"


@pytest.mark.asyncio
async def test_probe_flood_wait_does_not_skip_to_another_account(role_config, tmp_path):
    registry = AccountRegistry(role_config)
    calls = []

    async def probe(account_id):
        calls.append(account_id)
        raise FloodWaitError(30.0)

    with pytest.raises(FloodWaitError) as error:
        await registry.resolve_role("worker", database_path=tmp_path / "state.db", probe=probe)
    assert error.value.seconds == 30
    assert calls == ["primary"]


@pytest.mark.asyncio
async def test_real_telethon_probe_does_not_use_error_swallowing_auth_cache(role_config, tmp_path):
    class Client(TelegramClient):
        async def __call__(self, request, *, flood_sleep_threshold=None):
            assert isinstance(request, GetStateRequest)
            assert flood_sleep_threshold == 0
            raise TelethonFloodWaitError(request, capture=29)

        async def is_user_authorized(self):
            return False

    client = object.__new__(Client)

    async def get_client(*, quiet=False):
        return client

    manager = SimpleNamespace(session_path=str(tmp_path / "session"), get_client=get_client)
    registry = AccountRegistry(role_config)

    async def probe(account_id):
        assert account_id == "primary"
        return await probe_role_manager(manager)

    with pytest.raises(FloodWaitError) as error:
        await registry.resolve_role("worker", database_path=tmp_path / "state.db", probe=probe)
    assert error.value.seconds == 29


def test_preview_and_execution_share_role_intent():
    from telegram_assistant.telegram_client.roles import request_fingerprint
    assert request_fingerprint('cli','profile set-username',{'username':'newname','dry_run':True}) == request_fingerprint('cli','profile set-username',{'username':'newname','dry_run':False})

@pytest.mark.asyncio
async def test_bound_executor_removed_from_role_is_not_reused(role_config,tmp_path):
    from telegram_assistant.telegram_client.accounts import RoleAssignmentUnavailable
    db = tmp_path/'bound.db'
    registry = AccountRegistry(role_config)
    async def probe(account_id):
        return True
    selected = await registry.resolve_role('worker','withdrawn-request',write=True,database_path=db,probe=probe)
    changed = role_config.model_copy(update={'roles':{**role_config.roles,'worker':[key for key in role_config.roles['worker'] if key != selected]}})
    newer = AccountRegistry(changed)
    async def forbidden_probe(account_id):
        raise AssertionError('A withdrawn executor was probed')
    with pytest.raises(RoleAssignmentUnavailable):
        await newer.resolve_role('worker','withdrawn-request',write=True,database_path=db,probe=forbidden_probe)


def test_request_fingerprint_strips_secrets_and_secret_str():
    from pydantic import SecretStr

    from telegram_assistant.telegram_client.roles import (
        _sanitize_fingerprint_value,
        request_fingerprint,
    )

    fp_a = request_fingerprint(
        "cli",
        "chats transfer-ownership",
        {
            "chat_id": -1001,
            "user": "@alice",
            "password": "first-password",
            "passwd": "p1",
            "secret": "s1",
            "access_token": "t1",
            "api_hash": "h1",
            "passphrase": "pp1",
            "authorization": "Bearer abc",
            "cookie": "sid=1",
            "credential": "c1",
            "nested": {
                "keep": "same",
                "two_fa_password": "nested-secret-a",
                "holder": SecretStr("top-secret-a"),
                "dry_run": True,
            },
            "items": [SecretStr("list-secret-a"), {"token": "tok-a", "id": 7}],
            "dry_run": True,
        },
    )
    fp_b = request_fingerprint(
        "cli",
        "chats transfer-ownership",
        {
            "chat_id": -1001,
            "user": "@alice",
            "password": "different-password",
            "passwd": "p2",
            "secret": "s2",
            "access_token": "t2",
            "api_hash": "h2",
            "passphrase": "pp2",
            "authorization": "Bearer xyz",
            "cookie": "sid=2",
            "credential": "c2",
            "nested": {
                "keep": "same",
                "two_fa_password": "nested-secret-b",
                "holder": SecretStr("top-secret-b"),
                "dry_run": False,
            },
            "items": [SecretStr("list-secret-b"), {"token": "tok-b", "id": 7}],
            "dry_run": False,
        },
    )
    assert fp_a == fp_b

    sanitized = _sanitize_fingerprint_value(
        {
            "password": "raw-secret-value",
            "nested": {"api_hash": "raw-hash", "value": SecretStr("wrapped-secret")},
            "keep": "ok",
        }
    )
    assert sanitized == {"nested": {}, "keep": "ok"}

    # Non-secret field differences still change the fingerprint.
    fp_other = request_fingerprint(
        "cli",
        "chats transfer-ownership",
        {"chat_id": -1002, "user": "@alice", "password": "first-password"},
    )
    assert fp_other != fp_a


@pytest.mark.asyncio
async def test_http_role_middleware_strips_secrets_from_intent_hash(role_config, tmp_path):
    import httpx

    from telegram_assistant.http_api.app import create_app

    app = create_app(role_config, database_path=tmp_path / "http_fp.db")

    class _AuthorizedClient:
        def __init__(self, path, *args, **kwargs):
            self.path = path

        async def connect(self):
            pass

        async def is_user_authorized(self):
            return True

        async def disconnect(self):
            pass

    app.state.account_runtime.registry = AccountRegistry(
        role_config, client_factory=_AuthorizedClient
    )
    headers = {
        "Authorization": f"Bearer {role_config.http.bearer_token}",
        "X-Telegram-Role": "worker",
        "X-Telegram-Request-ID": "secret-intent-1",
    }
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r1 = await client.post(
                "/telegram/messages",
                headers=headers,
                json={"password": "pw1", "nested": {"token": "t1"}, "dry_run": True},
            )
            assert r1.status_code == 422
            # Same non-secret intent with a different password/token must NOT 409 conflict!
            r2 = await client.post(
                "/telegram/messages",
                headers=headers,
                json={"password": "pw2", "nested": {"token": "t2"}, "dry_run": False},
            )
            assert r2.status_code == 422

            # Non-JSON raw body does not hash the raw secret bytes directly.
            headers_raw = {**headers, "X-Telegram-Request-ID": "raw-intent-1"}
            r3 = await client.post(
                "/telegram/messages",
                headers={**headers_raw, "Content-Type": "text/plain"},
                content=b"password=1111",
            )
            assert r3.status_code == 422
            r4 = await client.post(
                "/telegram/messages",
                headers={**headers_raw, "Content-Type": "text/plain"},
                content=b"password=2222",
            )
            assert r4.status_code == 422
    finally:
        await app.state.account_runtime.disconnect()

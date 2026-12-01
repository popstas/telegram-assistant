"""HTTP account dispatch uses authenticated request-local application state."""

import asyncio

import httpx
import pytest
from fastapi import HTTPException, Request

from telegram_assistant.config import load_config_from_text
from telegram_assistant.http_api.app import create_app
from telegram_assistant.telegram_client.accounts import AccountRegistry


@pytest.mark.asyncio
async def test_auth_failure_and_catalog_do_not_connect(account_app):
    app, config, calls = account_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for headers, status in [({}, 401), ({"Authorization": "Bearer wrong"}, 403)]:
            result = await client.get(
                "/telegram/whoami", headers={**headers, "X-Telegram-Account": "sales"}
            )
            assert result.status_code == status
        result = await client.get(
            "/accounts", headers={"Authorization": f"Bearer {config.http.bearer_token}"}
        )
        assert result.status_code == 200
        assert {item["account_id"] for item in result.json()["accounts"]} == {"sales", "finance"}
        assert config.telegram.api_hash not in result.text
    assert calls == []


@pytest.mark.asyncio
async def test_selection_errors_and_simultaneous_state_isolation(account_app):
    app, config, calls = account_app
    headers = {"Authorization": f"Bearer {config.http.bearer_token}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/telegram/whoami", headers=headers)).status_code == 400
        assert (
            await client.get(
                "/telegram/whoami", headers={**headers, "X-Telegram-Account": "missing"}
            )
        ).status_code == 400
        assert calls == []
        results = await asyncio.gather(
            *(
                client.get("/telegram/whoami", headers={**headers, "X-Telegram-Account": name})
                for name in ("sales", "finance", "sales")
            )
        )
        assert all(result.status_code == 200 for result in results)
        assert [result.headers["X-Telegram-Account"] for result in results] == [
            "sales",
            "finance",
            "sales",
        ]
    assert len([call for call in calls if call[0] == "connect"]) == 2
    sales, finance = await asyncio.gather(
        app.state.account_runtime.get_state("sales"), app.state.account_runtime.get_state("finance")
    )
    assert sales is not finance
    assert sales.operation_store.account_id == "sales"
    assert finance.operation_store.account_id == "finance"
    assert sales.sent_message_registry is not finance.sent_message_registry
    assert (
        sales.folder_membership_cache._database_path
        != finance.folder_membership_cache._database_path
    )
    sales.folder_membership_cache.save({1: ("Clients", {123})}, fetched_at=100)
    assert finance.folder_membership_cache.load() is None
    assert sales.rate_gate_store._database_path != finance.rate_gate_store._database_path
    assert sales.rate_gate_store.reserve("same-chat", 10, 100) == 0
    assert sales.rate_gate_store.reserve("same-chat", 10, 100) == 10
    assert finance.rate_gate_store.reserve("same-chat", 10, 100) == 0
    await app.state.account_runtime.disconnect()
    assert len([call for call in calls if call[0] == "disconnect"]) == 2


@pytest.mark.asyncio
async def test_shutdown_closes_all_and_startup_is_lazy(account_app):
    app, config, calls = account_app
    async with app.router.lifespan_context(app):
        assert calls == []
        await app.state.account_runtime.get_state("sales")
        await app.state.account_runtime.get_state("finance")
    assert len([call for call in calls if call[0] == "disconnect"]) == 2


@pytest.mark.asyncio
async def test_reload_fails_closed_for_existing_account(account_app):
    app, config, calls = account_app
    runtime = app.state.account_runtime
    await runtime.get_state("sales")
    runtime.invalidate(config.model_copy(update={"default_account": "finance"}))
    with pytest.raises(HTTPException, match="restart"):
        await runtime.get_state("sales")
    await runtime.disconnect()


@pytest.mark.asyncio
async def test_health_disabled_and_unauthorized_account(account_app):
    app, config, calls = account_app
    profiles = dict(config.accounts)
    profiles["finance"] = profiles["finance"].model_copy(update={"enabled": False})
    updated = config.model_copy(update={"accounts": profiles})
    app.state.account_runtime.registry = AccountRegistry(
        updated, client_factory=lambda *args, **kwargs: None
    )
    app.state.config = updated
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.get("/health", headers={"X-Telegram-Account": "missing"})
        assert result.status_code == 200
        headers = {
            "Authorization": f"Bearer {config.http.bearer_token}",
            "X-Telegram-Account": "finance",
        }
        result = await client.get("/telegram/whoami", headers=headers)
        assert result.status_code == 400
        assert "disabled" in result.text
    assert calls == []


@pytest.mark.asyncio
async def test_actual_reload_disables_old_child_before_reconnect(
    account_app, tmp_path, monkeypatch
):
    import yaml

    from telegram_assistant.http_api import app as app_module

    _, config, calls = account_app
    data = tmp_path / "data"
    data.mkdir()
    path = data / "config.yml"
    path.write_text(yaml.safe_dump(config.model_dump()))
    monkeypatch.chdir(tmp_path)
    app = app_module.create_app(database_path=tmp_path / "shared.db")
    app.state.account_runtime.registry = account_app[0].state.account_runtime.registry
    headers = {"Authorization": f"Bearer {config.http.bearer_token}", "X-Telegram-Account": "sales"}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/telegram/whoami", headers=headers)).status_code == 200
            raw = config.model_dump()
            raw["accounts"]["sales"]["enabled"] = False
            path.write_text(yaml.safe_dump(raw))
            app.state.config_watcher._on_reload()
            assert (await client.get("/telegram/whoami", headers=headers)).status_code == 503
            # Removing all profiles must not bypass the invalidated runtime.
            raw["accounts"] = {}
            path.write_text(yaml.safe_dump(raw))
            app.state.config_watcher._on_reload()
            assert (await client.get("/telegram/whoami", headers=headers)).status_code == 503
    assert len([call for call in calls if call[0] == "connect"]) == 1
    assert len([call for call in calls if call[0] == "disconnect"]) == 1


@pytest.mark.asyncio
async def test_legacy_explicit_default_preserves_injected_state(minimal_config_yaml, tmp_path):
    config = load_config_from_text(minimal_config_yaml)
    marker = object()
    app = create_app(config, session_manager=marker, database_path=tmp_path / "legacy.db")
    assert await app.state.account_runtime.get_state("default") is app.state
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        result = await client.get(
            "/telegram/whoami",
            headers={
                "Authorization": f"Bearer {config.http.bearer_token}",
                "X-Telegram-Account": "default",
            },
        )
        assert result.status_code == 200
        assert app.state.session_manager is marker


@pytest.mark.asyncio
async def test_unauthorized_account_returns_explicit_503(account_app):
    app, config, calls = account_app

    class UnauthorizedClient:
        async def connect(self):
            calls.append(("connect", "sales"))

        async def is_user_authorized(self):
            return False

        async def disconnect(self):
            calls.append(("disconnect", "sales"))

    app.state.account_runtime.registry = AccountRegistry(
        config, client_factory=lambda *args, **kwargs: UnauthorizedClient()
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/telegram/whoami",
            headers={
                "Authorization": f"Bearer {config.http.bearer_token}",
                "X-Telegram-Account": "sales",
            },
        )
        assert response.status_code == 503
        assert response.json()["detail"] == {"error": "account_unauthorized", "account_id": "sales"}
    await app.state.account_runtime.disconnect()


@pytest.mark.asyncio
async def test_slow_connection_does_not_block_another_account(account_app):
    app, config, calls = account_app
    started = asyncio.Event()
    release = asyncio.Event()

    class Client:
        def __init__(self, path, *args, **kwargs):
            self.path = path

        async def connect(self):
            if "sales" in self.path:
                started.set()
                await release.wait()

        async def is_user_authorized(self):
            return True

        async def disconnect(self):
            pass

    app.state.account_runtime.registry = AccountRegistry(config, client_factory=Client)
    runtime = app.state.account_runtime
    sales = asyncio.create_task(runtime.get_state("sales"))
    try:
        await asyncio.wait_for(started.wait(), 1)
        finance = await asyncio.wait_for(runtime.get_state("finance"), 1)
        assert finance.config.account_id == "finance"
        assert not sales.done()
    finally:
        release.set()
        await sales
        await runtime.disconnect()


@pytest.mark.asyncio
async def test_concurrent_http_writes_keep_account_identity(account_app):
    from starlette.responses import JSONResponse

    app, config, calls = account_app
    runtime = app.state.account_runtime
    states = await asyncio.gather(runtime.get_state("sales"), runtime.get_state("finance"))
    entered = set()
    release = asyncio.Event()
    for state in states:
        child = runtime._apps[state.config.account_id]

        @child.post("/telegram/test-write")
        async def perform_write(request: Request):
            account_id = request.app.state.config.account_id
            entered.add(account_id)
            if len(entered) == 2:
                release.set()
            await asyncio.wait_for(release.wait(), 1)
            store = request.app.state.operation_store
            operation = store.begin_operation(
                operation_type="test_write",
                idempotency_key=f"{account_id}-write",
                request_payload={},
            ).operation
            return JSONResponse({"account_id": operation.account_id})

    headers = {"Authorization": f"Bearer {config.http.bearer_token}"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            results = await asyncio.gather(
                *(
                    client.post(
                        "/telegram/test-write", headers={**headers, "X-Telegram-Account": name}
                    )
                    for name in ("sales", "finance")
                )
            )
        assert [result.json()["account_id"] for result in results] == ["sales", "finance"]
    finally:
        await runtime.disconnect()

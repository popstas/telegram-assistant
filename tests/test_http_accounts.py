import asyncio
from types import SimpleNamespace

import pytest

from telegram_assistant.config.loader import load_config_from_text
from telegram_assistant.config.models import TelegramAccountConfig
from telegram_assistant.http_api.app import create_app
from telegram_assistant.telegram_client.accounts import AccountRegistry


@pytest.mark.asyncio
async def test_parallel_account_states_keep_identity_and_stores_separate(
    minimal_config_yaml, tmp_path
):
    config = load_config_from_text(minimal_config_yaml)
    profiles = {
        name: TelegramAccountConfig.model_validate(
            {
                **config.telegram.model_dump(),
                "session_path": str(tmp_path / name / "session.session"),
            }
        )
        for name in ("sales", "finance")
    }
    config = config.model_copy(update={"accounts": profiles})

    class Client:
        def __init__(self, path, *args, **kwargs):
            self.path = path

        async def connect(self):
            await asyncio.sleep(0)

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=self.path)

        async def disconnect(self):
            pass

    registry = AccountRegistry(config, client_factory=Client)
    app = create_app(config, database_path=tmp_path / "shared.db")
    runtime = app.state.account_runtime
    runtime.registry = registry
    a, b = await asyncio.gather(runtime.get_state("sales"), runtime.get_state("finance"))
    assert a.config.account_id == "sales"
    assert b.config.account_id == "finance"
    assert a.session_manager is not b.session_manager
    assert a.sent_message_registry is not b.sent_message_registry
    assert a.operation_store.account_id == "sales"
    assert b.operation_store.account_id == "finance"
    assert await runtime.get_state("sales") is a
    await registry.disconnect()

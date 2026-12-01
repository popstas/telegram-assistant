"""CLI operations for the selected account's profile and recent dialogs."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any

import typer

from telegram_assistant.account_operations import (
    get_profile,
    recent_dialogs,
    set_username,
    validate_username,
)
from telegram_assistant.config import AppConfig

profile_app = typer.Typer(help="Inspect or update the selected account profile.")
dialogs_app = typer.Typer(help="Inspect recent dialogs.")


def _execute(
    config_path: Path | None,
    operation: Callable[[Any, AppConfig], Awaitable[dict[str, Any]]],
) -> None:
    from telegram_assistant.cli import main

    config = main._load_config_or_exit(config_path)
    manager = main._build_session_manager(config_path, config=config)

    async def run():
        try:
            client = await manager.get_client()
            if not await client.is_user_authorized():
                raise RuntimeError(
                    "Telethon session is not authorized; run telegram-assistant auth first."
                )
            return await operation(client, config)
        finally:
            await manager.disconnect()

    try:
        result = main._run_cli_async(run())
    except Exception as exc:
        error_name = type(exc).__name__
        reasons = {
            "UsernameOccupiedError": "Username is already occupied.",
            "UsernameInvalidError": "Username is invalid.",
            "UsernamePurchaseAvailableError": "Username requires purchase through Fragment.",
        }
        if error_name == "FloodWaitError":
            message = f"Telegram rate limit: retry after {exc.seconds} seconds."
        else:
            message = reasons.get(error_name, str(exc))
        typer.echo(message, err=True)
        raise typer.Exit(code=1) from exc
    result["account_id"] = config.account_id
    typer.echo(json.dumps(result, ensure_ascii=False))


@profile_app.command("get")
def profile_get(config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None) -> None:
    """Show the selected account profile."""

    async def operation(client: Any, config: AppConfig) -> dict[str, Any]:
        return await get_profile(client)

    _execute(config_path, operation)


@profile_app.command("set-username")
def profile_set_username(
    username: str = typer.Option(..., "--username"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """Set a regular Telegram username, or check its availability."""
    try:
        username = validate_username(username)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--username") from exc

    async def operation(client: Any, config: AppConfig) -> dict[str, Any]:
        return await set_username(client, username, dry_run=dry_run)

    _execute(config_path, operation)


@dialogs_app.command("recent")
def dialogs_recent(
    limit: int = typer.Option(10, "--limit", min=1, max=100),
    messages: int = typer.Option(3, "--messages", min=0, max=20),
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """List accessible dialogs in Telegram list order (pinned first) without marking them read."""

    async def operation(client: Any, config: AppConfig) -> dict[str, Any]:
        from telegram_assistant.cli.main import _cli_authorizer
        from telegram_assistant.entities import TelethonEntityResolver
        from telegram_assistant.folders import TelethonFolderBackend

        authorizer = _cli_authorizer(
            config,
            resolver=TelethonEntityResolver(client),
            folder_backend=TelethonFolderBackend(client),
        )
        return await recent_dialogs(client, authorizer, limit=limit, messages=messages)

    _execute(config_path, operation)

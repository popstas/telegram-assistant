"""CLI operations for the selected account's profile and recent dialogs."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any

import typer

from telegram_assistant.account_operations import (
    delete_profile_photo,
    get_profile,
    recent_dialogs,
    set_profile_photo,
    set_username,
    update_profile,
    validate_username,
)
from telegram_assistant.config import AppConfig

profile_app = typer.Typer(help="Inspect or update the selected account profile.")
dialogs_app = typer.Typer(help="Inspect recent dialogs.")


def _execute(
    config_path: Path | None,
    operation: Callable[[Any, AppConfig], Awaitable[dict[str, Any]]],
    *,
    check_quarantine: bool = False,
    dry_run: bool = False,
) -> None:
    from telegram_assistant.cli import main

    config = main._load_config_or_exit(config_path)
    manager = main._build_session_manager(config_path, config=config)

    async def run():
        try:
            if check_quarantine:
                main._require_cli_not_quarantined(config, dry_run=dry_run)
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
    except typer.Exit:
        raise
    except Exception as exc:
        main._raise_for_access_or_entity_error(exc)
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

    _execute(config_path, operation, check_quarantine=True, dry_run=dry_run)


@profile_app.command("update")
def profile_update(
    first_name: str | None = typer.Option(None, "--first-name", help="New first name."),
    last_name: str | None = typer.Option(None, "--last-name", help="New last name (pass empty string to clear)."),
    about: str | None = typer.Option(None, "--about", help="New bio/about text (pass empty string to clear)."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """Update the selected account's first name, last name, or bio."""

    async def operation(client: Any, config: AppConfig) -> dict[str, Any]:
        return await update_profile(
            client,
            first_name=first_name,
            last_name=last_name,
            about=about,
            dry_run=dry_run,
        )

    _execute(config_path, operation, check_quarantine=True, dry_run=dry_run)


@profile_app.command("set-photo")
def profile_set_photo(
    file: str = typer.Option(..., "--file", help="Local photo or video file for the profile avatar."),
    video: bool = typer.Option(False, "--video", help="Upload as a video avatar."),
    video_start_ts: float | None = typer.Option(None, "--video-start-ts", help="Static preview timestamp in seconds (video only)."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """Upload a new profile photo or video avatar for the selected account."""

    async def operation(client: Any, config: AppConfig) -> dict[str, Any]:
        return await set_profile_photo(
            client,
            file,
            video=video,
            video_start_ts=video_start_ts,
            dry_run=dry_run,
        )

    _execute(config_path, operation, check_quarantine=True, dry_run=dry_run)


@profile_app.command("delete-photo")
def profile_delete_photo(
    all_photos: bool = typer.Option(False, "--all", help="Delete all profile photos instead of only the latest."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
) -> None:
    """Delete the current (or all) profile photo(s) of the selected account."""

    async def operation(client: Any, config: AppConfig) -> dict[str, Any]:
        return await delete_profile_photo(
            client,
            all_photos=all_photos,
            dry_run=dry_run,
        )

    _execute(config_path, operation, check_quarantine=True, dry_run=dry_run)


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

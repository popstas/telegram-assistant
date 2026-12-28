"""Local watcher process and durable event journal commands."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated

import typer

from telegram_assistant.config import load_config, resolve_config_path
from telegram_assistant.health import default_database_path
from telegram_assistant.http_api.accounts import AccountRuntime
from telegram_assistant.watcher import WatcherStore, WatcherSupervisor, read_authorized_events

watcher_app = typer.Typer(help="Run the configured watcher or read its durable journal.")


def _store(config_path: Path | None) -> WatcherStore:
    config = load_config(config_path)
    return WatcherStore(
        default_database_path(config),
        retain=config.watcher.retain_event_count,
        retain_days=getattr(config.watcher, "retain_days", 30),
        enable_fts=getattr(config.watcher, "enable_fts", False),
    )


@watcher_app.command("status")
def status(config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None):
    """Read persisted watcher status without connecting to Telegram."""
    from telegram_assistant.cli.main import _selected_account

    result = _store(config_path).status()
    selected = _selected_account()
    if selected is not None:
        result["watchers"] = [item for item in result["watchers"] if item["account_id"] == selected]
    typer.echo(json.dumps(result))


@watcher_app.command("events")
def events(
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    after: int | None = typer.Option(None, "--after", min=0),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    consumer_id: str | None = typer.Option(None, "--consumer-id"),
    account_id: str | None = typer.Option(None, "--account-id"),
    chat_id: int | None = typer.Option(None, "--chat-id"),
    topic_id: int | None = typer.Option(None, "--topic-id"),
    folder: str | None = typer.Option(None, "--folder"),
    kinds: Annotated[list[str] | None, typer.Option("--kind", "--kinds")] = None,
    since: str | None = typer.Option(None, "--since"),
    until: str | None = typer.Option(None, "--until"),
    include_duplicates: bool = typer.Option(False, "--include-duplicates"),
    query: str | None = typer.Option(None, "--query", "-q"),
):
    """Read recorded events offline from SQLite without opening a Telethon connection."""
    from telegram_assistant.cli.main import _selected_account

    selected = _selected_account()
    if selected is not None and account_id is not None and selected != account_id:
        raise typer.BadParameter("Conflicting account selectors")
    account_id = account_id or selected
    config = load_config(config_path)

    async def read():
        # Strictly local_only=True: NEVER opens a competing Telethon connection on .session.
        return await read_authorized_events(
            _store(config_path),
            config,
            None,
            local_only=True,
            after=after,
            limit=limit,
            consumer_id=consumer_id,
            account_id=account_id,
            chat_id=chat_id,
            topic_id=topic_id,
            folder=folder,
            kinds=kinds,
            since=since,
            until=until,
            include_duplicates=include_duplicates,
            q=query,
        )

    try:
        result = asyncio.run(read())
    except (RuntimeError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False))


@watcher_app.command("ack")
def ack(
    consumer_id: Annotated[str, typer.Option("--consumer-id")],
    last_event_id: Annotated[int, typer.Option("--last-event-id", min=0)],
    config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None,
):
    """Persist a named consumer cursor in the local watcher journal."""
    try:
        result = _store(config_path).ack_consumer(consumer_id, last_event_id)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False))


@watcher_app.command("run")
def run(config_path: Annotated[Path | None, typer.Option("--config", "-c")] = None):
    """Run the enabled watcher role in the foreground until interrupted."""
    from telegram_assistant.cli.main import _selected_account

    if _selected_account() is not None:
        raise typer.BadParameter("Watcher run uses the configured watcher role")
    config = load_config(config_path)
    if not config.watcher.enabled:
        raise typer.BadParameter("Set watcher.enabled=true and configure its role first")

    async def serve():
        runtime = AccountRuntime(config, database_path=default_database_path(config))
        supervisor = WatcherSupervisor(
            config,
            runtime,
            default_database_path(config),
            config_path=resolve_config_path(config_path),
        )
        try:
            await supervisor.start()
            await supervisor.wait()
        finally:
            try:
                await supervisor.stop()
            finally:
                await runtime.disconnect()

    from telegram_assistant.cli.main import _format_session_lock_error
    from telegram_assistant.telegram_client.session import SessionLockError

    try:
        asyncio.run(serve())
    except SessionLockError as exc:
        typer.echo(_format_session_lock_error(exc), err=True)
        raise typer.Exit(1) from exc
    except KeyboardInterrupt:
        raise typer.Exit(130) from None

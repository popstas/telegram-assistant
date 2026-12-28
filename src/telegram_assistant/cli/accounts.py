"""CLI for account registration and configuration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated

import typer

from telegram_assistant.account_management import add_account, modify_account
from telegram_assistant.config import load_config
from telegram_assistant.health import default_database_path
from telegram_assistant.telegram_client.accounts import AccountRegistry

accounts_app = typer.Typer(help="Manage Telegram accounts.", no_args_is_help=True)


def _output(call):
    try:
        result = call()
        typer.echo(json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        # Third-party validation and parsers may echo secret values; never expose them.
        if (
            isinstance(exc, (ValueError, FileExistsError))
            and exc.__class__.__module__ == "builtins"
        ):
            message = str(exc)
        else:
            message = f"Account operation failed ({type(exc).__name__})"
        typer.echo(message, err=True)
        raise typer.Exit(code=2) from exc


@accounts_app.command("list")
def list_accounts(config: Annotated[Path | None, typer.Option("--config", "-c")] = None):
    _output(lambda: {"accounts": AccountRegistry(load_config(config)).list_accounts()})


@accounts_app.command("add")
def add(
    account_id: Annotated[str, typer.Option("--id")],
    source: Annotated[Path | None, typer.Option("--source")] = None,
    format: Annotated[str, typer.Option("--format")] = "auto",
    metadata_path: Annotated[Path | None, typer.Option("--json")] = None,
    account_index: Annotated[int | None, typer.Option("--account-index")] = None,
    passcode: Annotated[bool, typer.Option("--tdata-passcode", "--passcode")] = False,
    api_id: Annotated[int | None, typer.Option("--api-id")] = None,
    api_hash_file: Annotated[Path | None, typer.Option("--api-hash-file")] = None,
    accounts_dir: Annotated[Path | None, typer.Option("--accounts-dir")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    _output(
        lambda: asyncio.run(
            add_account(
                account_id,
                config=config,
                source=source,
                format=format,
                metadata_path=metadata_path,
                account_index=account_index,
                passcode=typer.prompt("Local TData passcode", hide_input=True)
                if passcode
                else None,
                api_id=api_id,
                api_hash_file=api_hash_file,
                accounts_dir=accounts_dir,
                dry_run=dry_run,
            )
        )
    )


def _change(action, account_id, config, dry_run, role=None):
    _output(lambda: modify_account(action, account_id, config=config, dry_run=dry_run, role=role))


@accounts_app.command("enable")
def enable(
    account_id: Annotated[str, typer.Option("--id")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    _change("enable", account_id, config, dry_run)


@accounts_app.command("disable")
def disable(
    account_id: Annotated[str, typer.Option("--id")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    _change("disable", account_id, config, dry_run)


@accounts_app.command("remove")
def remove(
    account_id: Annotated[str, typer.Option("--id")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    """Retire the ID and remove its config; retain all local account files."""
    _change("remove", account_id, config, dry_run)


@accounts_app.command("set-default")
def set_default(
    account_id: Annotated[str, typer.Option("--id")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    _change("set-default", account_id, config, dry_run)


@accounts_app.command("assign-role")
def assign_role(
    account_id: Annotated[str, typer.Option("--id")],
    role: Annotated[str, typer.Option("--role")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    _change("assign-role", account_id, config, dry_run, role)


@accounts_app.command("unassign-role")
def unassign_role(
    account_id: Annotated[str, typer.Option("--id")],
    role: Annotated[str, typer.Option("--role")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    _change("unassign-role", account_id, config, dry_run, role)


@accounts_app.command("clear-quarantine")
def clear_quarantine(
    account_id: Annotated[str, typer.Option("--id")],
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    """Clear any active anti-ban quarantine record for an account."""

    def _perform():
        cfg = load_config(config)
        registry = AccountRegistry(cfg)
        known_ids = {entry["account_id"] for entry in registry.list_accounts()}
        if account_id not in known_ids:
            raise ValueError(f"Unknown account: {account_id}")
        db_path = default_database_path(cfg)
        existing = registry.get_quarantine(account_id, database_path=db_path)
        if dry_run:
            return {
                "status": "dry_run",
                "dry_run": True,
                "command": "accounts.clear-quarantine",
                "would": f"Clear quarantine for account {account_id}",
                "resolved": {
                    "account_id": account_id,
                    "quarantined": existing is not None,
                    "reason": existing["reason"] if existing is not None else None,
                },
                "planned_actions": (
                    [f"Clear active quarantine for account {account_id}"]
                    if existing is not None
                    else [f"No active quarantine found for account {account_id}"]
                ),
                "warnings": [],
            }
        registry.clear_quarantine(account_id, database_path=db_path)
        return {
            "status": "cleared",
            "account_id": account_id,
            "was_quarantined": existing is not None,
            "previous_reason": existing["reason"] if existing is not None else None,
        }

    _output(_perform)

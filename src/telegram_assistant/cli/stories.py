"""CLI commands for Telegram stories (list, send, delete)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

stories_app = typer.Typer(help="List, publish, and delete Telegram stories.")


def _open_stories_ctx(config_path: Path | None):
    from telegram_assistant.cli import main

    config = main._load_config_or_exit(config_path)
    manager = main._build_session_manager(config_path, config=config)

    async def _open():
        from telegram_assistant.entities import TelethonEntityResolver
        from telegram_assistant.folders import TelethonFolderBackend
        from telegram_assistant.stories import TelethonStoriesBackend

        client = await manager.get_client()
        if not await client.is_user_authorized():
            raise RuntimeError(
                "Telethon session is not authorized; run `telegram-assistant auth` first."
            )
        return (
            TelethonStoriesBackend(client),
            TelethonFolderBackend(client),
            TelethonEntityResolver(client),
        )

    return config, manager, _open


async def _resolve_optional_peer(
    *, chat_id: int | None, entity: str | None, resolver: Any
) -> int | None:
    if chat_id is not None and entity is not None:
        raise ValueError("provide at most one of --chat-id or --entity")
    if entity is not None:
        resolved = await resolver.resolve(entity)
        return resolved.chat_id
    return chat_id


def _run_stories_or_exit(label: str, coro_factory) -> None:
    from telegram_assistant.cli import main

    try:
        payload = main._run_cli_async(coro_factory())
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    except Exception as exc:
        main._raise_for_access_or_entity_error(exc)
        typer.echo(f"{label} failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str))


@stories_app.command("list")
def stories_list(
    chat_id: int | None = typer.Option(None, "--chat-id", help="Optional target chat/channel ID (omit for self)."),
    entity: str | None = typer.Option(None, "--entity", help="Optional target entity reference (omit for self)."),
    config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
) -> None:
    """List active stories for the selected account or a target peer/channel."""
    from telegram_assistant.cli import main
    from telegram_assistant.stories import list_stories

    config, manager, open_ctx = _open_stories_ctx(config_path)

    async def _run():
        try:
            backend, folder_backend, resolver = await open_ctx()
            peer_id = await _resolve_optional_peer(
                chat_id=chat_id, entity=entity, resolver=resolver
            )
            authorizer = main._cli_authorizer(
                config, resolver=resolver, folder_backend=folder_backend
            )
            res = await list_stories(
                backend=backend, peer_id=peer_id, authorizer=authorizer
            )
            return res.to_dict()
        finally:
            await manager.disconnect()

    _run_stories_or_exit("stories list", _run)


@stories_app.command("send")
def stories_send(
    file: str = typer.Option(..., "--file", help="Local photo or video file to publish as a story."),
    caption: str | None = typer.Option(None, "--caption", help="Optional story caption."),
    privacy: str = typer.Option("all", "--privacy", help="Audience: all, contacts, or close_friends."),
    pinned: bool = typer.Option(False, "--pinned", help="Keep story pinned on profile after expiry."),
    noforwards: bool = typer.Option(False, "--noforwards", help="Protect story content from forwarding/saving."),
    period: int | None = typer.Option(None, "--period", help="Lifetime in seconds: 21600, 43200, 86400, or 172800."),
    chat_id: int | None = typer.Option(None, "--chat-id", help="Optional target channel ID (omit for self)."),
    entity: str | None = typer.Option(None, "--entity", help="Optional target channel reference (omit for self)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and plan without publishing."),
    config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
) -> None:
    """Publish a photo or video story for the selected account or a channel."""
    from telegram_assistant.access import AccessLevel
    from telegram_assistant.cli import main
    from telegram_assistant.stories import send_story

    config, manager, open_ctx = _open_stories_ctx(config_path)

    async def _run():
        try:
            main._require_cli_not_quarantined(config, dry_run=dry_run)
            backend, folder_backend, resolver = await open_ctx()
            peer_id = await _resolve_optional_peer(
                chat_id=chat_id, entity=entity, resolver=resolver
            )
            authorizer = main._cli_authorizer(
                config, resolver=resolver, folder_backend=folder_backend
            )
            if dry_run:
                if peer_id is not None:
                    await authorizer.require(peer_id, AccessLevel.WRITE)
                p = Path(file.strip())
                if not p.is_file() or p.stat().st_size <= 0:
                    raise ValueError(f"story file not found or empty: {file}")
                return {
                    "status": "dry_run",
                    "dry_run": True,
                    "command": "stories.send",
                    "would": "Publish Telegram story",
                    "resolved": {
                        "peer_id": peer_id,
                        "file": str(p),
                        "caption": caption,
                        "privacy": privacy,
                        "pinned": pinned,
                        "noforwards": noforwards,
                        "period": period,
                    },
                    "planned_actions": ["Publish story"],
                    "warnings": [],
                }
            res = await send_story(
                backend=backend,
                file=file,
                peer_id=peer_id,
                caption=caption,
                privacy=privacy,
                pinned=pinned,
                noforwards=noforwards,
                period=period,
                authorizer=authorizer,
            )
            return res.to_dict()
        finally:
            await manager.disconnect()

    _run_stories_or_exit("stories send", _run)


@stories_app.command("delete")
def stories_delete(
    story_id: list[int] = typer.Option(..., "--story-id", help="Story ID to delete (repeatable)."),  # noqa: B008
    chat_id: int | None = typer.Option(None, "--chat-id", help="Optional target channel ID (omit for self)."),
    entity: str | None = typer.Option(None, "--entity", help="Optional target channel reference (omit for self)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Plan deletion without calling Telegram."),
    config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
) -> None:
    """Delete one or more published stories for the selected account or a channel."""
    from telegram_assistant.access import AccessLevel
    from telegram_assistant.cli import main
    from telegram_assistant.stories import delete_stories

    config, manager, open_ctx = _open_stories_ctx(config_path)

    async def _run():
        try:
            main._require_cli_not_quarantined(config, dry_run=dry_run)
            backend, folder_backend, resolver = await open_ctx()
            peer_id = await _resolve_optional_peer(
                chat_id=chat_id, entity=entity, resolver=resolver
            )
            authorizer = main._cli_authorizer(
                config, resolver=resolver, folder_backend=folder_backend
            )
            if dry_run:
                if peer_id is not None:
                    await authorizer.require(peer_id, AccessLevel.DELETE)
                return {
                    "status": "dry_run",
                    "dry_run": True,
                    "command": "stories.delete",
                    "would": f"Delete {len(story_id)} story(ies)",
                    "resolved": {"peer_id": peer_id, "story_ids": list(story_id)},
                    "planned_actions": ["Delete stories"],
                    "warnings": [],
                }
            res = await delete_stories(
                backend=backend,
                story_ids=story_id,
                peer_id=peer_id,
                authorizer=authorizer,
            )
            return res.to_dict()
        finally:
            await manager.disconnect()

    _run_stories_or_exit("stories delete", _run)

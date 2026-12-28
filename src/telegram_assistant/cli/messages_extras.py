"""CLI commands for extended message operations (transcribe, scheduled, mark-read, poll, location, contact, sticker)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer


def _open_extras_context(config_path: Path | None):
    from telegram_assistant.cli import main

    config = main._load_config_or_exit(config_path)
    manager = main._build_session_manager(config_path, config=config)

    async def _open():
        from telegram_assistant.entities import TelethonEntityResolver
        from telegram_assistant.folders import TelethonFolderBackend
        from telegram_assistant.messages import TelethonMessageExtrasBackend
        from telegram_assistant.topics.telethon_backend import TelethonTopicBackend

        client = await manager.get_client()
        if not await client.is_user_authorized():
            raise RuntimeError(
                "Telethon session is not authorized; run `telegram-assistant auth` first."
            )
        return (
            TelethonMessageExtrasBackend(client),
            TelethonFolderBackend(client),
            TelethonTopicBackend(client),
            TelethonEntityResolver(client),
        )

    return config, manager, _open


async def _resolve_chat_and_topic(
    *,
    chat_id: int | None,
    chat_name: str | None,
    entity: str | None,
    folder_name: str | None,
    folder_id: int | None,
    topic_id: int | None,
    topic_name: str | None,
    folder_backend: Any,
    topic_backend: Any,
    resolver: Any,
    config_path: Path | None,
) -> tuple[int, int | None]:
    from telegram_assistant.cli import main
    from telegram_assistant.folders import resolve_chat_in_folder
    from telegram_assistant.topics import resolve_topic_id_by_name

    if entity is not None:
        resolved = await resolver.resolve(entity)
        resolved_chat_id = resolved.chat_id
    elif chat_id is not None:
        resolved_chat_id = chat_id
    else:
        resolved_folder_name, default_fid, _ = main._resolve_folder_name(
            folder_name, config_path
        )
        effective_fid = folder_id if folder_id is not None else default_fid
        chat = await resolve_chat_in_folder(
            folder_backend,
            folder_name=resolved_folder_name or "",
            chat_name=chat_name or "",
            folder_id=effective_fid,
        )
        resolved_chat_id = chat.chat_id

    resolved_topic_id = topic_id
    if resolved_topic_id is None and topic_name is not None:
        resolved_topic_id = await resolve_topic_id_by_name(
            backend=topic_backend,
            telegram_chat_id=resolved_chat_id,
            topic_name=topic_name,
        )
    return resolved_chat_id, resolved_topic_id


def _require_single_chat_ref(
    chat_id: int | None, chat_name: str | None, entity: str | None
) -> None:
    if sum([chat_id is not None, chat_name is not None, entity is not None]) != 1:
        typer.echo(
            "provide exactly one of --chat-id, --chat-name, or --entity",
            err=True,
        )
        raise typer.Exit(code=2)


def _resolve_optional_schedule(
    schedule_at: str | None, delay: str | None
):
    from telegram_assistant.messages import (
        ScheduleError,
        parse_delay,
        parse_schedule_at,
        resolve_schedule_at,
    )

    try:
        parsed_at = parse_schedule_at(schedule_at) if schedule_at is not None else None
        delay_sec = parse_delay(delay) if delay is not None else None
        return resolve_schedule_at(schedule_at=parsed_at, delay_seconds=delay_sec)
    except ScheduleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc


def _run_or_exit(label: str, coro_factory):
    from telegram_assistant.cli import main
    from telegram_assistant.folders import FolderError
    from telegram_assistant.messages import TranscriptionUnavailableError
    from telegram_assistant.topics import AmbiguousTopicNameError, TopicNotFoundError

    try:
        payload = main._run_cli_async(coro_factory())
    except (AmbiguousTopicNameError, TopicNotFoundError, FolderError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from exc
    except TranscriptionUnavailableError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except Exception as exc:
        main._raise_for_access_or_entity_error(exc)
        typer.echo(f"{label} failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str))


def register_message_extras_commands(messages_app: typer.Typer) -> None:
    """Attach extended message commands to ``messages_app``."""

    @messages_app.command("transcribe")
    def messages_transcribe(
        message_id: int = typer.Option(..., "--message-id", help="Voice or video-note message ID to transcribe."),
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """Transcribe a voice message or video note to text via Telegram (READ-gated)."""
        from telegram_assistant.cli import main
        from telegram_assistant.messages import transcribe_audio

        _require_single_chat_ref(chat_id, chat_name, entity)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, _ = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=None,
                    topic_name=None,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                result = await transcribe_audio(
                    backend=backend,
                    chat_id=target_chat_id,
                    message_id=message_id,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages transcribe", _run)

    @messages_app.command("scheduled-list")
    def messages_scheduled_list(
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        topic_id: int | None = typer.Option(None, "--topic-id", help="Optional forum topic id filter."),
        topic_name: str | None = typer.Option(None, "--topic-name", help="Optional forum topic name filter."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """List scheduled messages queued in a chat or forum topic (READ-gated)."""
        from telegram_assistant.cli import main
        from telegram_assistant.messages import list_scheduled_messages

        _require_single_chat_ref(chat_id, chat_name, entity)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, target_topic_id = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=topic_id,
                    topic_name=topic_name,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                result = await list_scheduled_messages(
                    backend=backend,
                    chat_id=target_chat_id,
                    topic_id=target_topic_id,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages scheduled-list", _run)

    @messages_app.command("scheduled-delete")
    def messages_scheduled_delete(
        message_id: list[int] = typer.Option(..., "--message-id", help="Scheduled message ID to cancel/delete (repeatable)."),  # noqa: B008
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Plan deletion without calling Telegram."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """Delete/cancel queued scheduled messages in a chat (DELETE-gated)."""
        from telegram_assistant.access import AccessLevel
        from telegram_assistant.cli import main
        from telegram_assistant.messages import delete_scheduled_messages

        _require_single_chat_ref(chat_id, chat_name, entity)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                main._require_cli_not_quarantined(config, dry_run=dry_run)
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, _ = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=None,
                    topic_name=None,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                if dry_run:
                    await authorizer.require(target_chat_id, AccessLevel.DELETE)
                    return {
                        "status": "dry_run",
                        "dry_run": True,
                        "command": "messages.scheduled_delete",
                        "would": f"Delete {len(message_id)} scheduled message(s)",
                        "resolved": {
                            "telegram_chat_id": target_chat_id,
                            "message_ids": list(message_id),
                        },
                        "planned_actions": ["Delete scheduled messages"],
                        "warnings": [],
                    }
                result = await delete_scheduled_messages(
                    backend=backend,
                    chat_id=target_chat_id,
                    message_ids=message_id,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages scheduled-delete", _run)

    @messages_app.command("mark-read")
    def messages_mark_read(
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        topic_id: int | None = typer.Option(None, "--topic-id", help="Forum topic id to mark read."),
        topic_name: str | None = typer.Option(None, "--topic-name", help="Forum topic name to mark read."),
        max_id: int | None = typer.Option(None, "--max-id", help="Mark messages read up to this message ID."),
        clear_mentions: bool = typer.Option(False, "--clear-mentions", help="Also clear unread mentions badge."),
        clear_reactions: bool = typer.Option(False, "--clear-reactions", help="Also clear unread reactions badge."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Plan mark-read without calling Telegram."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """Mark messages in a chat or forum topic as read (WRITE-gated)."""
        from telegram_assistant.access import AccessLevel
        from telegram_assistant.cli import main
        from telegram_assistant.messages import mark_messages_read

        _require_single_chat_ref(chat_id, chat_name, entity)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                main._require_cli_not_quarantined(config, dry_run=dry_run)
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, target_topic_id = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=topic_id,
                    topic_name=topic_name,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                if dry_run:
                    await authorizer.require(target_chat_id, AccessLevel.WRITE)
                    return {
                        "status": "dry_run",
                        "dry_run": True,
                        "command": "messages.mark_read",
                        "would": "Mark chat/topic messages as read",
                        "resolved": {
                            "telegram_chat_id": target_chat_id,
                            "telegram_topic_id": target_topic_id,
                            "max_id": max_id,
                            "clear_mentions": clear_mentions,
                            "clear_reactions": clear_reactions,
                        },
                        "planned_actions": ["Send read acknowledgement"],
                        "warnings": [],
                    }
                result = await mark_messages_read(
                    backend=backend,
                    chat_id=target_chat_id,
                    topic_id=target_topic_id,
                    max_id=max_id,
                    clear_mentions=clear_mentions,
                    clear_reactions=clear_reactions,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages mark-read", _run)

    @messages_app.command("send-poll")
    def messages_send_poll(
        question: str = typer.Option(..., "--question", help="Poll question (1..255 chars)."),
        option: list[str] = typer.Option(..., "--option", help="Answer option (repeat 2..10 times)."),  # noqa: B008
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        topic_id: int | None = typer.Option(None, "--topic-id", help="Forum topic id."),
        topic_name: str | None = typer.Option(None, "--topic-name", help="Forum topic name."),
        anonymous: bool = typer.Option(True, "--anonymous/--public-voters", help="Hide voter identities."),
        multiple_choice: bool = typer.Option(False, "--multiple-choice", help="Allow selecting multiple answers."),
        quiz: bool = typer.Option(False, "--quiz", help="Create a quiz poll with one correct answer."),
        correct_option: int | None = typer.Option(None, "--correct-option", help="0-based index of the correct answer (quiz only)."),
        solution: str | None = typer.Option(None, "--solution", help="Explanation shown after answering a quiz."),
        close_period: int | None = typer.Option(None, "--close-period", help="Auto-close poll after 5..600 seconds."),
        reply_to: int | None = typer.Option(None, "--reply-to", help="Reply to message ID."),
        silent: bool = typer.Option(False, "--silent", help="Send without notification sound."),
        schedule_at: str | None = typer.Option(None, "--schedule-at", help="ISO-8601 schedule datetime."),
        delay: str | None = typer.Option(None, "--delay", help="Relative delay like 10m, 2h."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Validate and plan without sending."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """Send a regular or quiz poll to a chat or forum topic (WRITE-gated)."""
        from telegram_assistant.access import AccessLevel
        from telegram_assistant.cli import main
        from telegram_assistant.messages import send_poll

        _require_single_chat_ref(chat_id, chat_name, entity)
        resolved_schedule_at = _resolve_optional_schedule(schedule_at, delay)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                main._require_cli_not_quarantined(config, dry_run=dry_run)
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, target_topic_id = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=topic_id,
                    topic_name=topic_name,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                if dry_run:
                    await authorizer.require(target_chat_id, AccessLevel.WRITE)
                    return {
                        "status": "dry_run",
                        "dry_run": True,
                        "command": "messages.send_poll",
                        "would": f"Send {'quiz' if quiz else 'poll'} with {len(option)} options",
                        "resolved": {
                            "telegram_chat_id": target_chat_id,
                            "telegram_topic_id": target_topic_id,
                            "question": question,
                            "options": list(option),
                            "anonymous": anonymous,
                            "multiple_choice": multiple_choice,
                            "quiz": quiz,
                            "correct_option": correct_option,
                            "close_period": close_period,
                            "silent": silent,
                            "schedule_at": resolved_schedule_at.isoformat() if resolved_schedule_at else None,
                        },
                        "planned_actions": ["Send poll"],
                        "warnings": [],
                    }
                result = await send_poll(
                    backend=backend,
                    chat_id=target_chat_id,
                    question=question,
                    options=option,
                    anonymous=anonymous,
                    multiple_choice=multiple_choice,
                    quiz=quiz,
                    correct_option=correct_option,
                    solution=solution,
                    close_period=close_period,
                    topic_id=target_topic_id,
                    reply_to_message_id=reply_to,
                    silent=silent,
                    schedule_at=resolved_schedule_at,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages send-poll", _run)

    @messages_app.command("send-location")
    def messages_send_location(
        lat: float = typer.Option(..., "--lat", help="Latitude (-90..90)."),
        lon: float = typer.Option(..., "--lon", help="Longitude (-180..180)."),
        title: str | None = typer.Option(None, "--title", help="Optional venue title (requires --address)."),
        address: str | None = typer.Option(None, "--address", help="Optional venue address (requires --title)."),
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        topic_id: int | None = typer.Option(None, "--topic-id", help="Forum topic id."),
        topic_name: str | None = typer.Option(None, "--topic-name", help="Forum topic name."),
        reply_to: int | None = typer.Option(None, "--reply-to", help="Reply to message ID."),
        silent: bool = typer.Option(False, "--silent", help="Send without notification sound."),
        schedule_at: str | None = typer.Option(None, "--schedule-at", help="ISO-8601 schedule datetime."),
        delay: str | None = typer.Option(None, "--delay", help="Relative delay like 10m, 2h."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Validate and plan without sending."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """Send a geo location or venue pin to a chat or forum topic (WRITE-gated)."""
        from telegram_assistant.access import AccessLevel
        from telegram_assistant.cli import main
        from telegram_assistant.messages import send_location

        _require_single_chat_ref(chat_id, chat_name, entity)
        resolved_schedule_at = _resolve_optional_schedule(schedule_at, delay)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                main._require_cli_not_quarantined(config, dry_run=dry_run)
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, target_topic_id = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=topic_id,
                    topic_name=topic_name,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                if dry_run:
                    await authorizer.require(target_chat_id, AccessLevel.WRITE)
                    return {
                        "status": "dry_run",
                        "dry_run": True,
                        "command": "messages.send_location",
                        "would": "Send venue" if title else "Send location",
                        "resolved": {
                            "telegram_chat_id": target_chat_id,
                            "telegram_topic_id": target_topic_id,
                            "latitude": lat,
                            "longitude": lon,
                            "title": title,
                            "address": address,
                            "silent": silent,
                            "schedule_at": resolved_schedule_at.isoformat() if resolved_schedule_at else None,
                        },
                        "planned_actions": ["Send location"],
                        "warnings": [],
                    }
                result = await send_location(
                    backend=backend,
                    chat_id=target_chat_id,
                    latitude=lat,
                    longitude=lon,
                    title=title,
                    address=address,
                    topic_id=target_topic_id,
                    reply_to_message_id=reply_to,
                    silent=silent,
                    schedule_at=resolved_schedule_at,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages send-location", _run)

    @messages_app.command("send-contact")
    def messages_send_contact(
        phone: str = typer.Option(..., "--phone", help="Contact phone number."),
        first_name: str = typer.Option(..., "--first-name", help="Contact first name."),
        last_name: str = typer.Option("", "--last-name", help="Optional contact last name."),
        vcard: str = typer.Option("", "--vcard", help="Optional vCard payload."),
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        topic_id: int | None = typer.Option(None, "--topic-id", help="Forum topic id."),
        topic_name: str | None = typer.Option(None, "--topic-name", help="Forum topic name."),
        reply_to: int | None = typer.Option(None, "--reply-to", help="Reply to message ID."),
        silent: bool = typer.Option(False, "--silent", help="Send without notification sound."),
        schedule_at: str | None = typer.Option(None, "--schedule-at", help="ISO-8601 schedule datetime."),
        delay: str | None = typer.Option(None, "--delay", help="Relative delay like 10m, 2h."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Validate and plan without sending."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """Send a contact card message to a chat or forum topic (WRITE-gated)."""
        from telegram_assistant.access import AccessLevel
        from telegram_assistant.cli import main
        from telegram_assistant.messages import send_contact

        _require_single_chat_ref(chat_id, chat_name, entity)
        resolved_schedule_at = _resolve_optional_schedule(schedule_at, delay)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                main._require_cli_not_quarantined(config, dry_run=dry_run)
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, target_topic_id = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=topic_id,
                    topic_name=topic_name,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                if dry_run:
                    await authorizer.require(target_chat_id, AccessLevel.WRITE)
                    return {
                        "status": "dry_run",
                        "dry_run": True,
                        "command": "messages.send_contact",
                        "would": "Send contact card",
                        "resolved": {
                            "telegram_chat_id": target_chat_id,
                            "telegram_topic_id": target_topic_id,
                            "first_name": first_name,
                            "last_name": last_name,
                            "silent": silent,
                            "schedule_at": resolved_schedule_at.isoformat() if resolved_schedule_at else None,
                        },
                        "planned_actions": ["Send contact card"],
                        "warnings": [],
                    }
                result = await send_contact(
                    backend=backend,
                    chat_id=target_chat_id,
                    phone_number=phone,
                    first_name=first_name,
                    last_name=last_name,
                    vcard=vcard,
                    topic_id=target_topic_id,
                    reply_to_message_id=reply_to,
                    silent=silent,
                    schedule_at=resolved_schedule_at,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages send-contact", _run)

    @messages_app.command("send-sticker")
    def messages_send_sticker(
        file: str | None = typer.Option(None, "--file", help="Local sticker file (.webp/.tgs/.webm)."),
        sticker_set: str | None = typer.Option(None, "--sticker-set", help="Telegram sticker pack short name."),
        index: int = typer.Option(0, "--index", help="0-based sticker index within --sticker-set."),
        emoji: str | None = typer.Option(None, "--emoji", help="Filter stickers in --sticker-set by emoji."),
        chat_id: int | None = typer.Option(None, "--chat-id", help="Numeric Telegram chat id."),
        chat_name: str | None = typer.Option(None, "--chat-name", help="Chat title (within --folder-name)."),
        entity: str | None = typer.Option(None, "--entity", help="Flexible entity reference."),
        folder_name: str | None = typer.Option(None, "--folder-name", help="Folder for --chat-name."),
        folder_id: int | None = typer.Option(None, "--folder-id", help="Optional folder id cross-check."),
        topic_id: int | None = typer.Option(None, "--topic-id", help="Forum topic id."),
        topic_name: str | None = typer.Option(None, "--topic-name", help="Forum topic name."),
        reply_to: int | None = typer.Option(None, "--reply-to", help="Reply to message ID."),
        silent: bool = typer.Option(False, "--silent", help="Send without notification sound."),
        schedule_at: str | None = typer.Option(None, "--schedule-at", help="ISO-8601 schedule datetime."),
        delay: str | None = typer.Option(None, "--delay", help="Relative delay like 10m, 2h."),
        dry_run: bool = typer.Option(False, "--dry-run", help="Validate and plan without sending."),
        config_path: Path | None = typer.Option(None, "--config", "-c", exists=False),  # noqa: B008
    ) -> None:
        """Send a sticker from a local file or Telegram sticker pack (WRITE-gated)."""
        from telegram_assistant.access import AccessLevel
        from telegram_assistant.cli import main
        from telegram_assistant.messages import send_sticker

        _require_single_chat_ref(chat_id, chat_name, entity)
        resolved_schedule_at = _resolve_optional_schedule(schedule_at, delay)
        config, manager, open_ctx = _open_extras_context(config_path)

        async def _run():
            try:
                main._require_cli_not_quarantined(config, dry_run=dry_run)
                backend, folder_backend, topic_backend, resolver = await open_ctx()
                target_chat_id, target_topic_id = await _resolve_chat_and_topic(
                    chat_id=chat_id,
                    chat_name=chat_name,
                    entity=entity,
                    folder_name=folder_name,
                    folder_id=folder_id,
                    topic_id=topic_id,
                    topic_name=topic_name,
                    folder_backend=folder_backend,
                    topic_backend=topic_backend,
                    resolver=resolver,
                    config_path=config_path,
                )
                authorizer = main._cli_authorizer(
                    config, resolver=resolver, folder_backend=folder_backend
                )
                if dry_run:
                    await authorizer.require(target_chat_id, AccessLevel.WRITE)
                    return {
                        "status": "dry_run",
                        "dry_run": True,
                        "command": "messages.send_sticker",
                        "would": "Send sticker",
                        "resolved": {
                            "telegram_chat_id": target_chat_id,
                            "telegram_topic_id": target_topic_id,
                            "file": file,
                            "sticker_set": sticker_set,
                            "index": index,
                            "emoji": emoji,
                            "silent": silent,
                            "schedule_at": resolved_schedule_at.isoformat() if resolved_schedule_at else None,
                        },
                        "planned_actions": ["Send sticker"],
                        "warnings": [],
                    }
                result = await send_sticker(
                    backend=backend,
                    chat_id=target_chat_id,
                    file=file,
                    sticker_set=sticker_set,
                    index=index,
                    emoji=emoji,
                    topic_id=target_topic_id,
                    reply_to_message_id=reply_to,
                    silent=silent,
                    schedule_at=resolved_schedule_at,
                    authorizer=authorizer,
                )
                return result.to_dict()
            finally:
                await manager.disconnect()

        _run_or_exit("messages send-sticker", _run)

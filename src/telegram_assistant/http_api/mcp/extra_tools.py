"""MCP tools for extended message, profile, and story operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from telegram_assistant.http_api.messages_extras import run_messages_extras_action
from telegram_assistant.http_api.profile_dialogs import account_action
from telegram_assistant.http_api.stories import (
    _resolve_self_user_id,
    run_stories_action,
)


def register_extra_telegram_tools(server: Any, provider: Any, account_tool: Any) -> None:
    from telegram_assistant.http_api.mcp.tools import (
        MCP_ADMIN_SCOPE,
        READ_TELEGRAM,
        WRITE_DESTRUCTIVE,
        WRITE_IDEMPOTENT,
        WRITE_NONDESTRUCTIVE,
        _raise_from_exception,
        _request,
        _require_mcp_scope,
    )

    @account_tool(
        name="telegram_messages_transcribe",
        annotations=READ_TELEGRAM,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_transcribe(
        message_id: int,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Transcribe a voice message or video note to text (READ-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "transcribe",
                {
                    "message_id": message_id,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_scheduled_list",
        annotations=READ_TELEGRAM,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_scheduled_list(
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        telegram_topic_id: int | None = None,
        topic_name: str | None = None,
    ) -> dict[str, Any]:
        """List scheduled messages queued in a chat or forum topic (READ-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "scheduled_list",
                {
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                    "telegram_topic_id": telegram_topic_id,
                    "topic_name": topic_name,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_scheduled_delete",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_scheduled_delete(
        message_ids: list[int],
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
    ) -> dict[str, Any]:
        """Cancel/delete queued scheduled messages in a chat (DELETE-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "scheduled_delete",
                {
                    "message_ids": message_ids,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_mark_read",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_mark_read(
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        telegram_topic_id: int | None = None,
        topic_name: str | None = None,
        max_id: int | None = None,
        clear_mentions: bool = False,
        clear_reactions: bool = False,
    ) -> dict[str, Any]:
        """Mark messages in a chat or forum topic as read (WRITE-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "mark_read",
                {
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                    "telegram_topic_id": telegram_topic_id,
                    "topic_name": topic_name,
                    "max_id": max_id,
                    "clear_mentions": clear_mentions,
                    "clear_reactions": clear_reactions,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_send_poll",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_send_poll(
        question: str,
        options: list[str],
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        telegram_topic_id: int | None = None,
        topic_name: str | None = None,
        anonymous: bool = True,
        multiple_choice: bool = False,
        quiz: bool = False,
        correct_option: int | None = None,
        solution: str | None = None,
        close_period: int | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
        delay_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Send a regular or quiz poll to a chat or forum topic (WRITE-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "send_poll",
                {
                    "question": question,
                    "options": options,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                    "telegram_topic_id": telegram_topic_id,
                    "topic_name": topic_name,
                    "anonymous": anonymous,
                    "multiple_choice": multiple_choice,
                    "quiz": quiz,
                    "correct_option": correct_option,
                    "solution": solution,
                    "close_period": close_period,
                    "reply_to_message_id": reply_to_message_id,
                    "silent": silent,
                    "schedule_at": schedule_at,
                    "delay_seconds": delay_seconds,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_send_location",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_send_location(
        latitude: float,
        longitude: float,
        title: str | None = None,
        address: str | None = None,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        telegram_topic_id: int | None = None,
        topic_name: str | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
        delay_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Send a geo location or venue pin to a chat or forum topic (WRITE-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "send_location",
                {
                    "latitude": latitude,
                    "longitude": longitude,
                    "title": title,
                    "address": address,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                    "telegram_topic_id": telegram_topic_id,
                    "topic_name": topic_name,
                    "reply_to_message_id": reply_to_message_id,
                    "silent": silent,
                    "schedule_at": schedule_at,
                    "delay_seconds": delay_seconds,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_send_contact",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_send_contact(
        phone_number: str,
        first_name: str,
        last_name: str = "",
        vcard: str = "",
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        telegram_topic_id: int | None = None,
        topic_name: str | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
        delay_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Send a contact card message to a chat or forum topic (WRITE-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "send_contact",
                {
                    "phone_number": phone_number,
                    "first_name": first_name,
                    "last_name": last_name,
                    "vcard": vcard,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                    "telegram_topic_id": telegram_topic_id,
                    "topic_name": topic_name,
                    "reply_to_message_id": reply_to_message_id,
                    "silent": silent,
                    "schedule_at": schedule_at,
                    "delay_seconds": delay_seconds,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_messages_send_sticker",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_messages_send_sticker(
        file_base64: str | None = None,
        filename: str = "sticker.webp",
        file_url: str | None = None,
        sticker_set: str | None = None,
        index: int = 0,
        emoji: str | None = None,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
        chat_name: str | None = None,
        folder_name: str | None = None,
        folder_id: int | None = None,
        telegram_topic_id: int | None = None,
        topic_name: str | None = None,
        reply_to_message_id: int | None = None,
        silent: bool = False,
        schedule_at: datetime | None = None,
        delay_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Send a sticker from a sticker set, base64 payload, or http(s) URL (WRITE-gated)."""
        try:
            return await run_messages_extras_action(
                _request(provider),  # type: ignore[arg-type]
                "send_sticker",
                {
                    "file_base64": file_base64,
                    "filename": filename,
                    "file_url": file_url,
                    "sticker_set": sticker_set,
                    "index": index,
                    "emoji": emoji,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                    "chat_name": chat_name,
                    "folder_name": folder_name,
                    "folder_id": folder_id,
                    "telegram_topic_id": telegram_topic_id,
                    "topic_name": topic_name,
                    "reply_to_message_id": reply_to_message_id,
                    "silent": silent,
                    "schedule_at": schedule_at,
                    "delay_seconds": delay_seconds,
                },
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_profile_update",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_profile_update(
        first_name: str | None = None,
        last_name: str | None = None,
        about: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Update the selected account's name or bio. Requires telegram:admin scope."""
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            return await account_action(
                _request(provider),
                "update",
                first_name=first_name,
                last_name=last_name,
                about=about,
                dry_run=dry_run,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_profile_set_photo",
        annotations=WRITE_IDEMPOTENT,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_profile_set_photo(
        file_base64: str,
        filename: str = "profile_photo.jpg",
        video: bool = False,
        video_start_ts: float | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Upload a profile photo or video avatar from base64 data. Requires telegram:admin scope."""
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            return await account_action(
                _request(provider),
                "set_photo",
                file_base64=file_base64,
                filename=filename,
                video=video,
                video_start_ts=video_start_ts,
                dry_run=dry_run,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_profile_delete_photo",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_profile_delete_photo(
        all_photos: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete the current (or all) profile photo(s). Requires telegram:admin scope."""
        try:
            _require_mcp_scope(MCP_ADMIN_SCOPE)
            return await account_action(
                _request(provider),
                "delete_photo",
                all_photos=all_photos,
                dry_run=dry_run,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_stories_list",
        annotations=READ_TELEGRAM,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_stories_list(
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
    ) -> dict[str, Any]:
        """List active stories for the selected account or a target peer/channel."""
        try:
            return await run_stories_action(
                _request(provider),  # type: ignore[arg-type]
                "list",
                {"telegram_chat_id": telegram_chat_id, "entity": entity},
            )
        except Exception as exc:
            _raise_from_exception(exc)

    def _is_self_entity_ref(entity: str | int | None) -> bool:
        return isinstance(entity, str) and entity.strip().lower() in {"me", "self"}

    def _check_self_story_scope(
        request: Any,
        *,
        telegram_chat_id: int | None,
        entity: str | int | None,
    ) -> Callable[[int | None, Any], Awaitable[None]]:
        if telegram_chat_id is None and (
            entity is None
            or (isinstance(entity, str) and not entity.strip())
            or _is_self_entity_ref(entity)
        ):
            _require_mcp_scope(MCP_ADMIN_SCOPE)

        async def _before_mutate(peer_id: int | None, backend: Any) -> None:
            if peer_id is None:
                _require_mcp_scope(MCP_ADMIN_SCOPE)
                return
            if peer_id > 0:
                self_uid = await _resolve_self_user_id(request, backend)
                if self_uid is not None and peer_id == self_uid:
                    _require_mcp_scope(MCP_ADMIN_SCOPE)

        return _before_mutate

    @account_tool(
        name="telegram_stories_send",
        annotations=WRITE_NONDESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_stories_send(
        file_base64: str | None = None,
        filename: str = "story.jpg",
        file_url: str | None = None,
        caption: str | None = None,
        privacy: str = "all",
        pinned: bool = False,
        noforwards: bool = False,
        period: int | None = None,
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
    ) -> dict[str, Any]:
        """Publish a photo or video story from base64 data or http(s) URL. Account-level stories require telegram:admin scope."""
        try:
            req = _request(provider)
            before_mutate = _check_self_story_scope(
                req, telegram_chat_id=telegram_chat_id, entity=entity
            )
            return await run_stories_action(
                req,  # type: ignore[arg-type]
                "send",
                {
                    "file_base64": file_base64,
                    "filename": filename,
                    "file_url": file_url,
                    "caption": caption,
                    "privacy": privacy,
                    "pinned": pinned,
                    "noforwards": noforwards,
                    "period": period,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                },
                before_mutate=before_mutate,
            )
        except Exception as exc:
            _raise_from_exception(exc)

    @account_tool(
        name="telegram_stories_delete",
        annotations=WRITE_DESTRUCTIVE,
        structured_output=True,
        extra_args="forbid",
    )
    async def telegram_stories_delete(
        story_ids: list[int],
        telegram_chat_id: int | None = None,
        entity: str | int | None = None,
    ) -> dict[str, Any]:
        """Delete one or more published stories for the selected account or a channel. Account-level stories require telegram:admin scope."""
        try:
            req = _request(provider)
            before_mutate = _check_self_story_scope(
                req, telegram_chat_id=telegram_chat_id, entity=entity
            )
            return await run_stories_action(
                req,  # type: ignore[arg-type]
                "delete",
                {
                    "story_ids": story_ids,
                    "telegram_chat_id": telegram_chat_id,
                    "entity": entity,
                },
                before_mutate=before_mutate,
            )
        except Exception as exc:
            _raise_from_exception(exc)

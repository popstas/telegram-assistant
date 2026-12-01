"""Invite link lifecycle, safe join-by-link, and join-request management."""

from telegram_assistant.invites.service import (
    HandleJoinRequestResult,
    InviteBackend,
    InviteLinkInfo,
    InviteLinkRevokeResult,
    InvitePreview,
    JoinByInviteResult,
    JoinRequestInfo,
    check_invite_link,
    create_invite_link,
    edit_invite_link,
    handle_join_request,
    join_by_invite_link,
    list_invite_links,
    list_join_requests,
    parse_invite_hash,
    revoke_invite_link,
)
from telegram_assistant.invites.telethon_backend import TelethonInviteBackend

__all__ = [
    "HandleJoinRequestResult",
    "InviteBackend",
    "InviteLinkInfo",
    "InviteLinkRevokeResult",
    "InvitePreview",
    "JoinByInviteResult",
    "JoinRequestInfo",
    "TelethonInviteBackend",
    "check_invite_link",
    "create_invite_link",
    "edit_invite_link",
    "handle_join_request",
    "join_by_invite_link",
    "list_invite_links",
    "list_join_requests",
    "parse_invite_hash",
    "revoke_invite_link",
]

"""Safe Telegram contact management for pool accounts."""

from telegram_assistant.contacts.service import (
    ContactAddResult,
    ContactDeleteResult,
    ContactInfo,
    ContactsBackend,
    add_contact,
    delete_contacts,
    list_contacts,
    normalize_contact_user_ref,
)
from telegram_assistant.contacts.telethon_backend import TelethonContactsBackend

__all__ = [
    "ContactAddResult",
    "ContactDeleteResult",
    "ContactInfo",
    "ContactsBackend",
    "TelethonContactsBackend",
    "add_contact",
    "delete_contacts",
    "list_contacts",
    "normalize_contact_user_ref",
]

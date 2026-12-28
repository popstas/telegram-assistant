"""Durable, access-controlled, zero-spam Telegram event watcher (Stages 1-4)."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import json
import random
import sqlite3
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from filelock import FileLock

from telegram_assistant.access import AccessDenied, AccessLevel, Authorizer
from telegram_assistant.access.service import _canonical_chat_id
from telegram_assistant.entities import TelethonEntityResolver
from telegram_assistant.entities.service import ResolvedEntity
from telegram_assistant.folders import TelethonFolderBackend
from telegram_assistant.observability.alerts import (
    AlertEmitter,
    AlertEvent,
    AlertSink,
    AlertType,
    LogAlertSink,
    WebhookAlertSink,
)
from telegram_assistant.observability.logging import get_logger
from telegram_assistant.persistence.folder_cache import FolderMembershipCache, MembershipMap
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.schema import bootstrap, connect
from telegram_assistant.telegram_client.errors import (
    AccountBannedError,
    AccountFrozenError,
    AccountSafetyError,
    PeerFloodAccountError,
    classify_account_safety_error,
)

logger = get_logger(__name__)

TELEGRAM_SERVICE_CHAT_ID = 777000
SPAMBOT_USER_ID = 178220800
SERVICE_NOTICE_CHAT_IDS = frozenset({TELEGRAM_SERVICE_CHAT_ID, SPAMBOT_USER_ID})

_LEGACY_KIND_TO_CANONICAL = {
    "new": "message.new",
    "edited": "message.edited",
    "deleted": "message.deleted",
}
_CANONICAL_TO_LEGACY_KIND = {v: k for k, v in _LEGACY_KIND_TO_CANONICAL.items()}

_WEBHOOK_BACKOFF_SECONDS = (2.0, 10.0, 30.0, 120.0, 600.0)
_DEFAULT_DEDUP_WINDOW_SECONDS = 60.0
_DEFAULT_MSG_INDEX_LIMIT = 50_000
_DEFAULT_PRUNE_INTERVAL_SECONDS = 300.0
_DEFAULT_SHUTDOWN_DRAIN_TIMEOUT_SECONDS = 10.0
_QUEUE_DRAIN_SENTINEL = object()
_MESSAGE_UPDATE_TYPES = frozenset(
    {
        "UpdateNewMessage",
        "UpdateNewChannelMessage",
        "UpdateEditMessage",
        "UpdateEditChannelMessage",
    }
)

_LOGIN_NOTICE_MARKERS = ("login", "code", "sign in", "код", "вход", "авториз")
_RESTRICTION_NOTICE_MARKERS = (
    "restrict",
    "frozen",
    "spam",
    "limit",
    "suspend",
    "ban",
    "огранич",
    "заморож",
    "спам",
    "блокир",
)


def _is_channel_chat_id(chat_id: int | None) -> bool:
    return chat_id is not None and str(chat_id).startswith("-100")


def _extract_peer_chat_id(peer: Any) -> int | None:
    if peer is None:
        return None
    if isinstance(peer, int):
        return peer
    channel_id = getattr(peer, "channel_id", None)
    if channel_id is not None:
        return int(f"-100{abs(int(channel_id))}")
    chat_id = getattr(peer, "chat_id", None)
    if chat_id is not None:
        val = int(chat_id)
        return -abs(val) if val > 0 else val
    user_id = getattr(peer, "user_id", None)
    if user_id is not None:
        return int(user_id)
    return None


def _extract_topic_id(message: Any) -> int | None:
    reply_to = getattr(message, "reply_to", None)
    if reply_to is None:
        return None
    top_id = getattr(reply_to, "reply_to_top_id", None)
    if top_id is not None:
        return int(top_id)
    if getattr(reply_to, "forum_topic", False):
        msg_id = getattr(reply_to, "reply_to_msg_id", None)
        if msg_id is not None:
            return int(msg_id)
    return None


def _extract_reply_to_msg_id(message: Any) -> int | None:
    reply_to = getattr(message, "reply_to", None)
    if reply_to is None:
        return None
    msg_id = getattr(reply_to, "reply_to_msg_id", None)
    return int(msg_id) if msg_id is not None else None


def _extract_media_metadata(media: Any, *, grouped_id: int | None = None) -> dict[str, Any] | None:
    if media is None:
        return None
    cls_name = type(media).__name__
    kind = cls_name.removeprefix("MessageMedia").lower() or "unknown"
    meta: dict[str, Any] = {
        "kind": kind,
        "mime_type": None,
        "size": None,
        "file_name": None,
        "duration": None,
        "w": None,
        "h": None,
        "has_spoiler": bool(getattr(media, "spoiler", False)),
        "grouped_id": int(grouped_id) if grouped_id is not None else None,
    }
    doc = getattr(media, "document", None)
    if doc is not None:
        meta["mime_type"] = getattr(doc, "mime_type", None)
        meta["size"] = getattr(doc, "size", None)
        for attr in getattr(doc, "attributes", None) or ():
            attr_name = type(attr).__name__
            if attr_name == "DocumentAttributeFilename":
                meta["file_name"] = getattr(attr, "file_name", None)
            elif attr_name == "DocumentAttributeVideo":
                meta["kind"] = "video_note" if getattr(attr, "round_message", False) else "video"
                meta["duration"] = getattr(attr, "duration", None)
                meta["w"] = getattr(attr, "w", None)
                meta["h"] = getattr(attr, "h", None)
            elif attr_name == "DocumentAttributeAudio":
                meta["kind"] = "voice" if getattr(attr, "voice", False) else "audio"
                meta["duration"] = getattr(attr, "duration", None)
            elif attr_name == "DocumentAttributeImageSize":
                meta["w"] = getattr(attr, "w", None)
                meta["h"] = getattr(attr, "h", None)
            elif attr_name == "DocumentAttributeSticker":
                meta["kind"] = "sticker"
            elif attr_name == "DocumentAttributeAnimated":
                meta["kind"] = "gif"
    photo = getattr(media, "photo", None)
    if photo is not None:
        meta["kind"] = "photo"
        sizes = getattr(photo, "sizes", None) or ()
        best_w = None
        best_h = None
        best_size = None
        for sz in sizes:
            w = getattr(sz, "w", None)
            h = getattr(sz, "h", None)
            s = getattr(sz, "size", None)
            if w is not None and (best_w is None or w > best_w):
                best_w, best_h = w, h
            if isinstance(s, int) and (best_size is None or s > best_size):
                best_size = s
        if best_w is not None:
            meta["w"] = best_w
            meta["h"] = best_h
        if best_size is not None:
            meta["size"] = best_size
    return meta


def _extract_entities_summary(entities: Any) -> dict[str, int] | None:
    if not entities:
        return None
    counts: dict[str, int] = {}
    for ent in entities:
        name = type(ent).__name__.removeprefix("MessageEntity").lower() or "other"
        counts[name] = counts.get(name, 0) + 1
    return counts or None


def _extract_fwd_from(fwd_from: Any) -> dict[str, Any] | None:
    if fwd_from is None:
        return None
    date = getattr(fwd_from, "date", None)
    return {
        "from_id": _extract_peer_chat_id(getattr(fwd_from, "from_id", None)),
        "from_name": getattr(fwd_from, "from_name", None),
        "channel_post": getattr(fwd_from, "channel_post", None),
        "date": date.isoformat() if isinstance(date, datetime) else None,
    }


def _classify_service_notice(raw_text: str | None) -> str:
    lowered = (raw_text or "").lower()
    if any(marker in lowered for marker in _RESTRICTION_NOTICE_MARKERS):
        return "restriction_notice"
    if any(marker in lowered for marker in _LOGIN_NOTICE_MARKERS):
        return "login_alert"
    return "service_notification"


def _serialize_rights(rights: Any) -> dict[str, bool] | None:
    if rights is None:
        return None
    if isinstance(rights, dict):
        return {str(k): bool(v) for k, v in rights.items()}
    result: dict[str, bool] = {}
    for attr in dir(rights):
        if attr.startswith("_"):
            continue
        val = getattr(rights, attr, None)
        if isinstance(val, bool):
            result[attr] = val
    return result or None


def _serialize_participant(participant: Any) -> dict[str, Any] | None:
    if participant is None:
        return None
    return {
        "type": type(participant).__name__,
        "user_id": getattr(participant, "user_id", None),
        "rank": getattr(participant, "rank", None),
        "admin_rights": _serialize_rights(getattr(participant, "admin_rights", None)),
        "banned_rights": _serialize_rights(getattr(participant, "banned_rights", None)),
    }


def _serialize_invite(invite: Any) -> dict[str, Any] | None:
    if invite is None:
        return None
    return {
        "type": type(invite).__name__,
        "link": getattr(invite, "link", None),
        "title": getattr(invite, "title", None),
        "admin_id": getattr(invite, "admin_id", None),
        "usage": getattr(invite, "usage", None),
        "request_needed": getattr(invite, "request_needed", None),
    }


def _serialize_reaction(reaction: Any) -> str:
    emoticon = getattr(reaction, "emoticon", None)
    if emoticon is not None:
        return str(emoticon)
    doc_id = getattr(reaction, "document_id", None)
    if doc_id is not None:
        return f"custom:{doc_id}"
    return type(reaction).__name__


def _extract_filter_title(dialog_filter: Any) -> str:
    raw = getattr(dialog_filter, "title", "")
    text = getattr(raw, "text", None)
    return str(text if text is not None else raw)


def _extract_filter_chat_ids(
    dialog_filter: Any,
    *,
    self_user_id: int | None = None,
) -> tuple[set[int], bool]:
    """Return ``(chat_ids, has_unresolved_self)`` for a TL DialogFilter."""
    has_unresolved_self = False
    included: set[int] = set()
    for field in ("include_peers", "pinned_peers"):
        for peer in getattr(dialog_filter, field, None) or ():
            if type(peer).__name__ == "InputPeerSelf":
                if self_user_id is not None:
                    included.add(_canonical_chat_id(int(self_user_id)))
                else:
                    has_unresolved_self = True
                continue
            cid = _extract_peer_chat_id(peer)
            if cid is not None:
                included.add(_canonical_chat_id(cid))
    excluded: set[int] = set()
    for peer in getattr(dialog_filter, "exclude_peers", None) or ():
        if type(peer).__name__ == "InputPeerSelf":
            if self_user_id is not None:
                excluded.add(_canonical_chat_id(int(self_user_id)))
            else:
                has_unresolved_self = True
            continue
        cid = _extract_peer_chat_id(peer)
        if cid is not None:
            excluded.add(_canonical_chat_id(cid))
    return included - excluded, has_unresolved_self


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


def _parse_kinds(kinds: str | Iterable[str] | None) -> list[str]:
    if kinds is None:
        return []
    if isinstance(kinds, str):
        parts = [p.strip() for p in kinds.split(",")]
    else:
        parts = []
        for item in kinds:
            parts.extend(p.strip() for p in str(item).split(","))
    return [p for p in parts if p]


def kind_matches(kind: str, patterns: Iterable[str] | str | None) -> bool:
    """Match an event kind against exact names, prefix globs (``member.*``), and legacy aliases."""
    parsed = _parse_kinds(patterns)
    if not parsed:
        return True
    candidates = {kind}
    if kind in _LEGACY_KIND_TO_CANONICAL:
        candidates.add(_LEGACY_KIND_TO_CANONICAL[kind])
    if kind in _CANONICAL_TO_LEGACY_KIND:
        candidates.add(_CANONICAL_TO_LEGACY_KIND[kind])
    for pattern in parsed:
        if pattern == "*":
            return True
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if any(c.startswith(prefix) for c in candidates):
                return True
        else:
            if pattern in candidates:
                return True
            if _LEGACY_KIND_TO_CANONICAL.get(pattern) in candidates:
                return True
            if _CANONICAL_TO_LEGACY_KIND.get(pattern) in candidates:
                return True
    return False


def compute_canonical_key(
    *,
    account_id: str,
    chat_id: int | None,
    message_id: int,
    kind: str,
    payload: dict[str, Any],
    occurred_at: str | None = None,
) -> str:
    """Build cross-account dedup key for channels/supergroups; account-scoped key for DMs."""
    canonical_kind = _LEGACY_KIND_TO_CANONICAL.get(kind, kind)
    # Channel/supergroup events are identical across accounts in the same group.
    if _is_channel_chat_id(chat_id) and canonical_kind not in {
        "account.health",
        "account.admin_rights_changed",
        "folder.updated",
        "chat.notify_changed",
        "chat.read_inbox",
        "chat.read_outbox",
    }:
        bare_chat = _canonical_chat_id(int(chat_id))  # type: ignore[arg-type]
        if canonical_kind in {"participant.updated", "join_request.pending"}:
            user_marker = payload.get("user_id") or payload.get("recent_requesters")
            ts_bucket = 0
            if occurred_at:
                try:
                    ts_bucket = int(datetime.fromisoformat(occurred_at).timestamp() // 10)
                except ValueError:
                    ts_bucket = 0
            basis: Any = [canonical_kind, bare_chat, user_marker, ts_bucket]
        elif canonical_kind == "message.edited":
            basis = [
                canonical_kind,
                bare_chat,
                message_id,
                payload.get("edit_date") or payload.get("date") or payload.get("text"),
            ]
        elif canonical_kind == "message.reactions":
            basis = [
                canonical_kind,
                bare_chat,
                message_id,
                payload.get("results"),
            ]
        elif canonical_kind == "message.pinned":
            basis = [
                canonical_kind,
                bare_chat,
                message_id,
                payload.get("pinned"),
                payload.get("messages"),
            ]
        else:
            basis = [canonical_kind, bare_chat, message_id]
        return hashlib.sha256(
            json.dumps(basis, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    # DMs, basic groups, and account-local events stay strictly scoped per account_id.
    basis = [
        account_id,
        canonical_kind,
        chat_id,
        message_id,
        payload.get("edit_date") or payload.get("date"),
    ]
    return hashlib.sha256(
        json.dumps(basis, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _uses_windowed_dedup(kind: str, payload: dict[str, Any]) -> bool:
    """Return True for non-deterministic/stateful kinds that require a time-windowed dedup cutoff."""
    canonical_kind = _LEGACY_KIND_TO_CANONICAL.get(kind, kind)
    if canonical_kind in {
        "participant.updated",
        "join_request.pending",
        "message.reactions",
        "message.pinned",
    }:
        return True
    if canonical_kind == "message.edited":
        return not (payload.get("edit_date") or payload.get("date"))
    return False


def compute_webhook_signature(secret: str, timestamp: str, body: bytes | str) -> str:
    """Return ``sha256=<hex>`` HMAC signature over ``<timestamp>.<body>``."""
    raw_body = body.encode("utf-8") if isinstance(body, str) else body
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode() + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


class WatcherEventBus:
    """In-process pub/sub fan-out for SSE streams."""

    def __init__(self, *, max_queue_size: int = 256) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._overflowed: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)
        self._overflowed.discard(queue)

    def consume_overflow(self, queue: asyncio.Queue[dict[str, Any]]) -> bool:
        if queue in self._overflowed:
            self._overflowed.discard(queue)
            return True
        return False

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            if queue.full():
                self._overflowed.add(queue)
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self._overflowed.add(queue)


_SHARED_BUSES: dict[str, WatcherEventBus] = {}


def get_event_bus(database_path: Path) -> WatcherEventBus:
    key = str(Path(database_path).resolve())
    bus = _SHARED_BUSES.get(key)
    if bus is None:
        bus = WatcherEventBus()
        _SHARED_BUSES[key] = bus
    return bus


def _webhook_matches_event(
    webhook: Any,
    event: dict[str, Any],
    *,
    folder_chat_ids_by_name: dict[str, set[int]] | None = None,
) -> bool:
    kinds = getattr(webhook, "kinds", None) or []
    if kinds and not kind_matches(str(event.get("kind", "")), kinds):
        return False
    chat_ids = getattr(webhook, "chat_ids", None) or []
    event_chat_id = event.get("chat_id")
    if chat_ids:
        if event_chat_id is None:
            return False
        canonical_allowed = {_canonical_chat_id(int(c)) for c in chat_ids}
        if _canonical_chat_id(int(event_chat_id)) not in canonical_allowed:
            return False
    folders = getattr(webhook, "folders", None) or []
    if folders:
        if event_chat_id is None or not folder_chat_ids_by_name:
            return False
        bare = _canonical_chat_id(int(event_chat_id))
        if not any(bare in folder_chat_ids_by_name.get(f, set()) for f in folders):
            return False
    return True


def _folder_map_by_name(cache: FolderMembershipCache | None) -> dict[str, set[int]]:
    if cache is None:
        return {}
    try:
        loaded = cache.load()
    except Exception:
        return {}
    if loaded is None:
        return {}
    mapping, _fetched_at = loaded
    by_name: dict[str, set[int]] = {}
    for _folder_id, (folder_name, chat_ids) in mapping.items():
        by_name.setdefault(folder_name, set()).update(_canonical_chat_id(cid) for cid in chat_ids)
    return by_name


def _close_conn_holder(holder: list[sqlite3.Connection | None]) -> None:
    conn = holder[0]
    holder[0] = None
    if conn is not None:
        with suppress(Exception):
            conn.close()


class WatcherStore:
    def __init__(
        self,
        path: Path,
        *,
        retain: int = 10000,
        retain_days: int = 30,
        enable_fts: bool = False,
        retention_batch_size: int | None = None,
        max_msg_index: int = _DEFAULT_MSG_INDEX_LIMIT,
        dedup_window_seconds: float = _DEFAULT_DEDUP_WINDOW_SECONDS,
    ):
        self.path = Path(path)
        self.retain = retain
        self.retain_days = retain_days
        self.enable_fts = enable_fts
        self.retention_batch_size = (
            retention_batch_size
            if retention_batch_size is not None
            else (1 if retain <= 10 else 200)
        )
        self.max_msg_index = max_msg_index
        self.dedup_window_seconds = dedup_window_seconds
        self._inserts_since_prune = 0
        self._msg_index_inserts = 0
        self._chat_id_notnull = False
        self._write_lock = threading.RLock()
        self._conn_lock = threading.RLock()
        self._conn_holder: list[sqlite3.Connection | None] = [None]
        self._conn_finalizer = weakref.finalize(
            self, _close_conn_holder, self._conn_holder
        )
        self._folder_cache_lock = threading.RLock()
        self._folder_caches: dict[str, FolderMembershipCache] = {}
        self._fts_marked_stale = False
        bootstrap(self.path)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS watcher_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_key TEXT UNIQUE NOT NULL,
                    account_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    chat_id INTEGER,
                    message_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    received_at TEXT NOT NULL
                )
                """
            )
            info = db.execute("PRAGMA table_info(watcher_events)").fetchall()
            columns = {row[1] for row in info}
            self._chat_id_notnull = any(row[1] == "chat_id" and row[3] for row in info)
            additive_event_cols = (
                ("policy_fingerprint", "TEXT"),
                ("canonical_key", "TEXT"),
                ("topic_id", "INTEGER"),
                ("actor_id", "INTEGER"),
                ("occurred_at", "TEXT"),
                ("seen_by_accounts", "TEXT"),
                ("is_duplicate", "INTEGER DEFAULT 0"),
            )
            for col_name, col_type in additive_event_cols:
                if col_name not in columns:
                    db.execute(f"ALTER TABLE watcher_events ADD COLUMN {col_name} {col_type}")

            db.execute(
                "CREATE INDEX IF NOT EXISTS watcher_account_cursor ON watcher_events(account_id,id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS watcher_chat_cursor ON watcher_events(chat_id,id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS watcher_chat_topic_cursor ON watcher_events(chat_id,topic_id,id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS watcher_kind_cursor ON watcher_events(kind,id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS watcher_received_at ON watcher_events(received_at)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS watcher_canonical_key ON watcher_events(canonical_key)"
            )

            db.execute(
                """
                CREATE TABLE IF NOT EXISTS watcher_status (
                    role TEXT PRIMARY KEY,
                    account_id TEXT,
                    status TEXT NOT NULL,
                    error_type TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            status_cols = {row[1] for row in db.execute("PRAGMA table_info(watcher_status)")}
            for col_name, col_type in (
                ("health_state", "TEXT DEFAULT 'healthy'"),
                ("last_rx_at", "TEXT"),
                ("mode", "TEXT DEFAULT 'failover'"),
            ):
                if col_name not in status_cols:
                    db.execute(f"ALTER TABLE watcher_status ADD COLUMN {col_name} {col_type}")

            db.execute(
                """
                CREATE TABLE IF NOT EXISTS watcher_msg_index (
                    account_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    topic_id INTEGER,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (account_id, message_id)
                )
                """
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_watcher_msg_index_created ON watcher_msg_index(account_id, created_at)"
            )

            db.execute(
                """
                CREATE TABLE IF NOT EXISTS watcher_consumers (
                    consumer_id TEXT PRIMARY KEY,
                    last_event_id INTEGER NOT NULL DEFAULT 0,
                    filters_json TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )

            db.execute(
                """
                CREATE TABLE IF NOT EXISTS watcher_webhook_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    webhook_id TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 5,
                    next_attempt_at REAL NOT NULL,
                    last_status_code INTEGER,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(webhook_id, event_id)
                )
                """
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_due ON watcher_webhook_deliveries(status, next_attempt_at)"
            )

            if self.enable_fts:
                had_fts = self._has_fts_table(db)
                db.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS watcher_events_fts USING fts5(text, tokenize='unicode61')"
                )
                state_row = db.execute(
                    "SELECT value FROM schema_meta WHERE key='watcher_fts_state'"
                ).fetchone()
                fts_state = str(state_row[0]) if state_row is not None else None
                if not had_fts or fts_state != "synced":
                    self._rebuild_fts_in_tx(db)
                    db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('watcher_fts_state', 'synced')"
                    )
            db.execute("COMMIT")

    def folder_cache(self, account_id: str) -> FolderMembershipCache:
        with self._folder_cache_lock:
            cache = self._folder_caches.get(account_id)
            if cache is None:
                cache = FolderMembershipCache(self.path, account_id=account_id)
                self._folder_caches[account_id] = cache
            return cache

    def _rebuild_fts_in_tx(self, db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM watcher_events_fts")
        rows = db.execute(
            """
            SELECT id, chat_id, payload
            FROM watcher_events
            WHERE COALESCE(is_duplicate, 0)=0
            ORDER BY id ASC
            """
        ).fetchall()
        to_insert: list[tuple[int, str]] = []
        for row in rows:
            cid = row["chat_id"]
            if cid in SERVICE_NOTICE_CHAT_IDS:
                continue
            try:
                payload_obj = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload_obj, dict) or payload_obj.get("service_notice"):
                continue
            text_val = payload_obj.get("text")
            if isinstance(text_val, str) and text_val.strip():
                to_insert.append((int(row["id"]), text_val))
        if to_insert:
            db.executemany(
                "INSERT OR REPLACE INTO watcher_events_fts(rowid, text) VALUES(?, ?)",
                to_insert,
            )

    def _open_connection(self) -> sqlite3.Connection:
        conn = connect(self.path)
        try:
            # WAL mode is enabled by bootstrap(); synchronous=NORMAL avoids a full
            # FlushFileBuffers/fsync on every single event commit while remaining
            # crash-safe in WAL mode (critical for burst throughput on Windows NTFS).
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
        except BaseException:
            with suppress(Exception):
                conn.close()
            raise
        return conn

    def close(self) -> None:
        with self._conn_lock:
            conn = self._conn_holder[0]
            self._conn_holder[0] = None
        if conn is not None:
            with suppress(Exception):
                conn.close()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._conn_lock:
            conn = self._conn_holder[0]
            if conn is not None:
                try:
                    _ = conn.in_transaction
                except sqlite3.ProgrammingError:
                    conn = None
                    self._conn_holder[0] = None
            if conn is None:
                conn = self._open_connection()
                self._conn_holder[0] = conn
            try:
                yield conn
            except BaseException:
                try:
                    in_tx = conn.in_transaction
                except sqlite3.ProgrammingError:
                    if self._conn_holder[0] is conn:
                        self._conn_holder[0] = None
                    in_tx = False
                if in_tx:
                    with suppress(Exception):
                        conn.execute("ROLLBACK")
                raise

    def _has_fts_table(self, db: sqlite3.Connection) -> bool:
        row = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watcher_events_fts'"
        ).fetchone()
        return row is not None

    def append_event(
        self,
        account_id: str,
        role: str,
        chat_id: int | None,
        message_id: int,
        kind: str,
        payload: dict[str, Any],
        *,
        policy_fingerprint: str | None = None,
        topic_id: int | None = None,
        actor_id: int | None = None,
        occurred_at: str | None = None,
        canonical_key: str | None = None,
        webhooks: list[Any] | None = None,
        folder_chat_ids_by_name: dict[str, set[int]] | None = None,
    ) -> tuple[int, bool, dict[str, Any] | None]:
        """Insert an event with cross-account dedup, optional FTS5, and transactional webhook outbox.

        Returns ``(event_id, is_duplicate, persisted_event_dict_if_new_primary)``.
        """
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        occurred = occurred_at or payload.get("edit_date") or payload.get("date") or now_iso
        if topic_id is None and isinstance(payload.get("topic_id"), int):
            topic_id = payload["topic_id"]
        if actor_id is None and isinstance(payload.get("actor_id"), int):
            actor_id = payload["actor_id"]
        if actor_id is None and isinstance(payload.get("sender_id"), int):
            actor_id = payload["sender_id"]

        stored_chat_id = 0 if (chat_id is None and self._chat_id_notnull) else chat_id
        c_key = canonical_key or compute_canonical_key(
            account_id=account_id,
            chat_id=chat_id,
            message_id=message_id,
            kind=kind,
            payload=payload,
            occurred_at=occurred,
        )
        key = hashlib.sha256(
            json.dumps(
                [account_id, role, stored_chat_id, message_id, kind, body, policy_fingerprint]
            ).encode()
        ).hexdigest()

        is_duplicate = False
        new_primary_event: dict[str, Any] | None = None

        with self._write_lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                # Cross-account deduplication: windowed only for non-deterministic kinds.
                if _uses_windowed_dedup(kind, payload):
                    cutoff_iso = (now_dt - timedelta(seconds=self.dedup_window_seconds)).isoformat()
                    primary = db.execute(
                        """
                        SELECT id, account_id, seen_by_accounts
                        FROM watcher_events
                        WHERE canonical_key=? AND COALESCE(is_duplicate, 0)=0 AND received_at>=?
                        ORDER BY id ASC LIMIT 1
                        """,
                        (c_key, cutoff_iso),
                    ).fetchone()
                else:
                    primary = db.execute(
                        """
                        SELECT id, account_id, seen_by_accounts
                        FROM watcher_events
                        WHERE canonical_key=? AND COALESCE(is_duplicate, 0)=0
                        ORDER BY id ASC LIMIT 1
                        """,
                        (c_key,),
                    ).fetchone()

                if primary is not None and primary["account_id"] != account_id:
                    is_duplicate = True

                seen_json = json.dumps([account_id], ensure_ascii=False)
                cursor = db.execute(
                    """
                    INSERT OR IGNORE INTO watcher_events(
                        event_key, canonical_key, account_id, role, chat_id, topic_id,
                        message_id, actor_id, kind, payload, occurred_at, received_at,
                        policy_fingerprint, seen_by_accounts, is_duplicate
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        key,
                        c_key,
                        account_id,
                        role,
                        stored_chat_id,
                        topic_id,
                        message_id,
                        actor_id,
                        kind,
                        body,
                        occurred,
                        now_iso,
                        policy_fingerprint,
                        seen_json,
                        1 if is_duplicate else 0,
                    ),
                )
                inserted = cursor.rowcount > 0
                if not inserted:
                    existing_row = db.execute(
                        "SELECT id, is_duplicate FROM watcher_events WHERE event_key=?",
                        (key,),
                    ).fetchone()
                    db.execute("COMMIT")
                    return int(existing_row["id"]), bool(existing_row["is_duplicate"]), None

                event_id = int(cursor.lastrowid)
                if is_duplicate and primary is not None:
                    seen_raw = primary["seen_by_accounts"]
                    try:
                        seen_list = json.loads(seen_raw) if seen_raw else [primary["account_id"]]
                    except ValueError:
                        seen_list = [primary["account_id"]]
                    if account_id not in seen_list:
                        seen_list.append(account_id)
                        db.execute(
                            "UPDATE watcher_events SET seen_by_accounts=? WHERE id=?",
                            (json.dumps(seen_list, ensure_ascii=False), primary["id"]),
                        )

                if not is_duplicate:
                    text_val = payload.get("text")
                    if self.enable_fts:
                        if (
                            isinstance(text_val, str)
                            and text_val.strip()
                            and chat_id not in SERVICE_NOTICE_CHAT_IDS
                            and not payload.get("service_notice")
                            and self._has_fts_table(db)
                        ):
                            db.execute(
                                "INSERT OR REPLACE INTO watcher_events_fts(rowid, text) VALUES(?, ?)",
                                (event_id, text_val),
                            )
                    elif not self._fts_marked_stale and self._has_fts_table(db):
                        db.execute(
                            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('watcher_fts_state', 'stale')"
                        )
                        self._fts_marked_stale = True

                    new_primary_event = {
                        "id": event_id,
                        "canonical_key": c_key,
                        "account_id": account_id,
                        "role": role,
                        "chat_id": chat_id,
                        "topic_id": topic_id,
                        "message_id": message_id,
                        "actor_id": actor_id,
                        "kind": kind,
                        "payload": payload,
                        "occurred_at": occurred,
                        "received_at": now_iso,
                        "policy_fingerprint": policy_fingerprint,
                        "seen_by_accounts": [account_id],
                        "is_duplicate": False,
                    }

                    if webhooks:
                        now_epoch = time.time()
                        wire_event = {
                            k: v for k, v in new_primary_event.items() if k != "policy_fingerprint"
                        }
                        wire_json = json.dumps(wire_event, sort_keys=True, ensure_ascii=False)
                        for wh in webhooks:
                            if _webhook_matches_event(
                                wh,
                                wire_event,
                                folder_chat_ids_by_name=folder_chat_ids_by_name,
                            ):
                                db.execute(
                                    """
                                    INSERT OR IGNORE INTO watcher_webhook_deliveries(
                                        webhook_id, event_id, url, payload_json, status,
                                        attempts, max_retries, next_attempt_at,
                                        created_at, updated_at
                                    ) VALUES(?,?,?,?, 'pending', 0, ?, ?, ?, ?)
                                    """,
                                    (
                                        wh.id,
                                        event_id,
                                        wh.url,
                                        wire_json,
                                        int(getattr(wh, "max_retries", 5)),
                                        now_epoch,
                                        now_iso,
                                        now_iso,
                                    ),
                                )

                self._inserts_since_prune += 1
                if self._inserts_since_prune >= self.retention_batch_size:
                    self._prune_in_tx(db)
                    self._inserts_since_prune = 0
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

        return event_id, is_duplicate, new_primary_event

    def append(
        self,
        account_id: str,
        role: str,
        chat_id: int | None,
        message_id: int,
        kind: str,
        payload: dict[str, Any],
        *,
        policy_fingerprint: str | None = None,
        topic_id: int | None = None,
        actor_id: int | None = None,
        occurred_at: str | None = None,
        canonical_key: str | None = None,
        webhooks: list[Any] | None = None,
        folder_chat_ids_by_name: dict[str, set[int]] | None = None,
    ) -> int:
        event_id, _is_dup, _event = self.append_event(
            account_id,
            role,
            chat_id,
            message_id,
            kind,
            payload,
            policy_fingerprint=policy_fingerprint,
            topic_id=topic_id,
            actor_id=actor_id,
            occurred_at=occurred_at,
            canonical_key=canonical_key,
            webhooks=webhooks,
            folder_chat_ids_by_name=folder_chat_ids_by_name,
        )
        return event_id

    def _prune_in_tx(self, db: sqlite3.Connection) -> int:
        deleted_ids: list[int] = []
        over_count = db.execute(
            "SELECT id FROM watcher_events ORDER BY id DESC LIMIT -1 OFFSET ?",
            (self.retain,),
        ).fetchall()
        deleted_ids.extend(int(r[0]) for r in over_count)

        cutoff: str | None = None
        if self.retain_days and self.retain_days > 0:
            cutoff = (datetime.now(UTC) - timedelta(days=self.retain_days)).isoformat()
            over_age = db.execute(
                "SELECT id FROM watcher_events WHERE received_at < ?",
                (cutoff,),
            ).fetchall()
            deleted_ids.extend(int(r[0]) for r in over_age)

        unique_ids = sorted(set(deleted_ids))
        chunk_size = 500
        if unique_ids:
            has_fts = self._has_fts_table(db)
            for start in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                db.execute(f"DELETE FROM watcher_events WHERE id IN ({placeholders})", chunk)
                if has_fts:
                    db.execute(
                        f"DELETE FROM watcher_events_fts WHERE rowid IN ({placeholders})", chunk
                    )
                db.execute(
                    f"""
                    DELETE FROM watcher_webhook_deliveries
                    WHERE status IN ('delivered', 'dead_letter')
                      AND event_id IN ({placeholders})
                    """,
                    chunk,
                )

        if cutoff is not None:
            db.execute(
                """
                DELETE FROM watcher_webhook_deliveries
                WHERE status IN ('delivered', 'dead_letter')
                  AND updated_at < ?
                """,
                (cutoff,),
            )

        over_delivery_rows = db.execute(
            """
            SELECT id FROM watcher_webhook_deliveries
            WHERE status IN ('delivered', 'dead_letter')
            ORDER BY id DESC
            LIMIT -1 OFFSET ?
            """,
            (self.retain,),
        ).fetchall()
        if over_delivery_rows:
            over_delivery_ids = [int(r[0]) for r in over_delivery_rows]
            for start in range(0, len(over_delivery_ids), chunk_size):
                chunk = over_delivery_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                db.execute(
                    f"""
                    DELETE FROM watcher_webhook_deliveries
                    WHERE status IN ('delivered', 'dead_letter')
                      AND id IN ({placeholders})
                    """,
                    chunk,
                )

        return len(unique_ids)

    def prune(self) -> int:
        """Apply count and age retention in a single batch transaction."""
        with self._write_lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                removed = self._prune_in_tx(db)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return removed

    def index_message(
        self,
        account_id: str,
        message_id: int,
        chat_id: int,
        topic_id: int | None = None,
    ) -> None:
        now = time.time()
        with self._write_lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """
                    INSERT OR REPLACE INTO watcher_msg_index(
                        account_id, message_id, chat_id, topic_id, created_at
                    ) VALUES(?,?,?,?,?)
                    """,
                    (account_id, int(message_id), int(chat_id), topic_id, now),
                )
                self._msg_index_inserts += 1
                if self._msg_index_inserts >= 500 or self.max_msg_index <= 100:
                    db.execute(
                        """
                        DELETE FROM watcher_msg_index
                        WHERE account_id=? AND message_id NOT IN (
                            SELECT message_id FROM watcher_msg_index
                            WHERE account_id=?
                            ORDER BY created_at DESC, message_id DESC
                            LIMIT ?
                        )
                        """,
                        (account_id, account_id, self.max_msg_index),
                    )
                    self._msg_index_inserts = 0
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def lookup_messages(
        self, account_id: str, message_ids: Iterable[int]
    ) -> dict[int, tuple[int, int | None]]:
        ids = [int(mid) for mid in message_ids]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._connection() as db:
            rows = db.execute(
                f"SELECT message_id, chat_id, topic_id FROM watcher_msg_index WHERE account_id=? AND message_id IN ({placeholders})",
                (account_id, *ids),
            ).fetchall()
        return {
            int(r["message_id"]): (
                int(r["chat_id"]),
                int(r["topic_id"]) if r["topic_id"] is not None else None,
            )
            for r in rows
        }

    def get_consumer(self, consumer_id: str) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM watcher_consumers WHERE consumer_id=?", (consumer_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "consumer_id": row["consumer_id"],
            "last_event_id": int(row["last_event_id"]),
            "filters": json.loads(row["filters_json"]) if row["filters_json"] else None,
            "updated_at": row["updated_at"],
        }

    def list_consumers(self) -> list[dict[str, Any]]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM watcher_consumers ORDER BY consumer_id"
            ).fetchall()
        return [
            {
                "consumer_id": row["consumer_id"],
                "last_event_id": int(row["last_event_id"]),
                "filters": json.loads(row["filters_json"]) if row["filters_json"] else None,
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def ack_consumer(
        self,
        consumer_id: str,
        last_event_id: int,
        *,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not consumer_id or not consumer_id.strip():
            raise ValueError("consumer_id must be non-empty")
        if last_event_id < 0:
            raise ValueError("last_event_id must be nonnegative")
        now_iso = _iso_now()
        filters_json = json.dumps(filters, sort_keys=True, ensure_ascii=False) if filters is not None else None
        with self._write_lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT filters_json FROM watcher_consumers WHERE consumer_id=?",
                    (consumer_id,),
                ).fetchone()
                if filters_json is None and existing is not None:
                    filters_json = existing["filters_json"]
                db.execute(
                    """
                    INSERT INTO watcher_consumers(consumer_id, last_event_id, filters_json, updated_at)
                    VALUES(?,?,?,?)
                    ON CONFLICT(consumer_id) DO UPDATE SET
                        last_event_id = excluded.last_event_id,
                        filters_json = excluded.filters_json,
                        updated_at = excluded.updated_at
                    """,
                    (consumer_id, int(last_event_id), filters_json, now_iso),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return {
            "consumer_id": consumer_id,
            "last_event_id": int(last_event_id),
            "filters": json.loads(filters_json) if filters_json else None,
            "updated_at": now_iso,
        }

    def list_webhook_deliveries(
        self,
        *,
        status: str | None = None,
        webhook_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1-1000")
        clauses = ["1=1"]
        values: list[Any] = []
        if status is not None:
            clauses.append("status=?")
            values.append(status)
        if webhook_id is not None:
            clauses.append("webhook_id=?")
            values.append(webhook_id)
        where = " AND ".join(clauses)
        with self._connection() as db:
            rows = db.execute(
                f"SELECT * FROM watcher_webhook_deliveries WHERE {where} ORDER BY id DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_webhook_deliveries_with_events(
        self,
        *,
        status: str | None = None,
        webhook_id: str | None = None,
        before_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be 1-1000")
        clauses = ["1=1"]
        values: list[Any] = []
        if status is not None:
            clauses.append("d.status=?")
            values.append(status)
        if webhook_id is not None:
            clauses.append("d.webhook_id=?")
            values.append(webhook_id)
        if before_id is not None:
            clauses.append("d.id<?")
            values.append(int(before_id))
        where = " AND ".join(clauses)
        with self._connection() as db:
            rows = db.execute(
                f"""
                SELECT
                    d.*,
                    e.id AS _event_row_id,
                    e.account_id AS _event_account_id,
                    e.chat_id AS _event_chat_id,
                    e.kind AS _event_kind,
                    e.policy_fingerprint AS _event_policy_fingerprint
                FROM watcher_webhook_deliveries d
                LEFT JOIN watcher_events e ON e.id = d.event_id
                WHERE {where}
                ORDER BY d.id DESC
                LIMIT ?
                """,
                (*values, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_webhook_delivery_with_event(
        self, delivery_id: int
    ) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute(
                """
                SELECT
                    d.*,
                    e.id AS _event_row_id,
                    e.account_id AS _event_account_id,
                    e.chat_id AS _event_chat_id,
                    e.kind AS _event_kind,
                    e.policy_fingerprint AS _event_policy_fingerprint
                FROM watcher_webhook_deliveries d
                LEFT JOIN watcher_events e ON e.id = d.event_id
                WHERE d.id=?
                """,
                (delivery_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def replay_webhook_delivery(self, delivery_id: int) -> dict[str, Any] | None:
        now = time.time()
        now_iso = _iso_now()
        with self._write_lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT id, status FROM watcher_webhook_deliveries WHERE id=?",
                    (delivery_id,),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return None
                if row["status"] == "in_flight":
                    raise ValueError(
                        f"webhook delivery {delivery_id} is currently in_flight and cannot be replayed"
                    )
                db.execute(
                    """
                    UPDATE watcher_webhook_deliveries
                    SET status='pending', attempts=0, next_attempt_at=?, last_error=NULL, updated_at=?
                    WHERE id=? AND status != 'in_flight'
                    """,
                    (now, now_iso, delivery_id),
                )
                updated = db.execute(
                    "SELECT * FROM watcher_webhook_deliveries WHERE id=?", (delivery_id,)
                ).fetchone()
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return dict(updated) if updated is not None else None

    def events(
        self,
        *,
        after: int | None = 0,
        limit: int = 100,
        consumer_id: str | None = None,
        account_id: str | None = None,
        chat_id: int | None = None,
        topic_id: int | None = None,
        kinds: list[str] | str | None = None,
        since: str | None = None,
        until: str | None = None,
        include_duplicates: bool = False,
        q: str | None = None,
        chat_ids_filter: set[int] | None = None,
    ) -> dict[str, Any]:
        effective_after = after
        if consumer_id is not None and effective_after is None:
            consumer = self.get_consumer(consumer_id)
            effective_after = consumer["last_event_id"] if consumer is not None else 0
        if effective_after is None:
            effective_after = 0
        if effective_after < 0 or not 1 <= limit <= 1000:
            raise ValueError("Cursor must be nonnegative and limit must be 1-1000")

        base_clauses = ["1=1"]
        base_values: list[Any] = []
        if account_id:
            base_clauses.append("account_id=?")
            base_values.append(account_id)
        if not include_duplicates:
            base_clauses.append("COALESCE(is_duplicate, 0)=0")

        clauses = list(base_clauses)
        values = list(base_values)

        if chat_id is not None:
            bare = _canonical_chat_id(chat_id)
            candidates = sorted({int(chat_id), bare, -bare, int(f"-100{bare}")})
            ph = ",".join("?" for _ in candidates)
            clauses.append(f"chat_id IN ({ph})")
            values.extend(candidates)

        if topic_id is not None:
            clauses.append("topic_id=?")
            values.append(int(topic_id))

        if since is not None:
            clauses.append("COALESCE(occurred_at, received_at)>=?")
            values.append(since)

        if until is not None:
            clauses.append("COALESCE(occurred_at, received_at)<=?")
            values.append(until)

        parsed_kinds = _parse_kinds(kinds)
        if parsed_kinds and "*" not in parsed_kinds:
            kind_ors: list[str] = []
            for pattern in parsed_kinds:
                if pattern.endswith("*"):
                    kind_ors.append("kind LIKE ?")
                    values.append(pattern[:-1] + "%")
                else:
                    matched_set = {pattern}
                    if pattern in _LEGACY_KIND_TO_CANONICAL:
                        matched_set.add(_LEGACY_KIND_TO_CANONICAL[pattern])
                    if pattern in _CANONICAL_TO_LEGACY_KIND:
                        matched_set.add(_CANONICAL_TO_LEGACY_KIND[pattern])
                    ph = ",".join("?" for _ in matched_set)
                    kind_ors.append(f"kind IN ({ph})")
                    values.extend(sorted(matched_set))
            clauses.append("(" + " OR ".join(kind_ors) + ")")

        if chat_ids_filter is not None:
            if not chat_ids_filter:
                return {
                    "events": [],
                    "next_cursor": effective_after,
                    "oldest_cursor": None,
                    "cursor_gap": False,
                }
            expanded: set[int] = set()
            for cid in chat_ids_filter:
                bare = _canonical_chat_id(int(cid))
                expanded.update({bare, -bare, int(f"-100{bare}")})
            ph = ",".join("?" for _ in expanded)
            clauses.append(f"chat_id IN ({ph})")
            values.extend(sorted(expanded))

        with self._connection() as db:
            if q is not None and q.strip():
                term = q.strip()
                if self.enable_fts and self._has_fts_table(db):
                    match_term = term
                    try:
                        db.execute(
                            "SELECT rowid FROM watcher_events_fts WHERE watcher_events_fts MATCH ? LIMIT 1",
                            (match_term,),
                        ).fetchone()
                    except sqlite3.OperationalError:
                        match_term = '"' + term.replace('"', '""') + '"'
                    clauses.append(
                        "id IN (SELECT rowid FROM watcher_events_fts WHERE watcher_events_fts MATCH ?)"
                    )
                    values.append(match_term)
                else:
                    clauses.append(
                        "(chat_id IS NULL OR chat_id NOT IN (?,?)) AND payload LIKE ?"
                    )
                    values.extend([TELEGRAM_SERVICE_CHAT_ID, SPAMBOT_USER_ID, f"%{term}%"])

            oldest = db.execute(
                f"SELECT MIN(id) FROM watcher_events WHERE {' AND '.join(base_clauses)}",
                base_values,
            ).fetchone()[0]
            where = " AND ".join(clauses)
            rows = db.execute(
                f"SELECT * FROM watcher_events WHERE {where} AND id>? ORDER BY id LIMIT ?",
                (*values, effective_after, limit),
            ).fetchall()

        events = []
        for row in rows:
            item = dict(row)
            item.pop("event_key", None)
            payload_obj = json.loads(item["payload"])
            item["payload"] = payload_obj
            if payload_obj.get("unresolved") and item.get("chat_id") == 0:
                item["chat_id"] = None
            seen_raw = item.get("seen_by_accounts")
            if isinstance(seen_raw, str):
                try:
                    item["seen_by_accounts"] = json.loads(seen_raw)
                except ValueError:
                    item["seen_by_accounts"] = [item["account_id"]]
            elif seen_raw is None:
                item["seen_by_accounts"] = [item["account_id"]]
            item["is_duplicate"] = bool(item.get("is_duplicate", 0))
            events.append(item)

        return {
            "events": events,
            "next_cursor": rows[-1]["id"] if rows else effective_after,
            "oldest_cursor": oldest,
            "cursor_gap": bool(effective_after and oldest and effective_after < oldest - 1),
        }

    def set_status(
        self,
        role: str,
        account_id: str | None,
        status: str,
        error_type: str | None = None,
        *,
        health_state: str = "healthy",
        last_rx_at: str | None = None,
        mode: str = "failover",
    ) -> None:
        with self._write_lock, self._connection() as db:
            db.execute(
                """
                INSERT OR REPLACE INTO watcher_status(
                    role, account_id, status, error_type, updated_at,
                    health_state, last_rx_at, mode
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    role,
                    account_id,
                    status,
                    error_type,
                    _iso_now(),
                    health_state,
                    last_rx_at,
                    mode,
                ),
            )

    def status(self) -> dict[str, Any]:
        with self._connection() as db:
            rows = db.execute("SELECT * FROM watcher_status ORDER BY role").fetchall()
        return {"watchers": [dict(row) for row in rows]}


def _validate_webhook_url(url: str) -> str:
    parsed = urlparse(str(url).strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Unsupported webhook URL scheme or host: {url!r}")
    return str(url).strip()


class WatcherWebhookDispatcher:
    """Background transactional-outbox webhook dispatcher with HMAC-SHA256 & retries."""

    def __init__(
        self,
        store: WatcherStore,
        webhooks: list[Any],
        *,
        http_client: Any | None = None,
        poll_interval_seconds: float = 1.0,
    ) -> None:
        self.store = store
        self._webhooks_by_id = {wh.id: wh for wh in webhooks}
        self._http_client = http_client
        self._poll_interval = poll_interval_seconds
        self._stop = asyncio.Event()
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def start(self) -> None:
        if not self._webhooks_by_id or self._tasks:
            return
        self._stop.clear()
        for wh_id in self._webhooks_by_id:
            self._tasks[wh_id] = asyncio.create_task(
                self._run_webhook(wh_id),
                name=f"watcher-webhook-dispatcher-{wh_id}",
            )

    async def stop(self) -> None:
        self._stop.set()
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _run_webhook(self, webhook_id: str) -> None:
        while not self._stop.is_set():
            try:
                processed = await self.dispatch_once(webhook_id=webhook_id, now=None)
                if processed > 0:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "watcher_webhook_dispatch_error",
                    webhook_id=webhook_id,
                    error_type=type(exc).__name__,
                )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval)
            except TimeoutError:
                pass

    def _claim_due_deliveries(
        self,
        *,
        webhook_id: str | None,
        current: float,
        now_iso: str,
        stale_cutoff: str,
    ) -> list[dict[str, Any]]:
        if webhook_id is not None:
            wh = self._webhooks_by_id.get(webhook_id)
            targets = [(webhook_id, wh)] if wh is not None else []
        else:
            targets = list(self._webhooks_by_id.items())
        if not targets:
            return []

        claimed_rows: list[dict[str, Any]] = []
        with self.store._write_lock, self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                # Recover abandoned in_flight rows left by crashed processes.
                if webhook_id is not None:
                    db.execute(
                        """
                        UPDATE watcher_webhook_deliveries
                        SET status='retry', next_attempt_at=?, updated_at=?
                        WHERE webhook_id=? AND status='in_flight' AND updated_at<=?
                        """,
                        (current, now_iso, webhook_id, stale_cutoff),
                    )
                else:
                    db.execute(
                        """
                        UPDATE watcher_webhook_deliveries
                        SET status='retry', next_attempt_at=?, updated_at=?
                        WHERE status='in_flight' AND updated_at<=?
                        """,
                        (current, now_iso, stale_cutoff),
                    )
                for wh_id, wh in targets:
                    batch_size = max(1, int(getattr(wh, "batch_size", 20)))
                    rows = db.execute(
                        """
                        SELECT * FROM watcher_webhook_deliveries
                        WHERE webhook_id=? AND status IN ('pending', 'retry') AND next_attempt_at<=?
                        ORDER BY id ASC
                        LIMIT ?
                        """,
                        (wh_id, current, batch_size),
                    ).fetchall()
                    claimed_rows.extend(dict(row) for row in rows)
                if claimed_rows:
                    ids = [int(r["id"]) for r in claimed_rows]
                    for start in range(0, len(ids), 500):
                        chunk = ids[start : start + 500]
                        ph = ",".join("?" for _ in chunk)
                        db.execute(
                            f"""
                            UPDATE watcher_webhook_deliveries
                            SET status='in_flight', updated_at=?
                            WHERE id IN ({ph})
                            """,
                            (now_iso, *chunk),
                        )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return claimed_rows

    def _reset_in_flight(self, delivery_ids: list[int], next_attempt_at: float) -> None:
        if not delivery_ids:
            return
        reset_ts = _iso_now()
        with self.store._write_lock, self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                for start in range(0, len(delivery_ids), 500):
                    chunk = delivery_ids[start : start + 500]
                    ph = ",".join("?" for _ in chunk)
                    db.execute(
                        f"""
                        UPDATE watcher_webhook_deliveries
                        SET status='retry', next_attempt_at=?, updated_at=?
                        WHERE id IN ({ph}) AND status='in_flight'
                        """,
                        (next_attempt_at, reset_ts, *chunk),
                    )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def _finalize_delivery(
        self,
        *,
        delivery_id: int,
        new_status: str,
        target_url: str,
        attempts: int,
        max_retries: int,
        next_at: float,
        status_code: int | None,
        error_text: str | None,
        now_iso: str,
    ) -> None:
        with self.store._write_lock, self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """
                    UPDATE watcher_webhook_deliveries
                    SET status=?, url=?, attempts=?, max_retries=?, next_attempt_at=?,
                        last_status_code=?, last_error=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        new_status,
                        target_url,
                        attempts,
                        max_retries,
                        next_at,
                        status_code,
                        error_text,
                        now_iso,
                        delivery_id,
                    ),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    async def dispatch_once(
        self,
        *,
        now: float | None = None,
        webhook_id: str | None = None,
    ) -> int:
        if not self._webhooks_by_id:
            return 0
        if webhook_id is not None:
            wh_target = self._webhooks_by_id.get(webhook_id)
            if wh_target is None:
                return 0
            max_timeout = float(getattr(wh_target, "timeout_seconds", 10.0))
        else:
            max_timeout = max(
                float(getattr(wh, "timeout_seconds", 10.0)) for wh in self._webhooks_by_id.values()
            )
        current = float(now) if now is not None else time.time()
        now_iso = _iso_now()
        stale_cutoff = (datetime.now(UTC) - timedelta(seconds=max_timeout + 60.0)).isoformat()

        claimed_rows = await asyncio.to_thread(
            self._claim_due_deliveries,
            webhook_id=webhook_id,
            current=current,
            now_iso=now_iso,
            stale_cutoff=stale_cutoff,
        )
        if not claimed_rows:
            return 0

        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in claimed_rows:
            grouped.setdefault(str(row["webhook_id"]), []).append(row)

        async def _run_group(wh_id: str, rows: list[dict[str, Any]]) -> int:
            wh = self._webhooks_by_id.get(wh_id)
            if wh is None:
                return 0
            done = 0
            for idx, delivery in enumerate(rows):
                try:
                    await self._deliver_one(delivery, wh, now=now)
                except BaseException:
                    remaining_ids = [int(row["id"]) for row in rows[idx:]]
                    if remaining_ids:
                        reset_at = float(now) if now is not None else time.time()
                        await asyncio.to_thread(
                            self._reset_in_flight, remaining_ids, reset_at
                        )
                    raise
                done += 1
            return done

        if len(grouped) == 1:
            only_wh_id, only_rows = next(iter(grouped.items()))
            return await _run_group(only_wh_id, only_rows)

        tasks = [
            asyncio.create_task(_run_group(wh_id, rows))
            for wh_id, rows in grouped.items()
        ]
        try:
            counts = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return sum(counts)

    async def _deliver_one(
        self,
        delivery: dict[str, Any],
        webhook: Any,
        *,
        now: float | None = None,
    ) -> None:
        sign_now = float(now) if now is not None else time.time()
        timestamp = str(int(sign_now))
        body_text = str(delivery["payload_json"])
        body_bytes = body_text.encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Telegram-Assistant-Event-Id": str(delivery["event_id"]),
            "X-Telegram-Assistant-Timestamp": timestamp,
        }
        secret = getattr(webhook, "secret", None)
        if secret:
            headers["X-Signature-256"] = compute_webhook_signature(secret, timestamp, body_bytes)

        timeout = float(getattr(webhook, "timeout_seconds", 10.0))
        target_url = str(getattr(webhook, "url", None) or delivery["url"])
        status_code: int | None = None
        error_text: str | None = None
        succeeded = False
        try:
            target_url = _validate_webhook_url(target_url)
            if self._http_client is not None:
                resp = await self._http_client.post(
                    target_url, content=body_bytes, headers=headers
                )
            else:
                import httpx

                async with httpx.AsyncClient(
                    timeout=timeout, follow_redirects=False
                ) as client:
                    resp = await client.post(
                        target_url, content=body_bytes, headers=headers
                    )
            status_code = int(getattr(resp, "status_code", 200))
            if 200 <= status_code < 300:
                succeeded = True
            else:
                error_text = f"HTTP {status_code}"
        except Exception as exc:
            error_text = f"{type(exc).__name__}: {exc}"

        done_now = float(now) if now is not None else time.time()
        attempts = int(delivery["attempts"]) + 1
        max_retries = int(getattr(webhook, "max_retries", delivery["max_retries"]))
        now_iso = _iso_now()
        if succeeded:
            new_status = "delivered"
            next_at = done_now
        elif attempts > max_retries:
            new_status = "dead_letter"
            next_at = done_now
        else:
            new_status = "retry"
            backoff = _WEBHOOK_BACKOFF_SECONDS[min(attempts - 1, len(_WEBHOOK_BACKOFF_SECONDS) - 1)]
            next_at = done_now + backoff

        await asyncio.to_thread(
            self._finalize_delivery,
            delivery_id=int(delivery["id"]),
            new_status=new_status,
            target_url=target_url,
            attempts=attempts,
            max_retries=max_retries,
            next_at=next_at,
            status_code=status_code,
            error_text=error_text,
            now_iso=now_iso,
        )


class _LocalNumericEntityResolver:
    """Zero-RPC resolver supporting numeric chat IDs for offline/cached policy checks."""

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        if isinstance(ref, int):
            bare = _canonical_chat_id(ref)
            return ResolvedEntity(chat_id=bare, title=str(ref), kind="chat")
        text = str(ref).strip()
        if text.lstrip("-").isdigit():
            bare = _canonical_chat_id(int(text))
            return ResolvedEntity(chat_id=bare, title=text, kind="chat")
        raise WatcherAccessUnavailable(
            f"Cannot resolve non-numeric access rule ref {ref!r} offline without Telegram connection"
        )


class _HybridEntityResolver:
    """Resolves numeric IDs with 0 RPC and falls back to Telethon only for handles/titles."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def resolve(self, ref: str | int) -> ResolvedEntity:
        if isinstance(ref, int):
            return ResolvedEntity(
                chat_id=_canonical_chat_id(ref), title=str(ref), kind="chat"
            )
        text = str(ref).strip()
        if text.lstrip("-").isdigit():
            return ResolvedEntity(
                chat_id=_canonical_chat_id(int(text)), title=text, kind="chat"
            )
        return await self._inner.resolve(ref)


class _CachedOnlyFolderBackend:
    """Fail-closed folder backend for offline reads when FolderMembershipCache has no data."""

    def __init__(self, account_id: str) -> None:
        self._account_id = account_id

    async def list_folder_chat_ids(self) -> list[Any]:
        raise WatcherAccessUnavailable(
            f"Restricted folder access policy for account '{self._account_id}' cannot be verified "
            "offline: folder membership cache is empty. Start the watcher/server to warm the cache "
            "or query the HTTP API."
        )

    async def list_folders(self) -> list[Any]:
        return await self.list_folder_chat_ids()


def _policy_allows_unresolved_deletes(access: Any) -> bool:
    if access is None:
        return True
    return any(
        getattr(rule, "all", False) and "read" in getattr(rule, "effective_permissions", [])
        for rule in getattr(access, "rules", [])
    )


def _extract_raw_events(
    update: Any,
    *,
    account_id: str,
    store: WatcherStore,
    self_user_id: int | None = None,
    allow_unresolved_delete: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[str, Any]]]:
    """Parse a raw TL Update (or legacy SimpleNamespace) into normalized event records with 0 RPC.

    Returns ``(events, side_effects)`` where ``side_effects`` may include:
    - ``("dialog_filter", update)``
    - ``("dialog_filters_invalidate", update)``
    - ``("channel_gap", (channel_id, pts))``
    - ``("enrich_join_request", (chat_id, peer))``
    - ``("enrich_invite_link", (chat_id, message_id))``
    """
    cls_name = type(update).__name__
    extracted: list[dict[str, Any]] = []
    side_effects: list[tuple[str, Any]] = []

    # 1. Folder updates (event-driven FolderMembershipCache maintenance!)
    if cls_name == "UpdateDialogFilter":
        side_effects.append(("dialog_filter", update))
        flt = getattr(update, "filter", None)
        chat_count = 0
        if flt is not None:
            filter_chat_ids, _has_unresolved_self = _extract_filter_chat_ids(
                flt, self_user_id=self_user_id
            )
            chat_count = len(filter_chat_ids)
        extracted.append(
            {
                "chat_id": 0,
                "message_id": int(getattr(update, "id", 0)),
                "kind": "folder.updated",
                "payload": {
                    "update_type": cls_name,
                    "folder_id": getattr(update, "id", None),
                    "deleted": flt is None,
                    "title": _extract_filter_title(flt) if flt is not None else None,
                    "chat_count": chat_count,
                },
                "skip_chat_auth": True,
            }
        )
        return extracted, side_effects

    if cls_name in {"UpdateDialogFilters", "UpdateDialogFilterOrder", "UpdateFolderPeers"}:
        side_effects.append(("dialog_filters_invalidate", update))
        payload: dict[str, Any] = {"update_type": cls_name}
        if cls_name == "UpdateDialogFilterOrder":
            payload["order"] = list(getattr(update, "order", None) or ())
        elif cls_name == "UpdateFolderPeers":
            peers_out = []
            for fp in getattr(update, "folder_peers", None) or ():
                peers_out.append(
                    {
                        "chat_id": _extract_peer_chat_id(getattr(fp, "peer", None)),
                        "folder_id": getattr(fp, "folder_id", None),
                    }
                )
            payload["folder_peers"] = peers_out
        extracted.append(
            {
                "chat_id": 0,
                "message_id": 0,
                "kind": "folder.updated",
                "payload": payload,
                "skip_chat_auth": True,
            }
        )
        return extracted, side_effects

    # 2. Channel gap tracking
    if cls_name == "UpdateChannelTooLong":
        channel_id = int(getattr(update, "channel_id", 0))
        chat_id = int(f"-100{abs(channel_id)}")
        pts = getattr(update, "pts", None)
        side_effects.append(("channel_gap", (channel_id, pts)))
        extracted.append(
            {
                "chat_id": chat_id,
                "message_id": int(pts or 0),
                "kind": "channel.gap",
                "payload": {"channel_id": channel_id, "pts": pts},
            }
        )
        return extracted, side_effects

    # 3. Short messages (UpdateShortMessage / UpdateShortChatMessage)
    if cls_name in {"UpdateShortMessage", "UpdateShortChatMessage"}:
        if cls_name == "UpdateShortMessage":
            chat_id = int(getattr(update, "user_id", 0))
            sender_id = self_user_id if getattr(update, "out", False) else chat_id
        else:
            chat_id = -abs(int(getattr(update, "chat_id", 0)))
            sender_id = getattr(update, "from_id", None)
        msg_id = int(getattr(update, "id", 0))
        date = getattr(update, "date", None)
        raw_text = getattr(update, "message", None)
        is_777000 = chat_id == TELEGRAM_SERVICE_CHAT_ID
        is_spambot = chat_id == SPAMBOT_USER_ID
        is_service_peer = chat_id in SERVICE_NOTICE_CHAT_IDS
        payload = {
            "text": None if is_service_peer else raw_text,
            "date": date.isoformat() if isinstance(date, datetime) else None,
            "edit_date": None,
            "outgoing": bool(getattr(update, "out", False)),
            "has_media": False,
            "media": None,
            "sender_id": sender_id,
            "topic_id": None,
            "reply_to_msg_id": _extract_reply_to_msg_id(update),
            "fwd_from": _extract_fwd_from(getattr(update, "fwd_from", None)),
            "via_bot_id": getattr(update, "via_bot_id", None),
            "entities_summary": _extract_entities_summary(getattr(update, "entities", None)),
        }
        if is_777000:
            payload["service_notice"] = True
            payload["notice_kind"] = _classify_service_notice(raw_text)
        elif is_spambot:
            payload["service_notice"] = True
            payload["spambot_notice"] = True
        store.index_message(account_id, msg_id, chat_id, None)
        extracted.append(
            {
                "chat_id": chat_id,
                "message_id": msg_id,
                "kind": "message.new",
                "actor_id": sender_id,
                "occurred_at": payload["date"],
                "payload": payload,
            }
        )
        if is_spambot:
            extracted.append(
                {
                    "chat_id": 0,
                    "message_id": msg_id,
                    "kind": "account.health",
                    "payload": {
                        "health_state": "degraded",
                        "reason": "spambot_notice",
                        "service_notice": True,
                        "source_chat_id": SPAMBOT_USER_ID,
                    },
                    "skip_chat_auth": True,
                }
            )
        return extracted, side_effects

    # 4. New/Edited messages (UpdateNewMessage / UpdateNewChannelMessage / UpdateEdit* / legacy SimpleNamespace)
    if cls_name in _MESSAGE_UPDATE_TYPES or (
        isinstance(update, SimpleNamespace) and hasattr(update, "message")
    ):
        message = getattr(update, "message", None)
        if message is None:
            return extracted, side_effects
        is_edit = cls_name in {"UpdateEditMessage", "UpdateEditChannelMessage"}
        chat_id = _extract_peer_chat_id(getattr(message, "peer_id", None))
        if chat_id is None:
            chat_id = getattr(update, "chat_id", None)
        if chat_id is None:
            return extracted, side_effects

        msg_id = int(getattr(message, "id", 0))
        sender_id = _extract_peer_chat_id(getattr(message, "from_id", None))
        if sender_id is None and chat_id > 0 and not getattr(message, "out", False):
            sender_id = chat_id
        elif sender_id is None and getattr(message, "out", False):
            sender_id = self_user_id
        topic_id = _extract_topic_id(message)
        reply_to_msg_id = _extract_reply_to_msg_id(message)
        date = getattr(message, "date", None)
        edit_date = getattr(message, "edit_date", None)
        date_iso = date.isoformat() if isinstance(date, datetime) else None
        edit_iso = edit_date.isoformat() if isinstance(edit_date, datetime) else None

        # Check MessageService actions
        action = getattr(message, "action", None)
        if action is not None and (
            type(message).__name__ == "MessageService" or getattr(message, "message", None) is None
        ):
            action_name = type(action).__name__
            svc_kind: str | None = None
            svc_payload: dict[str, Any] = {
                "date": date_iso,
                "actor_id": sender_id,
                "topic_id": topic_id,
                "action": action_name,
            }
            if action_name == "MessageActionChatAddUser":
                svc_kind = "member.added"
                svc_payload["users"] = list(getattr(action, "users", None) or ())
            elif action_name == "MessageActionChatJoinedByLink":
                svc_kind = "member.joined_by_link"
                svc_payload["inviter_id"] = getattr(action, "inviter_id", None)
                side_effects.append(("enrich_invite_link", (chat_id, msg_id)))
            elif action_name == "MessageActionChatJoinedByRequest":
                svc_kind = "member.joined_by_request"
            elif action_name == "MessageActionChatDeleteUser":
                svc_kind = "member.removed"
                svc_payload["user_id"] = getattr(action, "user_id", None)
            elif action_name == "MessageActionChatEditTitle":
                svc_kind = "group.title_changed"
                svc_payload["title"] = getattr(action, "title", None)
            elif action_name in {"MessageActionChatEditPhoto", "MessageActionChatDeletePhoto"}:
                svc_kind = "group.photo_changed"
                svc_payload["deleted"] = action_name == "MessageActionChatDeletePhoto"
            elif action_name == "MessageActionSetMessagesTTL":
                svc_kind = "group.ttl_changed"
                svc_payload["period"] = getattr(action, "period", None)
                svc_payload["auto_setting_from"] = getattr(action, "auto_setting_from", None)
            elif action_name in {"MessageActionChannelMigrateFrom", "MessageActionChatMigrateTo"}:
                svc_kind = "group.migrated"
                svc_payload["title"] = getattr(action, "title", None)
                svc_payload["from_chat_id"] = getattr(action, "chat_id", None)
                svc_payload["to_channel_id"] = getattr(action, "channel_id", None)
            elif action_name == "MessageActionTopicCreate":
                svc_kind = "topic.created"
                topic_id = msg_id
                svc_payload["topic_id"] = topic_id
                svc_payload["title"] = getattr(action, "title", None)
                svc_payload["icon_color"] = getattr(action, "icon_color", None)
                svc_payload["icon_emoji_id"] = getattr(action, "icon_emoji_id", None)
            elif action_name == "MessageActionTopicEdit":
                svc_kind = "topic.edited"
                topic_id = topic_id or reply_to_msg_id or msg_id
                svc_payload["topic_id"] = topic_id
                svc_payload["title"] = getattr(action, "title", None)
                svc_payload["closed"] = getattr(action, "closed", None)
                svc_payload["hidden"] = getattr(action, "hidden", None)
                svc_payload["icon_emoji_id"] = getattr(action, "icon_emoji_id", None)
            elif action_name == "MessageActionPinMessage":
                svc_kind = "message.pinned_service"
                svc_payload["pinned_msg_id"] = reply_to_msg_id
            if svc_kind is not None:
                extracted.append(
                    {
                        "chat_id": chat_id,
                        "topic_id": topic_id,
                        "message_id": msg_id,
                        "actor_id": sender_id,
                        "kind": svc_kind,
                        "occurred_at": date_iso,
                        "payload": svc_payload,
                    }
                )
            return extracted, side_effects

        # Regular message
        raw_text = getattr(message, "message", None)
        is_777000 = chat_id == TELEGRAM_SERVICE_CHAT_ID
        is_spambot = chat_id == SPAMBOT_USER_ID
        is_service_peer = chat_id in SERVICE_NOTICE_CHAT_IDS
        media_obj = getattr(message, "media", None)
        grouped_id = getattr(message, "grouped_id", None)
        media_meta = _extract_media_metadata(media_obj, grouped_id=grouped_id)
        payload = {
            "text": None if is_service_peer else raw_text,
            "date": edit_iso or date_iso,
            "edit_date": edit_iso,
            "outgoing": bool(getattr(message, "out", False)),
            "has_media": media_obj is not None,
            "media": media_meta,
            "sender_id": sender_id,
            "topic_id": topic_id,
            "reply_to_msg_id": reply_to_msg_id,
            "fwd_from": _extract_fwd_from(getattr(message, "fwd_from", None)),
            "via_bot_id": getattr(message, "via_bot_id", None),
            "entities_summary": _extract_entities_summary(getattr(message, "entities", None)),
        }
        if is_777000:
            payload["service_notice"] = True
            payload["notice_kind"] = _classify_service_notice(raw_text)
        elif is_spambot:
            payload["service_notice"] = True
            payload["spambot_notice"] = True

        if not is_edit and not _is_channel_chat_id(chat_id):
            store.index_message(account_id, msg_id, chat_id, topic_id)

        extracted.append(
            {
                "chat_id": chat_id,
                "topic_id": topic_id,
                "message_id": msg_id,
                "actor_id": sender_id,
                "kind": "message.edited" if is_edit else "message.new",
                "occurred_at": edit_iso or date_iso,
                "payload": payload,
            }
        )
        if is_spambot and not is_edit:
            extracted.append(
                {
                    "chat_id": 0,
                    "message_id": msg_id,
                    "kind": "account.health",
                    "payload": {
                        "health_state": "degraded",
                        "reason": "spambot_notice",
                        "service_notice": True,
                        "source_chat_id": SPAMBOT_USER_ID,
                    },
                    "skip_chat_auth": True,
                }
            )
        return extracted, side_effects

    # 5. Deletions
    if cls_name == "UpdateDeleteChannelMessages":
        channel_id = int(getattr(update, "channel_id", 0))
        chat_id = int(f"-100{abs(channel_id)}")
        for msg_id in getattr(update, "messages", None) or ():
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": int(msg_id),
                    "kind": "message.deleted",
                    "payload": {},
                }
            )
        return extracted, side_effects

    if cls_name == "UpdateDeleteMessages":
        msg_ids = [int(m) for m in (getattr(update, "messages", None) or ())]
        resolved = store.lookup_messages(account_id, msg_ids)
        for msg_id in msg_ids:
            hit = resolved.get(msg_id)
            if hit is not None:
                resolved_chat_id, resolved_topic_id = hit
                extracted.append(
                    {
                        "chat_id": resolved_chat_id,
                        "topic_id": resolved_topic_id,
                        "message_id": msg_id,
                        "kind": "message.deleted",
                        "payload": {"resolved_from_index": True, "topic_id": resolved_topic_id},
                    }
                )
            elif allow_unresolved_delete:
                extracted.append(
                    {
                        "chat_id": None,
                        "message_id": msg_id,
                        "kind": "message.deleted",
                        "payload": {"unresolved": True},
                        "skip_chat_auth": True,
                    }
                )
        return extracted, side_effects

    # 6. Admin/Participant & Invite attribution
    if cls_name in {"UpdateChannelParticipant", "UpdateChatParticipant"}:
        if cls_name == "UpdateChannelParticipant":
            chat_id = int(f"-100{abs(int(getattr(update, 'channel_id', 0)))}")
        else:
            chat_id = -abs(int(getattr(update, "chat_id", 0)))
        actor_id = getattr(update, "actor_id", None)
        user_id = getattr(update, "user_id", None)
        prev_p = _serialize_participant(getattr(update, "prev_participant", None))
        new_p = _serialize_participant(getattr(update, "new_participant", None))
        invite = _serialize_invite(getattr(update, "invite", None))
        date = getattr(update, "date", None)
        date_iso = date.isoformat() if isinstance(date, datetime) else None
        prev_type = prev_p["type"] if prev_p else None
        new_type = new_p["type"] if new_p else None
        diff = {
            "prev_type": prev_type,
            "new_type": new_type,
            "admin_rights_changed": (prev_p.get("admin_rights") if prev_p else None)
            != (new_p.get("admin_rights") if new_p else None),
            "banned_rights_changed": (prev_p.get("banned_rights") if prev_p else None)
            != (new_p.get("banned_rights") if new_p else None),
        }
        payload = {
            "actor_id": actor_id,
            "user_id": user_id,
            "prev_participant": prev_p,
            "new_participant": new_p,
            "diff": diff,
            "invite": invite,
            "date": date_iso,
        }
        extracted.append(
            {
                "chat_id": chat_id,
                "message_id": int(user_id or 0),
                "actor_id": actor_id,
                "kind": "participant.updated",
                "occurred_at": date_iso,
                "payload": payload,
            }
        )
        if self_user_id is not None and user_id == self_user_id and (
            diff["admin_rights_changed"] or prev_type != new_type
        ):
            prev_admin = prev_p.get("admin_rights") if prev_p else None
            new_admin = new_p.get("admin_rights") if new_p else None
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": int(user_id),
                    "actor_id": actor_id,
                    "kind": "account.admin_rights_changed",
                    "occurred_at": date_iso,
                    "payload": {
                        "actor_id": actor_id,
                        "user_id": user_id,
                        "prev_type": prev_type,
                        "new_type": new_type,
                        "prev_admin_rights": prev_admin,
                        "new_admin_rights": new_admin,
                        "lost_admin": bool(prev_admin and not new_admin),
                        "date": date_iso,
                    },
                }
            )
        return extracted, side_effects

    # 7. Join requests
    if cls_name == "UpdatePendingJoinRequests":
        peer = getattr(update, "peer", None)
        chat_id = _extract_peer_chat_id(peer)
        if chat_id is not None:
            requesters = list(getattr(update, "recent_requesters", None) or ())
            side_effects.append(("enrich_join_request", (chat_id, peer)))
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": int(requesters[0]) if requesters else 0,
                    "actor_id": int(requesters[0]) if requesters else None,
                    "kind": "join_request.pending",
                    "payload": {
                        "requests_pending": getattr(update, "requests_pending", 0),
                        "recent_requesters": requesters,
                    },
                }
            )
        return extracted, side_effects

    if cls_name == "UpdateBotChatInviteRequester":
        chat_id = _extract_peer_chat_id(getattr(update, "peer", None))
        if chat_id is not None:
            user_id = getattr(update, "user_id", None)
            date = getattr(update, "date", None)
            date_iso = date.isoformat() if isinstance(date, datetime) else None
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": int(user_id or 0),
                    "actor_id": user_id,
                    "kind": "join_request.pending",
                    "occurred_at": date_iso,
                    "payload": {
                        "user_id": user_id,
                        "about": getattr(update, "about", None),
                        "invite": _serialize_invite(getattr(update, "invite", None)),
                        "date": date_iso,
                    },
                }
            )
        return extracted, side_effects

    # 8. Pins
    if cls_name in {"UpdatePinnedMessages", "UpdatePinnedChannelMessages"}:
        if cls_name == "UpdatePinnedChannelMessages":
            chat_id = int(f"-100{abs(int(getattr(update, 'channel_id', 0)))}")
        else:
            chat_id = _extract_peer_chat_id(getattr(update, "peer", None))
        if chat_id is not None:
            msgs = [int(m) for m in (getattr(update, "messages", None) or ())]
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": msgs[0] if msgs else 0,
                    "kind": "message.pinned",
                    "payload": {
                        "pinned": bool(getattr(update, "pinned", False)),
                        "messages": msgs,
                    },
                }
            )
        return extracted, side_effects

    # 9. Reactions
    if cls_name == "UpdateMessageReactions":
        chat_id = _extract_peer_chat_id(getattr(update, "peer", None))
        if chat_id is not None:
            msg_id = int(getattr(update, "msg_id", 0))
            top_msg_id = getattr(update, "top_msg_id", None)
            rx = getattr(update, "reactions", None)
            results = []
            for r in getattr(rx, "results", None) or ():
                results.append(
                    {
                        "reaction": _serialize_reaction(getattr(r, "reaction", None)),
                        "count": int(getattr(r, "count", 0)),
                    }
                )
            recent = []
            for r in getattr(rx, "recent_reactions", None) or ():
                recent.append(
                    {
                        "peer_id": _extract_peer_chat_id(getattr(r, "peer_id", None)),
                        "reaction": _serialize_reaction(getattr(r, "reaction", None)),
                    }
                )
            extracted.append(
                {
                    "chat_id": chat_id,
                    "topic_id": int(top_msg_id) if top_msg_id is not None else None,
                    "message_id": msg_id,
                    "kind": "message.reactions",
                    "payload": {
                        "msg_id": msg_id,
                        "top_msg_id": top_msg_id,
                        "results": results,
                        "recent_reactions": recent,
                    },
                }
            )
        return extracted, side_effects

    # 10. Unread / Read state
    if cls_name in {"UpdateReadHistoryInbox", "UpdateReadChannelInbox"}:
        if cls_name == "UpdateReadChannelInbox":
            chat_id = int(f"-100{abs(int(getattr(update, 'channel_id', 0)))}")
        else:
            chat_id = _extract_peer_chat_id(getattr(update, "peer", None))
        if chat_id is not None:
            max_id = int(getattr(update, "max_id", 0))
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": max_id,
                    "kind": "chat.read_inbox",
                    "payload": {
                        "max_id": max_id,
                        "still_unread_count": getattr(update, "still_unread_count", None),
                    },
                }
            )
        return extracted, side_effects

    if cls_name in {"UpdateReadHistoryOutbox", "UpdateReadChannelOutbox"}:
        if cls_name == "UpdateReadChannelOutbox":
            chat_id = int(f"-100{abs(int(getattr(update, 'channel_id', 0)))}")
        else:
            chat_id = _extract_peer_chat_id(getattr(update, "peer", None))
        if chat_id is not None:
            max_id = int(getattr(update, "max_id", 0))
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": max_id,
                    "kind": "chat.read_outbox",
                    "payload": {"max_id": max_id},
                }
            )
        return extracted, side_effects

    # 11. Notify settings
    if cls_name == "UpdateNotifySettings":
        peer_wrapper = getattr(update, "peer", None)
        peer = getattr(peer_wrapper, "peer", peer_wrapper)
        chat_id = _extract_peer_chat_id(peer)
        ns = getattr(update, "notify_settings", None)
        if chat_id is not None:
            extracted.append(
                {
                    "chat_id": chat_id,
                    "message_id": 0,
                    "kind": "chat.notify_changed",
                    "payload": {
                        "mute_until": getattr(ns, "mute_until", None),
                        "silent": getattr(ns, "silent", None),
                        "show_previews": getattr(ns, "show_previews", None),
                    },
                }
            )
        return extracted, side_effects

    return extracted, side_effects


def _classify_health_state(exc: BaseException, safety: AccountSafetyError) -> tuple[str, AlertType]:
    if isinstance(safety, AccountFrozenError):
        return "frozen", AlertType.ACCOUNT_FROZEN
    if isinstance(safety, PeerFloodAccountError):
        return "degraded", AlertType.ACCOUNT_PEER_FLOOD
    if isinstance(safety, AccountBannedError):
        combined = f"{type(exc).__name__} {exc} {getattr(exc, 'message', '')}".upper()
        if any(
            m in combined
            for m in ("SESSION_REVOKED", "SESSIONREVOKED", "AUTH_KEY_UNREGISTERED", "AUTHKEYUNREGISTERED", "AUTH_KEY_DUPLICATED", "AUTHKEYDUPLICATED")
        ):
            return "revoked", AlertType.ACCOUNT_BANNED
        return "banned", AlertType.ACCOUNT_BANNED
    return "degraded", AlertType.ACCOUNT_PEER_FLOOD


def _build_alert_emitter(config: Any) -> AlertEmitter:
    sinks: list[AlertSink] = [LogAlertSink()]
    alerts_cfg = getattr(config, "alerts", None)
    webhook_url = getattr(alerts_cfg, "webhook_url", None) if alerts_cfg is not None else None
    if webhook_url:
        sinks.append(WebhookAlertSink(webhook_url))
    return AlertEmitter(sinks)


def _apply_dialog_filter_to_cache(
    cache: FolderMembershipCache,
    update: Any,
    *,
    self_user_id: int | None = None,
) -> None:
    """Apply an incoming ``UpdateDialogFilter`` directly to SQLite cache (0 RPC)."""
    filter_id = getattr(update, "id", None)
    if filter_id is None:
        cache.clear()
        return
    loaded = cache.load()
    if loaded is None:
        # Don't persist a partial folder map when full map isn't cached yet.
        cache.clear()
        return
    mapping: MembershipMap = {
        fid: (name, set(ids)) for fid, (name, ids) in loaded[0].items()
    }
    flt = getattr(update, "filter", None)
    if flt is None:
        mapping.pop(int(filter_id), None)
    else:
        title = _extract_filter_title(flt)
        chat_ids, has_unresolved_self = _extract_filter_chat_ids(
            flt, self_user_id=self_user_id
        )
        if has_unresolved_self:
            cache.clear()
            return
        mapping[int(filter_id)] = (title, chat_ids)
    cache.save(mapping, time.time())


class WatcherSupervisor:
    def __init__(
        self,
        config: Any,
        runtime: Any,
        database_path: Path,
        *,
        config_path: Path | None = None,
        alert_emitter: AlertEmitter | None = None,
        webhook_http_client: Any | None = None,
        shutdown_drain_timeout_seconds: float | None = None,
    ):
        self.config = config
        self.config_path = config_path
        self.runtime = runtime
        self.database_path = Path(database_path)
        self._task: asyncio.Task | None = None
        self._worker_tasks: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()
        self._stopping = False
        self._drain_timed_out = False
        if shutdown_drain_timeout_seconds is not None:
            self._shutdown_drain_timeout_seconds = max(0.0, float(shutdown_drain_timeout_seconds))
        else:
            self._shutdown_drain_timeout_seconds = max(
                0.0,
                float(
                    getattr(
                        getattr(config, "watcher", None),
                        "shutdown_drain_timeout_seconds",
                        _DEFAULT_SHUTDOWN_DRAIN_TIMEOUT_SECONDS,
                    )
                ),
            )
        self._db_executor: ThreadPoolExecutor | None = None
        self._account_queues: dict[str, asyncio.Queue[Any]] = {}
        self._account_consumers: dict[str, asyncio.Task[None]] = {}
        self._client = None
        self._handlers: list[tuple[Any, Any]] = []
        self._account: str | None = None
        self._failover_target: str | None = None
        self._failover_electing: bool = False
        self._config_stat_key: tuple[int, int, int] | None = None
        self._config_dump: dict[str, Any] | None = (
            config.model_dump() if hasattr(config, "model_dump") else None
        )
        self._generation = 0
        self.store: WatcherStore | None = None
        self._lease: FileLock | None = None
        self._worker_leases: dict[str, FileLock] = {}
        self._configured_managers: list[Any] = []
        self._authorizers: dict[tuple[str, str, int | None, bool], Authorizer] = {}
        self._folder_caches: dict[str, FolderMembershipCache] = {}
        self._worker_clients: dict[str, Any] = {}
        self._worker_handlers: dict[str, list[tuple[Any, Any]]] = {}
        self._worker_generations: dict[str, int] = {}
        self._last_rx_monotonic: dict[str, float] = {}
        self._last_rx_iso: dict[str, str] = {}
        self._last_probe_monotonic: dict[str, float] = {}
        self._next_probe_delay: dict[str, float] = {}
        self._health_states: dict[str, str] = {}
        self._enrichment_cooldowns: dict[tuple[str, str, int], float] = {}
        self._last_enrichments: dict[tuple[str, str, int], dict[str, Any]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._alert_emitter = alert_emitter or _build_alert_emitter(config)
        self._webhook_http_client = webhook_http_client
        self._webhook_dispatcher: WatcherWebhookDispatcher | None = None
        self._prune_task: asyncio.Task[None] | None = None
        self.event_bus: WatcherEventBus = get_event_bus(self.database_path)

    @property
    def is_running(self) -> bool:
        if self._stopping or self._stop.is_set():
            return False
        if self._task is not None and not self._task.done():
            return True
        return any(not t.done() for t in self._worker_tasks.values())

    def _ensure_db_executor(self) -> ThreadPoolExecutor:
        if self._db_executor is None:
            self._db_executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="watcher-db",
            )
        return self._db_executor

    def _shutdown_db_executor(
        self, *, wait: bool = True, cancel_futures: bool = False
    ) -> None:
        executor = self._db_executor
        self._db_executor = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    async def _run_db(self, func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        executor = self._ensure_db_executor()
        if kwargs:
            call: Callable[[], Any] = functools.partial(func, *args, **kwargs)
        elif args:
            call = functools.partial(func, *args)
        else:
            call = func
        return await loop.run_in_executor(executor, call)

    def _ensure_account_consumer(self, account_id: str) -> asyncio.Queue[Any]:
        queue = self._account_queues.get(account_id)
        consumer = self._account_consumers.get(account_id)
        if queue is None or consumer is None or consumer.done():
            queue = asyncio.Queue()
            self._account_queues[account_id] = queue
            self._account_consumers[account_id] = asyncio.create_task(
                self._consume_account_queue(account_id, queue),
                name=f"watcher-consumer-{account_id}",
            )
        return queue

    async def _consume_account_queue(
        self, account_id: str, queue: asyncio.Queue[Any]
    ) -> None:
        while True:
            item = await queue.get()
            try:
                if item is _QUEUE_DRAIN_SENTINEL:
                    return
                await item()
            except asyncio.CancelledError as exc:
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 0:
                    raise
                logger.warning(
                    "watcher_queue_item_cancelled",
                    account_id=account_id,
                    error_type=type(exc).__name__,
                )
            except Exception as exc:
                logger.error(
                    "watcher_queue_item_failed",
                    account_id=account_id,
                    error_type=type(exc).__name__,
                )
            finally:
                queue.task_done()

    async def _join_account_queue(self, account_id: str) -> None:
        queue = self._account_queues.get(account_id)
        consumer = self._account_consumers.get(account_id)
        if queue is None or consumer is None or consumer.done():
            return
        join_task = asyncio.create_task(queue.join())
        try:
            done, _pending = await asyncio.wait(
                {join_task, consumer},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if join_task in done:
                await join_task
        finally:
            if not join_task.done():
                join_task.cancel()
                with suppress(asyncio.CancelledError):
                    await join_task

    async def drain(
        self, account_id: str | None = None, *, timeout: float | None = None
    ) -> bool:
        """Wait until all currently enqueued updates for one or all accounts are processed."""
        await asyncio.sleep(0)
        targets = (
            [account_id]
            if account_id is not None
            else list(self._account_queues.keys())
        )
        coros = [self._join_account_queue(acc) for acc in targets]
        if not coros:
            return True
        gather_coro = asyncio.gather(*coros)
        if timeout is None:
            await gather_coro
            return True
        try:
            await asyncio.wait_for(gather_coro, timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def _drain_and_close_consumers(self, *, timeout: float) -> bool:
        """Drain all per-account queues and stop their consumer tasks within ``timeout``."""
        if not self._account_consumers:
            self._account_queues.clear()
            return True

        active_consumers: list[asyncio.Task[None]] = []
        for account_id, consumer in list(self._account_consumers.items()):
            if consumer.done():
                continue
            queue = self._account_queues.get(account_id)
            if queue is not None:
                queue.put_nowait(_QUEUE_DRAIN_SENTINEL)
            active_consumers.append(consumer)

        if not active_consumers:
            self._account_consumers.clear()
            self._account_queues.clear()
            return True

        timed_out = False
        try:
            done, pending = await asyncio.wait(
                active_consumers, timeout=max(0.0, timeout)
            )
            timed_out = bool(pending)
            if timed_out:
                remaining_queued = sum(
                    q.qsize() for q in self._account_queues.values()
                )
                logger.warning(
                    "watcher_shutdown_drain_timeout",
                    timeout_seconds=timeout,
                    pending_consumers=len(pending),
                    remaining_queued=remaining_queued,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if not task.cancelled():
                    task.exception()
        finally:
            self._account_consumers.clear()
            self._account_queues.clear()

        return not timed_out

    def _folder_cache(self, account_id: str) -> FolderMembershipCache:
        if self.store is not None:
            return self.store.folder_cache(account_id)
        cache = self._folder_caches.get(account_id)
        if cache is None:
            cache = FolderMembershipCache(self.database_path, account_id=account_id)
            self._folder_caches[account_id] = cache
        return cache

    def _get_authorizer(
        self, account_id: str, effective: Any, client: Any
    ) -> Authorizer:
        fp = access_fingerprint(effective.telegram.access)
        client_id = id(client) if client is not None else None
        is_online = client is not None
        key = (account_id, fp, client_id, is_online)
        auth = self._authorizers.get(key)
        if auth is None:
            for old_key in [
                k for k in self._authorizers if k[0] == account_id and k[1] == fp
            ]:
                self._authorizers.pop(old_key, None)
            auth = Authorizer(
                effective.telegram.access,
                resolver=_HybridEntityResolver(TelethonEntityResolver(client)),
                folder_backend=TelethonFolderBackend(client),
                cache=self._folder_cache(account_id),
            )
            self._authorizers[key] = auth
        return auth

    def _reset_authorizer_memberships(self, account_id: str) -> None:
        for key, auth in list(self._authorizers.items()):
            if key[0] == account_id:
                auth._memberships = None
        # Also invalidate any read-path cached authorizers on runtime
        cached_map = getattr(self.runtime, "_watcher_read_authorizers", None)
        if isinstance(cached_map, dict):
            for key, auth in list(cached_map.items()):
                if key[0] == account_id:
                    auth._memberships = None

    def _jittered_probe_delay(self) -> float:
        base = float(getattr(self.config.watcher, "silence_probe_seconds", 600.0))
        return max(1.0, base * random.uniform(0.85, 1.15))

    def _target_accounts(self) -> list[str]:
        settings = self.config.watcher
        if settings.mode == "multi_active":
            raw = list(settings.accounts) if settings.accounts else list(self.config.roles.get(settings.role, []))
            accounts_map = getattr(self.config, "accounts", {})
            result = []
            for acc in raw:
                prof = accounts_map.get(acc)
                if prof is None or getattr(prof, "enabled", True):
                    result.append(acc)
            return result
        return list(self.config.roles[settings.role])

    async def start(self) -> None:
        settings = getattr(self.config, "watcher", None)
        if settings is None or not settings.enabled or self._task is not None or self._worker_tasks:
            return
        self._stopping = False
        self._drain_timed_out = False
        self.store = await self._run_db(
            WatcherStore,
            self.database_path,
            retain=settings.retain_event_count,
            retain_days=getattr(settings, "retain_days", 30),
            enable_fts=getattr(settings, "enable_fts", False),
        )
        self._stop.clear()

        from telegram_assistant.telegram_client.accounts import AccountSelectionError

        if settings.mode == "multi_active":
            targets = self._target_accounts()
            acquired_leases: dict[str, FileLock] = {}
            try:
                for account_id in targets:
                    lease = FileLock(
                        str(self.database_path.resolve())
                        + f".watcher-{settings.role}-{account_id}.lock",
                        timeout=0,
                        preserve_lock_file=True,
                        fallback_to_soft=False,
                    )
                    lease.acquire()
                    acquired_leases[account_id] = lease
                    try:
                        manager = self.runtime.get_manager(account_id)
                    except AccountSelectionError:
                        continue

                    async def before_connect(client, selected=account_id):
                        if not self._stopping and not self._stop.is_set():
                            await self._attach_worker(selected, client, recover=False)

                    manager.configure_watcher(before_connect)
                    self._configured_managers.append(manager)
            except BaseException:
                for manager in self._configured_managers:
                    manager.configure_watcher(None)
                self._configured_managers.clear()
                for lease in acquired_leases.values():
                    lease.release()
                raise
            self._worker_leases = acquired_leases
            for account_id in targets:
                self._worker_tasks[account_id] = asyncio.create_task(
                    self._run_multi_worker(account_id),
                    name=f"telegram-watcher-{account_id}",
                )
        else:
            lease = FileLock(
                str(self.database_path.resolve()) + f".watcher-{settings.role}.lock",
                timeout=0,
                preserve_lock_file=True,
                fallback_to_soft=False,
            )
            lease.acquire()
            self._lease = lease
            try:
                for selected in self.config.roles[settings.role]:
                    try:
                        manager = self.runtime.get_manager(selected)
                    except AccountSelectionError:
                        continue

                    async def before_connect(client, selected=selected):
                        if self._stopping or self._stop.is_set():
                            return
                        if selected == self._failover_target or (
                            self._failover_electing and self._account is None
                        ):
                            await self._attach(selected, client, recover=False)

                    manager.configure_watcher(before_connect)
                    self._configured_managers.append(manager)
            except BaseException:
                for manager in self._configured_managers:
                    manager.configure_watcher(None)
                self._configured_managers.clear()
                self._lease.release()
                self._lease = None
                raise
            self._task = asyncio.create_task(self._run(), name="telegram-watcher")

        webhooks = list(getattr(settings, "webhooks", None) or ())
        if webhooks:
            self._webhook_dispatcher = WatcherWebhookDispatcher(
                self.store,
                webhooks,
                http_client=self._webhook_http_client,
            )
            self._webhook_dispatcher.start()

        self._prune_task = asyncio.create_task(self._run_periodic_prune(), name="watcher-prune")

    async def _run_periodic_prune(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=_DEFAULT_PRUNE_INTERVAL_SECONDS)
            except TimeoutError:
                if self.store is not None:
                    try:
                        await self._run_db(self.store.prune)
                    except Exception as exc:
                        logger.warning("watcher_prune_failed", error_type=type(exc).__name__)

    async def wait(self) -> None:
        tasks: list[asyncio.Task] = []
        if self._task is not None:
            tasks.append(self._task)
        tasks.extend(self._worker_tasks.values())
        if tasks:
            await asyncio.gather(*tasks)

    def _check_config(self) -> bool:
        if self.config_path is None:
            return True
        try:
            st = self.config_path.stat()
        except OSError as exc:
            self.runtime._restart_required = True
            logger.error("watcher_config_unavailable", error_type=type(exc).__name__)
            return False
        stat_key = (st.st_mtime_ns, st.st_size, st.st_ino)
        if self._config_stat_key is not None and stat_key == self._config_stat_key:
            return True
        from telegram_assistant.config import load_config

        try:
            current = load_config(self.config_path)
        except Exception as exc:
            self.runtime._restart_required = True
            logger.error("watcher_config_unavailable", error_type=type(exc).__name__)
            return False
        if self._config_dump is None:
            self._config_dump = self.config.model_dump()
        if current.model_dump() != self._config_dump:
            self.runtime.invalidate(current)
            return False
        self._config_stat_key = stat_key
        return True

    def _remove_registered_handlers(self) -> list[Any]:
        """Detach event handlers from attached clients without bumping generation yet."""
        clients: list[Any] = []
        if self._client is not None:
            for callback, builder in self._handlers:
                self._client.remove_event_handler(callback, builder)
            self._handlers.clear()
            clients.append(self._client)
        for account_id, client in list(self._worker_clients.items()):
            handlers = self._worker_handlers.pop(account_id, [])
            if client is not None:
                for callback, builder in handlers:
                    client.remove_event_handler(callback, builder)
                clients.append(client)
        return clients

    async def stop(self) -> None:
        self._stopping = True
        drain_timed_out = False
        deadline = time.monotonic() + self._shutdown_drain_timeout_seconds
        try:
            # 1. Stop accepting new Telethon updates immediately while allowing
            #    any already-scheduled Telethon dispatch tasks to finish enqueueing.
            attached_clients = self._remove_registered_handlers()
            await asyncio.sleep(0)

            in_flight_tasks: set[asyncio.Task[Any]] = set()
            for client in attached_clients:
                tasks_attr = getattr(client, "_event_handler_tasks", None)
                if tasks_attr:
                    for task in list(tasks_attr):
                        if isinstance(task, asyncio.Task) and not task.done():
                            in_flight_tasks.add(task)
            if in_flight_tasks:
                remaining = max(0.0, deadline - time.monotonic())
                _done, pending_client_tasks = await asyncio.wait(
                    in_flight_tasks, timeout=remaining
                )
                if pending_client_tasks:
                    drain_timed_out = True

            # 2. Bump generations and clear client references so stale handlers
            #    cannot enqueue anything later.
            self._detach()
            for acc in list(self._worker_clients):
                self._detach_worker(acc)

            # 3. Drain all per-account queues and stop consumer tasks BEFORE
            #    disconnecting Telethon clients (bounded by shutdown_drain_timeout_seconds).
            remaining = max(0.0, deadline - time.monotonic())
            if not await self._drain_and_close_consumers(timeout=remaining):
                drain_timed_out = True
            self._drain_timed_out = drain_timed_out
            if drain_timed_out:
                self._shutdown_db_executor(wait=False, cancel_futures=True)

            # 4. Signal supervisor/worker loops and auxiliary tasks to stop.
            self._stop.set()
            if self._webhook_dispatcher is not None:
                await self._webhook_dispatcher.stop()
                self._webhook_dispatcher = None
            if self._prune_task is not None:
                self._prune_task.cancel()
                try:
                    await self._prune_task
                except asyncio.CancelledError:
                    pass
                self._prune_task = None
            for bg in list(self._bg_tasks):
                bg.cancel()
            if self._bg_tasks:
                await asyncio.gather(*self._bg_tasks, return_exceptions=True)
                self._bg_tasks.clear()
            if self._task is not None:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            for task in list(self._worker_tasks.values()):
                task.cancel()
            if self._worker_tasks:
                await asyncio.gather(*self._worker_tasks.values(), return_exceptions=True)
                self._worker_tasks.clear()

            # 5. Shut down the dedicated DB executor cleanly before disconnecting
            #    Telethon clients (finally keeps an idempotent fallback).
            self._shutdown_db_executor(
                wait=not drain_timed_out, cancel_futures=drain_timed_out
            )
        finally:
            self._stop.set()
            self._task = None
            self._detach()
            for acc in list(self._worker_clients):
                self._detach_worker(acc)
            if self._account_consumers:
                for task in list(self._account_consumers.values()):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    *list(self._account_consumers.values()), return_exceptions=True
                )
                self._account_consumers.clear()
                self._account_queues.clear()
            try:
                for manager in self._configured_managers:
                    manager.configure_watcher(None)
                results = await asyncio.gather(
                    *(manager.disconnect() for manager in self._configured_managers),
                    return_exceptions=True,
                )
                errors = [result for result in results if isinstance(result, BaseException)]
                if errors:
                    raise BaseExceptionGroup("Watcher connections failed to close", errors)
            finally:
                self._configured_managers.clear()
                self._shutdown_db_executor(
                    wait=not drain_timed_out, cancel_futures=drain_timed_out
                )
                if self.store is not None and not drain_timed_out:
                    self.store.close()
                self._stopping = False
                if self._lease is not None:
                    self._lease.release()
                    self._lease = None
                for lease in list(self._worker_leases.values()):
                    lease.release()
                self._worker_leases.clear()

    def _detach(self) -> None:
        self._generation += 1
        if self._client is not None:
            for callback, builder in self._handlers:
                self._client.remove_event_handler(callback, builder)
        self._handlers.clear()
        self._client = None
        self._account = None
        self._failover_target = None

    def _detach_worker(self, account_id: str) -> None:
        self._worker_generations[account_id] = self._worker_generations.get(account_id, 0) + 1
        client = self._worker_clients.pop(account_id, None)
        handlers = self._worker_handlers.pop(account_id, [])
        if client is not None:
            for callback, builder in handlers:
                client.remove_event_handler(callback, builder)

    def _record_rx(self, account_id: str) -> None:
        self._last_rx_monotonic[account_id] = time.monotonic()
        self._last_rx_iso[account_id] = _iso_now()

    def _get_self_user_id(self, account_id: str, client: Any) -> int | None:
        self_id = getattr(client, "_self_id", None)
        if isinstance(self_id, int):
            return self_id
        try:
            manager = self.runtime.get_manager(account_id)
            last_me = getattr(manager, "_last_me", None)
            if last_me is not None and isinstance(getattr(last_me, "id", None), int):
                return int(last_me.id)
        except Exception:
            pass
        return None

    async def _get_quarantine(self, account_id: str) -> dict[str, Any] | None:
        registry = getattr(self.runtime, "registry", None)
        if registry is None:
            return None
        get_q = getattr(registry, "get_quarantine", None)
        if callable(get_q):
            return await self._run_db(
                get_q, account_id, database_path=self.database_path
            )
        is_q = getattr(registry, "is_quarantined", None)
        if callable(is_q):
            quarantined = await self._run_db(
                is_q, account_id, database_path=self.database_path
            )
            if quarantined:
                return {
                    "account_id": account_id,
                    "reason": "quarantined",
                    "until_ts": None,
                }
        return None

    async def _handle_safety_incident(
        self,
        account_id: str,
        effective: Any,
        exc: BaseException,
        *,
        status_key: str,
        mode: str,
        write_status: bool | Callable[[], bool] = True,
    ) -> bool:
        """Detect fatal/safety errors; quarantine, alert, record health event, and return True."""
        quarantine_seconds = int(
            getattr(effective.telegram, "peer_flood_quarantine_seconds", 86400)
        )
        safety = classify_account_safety_error(
            exc, account_id=account_id, quarantine_seconds=quarantine_seconds
        )
        if safety is None:
            return False

        health_state, alert_type = _classify_health_state(exc, safety)
        self._health_states[account_id] = health_state
        logger.error(
            "watcher_safety_incident",
            account_id=account_id,
            health_state=health_state,
            code=safety.code,
            error_type=type(exc).__name__,
        )
        until_ts = (
            time.time() + float(safety.quarantine_seconds)
            if safety.quarantine_seconds is not None
            else None
        )
        registry = getattr(self.runtime, "registry", None)
        if registry is not None and hasattr(registry, "record_quarantine"):
            try:
                await self._run_db(
                    registry.record_quarantine,
                    account_id,
                    safety.code,
                    until_ts,
                    database_path=self.database_path,
                )
            except Exception as q_exc:
                logger.warning("watcher_quarantine_record_failed", error=str(q_exc))
        else:
            try:
                await self._run_db(
                    lambda: RateGateStore(
                        self.database_path, account_id="default"
                    ).record_quarantine(account_id, safety.code, until_ts)
                )
            except Exception as q_exc:
                logger.warning("watcher_quarantine_record_failed", error=str(q_exc))

        if self.store is not None:
            should_write_status = (
                write_status() if callable(write_status) else bool(write_status)
            )
            if should_write_status:
                try:
                    await self._run_db(
                        self.store.set_status,
                        status_key,
                        account_id,
                        "quarantined",
                        type(exc).__name__,
                        health_state=health_state,
                        last_rx_at=self._last_rx_iso.get(account_id),
                        mode=mode,
                    )
                except Exception as status_exc:
                    logger.warning(
                        "watcher_status_update_failed",
                        account_id=account_id,
                        status_key=status_key,
                        error_type=type(status_exc).__name__,
                    )
            try:
                _eid, _dup, persisted = await self._run_db(
                    self.store.append_event,
                    account_id,
                    self.config.watcher.role,
                    0,
                    0,
                    "account.health",
                    {
                        "health_state": health_state,
                        "code": safety.code,
                        "error_type": type(exc).__name__,
                        "quarantined": True,
                        "quarantine_until": until_ts,
                    },
                    policy_fingerprint=access_fingerprint(effective.telegram.access),
                    webhooks=list(getattr(self.config.watcher, "webhooks", None) or ()),
                )
                if persisted is not None:
                    self.event_bus.publish(persisted)
            except Exception as event_exc:
                logger.warning(
                    "watcher_health_event_record_failed",
                    account_id=account_id,
                    health_state=health_state,
                    error_type=type(event_exc).__name__,
                )

        await self._alert_emitter.emit(
            AlertEvent(
                type=alert_type,
                message=f"Watcher detected {health_state} state for account '{account_id}': {type(exc).__name__}",
                severity="error",
                context={
                    "account_id": account_id,
                    "health_state": health_state,
                    "code": safety.code,
                    "error_type": type(exc).__name__,
                },
            )
        )
        return True

    def _schedule_bg(self, coro: Awaitable[Any]) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _run_tier1_side_effects(
        self,
        account_id: str,
        client: Any,
        authorizer: Authorizer,
        side_effects: list[tuple[str, Any]],
        *,
        self_user_id: int | None = None,
    ) -> None:
        settings = self.config.watcher
        now = time.monotonic()
        effective_self_id = (
            self_user_id
            if self_user_id is not None
            else self._get_self_user_id(account_id, client)
        )
        for effect_kind, data in side_effects:
            if effect_kind == "dialog_filter":
                await self._run_db(
                    lambda d=data: _apply_dialog_filter_to_cache(
                        self._folder_cache(account_id),
                        d,
                        self_user_id=effective_self_id,
                    )
                )
                self._reset_authorizer_memberships(account_id)
            elif effect_kind == "dialog_filters_invalidate":
                await self._run_db(lambda: self._folder_cache(account_id).clear())
                self._reset_authorizer_memberships(account_id)
            elif effect_kind == "channel_gap":
                channel_id, pts = data
                chat_id = int(f"-100{abs(int(channel_id))}")
                cooldown_key = (account_id, "channel_gap", chat_id)
                if now - self._enrichment_cooldowns.get(cooldown_key, 0.0) < 30.0:
                    continue
                self._enrichment_cooldowns[cooldown_key] = now
                if await authorizer.allows(chat_id, AccessLevel.READ):
                    logger.info(
                        "watcher_channel_gap_detected",
                        account_id=account_id,
                        chat_id=chat_id,
                        pts=pts,
                    )
            elif effect_kind == "enrich_join_request" and getattr(
                settings, "enrich_join_requests", False
            ):
                chat_id, peer = data
                cooldown_key = (account_id, "enrich_join_request", chat_id)
                if now - self._enrichment_cooldowns.get(cooldown_key, 0.0) < 10.0:
                    continue
                self._enrichment_cooldowns[cooldown_key] = now

                async def _enrich_jr(cid: int = chat_id, p: Any = peer) -> None:
                    try:
                        from telethon.tl import types as tl_types
                        from telethon.tl.functions.messages import GetChatInviteImportersRequest

                        result = await client(
                            GetChatInviteImportersRequest(
                                peer=p,
                                requested=True,
                                offset_date=0,
                                offset_user=tl_types.InputUserEmpty(),
                                limit=10,
                            )
                        )
                        importers = list(getattr(result, "importers", None) or ())
                        count = int(getattr(result, "count", len(importers)) or len(importers))
                        user_ids = [
                            int(uid)
                            for imp in importers
                            if (uid := getattr(imp, "user_id", None)) is not None
                        ]
                        self._last_enrichments[(account_id, "join_request", cid)] = {
                            "count": count,
                            "importers_count": len(importers),
                            "importer_user_ids": user_ids,
                        }
                        logger.debug(
                            "watcher_enrich_join_request_completed",
                            account_id=account_id,
                            chat_id=cid,
                            count=count,
                            importers_count=len(importers),
                        )
                    except Exception as exc:
                        logger.debug(
                            "watcher_enrich_join_request_skipped",
                            chat_id=cid,
                            error_type=type(exc).__name__,
                        )

                self._schedule_bg(_enrich_jr())
            elif effect_kind == "enrich_invite_link" and getattr(
                settings, "enrich_invite_links", False
            ):
                chat_id, _msg_id = data
                if not _is_channel_chat_id(chat_id):
                    continue
                cooldown_key = (account_id, "enrich_invite_link", chat_id)
                if now - self._enrichment_cooldowns.get(cooldown_key, 0.0) < 10.0:
                    continue
                self._enrichment_cooldowns[cooldown_key] = now

                async def _enrich_inv(cid: int = chat_id) -> None:
                    try:
                        from telethon.tl.functions.channels import GetAdminLogRequest
                        from telethon.tl.types import ChannelAdminLogEventsFilter

                        result = await client(
                            GetAdminLogRequest(
                                channel=cid,
                                q="",
                                max_id=0,
                                min_id=0,
                                limit=5,
                                events_filter=ChannelAdminLogEventsFilter(join=True),
                            )
                        )
                        events = list(getattr(result, "events", None) or ())
                        event_ids = [
                            int(eid)
                            for ev in events
                            if (eid := getattr(ev, "id", None)) is not None
                        ]
                        self._last_enrichments[(account_id, "invite_link", cid)] = {
                            "events_count": len(events),
                            "event_ids": event_ids,
                        }
                        logger.debug(
                            "watcher_enrich_invite_link_completed",
                            account_id=account_id,
                            chat_id=cid,
                            events_count=len(events),
                        )
                    except Exception as exc:
                        logger.debug(
                            "watcher_enrich_invite_link_skipped",
                            chat_id=cid,
                            error_type=type(exc).__name__,
                        )

                self._schedule_bg(_enrich_inv())

    def _make_handlers(
        self,
        selected: str,
        client: Any,
        effective: Any,
        *,
        is_current: Callable[[], bool],
        status_key: str,
        mode: str,
    ) -> list[tuple[Any, Any]]:
        from telethon import TelegramClient, events

        authorizer = self._get_authorizer(selected, effective, client)
        fp = access_fingerprint(effective.telegram.access)
        webhooks = list(getattr(self.config.watcher, "webhooks", None) or ())
        webhooks_need_folders = any(getattr(wh, "folders", None) for wh in webhooks)
        allow_unresolved = _policy_allows_unresolved_deletes(effective.telegram.access)
        queue = self._ensure_account_consumer(selected)

        async def handle_raw(event: Any) -> None:
            if not self._check_config():
                return
            self.runtime._check_available()
            assert self.store is not None
            self_user_id = self._get_self_user_id(selected, client)
            extracted, side_effects = await self._run_db(
                _extract_raw_events,
                event,
                account_id=selected,
                store=self.store,
                self_user_id=self_user_id,
                allow_unresolved_delete=allow_unresolved,
            )
            if side_effects:
                await self._run_tier1_side_effects(
                    selected,
                    client,
                    authorizer,
                    side_effects,
                    self_user_id=self_user_id,
                )

            folder_by_name = (
                await self._run_db(
                    lambda: _folder_map_by_name(self._folder_cache(selected))
                )
                if extracted and webhooks_need_folders
                else None
            )
            for item in extracted:
                chat_id = item["chat_id"]
                if not item.get("skip_chat_auth", False):
                    if chat_id is None:
                        continue
                    if not await authorizer.allows(chat_id, AccessLevel.READ):
                        continue
                if not self._check_config():
                    return
                self.runtime._check_available()
                _eid, is_dup, persisted = await self._run_db(
                    self.store.append_event,
                    selected,
                    self.config.watcher.role,
                    chat_id,
                    int(item["message_id"]),
                    str(item["kind"]),
                    dict(item["payload"]),
                    policy_fingerprint=fp,
                    topic_id=item.get("topic_id"),
                    actor_id=item.get("actor_id"),
                    occurred_at=item.get("occurred_at"),
                    webhooks=webhooks,
                    folder_chat_ids_by_name=folder_by_name,
                )
                if not is_dup and persisted is not None:
                    self.event_bus.publish(persisted)

        async def handle_legacy(event: Any, legacy_kind: str) -> None:
            if not self._check_config():
                return
            self.runtime._check_available()
            chat_id = getattr(event, "chat_id", None)
            if chat_id is None:
                return
            if not await authorizer.allows(chat_id, AccessLevel.READ):
                return
            message = getattr(event, "message", None)
            if legacy_kind == "deleted":
                ids = list(getattr(event, "deleted_ids", None) or ())
                payload: dict[str, Any] = {}
                kind = "message.deleted"
                topic_id = None
                actor_id = None
                occurred_at = None
            else:
                if message is None:
                    return
                ids = [int(message.id)]
                date = getattr(message, "edit_date", None) or getattr(message, "date", None)
                occurred_at = date.isoformat() if isinstance(date, datetime) else None
                raw_text = getattr(message, "message", None)
                is_777000 = chat_id == TELEGRAM_SERVICE_CHAT_ID
                is_spambot = chat_id == SPAMBOT_USER_ID
                is_service_peer = chat_id in SERVICE_NOTICE_CHAT_IDS
                topic_id = _extract_topic_id(message)
                actor_id = _extract_peer_chat_id(getattr(message, "from_id", None))
                payload = {
                    "text": None if is_service_peer else raw_text,
                    "date": occurred_at,
                    "outgoing": bool(getattr(message, "out", False)),
                    "has_media": getattr(message, "media", None) is not None,
                    "media": _extract_media_metadata(
                        getattr(message, "media", None),
                        grouped_id=getattr(message, "grouped_id", None),
                    ),
                    "topic_id": topic_id,
                    "sender_id": actor_id,
                }
                if is_777000:
                    payload["service_notice"] = True
                    payload["notice_kind"] = _classify_service_notice(raw_text)
                elif is_spambot:
                    payload["service_notice"] = True
                    payload["spambot_notice"] = True
                kind = "message.edited" if legacy_kind == "edited" else "message.new"
            if not self._check_config():
                return
            self.runtime._check_available()
            assert self.store is not None
            folder_by_name = (
                await self._run_db(
                    lambda: _folder_map_by_name(self._folder_cache(selected))
                )
                if ids and webhooks_need_folders
                else None
            )
            for message_id in ids:
                if kind == "message.new" and not _is_channel_chat_id(chat_id):
                    await self._run_db(
                        self.store.index_message, selected, message_id, chat_id, topic_id
                    )
                _eid, is_dup, persisted = await self._run_db(
                    self.store.append_event,
                    selected,
                    self.config.watcher.role,
                    chat_id,
                    message_id,
                    kind,
                    payload,
                    policy_fingerprint=fp,
                    topic_id=topic_id,
                    actor_id=actor_id,
                    occurred_at=occurred_at,
                    webhooks=webhooks,
                    folder_chat_ids_by_name=folder_by_name,
                )
                if not is_dup and persisted is not None:
                    self.event_bus.publish(persisted)

        async def run_guarded(
            fn: Callable[[Any], Awaitable[None]], event: Any
        ) -> None:
            try:
                await fn(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "watcher_recording_failed",
                    account_id=selected,
                    error_type=type(exc).__name__,
                )
                should_write_status: Callable[[], bool] = (
                    is_current if mode == "failover" else (lambda: True)
                )
                handled = await self._handle_safety_incident(
                    selected,
                    effective,
                    exc,
                    status_key=status_key,
                    mode=mode,
                    write_status=should_write_status,
                )
                if not handled and should_write_status() and self.store is not None:
                    try:
                        await self._run_db(
                            self.store.set_status,
                            status_key,
                            selected,
                            "recording_error",
                            type(exc).__name__,
                            health_state=self._health_states.get(selected, "healthy"),
                            last_rx_at=self._last_rx_iso.get(selected),
                            mode=mode,
                        )
                    except Exception as status_exc:
                        logger.warning(
                            "watcher_status_update_failed",
                            account_id=selected,
                            status_key=status_key,
                            error_type=type(status_exc).__name__,
                        )

        def wrap(fn: Callable[[Any], Awaitable[None]]) -> Callable[[Any], Awaitable[None]]:
            async def callback(event: Any) -> None:
                if not self._check_config():
                    return
                self.runtime._check_available()
                if not is_current():
                    return
                self._record_rx(selected)
                queue.put_nowait(functools.partial(run_guarded, fn, event))

            return callback

        # On a real Telethon TelegramClient, attach ONLY events.Raw() (0 extra RPC, no duplicate dispatch).
        if isinstance(client, TelegramClient):
            return [(wrap(handle_raw), events.Raw())]

        # On non-TelegramClient mocks (including tests driving handlers[0..2] directly),
        # expose events.Raw() as handler[0] (handling both raw TL updates and legacy SimpleNamespaces)
        # plus MessageEdited/MessageDeleted handlers to stay 100% compatible with existing tests.
        return [
            (wrap(handle_raw), events.Raw()),
            (wrap(lambda e: handle_legacy(e, "edited")), events.MessageEdited()),
            (wrap(lambda e: handle_legacy(e, "deleted")), events.MessageDeleted()),
        ]

    async def _attach(self, selected: str, client: Any, *, recover: bool = True) -> None:
        self._detach()
        self._client, self._account = client, selected
        self._failover_target = selected
        generation = self._generation
        _, effective = self.runtime.registry.resolve(selected)
        self._record_rx(selected)
        self._last_probe_monotonic[selected] = time.monotonic()
        self._next_probe_delay[selected] = self._jittered_probe_delay()
        self._health_states.setdefault(selected, "healthy")

        handlers = self._make_handlers(
            selected,
            client,
            effective,
            is_current=lambda: generation == self._generation,
            status_key=self.config.watcher.role,
            mode="failover",
        )
        for callback, builder in handlers:
            client.add_event_handler(callback, builder)
            self._handlers.append((callback, builder))
        if recover:
            await client.catch_up()

    async def _attach_worker(self, selected: str, client: Any, *, recover: bool = True) -> None:
        self._detach_worker(selected)
        self._worker_clients[selected] = client
        generation = self._worker_generations.get(selected, 0)
        _, effective = self.runtime.registry.resolve(selected)
        self._record_rx(selected)
        self._last_probe_monotonic[selected] = time.monotonic()
        self._next_probe_delay[selected] = self._jittered_probe_delay()
        self._health_states.setdefault(selected, "healthy")

        status_key = f"{self.config.watcher.role}:{selected}"
        handlers = self._make_handlers(
            selected,
            client,
            effective,
            is_current=lambda: generation == self._worker_generations.get(selected, 0),
            status_key=status_key,
            mode="multi_active",
        )
        registered = []
        for callback, builder in handlers:
            client.add_event_handler(callback, builder)
            registered.append((callback, builder))
        self._worker_handlers[selected] = registered
        if recover:
            await client.catch_up()

    async def _check_liveness(
        self, selected: str, manager: Any, client: Any
    ) -> bool:
        """Zero-spam liveness check: local socket state + silence-triggered active probe."""
        is_connected_fn = getattr(client, "is_connected", None)
        if callable(is_connected_fn):
            if not is_connected_fn():
                return False
            recv_handle = getattr(client, "_recv_loop_handle", None)
            if recv_handle is not None and callable(getattr(recv_handle, "done", None)):
                if recv_handle.done():
                    return False
            now = time.monotonic()
            last_activity = max(
                self._last_rx_monotonic.get(selected, now),
                self._last_probe_monotonic.get(selected, now),
            )
            delay = self._next_probe_delay.get(selected, self._jittered_probe_delay())
            if (now - last_activity) < delay:
                return True
            # Silence exceeded silence_probe_seconds -> perform single active GetState probe.
            from telegram_assistant.telegram_client.accounts import probe_role_manager

            ok = await probe_role_manager(manager)
            self._last_probe_monotonic[selected] = time.monotonic()
            self._next_probe_delay[selected] = self._jittered_probe_delay()
            return ok

        # Legacy minimal test doubles without is_connected(): keep existing probe check.
        if hasattr(manager, "session_path"):
            from telegram_assistant.telegram_client.accounts import probe_role_manager

            return await probe_role_manager(manager)
        is_auth = getattr(client, "is_user_authorized", None)
        if callable(is_auth):
            return bool(await is_auth())
        return True

    async def _set_status_final(self, *args: Any, **kwargs: Any) -> None:
        if self.store is None:
            return
        task = asyncio.ensure_future(
            self._run_db(self.store.set_status, *args, **kwargs)
        )
        if self._drain_timed_out:
            bound = min(1.0, max(0.05, self._shutdown_drain_timeout_seconds))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=bound)
            except TimeoutError:
                logger.warning("watcher_final_status_timeout")
            except asyncio.CancelledError:
                with suppress(TimeoutError):
                    await asyncio.wait_for(task, timeout=bound)
                raise
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _run(self) -> None:
        settings = self.config.watcher
        assert self.store is not None
        try:
            while not self._stop.is_set() and not self._stopping:
                if not self._check_config():
                    return
                selected_for_err = self._account
                try:
                    self.runtime._check_available()
                    selected = self._account
                    client = self._client
                    if selected is not None:
                        if self._health_states.get(selected) in {"frozen", "banned", "revoked"}:
                            self._detach()
                            selected = None
                        else:
                            manager = self.runtime.get_manager(selected)
                            if client is None or not await self._check_liveness(
                                selected, manager, client
                            ):
                                self._detach()
                                selected = None
                            else:
                                client = await manager.get_client(quiet=True)
                    if selected is None:
                        self._failover_electing = True
                        try:
                            selected = await self.runtime.resolve_role(settings.role, write=False)
                            selected_for_err = selected
                            self._failover_target = selected
                            client = await self.runtime.get_manager(selected).get_client(quiet=True)
                        finally:
                            self._failover_electing = False
                    if self._stopping or self._stop.is_set():
                        break
                    if client is not self._client or selected != self._account:
                        await asyncio.wait_for(self._attach(selected, client), timeout=15)
                    await self._run_db(
                        self.store.set_status,
                        settings.role,
                        selected,
                        "running",
                        health_state=self._health_states.get(selected, "healthy"),
                        last_rx_at=self._last_rx_iso.get(selected),
                        mode="failover",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    handled = False
                    if selected_for_err is not None:
                        try:
                            _, effective = self.runtime.registry.resolve(selected_for_err)
                            handled = await self._handle_safety_incident(
                                selected_for_err,
                                effective,
                                exc,
                                status_key=settings.role,
                                mode="failover",
                            )
                        except Exception:
                            handled = False
                    self._detach()
                    logger.warning("watcher_unavailable", error_type=type(exc).__name__)
                    if not handled:
                        try:
                            await self._run_db(
                                self.store.set_status,
                                settings.role,
                                None,
                                "unavailable",
                                type(exc).__name__,
                                mode="failover",
                            )
                        except Exception as status_exc:
                            logger.warning(
                                "watcher_status_update_failed",
                                account_id=selected_for_err,
                                status_key=settings.role,
                                error_type=type(status_exc).__name__,
                            )
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=settings.poll_interval_seconds
                    )
                except TimeoutError:
                    pass
        finally:
            self._detach()
            await self._set_status_final(settings.role, None, "stopped", mode="failover")

    async def _run_multi_worker(self, account_id: str) -> None:
        settings = self.config.watcher
        status_key = f"{settings.role}:{account_id}"
        assert self.store is not None
        exited_on_quarantine = False
        try:
            while not self._stop.is_set() and not self._stopping:
                if not self._check_config():
                    return
                if self._health_states.get(account_id) in {"frozen", "banned", "revoked"}:
                    exited_on_quarantine = True
                    return
                try:
                    self.runtime._check_available()
                    quarantine = await self._get_quarantine(account_id)
                    if quarantine is not None:
                        until_ts = quarantine.get("until_ts")
                        self._detach_worker(account_id)
                        health_state = self._health_states.get(account_id, "degraded")
                        if health_state not in {"frozen", "banned", "revoked"}:
                            health_state = "degraded"
                            self._health_states[account_id] = health_state
                        await self._run_db(
                            self.store.set_status,
                            status_key,
                            account_id,
                            "quarantined",
                            health_state=health_state,
                            last_rx_at=self._last_rx_iso.get(account_id),
                            mode="multi_active",
                        )
                        if health_state in {"frozen", "banned", "revoked"} or until_ts is None:
                            exited_on_quarantine = True
                            return
                        sleep_for = min(
                            max(float(until_ts) - time.time(), 0.01),
                            max(float(settings.poll_interval_seconds), 60.0),
                        )
                        try:
                            await asyncio.wait_for(self._stop.wait(), timeout=sleep_for)
                        except TimeoutError:
                            pass
                        continue
                    manager = self.runtime.get_manager(account_id)
                    client = self._worker_clients.get(account_id)
                    if client is not None:
                        if not await self._check_liveness(account_id, manager, client):
                            self._detach_worker(account_id)
                            client = None
                    if self._stopping or self._stop.is_set():
                        break
                    if self._health_states.get(account_id) in {"frozen", "banned", "revoked"}:
                        self._detach_worker(account_id)
                        exited_on_quarantine = True
                        return
                    if client is None:
                        client = await manager.get_client(quiet=True)
                        if self._stopping or self._stop.is_set():
                            break
                        if self._health_states.get(account_id) in {"frozen", "banned", "revoked"}:
                            exited_on_quarantine = True
                            return
                        await asyncio.wait_for(
                            self._attach_worker(account_id, client), timeout=15
                        )
                    if self._stopping or self._stop.is_set():
                        break
                    if self._health_states.get(account_id) in {"frozen", "banned", "revoked"}:
                        self._detach_worker(account_id)
                        exited_on_quarantine = True
                        return
                    if self._health_states.get(account_id) == "degraded":
                        self._health_states[account_id] = "healthy"
                    await self._run_db(
                        self.store.set_status,
                        status_key,
                        account_id,
                        "running",
                        health_state=self._health_states.get(account_id, "healthy"),
                        last_rx_at=self._last_rx_iso.get(account_id),
                        mode="multi_active",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    handled = False
                    try:
                        _, effective = self.runtime.registry.resolve(account_id)
                        handled = await self._handle_safety_incident(
                            account_id,
                            effective,
                            exc,
                            status_key=status_key,
                            mode="multi_active",
                        )
                    except Exception:
                        handled = False
                    self._detach_worker(account_id)
                    if handled:
                        health_state = self._health_states.get(account_id, "degraded")
                        if health_state in {"frozen", "banned", "revoked"}:
                            exited_on_quarantine = True
                            return
                        quarantine = await self._get_quarantine(account_id)
                        if quarantine is None or quarantine.get("until_ts") is None:
                            exited_on_quarantine = True
                            return
                        continue
                    logger.warning(
                        "watcher_worker_unavailable",
                        account_id=account_id,
                        error_type=type(exc).__name__,
                    )
                    try:
                        await self._run_db(
                            self.store.set_status,
                            status_key,
                            account_id,
                            "unavailable",
                            type(exc).__name__,
                            health_state=self._health_states.get(account_id, "healthy"),
                            last_rx_at=self._last_rx_iso.get(account_id),
                            mode="multi_active",
                        )
                    except Exception as status_exc:
                        logger.warning(
                            "watcher_status_update_failed",
                            account_id=account_id,
                            status_key=status_key,
                            error_type=type(status_exc).__name__,
                        )
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=settings.poll_interval_seconds
                    )
                except TimeoutError:
                    pass
        finally:
            self._detach_worker(account_id)
            if (
                not exited_on_quarantine
                and self._health_states.get(account_id) not in {"frozen", "banned", "revoked"}
            ):
                await self._set_status_final(
                    status_key,
                    account_id,
                    "stopped",
                    health_state=self._health_states.get(account_id, "healthy"),
                    last_rx_at=self._last_rx_iso.get(account_id),
                    mode="multi_active",
                )


def access_fingerprint(access: Any) -> str:
    policy = access.model_dump(mode="json") if access is not None else None
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def _get_store_folder_cache(store: WatcherStore, account_id: str) -> FolderMembershipCache:
    getter = getattr(store, "folder_cache", None)
    if callable(getter):
        return getter(account_id)
    return FolderMembershipCache(store.path, account_id=account_id)


def _resolve_folder_chat_ids(
    store: WatcherStore, config: Any, folder: str, *, account_id: str | None = None
) -> set[int]:
    from telegram_assistant.telegram_client.accounts import has_account_registry

    if account_id:
        account_ids = [account_id]
    elif has_account_registry(config):
        account_ids = [k for k, v in config.accounts.items() if getattr(v, "enabled", True)]
    else:
        account_ids = ["default"]

    matched: set[int] = set()
    for acc_id in account_ids:
        cache = _get_store_folder_cache(store, acc_id)
        by_name = _folder_map_by_name(cache)
        if folder in by_name:
            matched.update(by_name[folder])
        elif folder.isdigit():
            loaded = cache.load()
            if loaded is not None:
                entry = loaded[0].get(int(folder))
                if entry is not None:
                    matched.update(_canonical_chat_id(c) for c in entry[1])
    return matched


def _access_requires_folder_cache(access: Any) -> bool:
    for rule in getattr(access, "rules", ()) or ():
        if getattr(rule, "folder", None) is not None or getattr(rule, "folder_id", None) is not None:
            return True
    return False


def _allowed_events_page(
    store: WatcherStore, config: Any, **kwargs: Any
) -> tuple[dict[str, Any], int]:
    from telegram_assistant.telegram_client.accounts import has_account_registry

    folder = kwargs.pop("folder", None)
    if folder is not None:
        kwargs["chat_ids_filter"] = _resolve_folder_chat_ids(
            store, config, folder, account_id=kwargs.get("account_id")
        )
    profiles = config.accounts if has_account_registry(config) else {"default": config.telegram}
    result = store.events(**kwargs)
    raw_count = len(result["events"])
    visible = []
    for event in result["events"]:
        profile = profiles.get(event["account_id"])
        if profile is None or not getattr(profile, "enabled", True):
            continue
        fingerprint = event.pop("policy_fingerprint", None)
        if fingerprint != access_fingerprint(profile.access):
            continue
        visible.append(event)
    result["events"] = visible
    return result, raw_count


def allowed_events(store: WatcherStore, config: Any, **kwargs: Any) -> dict[str, Any]:
    result, _ = _allowed_events_page(store, config, **kwargs)
    return result


class WatcherAccessUnavailable(RuntimeError):
    pass


def _resolve_profile(config: Any, runtime: Any | None, account_id: str) -> Any:
    if runtime is not None and getattr(runtime, "registry", None) is not None:
        _, effective = runtime.registry.resolve(account_id)
        return effective
    from telegram_assistant.telegram_client.accounts import resolve_account

    _, effective = resolve_account(config, account_id)
    return effective


async def ensure_account_read_authorizer(
    *,
    store: WatcherStore,
    config: Any,
    runtime: Any | None,
    account_id: str,
    local_only: bool = False,
    local_authorizers: dict[str, Authorizer] | None = None,
    verified_accounts: set[str] | None = None,
    cached_authorizers: dict[tuple[Any, ...], Authorizer] | None = None,
) -> Authorizer | None:
    effective = _resolve_profile(config, runtime, account_id)
    access = effective.telegram.access
    if access is None:
        return None
    if local_authorizers is not None and account_id in local_authorizers:
        return local_authorizers[account_id]

    fp = access_fingerprint(access)
    authorizer: Authorizer | None = None

    if local_only or runtime is None:
        folder_cache = await asyncio.to_thread(_get_store_folder_cache, store, account_id)
        if _access_requires_folder_cache(access) and await asyncio.to_thread(folder_cache.load) is None:
            raise WatcherAccessUnavailable(
                f"Restricted folder access policy for account '{account_id}' cannot be verified "
                "offline: folder membership cache is empty."
            )
        authorizer = Authorizer(
            access,
            resolver=_LocalNumericEntityResolver(),
            folder_backend=_CachedOnlyFolderBackend(account_id),
            cache=folder_cache,
        )
    else:
        if verified_accounts is None or account_id not in verified_accounts:
            manager = runtime.get_manager(account_id)
            cached_state_fn = getattr(manager, "cached_state", None)
            if callable(cached_state_fn):
                # Passive TTL-cached auth check on real TelethonSessionManager (0 RPCs).
                if getattr(manager, "is_connected", False):
                    state = await asyncio.wait_for(
                        cached_state_fn(ttl_seconds=60.0, active_probe=False),
                        timeout=10,
                    )
                    if not state.authorized:
                        raise WatcherAccessUnavailable(
                            "Current journal access cannot be verified"
                        )
                    client = getattr(manager, "_client", None)
                else:
                    # Disconnected account: verify strictly offline via FolderMembershipCache.
                    client = None
            else:
                # Test doubles without cached_state (e.g. test_watcher.py)
                client = await asyncio.wait_for(manager.get_client(quiet=True), timeout=10)
                if not await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                    raise WatcherAccessUnavailable(
                        "Current journal access cannot be verified"
                    )
            if verified_accounts is not None:
                verified_accounts.add(account_id)
            client_id = id(client) if client is not None else None
            is_online = client is not None
            auth_key = (account_id, fp, Authorizer, client_id, is_online)
            if cached_authorizers is not None and auth_key in cached_authorizers:
                authorizer = cached_authorizers[auth_key]
            else:
                folder_cache = await asyncio.to_thread(_get_store_folder_cache, store, account_id)
                if client is not None:
                    authorizer = Authorizer(
                        access,
                        resolver=_HybridEntityResolver(TelethonEntityResolver(client)),
                        folder_backend=TelethonFolderBackend(client),
                        cache=folder_cache,
                    )
                else:
                    if (
                        _access_requires_folder_cache(access)
                        and await asyncio.to_thread(folder_cache.load) is None
                    ):
                        raise WatcherAccessUnavailable(
                            f"Restricted folder access policy for account '{account_id}' cannot be "
                            "verified offline: folder membership cache is empty."
                        )
                    authorizer = Authorizer(
                        access,
                        resolver=_LocalNumericEntityResolver(),
                        folder_backend=_CachedOnlyFolderBackend(account_id),
                        cache=folder_cache,
                    )
                if cached_authorizers is not None:
                    for old_key in [
                        k
                        for k in cached_authorizers
                        if len(k) >= 2 and k[0] == account_id and k[1] == fp
                    ]:
                        cached_authorizers.pop(old_key, None)
                    cached_authorizers[auth_key] = authorizer

    if local_authorizers is not None and authorizer is not None:
        local_authorizers[account_id] = authorizer
    return authorizer


async def read_authorized_events(
    store: WatcherStore,
    config: Any,
    runtime: Any | None,
    *,
    local_only: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    from telegram_assistant.telegram_client.accounts import (
        AccountSelectionError,
        has_account_registry,
    )

    if runtime is not None:
        runtime._check_available()

    # Reuse per-account cached Authorizers on the runtime when available (0 GetDialogFilters spam).
    cached_authorizers: dict[tuple[Any, ...], Authorizer] | None = None
    if runtime is not None and not local_only:
        cached_authorizers = getattr(runtime, "_watcher_read_authorizers", None)
        if cached_authorizers is None:
            cached_authorizers = {}
            try:
                runtime._watcher_read_authorizers = cached_authorizers
            except Exception:
                cached_authorizers = None

    local_authorizers: dict[str, Authorizer] = {}
    verified_accounts: set[str] = set()

    # Upfront fail-closed access preflight so empty journals/filtered windows cannot fail open.
    if kwargs.get("account_id"):
        preflight_accounts = [str(kwargs["account_id"])]
    elif has_account_registry(config):
        preflight_accounts = [
            k for k, v in config.accounts.items() if getattr(v, "enabled", True)
        ]
    else:
        preflight_accounts = ["default"]

    for acc_id in preflight_accounts:
        try:
            await ensure_account_read_authorizer(
                store=store,
                config=config,
                runtime=runtime,
                account_id=acc_id,
                local_only=local_only,
                local_authorizers=local_authorizers,
                verified_accounts=verified_accounts,
                cached_authorizers=cached_authorizers,
            )
        except (WatcherAccessUnavailable, AccountSelectionError):
            raise
        except Exception as exc:
            raise WatcherAccessUnavailable(
                "Current journal access cannot be verified"
            ) from exc

    limit = int(kwargs.get("limit", 100))
    page_kwargs = dict(kwargs)
    visible: list[dict[str, Any]] = []
    first_result: dict[str, Any] | None = None
    last_page_next_cursor: int = 0
    max_pages = 20
    has_more = False

    for _page in range(max_pages):
        page_result, raw_count = await asyncio.to_thread(
            _allowed_events_page, store, config, **page_kwargs
        )
        if first_result is None:
            first_result = page_result
        last_page_next_cursor = int(page_result["next_cursor"])

        for idx, event in enumerate(page_result["events"]):
            account_id = event["account_id"]
            effective = _resolve_profile(config, runtime, account_id)
            access = effective.telegram.access
            is_allowed = True
            if access is not None:
                chat_id = event.get("chat_id")
                if chat_id is None:
                    is_allowed = _policy_allows_unresolved_deletes(access)
                elif event.get("kind") in {"account.health", "folder.updated"} and chat_id == 0:
                    is_allowed = True
                else:
                    try:
                        authorizer = await ensure_account_read_authorizer(
                            store=store,
                            config=config,
                            runtime=runtime,
                            account_id=account_id,
                            local_only=local_only,
                            local_authorizers=local_authorizers,
                            verified_accounts=verified_accounts,
                            cached_authorizers=cached_authorizers,
                        )
                        assert authorizer is not None
                        is_allowed = await asyncio.wait_for(
                            authorizer.allows(chat_id, AccessLevel.READ), timeout=10
                        )
                    except (WatcherAccessUnavailable, AccountSelectionError):
                        raise
                    except Exception as exc:
                        raise WatcherAccessUnavailable(
                            "Current journal access cannot be verified"
                        ) from exc
            if not is_allowed:
                continue
            visible.append(event)
            if len(visible) >= limit:
                last_page_next_cursor = int(event["id"])
                has_more = idx + 1 < len(page_result["events"]) or raw_count >= limit
                break

        if len(visible) >= limit:
            break
        if raw_count < limit:
            has_more = False
            break
        prev_after = page_kwargs.get("after")
        if prev_after is not None and last_page_next_cursor <= int(prev_after):
            has_more = False
            break
        has_more = True
        page_kwargs["after"] = last_page_next_cursor

    if runtime is not None:
        runtime._check_available()
    assert first_result is not None
    first_result["events"] = visible
    first_result["next_cursor"] = last_page_next_cursor
    first_result["has_more"] = has_more
    return first_result


_WEBHOOK_JOIN_INTERNAL_KEYS = frozenset(
    {
        "_event_row_id",
        "_event_account_id",
        "_event_chat_id",
        "_event_kind",
        "_event_policy_fingerprint",
    }
)


def _strip_webhook_join_meta(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _WEBHOOK_JOIN_INTERNAL_KEYS}


async def _authorize_webhook_delivery_row(
    row: dict[str, Any],
    *,
    store: WatcherStore,
    config: Any,
    runtime: Any | None,
    profiles: dict[str, Any],
    local_only: bool,
    local_authorizers: dict[str, Authorizer],
    verified_accounts: set[str],
    cached_authorizers: dict[tuple[Any, ...], Authorizer] | None,
) -> bool:
    from telegram_assistant.telegram_client.accounts import AccountSelectionError

    event_exists = row.get("_event_row_id") is not None
    account_id = row.get("_event_account_id")
    chat_id = row.get("_event_chat_id")
    kind = row.get("_event_kind")
    fp = row.get("_event_policy_fingerprint")

    if not event_exists:
        try:
            parsed_payload = json.loads(str(row.get("payload_json") or "{}"))
        except Exception:
            return False
        if not isinstance(parsed_payload, dict):
            return False
        account_id = parsed_payload.get("account_id")
        chat_id = parsed_payload.get("chat_id")
        kind = parsed_payload.get("kind")

    if not isinstance(account_id, str) or not account_id:
        return False
    profile = profiles.get(account_id)
    if profile is None or not getattr(profile, "enabled", True):
        return False

    access = profile.access
    expected_fp = access_fingerprint(access)
    if access is None:
        if event_exists and fp is not None and fp != expected_fp:
            return False
        return True

    # Under an active access policy, require the backing event row and an exact
    # policy_fingerprint match before checking live Authorizer permissions.
    if not event_exists or fp != expected_fp:
        return False
    if chat_id is None:
        return _policy_allows_unresolved_deletes(access)
    if kind in {"account.health", "folder.updated"} and int(chat_id) == 0:
        return True
    try:
        authorizer = await ensure_account_read_authorizer(
            store=store,
            config=config,
            runtime=runtime,
            account_id=account_id,
            local_only=local_only,
            local_authorizers=local_authorizers,
            verified_accounts=verified_accounts,
            cached_authorizers=cached_authorizers,
        )
        if authorizer is None:
            return True
        return await asyncio.wait_for(
            authorizer.allows(int(chat_id), AccessLevel.READ), timeout=10
        )
    except (WatcherAccessUnavailable, AccountSelectionError):
        raise
    except AccessDenied:
        return False
    except Exception as exc:
        raise WatcherAccessUnavailable(
            "Current journal access cannot be verified"
        ) from exc


async def read_authorized_webhook_deliveries(
    store: WatcherStore,
    config: Any,
    runtime: Any | None,
    *,
    status: str | None = None,
    webhook_id: str | None = None,
    limit: int = 100,
    local_only: bool = False,
) -> list[dict[str, Any]]:
    from telegram_assistant.telegram_client.accounts import (
        AccountSelectionError,
        has_account_registry,
    )

    if not 1 <= limit <= 1000:
        raise ValueError("limit must be 1-1000")
    if runtime is not None:
        runtime._check_available()

    cached_authorizers: dict[tuple[Any, ...], Authorizer] | None = None
    if runtime is not None and not local_only:
        cached_authorizers = getattr(runtime, "_watcher_read_authorizers", None)
        if cached_authorizers is None:
            cached_authorizers = {}
            try:
                runtime._watcher_read_authorizers = cached_authorizers
            except Exception:
                cached_authorizers = None

    local_authorizers: dict[str, Authorizer] = {}
    verified_accounts: set[str] = set()
    profiles = config.accounts if has_account_registry(config) else {"default": config.telegram}
    preflight_accounts = [
        k for k, v in profiles.items() if getattr(v, "enabled", True)
    ]

    for acc_id in preflight_accounts:
        try:
            await ensure_account_read_authorizer(
                store=store,
                config=config,
                runtime=runtime,
                account_id=acc_id,
                local_only=local_only,
                local_authorizers=local_authorizers,
                verified_accounts=verified_accounts,
                cached_authorizers=cached_authorizers,
            )
        except (WatcherAccessUnavailable, AccountSelectionError):
            raise
        except Exception as exc:
            raise WatcherAccessUnavailable(
                "Current journal access cannot be verified"
            ) from exc

    visible: list[dict[str, Any]] = []
    before_id: int | None = None
    page_size = min(max(limit, 100), 1000)

    while len(visible) < limit:
        rows = await asyncio.to_thread(
            store.list_webhook_deliveries_with_events,
            status=status,
            webhook_id=webhook_id,
            before_id=before_id,
            limit=page_size,
        )
        if not rows:
            break
        for row in rows:
            allowed = await _authorize_webhook_delivery_row(
                row,
                store=store,
                config=config,
                runtime=runtime,
                profiles=profiles,
                local_only=local_only,
                local_authorizers=local_authorizers,
                verified_accounts=verified_accounts,
                cached_authorizers=cached_authorizers,
            )
            if not allowed:
                continue
            visible.append(_strip_webhook_join_meta(row))
            if len(visible) >= limit:
                break
        if len(rows) < page_size:
            break
        next_before = int(rows[-1]["id"])
        if before_id is not None and next_before >= before_id:
            break
        before_id = next_before

    if runtime is not None:
        runtime._check_available()
    return visible


async def replay_authorized_webhook_delivery(
    store: WatcherStore,
    config: Any,
    runtime: Any | None,
    delivery_id: int,
    *,
    local_only: bool = False,
) -> dict[str, Any] | None:
    from telegram_assistant.telegram_client.accounts import has_account_registry

    if runtime is not None:
        runtime._check_available()

    row = await asyncio.to_thread(store.get_webhook_delivery_with_event, delivery_id)
    if row is None:
        return None

    cached_authorizers: dict[tuple[Any, ...], Authorizer] | None = None
    if runtime is not None and not local_only:
        cached_authorizers = getattr(runtime, "_watcher_read_authorizers", None)
        if cached_authorizers is None:
            cached_authorizers = {}
            try:
                runtime._watcher_read_authorizers = cached_authorizers
            except Exception:
                cached_authorizers = None

    profiles = config.accounts if has_account_registry(config) else {"default": config.telegram}
    allowed = await _authorize_webhook_delivery_row(
        row,
        store=store,
        config=config,
        runtime=runtime,
        profiles=profiles,
        local_only=local_only,
        local_authorizers={},
        verified_accounts=set(),
        cached_authorizers=cached_authorizers,
    )
    if not allowed:
        raise AccessDenied(
            chat_ref=row.get("_event_chat_id") or f"webhook_delivery:{delivery_id}",
            required_level=AccessLevel.READ,
            granted_caps=(),
            matched_rule=None,
        )
    return await asyncio.to_thread(store.replay_webhook_delivery, delivery_id)

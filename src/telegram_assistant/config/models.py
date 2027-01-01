"""Pydantic models describing the on-disk config (`data/config.yml`)."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

_logger = logging.getLogger(__name__)

TopicsLayout = Literal["list", "tabs"]

#: How a run of consecutive media blocks in a rich-markdown article is grouped
#: (mirrors ``messages.rich_markdown.MEDIA_GROUP_MODES``; declared here so the
#: config layer does not import the domain).
RichMarkdownGrouping = Literal["collage", "slideshow", "none"]
AccessPermission = Literal["read", "write", "delete", "write_ask"]


class DefaultChatFolderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder_name: str = Field(..., min_length=1)
    folder_id: int | None = None


class DefaultMemberPermissions(BaseModel):
    """Default rights granted to ordinary members of a newly created group.

    These map to *allowed* actions: ``True`` means the action is permitted for
    everyone (the corresponding flag is cleared in the chat's default banned
    rights). Other default rights are left untouched.
    """

    model_config = ConfigDict(extra="forbid")

    create_topics: bool = True
    pin_messages: bool = True


class TelegramDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enable_topics: bool = True
    create_invite_link: bool = True
    topics_layout: TopicsLayout = "list"
    default_member_permissions: DefaultMemberPermissions = Field(
        default_factory=DefaultMemberPermissions
    )
    rich_markdown_spaced_paragraphs: bool = Field(
        default=True,
        description=(
            "Default for a rich-markdown send's paragraph spacing. Telegram "
            "renders neighbouring paragraphs tight against each other, so a "
            "spacer paragraph is inserted between them (and before headings) "
            "unless this is ``false`` or the send opts out per call."
        ),
    )
    rich_markdown_line_breaks: bool = Field(
        default=True,
        description=(
            "Default for a rich-markdown send's line splitting. Telegram folds "
            "a single newline inside a paragraph into a space, so each line the "
            "author wrote becomes its own (tightly rendered) paragraph unless "
            "this is ``false`` or the send opts out per call."
        ),
    )
    rich_markdown_grouping: RichMarkdownGrouping = Field(
        default="collage",
        description=(
            "Default grouping for a run of two or more consecutive media "
            "blocks in a rich-markdown send: ``collage`` and ``slideshow`` "
            "wrap the run in the matching container tag, ``none`` leaves the "
            "media as separate blocks. A per-group override still wins."
        ),
    )


class AccessRule(BaseModel):
    """A single read/write/delete/write_ask grant for the technical account.

    Exactly one *target kind* must be set per rule:

    * ``chat`` / ``chats`` — one or many entity references (numeric id,
      ``@username``, link, phone, or exact title) resolved via the shared entity
      resolver. ``chat`` (singular) and ``chats`` (list) are the same kind and
      may be combined — their refs union together;
    * ``folder`` — a Telegram chat-folder name (every chat in it inherits the
      grant). Folder titles are **not** unique in Telegram, so a name rule
      unions *every* folder carrying that title;
    * ``folder_id`` — a Telegram chat-folder id, selecting exactly one folder
      even when several share its title;
    * ``all: true`` — a wildcard matching every chat.

    Permissions come from ``permissions`` (a list) when set, otherwise from the
    singular ``permission`` (default ``write``). Capabilities are **independent**
    — ``read``/``write``/``delete``/``write_ask`` each grant only themselves
    (``write`` does not imply ``read``). ``write_ask`` allows exactly one thing:
    ``messages send`` of a text a human has approved (CLI ``--approved``).
    Rules combine as a set-union of capabilities, so a wildcard ``all`` +
    ``read`` baseline can coexist with targeted ``write`` rules; a chat covered
    by both ends up with ``{read, write}``. A single rule can grant several caps
    to several chats at once via ``chats: [...]`` +
    ``permissions: [read, write]``.
    """

    model_config = ConfigDict(extra="forbid")

    chat: str | int | None = None
    chats: list[str | int] = Field(default_factory=list)
    folder: str | None = None
    folder_id: int | None = None
    all: bool = False
    permission: AccessPermission = "write"
    permissions: list[AccessPermission] = Field(default_factory=list)
    delete_only_session_messages: bool | None = Field(
        default=None,
        description=(
            "Per-rule override of the policy-level "
            "``AccessConfig.delete_only_session_messages`` for the chats/folders "
            "this rule targets. ``None`` (default) inherits the policy value; "
            "``true``/``false`` overrides it. When several levels match a chat "
            "the most specific override wins (chat rule > folder rule > all rule "
            "> policy default); within one level a restrictive ``true`` wins "
            "over ``false`` on conflict."
        ),
    )
    edit_only_session_messages: bool | None = Field(
        default=None,
        description=(
            "Per-rule override of the policy-level "
            "``AccessConfig.edit_only_session_messages`` for the chats/folders "
            "this rule targets. ``None`` (default) inherits the policy value; "
            "``true``/``false`` overrides it. Resolution mirrors "
            "``delete_only_session_messages`` exactly: chat rule > folder rule > "
            "all rule > policy default, and within one level a restrictive "
            "``true`` wins over ``false`` on conflict."
        ),
    )

    @property
    def chat_refs(self) -> list[str | int]:
        """All chat refs named by this rule (singular ``chat`` plus ``chats``)."""
        refs: list[str | int] = []
        if self.chat is not None:
            refs.append(self.chat)
        refs.extend(self.chats)
        return refs

    @property
    def effective_permissions(self) -> list[AccessPermission]:
        """The permissions this rule grants.

        ``permissions`` when explicitly set, otherwise ``[permission]``.
        """
        return list(self.permissions) if self.permissions else [self.permission]

    @model_validator(mode="after")
    def _exactly_one_target(self) -> AccessRule:
        targets = [
            bool(self.chat_refs),
            self.folder is not None,
            self.folder_id is not None,
            bool(self.all),
        ]
        set_count = sum(targets)
        if set_count != 1:
            raise ValueError(
                "each access rule must set exactly one target kind of "
                "'chat'/'chats' / 'folder' / 'folder_id' / 'all: true'"
            )
        if not self.effective_permissions:
            raise ValueError("access rule must grant at least one permission")
        return self


class AccessConfig(BaseModel):
    """The read/write access policy.

    Absent (``telegram.access is None``) means allow-all (backward compatible).
    Present means deny-by-default: only chats granted by a matching rule may be
    touched, at the granted level.
    """

    model_config = ConfigDict(extra="forbid")

    rules: list[AccessRule] = Field(default_factory=list)
    delete_only_session_messages: bool = Field(
        default=True,
        description=(
            "When true (the safe default), message delete is restricted to "
            "messages this server process sent (tracked in-memory for the "
            "process lifetime). Set false to allow deleting arbitrary messages "
            "the delete permission covers."
        ),
    )
    edit_only_session_messages: bool = Field(
        default=True,
        description=(
            "When true (the safe default), message edit is restricted to "
            "messages this server process sent (tracked in-memory for the "
            "process lifetime). Set false to allow editing arbitrary messages "
            "the write permission covers."
        ),
    )
    folder_cache_ttl: int = Field(
        default=300,
        ge=0,
        description=(
            "TTL in seconds for the persistent folder-membership cache used by "
            "folder-scoped access rules. The membership map (chat -> folders) is "
            "read from SQLite when fresh (age < ttl) and refetched otherwise, "
            "avoiding a full folder scan on every gated operation. Set 0 to "
            "disable persistent caching (always fetch)."
        ),
    )


class TelegramConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_id: int
    api_hash: str = Field(..., min_length=1)
    session_path: str = Field(..., min_length=1)
    main_account_label: str = Field(default="telegram-assistant-main", min_length=1)
    reserve_admins: list[str] = Field(default_factory=list)
    reserve_members: list[str] = Field(default_factory=list)
    default_chat_folder: DefaultChatFolderConfig
    defaults: TelegramDefaults = Field(default_factory=TelegramDefaults)
    access: AccessConfig | None = Field(
        default=None,
        description=(
            "Read/write/delete access policy. None (omitted) means allow-all; "
            "present means deny-by-default with independent capabilities "
            "(write does not imply read)."
        ),
    )
    proxy_url: str | None = Field(
        default=None,
        description=(
            "Optional proxy URL for Telethon, e.g. socks5://user:pass@host:1080 "
            "or http://host:8080. Supported schemes: socks5, socks4, http, https."
        ),
    )
    pin_min_interval_seconds: float = Field(
        default=2.0,
        ge=0.0,
        description=(
            "Minimum seconds between two pin/unpin calls on the same chat. "
            "Telegram answers rapid pin bursts with FLOOD_WAIT, so the server "
            "paces them through a shared SQLite gate (CLI processes and the "
            "HTTP/MCP server pace against each other). 0 disables pacing."
        ),
    )
    ttl_min_interval_seconds: float = Field(
        default=2.0,
        ge=0.0,
        description=(
            "Minimum seconds between two `chats set-ttl` writes on the same "
            "chat, paced through the same shared SQLite gate as pins but on a "
            "separate row (Telegram meters SetHistoryTTL separately). "
            "0 disables pacing."
        ),
    )
    ttl_max_flood_wait_seconds: float = Field(
        default=3600.0,
        ge=0.0,
        description=(
            "Longest single FLOOD_WAIT `chats set-ttl` will sleep through. "
            "Waits on SetHistoryTTL escalate into the hundreds of seconds "
            "(261s, 703s and 866s observed within one hour), so the default is "
            "far above the 60s used elsewhere — but finite, so a stuck call "
            "cannot hang unnoticed forever."
        ),
    )
    ttl_max_flood_wait_retries: int = Field(
        default=5,
        ge=1,
        description=(
            "How many FLOOD_WAIT pauses `chats set-ttl` will sit through before "
            "giving up. Above the pacer's own default of 3 because the waits "
            "escalate: one chat can plausibly spend two or three of them, and "
            "running out reports a flood wait as a failure on a call that was "
            "about to succeed."
        ),
    )
    download_root: str | None = Field(
        default=None,
        description=(
            "Server-side root directory that remote (HTTP/MCP) `messages "
            "download` calls are confined to. None (default) means the system "
            "temp directory. A caller-supplied out_dir is resolved against this "
            "root and rejected if it escapes it, so a READ-only remote identity "
            "cannot pick an arbitrary write location. The CLI (local, trusted) "
            "is not confined."
        ),
    )
    invite_only: bool = Field(
        default=False,
        description=(
            "When true, enforces safe onboarding: rejects non-reserve human "
            "invitees during group creation and disables ImportContacts."
        ),
    )
    pacing_jitter_ratio: float = Field(default=0.0, ge=0.0, le=0.9)
    group_create_step_delay_seconds: float = Field(default=0.0, ge=0.0, le=60.0)
    group_create_min_interval_seconds: float = Field(default=0.0, ge=0.0, le=3600.0)
    group_create_hourly_limit: int = Field(default=0, ge=0)
    group_create_daily_limit: int = Field(default=0, ge=0)
    invite_min_interval_seconds: float = Field(default=0.0, ge=0.0, le=3600.0)
    invite_daily_limit: int = Field(default=0, ge=0)
    peer_flood_quarantine_seconds: int = Field(default=86400, ge=60)
    flood_sleep_threshold: int = Field(default=10, ge=0, le=300)
    http_max_inline_wait_seconds: float = Field(default=10.0, ge=0.0, le=300.0)
    session_lock_timeout_seconds: float | None = Field(
        default=None,
        ge=0.0,
        description=(
            "Seconds to wait when acquiring the per-account .session file lock. "
            "None (default) uses 0.2s for HTTP/service/watcher processes (fast "
            "failover) and 30.0s for CLI invocations (serializes concurrent CLI "
            "commands on the same account). Set explicitly to override both."
        ),
    )
    allow_remote_invite_join: bool = False
    auto_post_login: bool = True
    tz_offset: int | None = None

    @field_validator("proxy_url")
    @classmethod
    def _proxy_url_well_formed(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        from telegram_assistant.telegram_client.proxy import parse_proxy_url

        try:
            parse_proxy_url(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return v


class HttpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "0.0.0.0"
    port: int = 8085
    bearer_token: str = Field(..., min_length=1)

    @field_validator("port")
    @classmethod
    def _port_in_range(cls, v: int) -> int:
        if not (1 <= v <= 65535):
            raise ValueError("http.port must be between 1 and 65535")
        return v


class McpConfig(BaseModel):
    """Optional Streamable-HTTP MCP server and local OAuth AS config.

    ``None`` at the app-config level means the MCP interface is absent.
    ``enabled: false`` means the block is present but still disabled, so OAuth
    settings may be omitted for local templates and staged rollout.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    server_url: str | None = Field(default=None, min_length=1)
    issuer_url: str | None = Field(default=None, min_length=1)
    google_client_id: str | None = Field(default=None, min_length=1)
    google_client_secret: str | None = Field(default=None, min_length=1)
    allowed_emails: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    admin_emails: list[str] = Field(default_factory=list)
    admin_domains: list[str] = Field(default_factory=list)
    allowed_redirect_uris: list[str] = Field(default_factory=list)
    allowed_redirect_hosts: list[str] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1", "::1"]
    )
    required_scopes: list[str] = Field(default_factory=lambda: ["mcp"])
    access_token_ttl_seconds: int = Field(default=3600, ge=1)
    refresh_token_ttl_seconds: int = Field(default=2592000, ge=1)
    signing_secret: str | None = Field(default=None, min_length=32)
    # Tool names or prefixes to omit from the mounted MCP surface. An entry
    # ending in ``*`` matches by prefix (e.g. ``telegram_groups_*``); otherwise
    # it matches the exact tool name. Re-applied on config hot-reload.
    disabled_tools: list[str] = Field(default_factory=list)

    @field_validator(
        "allowed_emails",
        "allowed_domains",
        "admin_emails",
        "admin_domains",
        "allowed_redirect_uris",
        "allowed_redirect_hosts",
        "required_scopes",
        "disabled_tools",
    )
    @classmethod
    def _entries_non_empty(cls, v: list[str]) -> list[str]:
        if any(item == "" for item in v):
            raise ValueError("list entries must be non-empty strings")
        return v

    @field_validator("signing_secret")
    @classmethod
    def _signing_secret_strong(cls, v: str | None) -> str | None:
        if v == "replace-with-a-long-random-secret":
            raise ValueError("signing_secret must be a generated secret, not the docs placeholder")
        return v

    @field_validator("server_url", "issuer_url")
    @classmethod
    def _absolute_http_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        parsed = urlparse(v)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("must be an absolute http(s) URL")
        return v

    @model_validator(mode="after")
    def _enabled_requires_oauth_settings(self) -> McpConfig:
        self.allowed_redirect_hosts = list(
            dict.fromkeys(
                [
                    *self.allowed_redirect_hosts,
                    "localhost",
                    "127.0.0.1",
                    "::1",
                ]
            )
        )
        if not self.enabled:
            return self

        missing = [
            field_name
            for field_name in (
                "server_url",
                "issuer_url",
                "google_client_id",
                "google_client_secret",
                "signing_secret",
            )
            if getattr(self, field_name) is None
        ]
        if not (self.allowed_emails or self.allowed_domains):
            missing.append("allowed_emails or allowed_domains")
        if "telegram:admin" in self.required_scopes and not (
            self.admin_emails or self.admin_domains
        ):
            missing.append("admin_emails or admin_domains for telegram:admin")

        if missing:
            raise ValueError(
                "mcp.enabled requires: " + ", ".join(missing)
            )
        return self


class QueueConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_parallel_telegram_ops: int = Field(default=1, ge=1)
    default_retry_delay_seconds: int = Field(default=30, ge=0)
    flood_wait_safety_margin_seconds: int = Field(default=5, ge=0)


class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: str = "INFO"
    # Telethon's own logger level. ``None`` caps it at WARNING regardless of
    # ``level`` so per-health-check MTProto chatter stays out of the logs;
    # set explicitly (e.g. "DEBUG") to re-enable Telethon's output.
    telethon_level: str | None = None

    @field_validator("level")
    @classmethod
    def _level_known(cls, v: str) -> str:
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        up = v.upper()
        if up not in allowed:
            raise ValueError(f"logging.level must be one of {sorted(allowed)}")
        return up

    @field_validator("telethon_level")
    @classmethod
    def _telethon_level_known(cls, v: str | None) -> str | None:
        if v is None:
            return None
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        up = v.upper()
        if up not in allowed:
            raise ValueError(
                f"logging.telethon_level must be one of {sorted(allowed)}"
            )
        return up


class AlertsConfig(BaseModel):
    """Channel-agnostic alert configuration.

    Alerts are always emitted to the JSON log via the default sink; setting
    ``webhook_url`` adds an HTTPS POST sink on top. The numeric knobs let
    operators tune how aggressive the FLOOD_WAIT, stuck-bulk, and error-rate
    triggers are without touching code.
    """

    model_config = ConfigDict(extra="forbid")

    webhook_url: str | None = None
    flood_wait_repeat_threshold: int = Field(default=3, ge=1)
    stuck_bulk_after_seconds: int = Field(default=600, ge=1)
    error_rate_window: int = Field(default=20, ge=1)
    error_rate_threshold: float = Field(default=0.5, gt=0.0, le=1.0)


class PlanfixPluginConfig(BaseModel):
    """Config for the optional Planfix integration plugin (off by default).

    When ``enabled`` is false the core has zero Planfix behavior: ``external_ref``
    still anchors idempotency generically, but the ``/task <id>`` service
    message, ``@planfix_bot`` welcome/reply cleanup, and ``@planfix_bot``
    protected-account guard are all inactive.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # The Planfix service-bot account. Used to decide whether to send the
    # `/task` message (must be a group member) and as a protected account.
    bot_username: str = Field(default="@planfix_bot", min_length=1)
    # Appended to a new group's Telegram title. Kept out of the idempotency key
    # so replays still match on the raw title.
    group_title_postfix: str = ""
    # Opt-in: after creation, delete the bot's welcome message, our `/task <id>`
    # command, and the bot's reply to it so the new chat starts clean.
    cleanup_messages: bool = False
    # How long to poll for the bot's reply to the `/task` command before giving
    # up and deleting only the welcome + command messages.
    task_reply_wait_seconds: int = Field(default=5, ge=0)
    # Optional delay before deleting `/task` + bot reply to avoid instant burst cleanup.
    cleanup_delay_seconds: float = Field(default=0.0, ge=0.0, le=300.0)
    cleanup_jitter_ratio: float = Field(default=0.0, ge=0.0, le=0.9)


PlanfixConfig = PlanfixPluginConfig


class PluginsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    planfix: PlanfixPluginConfig = Field(default_factory=PlanfixPluginConfig)


class TelegramAccountConfig(TelegramConfig):
    """A complete independent Telegram account configuration."""

    enabled: bool = True
    username: str | None = None
    user_id: int | None = None


class WatcherWebhookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    secret: str | None = None
    kinds: list[str] = Field(default_factory=list)
    folders: list[str] = Field(default_factory=list)
    chat_ids: list[int] = Field(default_factory=list)
    max_retries: int = Field(default=5, ge=0)
    timeout_seconds: float = Field(default=10.0, gt=0.0)
    batch_size: int = Field(default=20, ge=1)

    @field_validator("url")
    @classmethod
    def _validate_webhook_url(cls, value: str) -> str:
        raw = value.strip()
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError(
                f"webhook url must use http or https scheme, got {parsed.scheme!r}"
            )
        if not parsed.netloc or not parsed.hostname:
            raise ValueError("webhook url must include a valid hostname")
        return raw


class WatcherConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    role: str = "watcher"
    poll_interval_seconds: float = Field(default=5, gt=0, allow_inf_nan=False)
    retain_event_count: int = Field(default=10_000, gt=0)
    silence_probe_seconds: float = Field(default=600.0, ge=10.0, le=86400.0)
    enable_fts: bool = False
    retain_days: int = Field(default=30, ge=0)
    mode: Literal["failover", "multi_active"] = "failover"
    accounts: list[str] = Field(default_factory=list)
    enrich_join_requests: bool = False
    enrich_invite_links: bool = False
    webhooks: list[WatcherWebhookConfig] = Field(default_factory=list)


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    telegram: TelegramConfig
    accounts: dict[str, TelegramAccountConfig] = Field(default_factory=dict)
    account_registry_enabled: bool = False
    default_account: str | None = None
    retired_account_ids: list[str] = Field(default_factory=list)
    roles: dict[str, list[str]] = Field(default_factory=dict)
    watcher: WatcherConfig = Field(default_factory=WatcherConfig)
    _account_id: str = PrivateAttr(default="default")
    _operation_database_path: str | None = PrivateAttr(default=None)

    @property
    def account_id(self) -> str:
        return self._account_id

    @field_validator("accounts")
    @classmethod
    def validate_account_ids(cls, value):
        for account_id in value:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", account_id):
                raise ValueError(
                    "Account IDs must contain only letters, digits, underscores and hyphens"
                )
        paths = []
        for account in value.values():
            path = Path(account.session_path).expanduser()
            if not str(path).endswith(".session"):
                path = Path(f"{path}.session")
            paths.append(os.path.normcase(str(path.resolve())))
        if len(paths) != len(set(paths)):
            raise ValueError("Accounts must use distinct session paths")
        return value

    @model_validator(mode="after")
    def validate_role_pools(self) -> AppConfig:
        accounts = set(self.accounts)
        if not accounts and not self.account_registry_enabled:
            accounts.add("default")
        retired = self.retired_account_ids
        if len(retired) != len(set(retired)) or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", account_id) for account_id in retired
        ):
            raise ValueError("Retired account IDs must be unique and use only letters, digits, underscores and hyphens")
        if accounts.intersection(retired):
            raise ValueError("Retired account IDs cannot be reused")
        for role, pool in self.roles.items():
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", role):
                raise ValueError("Role IDs must contain only letters, digits, underscores and hyphens")
            if not pool or len(pool) != len(set(pool)):
                raise ValueError(f"Role {role} must list one or more distinct accounts")
            missing = set(pool) - accounts
            if missing:
                raise ValueError(f"Role {role} references unregistered accounts: {', '.join(sorted(missing))}")
        if self.watcher.enabled:
            if self.watcher.mode == "multi_active" and self.watcher.accounts:
                missing_watcher = set(self.watcher.accounts) - accounts
                if missing_watcher:
                    raise ValueError(
                        "Watcher accounts reference unregistered accounts: "
                        + ", ".join(sorted(missing_watcher))
                    )
            elif self.watcher.role not in self.roles:
                raise ValueError("Watcher role must reference a configured role pool")
        for warning in self.shared_proxy_warnings():
            _logger.warning("%s", warning)
        return self

    def shared_proxy_warnings(self) -> list[str]:
        """Return warnings when two or more enabled accounts share the same proxy endpoint.

        Does not raise — existing configs without proxies or with shared proxies
        continue to load, while callers and diagnostics can surface the warning.
        Credentials are stripped from the reported proxy endpoint.
        """
        by_endpoint: dict[str, list[str]] = {}
        for account_id, account in self.accounts.items():
            if not getattr(account, "enabled", True):
                continue
            raw_proxy = getattr(account, "proxy_url", None)
            if not raw_proxy:
                continue
            parsed = urlparse(raw_proxy)
            scheme = (parsed.scheme or "").lower()
            host = (parsed.hostname or "").lower()
            port = parsed.port
            if not host:
                continue
            endpoint = f"{scheme}://{host}:{port}" if port is not None else f"{scheme}://{host}"
            by_endpoint.setdefault(endpoint, []).append(account_id)
        warnings: list[str] = []
        for endpoint, account_ids in sorted(by_endpoint.items()):
            if len(account_ids) > 1:
                names = ", ".join(sorted(account_ids))
                warnings.append(
                    f"Enabled accounts share the same proxy ({endpoint}): {names}; "
                    "assign distinct proxies per account to reduce correlated Telegram bans"
                )
        return warnings

    http: HttpConfig
    queue: QueueConfig = Field(default_factory=QueueConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)
    mcp: McpConfig | None = None

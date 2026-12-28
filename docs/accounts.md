# Concurrent Telegram accounts

One service process can connect several accounts and execute their operations
concurrently. Each account has its own Telethon client, access rules, folder
cache, pacing state and sent-message registry. Account selection belongs to each
request. A slow connection or FLOOD_WAIT on one account leaves other accounts
available. Telegram's limits still apply to each account.

## Configure accounts

Keep the existing `telegram` block as a template and legacy database location.
Each entry under `accounts` is a complete Telegram configuration. YAML anchors
can share settings. The original configuration continues to select `default`
when `accounts` is absent or empty.

```yaml
telegram: &base
  api_id: 123456
  api_hash: replace-with-your-api-hash
  session_path: data/sessions/default/session.session
  main_account_label: Main
  default_chat_folder:
    folder_name: Clients

accounts:
  default:
    <<: *base
  worker:
    <<: *base
    session_path: data/sessions/worker/session.session
    main_account_label: Worker
  watcher:
    <<: *base
    session_path: data/sessions/watcher/session.session
    main_account_label: Watcher
    access:
      rules:
        - all: true
          permission: read

default_account: default

http:
  bearer_token: replace-with-a-secret-token
```

Account IDs start with a letter or digit and contain letters, digits, `_` or `-`.
Session file paths must be distinct, including the `.session` suffix that
Telethon appends automatically. Set `enabled: false` on a profile to disable it.
With several enabled accounts, set `default_account` or select an account
explicitly. Unknown, disabled and ambiguous selections return errors before
connecting to Telegram.

`worker` and `watcher` are account names that callers use to assign operations.
The example grants the watcher read access. Configure each account's access
rules for its intended responsibilities.

Existing operation records retain account ID `default`. When migrating an
existing installation, retain an `accounts.default` profile pointing to the
original session and keep the `telegram.session_path` database location.
Operation IDs and idempotency keys remain global within that database. A retry
using another account returns a conflict so an uncertain write keeps its
original identity. Use distinct operation IDs for independent operations.

## Authorize locally

Install the optional TData support when needed.

```bash
pip install -e '.[dev,tdata]'
```

Configure account destinations, then authorize each account before using it.

```bash
telegram-assistant accounts list --config data/config.yml
telegram-assistant auth --account worker --config data/config.yml
```

The default `--method code` prompts for the phone number, login code and, when
required, the Telegram 2FA password. An existing authorized session reports its
identity. These prompts stay in the local terminal.

Import a Telethon SQLite session and its JSON companion using an unused account
destination. The JSON path defaults to the same basename as the source session.
A standalone Telethon `.session` can use credentials from its configured profile.

```bash
telegram-assistant auth --account worker --method session \
  --source /private/account.session --json /private/account.json \
  --dry-run --config data/config.yml
telegram-assistant auth --account worker --method session \
  --source /private/account.session --json /private/account.json \
  --config data/config.yml
```

The JSON reader accepts `api_id`/`app_id`, `api_hash`/`app_hash`,
`device_model`/`device`, `system_version`/`sdk`, `app_version`, `lang_code`,
`system_lang_code`/`system_lang_pack`, `lang_pack` and `use_ipv6`/`ipv6`. Imported API and device
settings take precedence over the configured fallback credentials. The saved
sidecar contains the validated connection profile and optional numeric account
ID. Password fields from source metadata are omitted.

Import Telegram Desktop TData, optionally with its local passcode.

```bash
telegram-assistant auth --account watcher --method tdata \
  --source /private/tdata --tdata-account 0 --tdata-passcode \
  --config data/config.yml
```

`--tdata-account` selects a zero-based account index. Selection is required when
a TData folder contains several accounts. `--tdata-passcode` opens a hidden
prompt for the local Desktop passcode. This passcode unlocks the local folder.
Telegram 2FA is prompted during a new code login when Telegram requires it.
TData already holds the account's Auth Key. Conversion reuses that session and
retains the Telegram Desktop profile, including its language pack.

Imports run offline and validate local structure. `--dry-run` performs the same
validation and conversion in temporary storage. Source data stays in place.
Destinations are created exclusively. An existing session or JSON file causes a
clear error. Files are staged before publication and a failed local write rolls
back the files it created. Publishing requires a filesystem supporting hard
links, such as NTFS or a standard Linux filesystem. A running service detects an
in-progress import and asks the caller to retry. Complete authorization and
import before starting operations for that account.

After import, verify authorization with a read-only health probe.

```bash
telegram-assistant --account watcher health --config data/config.yml
```

Protect the `data` directory using the operating system's permissions. Sessions,
TData, profile JSON and Auth Keys give access to the saved account.

## Use accounts simultaneously

Start one asynchronous service process.

```bash
uvicorn telegram_assistant.http_api.app:create_app --factory --port 8085 --workers 1
```

CLI operations select an account before the resource name.

```bash
telegram-assistant --account worker folders inspect --config data/config.yml
telegram-assistant --account watcher folders inspect --config data/config.yml
```

Independent CLI processes can operate different configured sessions at once.
**Single-process-per-session:** one `.session` file may only be opened by a single
process at a time (a CLI command and a running HTTP/MCP/watcher service cannot
share the same account session simultaneously). `TelethonSessionManager` acquires
an exclusive `<session>.lock` and exits cleanly with a session-locked error when
another process holds the lock — stop the competing service or use a separate
account.
HTTP requests select an account with `X-Telegram-Account` alongside the existing
bearer token. Successful dispatched responses echo the account header.
`GET /accounts` lists safe profile metadata with bearer authentication.
The public `/health` reports aggregate session health, enabled account count and
authorized account count. A partially connected pool reports `partial`.
MCP operation status/retry reads local durable state even while Telegram is
unavailable. Per-account CLI/MCP health probes use the normal bounded connection
timeout and report authorization status.

The following example starts two read-only HTTP operations together.

```python
import asyncio
import os

import httpx


async def main():
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8085") as client:
        async def inspect(account_id):
            response = await client.get(
                "/telegram/whoami",
                headers={
                    "Authorization": f"Bearer {os.environ['TELEGRAM_ASSISTANT_TOKEN']}",
                    "X-Telegram-Account": account_id,
                },
            )
            response.raise_for_status()
            return account_id, response.json()

        print(await asyncio.gather(inspect("worker"), inspect("watcher")))


asyncio.run(main())
```

MCP tools accept `account_id`. Mutating MCP calls require an explicit account ID
when several profiles are configured. `telegram_accounts_list` lists the
available IDs locally. Each call retains its selected account across awaits.
The existing bearer token, OAuth scopes and disabled-tool settings continue to
control access to the service.

Shared SQLite initialization uses an OS-backed interprocess lock before enabling WAL and migrating the schema. Operation retries retain their stored account.

Account configuration changes require a service restart. A changed
multi-account configuration returns `account_config_restart_required` until the
restart so existing clients cannot use outdated credentials or access rules.
The original single-account access-policy reload behavior is preserved.


## Profile and recent messages

The selected account's profile and recent dialogs are available through the CLI.

```bash
telegram-assistant --account worker profile get --config data/config.yml
telegram-assistant --account worker profile set-username --username team_operator --dry-run --config data/config.yml
telegram-assistant --account worker profile set-username --username team_operator --config data/config.yml
telegram-assistant --account worker dialogs recent --limit 10 --messages 3 --config data/config.yml
```

Username previews check availability. Applying the same username again reports
a no-op. Dialog reads follow Telegram list order, with pinned chats first, preserve unread counters and apply READ access rules.
Service notification message contents are hidden in dialog summaries. Use the
existing `messages recent --entity <ref>` command to read a specific chat.
Profile and dialog operations are available through CLI, HTTP and MCP.


## Account onboarding and lifecycle

```bash
telegram-assistant accounts add --id worker --source /private/bundle --json /private/profile.json --config data/config.yml --dry-run
telegram-assistant accounts add --id worker --source /private/bundle --json /private/profile.json --config data/config.yml
telegram-assistant accounts disable --id worker --config data/config.yml --dry-run
telegram-assistant accounts enable --id worker --config data/config.yml
telegram-assistant accounts set-default --id worker --config data/config.yml
telegram-assistant accounts assign-role --id worker --role worker --config data/config.yml
telegram-assistant accounts unassign-role --id worker --role worker --config data/config.yml
telegram-assistant accounts clear-quarantine --id worker --config data/config.yml --dry-run
telegram-assistant accounts clear-quarantine --id worker --config data/config.yml
telegram-assistant accounts remove --id worker --config data/config.yml --dry-run
```

Registration creates private account storage under `<config-dir>/accounts/<id>`
(for example `data/accounts/<id>` when using `data/config.yml`, overrideable
with `--accounts-dir`), copies
original input files, imports a session and atomically saves the profile. A new
configuration takes API credentials from JSON or `--api-id` and
`--api-hash-file`. Existing legacy identity is retained as `default` when adding
a second account. A managed empty registry stays empty. Removal retires its ID
and preserves files. Retired IDs remain reserved for historical ownership.
All configuration writers share an interprocess lock and atomic replacement.
All lifecycle mutations support `--dry-run`. Successful `auth` login/import and
`accounts add --source` session imports automatically clear any prior quarantine
record for that account, and operators can clear a quarantine explicitly with
`accounts clear-quarantine --id <id>`.

Imports accept `--method auto|session|telethon|pyrogram|tdata|auth-key` on `auth`,
or `--format` on `accounts add`. TData accepts folders and ZIP archives.
Pyrogram SQLite is converted locally to Telethon. Auth Key JSON contains
`auth_key`, `dc_id` and optional `user_id`, `server_address`, `port`, `test_mode`.
Raw hex files require metadata providing the DC. Production DC 1-5 addresses
come from the Pyrogram reference implementation. Test/custom DCs require an
explicit address. Keys stay in files. `--tdata-passcode` prompts privately.
Local import validation covers structure and conversion. `profile get` verifies
actual Telegram authorization afterward.

## Roles and replacement

```yaml
roles:
  creator: [default]
  worker: [worker, default]
  watcher: [watcher]
watcher:
  enabled: true
  role: watcher
  poll_interval_seconds: 5
  retain_event_count: 10000
```

```bash
telegram-assistant --role worker --request-id order-42 messages send --entity me --text example --operation-id order-42 --dry-run --config data/config.yml
telegram-assistant --role watcher profile get --config data/config.yml
```

Role pools are ordered. Selection probes authorization and connection before
execution. Unavailable candidates yield to the next eligible account. Flood waits
remain explicit rate-limit errors. Writes require a stable request ID and bind
it atomically to one account before any domain operation. Replays retain the
same account and request fingerprint. A disabled or withdrawn executor returns
`role_assignment_needs_review`. An uncertain write retains its original identity.
Domain `operation_id` and idempotency keys still govern duplicate execution.
Use the same operation ID when retrying the same domain request. Requests with
one role request ID and different contents or interfaces return a conflict.

HTTP selects roles with `X-Telegram-Role` and writes include
`X-Telegram-Request-ID`. MCP tools accept `role` and `request_id`. CLI uses root
`--role` and `--request-id`. Explicit account and role selection are mutually
exclusive. Changes to live service configuration require a service restart.

## Continuous watcher and event journal

An enabled watcher runs in the HTTP service lifespan. A standalone process uses
`telegram-assistant watcher run --config data/config.yml`. An exclusive
interprocess lease protects each watcher role. Connection supervision reconnects
and selects an available replacement from the role pool (`mode: failover`), or
runs independent per-account workers with cross-account `canonical_key`
deduplication across supergroups/channels (`mode: multi_active`). Configuration
changes stop the foreground collector and invalidate a running service's
collector until restart, so outdated permissions cannot keep recording events.

Liveness checks inspect `client.is_connected()` and incoming packet timestamps
rather than polling `GetStateRequest` every few seconds; an active probe runs
only after `silence_probe_seconds` (default 600s, jittered) or reconnect. The
watcher uses an `events.Raw` zero-RPC pipeline with a persistent
`FolderMembershipCache` invalidated event-driven by incoming folder updates
(`UpdateDialogFilter`, `UpdateDialogFilters`, `UpdateDialogFilterOrder`,
`UpdateFolderPeers`), plus a bounded local `watcher_msg_index` table so
non-channel deletions (`UpdateDeleteMessages`) resolve `chat_id` locally without
extra Telegram RPCs.

Recorded Tier 0 events cover:

- messages (`message.new`, `message.edited`, `message.deleted`, with `topic_id`,
  `reply_to_msg_id`, `sender_id`, `fwd_from`, `via_bot_id`, media metadata without
  downloading, and legacy `new`/`edited`/`deleted` filter aliases);
- group/member/topic service actions (`member.added`, `member.joined_by_link`,
  `member.joined_by_request`, `member.removed`, `group.title_changed`,
  `group.photo_changed`, `group.ttl_changed`, `group.migrated`, `topic.created`,
  `topic.edited`, `message.pinned_service`);
- participant and admin changes (`participant.updated` with invite-link
  attribution when supplied, and `account.admin_rights_changed` for `self_id`);
- join requests (`join_request.pending`), pins (`message.pinned`), reactions
  (`message.reactions`), read state (`chat.read_inbox`/`chat.read_outbox`), folder
  changes (`folder.updated`), notify changes (`chat.notify_changed`), and passive
  `account.health` (detecting `PEER_FLOOD`, frozen, revoked, or banned errors and
  stopping affected workers gracefully).

Service-notification and `@SpamBot` message contents stay redacted (`text: None`,
excluded from optional FTS5 indexing via `enable_fts: true`). Named consumer
cursors (`watcher_consumers` + `watcher ack`), batch retention (`retain_event_count`
and `retain_days`), SSE streaming (`GET /watcher/stream`), transactional outbox
webhooks (`watcher.webhooks` with `http`/`https` validation, HMAC-SHA256
`X-Signature-256`, `follow_redirects=False`, exponential backoff, `dead_letter`,
atomic `in_flight` claim, and replay protection), and MCP tools
(`telegram_watcher_status`, `telegram_watcher_events`, `telegram_watcher_ack`)
are built in.

```bash
telegram-assistant watcher status --config data/config.yml
telegram-assistant --account watcher watcher events --after 0 --limit 100 --config data/config.yml
telegram-assistant watcher ack --consumer-id planfix --last-event-id 42 --config data/config.yml
```

CLI `watcher events` reads strictly offline from SQLite using cached folder
policies without opening a second Telethon connection against an active locked
session (failing closed if a restricted folder policy has an empty cache).
`/watcher/status`, `/watcher/events`, `/watcher/stream`, `/watcher/consumers/*`,
and `/watcher/webhooks/*` require bearer authentication.

## Anti-ban safety, invites, contacts, and moderation

- **Safe onboarding (`invite_only`)**: Set `telegram.invite_only: true` to reject
  non-reserve human invitees and disable `contacts.ImportContacts` during
  `groups create` and `members bulk-add`, automatically issuing an invite link.
  Configured `reserve_admins` receive `add_admins=True` so surviving pool
  accounts can appoint replacements; `groups backfill-admins` reconciles missing
  reserve admins across existing groups.
- **Pacing, budgets, and circuit breaker**: `Pacer` + `RateGateStore` support
  jitter (`pacing_jitter_ratio`), hourly/daily limits (`group_create_hourly_limit`,
  `group_create_daily_limit`, `invite_daily_limit`), inter-step delays
  (`group_create_step_delay_seconds`), and delayed Planfix `/task` cleanup
  (`cleanup_delay_seconds`, `cleanup_jitter_ratio`). `TelethonSessionManager`
  acquires an interprocess `<session>.lock` (`FileLock`) and sets
  `flood_sleep_threshold=10` by default (configurable via `telegram.flood_sleep_threshold`). `PEER_FLOOD`, frozen, banned, and revoked errors
  classify into `AccountSafetyError`, abort bulk batches immediately, record
  account quarantine, and emit alerts. Multi-account `GET /health` uses cached
  connection/auth state without waking disconnected accounts, and `--role` CLI
  invocations reuse a single connection with `auto_post_login=False`.
- **Bots, invites, contacts, topics, chats, and moderation**: Full CLI/HTTP/MCP
  coverage is available for `bots` (`add` with `is_bot` verification even under
  `invite_only`, `bind` slash-command reply verification and optional cleanup),
  `groups` (`backfill-admins`, `backfill-bots`), `invites` (`primary`, `create`,
  `list` with `--admin`/`--all-admins`, `importers`, `edit`, `revoke`,
  `delete-revoked`, `check`, `join`, `requests`, `approve`/`decline`,
  `handle-all-requests`), `contacts` (`list`, `add` by `@username`/`user_id`
  only, `delete`), `topics` (`list`, `edit`, `pin`, `delete`, `toggle-general`),
  `chats` (`edit-about`, `leave`, `settings` including `participants_hidden`,
  `antispam`, `join_to_send`, `join_request`, `forum_enabled`, `default-rights`,
  `archive`, `admin-log`, `set-ttl`), `folders unread`, and `members` (`promote`
  with granular `ChatAdminRights`, `demote`, `restrict`, `unban`, with
  protected-account guard requiring `--force` / `force=true`).

See [config.safe-2account.example.yml](config.safe-2account.example.yml) for the
recommended primary 2-account production template (`creator` +
`worker`/`reserve_admin` with optional `watcher` on the same 2 accounts), or
[config.safe-multiaccount.example.yml](config.safe-multiaccount.example.yml) for
a 3-account setup with a dedicated read-only watcher account. Both templates
are schema-validated with per-account proxies, `invite_only`, pacing/budgets,
`multi_active` watcher outbox webhooks, and least-privilege access rules.

## HTTP and MCP profile operations

- `GET /telegram/profile`
- `POST /telegram/profile/username` with `username` and optional `dry_run`
- `GET /telegram/dialogs/recent?limit=10&messages=3`
- MCP `telegram_profile_get`, `telegram_profile_set_username`, `telegram_dialogs_recent`

Account/role selection applies consistently to these operations. MCP username
changes require the existing `telegram:admin` OAuth scope before selection.

Role bulk CSV/JSON inputs are copied into a temporary immutable snapshot before
selection. The request fingerprint records the original path and the snapshot
content digest. Preview and execution use the same intent while changed file
contents under the same request ID conflict. Temporary snapshots are removed
when the command exits.

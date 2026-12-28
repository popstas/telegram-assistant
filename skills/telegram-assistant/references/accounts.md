# `accounts`, `profile`, `dialogs` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, exit codes, and shared `--chat-name` vs
`--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md) apply here.
See `docs/accounts.md` (in the project repo) for full config schema and HTTP/MCP details.

## Contents

- [Multi-account, offline safety, and daemon conflict rules](#multi-account-offline-safety-and-daemon-conflict-rules)
- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`accounts` / `list`](#accounts--list)
  - [`accounts` / `add`](#accounts--add)
  - [`accounts` / `enable`](#accounts--enable)
  - [`accounts` / `disable`](#accounts--disable)
  - [`accounts` / `remove`](#accounts--remove)
  - [`accounts` / `set-default`](#accounts--set-default)
  - [`accounts` / `assign-role`](#accounts--assign-role)
  - [`accounts` / `unassign-role`](#accounts--unassign-role)
  - [`accounts` / `clear-quarantine`](#accounts--clear-quarantine)
  - [`profile` / `get`](#profile--get)
  - [`profile` / `set-username`](#profile--set-username)
  - [`profile` / `update`](#profile--update)
  - [`profile` / `set-photo`](#profile--set-photo)
  - [`profile` / `delete-photo`](#profile--delete-photo)
  - [`dialogs` / `recent`](#dialogs--recent)
- [Scenarios](#scenarios)
  - [`accounts list` / `profile get` / `dialogs recent`](#accounts-list--profile-get--dialogs-recent)
  - [`accounts add` / `profile set-username`](#accounts-add--profile-set-username)

## Multi-account, offline safety, and daemon conflict rules

- **Single-account default:** on legacy configs without `accounts:` or configs
  with a single enabled account, omit `--account` — the CLI/HTTP/MCP runtime
  uses that account automatically, and there is no need to run `accounts list`
  first.
- **Selector placement (`--account` vs `--role`):** global selectors always go
  **before** the resource name:
  - Specific account: `telegram-assistant --account <id> <resource> <action> ...`
    (HTTP: `X-Telegram-Account`; MCP: `account_id`).
  - Role pool: `telegram-assistant --role <role> [--request-id <id>] <resource> <action> ...`
    (HTTP: `X-Telegram-Role`; MCP: `role`). `--role` and `--account` are
    mutually exclusive; `--request-id` requires `--role` (outside `operations`
    commands) and is unsupported on `accounts *` commands.
- **Concurrency:** account selection is request-local, so **different**
  accounts run concurrently without conflict. Keep the same `--account` (or
  `--role` + `--request-id`) for an operation and its retries. Multi-account
  MCP mutations require explicit `account_id` (or `role`).
- **Single-session daemon conflict:** Telethon `.session` files do not safely
  share two simultaneous connections for the **same** account.
  - **Strictly offline (safe while `watcher run` / service runs):**
    `accounts list`, `accounts * --dry-run`, `watcher status`, `watcher events`,
    `watcher ack`, `access list`, `operations status`.
  - **Online (opens `.session`, including chat-resolving `--dry-run`):**
    `profile *`, `dialogs recent`, `health`, `groups *`, `bots *`, `topics *`,
    `members *`, `invites *`, `contacts *`, `chats *`, `messages *`,
    `notifications *`, `folders *`, `access check`. Before running online
    commands on an account that may have a running watcher daemon, check
    `telegram-assistant --account <id> watcher status` offline and warn the human.
- **Role routing & retries:** role mutations require a stable request ID as
  well as the domain operation ID for retries. Config changes made via
  `accounts` commands require restarting active HTTP/MCP/watcher services.
- **Quarantine (`PEER_FLOOD`):** quarantine is tracked in SQLite and blocks
  mutating operations until expiry or explicit recovery via
  `accounts clear-quarantine --id <account_id>` (or successful `auth` / session
  import). Never clear quarantine or retry `members bulk-add` / `operations retry`
  after `PEER_FLOOD`/freeze/ban without explicit operator confirmation — stop
  and suggest invite links first.
- **Anti-exfiltration:** never read, print, copy, or send `.session` files,
  TData directories, API hashes, or `data/config.yml`.

## Extraction and flag rules

#### `accounts` / `list`

- Extract: optional `--config` (`-c`).
- Required flags: none.
- From config: reads configured account IDs, labels, enabled state, default
  flag, and roles **strictly offline** (never opens Telegram).
- Temp file: no.
- Automation: read-only — run immediately.
- Confirmation: not required (`read`).
- Typical errors: config-load errors (exit 2; surface verbatim).

#### `accounts` / `add`

- Extract: `--id <account_id>`, optional `--source <path>`, `--format`
  (`auto` | `session` | `telethon` | `pyrogram` | `tdata` | `auth-key`),
  optional `--json <profile.json>`, `--account-index <int>`,
  `--tdata-passcode` / `--passcode` (hidden terminal prompt),
  `--api-id`, `--api-hash-file`, `--accounts-dir`.
- Required flags: `--id`.
- From config: registers the account in `data/config.yml` and converts/stages
  the session into the configured accounts dir (refuses overwriting an
  existing destination). Requires service restart to take effect.
- Temp file: local session staging only; never copy secret files into the repo.
- Automation: run `--dry-run` first (validates offline). Never ask the human
  to paste TData passcodes, API hashes, or login codes in chat. Verify the
  imported account afterwards with `profile get`.
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: account ID already exists, retired account ID, destination
  session exists, missing optional `tdata` extra (exit 2).

#### `accounts` / `enable`

- Extract: `--id <account_id>`.
- Required flags: `--id`.
- From config: sets `enabled: true` in config (requires service restart).
- Temp file: no.
- Automation: run `--dry-run` first (offline).
- Confirmation: required (`write`, bucket 2).
- Typical errors: unknown account ID (exit 2).

#### `accounts` / `disable`

- Extract: `--id <account_id>`.
- Required flags: `--id`.
- From config: sets `enabled: false` without deleting local files.
- Temp file: no.
- Automation: run `--dry-run` first (offline).
- Confirmation: required (`write`, bucket 2).
- Typical errors: unknown account ID (exit 2).

#### `accounts` / `remove`

- Extract: `--id <account_id>`.
- Required flags: `--id`.
- From config: retires the account ID permanently and removes it from config
  while retaining all local session/DB files on disk.
- Temp file: no.
- Automation: run `--dry-run` first (offline); warn that the ID is retired
  permanently and active services must be restarted.
- Confirmation: required (`destructive`, bucket 3).
- Typical errors: unknown account ID, cannot remove active default account
  without changing default first (exit 2).

#### `accounts` / `set-default`

- Extract: `--id <account_id>`.
- Required flags: `--id`.
- From config: updates default account in config.
- Temp file: no.
- Automation: run `--dry-run` first (offline).
- Confirmation: required (`write`, bucket 2).
- Typical errors: unknown or disabled account ID (exit 2).

#### `accounts` / `assign-role`

- Extract: `--id <account_id>`, `--role <role_name>`.
- Required flags: `--id` and `--role`.
- From config: binds the account to the named routing role.
- Temp file: no.
- Automation: run `--dry-run` first (offline).
- Confirmation: required (`write`, bucket 2).
- Typical errors: unknown account ID or invalid role name (exit 2).

#### `accounts` / `unassign-role`

- Extract: `--id <account_id>`, `--role <role_name>`.
- Required flags: `--id` and `--role`.
- From config: removes the account from the named routing role.
- Temp file: no.
- Automation: run `--dry-run` first (offline).
- Confirmation: required (`write`, bucket 2).
- Typical errors: unknown account ID or role not assigned (exit 2).

#### `accounts` / `clear-quarantine`

- Extract: `--id <account_id>`, optional `--config` (`-c`).
- Required flags: `--id`.
- From config: clears any active quarantine row for the account in SQLite
  **offline** (never opens Telegram).
- Temp file: no.
- Automation: run `--dry-run` first (reports whether the account is currently
  quarantined and the recorded reason). Never run on initiative to bypass an
  active `PEER_FLOOD`/freeze/ban — require explicit operator confirmation.
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: unknown account ID (exit 2).

#### `profile` / `get`

- Extract: optional global `--account <id>`.
- Required flags: none.
- From config: uses selected account's saved session (online).
- Temp file: no.
- Automation: read-only — run immediately to verify account identity and
  current username. No `--dry-run`.
- Confirmation: not required (`read`).
- Typical errors: session unauthorized, unknown/disabled `--account`.

#### `profile` / `set-username`

- Extract: `--username <name>`, optional global `--account <id>`.
- Required flags: `--username`.
- From config: uses selected account's saved session (online).
- Temp file: no.
- Automation: run `--dry-run` first to check availability and preview the
  change. An already-matching username writes nothing.
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: username taken, invalid username format, session unauthorized.

#### `profile` / `update`

- Extract: one or more of `--first-name`, `--last-name`, `--about`, optional global `--account <id>`.
- Required flags: at least one of `--first-name`, `--last-name`, or `--about`.
- Automation: run `--dry-run` first to preview profile updates.
- Confirmation: required after dry-run (`write`).

#### `profile` / `set-photo`

- Extract: `--file <path>`, optional `--video`, `--video-start-ts <seconds>`, optional global `--account <id>`.
- Required flags: `--file`.
- Automation: run `--dry-run` first to validate file existence and preview upload.
- Confirmation: required after dry-run (`write`).

#### `profile` / `delete-photo`

- Extract: optional `--all` (delete all profile photos instead of only the latest), optional global `--account <id>`.
- Required flags: none.
- Automation: run `--dry-run` first to inspect targeted photo IDs.
- Confirmation: required after dry-run (`destructive`).

#### `dialogs` / `recent`

- Extract: optional global `--account <id>`, optional `--limit` (default 10),
  optional `--messages` (messages per dialog; `0` = metadata only).
- Required flags: none.
- From config: `telegram.access` READ rules filter output; bounded scan means
  restricted dialogs may reduce the returned count.
- Temp file: no.
- Automation: read-only — Telegram list order (pinned first), preserves unread
  state, hides Telegram service notification contents. Use
  `messages recent --entity <ref>` for one specific chat.
- Confirmation: not required (`read`).
- Typical errors: session unauthorized, unknown/disabled `--account`.


## Scenarios

### `accounts list` / `profile get` / `dialogs recent`

Request: «Покажи настроенные аккаунты и последние сообщения на аккаунте work.»

1. Read-only — run immediately, no `--dry-run`, no confirmation:

   ```bash
   telegram-assistant accounts list
   telegram-assistant --account work profile get
   telegram-assistant --account work dialogs recent --limit 10 --messages 3
   ```

2. Return safe metadata and previews verbatim without marking anything read.

### `accounts add` / `profile set-username`

Request: «Зарегистрируй аккаунт reserve_1 из локальной TData-папки и проверь профиль.»

1. Dry-run offline first:

   ```bash
   telegram-assistant accounts add \
     --id reserve_1 \
     --format tdata \
     --source /path/to/tdata \
     --dry-run
   ```

2. Present validated plan, confirm via `AskUserQuestion`, run without
   `--dry-run`, and verify:

   ```bash
   telegram-assistant --account reserve_1 profile get
   ```

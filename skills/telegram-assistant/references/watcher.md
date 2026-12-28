# `watcher` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, exit codes, and shared `--chat-name` vs
`--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md) apply here.
See `docs/accounts.md` (in the project repo) for watcher role configuration.

## Contents

- [Offline safety & event-order gotchas](#offline-safety--event-order-gotchas)
- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`watcher` / `status`](#watcher--status)
  - [`watcher` / `events`](#watcher--events)
  - [`watcher` / `ack`](#watcher--ack)
  - [`watcher` / `run`](#watcher--run)
- [Scenarios](#scenarios)
  - [`watcher status` / `events` / `ack`](#watcher-status--events--ack)

## Offline safety & event-order gotchas

- **Strictly offline (`local_only=True`):** `watcher status`, `watcher events`,
  and `watcher ack` read/write only the local SQLite database and **never open
  a Telethon `.session` connection**. They are completely safe to run while a
  `watcher run` daemon or HTTP service is active.
- **CRITICAL — `watcher events` sorts `ORDER BY id ASC` (oldest-first after cursor):**
  The SQL query is `WHERE ... AND id > ? ORDER BY id LIMIT ?` (default
  `--after 0`). Passing `--limit 20` without `--after` or `--since` returns
  the **first 20 matching events from the start of the journal**, NOT the 20
  newest! To read recent events or page forward, pass `--since <iso>` /
  `--after <last_id>` or track progress with `--consumer-id` + `watcher ack`
  (and note this caveat when reporting results to the human).
- **Search semantics (`--query` / `-q`):** uses SQLite FTS5 (`unicode61`
  tokenizer, case-insensitive) when `watcher.enable_fts: true`, otherwise falls
  back to SQL `LIKE` substring matching on payload JSON.
- **Exit code quirk:** unlike chat commands (which exit `3` on access denial),
  `watcher events` and `watcher ack` exit **`1`** on access-policy or value
  errors (`Conflicting account selectors` exits `2`).

## Extraction and flag rules

#### `watcher` / `status`

- Extract: optional global `--account <id>` (filters status to that account),
  optional `--config` (`-c`).
- Required flags: none.
- From config: reads persisted watcher status **strictly offline** from SQLite.
- Temp file: no.
- Automation: read-only — run immediately (including before online commands on
  an account that may have a running watcher daemon). No `--dry-run`.
- Confirmation: not required (`read`).
- Typical errors: database/config errors (surface verbatim).

#### `watcher` / `events`

- Extract: optional `--after <event_id>`, `--limit` (`1..1000`, default `100`),
  `--consumer-id <id>`, account selector (either global `--account <id>` OR
  `--account-id <id>` — do not pass conflicting values), `--chat-id <int>`
  (numeric only; `--entity` is NOT supported), `--topic-id <int>`,
  `--folder <name>`, `--kind` / `--kinds` (repeatable), `--since <iso>`,
  `--until <iso>`, `--include-duplicates`, `--query` (`-q`).
- Required flags: none.
- From config: strictly offline (`local_only=True`). Under restricted
  `telegram.access` policies, offline reads check cached/numeric rules; if a
  folder/name rule requires live resolution, `watcher events` fails cleanly
  with exit `1` rather than opening `.session`.
- Temp file: no.
- Automation: read-only — run immediately, no `--dry-run`. Remember `ASC`
  ordering: use `--since` / `--after` / `--consumer-id` when the human asks
  for *latest* events, or paginate to the tail.
- Confirmation: not required (`read`).
- Typical errors: `Conflicting account selectors` (exit 2), access-policy /
  validation errors (exit 1).

#### `watcher` / `ack`

- Extract: `--consumer-id <id>`, `--last-event-id <int>` (>= 0).
- Required flags: `--consumer-id` and `--last-event-id`.
- From config: persists the named consumer cursor in SQLite offline.
- Temp file: no.
- Automation: none — state-changing local cursor write (**no `--dry-run` flag**).
  Present consumer ID and `last_event_id`, confirm, then run.
- Confirmation: required (`write`, bucket 2).
- Typical errors: invalid consumer ID or negative event ID (exit 1).

#### `watcher` / `run`

- Extract: optional `--config` (`-c`). Do **not** pass global `--account`
  (watcher always runs the configured watcher role).
- Required flags: none (`watcher.enabled: true` and role must be set in config).
- From config: runs foreground collector until interrupted; stops automatically
  on configuration changes.
- Temp file: no.
- Automation: long-running foreground process (`destructive`, bucket 3).
  Confirm before starting; normally run by the human in a dedicated terminal
  or via service lifespan.
- Confirmation: required (`destructive`, bucket 3).
- Typical errors: `Watcher run uses the configured watcher role`,
  `Set watcher.enabled=true and configure its role first` (exit 2).


## Scenarios

### `watcher status` / `events` / `ack`

Request: «На аккаунте reserve_1 проверь статус watcher и найди события с текстом "оплата" по чату -1001234567890, не открывая Telegram-сессию.»

1. Read-only and strictly offline (`local_only=True`) — run immediately, no
   `--dry-run`, no confirmation:

   ```bash
   telegram-assistant --account reserve_1 watcher status
   telegram-assistant --account reserve_1 watcher events \
     --chat-id -1001234567890 \
     --query "оплата" \
     --limit 1000
   ```

2. Because `watcher events` returns rows in `id ASC` order (`id > after`),
   if a page returns 1000 rows, paginate forward with `--after <last_id>`
   until the final page (or narrow by `--since 2026-12-01T00:00:00Z`), then
   take the tail 20 entries when the human asked for the *latest* 20.
3. Only if the human explicitly asks to advance a consumer cursor, confirm
   and run:

   ```bash
   telegram-assistant watcher ack --consumer-id sync_worker --last-event-id 420
   ```

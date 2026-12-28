# `topics` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, `/tmp` rules, exit codes, and shared
`--chat-name` vs `--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md)
apply to every command here.

## Contents

- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`topics` / `list`](#topics--list)
  - [`topics` / `create`](#topics--create)
  - [`topics` / `bulk-create`](#topics--bulk-create)
  - [`topics` / `close`](#topics--close)
  - [`topics` / `open`](#topics--open)
  - [`topics` / `rename`](#topics--rename)
  - [`topics` / `edit`](#topics--edit)
  - [`topics` / `pin`](#topics--pin)
  - [`topics` / `delete`](#topics--delete)
  - [`topics` / `toggle-general`](#topics--toggle-general)
- [Scenarios](#scenarios)
  - [`topics create`](#topics-create)
  - [`topics bulk-create`](#topics-bulk-create)
  - [`topics close`](#topics-close)
  - [`topics open`](#topics-open)
  - [`topics rename`](#topics-rename)
  - [`topics list` / `edit` / `pin` / `delete` / `toggle-general`](#topics-list--edit--pin--delete--toggle-general)

## Extraction and flag rules

#### `topics` / `list`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--query` (`-q`), optional `--limit`.
- Required flags: exactly one chat reference.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: read-only — run immediately when the human asks «какие топики
  в чате X» or to disambiguate a topic before editing/closing. No `--dry-run`.
- Confirmation: not required (read-only, READ-gated).
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity must
  be supplied`, `access denied ...` (exit 3), entity not-found / ambiguous
  (exit 2).

#### `topics` / `create`

- Extract: `--topic-name`, chat reference (`--chat-name` / `--chat-id` / `--entity`),
  optional `--external-ref` (alias `--planfix-task-id`), optional `--message`.
- Required flags: `--topic-name` and exactly one of `--chat-name` /
  `--chat-id` / `--entity`.
- From config: `--folder-name` defaults to the configured chat folder
  when `--chat-name` is used.
- Temp file: no.
- Automation: prefer `--chat-name` + `--folder-name` over numeric chat
  ids when the human names a chat by title.
- Confirmation: required after dry-run.
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity must
  be supplied`, `topic create requires non-empty topic_name`,
  `AmbiguousTopicNameError`, folder lookup errors.

#### `topics` / `bulk-create`

- Extract: chat reference, list of topics (each: `topic_name`, optional
  `external_ref` (alias `planfix_task_id`), optional `message`).
- Required flags: chat reference and `--file`.
- From config: `--folder-name` default.
- Temp file: yes — write a CSV
  (`external_ref,topic_name,message`) or a JSON list to
  `/tmp/telegram-assistant-topics.csv` (or `.json`).
- Automation: dedupe rows locally before writing the file; still run
  `--dry-run` and rely on its `duplicate_topic_name_in_file` /
  `duplicate_external_ref_in_file` flags.
- Confirmation: required after dry-run. Show the row count and any
  warnings the dry-run reported.
- Typical errors: `--file is required (CSV or JSON)`, `--file path does
  not exist: ...`, per-row duplicate / already-exists warnings.

#### `topics` / `close`

- Extract: chat reference and topic reference (`--topic-name` or
  `--topic-id`), optional `--reason`.
- Required flags: exactly one of each pair.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: none — closing is destructive even though history is
  preserved.
- Confirmation: required after dry-run; the plan must call out
  `already_closed: true` if the dry-run reports it.
- Typical errors: `TopicNotFoundError`, `AmbiguousTopicNameError`,
  folder errors.

#### `topics` / `open`

- Extract: chat reference and topic reference (`--topic-name` or
  `--topic-id`), optional `--reason`.
- Required flags: exactly one of each pair.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: none — WRITE-gated state change (reopening a closed topic).
- Confirmation: required after dry-run; the plan must call out
  `already_open: true` if the dry-run reports it (real run is a no-op).
- Typical errors: `TopicNotFoundError`, `AmbiguousTopicNameError`,
  folder errors.

#### `topics` / `rename`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  topic reference (`--topic-id` or `--topic-name`), `--new-title` (the new
  topic title), optional `--reason`.
- Required flags: exactly one chat reference, exactly one of `--topic-id`
  / `--topic-name`, and `--new-title`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first
  (resolves chat + topic and validates without renaming), show the plan,
  wait for confirmation, then run without `--dry-run`. Map «переименуй
  топик "Старое" в чате X в "Новое"» → `--entity X --topic-name "Старое"
  --new-title "Новое"`. The operation is idempotent on the target title —
  replaying the same rename completes immediately; a different title is a
  fresh operation.
- Confirmation: required (bucket 2).
- Typical errors: `topic rename requires a non-empty --new-title`,
  `TopicNotFoundError`, `AmbiguousTopicNameError`,
  `TopicRenameNeedsReview` (FLOOD_WAIT — retry via `operations retry`),
  `TopicRenameFailed`, `access denied ...` (exit code 3), entity
  not-found / ambiguous (exit code 2).

#### `topics` / `edit`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--topic-id`, and at least one field to change: `--title`,
  `--icon-emoji-id`, `--closed`/`--open`, `--hidden`/`--show`.
- Required flags: exactly one chat reference, `--topic-id`, and at least one
  update field.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `topics list` first if
  the human only named the topic title and `--topic-id` is unknown.
- Confirmation: required after dry-run (bucket 2).
- Typical errors: `access denied ...` (exit 3), invalid `--topic-id`,
  entity not-found / ambiguous (exit 2).

#### `topics` / `pin`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--topic-id`, `--pinned` (default) or `--unpin`.
- Required flags: exactly one chat reference and `--topic-id`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first.
- Confirmation: required (bucket 2).
- Typical errors: `access denied ...` (exit 3), invalid `--topic-id`,
  Telegram pinned-topic limit reached.

#### `topics` / `delete`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--topic-id`, `--force` (live run only).
- Required flags: exactly one chat reference and `--topic-id` (plus `--force`
  on live run).
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — **DELETE-gated destructive operation** that permanently
  erases the topic and its entire message history. Run `topics list` first
  if needed to verify the exact topic title and ID, then run `--dry-run`
  (without `--force`). Add `--force` only after explicit human confirmation.
- Confirmation: required (bucket 3 — destructive). State clearly in the plan
  that all messages in the topic will be permanently deleted.
- Typical errors: `delete_topic permanently erases all topic history; pass
  force=True to proceed` (exit 2), `access denied ...` (exit 3 — lacks
  `delete` capability), invalid `--topic-id`, entity not-found (exit 2).

#### `topics` / `toggle-general`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--hidden` or `--show`.
- Required flags: exactly one chat reference and one of `--hidden` / `--show`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated toggle for the General topic (`topic_id=1`).
- Confirmation: required after dry-run (bucket 2).
- Typical errors: `access denied ...` (exit 3), chat is not a forum.


## Scenarios

### `topics create`

Request: «Создай топик "Документы" в чате Клиент / проект.»

1. Resource/action: `topics` / `create`.
2. Extracted: `--topic-name "Документы"`, `--chat-name "Клиент / проект"`.
   Folder defaults to `Planfix clients`.
3. Dry-run:

   ```bash
   telegram-assistant topics create \
     --topic-name "Документы" \
     --chat-name "Клиент / проект" \
     --dry-run
   ```

4. Show resolved chat id, planned actions (create topic, send first
   message). If `existing_topic_ids` is non-empty, surface the warning
   and ask the human whether to continue.
5. Wait for confirmation, then run without `--dry-run`.

### `topics bulk-create`

Request: «Заведи в чате Клиент / проект топики "Документы" и "Оплата".»

1. Resource/action: `topics` / `bulk-create`.
2. Prepare `/tmp/telegram-assistant-topics.csv`:

   ```csv
   external_ref,topic_name,message
   ,Документы,
   ,Оплата,
   ```

   Show the path and the contents in the plan.
3. Dry-run:

   ```bash
   telegram-assistant topics bulk-create \
     --chat-name "Клиент / проект" \
     --file /tmp/telegram-assistant-topics.csv \
     --dry-run
   ```

4. Show `items_count`, planned actions, and any warnings about
   duplicates or already-existing topic names.
5. Wait for confirmation, then re-run without `--dry-run`. Reuse the
   same `--operation-id` only if the human asks to resume a previous
   batch.

### `topics close`

Request: «Закрой топик "Документы" в чате Клиент / проект.»

1. Resource/action: `topics` / `close`.
2. Dry-run:

   ```bash
   telegram-assistant topics close \
     --chat-name "Клиент / проект" \
     --topic-name "Документы" \
     --dry-run
   ```

3. Show resolved `telegram_topic_id`, `already_closed`. If the topic is
   already closed, repeat that and ask the human whether they still
   want to run the no-op.
4. Otherwise wait for explicit confirmation and run without
   `--dry-run`.

### `topics open`

Request: «Открой топик "Документы" в чате Клиент / проект.»

1. Resource/action: `topics` / `open`.
2. Dry-run:

   ```bash
   telegram-assistant topics open \
     --chat-name "Клиент / проект" \
     --topic-name "Документы" \
     --dry-run
   ```

3. Show resolved `telegram_topic_id`, `already_open`. If the topic is
   already open, repeat that and ask the human whether they still
   want to run the no-op.
4. Otherwise wait for explicit confirmation and run without
   `--dry-run`.

### `topics rename`

Request: «Переименуй топик "Документы" в чате Клиент / проект в "Архив".»

1. Resource/action: `topics` / `rename`.
2. Dry-run:

   ```bash
   telegram-assistant topics rename \
     --chat-name "Клиент / проект" \
     --topic-name "Документы" \
     --new-title "Архив" \
     --dry-run
   ```

   Use `--topic-id <id>` instead of `--topic-name` when the human gives a
   numeric topic id.
3. Show resolved chat id, resolved `telegram_topic_id`, and the new
   title. If the topic name is ambiguous (`AmbiguousTopicNameError`) or
   not found (`TopicNotFoundError`), surface the message and ask.
4. Wait for explicit confirmation and run without `--dry-run`. On
   `needs_review` (FLOOD_WAIT) point the human at `operations retry`; do
   not auto-retry.

### `topics list` / `edit` / `pin` / `delete` / `toggle-general`

Request: «Закрепи топик 42 в чате Клиент / проект и скрой General.»

1. If the topic id is not given, run read-only `topics list`:

   ```bash
   telegram-assistant topics list --chat-name "Клиент / проект"
   ```

2. Dry-run each state change:

   ```bash
   telegram-assistant topics pin \
     --chat-name "Клиент / проект" \
     --topic-id 42 \
     --pinned \
     --dry-run
   telegram-assistant topics toggle-general \
     --chat-name "Клиент / проект" \
     --hidden \
     --dry-run
   ```

3. Present the plans, wait for explicit confirmation, and run without
   `--dry-run`. For `topics delete --topic-id 42 --dry-run`, explicitly
   warn that message history inside the topic is permanently erased, and add
   `--force` only on the confirmed live command.

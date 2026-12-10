# `topics` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, the 11-step
algorithm, protected accounts, `/tmp` rules and the shared `--entity` /
`telegram.access` rules in [SKILL.md](../SKILL.md) apply to every command here.

## Extraction and flag rules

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


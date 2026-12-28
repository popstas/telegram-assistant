# `folders` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, `/tmp` rules, exit codes, and shared
`--chat-name` vs `--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md)
apply to every command here.

## Contents

- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`folders` / `inspect`](#folders--inspect)
  - [`folders` / `unread`](#folders--unread)
  - [`folders` / `add-chat`](#folders--add-chat)
  - [`folders` / `remove-chat`](#folders--remove-chat)
- [Scenarios](#scenarios)
  - [`folders inspect`](#folders-inspect)
  - [`folders unread`](#folders-unread)
  - [`folders add-chat`](#folders-add-chat)
  - [`folders remove-chat`](#folders-remove-chat)

## Extraction and flag rules

#### `folders` / `inspect`

- Extract: optional `--folder-name` (or `--folder-id`).
- Required flags: none — defaults to the configured chat folder.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: run immediately when the human asks "what chats are in
  folder X" or to disambiguate a chat lookup.
- Confirmation: not required (read-only).
- Typical errors: `FolderError` messages (folder missing, etc.).

#### `folders` / `unread`

- Extract: optional `--folder-name` (or `--folder-id`).
- Required flags: none — defaults to the configured chat folder.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: read-only, **CLI-only** (no HTTP/MCP). Run immediately when the
  human asks how many unread chats exist in a folder; marks nothing read.
- Confirmation: not required (read-only).
- Typical errors: unknown folder / id mismatch (exit 2).

#### `folders` / `add-chat`

- Extract: chat reference (`--chat-name` / `--chat-id` / `--entity`), optional
  `--folder-name`.
- Required flags: exactly one of `--chat-name` / `--chat-id` / `--entity`.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: none beyond defaulting the folder name.
- Confirmation: required after dry-run; if the dry-run reports
  `already_in_folder: true`, restate that to the human and skip the
  real run unless they insist.
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity must
  be supplied`, `FolderError`.

#### `folders` / `remove-chat`

- Extract: chat reference (`--chat-name` / `--chat-id` / `--entity`),
  optional `--folder-name`.
- Required flags: exactly one of `--chat-name` / `--chat-id` / `--entity`.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: none beyond defaulting the folder name.
- Confirmation: required after dry-run; if the dry-run reports
  `already_absent: true`, restate that to the human and skip the real run
  unless they insist.
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity must
  be supplied`, `FolderError`.


## Scenarios

### `folders inspect`

Request: «Покажи чаты в папке Planfix clients.»

1. Resource/action: `folders` / `inspect`. No dry-run, no confirmation.
2. Run:

   ```bash
   telegram-assistant folders inspect \
     --folder-name "Planfix clients"
   ```

3. Return the list of chats verbatim.

### `folders unread`

Request: «Сколько непрочитанных чатов в папке Planfix clients?»

1. Resource/action: `folders` / `unread`. Read-only: no dry-run, no
   confirmation. CLI-only — there is no HTTP endpoint or MCP tool.
2. Run:

   ```bash
   telegram-assistant folders unread --folder-name "Planfix clients"
   ```

3. Answer with `unread_chats`. A chat counts when its dialog has
   `unread_count > 0` **or** the manual "mark as unread" flag
   (`unread_mark`); archived chats of the folder count too
   (`archived: true`). `chats[]` lists every folder chat for a cross-check;
   `unread_count: null` means Telegram has no dialog for that chat (never
   counted). The chat set is the folder's explicit chats, exactly as in
   `folders inspect` — rule flags like "all contacts" are not expanded.
   Nothing is marked read. Unknown folder / id mismatch → exit 2.

### `folders add-chat`

Request: «Перенеси чат Клиент / проект в папку Planfix clients.»

1. Resource/action: `folders` / `add-chat`.
2. Dry-run:

   ```bash
   telegram-assistant folders add-chat \
     --folder-name "Planfix clients" \
     --chat-name "Клиент / проект" \
     --dry-run
   ```

3. Show `folder_id`, resolved chat, and `already_in_folder`. If the
   chat is already there, restate that and skip the real run unless
   the human insists.
4. Otherwise wait for confirmation, then run without `--dry-run`.

### `folders remove-chat`

Request: «Убери чат Клиент / проект из папки Planfix clients.»

1. Resource/action: `folders` / `remove-chat`.
2. Dry-run:

   ```bash
   telegram-assistant folders remove-chat \
     --folder-name "Planfix clients" \
     --chat-name "Клиент / проект" \
     --dry-run
   ```

3. Show `folder_id`, resolved chat, and `already_absent`. If the chat is
   not in the folder, restate that and skip the real run unless the human
   insists.
4. Otherwise wait for confirmation, then run without `--dry-run`.

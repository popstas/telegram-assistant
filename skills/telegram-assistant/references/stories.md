# `stories` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, `/tmp` rules, exit codes, and shared
`--chat-name` vs `--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md)
apply to every command here.

## Contents

- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`stories` / `list`](#stories--list)
  - [`stories` / `send`](#stories--send)
  - [`stories` / `delete`](#stories--delete)
- [Scenarios](#scenarios)
  - [`stories send`](#stories-send)

## Extraction and flag rules

#### `stories` / `list`

- Extract: optional `--chat-id` or `--entity` (omit both for the selected account's own stories).
- Required flags: none.
- Automation: read-only (`READ`-gated when targeting a chat/channel).
- Confirmation: not required (`read`).

#### `stories` / `send`

- Extract: `--file` (local photo or video), optional `--caption`, `--privacy` (`all` | `contacts` | `close_friends`, default `all`), `--pinned`, `--noforwards`, `--period` (`21600`, `43200`, `86400`, `172800` seconds), optional `--chat-id` or `--entity` (omit for self).
- Required flags: `--file`.
- Automation: `WRITE`-gated when targeting a channel; run `--dry-run` first.
- Confirmation: required after `--dry-run`.

#### `stories` / `delete`

- Extract: repeatable `--story-id`, optional `--chat-id` or `--entity` (omit for self).
- Required flags: at least one `--story-id`.
- Automation: destructive (`DELETE`-gated when targeting a channel); run `--dry-run` first.
- Confirmation: required after `--dry-run`.

## Scenarios

### `stories send`

Request: «Выложи сторис на рабочем аккаунте из `/tmp/promo.jpg` для контактов на 24 часа.»

1. Validate with `--dry-run`:

   ```bash
   telegram-assistant --account work stories send \
     --file /tmp/promo.jpg \
     --privacy contacts \
     --period 86400 \
     --dry-run
   ```

2. Confirm with the human, then run without `--dry-run`.

# `groups` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, `/tmp` rules, exit codes, and shared
`--chat-name` vs `--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md)
apply to every command here.

## Contents

- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`groups` / `create`](#groups--create)
  - [`groups` / `set-layout`](#groups--set-layout)
  - [`groups` / `get-layout`](#groups--get-layout)
  - [`groups` / `rename`](#groups--rename)
  - [`groups` / `backfill-admins`](#groups--backfill-admins)
  - [`groups` / `backfill-bots`](#groups--backfill-bots)
- [Scenarios](#scenarios)
  - [`groups create`](#groups-create)
  - [`groups set-layout`](#groups-set-layout)
  - [`groups get-layout`](#groups-get-layout)
  - [`groups rename`](#groups-rename)
  - [`groups backfill-admins` / `groups backfill-bots`](#groups-backfill-admins--groups-backfill-bots)

## Extraction and flag rules

#### `groups` / `create`

- Extract: `--title` (or `--external-ref`), `--admin` and `--member`
  lists (`--manager` is an alias for `--member` — same regular-member
  role, just a separate bucket), optional `--contact "<phone>|<name>"`
  entries (repeatable) for users only reachable by phone, optional
  `--about`, optional `--reserve-admin` / `--reserve-member` / `--no-reserve`,
  optional `--no-invite-link`, `--no-topics`, `--skip-folder`,
  optional `--invite-only` / `--no-invite-only` (anti-ban mode: skip direct
  phone imports/invites and rely on invite links), optional
  `--topics-layout` (`list` or `tabs`) when the human names how topics
  should open. `--external-ref` is the generic idempotency anchor;
  `--planfix-task-id` is a backward-compat alias that maps onto it.
- Required flags: at least one of `--title` or `--external-ref`
  (`--planfix-task-id`).
- From config: `--folder-name` defaults to
  `telegram.default_chat_folder.folder_name`; reserve admins/members
  come from `telegram.reserve_admins` / `telegram.reserve_members`;
  `--topics-layout` defaults to `telegram.defaults.topics_layout`;
  members get `telegram.defaults.default_member_permissions` (create
  topics / pin messages). When the Planfix plugin is enabled
  (`plugins.planfix.enabled: true`), the effective Telegram title also
  gets `plugins.planfix.group_title_postfix` appended (the idempotency
  key stays on the raw title), and `plugins.planfix.cleanup_messages`
  (opt-in, default off) removes the bot's welcome, the `/task` command,
  and the bot's reply after creation — surface the effective title in
  the plan so the postfix is visible.
- Temp file: no — admins and members go on the command line as repeated
  `--admin @employee_username` / `--member @member_username` flags;
  phone contacts as repeated `--contact "<phone>|<name>"`.
- Automation: include `--external-ref` (or the `--planfix-task-id`
  alias) when the human gives one; with the Planfix plugin enabled the
  dry-run plan shows whether `@planfix_bot` is among planned members so
  the `/task <id>` service message will actually fire, the
  `effective_title` (raw title + postfix), and the resolved
  `topics_layout`. For `--contact`, the phone is normalised (dirty
  formats like `89222222222`, `+7-922-222-22-22`, and `t.me` phone
  links all collapse to `+<digits>`); the dry-run plan shows the
  canonical phone. Each contact is imported into the technical account's
  Telegram contacts (unless `--invite-only` / `invite_only` config is active)
  and then added as a regular member — a phone with no Telegram account is
  recorded in `skipped`/`contacts_imported` and the group is still created.
- Confirmation: required after dry-run.
- Typical errors: `group create requires external_ref or non-empty
  title`, `invalid --contact ...: expected "<phone>|<name>"`,
  `invalid phone reference: ...` (un-normalisable phone), folder errors
  from `resolve_folder`, `GroupCreateFailed`, `GroupCreateNeedsReview`,
  `InviteOnlyViolationError`, `PeerFloodAccountError`.

#### `groups` / `set-layout`

- Extract: `--chat-id` (numeric supergroup id) and `--layout` when the
  human names one (`list` or `tabs`).
- Required flags: `--chat-id`.
- From config: `--layout` defaults to `telegram.defaults.topics_layout`
  when the human does not name a target layout. The agent surfaces the
  effective layout in the plan so the human can override it.
- Temp file: no.
- Automation: trigger on requests like «переключи топики чата X на
  tabs/list» or «сделай в чате X вкладки/список». Always treat this as
  a single-object state change. The operation is idempotent — replaying
  the same layout completes immediately.
- Confirmation: required after dry-run.
- Typical errors: `invalid --layout 'grid': expected 'list' or 'tabs'`
  (CLI exit code 2), `GroupLayoutSetNeedsReview` (FLOOD_WAIT — retry via
  `operations retry`), `GroupLayoutSetFailed` (Telethon error captured
  on the operation row, e.g. chat is not a forum, missing admin rights).

#### `groups` / `get-layout`

- Extract: `--chat-id`.
- Required flags: `--chat-id`.
- From config: none.
- Temp file: no.
- Automation: read-only, run immediately when the human asks «какой
  layout у чата X» / «как сейчас отображаются топики в X». No `--dry-run`.
- Confirmation: not required (read-only).
- Typical errors: `groups get-layout failed: ...` (chat not found, chat
  is not a forum, session not authorized) — surface verbatim and stop.

#### `groups` / `rename`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--new-title` (the new group title), optional `--reason`.
- Required flags: exactly one chat reference and `--new-title`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change (supports both
  supergroups/channels via `channels.EditTitleRequest` and legacy `basic_group`
  chats via `messages.EditChatTitleRequest`). Run `--dry-run` first (resolves
  + validates without renaming), show the plan,
  wait for confirmation, then run without `--dry-run`. Map «переименуй чат X в
  "Новое название"» → `--entity X --new-title "Новое название"`. The
  operation is idempotent on the target title — replaying the same rename
  completes immediately; a different title is a fresh operation.
- Confirmation: required (bucket 2).
- Typical errors: `group rename requires a non-empty --new-title`,
  `GroupRenameNeedsReview` (FLOOD_WAIT — retry via `operations retry`),
  `GroupRenameFailed` (Telethon error captured on the operation row),
  `access denied ...` (exit code 3), entity not-found / ambiguous (exit
  code 2).

#### `groups` / `backfill-admins`

- Extract: optional `--chat-id` (repeatable; defaults to all stored groups),
  optional `--reserve-admin` (repeatable), optional `--rank`,
  `--step-delay`, `--group-delay`.
- Required flags: none when `telegram.reserve_admins` is configured;
  otherwise at least one `--reserve-admin`.
- From config: reserve admins default from `telegram.reserve_admins`; pacing
  delays from safety defaults.
- Temp file: no.
- Automation: bulk operation — ensures configured reserve pool admins are
  present and promoted with `add_admins=True` across groups. Always run
  `--dry-run` first and show the target group count and reserve admin list.
- Confirmation: required (bucket 3 — bulk).
- Typical errors: no reserve admins configured, `PeerFloodAccountError`
  (aborts immediately and quarantines account), `access denied ...` (exit 3).

#### `groups` / `backfill-bots`

- Extract: optional `--chat-id` (repeatable; defaults to stored groups),
  optional `--reserve-bot` (repeatable, e.g. `@planfix_bot`), optional
  `--as-admin`, `--rank`, `--step-delay`, `--group-delay`.
- Required flags: none when reserve bots are configured; otherwise at least
  one `--reserve-bot`.
- From config: reserve bots/members default from config (`telegram.reserve_members`).
- Temp file: no.
- Automation: bulk operation — ensures configured bots are present (and
  optionally promoted with `--as-admin`) across groups. Always run
  `--dry-run` first and show the group count and bot list.
- Confirmation: required (bucket 3 — bulk).
- Typical errors: no bots supplied/configured, `PeerFloodAccountError`,
  `access denied ...` (exit 3).


## Scenarios

### `groups create`

Request: «Создай группу для клиента Клиент / проект, задача 123456,
менеджер @manager_username, в работе @employee_username и
@member_username.»

1. Resource/action: `groups` / `create`.
2. Extracted: title `Клиент / проект`, `--planfix-task-id 123456`,
   `--admin @manager_username`, `--member @employee_username`,
   `--member @member_username`. Folder defaults to the configured
   `Planfix clients`. Add `--topics-layout tabs` only if the human asks
   for tabs; otherwise the configured `topics_layout` default applies.
3. Skip `health` unless a problem surfaces (don't probe when nothing is wrong).
4. Dry-run:

   ```bash
   telegram-assistant groups create \
     --title "Клиент / проект" \
     --planfix-task-id 123456 \
     --admin @manager_username \
     --member @employee_username \
     --member @member_username \
     --dry-run
   ```

5. Show plan: title and `effective_title` (raw title + configured
   postfix), folder (`Planfix clients`), resolved `topics_layout`,
   admins, members, reserve accounts from `resolved`, and
   `planned_actions` (create group, set default member permissions,
   set topics layout, add each member, promote each admin, create
   invite link, place into folder, send `/task 123456` if
   `@planfix_bot` is in planned members, clean up service messages).
6. Wait for «да» / «выполни». Re-run the same command without
   `--dry-run`.

### `groups set-layout`

Request: «Переключи топики чата -1001234567890 на tabs.»

1. Resource/action: `groups` / `set-layout`.
2. Extracted: `--chat-id -1001234567890`, `--layout tabs`. If the human
   does not name a layout, fall back to
   `telegram.defaults.topics_layout` and surface that choice in the plan.
3. Skip `health` unless a problem surfaces (don't probe when nothing is wrong).
4. Dry-run:

   ```bash
   telegram-assistant groups set-layout \
     --chat-id -1001234567890 \
     --layout tabs \
     --dry-run
   ```

5. Show resolved chat id, target layout, layout source
   (`cli` vs `config`), and the single planned action
   (`set topics layout to 'tabs' for chat -1001234567890`).
6. Wait for «да» / «выполни», then re-run the same command without
   `--dry-run`. On `needs_review` (FLOOD_WAIT) point the human at
   `operations retry`; do not auto-retry.

### `groups get-layout`

Request: «Какой layout у чата -1001234567890?»

1. Resource/action: `groups` / `get-layout`. No dry-run, no
   confirmation.
2. Run:

   ```bash
   telegram-assistant groups get-layout \
     --chat-id -1001234567890
   ```

3. Return the single-word output (`list` or `tabs`) verbatim. If the
   CLI exits non-zero, surface the message and stop.

### `groups rename`

Request: «Переименуй чат Клиент / проект в "Клиент / проект (архив)".»

1. Resource/action: `groups` / `rename`.
2. Extracted: `--chat-name "Клиент / проект"`,
   `--new-title "Клиент / проект (архив)"`. Folder defaults to the
   configured chat folder for the `--chat-name` lookup.
3. Skip `health` unless a problem surfaces (don't probe when nothing is wrong).
4. Dry-run:

   ```bash
   telegram-assistant groups rename \
     --chat-name "Клиент / проект" \
     --new-title "Клиент / проект (архив)" \
     --dry-run
   ```

5. Show resolved chat id, the new title, and the single planned action
   (`rename chat <id> to '<new title>'`).
6. Wait for «да» / «выполни», then re-run the same command without
   `--dry-run`. On `needs_review` (FLOOD_WAIT) point the human at
   `operations retry`; do not auto-retry.

### `groups backfill-admins` / `groups backfill-bots`

Request: «Проверь, что @manager_username есть админом во всех группах, и докинь @planfix_bot куда не хватает.»

1. Resource/action: `groups` / `backfill-admins` (or `groups` / `backfill-bots`).
2. Dry-run first:

   ```bash
   telegram-assistant groups backfill-admins \
     --reserve-admin @manager_username \
     --dry-run
   ```

   ```bash
   telegram-assistant groups backfill-bots \
     --reserve-bot @planfix_bot \
     --as-admin \
     --dry-run
   ```

3. Show how many groups will be processed, which reserve accounts/bots are
   targeted, and any pacing delays.
4. Wait for explicit confirmation, then re-run without `--dry-run`.

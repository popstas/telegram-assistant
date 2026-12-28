# `bots` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, exit codes, and shared `--chat-name` vs
`--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md) apply here.

## Contents

- [Default admin rights & least-privilege warning](#default-admin-rights--least-privilege-warning)
- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`bots` / `add`](#bots--add)
  - [`bots` / `bind`](#bots--bind)
- [Scenarios](#scenarios)
  - [`bots add` (least-privilege admin)](#bots-add-least-privilege-admin)
  - [`bots bind` (after `bots add`)](#bots-bind-after-bots-add)

## Default admin rights & least-privilege warning

When `--as-admin` is passed to `bots add`, Telegram receives a complete
`ChatAdminRights` object. **4 flags default to `True`** (and 15 default to `False`,
including `--change-info`, `--delete-messages`, `--manage-call`, and `--other`):

| Default `True` (pass `--no-*` to revoke!) | Default `False` |
|---|---|
| `--ban-users`, `--invite-users`, `--pin-messages`, `--manage-topics` | `--change-info`, `--post-messages`, `--edit-messages`, `--delete-messages`, `--manage-call`, `--add-admins`, `--anonymous`, `--other`, `--post-stories`, `--edit-stories`, `--delete-stories`, `--manage-direct-messages`, `--manage-ranks`, `--manage-linked-peers`, `--manage-welcome-messages` |

- Default `--rank`: `'bot'` (omit `--rank` unless the human asks for a custom
  title, or show the default `'bot'` in the plan).
- **CRITICAL (least privilege):** if the human asks for ONLY specific rights
  (e.g. «только управление топиками и приглашения, без бана и закрепления»), you
  **must explicitly pass `--no-*` for every unwanted default-`True` flag**
  (`--no-ban-users --no-pin-messages`). Otherwise the bot silently receives ban/pin rights.
- **Group-type compatibility:** `bots add` supports **both supergroups/channels**
  (`channels.InviteToChannelRequest` / `channels.EditAdminRequest`) and legacy
  **`basic_group`** chats (`messages.AddChatUserRequest` / boolean
  `messages.EditChatAdminRequest` without granular `ChatAdminRights`).

## Extraction and flag rules

#### `bots` / `add`

- Extract: `--bot <ref>` (bot `@username` or numeric `user_id`; phone numbers
  rejected), chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id` (for `--chat-name`), optional
  `--start-param <payload>` (uses `messages.StartBotRequest` instead of
  `channels.InviteToChannelRequest`), optional `--as-admin` with explicit
  granular rights flags (`--change-info`/`--no-change-info`,
  `--post-messages`/`--no-post-messages`, `--edit-messages`/`--no-edit-messages`,
  `--delete-messages`/`--no-delete-messages`, `--ban-users`/`--no-ban-users`,
  `--invite-users`/`--no-invite-users`, `--pin-messages`/`--no-pin-messages`,
  `--manage-topics`/`--no-manage-topics`, `--manage-call`/`--no-manage-call`,
  `--add-admins`/`--no-add-admins`, `--anonymous`/`--no-anonymous`,
  `--other`/`--no-other`, `--post-stories`/`--no-post-stories`,
  `--edit-stories`/`--no-edit-stories`, `--delete-stories`/`--no-delete-stories`,
  `--manage-direct-messages`/`--no-manage-direct-messages`,
  `--manage-ranks`/`--no-manage-ranks`,
  `--manage-linked-peers`/`--no-manage-linked-peers`,
  `--manage-welcome-messages`/`--no-manage-welcome-messages`), optional `--rank`,
  optional `--invite-only`/`--no-invite-only`.
- Required flags: `--bot` and exactly one chat reference.
- From config: `--folder-name` default when resolving `--chat-name`;
  `telegram.invite_only` default. Under `invite_only`, verified bots
  (`is_bot=True`) are still allowed, whereas non-bot accounts outside
  configured reserves fail with `InviteOnlyViolationError`.
- Temp file: no.
- Automation: none — WRITE-gated. Verifies `is_bot == True` before adding.
  **Idempotent if already present:** catches `MemberAlreadyPresentError`
  (`already_present: true`, `added: false`) and still applies `promote_admin`
  when `--as-admin` is set. Run `--dry-run` first and show the full rights
  matrix from dry-run output in the plan.
- Confirmation: required (`write`, bucket 2).
- Typical errors: `target account ... is not a bot (is_bot=False)` (exit 2),
  `InviteOnlyViolationError`, `MemberPrivacyError` (bot disallows group joins),
  caller lacks `add_admins` when `--as-admin` is set, `access denied ...`
  (exit 3), `PeerFloodAccountError`.

#### `bots` / `bind`

- Extract: `--command <slash_command>` (e.g. `/task 123456`), chat reference
  (`--chat-id` / `--chat-name` / `--entity`), optional `--folder-name` /
  `--folder-id`, optional topic reference (`--topic-id` or `--topic-name`),
  optional `--bot <ref>` (filter replies to this bot), optional
  `--wait-seconds` (default `5.0`), optional `--cleanup` (default `False` —
  deletes ONLY the sent command message and the matched bot reply, not
  unrelated service messages like join/TTL notices), `--cleanup-delay`
  (default `0.0`s), `--cleanup-jitter` (`[0.0, 1.0)`, default `0.0`).
- Required flags: `--command` and exactly one chat reference.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — **WRITE-gated** (`AccessLevel.WRITE`; `--cleanup` does
  not require a separate `delete` rule in `telegram.access`, though the
  account needs Telegram chat rights to delete the bot's reply; a cleanup
  delete failure is recorded in `skipped` without rolling back the bind).
  When chained with `bots add`, execute `bots add` first so the bot is in the
  chat before `bots bind` sends the command. Run `--dry-run` first.
- Confirmation: required (`write`, bucket 2).
- Typical errors: `access denied ...` (exit 3), `TopicNotFoundError` /
  `AmbiguousTopicNameError`, bot did not reply within `--wait-seconds`,
  bot returned an error reply (`detect_bot_reply_error`).


## Scenarios

### `bots add` (least-privilege admin)

Request: «Добавь @planfix_bot в чат Клиент / проект админом только с правами на топики и приглашения, без бана, удаления и прочего.»

1. Resource/action: `bots` / `add`.
2. Dry-run (explicitly disabling every unwanted default-`True` flag):

   ```bash
   telegram-assistant bots add \
     --bot @planfix_bot \
     --chat-name "Клиент / проект" \
     --folder-name "Planfix clients" \
     --as-admin \
     --manage-topics \
     --invite-users \
     --no-change-info \
     --no-post-messages \
     --no-edit-messages \
     --no-delete-messages \
     --no-ban-users \
     --no-pin-messages \
     --no-manage-call \
     --no-add-admins \
     --no-anonymous \
     --no-other \
     --dry-run
   ```

3. Show resolved chat, bot identity, and confirm from dry-run JSON that only
   `manage_topics: true` and `invite_users: true` are enabled while all other
   rights are `false`.
4. Confirm via `AskUserQuestion`, then re-run without `--dry-run`.

### `bots bind` (after `bots add`)

Request: «Привяжи топик "Документы" в чате Клиент / проект к задаче 123456 через @planfix_bot и убери сервисные сообщения.»

1. Resource/action: `bots` / `bind`. If `bots add` is in the same request,
   note in the plan that `bots bind` runs strictly **after** `bots add`.
2. Dry-run:

   ```bash
   telegram-assistant bots bind \
     --chat-name "Клиент / проект" \
     --folder-name "Planfix clients" \
     --topic-name "Документы" \
     --bot @planfix_bot \
     --command "/task 123456" \
     --cleanup \
     --dry-run
   ```

3. Show resolved chat, topic, command, `--bot`, and note that `--cleanup`
   deletes the `/task` command and the bot's reply.
4. Confirm via `AskUserQuestion`, then re-run without `--dry-run`.

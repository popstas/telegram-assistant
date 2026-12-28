# `members` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, `/tmp` rules, exit codes, and shared
`--chat-name` vs `--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md)
apply to every command here.

## Contents

- [Group-type compatibility & flag defaults](#group-type-compatibility--flag-defaults)
- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`members` / `bulk-add`](#members--bulk-add)
  - [`members` / `bulk-remove`](#members--bulk-remove)
  - [`members` / `promote`](#members--promote)
  - [`members` / `demote`](#members--demote)
  - [`members` / `set-rank`](#members--set-rank)
  - [`members` / `restrict`](#members--restrict)
  - [`members` / `unban`](#members--unban)
  - [`members` / `list`](#members--list)
- [Scenarios](#scenarios)
  - [`members bulk-add`](#members-bulk-add)
  - [`members bulk-remove`](#members-bulk-remove)
  - [`members promote` / `demote`](#members-promote--demote)
  - [`members restrict` / `unban`](#members-restrict--unban)
  - [`members list`](#members-list)

## Group-type compatibility & flag defaults

- **Basic groups (`kind: "basic_group"`):**
  - Supported via `messages.*` fallbacks: `members list` (`GetFullChatRequest`),
    `members bulk-add` (`AddChatUserRequest`, `fwd_limit=50`),
    `members bulk-remove` (`DeleteChatUserRequest`), `members promote`/`demote`
    (`EditChatAdminRequest` — boolean admin only; granular `ChatAdminRights` do
    not exist on basic groups), and `members set-rank`
    (`EditChatParticipantRankRequest`).
  - **Supergroups/channels only**: `members restrict` and `members unban`
    reject `basic_group` with an explicit error advising
    `chats migrate-to-supergroup` first.
- **`members promote` defaults (CRITICAL — 8 flags default to `True`):**
  - Default `True`: `--change-info`, `--delete-messages`, `--ban-users`,
    `--invite-users`, `--pin-messages`, `--manage-topics`, `--manage-call`,
    `--other`.
  - Default `False`: `--post-messages`, `--edit-messages`, `--add-admins`,
    `--anonymous`, `--post-stories`, `--edit-stories`, `--delete-stories`,
    `--manage-direct-messages`, `--manage-ranks`, `--manage-linked-peers`,
    `--manage-welcome-messages`.
  - Default `--rank`: `'admin'`.
  - Always pass explicit `--no-*` for any right you do NOT want to grant;
    `promote` writes the full `ChatAdminRights` mask (it does not patch prior
    admin rights).
- **`members restrict` defaults (CRITICAL — original 8 flags default to `True`, 7 granular Layer 152+ flags inherit from `--restrict-messages`/`--restrict-media`, 7 other flags default to `False`):**
  - Default `True` (full mute): `--restrict-messages`/`--allow-messages`,
    `--restrict-media`/`--allow-media`, `--restrict-stickers`/`--allow-stickers`,
    `--restrict-gifs`/`--allow-gifs`, `--restrict-games`/`--allow-games`,
    `--restrict-inline`/`--allow-inline`, `--restrict-links`/`--allow-links`,
    `--restrict-polls`/`--allow-polls`. Note the shorter names compared to
    `chats default-rights` (`--allow-messages`, not `--allow-send-messages`).
  - Default `None` (inherited when unset; explicit `--restrict-*`/`--allow-*` overrides):
    - `--restrict-plain`/`--allow-plain` inherits `--restrict-messages`/`--allow-messages`
    - `--restrict-photos`/`--allow-photos`, `--restrict-videos`/`--allow-videos`,
      `--restrict-roundvideos`/`--allow-roundvideos`, `--restrict-audios`/`--allow-audios`,
      `--restrict-voices`/`--allow-voices`, `--restrict-docs`/`--allow-docs` inherit
      `--restrict-media`/`--allow-media`
  - Default `False` (pass `--restrict-*` to block): `--restrict-change-info`,
    `--restrict-invite-users`, `--restrict-pin-messages`,
    `--restrict-manage-topics`, `--restrict-edit-rank`,
    `--restrict-reactions`, `--restrict-manage-linked-peers`.
  - To restrict only a subset (e.g. stickers only), explicitly pass `--allow-*`
    for every default-`True` capability that should remain allowed (passing
    `--allow-messages` and `--allow-media` also allows plain text and granular
    media types unless explicitly restricted).
  - On remote HTTP (`POST /telegram/members/restrict`) and MCP
    (`telegram_members_restrict`), all 22 permission fields use the
    `restrict_*` prefix (`restrict_send_messages`, `restrict_send_media`,
    `restrict_send_stickers`, `restrict_send_gifs`, `restrict_send_games`,
    `restrict_send_inline`, `restrict_embed_links`, `restrict_send_polls`,
    `restrict_change_info`, `restrict_invite_users`, `restrict_pin_messages`,
    `restrict_manage_topics`, `restrict_send_photos`, `restrict_send_videos`,
    `restrict_send_roundvideos`, `restrict_send_audios`,
    `restrict_send_voices`, `restrict_send_docs`, `restrict_send_plain`,
    `restrict_edit_rank`, `restrict_send_reactions`,
    `restrict_manage_linked_peers`) with the same `True = restrict / False = allow`
    polarity.

## Extraction and flag rules

#### `members` / `bulk-add`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, users (with role), optional
  `--operation-id`.
- Required flags: chat reference, and at least one of `--file`,
  `--user`, `--admin`.
- From config: `--folder-name` default.
- Temp file: yes when there are several users — write CSV (`user,role`)
  or JSON to `/tmp/telegram-assistant-users.csv` (or `%TEMP%\telegram-assistant\`
  on native Windows). Inline `--user`/`--admin` flags are fine for one or two entries.
- Automation: build the file from the request; pass `--admin` for
  managers/leads, `--user` for everyone else.
- Confirmation: required after dry-run (`destructive`, bucket 3); the plan
  must list users that are already in the chat and users the dry-run says
  cannot be added.
- Typical errors: `no users supplied: use --file, --user, or --admin`,
  role validation errors, `BulkMemberAddNeedsReview` for users that need
  manual handling, `PeerFloodAccountError` (**stop immediately, account is
  quarantined — never retry `bulk-add` or `operations retry`; offer
  `invites primary` / `invites create` instead**), `InviteOnlyViolationError`.

#### `members` / `bulk-remove`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, list of users, optional `--mode`
  (`ban_unban` = kick, **default**; `ban` = permanent blacklist).
- Required flags: chat reference and at least one of `--file`/`--user`;
  the real run requires `--yes` (and `--force` ONLY when the human explicitly
  approves touching named protected accounts after seeing the dry-run plan).
- From config: `--folder-name` default; protected users come from
  `telegram.reserve_admins`, `telegram.reserve_members`, and hard-coded
  `@planfix_bot`.
- Temp file: yes for multi-user removals — `/tmp/telegram-assistant-users.csv`
  (single `user` column or one user per line; or JSON list of user strings).
- Automation: always run `--dry-run` first **without `--yes` and without
  `--force`**, even for a single user. If dry-run warnings name a protected
  account, stop, name it verbatim, and ask whether to proceed with `--force`.
- Confirmation: required after dry-run (`destructive`, bucket 3), listing
  every user the dry-run would touch and the effective `--mode`.
- Typical errors: `refusing to remove without --yes (or use --dry-run
  to preview)`, protected-account refusals (`force=True is required`),
  `BulkMemberRemoveNeedsReview`.

#### `members` / `promote`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, `--user`, optional `--rank`
  (default `'admin'`), granular `ChatAdminRights` booleans (see defaults
  table above: 8 flags default `True`, 4 default `False`), and optional
  `--force` (only after post-dry-run human approval for a protected account).
- Required flags: exactly one chat reference and `--user`.
- From config: `--folder-name` default when resolving `--chat-name`; protected
  accounts set.
- Temp file: no.
- Automation: none — WRITE-gated admin promotion (supergroups/channels use
  granular `EditAdminRequest`; `basic_group` falls back to boolean
  `EditChatAdminRequest`). Omit `--force` in `--dry-run`; dry-run warns if the
  user is protected and prints the complete rights matrix and `--rank`.
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: protected-account refusal without `--force`,
  `access denied ...` (exit 3), caller lacks `add_admins`
  right, user is not a member of the group, entity not-found (exit 2).

#### `members` / `demote`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, `--user`, optional `--rank`
  (default `""`), optional `--force` (only after post-dry-run human approval
  for a protected account).
- Required flags: exactly one chat reference and `--user`.
- From config: `--folder-name` default; protected accounts set.
- Temp file: no.
- Automation: none — revokes all admin privileges without kicking (supports
  both supergroups/channels and `basic_group`). Omit `--force` in `--dry-run`;
  dry-run warns if the user is protected.
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: protected-account refusal without `--force`,
  `access denied ...` (exit 3), entity not-found (exit 2).

#### `members` / `set-rank`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, `--user`, `--rank` (custom
  participant title; empty string `""` clears it), optional `--force` (only
  after post-dry-run approval for a protected account).
- Required flags: exactly one chat reference, `--user`, and `--rank`.
- From config: `--folder-name` default; protected accounts set.
- Temp file: no.
- Automation: none — WRITE-gated participant rank update
  (`EditChatParticipantRankRequest`, works on both supergroups and basic
  groups). Omit `--force` in `--dry-run`.
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: protected-account refusal without `--force`, caller lacks
  `manage_ranks` / admin rights, `access denied ...` (exit 3), entity not-found
  (exit 2).

#### `members` / `restrict`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, `--user`, optional `--until`
  (**Unix timestamp integer seconds** OR **ISO-8601 datetime**, e.g.
  `2026-12-15T12:00:00Z` / `+00:00`; omit for permanent; no relative
  `--duration` flag — compute `now + delta` explicitly and note Telegram
  treats `<30s` or `>366d` as permanent), granular toggles (original 8 default to
  `--restrict-*` = `True`, 7 granular Layer 152+ flags inherit from messages/media
  unless overridden, 7 other flags default to `False`), optional
  `--force` (only after post-dry-run approval for a protected account).
- Required flags: exactly one chat reference and `--user`.
- From config: `--folder-name` default; protected accounts set.
- Temp file: no.
- Automation: none — mutes or restricts a supergroup member without kicking
  (NOT supported on `basic_group`). Omit `--force` in `--dry-run`.
- Confirmation: required after dry-run (`write`, bucket 2). Show the exact
  restricted capabilities and UTC `--until` expiry in the plan.
- Typical errors: `invalid --until ...` (exit 2), protected-account refusal
  without `--force`, cannot restrict an admin (demote first), `basic_group`
  rejected, `access denied ...` (exit 3).

#### `members` / `unban`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, `--user`.
- Required flags: exactly one chat reference and `--user`.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: none — clears ban and restrictions (`ChatBannedRights` reset;
  supergroups/channels only).
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: `access denied ...` (exit 3), entity not-found (exit 2).

#### `members` / `list`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--folder-name` / `--folder-id`, optional `--user` (single-user
  membership check), or optional `--filter` (`all` | `admins` | `bots`),
  `--query`, `--limit` (default 200).
- Required flags: exactly one chat reference.
- From config: `--folder-name` default.
- Temp file: no.
- Automation: read-only — works on **both** supergroups/channels and
  `basic_group`. Returns `role` (`creator`/`admin`/`member`/`restricted`/`banned`)
  plus optional `admin_rights`, `banned_rights`, and `rank` when populated by
  Telegram (omitted on plain members without them). Run immediately, no `--dry-run`.
- Confirmation: not required (`read`, bucket 1, READ-gated).
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity must
  be supplied`, `unknown filter '...'` (exit 2), `access denied ...` (exit 3).


## Scenarios

### `members bulk-add`

Request: «Добавь @employee_username и @member_username в чат
Клиент / проект, @manager_username — админом.»

1. Resource/action: `members` / `bulk-add`.
2. Prepare `/tmp/telegram-assistant-users.csv`:

   ```csv
   user,role
   @employee_username,member
   @member_username,member
   @manager_username,admin
   ```

3. Dry-run:

   ```bash
   telegram-assistant members bulk-add \
     --chat-name "Клиент / проект" \
     --file /tmp/telegram-assistant-users.csv \
     --dry-run
   ```

4. Show planned actions, users already in the chat, users the dry-run
   says cannot be added.
5. Wait for confirmation. Real run uses the same command without
   `--dry-run`. If `PeerFloodAccountError` occurs, stop immediately and offer
   an invite link instead of retrying.

### `members bulk-remove`

Request: «Убери @employee_username из чата Клиент / проект.»

1. Resource/action: `members` / `bulk-remove`.
2. Always start with `--dry-run` (without `--yes` or `--force`). For more than
   one user, write `/tmp/telegram-assistant-users.csv` with one user per line.
   For a single user, an inline `--user @employee_username` is fine.
3. Dry-run:

   ```bash
   telegram-assistant members bulk-remove \
     --chat-name "Клиент / проект" \
     --user @employee_username \
     --dry-run
   ```

4. Show every user the dry-run would touch and the mode (default `ban_unban`
   kick vs `ban`). If any user is in the protected set (configured reserve
   accounts or `@planfix_bot`), name them verbatim, refuse to add `--force` on
   initiative, and ask whether to proceed.
5. After explicit confirmation, run without `--dry-run` and with `--yes`.
   Only add `--force` when the human explicitly approves it for the specific
   protected users named in the plan.

### `members promote` / `demote`

Request: «Выдай @manager_username права админа в чате Клиент / проект с правом назначать админов и титулом "Менеджер".»

1. Resource/action: `members` / `promote`. If unsure whether the chat is a
   supergroup, run `chats inspect` first (basic groups are unsupported).
2. Dry-run:

   ```bash
   telegram-assistant members promote \
     --chat-name "Клиент / проект" \
     --user @manager_username \
     --add-admins \
     --rank "Менеджер" \
     --dry-run
   ```

   *(To grant a minimal subset of rights, explicitly pass `--no-*` for every
   unwanted default-`True` flag.)*
3. Show resolved chat, user, rank, and full rights matrix from dry-run.
   Confirm via `AskUserQuestion`, then re-run without `--dry-run`.
4. To revoke admin rights without kicking, run `members demote --chat-name ... --user ... --dry-run`.

### `members restrict` / `unban`

Request: «Замьють @member_username в чате Клиент / проект на 1 час.»

1. Resource/action: `members` / `restrict`. Verify via `chats inspect` if the
   chat might be a `basic_group` (unsupported). Compute absolute UTC timestamp
   `now + 1h` for `--until` (there is no `--duration` flag).
2. Dry-run (all 8 `--restrict-*` flags default to `True` for a full mute):

   ```bash
   telegram-assistant members restrict \
     --chat-name "Клиент / проект" \
     --user @member_username \
     --until "2026-12-15T12:00:00Z" \
     --dry-run
   ```

3. Show resolved chat, user, restricted capabilities, and UTC `--until` time.
   Confirm via `AskUserQuestion`, then re-run without `--dry-run`.
4. To lift a ban or restrictions later, run `members unban --chat-name ... --user ... --dry-run`.

### `members list`

Request: «Кто состоит в чате Клиент / проект?» / «Есть ли
@planfix_bot в этих чатах?»

1. Resource/action: `members` / `list`. Read-only — run it immediately,
   no `--dry-run` (there is none), no confirmation.
2. Membership of one user is a **separate mode**: `--user <ref>` answers
   it with a single request per chat and returns `is_member` plus the
   role. Never use `members bulk-add --dry-run` for this — it plans an
   add without checking membership (`action: would_add` even for a user
   who is already there), so it answers a different question.

   ```bash
   telegram-assistant members list \
     --chat-name "Клиент / проект" \
     --user @planfix_bot
   ```

3. Full roster: omit `--user`. `--filter all|admins|bots` picks the
   Telegram-side filter, `--query <substring>` searches by
   username/first/last name (server-side for the default filter), and
   `--limit` caps the walk (default 200). `--user` and `--query` are
   mutually exclusive.
4. Read the reply: `participants_count` is the chat's total and
   `truncated: true` means the walk stopped early (limit reached, or
   Telegram's ~10k ceiling on a full enumeration) — say so instead of
   presenting a partial list as complete.
5. Checking many chats: loop the `--user` form over the chat ids from
   `folders inspect`. There is no folder-wide mode by design — one
   request per chat keeps it read-only and cheap.
6. Typical errors: `exactly one of --chat-id, --chat-name, or --entity
   must be supplied` and `unknown filter '...'` (exit 2); a chat with no
   READ grant exits 3.

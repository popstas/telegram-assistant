# `messages` (recent, lookup, react, forward, delete, edit, pin, unpin, download, search) — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, `/tmp` rules, exit codes, and shared
`--chat-name` vs `--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md)
apply to every command here.

## Contents

- [Extraction and flag rules](#extraction-and-flag-rules)
  - [`messages` / `recent`](#messages--recent)
  - [`messages` / `lookup`](#messages--lookup)
  - [`messages` / `react`](#messages--react)
  - [`messages` / `forward`](#messages--forward)
  - [`messages` / `delete`](#messages--delete)
  - [`messages` / `edit`](#messages--edit)
  - [`messages` / `pin`](#messages--pin)
  - [`messages` / `unpin`](#messages--unpin)
  - [`messages` / `download`](#messages--download)
  - [`messages` / `search`](#messages--search)
  - [`messages` / `transcribe`](#messages--transcribe)
  - [`messages` / `scheduled-list`](#messages--scheduled-list)
  - [`messages` / `scheduled-delete`](#messages--scheduled-delete)
  - [`messages` / `mark-read`](#messages--mark-read)
  - [`messages` / `send-poll`](#messages--send-poll)
  - [`messages` / `send-location`](#messages--send-location)
  - [`messages` / `send-contact`](#messages--send-contact)
  - [`messages` / `send-sticker`](#messages--send-sticker)
- [Scenarios](#scenarios)
  - [`messages recent`](#messages-recent)

## Extraction and flag rules

#### `messages` / `recent`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--limit` (count of recent messages), optional `--minutes`
  (only messages newer than `now - minutes`).
- Required flags: exactly one chat reference.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: read-only — run immediately when the human asks «покажи
  последние сообщения чата X» / «что писали в X». No `--dry-run`.
  `--limit` defaults to 5; pass it through only when the human names a
  count. Add `--minutes N` when the human scopes by time («что писали
  за последний час» → `--minutes 60`); it composes with `--limit`.
- Confirmation: not required (read-only). Still READ-gated by the
  `telegram.access` policy — if the chat is not permitted the CLI exits
  non-zero with `access denied`; surface that and stop.
- Rich messages (articles): a row with `"rich": true` is an article; its
  `text` is the article rendered back to rich markdown (headings, lists,
  tables, quotes, code, `<details>`, `<tg-collage>`), so it can be edited
  and re-sent with `messages send --rich-markdown <file.md>`. Media inside
  it are placeholders (`[photo: caption]`, `[video]`, `[audio]`), never
  downloaded. `"rich_partial": true` means only the truncated preview was
  readable — say the text is incomplete. `messages search` rows look the
  same. Plain messages carry no `rich` key.
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity
  must be supplied`, `--minutes must be a positive integer`,
  `access denied ...` (exit code 3), entity
  not-found / ambiguous (exit code 2).

#### `messages` / `lookup`

- Extract: 1–20 addressees, each an `@username`, a public profile link or a
  numeric id, with the id of the message to be replied to when there is
  one. A person's name is not an address: ask for the username.
- Input: JSON on stdin, no flags for the addressees:

  ```bash
  echo '[{"entity": "@username", "message_id": 12345}]' | telegram-assistant messages lookup
  ```

- Temp file: no.
- Automation: read-only — run immediately, no `--dry-run`. One call for the
  whole list; never run calls in parallel (`session locked`).
- Read the answer per item: `ok: false` with `not_found`,
  `message_not_found`, `denied` or `failed` refuses only that item. Do not
  send to an item that was refused, and do not swap in a chat found by its
  title. `failed` / `ambiguous id` means the number would reach another
  chat than the login.
- Typical errors: `invalid lookup input: ...` (exit code 2), a flood wait
  or `session locked` (exit code 1, the whole list).

#### `messages` / `react`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--message-id` (the message to react to), and either `--emoji` (set) or
  `--clear` (remove).
- Required flags: exactly one chat reference, `--message-id`, and exactly
  one of `--emoji` / `--clear`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first, show
  the plan, wait for confirmation, then run without `--dry-run`. Map
  «поставь 👍 на сообщение N» → `--emoji 👍 --message-id N`; «убери реакцию»
  → `--clear`.
- Confirmation: required (bucket 2).
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity must
  be supplied`, `--message-id must be a positive integer`, `provide either
  --emoji or --clear, not both`, `access denied ...` (exit code 3), entity
  not-found / ambiguous (exit code 2).

#### `messages` / `forward`

- Extract: source reference (`--from-chat-id` / `--from-entity`), target
  reference (`--to-chat-id` / `--to-entity`, or the normal target aliases
  `--chat-id` / `--chat-name` / `--entity`), and one or more `--message-id`
  (repeat the flag per message to forward).
- Required flags: exactly one source reference, exactly one target reference,
  and at least one `--message-id`.
- From config: `--folder-name` default when resolving target `--chat-name`.
- Temp file: no.
- Automation: none — forwarding is READ-gated on the source and WRITE-gated
  on the target. Run `--dry-run` first, show the plan, wait for confirmation,
  then run without `--dry-run`. Map «перешли сообщение N из чата A в чат B» →
  `--from-entity A --to-entity B --message-id N`.
- Confirmation: required (bucket 2).
- Typical errors: `at least one --message-id is required`, `every
  --message-id must be a positive integer`, `exactly one of --from-chat-id or
  --from-entity must be supplied`, `exactly one target must be supplied`,
  `access denied ...` (exit code 3), entity
  not-found / ambiguous (exit code 2).

#### `messages` / `delete`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`), one or
  more `--message-id` (repeat the flag per message), optional
  `--revoke`/`--no-revoke`, optional `--force`.
- Required flags: exactly one chat reference and at least one `--message-id`.
- From config: `--folder-name` default when resolving `--chat-name`. The
  `telegram.access.delete_only_session_messages` flag (default `true`) limits
  deletes to messages this server process sent; it can be overridden per
  access rule (chat > folder > `all` > policy default), so a chat like `me`
  may set `delete_only_session_messages: false` while the global default
  stays `true`. One fail-safe: if any `chat:` rule ref fails to resolve and
  that rule set `delete_only_session_messages: true` (same for
  `edit_only_session_messages`), the `true` applies to **every** chat until
  the config is fixed — the hardened chat can no longer be identified. If a
  delete/edit is unexpectedly refused, run `access check` and fix the ref it
  lists under `unresolved_refs`.
- Temp file: no.
- Automation: none — DELETE-gated destructive change. Run `--dry-run` first
  (resolves + authorizes + runs the session-limit check without deleting),
  show the plan, wait for confirmation, then run without `--dry-run`. Default
  `--revoke` (delete for everyone); add `--no-revoke` only when the human asks
  to delete just for themselves. Map «удали сообщение N в чате X» →
  `--entity X --message-id N`.
- Confirmation: required (bucket 2/3 — destructive). The plan must list every
  message id that would be deleted and whether revoke is on.
- Typical errors: `at least one --message-id is required`, `every --message-id
  must be a positive integer`, `exactly one of --chat-id, --chat-name, or
  --entity must be supplied`, `message delete forbidden ...` (id not sent by
  this process while `delete_only_session_messages` is on), `access denied ...`
  (exit code 3 — chat lacks the `delete` capability), entity not-found /
  ambiguous (exit code 2).

#### `messages` / `edit`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--message-id` (the message to edit), `--text` (the new text/caption).
- Required flags: exactly one chat reference, `--message-id`, and `--text`.
- From config: `--folder-name` default when resolving `--chat-name`. The
  `telegram.access.edit_only_session_messages` flag (default `true`) limits
  edits to messages this server process sent; it can be overridden per access
  rule (chat > folder > `all` > policy default), so a chat may set
  `edit_only_session_messages: false` while the global default stays `true`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first (resolves
  + authorizes + runs the session-limit check without editing), show the plan,
  wait for confirmation, then run without `--dry-run`. Map «поправь сообщение N
  в чате X на "новый текст"» → `--entity X --message-id N --text "новый текст"`.
- Confirmation: required (bucket 2).
- Typical errors: `messages edit requires non-empty --text`, `--message-id must
  be a positive integer`, `message edit forbidden ...` (id not sent by this
  process while `edit_only_session_messages` is on), Telegram edit-limit errors
  surfaced as clear domain messages (not own message, ~48h edit window elapsed,
  text unmodified), `access denied ...` (exit code 3 — chat lacks the `write`
  capability), entity not-found / ambiguous (exit code 2).

#### `messages` / `pin`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--message-id` (the message to pin), optional `--silent` (no notification),
  optional `--pm-oneside` (pin only on your side in a private chat).
- Required flags: exactly one chat reference and `--message-id`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first, show the
  plan, wait for confirmation, then run without `--dry-run`. Map «закрепи
  сообщение N в чате X» → `--entity X --message-id N`; add `--silent` when the
  human asks to pin without pinging members.
- Pacing: rapid pin bursts are what Telegram answers with `FLOOD_WAIT`, so the
  server paces them itself — at most one pin/unpin per chat every
  `telegram.pin_min_interval_seconds` (default `2.0`; `0` disables). The gate is
  shared through SQLite, so parallel CLI runs and the HTTP/MCP server wait for
  each other. A pin series of N messages therefore takes ~N×interval seconds;
  that is expected, not a hang — do not "work around" it by re-running faster.
  A `FLOOD_WAIT` from Telegram is slept through and retried within a bounded
  budget; only an exhausted budget (or a wait past the cap) surfaces as an error.
- Confirmation: required (bucket 2).
- Typical errors: `--message-id must be a positive integer`, `exactly one of
  --chat-id, --chat-name, or --entity must be supplied`, `access denied ...`
  (exit code 3 — chat lacks the `write` capability), entity not-found /
  ambiguous (exit code 2), `messages pin rate-limited by Telegram: ... Retry
  after Ns (next attempt at <ISO timestamp>)` — surface the next-attempt time
  verbatim and wait for it instead of retrying immediately.

#### `messages` / `unpin`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`), and
  either `--message-id` (unpin one) or `--all` (unpin every pinned message).
- Required flags: exactly one chat reference and exactly one of `--message-id`
  / `--all`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first, show the
  plan, wait for confirmation, then run without `--dry-run`. Map «открепи
  сообщение N в чате X» → `--entity X --message-id N`; «открепи всё» → `--all`.
- Pacing: same shared per-chat gate as `messages pin` (see above) — pins and
  unpins on one chat pace against each other.
- Confirmation: required (bucket 2).
- Typical errors: `provide either --message-id or --all, not both`,
  `--message-id must be a positive integer`, `exactly one of --chat-id,
  --chat-name, or --entity must be supplied`, `access denied ...` (exit code 3),
  entity not-found / ambiguous (exit code 2), `messages unpin rate-limited by
  Telegram: ... Retry after Ns (next attempt at <ISO timestamp>)`.

#### `messages` / `download`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--message-id` (the message whose media to download), and exactly one of
  `--out` (target file path) / `--dir` (target directory, original filename is
  kept); optional `--max-bytes` (reject media larger than this).
- Required flags: exactly one chat reference, `--message-id`, and exactly one
  of `--out` / `--dir`.
- From config: `--folder-name` default when resolving `--chat-name`. Paths are
  server-side — the file is written on the machine running the CLI. (The CLI is
  local/trusted and picks the path freely; the HTTP/MCP `out_dir` is instead
  confined to `telegram.download_root`, default the system temp dir, so a
  remote READ-only caller cannot write to an arbitrary directory.)
- Temp file: no (the download target is chosen by the human, not `/tmp` scratch).
- Automation: READ-gated — it reads the message and writes a local file. Run
  `--dry-run` first (resolves + authorizes + reports the planned target path
  without downloading), then run without `--dry-run`. Map «скачай файл из
  сообщения N чата X в /srv/out/» → `--entity X --message-id N --dir /srv/out/`.
- Never overwrites: when the target name is already taken the download goes to
  the first free `name (1).ext`, `name (2).ext`, … instead of replacing the
  existing file (the name is claimed atomically, so parallel downloads get
  distinct files, each created mode `0600` — owner-only, because the default
  root is the world-writable system temp dir). A missing target directory is
  created. The reported `path` in
  the result is the **actual** file written — read it from the output rather
  than assuming the requested name; the `--dry-run` path is the first free name
  at check time and is best-effort (a later download may take it first).
- Confirmation: not strictly a Telegram state change, but it writes to disk —
  show the resolved target path in the plan before the real run, and report the
  final `path` afterwards when it differs from the planned one.
- Typical errors: `provide exactly one of --out or --dir`, `--message-id must be
  a positive integer`, message has no downloadable media, media exceeds
  `--max-bytes`, `access denied ...` (exit code 3 — chat lacks the `read`
  capability), entity not-found / ambiguous (exit code 2).

#### `messages` / `search`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  `--query` (the required non-empty search text), optional `--from` (restrict
  to a sender), optional `--limit` (max matches, default 20), optional
  `--topic-id` (search inside
  one forum topic), and **one** time scope: either `--minutes` (relative window,
  only messages newer than `now - minutes`) or the fixed range
  `--from-date` + `--to-date`.
- Required flags: exactly one chat reference and `--query`.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: read-only — run immediately when the human asks «найди в чате X
  сообщения про "..."». No `--dry-run`. Every filter (`--query`, `--from`,
  `--topic-id`, the date range) goes to Telegram in **one** server-side search
  request and is paged until `--limit` matches are collected, so a bounded range
  finds old messages too. Results are newest-first. Paging is capped at 20
  search requests, and rows dropped by the local filters do not count toward
  `--limit`, so a heavily filtered query can come back short of `--limit` even
  when older matches exist — narrow the date range or the sender rather than
  reporting "that's all there is".
- Date range: `--from-date` and `--to-date` take ISO-8601 timestamps **with a
  timezone** (e.g. `2026-07-01T00:00:00+03:00`), are **inclusive** on both ends,
  and must be given together. Map «найди в X сообщения про "оплата" с 1 по 10
  июля» → `--from-date 2026-07-01T00:00:00+03:00 --to-date
  2026-07-10T23:59:59+03:00`. Ask for the year/timezone rather than guessing
  when the human's phrasing is ambiguous. The result echoes the applied bounds
  normalised to UTC (`from_date`/`to_date`) — quote those when reporting what
  was actually searched.
- Confirmation: not required (read-only). Still READ-gated by the
  `telegram.access` policy — if the chat is not permitted the CLI exits with
  `access denied`; surface that and stop.
- Typical errors: `messages search requires a non-empty --query`, `--limit must
  be a positive integer`, `--minutes must be a positive integer`, `--from-date
  must be an ISO-8601 timestamp with timezone (got ...)`, `search_messages
  requires both from_date and to_date when using a date range`,
  `search_messages requires a timezone-aware from_date`, `search_messages
  requires from_date <= to_date`, `search_messages accepts either minutes or a
  from_date/to_date range, not both`, `exactly one of --chat-id, --chat-name, or
  --entity must be supplied` (all exit code 2), `access denied ...`
  (exit code 3), entity not-found / ambiguous (exit code 2).


#### `messages` / `transcribe`

- Extract: `--message-id` and one chat reference (`--chat-id` / `--chat-name` / `--entity`).
- Required flags: `--message-id` and one chat reference.
- Automation: read-only (`READ`-gated). Calls Telegram's `TranscribeAudioRequest` for a voice note or video note.
- Confirmation: not required (`read`).
- Typical errors: `Audio transcription requires Telegram Premium or remaining free quota` (exit code 1), `access denied` (exit code 3).

#### `messages` / `scheduled-list`

- Extract: one chat reference (`--chat-id` / `--chat-name` / `--entity`), optional `--topic-id` / `--topic-name`.
- Required flags: one chat reference.
- Automation: read-only (`READ`-gated). Lists queued scheduled messages in the chat/topic.
- Confirmation: not required (`read`).

#### `messages` / `scheduled-delete`

- Extract: repeatable `--message-id` and one chat reference.
- Required flags: `--message-id` (at least one) and one chat reference.
- Automation: destructive (`DELETE`-gated); run `--dry-run` first.
- Confirmation: required after `--dry-run`.

#### `messages` / `mark-read`

- Extract: one chat reference, optional `--topic-id` / `--topic-name`, `--max-id`, `--clear-mentions`, `--clear-reactions`.
- Required flags: one chat reference.
- Automation: `WRITE`-gated; run `--dry-run` first.
- Confirmation: required after `--dry-run`.

#### `messages` / `send-poll`

- Extract: `--question` (1..255 chars), repeatable `--option` (2..10 items), one chat reference, optional `--anonymous`/`--public-voters`, `--multiple-choice`, `--quiz`, `--correct-option` (0-based, quiz only), `--solution` (quiz only), `--close-period` (5..600s), `--topic-id`/`--topic-name`, `--reply-to`, `--silent`, `--schedule-at`/`--delay`.
- Required flags: `--question`, at least 2 `--option` values, one chat reference.
- Automation: `WRITE`-gated; run `--dry-run` first.
- Confirmation: required after `--dry-run`.

#### `messages` / `send-location`

- Extract: `--lat`, `--lon`, optional `--title` + `--address` (both required together for a venue), one chat reference, optional topic/reply/silent/schedule flags.
- Required flags: `--lat`, `--lon`, one chat reference.
- Automation: `WRITE`-gated; run `--dry-run` first.
- Confirmation: required after `--dry-run`.

#### `messages` / `send-contact`

- Extract: `--phone`, `--first-name`, optional `--last-name`, `--vcard`, one chat reference, optional topic/reply/silent/schedule flags.
- Required flags: `--phone`, `--first-name`, one chat reference.
- Automation: `WRITE`-gated; run `--dry-run` first.
- Confirmation: required after `--dry-run`.

#### `messages` / `send-sticker`

- Extract: either `--file <path>` OR `--sticker-set <short_name>` (with optional `--index` or `--emoji`), one chat reference, optional topic/reply/silent/schedule flags.
- Required flags: exactly one of `--file` or `--sticker-set`, plus one chat reference.
- Automation: `WRITE`-gated; run `--dry-run` first.
- Confirmation: required after `--dry-run`.


## Scenarios

### `messages recent`

Request: «Покажи последние сообщения в чате Клиент / проект.»

1. Resource/action: `messages` / `recent`. Read-only, no dry-run, no
   confirmation.
2. Run (default limit 5; add `--limit N` only if the human names a
   count):

   ```bash
   telegram-assistant messages recent \
     --chat-name "Клиент / проект"
   ```

   `--entity` works too, e.g. `--entity @member_username` or
   `--entity -1001234567890`.
3. Return the recent messages verbatim. If the CLI exits with `access
   denied` (code 3) or an entity error (code 2), surface the message
   and stop.


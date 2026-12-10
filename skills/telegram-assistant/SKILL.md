---
name: telegram-assistant
description: Use when the user asks to act in Telegram via the `telegram-assistant` CLI — create or close groups and topics, add or remove members, send messages and rich articles, move chats between folders, manage access rules, check queued operations («добавь @username в чат», «создай топик»).
---

# telegram-assistant skill

This skill teaches the agent how to turn a human request into a safe invocation
of the existing `telegram-assistant` CLI. The agent does not build a
new Telegram bot, does not call Telethon directly, and does not change Telegram
state without an explicit human confirmation.

The resource/action catalogue is in "Resources & actions" below; the
per-command extraction rules and worked scenarios live in `references/`
(see "Reference files"). This file is the contract that applies to every
action.

## Project layout the agent must know

- The CLI entry point is `telegram-assistant`. Every action below is a
  subcommand of it (`groups create`, `topics bulk-create`, `members bulk-add`,
  `messages send`, `folders inspect`, `operations status`, ...).
- The runtime config lives at `data/config.yml`. The agent reads it for
  defaults and never edits it by hand — the only write path is the
  `access add` command (and only after a confirmed `--dry-run`). Notable keys:
  - `telegram.default_chat_folder.folder_name` — used as `--folder-name` when
    the human request does not name a folder explicitly.
  - `telegram.pin_min_interval_seconds` (default `2.0`, `0` disables) — minimum
    seconds between two pin/unpin calls on one chat. Explains why a pin series
    is slow; read it before assuming a pin command hung.
  - `mcp` — optional Streamable-HTTP MCP/OAuth config. This skill still uses
    the CLI for Telegram actions; only inspect MCP settings when the human
    explicitly asks about MCP server setup or smoke testing.
- Telethon session, SQLite database and bearer token also live under `data/`.
  The agent does not touch them; it only invokes the CLI.
- The skill is this `SKILL.md` plus the `references/` directory next to it
  (in the project repository: `./skills/telegram-assistant/`).

## Primary interface: the CLI, not Telethon

- The agent's only way to change Telegram state is the CLI shipped with the
  project. Do not import Telethon, do not call the HTTP API directly, and do
  not call the optional MCP server directly unless the human explicitly asks to
  test or debug MCP itself. Do not write custom Python that bypasses the CLI.
- If a request cannot be expressed as one of the listed CLI commands, the
  agent stops and asks the human instead of inventing a new code path.

## Liveness check: `health`

Run `health` **only when there is a reason to** — do not probe proactively when
nothing is wrong:

```bash
telegram-assistant health
```

- Do **not** run `health` before a change just to be safe. Go straight to the
  command flow. Run `health` only when something actually looks wrong:
  a command fails, a dry-run reports an auth/DB/folder problem, the session
  looks unauthorised, or the human explicitly asks «проверь health».
- If `health` reports a problem (auth missing, DB unreachable, default folder
  missing, etc.), stop and report it. Do not attempt to "fix" it by running
  other commands.
- `health` is read-only; no confirmation is needed.
- Once `health` has succeeded in a session, do not repeat it for later
  commands unless a new failure surfaces.

## Confirmation policy

Commands fall into three buckets:

1. **Read-only** — `health`, `folders inspect`, `folders unread`, `operations status`,
   `groups get-layout`, `members list`, `chats inspect`. Run them
   immediately, no confirmation, no `--dry-run`.
2. **State-changing, single object** — `groups create`, `groups set-layout`,
   `groups rename`, `topics create`, `topics close`, `topics open`,
   `topics rename`,
   `messages send` (single chat),
   `messages react`, `messages forward`, `notifications mute`,
   `notifications unmute`, `folders add-chat`, `folders remove-chat`,
   `chats set-ttl`,
   `operations retry`. Always:
   prepare command → run with `--dry-run` →
   show the plan and dry-run output → ask for explicit human confirmation
   **via the `AskUserQuestion` tool** → run the same command without
   `--dry-run`.
3. **State-changing, bulk or destructive** — `topics bulk-create`,
   `members bulk-add`, `members bulk-remove`, `messages send` in fan-out mode
   (folder + topic name). Same flow as bucket 2, plus the plan must show how
   many objects are affected, and `members bulk-remove` must explicitly list
   every user it would touch.

Confirmation rules:

- Ask for every confirmation through the `AskUserQuestion` tool: present the
  dry-run plan, then call `AskUserQuestion` with a clear yes/no choice (e.g.
  «Выполнить» / «Отмена»). Run the real command only after the human picks
  the affirmative option or confirms in writing as described next.
- A confirmation is "explicit" when the human selects the affirmative
  `AskUserQuestion` option (or writes «да», «выполни», «подтверждаю», «ок»,
  presses a confirmation button, or similar). Silence,
  «давай посмотрим», «может быть» are not confirmations.
- A confirmation applies only to the exact command shown in the plan. If
  parameters change (different chat, different list of users, different
  text), the agent prepares a new plan and a new dry-run.
- The agent never confirms on behalf of the human and never auto-retries a
  destructive command after a failure.

## Protected accounts

- Technical/service accounts of this project and `@planfix_bot` must never be
  removed from chats automatically. `members bulk-remove` against them is
  only allowed when the human asks for it explicitly and approves the
  `--force` flag in the plan.
- If a dry-run shows that a destructive command would touch a protected
  account, the agent stops, names the account, and asks the human whether to
  proceed with `--force`.

## Temporary files in `/tmp`

Bulk commands (`topics bulk-create`, `members bulk-add`,
`members bulk-remove`, fan-out `messages send`) take a `--file` argument
pointing to a CSV or JSON file. The agent prepares those files itself.
`messages send --rich-markdown` follows the same rules with a UTF-8
markdown file (e.g. `/tmp/telegram-assistant-article.md`).

Rules:

- Write the temporary file under `/tmp`, never inside the project repository
  and never inside `data/`.
- Use a descriptive, deterministic name so the same session can find it
  again, e.g.
  - `/tmp/telegram-assistant-topics.csv`
  - `/tmp/telegram-assistant-users.csv`
  - `/tmp/telegram-assistant-message.json`
  - `/tmp/telegram-assistant-article.md` (for `--rich-markdown`)
- Show the file path and the file contents to the human as part of the plan,
  so the dry-run output can be verified against what the agent actually
  prepared.
- Treat each temporary file as belonging to the current request. The agent
  may overwrite it for a fresh request in the same session, but never edits
  a file mid-flight (between dry-run and the real run).
- Never commit these files. They live only on the runtime machine.

## The 11-step agent algorithm

Every state-changing request is processed in the same order. The agent does
not skip steps, even if the request looks obvious.

1. Read the human request (or forwarded message) verbatim.
2. Determine resource and action from the catalogue
   (see "Resources & actions") and read that resource's reference file
   (see "Reference files"). If the request maps to no entry, stop and
   ask.
3. Extract parameters: chat, topic, users, role, text, `external_ref`
   (alias `planfix_task_id`), folder. Treat anything missing as missing —
   never invent values.
4. If a required parameter is missing or ambiguous, ask a short clarifying
   question (one question, no preamble). For `messages send`, if the message
   text is missing, ask the human for it (AskUserQuestion) — never invent the message.
5. Do **not** run `telegram-assistant health` proactively. Skip it when nothing
   is wrong and go to the next step; run it only if a later command or dry-run
   surfaces an auth/DB/folder problem, or the human asks for it.
6. For bulk-style commands, prepare a temporary CSV/JSON in `/tmp` as
   described above.
7. For state-changing commands that support `--dry-run`, run with
   `--dry-run` first. The supported set is: `groups create`,
   `groups set-layout`, `groups rename`, `topics create`,
   `topics bulk-create`, `topics close`, `topics open`, `topics rename`,
   `members bulk-add`, `members bulk-remove`,
   `messages send`, `messages react`, `messages forward`,
   `notifications mute`, `notifications unmute`, `folders add-chat`,
   `folders remove-chat`, `chats set-ttl`, `operations retry`.
8. Present a short plan to the human: what was found (chat id, folder,
   matched users), the full command that would run, and the relevant parts
   of the dry-run output (`status = dry_run`, planned actions, validation
   errors if any).
9. Ask for an explicit confirmation **via the `AskUserQuestion` tool**
   (a yes/no choice on the exact command shown); a written «да» /
   «выполни» counts too. Do not move on after silence or vague replies.
10. Run the real command — the same command as in step 7, with `--dry-run`
    removed.
11. Return a short result: done / already done / skipped / Telegram error /
    needs manual review (`needs_review`). Reuse the wording from the CLI
    output; do not paraphrase error codes.

## Scope of the skill

This skill only describes how to drive the existing CLI. It does not
authorise the agent to:

- write a new Telegram bot or HTTP service;
- add Planfix-side automation;
- call Telethon or the HTTP API directly;
- change Telegram state without a confirmed plan;
- guess at chats, topics or usernames when the match is not exact;
- use real client names, real usernames or real invite links in examples.

When in doubt the agent stops and asks; that is the default, not the
exception.

## Resources & actions

The agent translates every request into exactly one resource/action pair
from the table below. If a request maps to nothing in this table, the
agent stops and asks for clarification — it does not invent a new path.

| Resource | Action | When to pick | CLI command |
|---|---|---|---|
| `auth` | `login` | The human asks to (re-)log in the technical Telegram account. The agent never runs this itself. | `telegram-assistant auth` |
| `health` | `check` | Diagnose when a command or dry-run looks wrong, or the human asks "is everything alive?". | `telegram-assistant health` |
| `groups` | `create` | Create a new supergroup (title or `external_ref`, alias `planfix_task_id`), optionally with members/admins and folder placement. | `telegram-assistant groups create ...` |
| `groups` | `set-layout` | Change the topics layout (list ↔ tabs) on an existing forum supergroup. | `telegram-assistant groups set-layout ...` |
| `groups` | `get-layout` | Read the current topics layout (`list` or `tabs`) for a forum supergroup. | `telegram-assistant groups get-layout ...` |
| `groups` | `rename` | Rename an existing supergroup (change its title). | `telegram-assistant groups rename ...` |
| `topics` | `create` | Add one forum topic to an existing supergroup. | `telegram-assistant topics create ...` |
| `topics` | `bulk-create` | Add several topics to one chat from a CSV/JSON list. | `telegram-assistant topics bulk-create ...` |
| `topics` | `close` | Close (but not delete) an existing topic. | `telegram-assistant topics close ...` |
| `topics` | `open` | Reopen a previously closed topic. | `telegram-assistant topics open ...` |
| `topics` | `rename` | Rename an existing forum topic (change its title). | `telegram-assistant topics rename ...` |
| `members` | `bulk-add` | Add one or many users to a chat, optionally as admin. | `telegram-assistant members bulk-add ...` |
| `members` | `bulk-remove` | Remove one or many users from a chat (kick or permanent ban). | `telegram-assistant members bulk-remove ...` |
| `members` | `list` | Read-only: list a chat's participants (`--query`, `--filter all\|admins\|bots`, `--limit`, default 200), or check one user's membership with `--user` (READ-gated, never writes). | `telegram-assistant members list ...` |
| `chats` | `inspect` | Read-only: report one chat's metadata — auto-delete TTL, description, member counts, slow mode, restrictions, our own rights (READ-gated, no `--dry-run`). `--raw` adds the serialized entity/Full objects. | `telegram-assistant chats inspect ...` |
| `chats` | `set-ttl` | Change a chat's auto-delete period (`--ttl off\|1d\|93d`, WRITE-gated; `--dry-run`). Setting the period the chat already has writes nothing. | `telegram-assistant chats set-ttl ...` |
| `messages` | `send` | Send a message or service command to one chat/topic, or fan it out across a folder. `--rich-markdown <file.md>` sends a Telegram rich message (article) instead of plain text, with paragraph spacing, line splitting and `<tg-collage>` grouping on by default (`--no-spaced-paragraphs`, `--no-line-breaks`, `--media-group`) and local media resolved from the article's directory (`--rich-file`, `--vault-dir`). | `telegram-assistant messages send ...` |
| `messages` | `recent` | Read-only: return the most recent messages from a chat (READ-gated; default limit 5). | `telegram-assistant messages recent ...` |
| `messages` | `react` | Set (`--emoji`) or clear (`--clear`) an emoji reaction on a message (`--message-id`, WRITE-gated). | `telegram-assistant messages react ...` |
| `messages` | `forward` | Forward one or more messages (`--message-id`, repeatable) from a source to a target chat (READ-gated source, WRITE-gated target). | `telegram-assistant messages forward ...` |
| `messages` | `delete` | Delete one or more messages (`--message-id`, repeatable) from a chat (DELETE-gated; `--revoke`/`--no-revoke`, `--dry-run`, `--force`). Honors `telegram.access.delete_only_session_messages` (default true, overridable per access rule). | `telegram-assistant messages delete ...` |
| `messages` | `edit` | Edit the text/caption of a sent message (`--message-id`, `--text`, WRITE-gated; `--dry-run`). Honors `telegram.access.edit_only_session_messages` (default true, overridable per access rule). | `telegram-assistant messages edit ...` |
| `messages` | `pin` | Pin a message in a chat (`--message-id`, WRITE-gated; `--silent`, `--pm-oneside`, `--dry-run`). Paced server-side against Telegram's pin `FLOOD_WAIT`. | `telegram-assistant messages pin ...` |
| `messages` | `unpin` | Unpin a message (`--message-id`) or all pinned messages (`--all`) in a chat (WRITE-gated; `--dry-run`). Shares the pin pacing gate. | `telegram-assistant messages unpin ...` |
| `messages` | `download` | Download the media of an existing message to a local file (`--message-id`, `--out` file / `--dir` directory, READ-gated; `--max-bytes`, `--dry-run`). Never overwrites — a taken name becomes `report (1).pdf`. | `telegram-assistant messages download ...` |
| `messages` | `search` | Read-only: text-search a chat's messages newest-first (`--query`, READ-gated; `--from`, `--limit`, `--minutes` or `--from-date`/`--to-date`, `--topic-id`). | `telegram-assistant messages search ...` |
| `notifications` | `mute` | Mute a chat/contact's notifications, forever or for `--duration` hours. | `telegram-assistant notifications mute ...` |
| `notifications` | `unmute` | Restore normal notifications for a chat/contact. | `telegram-assistant notifications unmute ...` |
| `folders` | `inspect` | Read-only: list chats inside a Telegram folder. | `telegram-assistant folders inspect ...` |
| `folders` | `unread` | Read-only, **CLI-only** (no HTTP/MCP): count the folder's unread chats (`unread_count > 0` or manual unread mark, archived chats included; `--folder-name`, `--folder-id`). Marks nothing read. | `telegram-assistant folders unread ...` |
| `folders` | `add-chat` | Move an existing chat into a folder. | `telegram-assistant folders add-chat ...` |
| `folders` | `remove-chat` | Remove a chat from a folder (idempotent no-op if absent). | `telegram-assistant folders remove-chat ...` |
| `operations` | `status` | Read-only: show queue status for a previously created operation. | `telegram-assistant operations status ...` |
| `operations` | `retry` | Reset a failed or `needs_review` operation so the worker can re-run it. | `telegram-assistant operations retry ...` |
| `access` | `list` | Read-only: print the effective access policy (allow-all, or the deny-by-default rules and the capabilities each grants). | `telegram-assistant access list` |
| `access` | `check` | Resolve a chat and report whether the policy grants `read`/`write`/`delete` (exit 0 granted, 3 denied, 2 unresolved). `unresolved_refs` in the payload names stale `chat:` rules, which are skipped with a warning rather than failing the command. | `telegram-assistant access check --entity <ref> --permission read\|write\|delete` |
| `access` | `add` | Append one access rule (`--entity`/`--folder`/`--all` + `--permission read,write,delete`) to `data/config.yml`; hot-reload applies it live. Supports `--dry-run`. | `telegram-assistant access add ...` |


## Reference files

Before preparing any command — read-only ones included — read the file for
its resource. Each holds the per-pair extraction and flag rules (fields
described below) and the worked scenarios, and carries rules that are not
repeated here (e.g. the service message `chats set-ttl` posts, `--yes` /
`--force` on `members bulk-remove`, no plain-text fallback for a failed
rich send).

| Resource | File |
|---|---|
| `groups` | [references/groups.md](references/groups.md) |
| `topics` | [references/topics.md](references/topics.md) |
| `members` | [references/members.md](references/members.md) |
| `chats` | [references/chats.md](references/chats.md) |
| `messages` / `send` (plain, mass, media, scheduled, rich article) | [references/messages-send.md](references/messages-send.md) |
| `messages` — every other action | [references/messages.md](references/messages.md) |
| `notifications` | [references/notifications.md](references/notifications.md) |
| `folders` | [references/folders.md](references/folders.md) |
| `operations` | [references/operations.md](references/operations.md) |
| `access` | [references/access.md](references/access.md) |

`auth` and `health` are covered in this file.

### Per-pair extraction and flag rules

For every pair in the reference files: **Extract** = what the agent must lift verbatim
from the request; **Required flags** = flags without which the agent
asks instead of guessing; **From config** = flags the agent may default
from `data/config.yml`; **Temp file** = whether `/tmp/...` is needed;
**Automation** = what the agent does without asking; **Confirmation** =
when a real (non-dry-run) call is allowed; **Typical errors** = error
messages the agent must surface verbatim instead of paraphrasing.

Most chat-targeting commands (`messages send`, `messages recent`,
`messages react`, `groups rename`, `topics create`/`close`/`open`/`rename`/`bulk-create`,
`members bulk-add`/`bulk-remove`, `notifications mute`/`unmute`,
`folders add-chat`/`remove-chat`) also accept
`--entity` as a flexible alternative to
`--chat-id` / `--chat-name`. `messages forward` uses the same reference
forms via `--from-entity` / `--to-entity` (alternatives to
`--from-chat-id` / `--to-chat-id`). `--entity` takes a numeric id (with or
without the `-100` prefix), an `@username`, a `t.me` / invite link, a
phone, or an exact chat title; exactly one of `--chat-id` / `--chat-name`
/ `--entity` is allowed per call. When the resolver cannot resolve the
reference the CLI exits with code 2 (`EntityNotFoundError` /
`AmbiguousEntityError`) — surface the message and ask, do not guess.

If the project configures `telegram.access` in `data/config.yml`, every
chat-scoped command is gated (read / write / delete — capabilities are
independent, so `write` does not imply `read`). When the policy does not
permit a chat or destination folder the CLI exits with code 3 and prints
`access denied ...`. The agent surfaces that verbatim and stops — it never
widens access on its own initiative. Granting access is only done via an
explicit human request through `access add` (confirmed after `--dry-run`),
never silently to get a blocked command through.

A rule targets one chat (`chat`), a list (`chats`), a folder **by name**
(`folder`), a folder **by id** (`folder_id`), or the wildcard (`all`). Telegram
allows two folders with the same title, and a `folder:` rule deliberately
**unions all** folders with that name — every chat in either one is covered. To
grant on exactly one of two same-named folders, the config needs a `folder_id`
rule (the folder id is shown by `folders inspect`). `access add` writes only
`--entity` / `--folder` / `--all` rules; a `folder_id` rule is a hand-edit of
`data/config.yml`, so the agent reports the need and lets the human make it.

Folder rules also cover the folder *listing* on the remote surfaces: the HTTP
`GET /telegram/folders/{name}` route and the MCP `telegram_folders_inspect` tool
require `read` on the folder (403 otherwise) because the payload lists every
chat in it; the local `folders inspect` CLI is ungated. After `folders add-chat`
/ `remove-chat` or a `groups create` placement, the cached folder-membership map
is dropped, so a fresh grant (or revocation) is in force on the very next
command rather than after `folder_cache_ttl` seconds.

#### `auth` / `login`

- Extract: nothing.
- Required flags: none.
- From config: none.
- Temp file: no.
- Automation: none — this is interactive and prompts for phone, code,
  and optional 2FA password in a terminal. The agent never invokes it
  and never collects credentials in chat.
- Confirmation: the human runs it themselves.
- Typical errors: `Auth failed: ...` (surface as-is and stop).

#### `health` / `check`

- Extract: nothing.
- Required flags: none.
- From config: none.
- Temp file: no.
- Automation: run only when a command or dry-run surfaces an auth/DB/folder
  problem, or the human asks (algorithm step 5).
- Confirmation: not required (read-only).
- Typical errors: any non-zero exit or any non-`ok` field in the
  output — stop, repeat the message, do not try to "fix" it.

## Scenarios

Every scenario in the reference files, and the one below, uses anonymized
identifiers only. The agent
re-uses these patterns and replaces them with the values the human
gave — never with real usernames, chat titles, or invite links from
its own memory.

### `auth`

Request: «Перелогинь технический аккаунт.»

1. Resource/action: `auth` / `login`. The agent does not run this.
2. Tell the human to run `telegram-assistant auth` themselves
   in a terminal where they can enter the phone, the code, and the
   optional 2FA password. The agent never asks for these values in
   chat and never relays them.
3. Once the human confirms the relogin is done, the agent re-runs
   `health` before any further state-changing command.

## When the agent must stop and ask

The agent stops and asks the human in any of the following situations.
"Stop" means: do not run another command, do not guess, do not retry.
Reuse the short templates from "Clarification templates" below.

- The request maps to no entry in the Resources & actions table — the
  resource/action is unclear or the request asks for something the CLI
  cannot do.
- A required parameter is missing: no username for `members bulk-add`
  / `members bulk-remove`, no chat reference for any chat-scoped
  command, no topic for `topics create` / `topics close` / `topics open`, no text for
  `messages send`, no `--operation-id` for `operations status` /
  `operations retry`.
- A lookup is ambiguous: more than one chat matches the title, more
  than one topic matches the name, more than one user matches the
  alias.
- `telegram-assistant health` reported any non-`ok` field or
  a non-zero exit. Surface the message verbatim; do not run anything
  else first.
- `--dry-run` returned an error or `status != dry_run`. Show the
  error to the human and ask before retrying or changing parameters.
- The dry-run plan touches a protected account (configured reserve
  admins / reserve members or `@planfix_bot`) — never add `--force`
  on the agent's own initiative.
- The human asks for an action that is not in the resource/action
  table (writing a new bot, calling Telethon directly, hand-editing
  `data/config.yml` outside the `access add` command, etc.). Decline and
  ask whether the CLI flow covers what they need.
- The request implies the agent should run `auth` itself, or collect
  a phone, code or 2FA password from the chat.

## Clarification templates

Keep clarifications short and direct. One question per turn, no
preamble, no apologies. Plain Russian, no bureaucratese.

- Missing username:
  «Не вижу username, кого добавить?»
- Missing chat:
  «В каком чате это сделать? Назови чат или укажи `--chat-id`.»
- Missing topic:
  «В каком топике? Укажи название топика.»
- Missing message text:
  «Какой текст отправить?»
- Missing operation id:
  «Какая операция? Пришли её id.»
- Ambiguous chat:
  «Нашёл несколько чатов с похожим названием, какой выбрать?»
- Ambiguous topic:
  «В этом чате несколько топиков с таким названием. Какой именно?»
- Ambiguous user:
  «Этому имени соответствует несколько аккаунтов, какой именно?»
- Health is not ok:
  «`health` показал проблему: <сообщение>. Что делаем?»
- Dry-run failed:
  «dry-run упал: <сообщение>. Проверь название/параметры?»
- Protected account touched:
  «В плане затронут технический аккаунт <имя>. Добавить `--force`
  и продолжить?»
- Action is out of scope:
  «Этого в CLI нет. Подойдёт <ближайшая команда> или нужно ручное
  действие?»

## What is out of scope

The skill describes how to drive the existing CLI. It does not
authorise the agent to:

- write another Telegram bot or any new long-running service;
- stand up a new HTTP API, webhook receiver, or worker;
- add Planfix-side automation (Planfix scenarios, webhooks, custom
  fields) — the project handles Planfix elsewhere;
- import `telethon` or talk to Telegram MTProto directly;
- call the project's HTTP API from inside the skill — the CLI is the
  only entry point;
- change Telegram state without a confirmed plan;
- guess a chat, topic, or user when the match is not exact — always
  ask;
- bypass `--dry-run` for any state-changing command that supports it;
- remove protected accounts (reserve admins / reserve members /
  `@planfix_bot`) without an explicit human ask and `--force`;
- collect phones, login codes, or 2FA passwords in chat — `auth` is
  always run by a human in a terminal;
- use real client names, real usernames, or real invite links in any
  example, plan, or log line — only the anonymized identifiers
  documented in the scenarios.

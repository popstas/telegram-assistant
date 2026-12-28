# `contacts` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, the 11-step
algorithm, protected accounts, `/tmp` rules and the shared `--entity` /
`telegram.access` rules in [SKILL.md](../SKILL.md) apply to every command here.

## Extraction and flag rules

#### `contacts` / `list`

- Extract: optional global `--account <id>`, optional `--config` (`-c`).
- Required flags: none.
- From config: uses selected account session. Raw phone numbers are omitted
  from output by design.
- Temp file: no.
- Automation: read-only — run immediately, no `--dry-run`, no confirmation.
- Confirmation: not required (read-only).
- Typical errors: session unauthorized.

#### `contacts` / `add`

- Extract: `--user <ref>` (`@username` or numeric `user_id` — never phone
  scraping via `ImportContacts`), optional `--first-name`, optional
  `--last-name`, optional `--share-phone`.
- Required flags: `--user`.
- From config: uses selected account session; always uses safe
  `contacts.AddContactRequest` (never `contacts.ImportContactsRequest`).
- Temp file: no.
- Automation: none — run `--dry-run` first.
- Confirmation: required (bucket 2).
- Typical errors: entity not-found (exit 2), `PeerFloodAccountError`.

#### `contacts` / `delete`

- Extract: one or more `--user <ref>` (repeatable; `@username` or numeric
  `user_id`).
- Required flags: at least one `--user`.
- From config: uses selected account session.
- Temp file: no.
- Automation: none — run `--dry-run` first and list every contact to remove.
- Confirmation: required (bucket 2).
- Typical errors: entity not-found (exit 2).


## Scenarios

### `contacts list` / `add` / `delete`

Request: «Добавь @employee_username в контакты аккаунта.»

1. Resource/action: `contacts` / `add`.
2. Dry-run:

   ```bash
   telegram-assistant contacts add \
     --user @employee_username \
     --first-name "Employee" \
     --dry-run
   ```

3. Show the resolved user and planned action, ask for explicit confirmation,
   then re-run without `--dry-run`.

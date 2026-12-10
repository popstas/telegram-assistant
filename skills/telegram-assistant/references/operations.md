# `operations` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, the 11-step
algorithm, protected accounts, `/tmp` rules and the shared `--entity` /
`telegram.access` rules in [SKILL.md](../SKILL.md) apply to every command here.

## Extraction and flag rules

#### `operations` / `status`

- Extract: `--operation-id`.
- Required flags: `--operation-id`.
- From config: none.
- Temp file: no.
- Automation: run as soon as the human gives an operation id.
- Confirmation: not required (read-only).
- Typical errors: `operation <id> not found`.

#### `operations` / `retry`

- Extract: `--operation-id`.
- Required flags: `--operation-id`.
- From config: none.
- Temp file: no.
- Automation: always run `operations status` first and show the human
  the failing items before any retry attempt.
- Confirmation: required after dry-run.
- Typical errors: `operation <id> not found`, `operation <id> is
  completed; nothing to retry`.


## Scenarios

### `operations status`

Request: «Что с операцией op_2026_05_19_abcd?»

1. Resource/action: `operations` / `status`. No dry-run, no
   confirmation.
2. Run:

   ```bash
   telegram-assistant operations status \
     --operation-id op_2026_05_19_abcd
   ```

3. Return the per-status counts and any failing items.

### `operations retry`

Request: «Повтори операцию op_2026_05_19_abcd.»

1. Resource/action: `operations` / `retry`. First run `operations
   status` to show the human the current state.
2. Dry-run:

   ```bash
   telegram-assistant operations retry \
     --operation-id op_2026_05_19_abcd \
     --dry-run
   ```

3. Show `would_reset_operation`, the list of items that would be
   reset, and any "no-op" warning.
4. Wait for confirmation, then re-run without `--dry-run`.


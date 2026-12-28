# `operations` — extraction rules and scenarios

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, exit codes, and shared `--chat-name` vs
`--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md) apply here.

## Extraction and flag rules

#### `operations` / `status`

- Extract: `--operation-id`, optional global `--account <id>`.
- Required flags: `--operation-id`.
- From config: reads local SQLite store **offline** (never opens `.session`).
- Temp file: no.
- Automation: read-only — run immediately as soon as the human gives an
  operation id, and always before attempting `operations retry`.
- Confirmation: not required (`read`).
- Typical errors: `operation <id> not found`.

#### `operations` / `retry`

- Extract: `--operation-id`, optional global `--account <id>` (must match the
  account that originally created the operation).
- Required flags: `--operation-id`.
- From config: none.
- Temp file: no.
- Automation: always run `operations status` first and inspect the failing
  items before any retry.
  - **CRITICAL ANTI-BAN RULE:** if `operations status` shows the operation
    failed or entered `needs_review` due to `PeerFloodAccountError`,
    `AccountFrozenError`, or `AccountBannedError`, **REFUSE to run
    `operations retry`** (not even after a pause). Surface the safety error
    and suggest invite links (`invites primary` / `invites create`) instead.
- Confirmation: required after dry-run (`write`, bucket 2).
- Typical errors: `operation <id> not found`, `operation <id> is completed;
  nothing to retry`.


## Scenarios

### `operations status`

Request: «Что с операцией op_2026_05_19_abcd?»

1. Resource/action: `operations` / `status`. Offline, read-only — no dry-run,
   no confirmation.
2. Run:

   ```bash
   telegram-assistant operations status \
     --operation-id op_2026_05_19_abcd
   ```

3. Return per-status counts and any failing items verbatim.

### `operations retry`

Request: «Повтори операцию op_2026_05_19_abcd.»

1. Resource/action: `operations` / `retry`. First run `operations status` to
   inspect the current state and verify the failure is NOT `PeerFloodAccountError`
   / freeze / ban (if it is, stop and refuse retry).
2. Dry-run (using the same `--account` as the original operation):

   ```bash
   telegram-assistant operations retry \
     --operation-id op_2026_05_19_abcd \
     --dry-run
   ```

3. Show `would_reset_operation`, the list of items that would be reset, and
   any "no-op" warning.
4. Confirm via `AskUserQuestion`, then re-run without `--dry-run`.

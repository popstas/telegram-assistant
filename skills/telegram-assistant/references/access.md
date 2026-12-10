# `access` — extraction and flag rules

Part of the telegram-assistant skill: the confirmation policy, the 11-step
algorithm, protected accounts, `/tmp` rules and the shared `--entity` /
`telegram.access` rules in [SKILL.md](../SKILL.md) apply to every command here.

## Extraction and flag rules

#### `access` / `list`

- Extract: nothing.
- Required flags: none.
- From config: reads the loaded `telegram.access` policy.
- Temp file: no.
- Automation: read-only — run immediately when the human asks «покажи
  права доступа» / «какие чаты разрешены». No `--dry-run`.
- Confirmation: not required (read-only).
- Typical errors: none beyond config-load failures — surface verbatim.

#### `access` / `check`

- Extract: chat reference (`--entity`), `--permission` (one of
  `read`/`write`/`delete`).
- Required flags: `--entity` and `--permission`.
- From config: reads the loaded `telegram.access` policy.
- Temp file: no.
- Automation: read-only diagnostic — run immediately when the human asks
  «есть ли доступ на запись в чат X» and report the verdict and matched rule.
  No `--dry-run`.
- Confirmation: not required (read-only).
- Typical errors: exit `0` granted, exit `3` denied (`access denied ...`),
  exit `2` when the entity cannot be resolved — surface the message and stop.

#### `access` / `add`

- Extract: exactly one target (`--entity` / `--folder` / `--all`) and
  `--permission` (comma-separated subset of `read,write,delete`).
- Required flags: one target and `--permission`.
- From config: writes into `data/config.yml` (the one place the agent may edit
  it, and only for `access add`); hot-reload applies the rule within ~2s.
- Temp file: no.
- Automation: none — this widens access. Run `--dry-run` first to show the
  resulting rule, wait for explicit confirmation, then run without `--dry-run`.
  Warn the human that adding the first rule to a config with no
  `telegram.access` block switches the policy from allow-all to
  deny-by-default.
- Confirmation: required (bucket 2 — it changes policy).
- Typical errors: `exactly one of --entity, --folder, or --all must be
  supplied`, `--permission must list at least one of read,write,delete`,
  validation errors from the access-rule model (surface verbatim), entity
  not-found / ambiguous (exit code 2).


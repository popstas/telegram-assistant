# `access` — extraction and flag rules

Part of the telegram-assistant skill: the confirmation policy, 11-step
algorithm, protected accounts, exit codes, and shared `--chat-name` vs
`--entity` / `telegram.access` rules in [SKILL.md](../SKILL.md) apply here.

## Extraction and flag rules

#### `access` / `list`

- Extract: optional `--config` (`-c`).
- Required flags: none.
- From config: reads the loaded `telegram.access` policy **offline** (never
  opens `.session`).
- Temp file: no.
- Automation: read-only — run immediately when the human asks «покажи
  права доступа» / «какие чаты разрешены». No `--dry-run`.
- Confirmation: not required (`read`).
- Typical errors: config-load failures (surface verbatim).

#### `access` / `check`

- Extract: chat reference (`--entity`), `--permission` (one of
  `read`/`write`/`delete`/`write_ask`), optional global `--account <id>`.
- Required flags: `--entity` and `--permission`.
- From config: evaluates the loaded `telegram.access` policy (connects to
  resolve `--entity` and folder rules).
- Temp file: no.
- Automation: read-only diagnostic — run immediately when the human asks
  «есть ли доступ на запись в чат X» and report the verdict, matched rule,
  and any `unresolved_refs`. No `--dry-run`.
- Confirmation: not required (`read`).
- Typical errors: exit `0` granted, exit `3` denied (`access denied ...`),
  exit `2` when the entity cannot be resolved — surface verbatim and stop.

#### `access` / `add`

- Extract: exactly one target (`--entity` / `--folder` / `--all`) and
  `--permission` (comma-separated subset of `read,write,delete,write_ask`).
  `write_ask` allows only a `messages send` that a person approved.
- Required flags: one target and `--permission`.
- From config: appends to `data/config.yml` (one of the two CLI write paths
  for config, alongside `accounts` lifecycle commands); hot-reload applies
  access rules within ~2s.
- Temp file: no.
- Automation: none — this widens access. Run `--dry-run` first to show the
  resulting rule, wait for explicit confirmation, then run without `--dry-run`.
  Warn the human that adding the first rule to a config with no
  `telegram.access` block switches the policy from allow-all to
  deny-by-default. For targeting one of two same-named folders, report that
  a `folder_id:` rule must be hand-edited in `data/config.yml`.
- Confirmation: required (`write`, bucket 2 — policy change).
- Typical errors: `exactly one of --entity, --folder, or --all must be
  supplied`, `--permission must list at least one of read,write,delete,write_ask`,
  validation errors from the access-rule model (surface verbatim), entity
  not-found / ambiguous (exit code 2).

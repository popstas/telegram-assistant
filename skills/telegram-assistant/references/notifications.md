# `notifications` — extraction and flag rules

Part of the telegram-assistant skill: the confirmation policy, the 11-step
algorithm, protected accounts, `/tmp` rules and the shared `--entity` /
`telegram.access` rules in [SKILL.md](../SKILL.md) apply to every command here.

## Extraction and flag rules

#### `notifications` / `mute`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`),
  optional `--duration` (mute window in hours).
- Required flags: exactly one chat reference.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first,
  show the plan, wait for confirmation, then run without `--dry-run`.
  Omit `--duration` to mute forever; pass it only when the human names a
  number of hours («замьють на 3 часа» → `--duration 3`).
- Confirmation: required (bucket 2).
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity
  must be supplied`, `--duration must be a positive number of hours`,
  `access denied ...` (exit code 3), entity not-found / ambiguous (exit
  code 2).

#### `notifications` / `unmute`

- Extract: chat reference (`--chat-id` / `--chat-name` / `--entity`).
- Required flags: exactly one chat reference.
- From config: `--folder-name` default when resolving `--chat-name`.
- Temp file: no.
- Automation: none — WRITE-gated state change. Run `--dry-run` first,
  show the plan, wait for confirmation, then run without `--dry-run`.
- Confirmation: required (bucket 2).
- Typical errors: `exactly one of --chat-id, --chat-name, or --entity
  must be supplied`, `access denied ...` (exit code 3), entity not-found
  / ambiguous (exit code 2).


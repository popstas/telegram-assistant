# Concurrent Accounts and Session Import Implementation Plan

> **For agentic workers:** Use native implementation with a delegated import module and one final whole-change review.

**Goal:** Support simultaneous independent Telegram accounts and local code/TData/session-pair authorization.

**Architecture:** Request-local account selection routes each operation to independent per-account state. Account-tagged durable operations prevent identity changes on retries. Session imports stage and validate data before publishing it.

**Tech Stack:** Python 3.12+, Telethon, FastAPI, Typer, SQLite, optional opentele2.

**Spec:** docs/superpowers/specs/2026-11-30-multiaccount-auth-design.md

## Global Constraints

- Base origin/master dc64077, version 0.12.1.
- Preserve existing single-account entry points and configuration.
- CLI, HTTP and MCP must select the same account semantics.
- Imports refuse overwrite and keep credentials out of output.
- Offline tests only. No commits, pushes or releases are required.

## Review Focus

- Concurrent first use of one account creates one client while distinct accounts can connect independently.
- A blocked account connection cannot prevent another account from responding.
- Legacy operations retain default account ownership after migration.
- SQLite source sessions with pending WAL data import consistently.
- Malformed metadata or failed imports cannot corrupt an existing destination.

### Task 1: Concurrent account routing and persistence

**Files:** config/models.py, telegram_client/accounts.py and session.py, http_api/accounts.py and app.py, http_api/mcp/tools.py, cli/main.py, persistence account scope/store/schema/models/caches, health.py.

**Interfaces:** resolve_account(config, account_id) -> (id, effective_config), AccountRegistry.get_manager(id), AccountRuntime.get_state(id).

- [x] Run upstream tests on the clean base.
- [x] Port account tests and observe absent-feature failures.
- [x] Port only account functionality, preserve upstream updates, remove global connection bottlenecks.
- [x] Test CLI/HTTP/MCP account selection, concurrent connections, failure isolation and database migration.

### Task 2: Local imports and authorization

**Files:** telegram_client/session_import.py, telegram_client/session.py, cli/main.py, pyproject.toml, tests/test_session_import.py and CLI import tests.

**Interfaces:** import_session_pair(source, destination, metadata_path=None, dry_run=False), async import_tdata(source, destination, account_index=None, passcode=None, dry_run=False), load_session_profile(session_path).

- [x] Test synthetic SQLite sessions, metadata profiles, protected destinations and failure rollback before implementation.
- [x] Implement offline staged imports with optional TData conversion.
- [x] Wire auth format options and preserve API/device profile on connection.
- [x] Test code login cleanup and import commands without real Telegram access.

### Task 3: Documentation and whole-change verification

**Files:** README.md, CLAUDE.md, skills/telegram-assistant/SKILL.md, docs/accounts.md, test skill/tool catalogs.

- [x] Document account configuration, parallel use, supported formats and local authorization.
- [x] Run complete pytest suite, ruff and diff checks, diagnose any failures.
- [x] Obtain independent whole-change review and fix actionable findings.
- [x] Report exact verification and live-test limitations.

## Verification record

Upstream baseline on Windows gave 2478 passed, 10 failed, 1 skipped.
The complete changed-suite run gave 2550 passed, the same 10 failures,
and 2 skipped. Existing failures concern symlink privileges, POSIX mode checks
and Windows path quoting in existing tests. Additional account and import
regressions were verified separately after review fixes: 74 passed, 1 POSIX skip on Windows.
Ruff passed. A wheel including the new account/import modules was built.
Live Telegram authorization and mutations require the operator's own sessions
and were outside the offline verification.

Review findings corrected include shared YAML permissions, parallel SQLite
initialization, reconnect after transport loss, local operation diagnostics,
health reporting, ownership conflict responses and session schema validation.
The architecture adviser recommended OS-backed cross-process initialization
locking; this was adopted and checked with separate processes.

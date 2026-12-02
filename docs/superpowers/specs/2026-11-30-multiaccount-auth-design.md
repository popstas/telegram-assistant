# Concurrent Telegram accounts

The user selected one service with concurrently usable independent accounts.
Use origin/master dc64077 (0.12.1) as the base. Keep the existing single-account
configuration and entry points compatible. Port reviewed account code from the
existing local working copy without bringing Communities functionality.

Each configured account owns a Telethon manager, access rules, folder cache,
pacing gates and sent-message registry. CLI uses --account, HTTP uses
X-Telegram-Account, MCP uses account_id. Selection is request-local. Independent
accounts connect and execute concurrently. Unknown or disabled accounts fail
before connecting. Operations retain their original account on retry. Existing
operations migrate to default. Configured sessions must have unique paths.

Authorization remains a local administrative CLI. Keep phone/code/2FA login and
add offline imports of Telethon .session with a JSON profile and Telegram Desktop
TData, including a passcode and explicit source-account selection. Auth keys are
already included in these formats. Copy imports into the selected account's
configured location, preserving the client profile and refusing overwrite.
Use an optional converter dependency for TData. Validate imports and roll back
partial local writes. Never emit keys, API hashes, passwords or login codes.

Alternatives considered were multiple account containers and one service.
The user selected one service and emphasized simultaneous use. Automatic identity
failover and Communities are outside this requested change.

Verify offline concurrency, selection, isolation, migration, import validation and
rollback with synthetic sessions and fake clients. Live Telegram mutations require
separate permission under the repository instructions.

# Dartsnut Supabase Bridge (Rust)

Rust executables used for Supabase device sync and watchdog tasks.

- `dartsnut-supabase-bridge`: syncs `remote_devices` with the Python runtime over a Unix socket.
- `dartsnut-watchdog`: standalone watchdog task runner.

## Build

```bash
cd supabase_bridge
cargo build --release --bins
cp target/release/dartsnut-supabase-bridge ../bridge
cp target/release/dartsnut-watchdog ../watchdog
chmod +x ../bridge ../watchdog
```

## Credentials

You can supply Supabase credentials either at runtime or embed them at compile time.

### Compile-time embedded (preferred for appliance builds)

```bash
cd supabase_bridge
DARTSNUT_EMBEDDED_SUPABASE_URL="https://<project-ref>.supabase.co" \
DARTSNUT_EMBEDDED_SUPABASE_KEY="<supabase-key>" \
cargo build --release --bins
cp target/release/dartsnut-supabase-bridge ../bridge
cp target/release/dartsnut-watchdog ../watchdog
chmod +x ../bridge ../watchdog
```

Do not commit real credential values into source files or documentation.

### Runtime environment (fallback / override)

- `SUPABASE_URL` (required)
- `SUPABASE_KEY` (recommended) or `SUPABASE_ANON_KEY`
- `DARTSNUT_SUPABASE_BRIDGE` (optional; overrides executable path)
- `DARTSNUT_SUPABASE_SOCKET` (optional; overrides socket path)
- `DARTSNUT_SUPABASE_DEVICE_ID` (optional; override `device_id` when BLE MAC is unavailable)
- `DARTSNUT_LOG_UPLOAD_URL` (optional; watchdog upload endpoint)
- `DARTSNUT_WATCHDOG_LOG_DIR` (optional; watchdog archive directory)

## Device ID source

- The bridge and watchdog derive `device_id` from the local BLE adapter MAC address.
- If no adapter address is available, set `DARTSNUT_SUPABASE_DEVICE_ID` explicitly; unresolved identities use `UNKNOWN-DEVICE`.

## Inbound sync source

- Inbound config is driven by Supabase Realtime `postgres_changes` on `public.remote_devices`.
- The subscription is device-scoped via `device_id=eq.<BLE_MAC_UPPER>`.
- Bridge echoes with matching identity are filtered; game-state and identity-mismatch snapshots still reach Python reconciliation. A reset row is written under the `supabase_bridge_init` source, which the filter never drops, so it always reaches Python.

## Watchdog Tasks

- `dartsnut-watchdog` subscribes to `remote_device_commands` and also fetches the current row on every Realtime reconnect, so commands written while the device was offline are picked up when connectivity returns.
- New tasks should set `command`, a unique `command_token`, and `last_update_source`.
- Before shell execution starts, the watchdog claims the row by setting `running_command_token = command_token` and `started_at`. Claimed rows are not rerun after watchdog restart; if no local process owns the claim, the watchdog clears it with status `130`.
- If a newer command replaced a stale claim while the watchdog was down, stale cleanup records status `130` without clearing the newer command; the newer command is then claimed and run.
- Shell commands have no watchdog timeout. Set `stop_requested_at = now()` to stop the current process group; stopped commands return status `130`.
- A new command with a different `command_token` stops the running command, then runs the new command.
- Logs are written as `.tar.gz`, uploaded to the device-log API, and the returned `file_url` is saved.
- Completion clears `command` and `running_command_token`, stores `status_code` / `log_filename`, and sets `last_update_source = dartsnut_watchdog:<device_id>`.

## Watchdog sshx sessions

- `dartsnut-watchdog` also subscribes to `remote_device_sshx`, on the same Realtime channel, and routes its records to a supervisor thread that is independent of the shell-command lane.
- Request a session by writing `state = 'requested'` with a fresh `request_token`. The watchdog claims the request, installs sshx if missing, and publishes the link into `link` with `state = 'running'` and `expires_at`.
- Installation is lazy and retried until it succeeds: `curl -sSf https://sshx.io/get | sh` under a 240s deadline, as root. The pipeline masks `curl`'s exit status, so success is the existence of an executable `/usr/local/bin/sshx`, not the installer's return code.
- `install_attempts` and `last_install_error` report the retry loop, including a request that could not be served because the binary was still missing.
- A session lives 300s from spawn, then `SIGTERM`, a 2s grace, and `SIGKILL` on the process group. If no link appears within 60s the session fails instead of hanging in `running`.
- `state = 'stopped' | 'expired' | 'failed'` ends a session; `link` is kept for the client and `status_code` is `0`, `130`, or `1`. A new `request_token` stops the live session and starts another.
- The session pid lives in `/run/dartsnut/sshx.pid`. Startup reaps it only when `/proc/<pid>/comm` reads `sshx`, then expires the row.
- `DARTSNUT_SSHX_BIN`, `DARTSNUT_SSHX_PID_FILE`, and `DARTSNUT_SSHX_SESSION_SECS` override the binary path, pid file, and duration; the first two are what the unit tests point at a stub.

## Notes

- The Python app uses `runtime/remote_sync_port.py` and does not need Supabase SDKs.
- This bridge module is isolated so it can be stripped for OSS distribution.

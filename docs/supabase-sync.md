# Supabase Sync Setup

This branch uses Supabase for remote sync and disables legacy remote-sync runtime wiring.

## Local development

```bash
./dev_scripts/supabase_bootstrap.sh
```

The script starts local Supabase and applies migrations from `supabase/migrations`.

## Hosted project setup

```bash
supabase link --project-ref <project-ref>
supabase db push
```

If `db push` times out, rerun from a network that can reach `db.<project-ref>.supabase.co:5432`.

## Bridge build

```bash
cd supabase_bridge
cargo build --release
cp target/release/dartsnut-supabase-bridge ./bridge
chmod +x ./bridge
```

## Runtime env

- `SUPABASE_URL` (for example `https://<project-ref>.supabase.co`)
- `SUPABASE_KEY` (preferred) or `SUPABASE_ANON_KEY`
- `DARTSNUT_SUPABASE_BRIDGE` (optional bridge executable override)
- `DARTSNUT_SUPABASE_SOCKET` (optional socket override)
- `DARTSNUT_SUPABASE_DEVICE_ID` (optional local-dev override when BLE MAC is unavailable)

## Integration tests

Run hardware-free end-to-end integration tests:

```bash
python -m pytest -m integration tests/integration
```

Run the full suite except optional Supabase contract tests:

```bash
python -m pytest -m "not contract"
```

Run optional Supabase contract tests (local or hosted):

```bash
RUN_SUPABASE_CONTRACT=1 \
SUPABASE_URL="http://127.0.0.1:54321" \
SUPABASE_KEY="<supabase-key>" \
python -m pytest -m contract tests/integration/test_supabase_sql_contract.py
```

The contract test validates JSON patch merge behavior and `last_update_source`
through `public.apply_remote_device_patch`.

Run full local bridge E2E tests (opt-in):

```bash
./dev_scripts/supabase_bootstrap.sh
cd supabase_bridge && cargo build --release && cp target/release/dartsnut-supabase-bridge ./bridge && chmod +x ./bridge
cd ..
RUN_SUPABASE_LOCAL_E2E=1 \
SUPABASE_URL="http://127.0.0.1:54321" \
SUPABASE_KEY="<supabase-key>" \
python -m pytest tests/integration/test_supabase_local_bridge_e2e.py
```

This suite launches the real Rust bridge process, verifies device-to-Supabase
state writes, and verifies Supabase realtime updates are delivered back to
Python callbacks.

One-command helper:

```bash
SUPABASE_KEY="<supabase-key>" ./dev_scripts/run_local_supabase_e2e.sh
```

## Sync architecture (Python-owned)

- **Rust bridge** (`supabase_bridge/`): credentialed transport only — Realtime subscribe, REST RPC forward, reconnect/health, Unix socket framing. Sends inbound `remote_row` snapshots and returns `ack` / `error` for outbound `rpc_patch` / `initial_state` / `device_state` / `reset_device`.
- **Python sync engine** (`runtime/sync/`): tokenizes raw rows into semantic events, reduces them with timestamp/dedupe caches, applies firmware config, and queues outbound patches through a retry **outbox** when the socket is down. A device reset is queued the same way but rides its own outbox kind and its own sender, never the patch sender: `request_device_reset()` returns a ref the caller polls for its outcome.
- **Stored JSON schema** in `remote_devices.state` is unchanged. Older firmware keeps using the legacy `apply_remote_device_patch` RPC with shallow merge semantics. New firmware uses the versioned `apply_remote_device_patch_v2`/`v3` RPCs, which merge partial `games` arrays **by `id`** (see migration `20260603120000_merge_games_array_by_id.sql`) so single-game status patches cannot wipe the full games list during network failures. The reserved `status: "removed"` patch deletes only that game (see `20260928120000_remove_backend_missing_games.sql`).
- **Device reset** is a remote-only operation performed by the server-side function `public.reset_remote_device(p_device_id text)` (migration `20261014120000_remote_device_reset.sql`). It is not a patch: callers pass only a device id, so nothing the firmware sends can supply games, pages, a source tag, or a full-state flag. The function writes deltas onto the existing row with `||`, replacing the three keys it names — an empty `pages`, the standard twelve games at their pinned versions, and a null user token — so every key it does not name (device identity, firmware, bluetooth, time zone, brightness, volume, dim window, latency, rssi) survives untouched. It deliberately bypasses the id-based games merge, because preserving entries the payload does not name is exactly what makes "these twelve and nothing else" unreachable through the patch path, and it bypasses the field sanitizer rather than widening that allow-list for every other caller. The device then sees the reset as an ordinary inbound row and applies it through the normal reconciliation path.
- **Reset game statuses**: the twelve games are seeded with `status: "downloading"`, not `ready`, because the reset row carries no files. The `supabase_bridge_init` source normally gets the echo treatment (game commands skipped), so `RemoteDeviceConfigApplier` explicitly reconciles `downloading` entries from that source: it fetches any game whose local version does not match the pinned one and publishes `ready` as each finishes.
- **Game menu resilience**: transient snapshots where all games are `playing`/`downloading` no longer clear the on-device ready set; authoritative empty lists still apply.

### Unix socket message kinds

| Direction | Kind | Purpose |
|-----------|------|---------|
| Rust → Python | `ready` | Bridge connected; Python sends initial state |
| Rust → Python | `remote_row` | Raw remote device state + row metadata (`updated_at`, `last_update_source`) |
| Rust → Python | `bridge_health` | WS connectivity (`state`) plus REST health (`rest_probe_ok`, `rest_latency_ms` from last successful outbound v3 patch RPC) |
| Rust → Python | `ack` / `error` | Outbound RPC result (`ref` correlates to Python outbox entry) |
| Python → Rust | `initial_state` / `rpc_patch` / `device_state` | Outbound state patch (with optional `ref`, `full`, `source`) |
| Python → Rust | `reset_device` | Remote device reset request (with optional `ref`). The frame carries no caller-supplied payload; the bridge posts `{"p_device_id": <its own device id>}` to `public.reset_remote_device` and serialises against the patch RPCs |

Legacy kinds `config` / `config_initial` are still accepted on the Python side for older bridge binaries.

## Realtime inbound config

- The Rust bridge subscribes to Supabase Realtime (`postgres_changes`) on `public.remote_devices`.
- Subscription is filtered to this device only: `device_id=eq.<BLE_MAC_UPPER>`.
- Heartbeat and other `supabase_bridge` snapshots are ignored when local identity matches; snapshots with missing or mismatched identity are forwarded for reconciliation. Game snapshots still reach Python reconciliation. A reset row is written under the `supabase_bridge_init` source, which the bridge filter never drops, so it reaches Python the same way.
- Bridge auto-reconnects with backoff and emits `bridge_health` state over the Unix socket.
- WebSocket connection setup has bounded TCP/TLS timeouts and exponential reconnect backoff, so transient DNS or network failures do not block recovery indefinitely.

### REST health and idle `device_updated_at` heartbeat

- `rest_latency_ms` is the round-trip time of the **last successful** outbound RPC — the `apply_remote_device_patch_v3` write (games, settings, initial state, or idle heartbeat) or a `reset_device` call. Settings WiFi color uses this write RTT, not a separate read probe.
- Every outbound patch RPC records latency and `last_outbound_at` in the bridge. Failed RPCs clear `rest_probe_ok` until the next success.
- A background probe wakes every 60s and always emits `bridge_health`. If an outbound RPC succeeded within the last 60s, it **reuses** the cached snapshot (no extra Supabase call).
- When idle for 60s or more, the probe posts a heartbeat patch (`device_updated_at`, optional `latency`, `last_update_source = supabase_bridge_heartbeat`). Realtime rows with that source are always dropped in Rust before Python sees them (full row state still contains games/pages from the DB merge).
- `remote_devices.state.latency` is the latest known successful firmware bridge REST latency in milliseconds. It is omitted until the bridge has recorded a successful REST write.
- All v2/v3 patch RPCs (socket thread and idle probe) share one mutex so concurrent writes cannot race, and a reset takes the same lock.
- Read-only `remote_devices` GET (row existence during initial connect) does not update latency.

### Associated Wi-Fi RSSI

- `remote_devices.state.rssi` is the associated Wi-Fi signal strength in **dBm**, as a **string** (e.g. `"-56"`), matching the `get_wifi_rssi` websocket action's payload. It is not the nmcli 0-100 `SIGNAL` percentage reported in scan results.
- It is written by Python, not the Rust heartbeat: `network_state_remote_loop` (`main.py`) publishes it alongside `ssid`/`ip_address` under source `supabase_bridge`, so `state.rssi` and `state.latency` are **not** co-timed and a reader must not assume one write carries both.
- The value comes from `iwconfig wlan0` (`Signal level=(-\d+)`), cached for 5s by `python_websocket/wifi_operations.get_wifi_rssi_cached()`; `states.settings` colors the offline WiFi icon from the same accessor.
- It publishes only on first sight or after the reading moves by at least 5 dBm (deadband), so a stationary device does not write this row every poll.
- When the reading is unavailable (`iwconfig` missing, `wlan0` down, no match), the key is **omitted**. Because patches merge with `||`, the last known value survives instead of being blanked.
- `rssi` is a firmware-writable field: it is whitelisted in `sanitize_firmware_device_patch` (migration `20261012120000_allow_firmware_rssi_field.sql`) and in `_FIRMWARE_WRITABLE_TOP_LEVEL` (`supabase_sync_bridge.py`). It is also in the outbox scalar-coalesce key set, so a queued reading merges with newer ones rather than retrying a stale value.

### Rough device online time

- `device_uptime` stores one lifetime aggregate row per device: `online_seconds` and the latest `last_seen_at`.
- `device_uptime` is read-only through the public Supabase API; only the bridge patch RPC can mutate presence accounting.
- Successful bridge-originated v2/v3 RPCs (`supabase_bridge`, `supabase_bridge_init`, and `supabase_bridge_heartbeat`) update presence atomically with the remote-state write.
- Each gap up to 90 seconds contributes to `online_seconds`; longer gaps reset the sampling window and contribute nothing, so outages are not counted as online time.
- First observation records `last_seen_at` without adding time. Repeated immediate writes add zero and are safe for rough accounting.
- This is bridge-observed uptime, not guaranteed physical display power-on time. Read `device_uptime.online_seconds` and divide by 3600 for approximate display hours.
- `game_playtime` stores bridge-observed playing time by device, game, and nullable user identity. Totals accrue from successful presence calls while game status is `playing`; direct table writes are denied.

## Watchdog command control

- The `remote_device_commands` row is a latest-wins command slot for shell commands.
- App-issued commands should set `command`, a unique `command_token`, and `last_update_source`.
- The watchdog fetches the current command row after each Realtime reconnect before waiting for events, so commands written while the device was offline run after the device comes back online.
- Before executing a command, the watchdog claims it with `running_command_token = command_token` and `started_at`. Claimed commands are not rerun after watchdog reboot or crash; if no local process owns the claim, the watchdog clears it with status `130`.
- If a newer command replaced a stale claim while the watchdog was down, stale cleanup records status `130` without clearing the newer command; the newer command is then claimed and run.
- Legacy rows without `command_token` use the pre-claim `updated_at` value as a fallback token; the watchdog writes that fallback into `command_token` during claim.
- Shell execution has no watchdog timeout. Setting `stop_requested_at` later than `started_at` stops the current process group and records status `130`.
- A newer command with a different token stops the running process group, records the stopped command log, then claims and runs the new command.
- Completion clears `command` and `running_command_token`, writes `status_code` and `log_filename`, and sets `last_update_source = dartsnut_watchdog:<device_id>`.

## Watchdog sshx sessions

- `remote_device_sshx` is a separate per-device row for on-demand remote shells. It is not part of the command slot: the command slot is latest-wins and clears itself on completion, while a session lives for minutes and must keep its link readable after it ends.
- A client requests a session by writing `state = 'requested'` with a fresh `request_token`. Only that state triggers the watchdog; every other transition is watchdog-owned, so a stale row cannot re-trigger (the link and token survive as history). The request is accepted even when the row still carries `last_update_source = dartsnut_watchdog:<device_id>` from a previous session, because the watchdog never writes `requested` -- an unhandled token in that state is always a client request.
- The watchdog owns the transition `requested → installing → running → stopped|expired|failed`, and claims the request by writing `request_token`, `state = 'installing'`, and `requested_at`. A second request with the same `request_token` returns the existing session; a request with a new token stops the running session and starts a fresh one.
- `status_code` stays `NULL` until a terminal state, then carries `0` (clean expiry), `130` (stopped or reaped), or `1` (failed). Unavailability is never encoded as a `status_code`.
- `link` holds the sshx URL and is retained after the session ends, so a client can explain why a tab stopped working. It is cleared when the next request is accepted.
- `install_attempts` and `last_install_error` record the install retry loop, including a link timeout (`state = 'failed'`).
- Installation is lazy: the first request starts the retry loop, and it keeps retrying until `/usr/local/bin/sshx` exists, regardless of what happens to the request. The installer is `curl -sSf https://sshx.io/get | sh` under a 240s deadline, run as root. Its exit status is discarded because the pipeline reports `sh`'s status, not `curl`'s, so success is defined as an executable binary at that path.
- A session runs for 300s from spawn. Expiry sends `SIGTERM` to the process group, waits 2s, then `SIGKILL`. If sshx prints no link within 60s the session fails rather than sitting in `running` with an empty link.
- The session pid is written to `/run/dartsnut/sshx.pid`. On startup the watchdog kills that process group only when `/proc/<pid>/comm` still reads `sshx`, then expires the row with status `130`; a pid file pointing at any other process is discarded without signalling.
- Row access follows `remote_device_commands`: anon select/insert/update. A request therefore grants a root shell on the device to anyone holding the project's anon key — the same authority the command slot already grants. Tightening this needs a policy change across both tables, not a gate on one.

## Device ID behavior

- Rust resolves `device_id` from the local BLE adapter MAC. If no adapter address is available, deployments must set `DARTSNUT_SUPABASE_DEVICE_ID` explicitly.
- Stored and published in uppercase with `:` separators (for example `AA:BB:CC:DD:EE:FF`).
- Python reconciles `state.device_info.id` and local `device.json.id` to the live BLE MAC when the adapter is available.
- The remote serial field is stored as `state.device_info.sn`; when `/boot/serial.txt` exists, Python reconciles it with `device.json.serial` and `state.device_info.sn`.
- If `/boot/serial.txt` is absent or empty, serial reconciliation is skipped and the file is read-only; no sync path writes it.

## Bluetooth state contract

Remote sync uses a canonical `state.bluetooth` object:

- `is_scan` (boolean): app sets `true` to request a scan; Python bridge resets to `false` after scan completes.
- `controllers` (array): paired/known controllers, unique by `mac`.
- `scan_results` (array): most recent scan snapshot, unique by `mac`.
- `last_scan_at` (ISO string): timestamp of the latest completed scan, used by app freshness logic.

Each row in `controllers` and `scan_results` uses:

- `name` (string)
- `mac` (string, uppercase `AA:BB:CC:DD:EE:FF`)
- `status` (`idle | connecting | connected | error`)
- `last_error` (optional string, populated when status is `error`)

Behavior notes:

- Scan start clears `scan_results` first, then writes new results when scan completes.
- If app sets an entry status to `connecting` (in either list), firmware attempts connection and updates status to `connected` or `error`.
- If app removes an entry from `controllers`, firmware unpairs/disconnects that `mac` (same behavior as websocket `bluetooth_remove`).

## OSS strip boundary

Remove these paths before publishing:

- `supabase_bridge/`
- `supabase_sync_bridge.py`
- `supabase/` (if migrations are not intended for OSS release)

## Secret hygiene

- Never commit real values for `SUPABASE_KEY` or `SUPABASE_ANON_KEY`.
- Use placeholders in documentation and shell history examples.

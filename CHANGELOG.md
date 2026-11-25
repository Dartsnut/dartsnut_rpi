# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- fix: reconcile local and remote device identity with the BLE MAC and `/boot/serial.txt` without writing the boot serial file
- fix: remove games from remote configuration when the download API reports backend code `1001` with no game data
- fix: stop leaking D-Bus signal receivers on every BLE MAC lookup, which made the device progressively laggier with uptime
- fix: keep the sync engine that owns the outbox when a bridge is already running, so device state publishes (including the new `state.rssi`) are no longer dropped silently
- fix: stop the Scratch stage from looking blurry on the panel — the 480x360 stage was decimated to the 128x96 band by sampling one pixel in every 3.75, so thin outlines fell between samples and came out as dashes; the blit now averages every stage pixel the band pixel covers (28.5 dB → 40.4 dB against a Lanczos3 reference of a 4x render), at 5.5 ms per frame
- fix: stop the Scratch runner from stepping the VM on every event-loop turn — the old loop stepped as fast as the CPU allowed (815 steps/s measured on a device, against the 60 Hz Scratch assumes), so projects ran far ahead of their own `wait`/glide/timer blocks, and it redrew the whole scene on every step; the VM now steps at its native 60 Hz (60.7/s measured) and a frame is read back at 30 Hz (29.7/s), holding 34% of one core
- fix: register every dart thrown into the same scratch field, not just the first — hit detection keyed on the sensor slot going absent then present, but a dart left in the board keeps its field reading present, so later throws from that field were dropped (measured: 1 of 3). Detection now follows the mapped coordinate and re-arms after the idle window
- fix: hold the display loop at its stated 30 FPS — it slept a fixed 1/30 s and then did the frame's work, so the real period was the interval plus that work and a device measured ~26.8 FPS. The loop now waits only for the time remaining until a deadline, and re-anchors instead of accumulating catch-up after a stall
- fix: refuse to launch a Scratch game while the shared runtime is mid-install — `npm ci` deletes `node_modules` and rebuilds it, but the previous stamp stayed in place across that window, so the launch gate certified a runtime with no WebGL binding and the runner died with "Could not locate the bindings file". The stamp is now removed before the install starts
- fix: check that `gl` loads before stamping the runtime as ready — requiring it only loads JS and resolves the binding file, so it needs no X display, and a build that left no binding behind is now a retried install instead of a game that crashes on launch
- fix: apply the same Scratch runtime gate to sideloaded projects — a sideload session runs a Scratch payload on the shared runtime, so the one path that skipped the check launched against a missing runtime
- fix: restart a sideload session without re-uploading the program — a replacement start stopped the previous session, whose teardown deleted the staged payload, and the start that followed then failed with "failed to prepare app environment"; the exit observer could also delete the payload after the replacement had validated it

- fix: install Node from a pinned tarball instead of `apt`, which removed a full apt run from the update path — adding `nodejs`/`npm` to `system-packages.txt` forced `apt-get update` on every device, measured at 69 s per update on a warm cache and a healthy LAN (43 s of it apt) and far worse on a slow link; the same update now takes 8 s. Verified with `nodejs`/`npm`/`build-essential` purged: the runner resolves to `/var/lib/dartsnut/node/bin/node` and the VM steps
- fix: actually run Scratch games on the vendored Node — `is_installed()` trusted a valid stamp, so every 2.2.0 device (which has a stamp but no vendored Node) reported "installed" and never provisioned, and the launch shim is copied from a template at install time so already-installed games kept exec'ing a bare `node` from `PATH`; the shim is now refreshed at launch
- fix: keep `npm ci`'s staging out of `/tmp` — it is a 454 MB tmpfs on the device and the tree unpacks to ~324 MB, so the install failed with a truncated `package.json` instead of an out-of-space error
- fix: remove the empty `NODE_ROOT` and orphaned staging directories a failed or SIGKILLed install left behind, and log download progress so a slow link does not look like a hang

### Changed
- feat: pin the Scratch stage to the top of the play area instead of centring it — the 128x96 stage now sits at y=0 with a 32-row control band below it, replacing the two 16-row strips that were dead space
- feat: reset the device through a dedicated server-side `reset_remote_device` RPC instead of publishing a reset-shaped patch, so the device asks for a reset over the sync socket and polls the returned outbox ref for the outcome
- feat: remove the local reset sequence — the factory-field wipe, the apps-directory clear, the user-data reset, the API token deletion, and the Wi-Fi forget are no longer part of a reset
- feat: rebuild the settings root as seven flat rows — Name, IP and Version are read-only, Volume and Brightness adjust in place, Connection holds App Connection (Bluetooth QR), Controllers and WiFi, and System holds Calibration and Reset device — replacing the former Display and About Device pages

### Added
- feat: run uploaded Scratch 3 (`.sb3`) projects as games — a payload is a single `.sb3`, the firmware writes the launch shim and an empty-dependency manifest, and the game appears in the picker and launches like any other game
- feat: deliver darts and face buttons into a Scratch project — each throw fires a `dart` broadcast with `dart_x`/`dart_y`/`dart_index`, hits outside the stage are dropped, and the buttons map to standard Scratch key names
- feat: hit the green flag or the stop sign with a dart to run it — both are drawn in the band below the stage, and a throw on one does what the button does in the editor (`greenFlag`, `stopAll`). Each button owns half the band edge to edge, so a throw that lands anywhere below the stage presses one; the earlier 32×32 tiles left dead gutters where a dart did nothing, which read as the buttons being broken
- feat: install one shared Scratch runtime per device at `/var/lib/dartsnut/scratch-runtime` the first time a Scratch game is launched, not at boot — `npm ci` costs ~35 s and roughly 300 MB, and a device that only plays Python games must not pay for it; the panel shows `SETTING UP SCRATCH` while it runs, `FAILED TO SETUP SCRATCH` if it fails (the next launch retries), and `GAME UNAVAILABLE` on a device with no Node
- feat: publish the associated Wi-Fi RSSI as `state.rssi` (dBm) alongside `ssid`/`ip_address` in the remote device row
- feat: serve on-demand sshx remote shells from the watchdog through a new `remote_device_sshx` row — lazy install retried until `/usr/local/bin/sshx` exists, the link published to the client while the session runs, a 300s lifetime, startup reaping of stale sessions, and requests accepted even when the row still carries the watchdog's own `last_update_source`

### Documentation
- docs: describe the device reset in `docs/supabase-sync.md` as a remote-only server-side operation, add the `reset_device` socket kind to the message-kind table, and drop the removed reset-confirmation handshake from the sync docs and the bridge README
- docs: describe the sshx session lifecycle, install predicate, reaping, and anon-key authority in `docs/supabase-sync.md` and the bridge README


## [1.0.25] - 2026-01-27

### Changed
- refactor: align BLE server error handling with websocket server standards

### Added
- feat: add WiFi-specific error codes for nmcli return codes

## [1.0.24] - 2026-01-26

### Fixed
- fix: reintroduce image processing logic in process_widget_fields with length check for legacy data

## [1.0.23] - 2026-01-26

### Fixed
- fix: comment out image processing code in process_widget_fields

### Documentation
- docs: add ERROR_MESSAGES.md and update ERROR_CODES.md with new format and grouping strategy

### Changed
- refactor: update error message format to 'message (XX-YY)' and unify error messages by category
- refactor: format code and add string truncation to JSON read operations

### Added
- debug: add response logging to websocket endpoint
- feat: improve widget rendering with readiness detection and small widget handling

## [1.0.22] - 2026-01-22

### Added
- feat: add locate_device command support to BLE server
- feat: implement dim window logic with button-triggered temporary restore
- feat: add dim window persistence and WebSocket API with enable flag

### Changed
- chore(requirements): remove pybluez dependency from requirements.txt

## [1.0.21] - 2026-01-20

### Fixed
- fix(downloads): clear DOWNLOAD_PROGRESS for game_id when remove_directory succeeds

### Added
- feat(downloads): return DOWNLOAD_ALREADY_IN_PROGRESS when same url+md5 or game_id already in progress
- feat(websocket): non-blocking handler via asyncio.to_thread, receive queue, and fire-and-forget sync download_app
- feat(file_operations): add version from apps/{game_id}/conf.json to download_progress on completion

## [1.0.20] - 2026-01-19

### Added
- feat: update get_download_progress handler to accept game_ids list
- feat: support multiple game_ids in get_download_progress function

## [1.0.19] - 2026-01-16

### Added
- feat: add --data-store argument to game and widget launch commands

## [1.0.18] - 2026-01-16

### Added
- feat: add firmware update flag display and removal in menu state
- feat: create firmware update flag file on successful update

## [1.0.17] - 2026-01-16

### Changed
- chore: change cron schedule to 3am daily in setup.sh and update.sh
- refactor(git_operations): use update.sh for regular updates, keep setup.sh for setup changes

### Added
- feat: add update.sh script for dependency updates and service restart
- feat: add cron job for automatic git updates in setup.sh
- feat: add automatic git update check script

### Fixed
- fix: refactor widget rendering to use page_img as single source of truth
- fix(pico8): loading animiaiton no longer stuck on screen after pico8 game launch

## [1.0.16] - 2026-01-13

### Added
- feat: add automatic widget update feature with version checking and background downloads

## [1.0.15] - 2026-01-12

### Added
- feat: add websocket endpoints for getting device brightness and volume

## [1.0.14] - 2026-01-10

_No changes documented_

## [1.0.13] - 2026-01-10

### Added
- feat: move game playtime tracking into Supabase bridge presence accounting
- feat: add unified error handling module with error codes and user-friendly messages
- feat: add WebSocket handler for remote volume control
- feat: add automatic game playtime tracking on start/stop
- feat: add persistent user data storage with websocket endpoints
- feat: modify download_app to require url/md5, use async download with progress tracking when game_id provided
- feat(websocket_server): add game download v2 and progress query
- feat(file_operations): add async game download progress tracking

### Changed
- refactor: update websocket server to use unified error handling and wrap actions in error handlers
- refactor: update operation modules to use unified error handling with error codes
- chore: remove obsolete configuration and resource files for factory tool
- chore: update device brightness setting
- chore: update device volume setting

### Documentation
- docs: add comprehensive error codes reference documentation

### Reverted
- Revert "chore: remove apps/conf.json from version control"

## [1.0.12] - 2025-12-05

### Added
- feat: add new game selection image to enhance user interface
- feat: use big loading sprite for widgets in top area
- feat: add big loading sprite for top area and increase animation to 10fps
- feat: replace static loading image with animated sprite sheet
- chore: add loading sprite sheet with 7 frames

### Changed
- refactor: update settings UI to use font8 bitmap font
- refactor: rename font12 to font8 to reflect 8px font size
- chore: remove unused image files (loading.png, game_sel1.png)
- chore: update .gitignore to include .DS_Store and ensure device.json is ignored
- updated position and size of widget loading images

### Fixed
- fix: improve network reliability and controller support
- fix: update game selection image to improve visual quality
- fix: improve loading sprite rendering and switch to bitmap font

## [1.0.11] - 2025-12-03

### Added
- update: adding wireless controller for device control

## [1.0.10] - 2025-12-01

### Changed
- update ssh operations, optimaize read device.json in main.py
- update with ble name and change the identify image

## [1.0.9] - 2025-11-25

### Added
- Add WiFi management, status indicators, widget control, and UDP broadcast
- update the pause and resume widget processes

## [1.0.8] - 2025-11-21

### Changed
- update pixeldart to 144hz 80% brightness

## [1.0.7] - 2025-11-21

### Changed
- update pixeldart fps to 120hz

## [1.0.6] - 2025-11-20

_No changes documented_

## [1.0.5] - 2025-11-04

### Changed
- update: change fps in DartsnutRGBMatrix

## [1.0.4] - 2025-10-27

### Fixed
- fix audio volume at 0 issue

## [1.0.3] - 2025-10-23

_No changes documented_

## [1.0.2] - 2025-10-21

### Added
- update with pausing game in menu
- update with lock incon and press B in menu to end game

## [1.0.1] - 2025-10-20

### Changed
- update README.md

## [1.0.0] - 2025-10-20

### Added
- Initial release

### Changed
- update README.md and update ble_server to make sure the bluetooth is unblocked and powered on
- update README.md
- update requirement.txt with aiohttp
- update to TRIXIE
- update main.py: replace SIGTERM with SIGKILL
- update font and update the rgb matrix

## [Unreleased]

_No unreleased changes_

---

## [Pre-1.0.0] - 2025-08-25 to 2025-10-19

### Initial Development

This section includes commits from the initial development phase before version 1.0.0:

- Initial project setup and configuration
- Core functionality implementation
- Service configuration and setup scripts
- Factory tools development
- Bluetooth and network configuration
- RGB matrix integration
- Game and widget system development
- Various updates and improvements throughout the development cycle

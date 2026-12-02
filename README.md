# Dartsnut Raspberry Pi Runtime

This repository contains the Raspberry Pi runtime used by Dartsnut PixelDart
and PixelBoard devices. The release branch is kept as a minimal device tree:
runtime code, systemd services, media assets, update/install scripts, Python
dependency locks, and the compiled remote sync bridge needed on deployed units.

Product manuals, setup guides, and user-facing documentation are published in
the [Dartsnut docs](https://dartsnut.github.io/docs/).

## Project Structure

- `main.py` is the device entry point. It starts the display loop, local input
  handling, Bluetooth/BLE services, WebSocket control, and remote sync plumbing.
- `runtime/` contains bootstrapping, hardware adapters, display-loop support,
  WebSocket action routing, the remote device reset request, and remote device
  configuration sync.
- `states/` contains the on-device UI states for menus, settings, widgets, and
  games.
- `domain/` and `core/` contain shared runtime models, helpers, retry utilities,
  and default app dependency manifests.
- `python_ble/` exposes the BLE GATT service used by companion clients.
- `python_websocket/` contains the local WebSocket API and device operations,
  including Bluetooth scan, pair, list, connect, and remove actions.
- `runtime/sync/`, `supabase_sync_bridge.py`, and `remote_sync_bridge.py`
  implement remote configuration and game sync around the external bridge.
- `mcp/` and `mcp_server/` provide the local firmware MCP integration.
- `assets_media/` stores fonts and images used by the runtime UI.
- `services/` contains the systemd units and Raspberry Pi service configuration.
- `scripts/` contains scripts kept on the release branch for device setup,
  update, and repair operations.
- `setup.sh`, `update.sh`, `uv`, `uv.lock`, and `system-packages.txt` support
  installation and updates on the device.

## Technology

- The firmware runs on Python 3.13 or newer. The updater reuses a compatible
  interpreter or installs Python 3.13 for the firmware environment through `uv`.
- Dependencies are managed with `uv` and pinned in `pyproject.toml`/`uv.lock`.
- The display/UI stack uses `pygame-ce`, `Pillow`, and `numpy`.
- Bluetooth support uses BlueZ through `bluezero`, `pybluez-dartsnut`, and
  `bluetoothctl` operations.
- Local device control is exposed with FastAPI/Uvicorn WebSocket components.
- Remote sync is handled by a compiled `bridge` binary plus Python-side bridge
  clients. The bridge source is not planned for open source release because it
  protects customer privacy and remote data handling details.
- `DartsnutRGBMatrix` drives the RGB LED matrix and is based on
  [hzeller/rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix).
- Raspberry Pi deployment is managed with systemd services.

## Scratch projects

Ship one Scratch 3 (`.sb3`) project as a game or widget. The firmware supplies
the launcher and installs the pinned Dartsnut Scratch engine in that app’s
Python environment when needed. Once prepared, the app runs offline.
Game launches start the green flag automatically and support native panel
input. Widgets fit the complete stage into their tile and ignore input.
See `docs/scratch-games.md` in the source tree for authoring and troubleshooting.

## Controller Input

Bluetooth controller pairing and connection management are handled through the
runtime Bluetooth operations. Once connected, many Bluetooth pads appear as
legacy joystick devices under `/dev/input/js*`. Common 2.4G USB controller
dongles may instead appear as Linux input event devices under
`/dev/input/event*`.

The runtime opens both device families in nonblocking mode and maps standard
gamepad buttons, D-pad/analog axes, and keyboard-style controls
(arrows/enter/space/escape/backspace/home) into the app button names
(`btn_a`, `btn_b`, directions, and `btn_home`). During normal in-game states,
controller input is left for the game except for `btn_home`, which opens the
firmware overlay; when the exit overlay is active, the firmware consumes the
controller controls again. The event reader is built into the runtime, so no
extra Python or apt package is required. The deployed Python service currently
runs as `root`, which provides access to `/dev/input/event*`.

## License

Dartsnut's own code in this repository is released under the **MIT License**
(see `LICENSE`).

Third-party components keep their own licenses, listed in
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). Notable ones:

- Scratch apps use [pydartsnut-scratch](https://pypi.org/project/pydartsnut-scratch/),
  installed on demand. Dartsnut is **not affiliated with or endorsed by the
  Scratch Foundation**. "Scratch" is referenced descriptively.
- `DartsnutRGBMatrix` statically links
  [hzeller/rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix)
  (**GPL-2.0**). Its source will be published at
  [Dartsnut/rgbmatrix](https://github.com/Dartsnut/rgbmatrix); until then it is
  not covered by the MIT grant above.
- `pybluez-dartsnut` (**GPL-2.0**) is the unmodified upstream
  [PyBluez](https://github.com/pybluez/pybluez) source, republished at
  [Dartsnut/pybluez](https://github.com/Dartsnut/pybluez) with the Raspberry Pi
  arm64 wheels upstream does not ship. Wheel and source are published together,
  so GPL-2.0 §3 is satisfied. It is imported by the Bluetooth operations, so its
  copyleft reaches that module.

Neither GPL-2.0 component is covered by the MIT grant above. See
`THIRD_PARTY_NOTICES.md` and `docs/adr/0002-license-policy.md` for details.

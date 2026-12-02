---

## title: Sideload and Launch a Game

nav_order: 3

# Sideload a Game to `apps/` and Launch It

This guide covers Python apps copied directly into `apps/`. For Scratch games
and widgets, upload the `.sb3` project through the companion preview or app
download flow. The firmware supplies its own launcher and app environment.
See the [Scratch project guide](scratch-games.md).

Start a new preview session to upload changed files. The active session can
restart its prepared project offline. Scratch previews ignore parameter updates.

This guide shows how to:

1. SSH into the machine
2. Copy a new game into `apps/`
3. Launch it from the machine UI
4. Read game logs
5. Avoid common mistakes that prevent launch

## 1) SSH into the machine

From your computer:

```bash
ssh rpi@<machine-ip>
```

Then move to the project root:

```bash
cd /home/rpi/dartsnut_rpi
```

## 2) Confirm runtime is healthy

The game launcher runs inside `dartsnut_python.service`. Check it first:

```bash
sudo systemctl status dartsnut_python.service
```

If needed:

```bash
sudo systemctl restart dartsnut_python.service
```

## 3) Prepare game folder structure

Each game must live under:

```text
/home/rpi/dartsnut_rpi/apps/<game_id>/
```

Minimum required files:

- `apps/<game_id>/main.py`
- `apps/<game_id>/.dartsnut_backend.json`

Example backend sidecar:

```json
{"id": "mygame", "type": "game", "name": "My Game", "version": "1.0.0"}
```

## 4) Sideload files into `apps/`

### Option A: copy from USB/local file on machine

```bash
cp -r "/path/to/mygame" "/home/rpi/dartsnut_rpi/apps/mygame"
```

### Option B: copy from your computer with `scp`

Run this on your computer (not on the Pi):

```bash
scp -r ./mygame rpi@<machine-ip>:/home/rpi/dartsnut_rpi/apps/mygame
```

## 5) Validate before launch

On the machine:

```bash
cd /home/rpi/dartsnut_rpi
test -f apps/mygame/main.py && echo "main.py OK"
test -f apps/mygame/.dartsnut_backend.json && echo "backend sidecar OK"
python -m json.tool apps/mygame/.dartsnut_backend.json >/dev/null && echo "sidecar valid JSON"
```

The runtime creates a dedicated virtualenv at `apps/<game_id>/.venv` when a game is downloaded or updated. Apps without their own `pyproject.toml` receive default game dependencies from the firmware templates. An existing `pyproject.toml` is never modified.

Optional manual venv setup (writes the readiness stamp):

```bash
cd /home/rpi/dartsnut_rpi
sudo /home/rpi/dartsnut_rpi/.venv/bin/python -c 'from core.app_env import ensure_app_venv; raise SystemExit(0 if ensure_app_venv("mygame", force=True) else 1)'
```

Optional quick check (same interpreter as machine runtime):

```bash
cd /home/rpi/dartsnut_rpi/apps/mygame
sudo apps/mygame/.venv/bin/python main.py --shm game_shm --data-store /tmp/mygame_test.json
```

If your game exits with argument errors, update its CLI parser to accept:

- `--shm`
- `--data-store`

## 6) Launch from the machine

After sideloading:

1. On device, go to **Games** from the main menu.
2. Find your game in the game list.
3. Press **A** to launch.

Machine UI launch behavior:

- The runtime launches your game as a subprocess using:
  - executable: `apps/<game_id>/.venv/bin/python`
  - script: `main.py`
  - working directory (`cwd`): `apps/<game_id>/`

Each game has its own virtualenv under `apps/<game_id>/.venv`. If the app ships a `pyproject.toml`, that file defines dependencies and remains unchanged; otherwise the firmware creates one from the default game dependencies during download or update.

If the game does not appear:

- verify `type` is exactly `"game"` in `conf.json`
- verify `conf.json` is valid JSON
- verify folder exists under `apps/`

## 7) Pure game logs (direct terminal run)

Use this mode when you want clean logs from only your game process.

1. Stop the main service first:

```bash
sudo systemctl stop dartsnut_python.service
```

1. Run game directly with its app venv:

```bash
cd /home/rpi/dartsnut_rpi/apps/mygame
sudo .venv/bin/python main.py --shm game_shm --data-store /tmp/mygame_dev.json
```

1. Read logs/errors directly in the same terminal (stdout/stderr).
2. After direct testing, bring normal machine runtime back:

```bash
sudo systemctl start dartsnut_python.service
```

## 8) Service logs (UI launch path)

The Python service captures stdout/stderr (including launched games) in journald.

### Live logs

```bash
journalctl -u dartsnut_python.service -f
```

### Recent logs

```bash
journalctl -u dartsnut_python.service -e
```

### Filter for your game ID

```bash
journalctl -u dartsnut_python.service --since "30 min ago" --grep "game_id=mygame"
```

You should see entries similar to:

- `game process started game_id=mygame pid=...`
- `in_game: game process exited game_id=mygame`

## Do and Don't Checklist

### Do

- Do keep game code in `apps/<game_id>/`.
- Do set `"type": "game"` in `conf.json`.
- Do keep `"id"` stable and aligned with your game identity.
- Do make sure `main.py` exists and starts with the app venv Python (`apps/<game_id>/.venv/bin/python`).
- Do log useful startup/runtime errors to stdout/stderr.
- Do restart `dartsnut_python.service` after major game updates.
- Do run from `apps/<game_id>/` with `sudo .venv/bin/python main.py` for local/direct game runs after virtualenv setup completes.

### Don't

- Don't place the game outside `apps/` and expect discovery.
- Don't ship invalid JSON in `conf.json`.
- Don't omit required launch args (`--shm`, `--data-store`) in your game parser.
- Don't run direct game testing while `dartsnut_python.service` is still running.
- Don't assume relative paths from repo root; runtime `cwd` is `apps/<game_id>/`.
- Don't block forever before first frame/update without logging.
- Don't remove or rename `main.py` after sideloading.

## Quick troubleshooting

1. **Game not listed in menu**
  - `conf.json` missing/invalid
  - `"type"` is not `"game"`
2. **Game listed but fails to start**
  - `main.py` missing
  - parser rejects `--shm` / `--data-store`
  - runtime exception at startup (check journald logs)
  - wrong Python invocation (run `sudo .venv/bin/python main.py` from `apps/<game_id>/` after venv setup)
3. **No useful logs**
  - ensure game prints/logs to stdout/stderr
  - use `journalctl -u dartsnut_python.service -f` while launching

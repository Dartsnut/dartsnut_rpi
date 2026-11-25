# Dartsnut RPi

Wall-mounted Raspberry Pi firmware that runs apps, shows widget pages, and syncs
its state with the Dartsnut backend.

## Language

**App**:
A program the firmware launches in its own process, either a game or a widget.
_Avoid_: Game (when the widget kind is meant), extension.

**App environment**:
The per-app Python virtual environment in `apps/<id>/.venv` that app subprocesses
run inside.
_Avoid_: Venv, virtualenv, dependencies.

**Stamp**:
The recorded hash that says an app environment matches its `pyproject.toml` and
sidecar version.
_Avoid_: Version file, marker.

**Environment reset**:
Bringing an app environment back in line with its sidecar: `uv sync` in place
when the interpreter exists, delete and recreate when it does not.
_Avoid_: Repair, rebuild, reinstall.

**App download**:
Fetching and extracting an app tarball from the backend into `apps/<id>/`, which
replaces the app directory and its environment wholesale.
_Avoid_: Install (when only the environment is meant), update, sync.

**Sidecar**:
The `.dartsnut_backend.json` metadata file beside an app that declares its id,
type, name and version; authoritative over any packaged `conf.json`.
_Avoid_: Config, manifest.

**Shared runtime**:
The single Node installation on a device that runs every Scratch (`.sb3`) game,
owned by the firmware rather than by any one app.
_Avoid_: Engine, interpreter, VM.

**Runtime install**:
Fetching the shared runtime's packages for the firmware and Node version on the
device. Happens on the first launch of a Scratch game, never at boot.
_Avoid_: Provisioning, setup, deployment.

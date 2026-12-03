---
title: Run a Scratch 3 project as a game
nav_order: 4
---

# Run a Scratch 3 (`.sb3`) project as a game

A device can run an ordinary Scratch 3 project. You ship a `.sb3`; the firmware
supplies the Dartsnut Scratch engine. Select the game in the picker to start it.

## What you ship

A tarball whose root contains **exactly one** `.sb3` and nothing else that
matters:

```text
mygame/
└── game.sb3
```

Do not ship `main.py`, `pyproject.toml`, or a backend sidecar. The firmware
generates the launch files itself and takes the game's identity (name, version,
preview) from the backend it downloaded the payload from.

Two rules are enforced at install time, so you find out immediately rather than
when a player launches the game:

| Rule | Why |
|---|---|
| Exactly one `.sb3` at the payload root | An ambiguous payload is refused instead of resolved by directory order |
| No unsupported extensions | Speech, translation, and video sensing need a network endpoint or a camera |

Supported extension: **pen**. Refused: **music**, **text2speech**,
**translate**, **videoSensing** — and any project that loads custom extension
URLs.

Unsupported blocks produce diagnostics but do not by themselves prevent a game
from starting.

Any `main.py` or `pyproject.toml` you include is overwritten. That is
deliberate — it keeps a payload a plain Scratch project, and it means a Scratch
game cannot introduce Python code onto the device.

## The display

The play area is 128×128, but the Scratch stage is 480×360 (4:3), so the stage is
scaled to **128×96** and sits at the **top** of the play area. The leftover 32
rows below it hold the green flag and the stop sign.

**Controls.** Green-flag scripts start automatically. A dart in the left half
of rows 96–127 restarts the project; a dart in the right half stops it. These
hits do not reach the project. Hits in rows 128–159 are ignored.

## Reacting to darts

A dart on the stage updates the Scratch pointer, dispatches a click, and
broadcasts `dart`. Use Scratch’s `mouse x` and `mouse y` reporters to read the
hit position. The engine does not inject `dart_x`, `dart_y`, or `dart_index`;
projects that used the old variables should read the pointer instead.

## Reacting to buttons

The six face buttons arrive as ordinary Scratch key presses:

| Button | Scratch key |
|---|---|
| A | `a` (`space` also matches) |
| B | `b` (not `x`) |
| Up | `up arrow` |
| Down | `down arrow` |
| Left | `left arrow` |
| Right | `right arrow` |

Home and reserved have no Scratch equivalent and are ignored.

## Run a Scratch project as a widget

Use the same one-project tarball for a backend app of type `widget`. Add it to a
widget page and choose its placement. Green-flag scripts start automatically.
The complete stage fits inside the tile at its original 4:3 aspect ratio, with
black margins where needed. In a 64×32 tile, the stage spans 42×32 pixels.

Scratch widgets are display-only. They ignore darts, buttons, and page fields,
even when a field has the same name as a project variable. They have no game
controls. The device prepares the app environment in the background when its
page is opened. A prepared widget can launch offline.

## Costume format

The device sizes a vector costume from its `viewBox`. If a costume declares
width and height but no `viewBox`, **install derives one** — so a converted or
hand-made SVG installs and plays correctly with no action from you.

If a costume has neither a `viewBox` nor width and height, the device **refuses
the install** rather than shipping artwork it cannot size. Add dimensions and
re-export from the Scratch editor in that case.

Bitmap (PNG) costumes have no constraint.

## What is not provided

- **Sound.** Scratch games play project sounds if audio output is available.
  Widgets are silent, and the music extension is refused at install.
- **Speech, translation, video sensing.** Refused at install (see above).
- **Microphone, camera, and the other hardware extensions.** A device has none of
  this hardware.

## Testing on your computer

Test the project in Scratch, then use the Dartsnut Scratch engine to check how
it behaves on the panel. The engine’s `--census` option lists unsupported
blocks; it is an authoring aid, not a launch requirement. See the
[engine package](https://pypi.org/project/pydartsnut-scratch/) for CLI usage.

### Firmware acceptance

Run the picker, widget and sideload frame tests with the candidate wheel and
its dependency wheels in the same directory. The `--scratch-wheel` option
requires the specified engine wheel, and app environment setup runs offline.

```bash
python -m pytest --scratch-wheel /path/to/pydartsnut_scratch-0.4.0-py3-none-any.whl \
  tests/test_installed_scratch_game.py tests/test_installed_scratch_widget.py
```

## When a Scratch game will not start

On first launch, the firmware prepares the game’s Python environment in the
background. The panel shows **Setting up environment** and starts the game when
it is ready, unless another game is already running. Scratch uses Python 3.12
or later and the pinned Dartsnut Scratch engine in its own app environment.
Existing games upgrade in place, preserving the project, app identity, and
player data.

A prepared game launches offline. If first-time setup fails offline, reconnect
and select the same game again. Check the service log for setup details:

```bash
sudo journalctl -u dartsnut_python.service | grep -i 'environment\|uv sync'
```


---
title: Run a Scratch 3 project as a game
nav_order: 4
---

# Run a Scratch 3 (`.sb3`) project as a game

A device can run an ordinary Scratch 3 project. You ship a `.sb3`; the firmware
supplies everything else. The game then appears in the picker, launches like any
other game, and runs on the shared Scratch runtime.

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

Music is refused rather than allowed silently: the device has no audio context,
and a note block raises an error from the step loop that stops the game. Better
there is no audio path at all — sound blocks outside the music extension are
simply ignored. Projects that load custom extension URLs are
also refused, because a device may have no network when the project loads.

Any `main.py` or `pyproject.toml` you include is overwritten. That is
deliberate — it keeps a payload a plain Scratch project, and it means a Scratch
game cannot introduce Python code onto the device.

## The display

The play area is 128×128, but the Scratch stage is 480×360 (4:3), so the stage is
scaled to **128×96** and sits at the **top** of the play area. The leftover 32
rows below it hold the green flag and the stop sign.

**Controls.** A dart hitting either button does what the same button does in the
editor: the flag stops everything and restarts the project (green-flag scripts
fire), and the stop sign halts every script in every target.

Each button owns **half the band**, edge to edge — the flag the left half, the
stop sign the right. The targets were originally two 32×32 tiles with a 16 px
gutter between them, which on a 128 px panel meant a dart a few pixels off hit
nothing at all and the button looked broken. The drawn glyph is 18×18, smaller
than its cell, so the artwork stays tidy while the whole half-band is live.

Any dart below the stage therefore presses a button; there are no dead pixels in
the band. A dart on the stage is a dart, not a button.

Dart hits outside the play area entirely are **dropped**: not clamped to the
nearest edge, and they do not fire the dart event, so a throw that visibly
missed cannot score.

## Reacting to darts

Each physical dart reports **once** per throw. A slot re-arms only after that
dart has been pulled for 0.2 seconds, which is what stops one dart from scoring
every frame.

A hit sets three stage variables and then broadcasts:

| Variable | Meaning |
|---|---|
| `dart_x` | Hit position on the stage, in Scratch coordinates |
| `dart_y` | Hit position on the stage, in Scratch coordinates |
| `dart_index` | Which dart (0–11) |

Create those variables on the Stage, then use a **when I receive `dart`** hat:

```text
when I receive [dart]
  go to x: (dart_x) y: (dart_y)
  change [score] by (1)
```

The variables are only written if your project declares them; a project without
them simply receives the broadcast.

## Reacting to buttons

The five face buttons arrive as ordinary key presses, so the built-in key hats
work with no special handling:

| Button | Scratch key |
|---|---|
| A | `space` |
| B | `x` |
| Up | `up arrow` |
| Down | `down arrow` |
| Left | `left arrow` |
| Right | `right arrow` |

Home and reserved have no Scratch equivalent and are ignored.

The green flag runs automatically on launch. There is no mouse, so build any
menus on key hats.

## Costume format

The device sizes a vector costume from its `viewBox`. If a costume declares
width and height but no `viewBox`, **install derives one** — so a converted or
hand-made SVG installs and plays correctly with no action from you.

If a costume has neither a `viewBox` nor width and height, the device **refuses
the install** rather than shipping artwork it cannot size. Add dimensions and
re-export from the Scratch editor in that case.

Bitmap (PNG) costumes have no constraint.

## What is not provided

- **Sound.** There is no audio path. The music extension is refused at install
  because its blocks raise rather than no-op; ordinary sound blocks are
  ignored.
- **Speech, translation, video sensing.** Refused at install (see above).
- **Microphone, camera, and the other hardware extensions.** A device has none of
  this hardware.

## Testing on your computer

The device runs unmodified upstream Scratch packages
(`@scratch/scratch-vm` and `@scratch/scratch-render`), so a project that works in
Scratch works on the device within the display and extension limits above. Test
in Scratch first; the device is a deployment target, not a separate platform.

To see the runner's view of a device without hardware, temporarily set
`DARTSNUT_SCRATCH_RUNTIME_DIR` and `DARTSNUT_NODE_BIN` and invoke the shim
directly:

```bash
cd /home/rpi/dartsnut_rpi/apps/<game_id>
apps/<game_id>/.venv/bin/python main.py --shm game_shm --data-store /tmp/t
```

If the display segment does not exist, the runner still steps the VM and reports
its own errors on stderr; it degrades to "no input" rather than crashing when the
input segment is missing.

## When a Scratch game will not start

The shared runtime is installed the first time someone launches a Scratch game,
not at boot: a device that only runs Python games never pays for it. The launch
shows **Setting up Scratch** and starts once the install ends. If the install
fails it is retried on a backoff (5s, 15s, 30s, 60s, 120s) before the panel
shows **Failed to setup Scratch**; the next launch starts a fresh cycle.

A device that cannot download or run Node shows **Game unavailable** instead of
starting an install that cannot succeed. Node is fetched from `nodejs.org` (one
24 MB tarball, checksum-verified, pinned version) rather than installed from the
distro: apt's `nodejs`+`npm` closure is 373 net new packages over what the device
already installs, where the whole runtime is one 24 MB file. That cost — mostly
the apt index refresh it forces — turned a firmware update into a 17-minute
download on a real device. It is now paid at first launch instead, or never, on
a device that does not run Scratch. See `docs/adr/0005-vendor-node-instead-of-apt.md`.

If the user starts another game while an install is running, the install still
completes but no longer launches the Scratch game over it — the runtime is ready
for the next attempt.

Check the service log for the reason (failures are tagged `1010`):

```bash
sudo journalctl -u dartsnut_python.service | grep -i "scratch runtime"
```

The runtime lives outside the firmware checkout, in
`/var/lib/dartsnut/scratch-runtime`, so it survives firmware updates. Node lives
beside it in `/var/lib/dartsnut/node`, for the same reason. The runtime is
rebuilt on the next launch when a firmware update changes the runner or its
pinned dependencies, or when the pinned Node version changes.

The WebGL and canvas modules install from prebuilt arm64 binaries on the target
image (Node 20 / ABI 115), so a device needs no compiler. A first install still
downloads roughly 300 MB of packages, which is why it runs on a background
worker: the panel keeps drawing the setup snackbar and the picker stays
responsive.

> **Validated end to end on a Pi 4 running trixie/Node 20.19: the first install
> completed in 36 s with no compiler, and a sideloaded `.sb3` launched, rendered
> through the Xvfb display, and held its frame rate.**

## Maintaining the runtime

Three constraints come from the device, not from taste. They were found only on
hardware, so a change that violates one will pass on a development machine and
fail on a panel.

**Frame pacing.** Two rates, and they differ: the VM steps at its native 60 Hz,
and a frame is presented to the panel at 30 Hz. Stepping must not be tied to the
panel rate — a project's `wait`, glide, and timer blocks all assume the 60 Hz
step, so stepping 30 times a second halves every project's speed against the
editor. Presentation is gated inside the draw the VM already performs
(`Runtime._step()` ends by drawing), so the extra `renderer.draw()` the runner
used to issue after each step was a second full GL pass per step. Measured on a
Pi 4 with one project: the old loop stepped 815 times a second and read back
every step; it now steps 60.7 and reads back 29.7, holding 34% of one core.
`frame_clock.js` owns the gate and is tested without a GL context.

**Downscaling.** The stage is 480x360 and the panel band is 128x96, so the blit
throws away 93% of the picture. It must not *sample* that often: a nearest
pick drops thin outline strokes between samples, and a sprite comes out with a
dashed contour, which is what "blurry" looks like on this panel. The blit
area-averages instead, with integer weights over exact source-pixel coverage
(`panel_geometry.js`). Against a Lanczos3 downsample of a 4x render, nearest
scored 28.5 dB and area averaging 40.4 dB. Cost is 5.5 ms per frame on a Pi 4
(up from 0.6 ms), which is why the plans and the intermediate row buffer are
built once and reused.

> Do not shrink the drawing buffer to render at panel resolution instead. The
> renderer's constructor calls `resize(480, 360)`, which pins the viewport over
> whatever buffer the context has; rendering into a smaller `gl` then draws
> nothing, offscreen, and reads back black. That is what made an earlier attempt
> at 128x96 "silently stop drawing sprites".

**Node version.** The runtime's dependencies must load on the Node the image
ships (trixie: 20.19, ABI 115). `jsdom` is the sensitive one — version 30
requires Node 22 and pulls an `undici` that calls `zlib.createZstdDecompress` at
require time, which does not exist on 20. It is pinned to 29, whose range starts
at `^20.19.0`. A development machine on Node 24 accepts 30 happily, so this
cannot be caught locally. `ensure_installed` refuses to write its stamp unless
every module in `REQUIRED_MODULES` actually loads, which turns this class of
mistake into a retried install instead of a game that dies on launch. `gl` is in
that list for the same reason: its native binding is produced by a prebuild
download or `node-gyp`, and when that step leaves nothing behind the package is
present but the binding is not. Requiring `gl` does **not** need an X display
(only creating a context does), so the check is safe to run during provisioning.

**Install window.** `npm ci` deletes `node_modules` and rebuilds it, so the
runtime is unusable for however long that takes (~35 s on a Pi). The stamp is
therefore removed *before* the install starts, not merely on failure. Without
that, a game launched in the window passed the readiness check and the runner
died with `Could not locate the bindings file`. The launch gate then starts
another install, which joins the running one and relaunches the game when it
finishes.

**X display.** The WebGL binding (`gl`) resolves through GLX on Linux, so
creating a context needs an X display even on a headless panel.
`dartsnut_xvfb.service` runs `Xvfb :99`, and the firmware unit sets
`DISPLAY=:99`; game processes inherit it. Removing that unit — or dropping the
`Environment=` line as unused — breaks every Scratch launch with
`Could not open the default X display`. It is listed in `update.sh` and in
`dev_scripts/release_squash_merge.sh`'s allowlist, and the allowlist enumerates
units individually, so a new unit must be added there too or devices never
receive it.

## Licensing

The bundled Scratch runtime is **AGPL-3.0-only** and is conveyed unmodified. See
`THIRD_PARTY_NOTICES.md` and `docs/adr/0001-scratch-runtime-agpl.md`. Dartsnut is
not affiliated with or endorsed by the Scratch Foundation.

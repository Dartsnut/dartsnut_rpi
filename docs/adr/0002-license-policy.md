# ADR 0002 — MIT for our code, with two copyleft findings outstanding

- **Status:** Accepted (policy); **two open findings** — see Consequences
- **Date:** 2026-11-02
- **Deciders:** Dartsnut engineering

## Context

The repository had no `LICENSE` file and GitHub reported `license: None`, so
recipients had no grant at all. Meanwhile the tree contains components under
several licenses:

- **GPL-2.0** — `DartsnutRGBMatrix` statically links
  [hzeller/rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix).
  Verified: 116 `rgb_matrix::*` symbols are *defined* in the binary (not
  imported), and no shared `librgbmatrix` appears in `NEEDED` — it is a static
  link.
- **GPL** — `pybluez-dartsnut` (via `import bluetooth` in
  `python_websocket/bluetooth_operations.py`). An in-process Python import, not
  a subprocess.
- **AGPL-3.0-only** — the Scratch 3 runtime, if bundled (ADR 0001).
- **Apache-2.0** — `uv`, `requests`.
- **Proprietary** — `watchdog`, `bridge`, `pydartsnut`.
- **LGPL-2.1** — `pygame-ce`; **MPL-2.0** — `certifi`; **BSD/MIT** — most of the
  Python dependency set.

## Decision

License **Dartsnut's own code** under the **MIT** license (`LICENSE`).

Distribute third-party components under their own terms, enumerated in
`THIRD_PARTY_NOTICES.md`. The MIT grant is explicitly scoped to code Dartsnut
owns; it does not purport to relicense anything else.

## Consequences

The MIT grant is clean for the bulk of the tree — `main.py`, `runtime/`,
`states/`, `domain/`, `core/`, `python_websocket/`, `python_ble/`, scripts.
Two findings sit outside it and are **not** resolved by this ADR:

**Finding 1 — `DartsnutRGBMatrix` is a GPL-2.0 derivative, source not yet
published.** Static linking against GPL-2.0 means the combined binary is subject
to GPL-2.0, and conveying it requires Corresponding Source. Verified: 116
`rgb_matrix::*` symbols are *defined* in the binary, and no shared
`librgbmatrix` appears in its `NEEDED` list. The binary carries a build path
(`/home/rpi/dartsnut_rgbmatrix/rpi-rgb-led-matrix/lib`) pointing at a tree we do
not publish, and `github.com/Dartsnut/rgbmatrix` returns 404 as of 2026-11-02.
A device customer could request that source today and we could not supply it.
This is a pre-existing exposure, surfaced by writing the notices — not a new
one. **Dartsnut intends to open-source the matrix driver at
`https://github.com/Dartsnut/rgbmatrix`**, which discharges the obligation.

**Finding 2 — `pybluez-dartsnut` (GPL-2.0) is imported in-process.** The
license posture of this package is **fully resolved**; only the linkage question
remains.

Audit, 2026-11-02:

| Check | Result |
|---|---|
| `github.com/Dartsnut/pybluez` vs `github.com/pybluez/pybluez` master | **byte-identical** (`diff -rq`, no differences) |
| sdist vs upstream source files | identical; only `setup.py` and `README.md` differ |
| `.c`/`.h`/`.py` sources | identical (`cmp` on `bluetooth/*.py`, `bluez/*.c`) |
| Wheel + sdist published together | yes, same PyPI release |
| License | GPL-2.0 (`COPYING` identical to upstream) |

The fork's entire contribution is a **missing linux-aarch64 wheel** — upstream
publishes no prebuilt Raspberry Pi wheel, so `pip install pybluez` falls back to
the sdist and needs `libbluetooth-dev` on device.

**GPL-2.0 §3 is satisfied:** object code (wheel) and Corresponding Source
(sdist, plus the public repo) are published together.

**Relicensing is not available.** Copyright is upstream's — `setup.py` credits
Albert Huang, `macos/` carries Bea Lam's notices, and the repo has 42
contributors with no Dartsnut commits. Anyone reading "it is our own fork" as a
relicensing option (as an earlier draft of this ADR did) is wrong. GPL-2.0 is
fixed.

What remains open is only the **linkage boundary**: an in-process `import` of a
GPL-2.0 module. The conservative reading is that the importing program is a
derivative and must be GPL-compatible; the aggressive reading is that dynamic
import is mere aggregation. Nothing about publishing the fork changes this.

## Options for the outstanding findings

| # | Action | Cost | Effect |
|---|---|---|---|
| 1 | Publish the matrix source at `github.com/Dartsnut/rgbmatrix` and satisfy GPL-2.0 | Low — a public repo, already committed to | Finding 1 resolved |
| 2 | Replace `rgb_matrix` with a self-written HUB75 driver | High — weeks | Finding 1 resolved, no copyleft |
| 3 | ~~Relicense `pybluez-dartsnut`~~ | **Not available** — copyright is upstream's (42 contributors, none ours) | Ruled out |
| 4 | Replace `import bluetooth` with `bluetoothctl` subprocess calls | Medium | Finding 2 resolved by process boundary |
| 5 | Accept the in-process linkage and document it | Low | Complies on the aggressive reading; disclosed either way |

Recommended: **1 + 5**, with **4** as a later cleanup if the linkage question
ever needs to be closed definitively. Option 3 is struck: publishing the missing
wheels is a distribution contribution, not a copyright one, and gives Dartsnut
no relicensing rights.

## Notes

- `pygame-ce` is LGPL-2.1: dynamically linked and unmodified, so it does not
  reach our code. Do not vendor or patch it.
- `certifi` (MPL-2.0) is file-level copyleft; unmodified use is fine.
- `bridge`, `watchdog`, and `pydartsnut` are Dartsnut-authored binaries whose
  source is withheld for privacy reasons (see `README.md`). Under MIT for the
  firmware this is an aggregation question, not a copyleft one — but it should
  be stated explicitly to customers rather than left implied.

# Vendor Node instead of installing it from apt

**Status:** Superseded for new releases by [ADR 0006](0006-use-dartsnut-scratch-engine.md).

A firmware update that added the Scratch runtime to `system-packages.txt` took
**17 minutes** on a real device (2.1.1 → 2.2.0, measured 14:55–15:12). The cause
was not `npm ci` — that is ~35 s. It was apt.

## What this change removes

The authoritative figures come from apt itself, not from a dependency walk —
`apt-get install --print-uris -y nodejs npm` on a device with both packages
absent:

```
154 newly installed, 0 to remove
Need to get 0 B/20.1 MB of archives.
After this operation, 112 MB of additional disk space will be used.
```

| Measure | Result |
|---|---|
| `nodejs` + `npm` | **154 packages, 20.1 MB download, 112 MB unpacked** |
| `build-essential` among them? | **No** |
| base list (the 14 packages already in the list) | 16 packages, 13.7 MB |
| Official Node tarball (replaces `nodejs` + `npm`) | **1** file, 24.0 MB |

Earlier revisions of this ADR quoted 209 / 106.8 MB, 373 / 38.7 MB and
146 / 31.0 MB. All three came from dependency walks I wrote, which disagree with
each other and with apt because they resolve alternatives by guesswork. Only the
apt number is real: it is the set apt will actually fetch. The tarball is larger
than the 20.1 MB download, so the saving is **package count, disk, and the apt
index refresh** — not the transfer bytes.

## Why a 20.1 MB swap was worth 17 minutes

The transfer is not the cost. `install_system_packages.sh` calls `apt-get update`
whenever anything is missing, and on this image `/var/lib/apt/lists` holds
**149 MB** of `Packages` indices that must be refreshed first. Measured here,
with everything already cached, `apt-get update` alone takes **7.7–8.5 s** on a
healthy LAN. At device link speeds that is minutes of transfer before the 20.1 MB
is even fetched.

So removing `nodejs`/`npm` removes the reason `apt-get update` runs at all on an
otherwise-current device. That is the fix; the package bytes are incidental.

An earlier revision quoted 7 min 55 s for one apt step. That run overlapped other
apt jobs of mine and included lock contention, so the figure is retracted. The
149 MB index size and the repeatable 7.7–8.5 s are what the conclusion rests on.

**The strongest check:** `system-packages.txt` on this branch is byte-identical to
v2.1.1, the last release that updated in normal time. v2.2.0 was the only release
that ever added lines to it. A 2.1.1 -> 2.2.1 device therefore finds nothing
missing, `apt-get update` never runs, and the update is the 102 KB git delta alone.

## Measured A/B on one device

Same box, same network, nodejs/npm absent, only `system-packages.txt` differing:

| List | `update.sh` | apt step |
|---|---|---|
| **this branch** (identical to v2.1.1) | **8 s** | `already installed; skipping` |
| **v2.2.0** (with nodejs/npm/build-essential) | **69 s** | `Installing missing packages: nodejs npm` |

The apt install transaction alone ran **16:33:03 -> 16:33:46 = 43 s** (from
`/var/log/apt/history.log`), inside a 69 s `update.sh` — so ~26 s of the update
was the index refresh and the rest of the script. Both runs were on a warm
package cache and a healthy LAN. That is
the floor: a device with a cold cache, or on a link delivering tens of KB/s,
pays the same transaction plus the index refresh, which is where the 17 minutes
came from.

So the change turns a 69 s update (43 s of it apt) into 8 s,
on a device that already has the base packages. It is not a byte-count
improvement -- the 20.1 MB of packages is replaced by a 24 MB tarball, which is
larger -- it is the removal of a full apt run from the update path.

## `build-essential` was never part of it

It arrives with the **base** list, via `libgirepository1.0-dev`, and is absent
from the `nodejs`+`npm` set — confirmed above by apt's own output:

```
libgirepository1.0-dev -> gobject-introspection -> gobject-introspection-bin -> build-essential
```

Verified by deleting the package and reinstalling `libgirepository1.0-dev` alone:
it came straight back. Its line is removed from `system-packages.txt` because a
list should not name a package that is not its own requirement — but it is not a
saving, and it is excluded from every figure above.

## The other half of the update: git

| Path | Bytes |
|---|---|
| git delta for the release change (v2.1.1 → release), gzipped | **102 KB** |
| the same change as a `git archive` of the tree | 28.9 MB |
| the whole release tree, uncompressed | 63.6 MB (49.2 MB of it `uv`) |

The update is `git fetch` + `git reset --hard`, so it moves the delta — 102 KB.
Large files never move unless they change. `update.sh` completed in **16 s** on
the device once the apt step was a no-op.

That is why removing `nodejs`/`npm` should account for nearly all of the 17
minutes: the git half is kilobytes, so the apt half was almost everything. This
is inferred from those measurements, not from a stopwatch on a 2.1.1 device,
which was not available.

## What replaces it

Node is provisioned like the runtime already is: downloaded once, into
`/var/lib/dartsnut/node`, on the same launch worker, outside the checkout so
`git reset --hard` cannot remove it.

- `NODE_VERSION = "20.19.2"` and its sha256 are pinned in
  `runtime/scratch_runtime.py`. The tarball is verified against that hash before
  extraction — it becomes an executable the firmware launches, so the checksum
  is the trust boundary, not a nicety.
- `_node_bin()`/`_npm_bin()` prefer `<node_root>/bin/{node,npm}` and fall back to
  `PATH`, so a developer machine with its own Node still works.
- `core/app_defaults/sb3_main.py` resolves the same path. It is the second place
  that must know, because the launch shim `execvp`s Node directly.
- `system-packages.txt` loses `nodejs`, `npm` and `build-essential`.
- `npm ci` now runs with `TMPDIR` and `npm_config_cache` inside the runtime
  directory. The device's `/tmp` is a 454 MB tmpfs and the tree unpacks to
  ~324 MB, so the previous inheritance of `TMPDIR=/tmp` failed with a truncated
  `package.json` rather than a clear out-of-space error.

**Version pinning is deliberate.** The `gl` native binding is built per ABI:
v9.0.0-rc.10 publishes `node-v115` (Node 20) and `node-v127` (Node 22) prebuilds
but **nothing for `node-v137`** (Node 24). A floating version would turn an
install into a `node-gyp` compile. Bumping `NODE_VERSION` means checking that
both `gl` and `canvas` publish a matching prebuild first.

**Considered options:** keep apt and accept 17 minutes (the current state, and a
blocker for a low-exposure feature); keep apt but move it off the update path
(still forces an index refresh and 154 packages on first launch); use Bun (ruled
out — `gl` is built on NAN/V8 and Bun runs JavaScriptCore, so it fails with an
undefined V8 symbol; `gl-bun` is an experimental N-API fork with single-digit
weekly downloads); `--no-install-recommends` (no effect: the `node-*` packages
are hard dependencies).

**Accepted risks:** the device now downloads from `nodejs.org` at launch rather
than from the distro mirror, so a network that allows only Debian mirrors cannot
provision Scratch. Extraction needs ~50 MB free beside the archive and is
idempotent: the ABI probe gates it, and a partial extract leaves no `bin/node`,
so the next attempt re-runs. Node is no longer patched by the distro's security
updates; bumping `NODE_VERSION` is now our job.

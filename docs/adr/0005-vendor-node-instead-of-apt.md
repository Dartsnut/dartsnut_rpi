# Vendor Node instead of installing it from apt

**Status:** accepted

A firmware update that added the Scratch runtime to `system-packages.txt` took
**17 minutes** on a real device (2.1.1 → 2.2.0, measured 14:55–15:12). The cause
was not `npm ci` — that is ~35 s. It was apt.

Every figure below was measured on the device.

## What actually cost the time

`install_system_packages.sh` calls `apt-get update` only when a package is
missing, then installs. The index refresh is the expensive half, and it is
expensive because the metadata is large: **`/var/lib/apt/lists` is 149 MB** of
`Packages` indices on this image, refreshed across every configured suite.

`apt-get update` with everything already cached measured 7.7–8.5 s on a healthy
LAN. On a device link that delivers a few tens of KB/s, 149 MB of index is
minutes of transfer before a single package is fetched — on every device, every
time the package list changes.

An earlier revision of this ADR quoted 7 min 55 s for one apt step. That figure
came from a run overlapping other apt jobs of mine and included lock contention,
so it is not a clean measurement. The 149 MB index size and the repeatable
7.7–8.5 s are what the conclusion rests on.

So an update that adds one package to `system-packages.txt` pays a full apt
metadata refresh on every device, and the package transfer on top.

## What this change removes

| Measure | Result |
|---|---|
| base list closure (the 14 packages already in the list) | 508 packages |
| `nodejs` + `npm` closure | 449 packages, 60.0 MB |
| of those, already needed by the base list | 76 |
| **net new beyond the base list** | **373 packages, 38.7 MB** |
| Official Node tarball (replaces `nodejs` + `npm`) | **1** file, 24.0 MB |

The net figure is the one that matters, and it is why earlier drafts of this ADR
were wrong: they quoted a 209-package / 106.8 MB union for
`nodejs`+`npm`+`build-essential`, which double-counted a group the device already
pays for.

## `build-essential` was never part of it

It is in the **base** closure, via `libgirepository1.0-dev`, and absent from the
`nodejs`+`npm` closure:

```
libgirepository1.0-dev -> gobject-introspection -> gobject-introspection-bin -> build-essential

build-essential in base closure : True
build-essential in node closure : False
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
is inferred from those two measurements, not from a stopwatch on a 2.1.1 device,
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
(still pays 373 packages and 38.7 MB, plus a cold index refresh, on first
launch); use Bun (ruled out — `gl` is built on NAN/V8 and Bun runs
JavaScriptCore, so it fails with an undefined V8 symbol; `gl-bun` is an
experimental N-API fork with single-digit weekly downloads);
`--no-install-recommends` (no effect: the `node-*` packages are hard
dependencies).

**Accepted risks:** the device now downloads from `nodejs.org` at launch rather
than from the distro mirror, so a network that allows only Debian mirrors cannot
provision Scratch. Extraction needs ~50 MB free beside the archive and is
idempotent: the ABI probe gates it, and a partial extract leaves no `bin/node`,
so the next attempt re-runs. Node is no longer patched by the distro's security
updates; bumping `NODE_VERSION` is now our job.

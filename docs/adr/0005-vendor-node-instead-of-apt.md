# Vendor Node instead of installing it from apt

**Status:** accepted

A firmware update that added the Scratch runtime to `system-packages.txt` took
**17 minutes** on a real device (2.1.1 → 2.2.0, measured 14:55–15:12). The cause
was not `npm ci` — that is ~35 s. It was the apt transaction.

All figures below were measured on the device. The 209-package union was
reproduced by two independently written dependency walks that agree exactly:

| Component | Packages | Bytes |
|---|---|---|
| `nodejs` + `npm` + `build-essential` (what 2.2.0 shipped) | **209** | **106.8 MB** |
| `npm ci` (the runtime itself, at first launch) | — | 87 MB (content-addressed store) |
| Official Node tarball (replaces nodejs and npm) | **1** | **24.0 MB** |

**`build-essential` cannot be removed from the list.** It is a hard `Depends` of
`gobject-introspection-bin`, reached from `libgirepository1.0-dev`, which our
list already requires:

```
libgirepository1.0-dev -> gobject-introspection -> gobject-introspection-bin -> build-essential
```

Verified by removing the package and reinstalling `libgirepository1.0-dev` alone:
`build-essential` came straight back. Deleting its line from `system-packages.txt`
is therefore cosmetic — apt installs it regardless. It is still deleted, because
a list should not name a package that is not its own requirement, but it must not
be counted as a saving.

So the saving is `nodejs` + `npm` and their `node-*` dependencies, not the
209-package union. The net figure was not separately measured — the walks kept
timing out on the device — so this ADR does not quote one. What is certain is
the direction and the mechanism: the update no longer requests either package,
and a device that never launches a Scratch game now pays nothing at all.

The ratio against the 24 MB tarball is not the point, and an earlier draft of
this ADR overstated it. What matters is *when* the bytes are paid:

| | apt, during `update.sh` | Node, at first launch |
|---|---|---|
| before | nodejs + npm + their `node-*` deps | same transaction |
| after | **none of them** | 24.0 MB, 1 file |

A device that never launches a Scratch game now pays nothing at all, and the
17-minute update no longer touches Node. `build-essential` is unaffected either
way (see above), so it is excluded from both columns.

**The apt group was not the only cost.** Measured after this change, with the
apt step reduced to a no-op (`All required apt packages are already installed`,
1 s):

| Path | Bytes |
|---|---|
| git delta for the release change (v2.1.1 → release), gzipped | **102 KB** |
| the same change as a `git archive` of the tree | 28.9 MB |
| the whole release tree, uncompressed | 63.6 MB |

The update is a `git fetch` + `git reset --hard`, so it moves the delta, not the
tree — and the delta is tiny. `update.sh` completed in **16 s** on the device
under those conditions. That means the 17-minute figure was dominated by
`apt-get install` of the Node group, and removing it should account for nearly
all of the saving rather than a fraction. This is inferred from the two
measurements, not from timing a 2.1.1 device end to end.

The large files in the tree (`uv` alone is 49.2 MB of the 63.6 MB) never move
unless they change, which is why the delta stays small.

Node is now provisioned like the runtime: downloaded once, into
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
(still pays 209 packages and 106.8 MB on first launch); use Bun (ruled out — `gl` is built on
NAN/V8 and Bun runs JavaScriptCore, so it fails with an undefined V8 symbol;
`gl-bun` is an experimental N-API fork with single-digit weekly downloads);
`--no-install-recommends` (no effect: the 61 `node-*` packages are hard
dependencies).

**Accepted risks:** the device now downloads from `nodejs.org` at launch rather
than from the distro mirror, so a network that allows only Debian mirrors cannot
provision Scratch. Extraction needs ~50 MB free beside the archive and is
idempotent: the ABI probe gates it, and a partial extract leaves no `bin/node`,
so the next attempt re-runs. Node is no longer patched by the distro's security
updates; bumping `NODE_VERSION` is now our job.

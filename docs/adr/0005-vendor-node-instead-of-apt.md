# Vendor Node instead of installing it from apt

**Status:** accepted

A firmware update that added the Scratch runtime to `system-packages.txt` took
**17 minutes** on a real device (2.1.1 → 2.2.0, measured 14:55–15:12). The cause
was not `npm ci` — that is ~35 s. It was the apt transaction.

All figures below were measured on the device, and the union was reproduced by
two independently written dependency walks that agree exactly:

| Component | Packages | Bytes |
|---|---|---|
| `nodejs` + `npm` + `build-essential`, **deduped union** (what apt pays) | **209** | **106.8 MB** |
| `npm ci` (the runtime itself, at first launch) | — | 87 MB (content-addressed store) |
| Official Node tarball (replaces the whole first row) | **1** | **24.0 MB** |

The union is the number that matters: apt installs it once, not the three groups
summed. 209 packages and 106.8 MB during `update.sh`, for a feature most devices
never open, is a Debian packaging cost rather than a Scratch one.

Per-group figures are deliberately not listed. They move by a few packages and
several MB depending on whether `--no-recommends` is passed, which is a
measurement-method detail rather than something a reader should have to weigh.
The union is stable and is the cost apt actually incurs.

That is ~4.4× the 24 MB tarball, not the order of magnitude an earlier draft of
this ADR claimed. The decisive change is not the ratio but *when* it is paid:

| | apt during update | Node at first launch |
|---|---|---|
| before | 106.8 MB, 209 packages | part of the same apt group |
| after | **0 bytes** | 24.0 MB, 1 file |

A device that never launches a Scratch game now pays nothing at all, and the
17-minute update becomes an update that does not touch Node.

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

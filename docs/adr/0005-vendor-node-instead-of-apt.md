# Vendor Node instead of installing it from apt

**Status:** accepted

A firmware update that added the Scratch runtime to `system-packages.txt` took
**17 minutes** on a real device (2.1.1 → 2.2.0, measured 14:55–15:12). The cause
was not `npm ci` — that is ~35 s. It was the apt transaction:

| Component | Packages | Bytes |
|---|---|---|
| `nodejs` + `npm` + `build-essential` (dependency union) | **519** | **186 MB** |
| `npm ci` (the runtime itself) | — | 88 MB |
| Official Node tarball | **1** | **24 MB** |

519 packages is not a Scratch cost, it is a Debian packaging cost: `npm` alone
pulls 67 `node-*` packages, and `build-essential` pulls 103. On a link that
delivers the update in 17 minutes, bytes are the only thing that matters.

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
(still pays on first launch, still 186 MB); use Bun (ruled out — `gl` is built on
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

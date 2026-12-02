# ADR 0006 — Use the Dartsnut Scratch engine

- **Status:** Accepted
- **Deciders:** Dartsnut engineering

Scratch projects are games or widgets. Use the pinned `pydartsnut-scratch`
package in the usual per-app Python environment. The engine owns panel input,
game controls, and display-only widget rendering. The firmware supplies the
launcher and dependency manifest, and refreshes them in existing installs
without changing the project, sidecar, or player data. A prepared environment
can launch offline. First-time setup may need to fetch the engine, its
packages, and a compatible Python interpreter.

This supersedes the choice of bundled runtime in [ADR 0001](0001-scratch-runtime-agpl.md)
and the provisioning decisions in [ADR 0004](0004-provision-scratch-runtime-at-launch.md)
and [ADR 0005](0005-vendor-node-instead-of-apt.md). The current firmware omits
the Node runner, npm provisioning, and the dedicated virtual display. Earlier
releases remain subject to their original license obligations.

## Upgrading from the Node runtime

The updater disables and removes the old virtual display service. Existing
copies of `/var/lib/dartsnut/node` and `/var/lib/dartsnut/scratch-runtime` are
unused by the new firmware and may remain on disk. There is no required
retention period. Reclaiming that disk space is optional (issue #91).

To roll back, preserve the app directory and user data and reapply the previous
firmware's service units. Offline Scratch playback on v2.2.1 requires its
already-provisioned Node runtime.

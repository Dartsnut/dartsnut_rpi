# Provision the Scratch runtime at launch, not at boot

**Status:** accepted

**Numbering:** this ADR is `0003` relative to this branch. The sibling branch
`fix/app-env-reset-at-launch` also ships a `0001`; renumber on whichever lands
second.

Launching a Scratch (`.sb3`) game used to require a shared Node runtime that was
installed in the background at boot and retried until it succeeded. Every device
paid for it: `npm ci` downloads ~300 MB and runs ~35 s on a Pi, and a firmware
update that changed the runner or its pins re-ran it on every device. A device
that never launches a Scratch game still paid, and so did every device on every
runtime change.

The runtime is now installed by the launch that needs it:

- `start_game_process` checks `scratch_runtime.is_installed()` for a Scratch game
  and, when it is false, calls `scratch_runtime.start_install_async()` and
  returns `{"game_id": ..., "runtime_setup_pending": True}`.
- The install runs on a background worker, so the 30 FPS display loop never
  blocks on `npm ci`.
- The panel shows `SETTING UP SCRATCH` (persistent snackbar); the picker keeps
  its loading frame. On success the worker sets `ctx.start_game`/`ctx.game_id`
  and the display loop relaunches, which is the same relaunch contract
  `reset_app_environment_async` uses. On failure the panel shows
  `FAILED TO SETUP SCRATCH` and the next launch retries.
- A second launch during an install joins the running one instead of stacking a
  second `npm ci`; `_install_inflight` guarantees there is never more than one.
- A device with no Node at all gets `GAME UNAVAILABLE` and no install is
  started, because no amount of retrying fixes a missing binary.
- A sideloaded `.sb3` (a websocket RPC with no display and no relaunch path)
  starts the same background install and still fails with "the Scratch runtime is
  not ready; try again shortly", so the app retries instead of the device
  silently waiting.
- Node itself stays in `system-packages.txt`. Only `npm ci` is deferred.

**Considered options:** keep boot provisioning (every device pays ~35 s and
~300 MB per runtime change for a feature few launch); install inline on the
display thread (freezes the panel for ~35 s); refuse the launch and require a
second tap after provisioning completes in the background (throws away the
user's intent and needs two identical snackbars); install Node lazily too
(requires `apt-get install` from the app process — sudo, dpkg locks, and a much
longer, less recoverable first-launch window); warm the runtime when a Scratch
game is downloaded rather than launched (reintroduces fleet-wide cost on the
sync path for a device that never taps a Scratch game).

**Accepted risks:** a device that is offline the first time someone launches a
Scratch game shows `FAILED TO SETUP SCRATCH` where boot provisioning would have
succeeded in the background once the network came back. There is no background
retry any more: the user's next launch is the retry. The runtime also stays
missing until someone launches a Scratch game, so the first launch after a
firmware that changes the runner is always slow.

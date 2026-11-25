# Reset an app environment at launch instead of refusing to start

- **Status:** Accepted
- **Deciders:** Dartsnut engineering

Launching an app whose environment was not ready (missing interpreter, or a stamp
that no longer matched the app's metadata) used to log a refusal and return
immediately, leaving the user with a menu that bounced back and no explanation.
We now reset the environment at launch and start the app once it is ready.

- Games reset on a background worker and relaunch through `ctx.start_game`; the
  picker keeps a loading frame up and never blocks the 30 FPS display loop.
- Widgets reset on a throttled background worker (one attempt per 30s, three per
  boot) because the widget loop retries a process-less widget every frame.
- A launch-time reset passes `mark_failed=False`, so a failed reset does not write
  the setup-failed stamp that would escalate the next sync into a full app
  download.
- Resets publish `downloading` then `error`, and show a `SETTING UP ENVIRONMENT`
  snackbar replaced by `FAILED TO RESET ENVIRONMENT` on failure.

**Considered options:** inline reset on every path (blocks the display loop for
the length of `uv sync`); keep refusing and rely on the download path (it only
fires when the app directory is missing, not when the environment is stale);
re-download the app on a failed reset (a download storm on a flaky network for
what is usually a stale stamp).

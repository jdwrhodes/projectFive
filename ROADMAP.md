# projectFive roadmap

## 2.0

### Run as a supervised service (survives restarts)

Today the app is started as a bare background process
(`.venv/bin/python app.py`). If the process or the container restarts, the
monitoring stops and nothing brings it back — silently, which is the worst
possible failure mode for an uptime tool.

**Goal:** the app runs under `s6-supervise`, the same supervisor that already
runs code-server in this container, so it starts on boot, restarts on
crash, and gets supervised logging for free.

**Plan:**

1. Create an s6 `longrun` service, e.g.
   `/etc/s6-overlay/s6-rc.d/svc-projectfive/`:
   - `type` → `longrun`
   - `run` → a `#!/usr/bin/with-contenv bash` script that cds to
     `/config/workspace/projectFive` and execs
     `.venv/bin/python app.py` (venv already exists; if missing, the script
     should create it and install deps via `uv`)
   - `dependencies.d/` → `depends.d` (or equivalent ordering) so it starts
     after the network is up
2. Enable it by adding `svc-projectfive` to the user bundle:
   `/etc/s6-overlay/s6-rc.d/user/contents.d/svc-projectfive`
3. **Persistence problem:** `/etc/s6-overlay` lives in the image layer and is
   lost when the container is rebuilt (only `/config` persists). This image
   supports custom init scripts in `/custom-cont-init.d/` (see
   `init-custom-files`): store the service registration script there — or in
   `/config` — so a rebuild re-installs the service on next boot. Verify
   `/custom-cont-init.d` itself survives rebuilds; if not, keep the script in
   `/config` and document a one-line re-link step.
4. Decide the bind address at the same time: keep `127.0.0.1` (accessed via
   code-server's `/proxy/8000/`) or switch to `0.0.0.0` if direct LAN access
   is wanted (then revisit the no-auth caveat below).
5. Smoke test: `s6-rc` restart of the container → monitor checks resume
   without manual intervention; stripes keep filling.

## Backlog (unscheduled ideas)

- **Incident log** — a history view of state transitions (up→down with
  duration, down→up recovery), not just the latest check per monitor
- **Notifications** — email / webhook / ntfy when a monitor flips state
- **Auth or read-only mode** — the app is unauthenticated by design (see
  README); fine behind code-server's login, but needed before any direct
  network exposure
- **Theme toggle** — light/dark, persisted in `localStorage` (as with
  projectFour's mute preference)
- **Check methods beyond GET** — expected status code, method, and keyword
  match in the response body

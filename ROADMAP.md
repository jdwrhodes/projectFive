# projectFive roadmap

## v1.x evaluation (Dec 2026)

**What's solid**

- Self-contained single-page frontend: no build step, works served at root,
  behind a path-prefix proxy (code-server), and from `file://`
- Stripe history, pills, and stats make state readable at a glance; dark
  theme consistent with the project series
- Async scheduler checks all due monitors concurrently without blocking;
  graceful shutdown; sync button re-aligns schedules
- Correct HTTP semantics (201/204/404/422), input validation, URL-scheme
  checks, indexed queries, and history pruning keep the DB small and fast

**Weak spots (the 2.0 opportunity list below grows from these)**

- Incidents and active downtime are tracked, but there is no incident-history
  or monitor-detail view and no latency trend
- Per-check data is only reachable via hover tooltips — no detail view,
  no latency trend, no check log table
- Monitors can't be edited; deleting loses all history; delete uses the
  native `confirm()` dialog
- Status is signaled by color alone; zero ARIA/keyboard paths; the browser
  tab shows a static title, so incidents aren't visible from outside the page
- No auth or rate limiting: anyone who can reach the server can mutate
  state — or use it as a request amplifier against arbitrary URLs
- Supervised-service files and an installer are included, but activation
  requires writable s6/custom-init directories; default SQLite journaling and
  no automated backups remain
- Tests cover core state transitions and API behavior; more scheduler and
  concurrency coverage would help

## 2.0 plan

### A. Reliability & operations

1. **Supervised service** — run under s6 so monitoring survives restarts
   (detailed plan below)
2. **Flap-safe verdicts** — require N consecutive failures (default 2) to
   flip DOWN and 1 success to recover; prevents false alarms from blips
3. **`GET /health`** — liveness + scheduler heartbeat (seconds since last
   tick); the environment already probes for it
4. **DB durability** — WAL journal mode; periodic backup via the SQLite
   backup API, keep the newest N
5. **Automated tests** — pytest for CRUD/validation, due-time logic, sync,
   and flap verdicts
6. **Env-based config** — host, port, DB path, tick, timeout via env vars
   with current constants as defaults

### B. Deeper monitoring

7. **Incident log** — record state transitions (started/resolved/duration/
   reason); show "down for 12 min" on the card; incidents history section
8. **Degraded state** — per-monitor (or global) latency threshold; slow-but-up
   renders amber DEGRADED instead of plain UP
9. **Richer check definitions** — expected status code(s), optional body
   keyword match (catches "200 but error page"), custom method/headers
10. **SSL certificate expiry** — days remaining per HTTPS monitor, warn
    under 14 days
11. **Notifications** — ntfy / webhook (Slack, Discord) / email on state
    change and recovery, with cooldowns to prevent spam
12. **Maintenance windows** — suppress notifications and gray stripes during
    planned downtime

### C. UI / UX

13. **Monitor detail view** — click a row → full check table (time, status,
    latency, error), latency trend chart (canvas, projectFour-style), and
    its incidents
14. **Time-range views** — 24 h / 7 d stripes (pairs with rollups, #27)
15. **Status in the tab title** — `document.title` shows "⚠ 2 down" /
    "✓ all up"; optionally a colored favicon so incidents are visible from
    any open tab
16. **Monitor editing** — change name/URL/interval in place, history intact
17. **Themed confirm dialog** — replace native `confirm()` with a modal
    matching the design system
18. **Responsive/mobile pass** — stacked cards under ~640 px, touch-sized
    targets, stripes that condense instead of squashing
19. **Accessibility** — don't rely on color alone: symbols/text on stripes
    and pills, `aria-live` announcements for status changes, focus-visible
    styles, keyboard-reachable check details, semantic list markup
20. **Theme toggle** — light/dark persisted in `localStorage` (as with
    projectFour's mute preference)
21. **Summary chips as filters** — click "2 down" to show only down monitors
22. **Loading & empty-state polish** — skeleton rows on first fetch,
    friendlier first-run state, retry button on the API-error banner

### D. Access & security (required before exposing beyond code-server)

23. **Optional auth** — env-configured token/password; separate read-only
    viewer token for sharing status without mutation rights
24. **Rate limiting** — on mutating endpoints (create/check/check-all/
    delete) to protect monitored sites from being hammered via this server
25. **Public status page** — read-only JSON + minimal HTML at a token URL

### E. Bigger / optional

26. **Groups & tags** — organize monitors, per-group summary chips
27. **History rollups** — hourly/daily aggregates so 30 d/90 d views stay
    fast despite the 2000-check retention
28. **Schema migrations** — tiny versioned migration helper (2.0 adds
    incidents, settings, rollup tables/columns)
29. **Dockerfile + compose** — reproducible deployment outside this container

### Suggested first wave

Highest value for effort, in order: **#2 flap-safe verdicts + #7 incidents**
(what an uptime tool *claims* becomes true), **#13 detail view** (the data is
already collected — it's pure UX), **#1 supervised service** (trustworthy
24/7), **#19 accessibility + #15 tab title** (cheap, high polish), then
**#23/#24 auth + rate limiting** before any non-LAN exposure.

## Supervised service — detailed plan (item 1)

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
   is wanted (then revisit the no-auth caveat, item 23).
5. Smoke test: restart the container via `s6-rc` → monitor checks resume
   without manual intervention; stripes keep filling.

## Shipped since v1.0

- v1.0 — uptime monitor: backend, status page, stripes, sync button
  (see `git log`)
- v1.1 — flap-safe verdicts, incident tracking, `/health`, automated tests,
  and a supervised-service installer. Service activation depends on writable
  s6 and custom-init directories.

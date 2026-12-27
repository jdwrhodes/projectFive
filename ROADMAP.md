# projectFive roadmap

## Status summary

**Version:** v1.x — `main` @ `d8ce722` (2026-12-24)

**What v1.x shipped:** an uptime monitor with a self-contained status page —
monitor CRUD, an async scheduler, stripe history, uptime/latency stats — plus
the v1.1 reliability pass: flap-safe verdicts, an incident backend,
`GET /health`, a pytest suite, s6 service files + installer, and a Dockerfile
+ Compose with GHCR publishing. See *Shipped in v1.x* below for the record.

**Current operational state:**

- The app runs **manually** (`.venv/bin/python app.py`), **not** s6-supervised;
  the service files exist but activation has not been verified (Wave 1a).
- The Docker image `ghcr.io/jdwrhodes/projectfive` is published to GHCR
  **only on pushes to main** (`.github/workflows/publish-image.yml`, tags
  `:latest` + `:<sha>`); Compose pulls `:latest` and publishes host port
  **8001 → container 8000**.
- The app binds `0.0.0.0:8000` by default with **no auth** — any exposure
  beyond a LAN you control is gated on Wave 2.

**Marker system** (used consistently below):

- ✅ — shipped, in `main`
- 🟡 — partial: pieces shipped, remaining work tracked in a wave
- ⬜ — planned, not started

## Shipped in v1.x (record — no longer planned work)

Version history: v1.0 — uptime monitor (backend, status page, stripes, sync
button); v1.1 — the reliability + deployment pass recorded here.

- ✅ **Flap-safe verdicts** — a monitor flips DOWN only after
  `FAILURE_THRESHOLD = 2` consecutive failures (`next_verdict()` in
  `app.py`); one success recovers it. Tested.
- ✅ **`GET /health`** — liveness + scheduler heartbeat
  (`scheduler_running`, `last_tick_age_seconds`, `failure_threshold`);
  returns 503 when the scheduler is not running. Tested.
- ✅ **Incident backend** — `incidents` table with open/resolve lifecycle
  (one open incident per monitor, enforced by a unique partial index),
  `GET /api/monitors/{id}/incidents`, `active_incident` on the monitor
  payload, and "down for X" on the status card; legacy databases are
  backfilled on startup. Tested. *The UI history section is still missing —
  that piece lives in Wave 4a.*
- ✅ **Dockerfile + Compose** — `Dockerfile` (python:3.12-slim; sets
  `PROJECTFIVE_DB_PATH=/data/monitors.db` and creates `/data`, but has no
  `VOLUME` directive), `compose.yaml` (published image, `restart:
  unless-stopped`, publishes `8001:8000`; persistence comes from the named
  volume `projectfive-data` mounted at `/data`),
  and a GitHub Actions workflow pushing `linux/amd64` `:latest` + `:<sha>`
  to GHCR on every push to main. *No HEALTHCHECK and no test gate yet —
  Waves 1f/1e.*
- 🟡 **Supervised service** — `service/run` + `service/type` (longrun) +
  installer script exist (see the appendix), but the service is **not
  verified active**; the app still runs as a bare background process.
  Remaining work: Wave 1a.
- 🟡 **Automated tests** — the pytest suite covers verdict transitions, the
  incident lifecycle, legacy-schema backfill, `check_once` via MockTransport,
  `/health`, and API CRUD/validation/incidents. *Untested: the scheduler
  loop, `due_monitors`, check-all, and concurrency.* Remaining coverage work
  folds into Wave 1e and later waves.
- 🟡 **Env config** — `PROJECTFIVE_HOST` (default `0.0.0.0`),
  `PROJECTFIVE_PORT` (default `8000`), and `PROJECTFIVE_DB_PATH` are
  configurable. *Tick (5 s), check timeout (10 s), failure threshold (2),
  stats window (100), retention (2000/monitor), and the monitor interval
  bounds (15 s – 3600 s) are hardcoded constants.* Remaining work:
  Wave 1c.

## v1.x evaluation (updated)

**What's solid**

- Self-contained single-page frontend: no build step, works served at root,
  behind a path-prefix proxy (code-server), and from `file://`
- Stripe history, pills, and stats make state readable at a glance; dark
  theme consistent with the project series
- Async scheduler checks all due monitors concurrently without blocking;
  graceful shutdown; sync button re-aligns schedules
- Correct HTTP semantics (201/204/404/422), input validation, URL-scheme
  checks, indexed queries, and history pruning keep the DB small and fast
- The reliability pass landed and is tested: flap-safe verdicts, incident
  tracking with legacy backfill, `/health`, and a pytest suite for the core
  state machine
- Deployable outside this container: Dockerfile + Compose + GHCR publish on
  pushes to main

**Weak spots (the wave plan below grows from these)**

- Incidents are tracked and exposed via API, but there is no
  incident-history or monitor-detail view and no latency trend (backend
  done, UI missing)
- Per-check data is only reachable via hover tooltips — no detail view, no
  check log table
- Monitors can't be edited; deleting loses all history; delete uses the
  native `confirm()` dialog
- Status is signaled by color alone; zero ARIA/keyboard paths; the browser
  tab shows a static title, so incidents aren't visible from outside the page
- No auth, no rate limiting, wildcard CORS, and no SSRF guard: anyone who
  can reach the server can mutate state — or use it to probe arbitrary URLs
  (the scheme check is http/https only, and redirects are followed)
- Supervised-service files ship but activation is unverified; SQLite runs in
  the default journal mode with no automated backups
- CI publishes the image without running the test suite, and the Dockerfile
  has no HEALTHCHECK
- Tests cover core state transitions and API behavior; scheduler, due-time,
  and concurrency coverage is missing

## 2.0 plan — dependency-ordered waves

The old flat 1–29 list is replaced by five waves. Items carry stable IDs
(`1a`, `2b`, …); dependencies are stated inline, and the old numbering is
mapped in *Where the old items went*. Every planned item appears in exactly
one wave.

### Wave 1 — Foundations & trust (the first wave; prerequisites, not features)

Everything here makes later work safe: the service must survive restarts,
the schema must be versioned before new tables land, knobs must be
configurable, data must be recoverable, and images must be gated on tests.

- **1a. 🟡 Verify/activate the supervised service + smoke test** — run the
  installer, bring the service up, and prove it survives a process kill and
  a container restart (details in the appendix). *Depends on nothing; do
  first — monitoring that dies silently is worthless.*
- **1b. ⬜ Versioned schema migrations** — a tiny migration helper with a
  version table. Schema changes so far are unversioned: the
  `state`/`consecutive_failures` columns were added ad-hoc (`ALTER TABLE` +
  backfill inside `init_db`), and the `incidents` table was introduced with
  an idempotent `CREATE TABLE IF NOT EXISTS` — neither path records a
  version. This must precede every new table or column: richer checks (3b),
  notification settings/cooldowns (3d), groups (5a), rollups (5b), config
  export/import (5d), and non-HTTP check types (5e).
  *Depends on nothing.*
- **1c. 🟡 Finish env-based config** — env vars for scheduler tick, check
  timeout, failure threshold, stats window, retention, and a new degraded
  latency threshold (for 3a; no existing constant to default to), keeping
  the current constants as defaults. The 15 s – 3600 s monitor interval
  bounds stay fixed. *Depends on nothing.*
- **1d. ⬜ DB durability** — WAL journal mode; periodic backups via the
  SQLite backup API keeping the newest N; and an explicit **restore test**
  (restore a backup into a fresh DB and verify contents) — an untested
  restore path is not a backup. *Depends on nothing.*
- **1e. ⬜ CI test gate** — run pytest in GitHub Actions **before** the GHCR
  publish step (the publish workflow currently ships untested images); grow
  the suite to cover the scheduler, `due_monitors`, check-all, and
  concurrency. *Depends on nothing; gates every future push.*
- **1f. ⬜ Docker HEALTHCHECK** — probe `GET /health` from the Dockerfile so
  a wedged scheduler is visible to Docker/Compose instead of silent.
  *Depends on `/health` (shipped).*

### Wave 2 — Security before exposure

The app binds `0.0.0.0` by default, so **this wave gates any non-LAN
exposure**. Items are independent of each other except where noted.

- **2a. ⬜ Auth** — env-configured admin token/password for mutations, plus
  a separate **read-only viewer token** for sharing status. One token
  system: the public status page (5c) builds on the viewer token rather
  than inventing a second scheme.
- **2b. ⬜ Rate limiting** — on mutating endpoints (create/check/check-all/
  delete) so this server can't be used to hammer the monitored sites.
- **2c. ⬜ SSRF / private-IP guard on monitor URLs** — *new, distinct from
  rate limiting*: block localhost, loopback/private/reserved ranges, and
  cloud-metadata IPs (e.g. 169.254/16), resolve DNS before connecting, and
  re-validate every redirect hop (`follow_redirects` is on today). Decide
  the policy for LAN monitoring — a primary use case — e.g. always block
  metadata/link-local and make private-range blocking a configurable strict
  mode.
- **2d. ⬜ CORS tightening** — replace wildcard origins/methods/headers
  with same-origin plus whatever `file://` support the page still needs.

### Wave 3 — Monitoring depth

- **3a. ⬜ Degraded state** — per-monitor (or global) latency threshold;
  slow-but-up renders amber DEGRADED instead of plain UP. *Depends on 1c
  (degraded latency threshold knob); the per-monitor variant additionally
  depends on 1b (new column needs migrations).*
- **3b. ⬜ Richer check definitions** — expected status code(s), optional
  body keyword match (catches "200 but error page"), custom method/headers.
  *Depends on 1b (new columns need migrations).*
- **3c. ⬜ SSL certificate expiry** — days remaining per HTTPS monitor,
  warn under 14 days.
- **3d. ⬜ Notifications** — ntfy / webhook (Slack, Discord) / email on
  state change and recovery, with cooldowns to prevent spam.
- **3e. ⬜ Maintenance windows** — suppress notifications and render gray
  stripes during planned downtime. *Depends on 3d (there is nothing to
  suppress without notifications); the gray-stripe variant extends the
  already-shipped stripe rendering.*

### Wave 4 — UI/UX

- **4a. ⬜ Monitor detail view** — click a row → full check table (time,
  status, latency, error), a latency trend chart (canvas, projectFour-
  style), and **that monitor's incident history**. This absorbs the old #7
  incident-history UI: the backend (`/incidents`) is already shipped; only
  the frontend is missing. *No new API needed.*
- **4b. ⬜ Monitor editing** — PUT/PATCH name/URL/interval in place with
  history preserved (deleting currently loses everything).
- **4c. ⬜ Time-range views** — 24 h / 7 d stripes. *Depends on history
  rollups (5b) or sampling: retention is 2000 checks per monitor and the
  checks API caps at 500 rows per request, so a full 24 h at the minimum
  15 s interval (5760 checks) is not reachable from raw checks.*
- **4d. ⬜ Accessibility + tab title + favicon** — symbols/text on stripes
  and pills (no color-alone signaling), `aria-live` status announcements,
  focus-visible styles, keyboard-reachable check details, semantic markup;
  `document.title` shows "⚠ 2 down" / "✓ all up"; optional colored favicon
  so incidents are visible from any open tab.
- **4e. ⬜ Themed confirm dialog** — replace native `confirm()` with a
  modal matching the design system.
- **4f. ⬜ Responsive/mobile pass** — stacked cards under ~640 px,
  touch-sized targets, stripes that condense instead of squashing.
- **4g. ⬜ Theme toggle** — light/dark persisted in `localStorage`.
- **4h. ⬜ Summary chips as filters** — click "2 down" to show only down
  monitors. This is the filter mechanism groups (5a) will reuse.
- **4i. ⬜ Loading & empty-state polish** — skeleton rows on first fetch,
  friendlier first-run state, retry button on the API-error banner.

### Wave 5 — Bigger / optional

- **5a. ⬜ Groups & tags** — organize monitors with per-group summary
  chips; groups **are** the filter mechanism (the chips from 4h become the
  group filter UI). *Depends on 1b (new tables/columns).*
- **5b. ⬜ History rollups** — hourly/daily aggregates so 30 d / 90 d views
  stay fast despite the 2000-check retention. *Depends on 1b; prerequisite
  for long-range 4c.*
- **5c. ⬜ Public status page** — read-only JSON + minimal HTML, built on
  the read-only viewer token from 2a (one auth system, not a separate
  scheme). *Depends on 2a.*
- **5d. ⬜ Config export/import** — dump/restore monitors (and settings)
  as JSON.
- **5e. ⬜ Non-HTTP check types** — TCP / DNS probes. Decide the scope
  explicitly before building; the check-definition schema from 3b should
  stay compatible.
- **5f. ⬜ Dependency pinning + semver releases** — pin the Dockerfile's pip
  installs (currently unpinned), tag releases semver alongside `:latest` /
  `:<sha>`, and keep a changelog.
- **5g. ⬜ Structured logging** — the scheduler currently logs only startup
  and exceptions; emit structured records for checks, verdicts, and
  incidents.

### Where the old items went (merges & dedup)

| Old # | Item | New home |
| --- | --- | --- |
| 1 | Supervised service | 🟡 files shipped → **1a** (verify/activate) |
| 2 | Flap-safe verdicts | ✅ shipped |
| 3 | `GET /health` | ✅ shipped |
| 4 | DB durability | **1d** (+ explicit restore test, new) |
| 5 | Automated tests | 🟡 core shipped → remaining coverage in **1e** |
| 6 | Env-based config | 🟡 host/port/DB shipped → **1c** finishes it |
| 7 | Incident log | ✅ backend shipped → UI folded into **4a** |
| 8 | Degraded state | **3a** |
| 9 | Richer checks | **3b** |
| 10 | SSL expiry | **3c** |
| 11 | Notifications | **3d** |
| 12 | Maintenance windows | **3e** (depends on 3d) |
| 13 | Monitor detail view | **4a** |
| 14 | Time-range views | **4c** (depends on rollups **5b** or sampling) |
| 15 | Status in tab title | **4d** (merged with accessibility) |
| 16 | Monitor editing | **4b** |
| 17 | Themed confirm dialog | **4e** |
| 18 | Responsive/mobile pass | **4f** |
| 19 | Accessibility | **4d** (merged with tab title/favicon) |
| 20 | Theme toggle | **4g** |
| 21 | Summary chips as filters | **4h** — becomes the filter mechanism for **5a** |
| 22 | Loading & empty-state polish | **4i** |
| 23 | Optional auth | **2a** — viewer token also powers **5c** (one token system) |
| 24 | Rate limiting | **2b** |
| 25 | Public status page | **5c** (depends on **2a**, not a separate scheme) |
| 26 | Groups & tags | **5a** — groups are the filters (merge with **21**) |
| 27 | History rollups | **5b** |
| 28 | Schema migrations | **1b** (moved up — unversioned ad-hoc changes: `ALTER TABLE` + backfill for columns, idempotent `CREATE TABLE` for incidents; must precede new tables) |
| 29 | Dockerfile + compose | ✅ shipped → gaps: **1e** (CI gate), **1f** (HEALTHCHECK) |

New items with no old counterpart: **1e** CI test gate, **1f** Docker
HEALTHCHECK, **2c** SSRF guard, restore testing inside **1d**, **5d**
config export/import, **5e** non-HTTP checks, **5f** dependency pinning,
**5g** structured logging.

## Suggested first wave: Wave 1, in order

1. **1a — verify/activate the supervised service.** Everything after this
   assumes the app runs unattended; today it is a bare background process
   that dies silently on restart — the worst failure mode for an uptime tool.
2. **1b — schema migrations.** Schema changes so far are unversioned (the
   `state`/`consecutive_failures` columns were `ALTER`ed and backfilled ad
   hoc; the incidents table was an idempotent `CREATE TABLE`); every later
   wave that adds tables or columns (3b, 3d, 5a, 5b, 5d, 5e) needs the
   versioned helper first, and retrofitting it gets harder as databases
   age.
3. **1c — env-based config.** Wave 3 thresholds and every future tunable
   should be configuration, not code edits; doing it now keeps those waves
   clean.
4. **1d — WAL + backups + restore test.** Data durability is independent of
   features, and an untested restore is not a backup.
5. **1e — CI test gate.** Images already publish to GHCR on every push to
   main without running pytest; gate the publish before adding more surface
   area.
6. **1f — Docker HEALTHCHECK.** One line now that `/health` exists; makes
   the container self-diagnosing from day one.

None of these are features — they are prerequisites that make the feature
waves safe to build on.

## Appendix: supervised service — detailed plan (corrected)

Most of the old plan is already implemented; what remains is verification.

**What exists:**

- `service/run` — a `#!/usr/bin/with-contenv bash` script that cds to
  `PROJECT_DIR` (default **`/config/.config/workspace/projectFive`**,
  overridable via `PROJECTFIVE_DIR`; the old plan's
  `/config/workspace/projectFive` was wrong), creates the venv with `uv` if
  missing, and drops to the project user via `s6-setuidgid` when started as
  root.
- `service/type` (`longrun`) and `service/dependencies.d/init-services`
  (ordered after init-services).
- `scripts/install-projectfive-service.sh` — installs the service to
  `/etc/s6-overlay/s6-rc.d/svc-projectfive`, enables it in the user bundle,
  and copies itself to `/custom-cont-init.d/install-projectfive.sh` so a
  container rebuild re-registers the service.

**Remaining steps (Wave 1a):**

1. Run `sudo scripts/install-projectfive-service.sh`, then
   `s6-rc -u svc-projectfive`.
2. **Verify activation** (the step the old plan was missing): `s6-rc -a`
   lists `svc-projectfive` as running; `curl` of `/health` returns 200 with
   a fresh `last_tick_age_seconds`; kill the python process and confirm s6
   restarts it; restart the container and confirm the service comes back
   without manual intervention and the stripes keep filling.
3. Persistence caveat: `/etc/s6-overlay` lives in the image layer; if
   `/custom-cont-init.d` does not survive rebuilds in this environment,
   keep a copy of the installer under `/config` and document the one-line
   re-run step.
4. Bind address: the shipped default is `0.0.0.0:8000` (the old plan's
   "keep 127.0.0.1" advice predates it). LAN exposure is acceptable without
   auth; anything beyond that is gated on Wave 2.
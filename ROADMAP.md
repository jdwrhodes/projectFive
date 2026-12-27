# projectFive roadmap

## Status summary

**Version:** v1.x baseline — `main` @ `d8ce722` (2026-12-24); 2.0 wave work
in progress (see *Progress log* below).

**What v1.x shipped:** an uptime monitor with a self-contained status page —
monitor CRUD, an async scheduler, stripe history, uptime/latency stats — plus
the v1.1 reliability pass: flap-safe verdicts, an incident backend,
`GET /health`, a pytest suite, s6 service files + installer, and a Dockerfile
+ Compose with GHCR publishing. See *Shipped in v1.x* below for the record.

**Wave progress so far:** Wave 1 (foundations) is complete — **1b–1f
shipped ✅**, **1a deferred by decision ⏸**. Wave 2 has started: **2a
(auth) shipped ✅**; 2b–2d still open ⬜. Waves 3–5 are unchanged. The
pytest suite grew from 8 to **50** tests across these items.

**Current operational state:**

- The app is distributed as a **Docker container**: Compose `restart:
  unless-stopped` gives users crash and boot recovery, and the owner's local
  instance runs in a container on a Proxmox Ubuntu VM. The s6 service files +
  installer still ship in the repo, but supervised-service activation (1a) is
  **deferred** — not a product gap.
- The Docker image `ghcr.io/jdwrhodes/projectfive` is published to GHCR
  **only on pushes to main**, now gated on a passing pytest run
  (`.github/workflows/publish-image.yml`, tags `:latest` + `:<sha>`); Compose
  pulls `:latest` and publishes host port **8001 → container 8000**. The
  image also carries a Docker HEALTHCHECK probing `/health` (1f).
- Token auth (2a) is **shipped ✅** — opt-in and **off by default**
  (`PROJECTFIVE_ADMIN_TOKEN` / `PROJECTFIVE_VIEWER_TOKEN`). With no token
  configured the app still binds `0.0.0.0:8000` with an open API — any
  exposure beyond a LAN you control is gated on the rest of Wave 2.

**Marker system** (used consistently below):

- ✅ — shipped, in `main`
- 🟡 — partial: pieces shipped, remaining work tracked in a wave
- ⏸ — deferred by decision (kept for reference; not a product gap)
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
  to GHCR on every push to main. *(The gaps noted at the time — no test
  gate, no HEALTHCHECK — have since shipped as 1e/1f; see *Progress log*.)*
- ⏸ **Supervised service** — `service/run` + `service/type` (longrun) +
  installer script exist (see the appendix). Activation/verification (old
  1a) is **deferred by decision**: the app ships as a Docker container with
  `restart: unless-stopped`, and the owner's instance runs in a container on
  a Proxmox Ubuntu VM — the files remain available for anyone who wants
  them, but this is not a product gap.
- 🟡 **Automated tests** — the pytest suite covers verdict transitions, the
  incident lifecycle, legacy-schema backfill, `check_once` via MockTransport,
  `/health`, and API CRUD/validation/incidents, and has grown from 8 to
  **50** tests across the 2.0 wave items; CI runs it on every push to main
  (1e). *Scheduler-loop, `due_monitors`, and check-all coverage is still
  thin; remaining coverage work folds into later waves.*
- ✅ **Env config** — `PROJECTFIVE_HOST` (default `0.0.0.0`),
  `PROJECTFIVE_PORT` (default `8000`), and `PROJECTFIVE_DB_PATH` — plus,
  since 1c, `PROJECTFIVE_TICK_SECONDS`, `PROJECTFIVE_CHECK_TIMEOUT_SECONDS`,
  `PROJECTFIVE_FAILURE_THRESHOLD`, `PROJECTFIVE_STATS_WINDOW`,
  `PROJECTFIVE_RETENTION_CHECKS`, and `PROJECTFIVE_DEGRADED_LATENCY_MS`
  (reserved for 3a), with fail-fast validation. The monitor interval bounds
  (15 s – 3600 s) stay fixed.

## Progress log — 2.0 wave work (in order)

Commits/merges as recorded on `main`.

- ✅ **Roadmap rewrite** — `33fc6dc`, merged `d26f681`. Five
  dependency-ordered waves replace the flat 1–29 list.
- ✅ **1b Versioned schema migrations** — `0f5e612`, merged `c8c049f`.
  `schema_migrations` table; two migrations (`initial_schema`,
  `state_columns_and_backfill`); applied in atomic `BEGIN IMMEDIATE`
  transactions.
- ✅ **1c Env-based config** — `3e80dbe`, merged `2fa371c`.
  `PROJECTFIVE_TICK_SECONDS`, `PROJECTFIVE_CHECK_TIMEOUT_SECONDS`,
  `PROJECTFIVE_FAILURE_THRESHOLD`, `PROJECTFIVE_STATS_WINDOW`,
  `PROJECTFIVE_RETENTION_CHECKS`, and `PROJECTFIVE_DEGRADED_LATENCY_MS`
  (reserved for 3a); fail-fast validation; the monitor interval bounds stay
  fixed.
- ✅ **1d DB durability** — `a9a13b9`, merged `1c1b26d`. WAL journal mode
  (checked switch, retry loop); periodic SQLite-API backups
  (`PROJECTFIVE_BACKUP_DIR` / `PROJECTFIVE_BACKUP_INTERVAL_SECONDS` = 3600 /
  `PROJECTFIVE_BACKUP_KEEP` = 7); `backup_loop` in the lifespan;
  restore-verification tests.
- ✅ **1e CI test gate** — `f06de6b`, merged `bea264a`. `test` job
  (Python 3.12, pytest) in `publish-image.yml`; the `publish` job is gated
  with `needs: test` and restricted to pushes to main — PRs get test
  feedback, never publish.
- ✅ **1f Docker HEALTHCHECK** — `3e31753` (on main). Dockerfile probes
  `/health` via stdlib `urllib`, respecting `PROJECTFIVE_PORT`; 30 s
  interval / 5 s timeout / 10 s start period / 3 retries.
- ✅ **2a Auth** — `3143dfc` (fast-forwarded into `main`, pushed). Opt-in
  `PROJECTFIVE_ADMIN_TOKEN` + read-only `PROJECTFIVE_VIEWER_TOKEN` (viewer
  requires admin; fail fast); 401/403 semantics; constant-time comparison;
  `/health` and the UI shell exempt; off by default.
- ⏸ **1a Supervised service** — **deferred by decision** (no commit): the
  app is distributed as a Docker container (Compose `restart:
  unless-stopped` gives crash/boot recovery for users) and the owner's local
  instance runs in a container on a Proxmox Ubuntu VM, not in a code-server
  terminal. The s6 definition/installer still ship in the repo for anyone
  who wants them.

Tests: the pytest suite grew **8 → 50** across these items (46 after 1d/1f,
50 after 2a).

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

*Note: written at the v1.x evaluation; since then 1b–1f and 2a have
shipped, so the durability/CI/HEALTHCHECK/config/auth entries below are
addressed — see the wave markers.*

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

Everything here makes later work safe: the schema had to be versioned before
new tables land, knobs had to become configurable, data had to be
recoverable, and images had to be gated on tests.

- **1a. ⏸ Supervised service — deferred by decision.** The app is
  distributed as a Docker container (Compose `restart: unless-stopped` gives
  users crash and boot recovery), and the owner's local instance runs in a
  container on a Proxmox Ubuntu VM, not in a code-server terminal. The s6
  definition/installer still ship in the repo for anyone who wants them
  (details in the appendix), but 1a is not a product gap.
- **1b. ✅ Versioned schema migrations** — shipped: a `schema_migrations`
  version table with two migrations (`initial_schema`,
  `state_columns_and_backfill`), each applied in an atomic `BEGIN IMMEDIATE`
  transaction — the previously ad-hoc `ALTER TABLE` + backfill and
  idempotent `CREATE TABLE IF NOT EXISTS` paths are now versioned. This
  still precedes every new table or column: richer checks (3b),
  notification settings/cooldowns (3d), groups (5a), rollups (5b), config
  export/import (5d), and non-HTTP check types (5e). *Depends on nothing.*
- **1c. ✅ Env-based config** — shipped: `PROJECTFIVE_TICK_SECONDS`,
  `PROJECTFIVE_CHECK_TIMEOUT_SECONDS`, `PROJECTFIVE_FAILURE_THRESHOLD`,
  `PROJECTFIVE_STATS_WINDOW`, `PROJECTFIVE_RETENTION_CHECKS`, and
  `PROJECTFIVE_DEGRADED_LATENCY_MS` (reserved for 3a; no existing constant
  to default to) are configurable with the previous constants as defaults
  and fail-fast validation. The 15 s – 3600 s monitor interval bounds stay
  fixed. *Depends on nothing.*
- **1d. ✅ DB durability** — shipped: WAL journal mode (checked switch with
  a retry loop), periodic backups via the SQLite backup API keeping the
  newest N (`PROJECTFIVE_BACKUP_DIR`, interval 3600 s, keep 7) driven by a
  `backup_loop` in the app lifespan, and an explicit **restore test**
  (restore a backup into a fresh DB and verify contents). *Depends on
  nothing.*
- **1e. ✅ CI test gate** — shipped: a `test` job (Python 3.12, pytest) in
  `publish-image.yml` runs before publishing; the `publish` job is gated
  with `needs: test` and restricted to pushes to main, so PRs get test
  feedback but never publish. *Gates every future push.*
- **1f. ✅ Docker HEALTHCHECK** — shipped: the Dockerfile probes
  `GET /health` via stdlib `urllib` (no extra dependency), respecting
  `PROJECTFIVE_PORT`, so a wedged scheduler is visible to Docker/Compose
  instead of silent. 30 s interval / 5 s timeout / 10 s start period /
  3 retries. *Depends on `/health` (shipped).*

### Wave 2 — Security before exposure

The app binds `0.0.0.0` by default, so **this wave gates any non-LAN
exposure**. Items are independent of each other except where noted.

- **2a. ✅ Auth** — shipped: opt-in `PROJECTFIVE_ADMIN_TOKEN` for mutations
  plus a separate **read-only viewer token** (`PROJECTFIVE_VIEWER_TOKEN`)
  for sharing status — the viewer token requires the admin token (fail
  fast); 401/403 semantics; constant-time comparison; `/health` and the UI
  shell exempt; **off by default**. One token system: the public status
  page (5c) builds on the viewer token rather than inventing a second
  scheme.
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
| 1 | Supervised service | ⏸ files shipped → **1a** (deferred by decision) |
| 2 | Flap-safe verdicts | ✅ shipped |
| 3 | `GET /health` | ✅ shipped |
| 4 | DB durability | ✅ **1d** shipped (+ explicit restore test) |
| 5 | Automated tests | 🟡 core shipped → CI gate ✅ (**1e**); scheduler/coverage still partial |
| 6 | Env-based config | ✅ host/port/DB + **1c** shipped |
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
| 23 | Optional auth | ✅ **2a** shipped — viewer token also powers **5c** (one token system) |
| 24 | Rate limiting | **2b** |
| 25 | Public status page | **5c** (depends on **2a**, not a separate scheme) |
| 26 | Groups & tags | **5a** — groups are the filters (merge with **21**) |
| 27 | History rollups | **5b** |
| 28 | Schema migrations | ✅ **1b** shipped (moved up — the unversioned ad-hoc changes: `ALTER TABLE` + backfill for columns, idempotent `CREATE TABLE` for incidents, are now versioned; precedes new tables) |
| 29 | Dockerfile + compose | ✅ shipped — gaps closed by **1e** (CI gate) + **1f** (HEALTHCHECK) |

New items with no old counterpart: **1e** CI test gate, **1f** Docker
HEALTHCHECK, **2c** SSRF guard, restore testing inside **1d**, **5d**
config export/import, **5e** non-HTTP checks, **5f** dependency pinning,
**5g** structured logging.

## Next up: Wave 2 — Wave 1 is complete (except deferred 1a)

Wave 1 is done: **1b–1f shipped** (see *Progress log* for commits);
**1a is deferred by decision** — the app ships as a Docker container with
`restart: unless-stopped`, so supervised-service activation is not a product
gap. The old "verify/activate the service first" urgency is retired.
Wave 2 has started too: **2a — Auth shipped** (`3143dfc`), unblocking
**5c** (public status page on the viewer token — one auth system, not a
separate scheme).

Next up is **Wave 2 — security before exposure**, in order:

1. **2b — Rate limiting** on mutating endpoints, so this server can't be
   used to hammer the monitored sites.
2. **2c — SSRF / private-IP guard** on monitor URLs, including the
   LAN-monitoring policy decision (always block metadata/link-local;
   configurable strict mode for private ranges).
3. **2d — CORS tightening** — same-origin plus whatever `file://` support
   the page still needs.

None of these are features — they are prerequisites that make the feature
waves safe to build on. Wave 3 (monitoring depth), Wave 4 (UI/UX), and
Wave 5 (bigger/optional) follow, unchanged.

## Appendix: supervised service — detailed plan (corrected)

> **Status: deferred (1a ⏸).** The app is distributed as a Docker container
> (Compose `restart: unless-stopped` covers crash/boot recovery) and the
> owner's instance runs in a container on a Proxmox Ubuntu VM, so activating
> the s6 service is not a product gap. The plan below is kept for reference
> for anyone who wants supervised operation.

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
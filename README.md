# projectFive

A self-hosted uptime monitor and status page. You define monitors (a name,
a URL, and how often to check them); a background task pings each one on
schedule and records the HTTP status and response time. The status page
shows the current state of everything, uptime percentages, and a stripe
history of recent checks — the classic status-page look, in one dark page.
Continues the app series started in
[projectOne](../projectOne) → [projectTwo](../projectTwo) →
[projectThree](../projectThree) → [projectFour](../projectFour).

## Recent changes — December 2026

- Added flap-safe monitor states and incident tracking, including automatic
  migration for existing databases.
- Added `/health`, an incident-history API, and a pytest suite.
- Added an s6 service definition and installation script.
- Added a dedicated Dockerfile and Compose configuration with a persistent
  database volume and restart policy.
- Made the bind address, port, and database path configurable; the default is
  now `0.0.0.0:8000`.
- Made the remaining tunables (scheduler tick, check timeout, failure
  threshold, stats window, retained history, and a reserved degraded-latency
  threshold) configurable via `PROJECTFIVE_*` environment variables, with
  fail-fast validation; see Configuration.
- Added optional token auth (roadmap 2a): `PROJECTFIVE_ADMIN_TOKEN` gates
  every `/api/*` route behind a bearer token, and `PROJECTFIVE_VIEWER_TOKEN`
  adds a read-only token on top. Off by default; see Configuration →
  Authentication.
- Added in-memory rate limiting for mutating API endpoints (roadmap 2b):
  `PROJECTFIVE_RATE_LIMIT_REQUESTS` per `PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS`
  per client IP on create/check/check-all/delete, answered with 429 +
  `Retry-After`. GETs, `/health`, and the UI are never limited; see
  Configuration → Rate limiting.
- Added an SSRF guard for monitor URLs (roadmap 2c): monitors must point at
  public internet addresses — loopback, private (RFC1918), link-local
  (including the 169.254.169.254 cloud-metadata endpoint), multicast,
  reserved, and unspecified targets are rejected at creation and re-checked
  before every check and every redirect hop. `PROJECTFIVE_ALLOW_PRIVATE_URLS`
  (default false) disables the guard for trusted LAN monitoring; see
  Configuration → SSRF guard.
- Tightened CORS (roadmap 2d): the wildcard origin/method/header allowlist
  is replaced by `PROJECTFIVE_CORS_ORIGINS` — a comma-separated origin
  allowlist defaulting to `null`, the origin `file://` pages report — with
  methods and headers restricted to what the API actually uses. Same-origin
  use (the app serving the page, including behind a path-prefix proxy like
  code-server) needs no CORS at all and is unaffected; see Configuration →
  CORS.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (or any Python 3.10+ with `pip`).

```sh
uv venv --python 3.12
uv pip install --python .venv/bin/python fastapi "uvicorn[standard]" httpx
```

## Run

```sh
.venv/bin/python app.py
```

Then open <http://127.0.0.1:8000>, add a monitor, and watch the first
checks land within a few seconds. The page also works opened directly from
disk (`static/index.html`) against a local server: the default CORS
allowlist covers the `file://` origin (see *Configuration → CORS*).

## Test

```sh
uv pip install --python .venv/bin/python pytest
.venv/bin/python -m pytest
```

## How it works

- The backend is FastAPI + SQLite (`monitors.db`, tables: `monitors`,
  `checks`, and `incidents`). On startup a background `asyncio` task wakes
  every 5 s and runs any monitor whose interval has elapsed, concurrently
  via `httpx`. The *Check all now* button force-checks every monitor at once,
  which also re-aligns their schedules so later checks keep firing in the
  same tick.
- A raw check is an HTTP GET (redirects followed, 10 s timeout; every hop is
  re-validated by the SSRF guard — see *Configuration → SSRF guard*). Status
  < 400 is a successful raw check; error statuses, DNS failures, refused
  connections, and timeouts are failures. Every check stores its timestamp,
  status code, latency in ms, and error.
- A monitor is marked **DOWN** only after 2 consecutive failures; one success
  marks it **UP** again. State transitions create and resolve incident records,
  and the status page shows active downtime. Existing databases are migrated
  automatically on startup.
- Uptime % and average latency are computed over the last 100 checks; the
  newest 2000 checks per monitor are kept (older ones are pruned).
- The status page (`static/index.html`, inline CSS + JS) renders one row
  per monitor: name, status pill, URL, uptime / latency / last-checked
  stats, the last 100 checks as colored stripes (hover for details), plus
  *Check now*, *Check all now*, and *Delete* buttons. It polls the API every
  5 s and skips polling while the tab is hidden.
- `GET /health` reports whether the scheduler is running and its last tick age.
- Authentication is **off by default**: this is meant to run on a machine you
  control (localhost, a LAN box, or a private network), not exposed publicly
  as-is. Setting `PROJECTFIVE_ADMIN_TOKEN` switches on opt-in token auth for
  the API — see *Configuration → Authentication*.

## API

| Method | Path | Description |
| --- | --- | --- |
| GET | `/health` | Scheduler liveness and heartbeat |
| GET | `/api/monitors` | All monitors with state, latest check + uptime summary |
| POST | `/api/monitors` | Add a monitor `{name, url, interval_seconds}` |
| DELETE | `/api/monitors/{id}` | Remove a monitor and its history |
| POST | `/api/monitors/{id}/check` | Run one check immediately |
| POST | `/api/check-all` | Check every monitor at once (re-syncs schedules) |
| GET | `/api/monitors/{id}/checks?limit=` | Recent checks, newest first |
| GET | `/api/monitors/{id}/incidents?limit=` | Incident history, newest first |

When auth is enabled (see *Configuration → Authentication*), every `/api/*`
route requires an `Authorization: Bearer <token>` header; `GET /health` and
the status page itself stay unauthenticated.

## Supervised service

The `service/` directory contains an s6 `longrun` service definition. In an
environment where the s6 directories are writable, install and enable it with:

```sh
sudo scripts/install-projectfive-service.sh
s6-rc -u svc-projectfive
```

The installer also copies itself to `/custom-cont-init.d` when that directory
is writable so the service is registered again after a container rebuild.

## Docker

A dedicated container can run the app as its main process with a restart
policy and a persistent database volume:

```sh
docker compose up -d --build
```

The image carries a Docker `HEALTHCHECK`: every 30 s it probes `GET
/health` on `127.0.0.1` with the container's own Python (stdlib `urllib`,
no curl), honouring `PROJECTFIVE_PORT` (default 8000). After 3 failed
probes (5 s timeout, 10 s start period) the container is marked
`unhealthy`, so a wedged scheduler is visible to Docker/Compose.

The Compose file publishes port `8000` and stores the database in the
`projectfive-data` named volume. From another device on your Tailscale network,
open `http://<host-tailscale-ip>:8000`. To publish only on Tailscale, replace
`8000:8000` in `compose.yaml` with `<host-tailscale-ip>:8000:8000` or use
firewall rules.

## Configuration

Everything the app tunes is configurable through `PROJECTFIVE_*` environment
variables. The integer settings are validated at startup: a non-integer or
out-of-range value raises a `ValueError` immediately instead of silently
running the app with a wrong setting (path settings reject blank values the
same way).

| Variable | Default | Valid values | Meaning |
| --- | --- | --- | --- |
| `PROJECTFIVE_HOST` | `0.0.0.0` | bind address | Address the server listens on |
| `PROJECTFIVE_PORT` | `8000` | port | TCP port the server listens on |
| `PROJECTFIVE_DB_PATH` | `monitors.db` next to `app.py` | path | SQLite database file (Compose uses `/data/monitors.db`) |
| `PROJECTFIVE_TICK_SECONDS` | `5` | integer ≥ 1 | How often the scheduler looks for due monitors |
| `PROJECTFIVE_CHECK_TIMEOUT_SECONDS` | `10` | integer ≥ 1 | Per-request HTTP timeout for a check |
| `PROJECTFIVE_FAILURE_THRESHOLD` | `2` | integer ≥ 1 | Consecutive failures before a monitor is marked DOWN |
| `PROJECTFIVE_STATS_WINDOW` | `100` | integer ≥ 1 | Checks used for uptime % and average latency |
| `PROJECTFIVE_RETENTION_CHECKS` | `2000` | integer ≥ 1 | Check history kept per monitor (older checks are pruned) |
| `PROJECTFIVE_DEGRADED_LATENCY_MS` | `2000` | integer ≥ 1 | Reserved for the upcoming degraded state (roadmap 3a); not consumed yet |
| `PROJECTFIVE_BACKUP_DIR` | `backups/` next to the database file | path | Where periodic database backups are written |
| `PROJECTFIVE_BACKUP_INTERVAL_SECONDS` | `3600` | integer ≥ 1 | How often a database backup runs |
| `PROJECTFIVE_BACKUP_KEEP` | `7` | integer ≥ 1 | Number of newest backups kept (older ones are pruned) |
| `PROJECTFIVE_ADMIN_TOKEN` | *(unset — auth off)* | token string | Enables API authentication; when set, every `/api/*` route requires it as a bearer token (see *Authentication* below) |
| `PROJECTFIVE_VIEWER_TOKEN` | *(unset)* | token string | Read-only API token (GET `/api/*` only); only valid together with `PROJECTFIVE_ADMIN_TOKEN` |
| `PROJECTFIVE_RATE_LIMIT_REQUESTS` | `30` | integer ≥ 1 | Mutating API requests allowed per client IP per window (see *Rate limiting* below) |
| `PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS` | `60` | integer ≥ 1 | Length of the sliding window the mutating-request limit applies to |
| `PROJECTFIVE_ALLOW_PRIVATE_URLS` | `false` | boolean (`1/0`, `true/false`, `yes/no`, `on/off`) | Disables the SSRF guard, allowing monitors pointed at private/loopback/link-local addresses (see *SSRF guard* below) |
| `PROJECTFIVE_CORS_ORIGINS` | `null` | comma-separated origins | Cross-origin allowlist for the API: `http(s)://host[:port]` origins, plus the literal `null` for `file://` pages (see *CORS* below) |

Monitor intervals stay 15 s – 1 h (`MIN_INTERVAL` / `MAX_INTERVAL` in
`app.py`), chosen per monitor in the UI; those bounds are fixed by design.

### Authentication

Auth is opt-in: with no `PROJECTFIVE_ADMIN_TOKEN` configured the API is
completely open, exactly as before. Setting it switches on token auth for
every `/api/*` route via an `Authorization: Bearer <token>` header:

- The **admin token** (`PROJECTFIVE_ADMIN_TOKEN`) may do everything: reads
  and mutations (create/delete monitors, run a check, check all).
- The **viewer token** (`PROJECTFIVE_VIEWER_TOKEN`) is read-only: GET
  `/api/*` works, mutations are refused. It is only valid together with the
  admin token — setting it without one fails fast at startup with a clear
  error, because a viewer alone would leave writes open.
- A missing, malformed, or wrong token gets **401**. A valid viewer token on
  a mutating endpoint gets **403** — authenticated, but insufficient
  privilege. Tokens are compared in constant time (`hmac.compare_digest`).
- `GET /health` and the static status page (`/`, `/static/*`) stay
  unauthenticated: health probes and the page shell keep working; the API
  calls the page makes are what get gated.

Blank or whitespace-only values count as unset, so clearing a token variable
disables auth the same way unsetting it does.

### Rate limiting

The mutating endpoints (`POST /api/monitors`, `POST /api/monitors/{id}/check`,
`POST /api/check-all`, `DELETE /api/monitors/{id}`) are rate limited so this
server can't be used to hammer the monitored sites: at most
`PROJECTFIVE_RATE_LIMIT_REQUESTS` (default 30) mutating requests per
`PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS` (default 60) per client IP, in a
sliding window held in memory (reset on restart). Requests over the limit
get **429** with a `Retry-After` header (seconds until the oldest request in
the window expires).

Only mutations are limited: GET `/api/*`, `/health`, and the static status
page are never rate limited, so the page keeps polling normally. The limit
applies to the admin token too — it protects the monitored sites, not the
caller — and each client IP gets its own budget. Unauthenticated requests
refused by auth (401/403) don't spend any budget.

### SSRF guard

Anyone who can add a monitor could otherwise point it at localhost, a
private/LAN address, or a cloud-metadata endpoint (169.254.169.254) and have
this server fetch it — a server-side request forgery vector. The guard blocks
that, at two points:

- **Creation** (`POST /api/monitors`): the URL's hostname is resolved and
  the monitor is rejected with **422** if the host is — or resolves to — a
  non-public address: loopback, private (RFC1918), link-local (169.254.0.0/16
  includes the metadata endpoint), multicast, reserved, or unspecified.
  Literal IP hosts are classified directly (no DNS); hostnames go through
  the system resolver. An unresolvable hostname is rejected too — the guard
  fails closed, since it cannot prove the host public.
- **Check time**: every request re-validates its target *before* it is
  issued, and redirects are policed hop by hop — httpx's automatic redirect
  following is disabled for checks, and each `Location` target is resolved
  and classified before the next request is made (capped at 10 hops). A
  public URL that 302s to an internal address fails the check instead of
  being fetched. Re-validating at check time (not just creation) also closes
  the DNS-rebinding window between create and check: a hostname that
  resolved publicly at creation can resolve privately later, and the check
  will refuse to fetch it.

**Opt-out for trusted LAN monitoring:** the owner may monitor LAN services,
so `PROJECTFIVE_ALLOW_PRIVATE_URLS` (e.g. `1` or `true`) disables the guard
entirely — monitors may then point at private/loopback/link-local
addresses. The default (`false`) is the safe one: private destinations are
blocked.

**Known limitation (DNS rebinding at connect time):** validation resolves
the hostname immediately before the request, but httpx performs its own
resolution when connecting. Between those two lookups a malicious DNS
server could answer the guard with a public address and the connection with
a private one. Closing that gap completely would mean pinning the validated
IP into the connection (custom transport with Host/SNI handling), which is
out of scope; check-time validation shrinks the exposure window to that
race.

### CORS

The status page is served by the app itself, so the normal use is
same-origin and needs no CORS headers at all — that includes the
path-prefix proxy case (e.g. code-server's `/proxy/8000/`), which keeps the
page and the API on one origin. The one documented cross-origin caller is
the page opened directly from disk (`static/index.html`), whose `Origin`
header is the literal `null`.

`PROJECTFIVE_CORS_ORIGINS` (default `null`) is the allowlist: a
comma-separated list of origins. A request from a listed origin gets an
`Access-Control-Allow-Origin` echo; any other origin gets none, so browsers
block cross-origin pages (like a random website) from reading API
responses. Setting the variable *replaces* the default — include `null` in
the list to keep `file://` support. Note that `null` is also what sandboxed
iframes report, so drop it when exposing the API beyond trusted local use.

Entries must be `http(s)://host[:port]` or the literal `null` — scheme and
host are normalized to the lowercase form browsers send, default ports are
stripped (`https://example.com:443` becomes `https://example.com`), and a
single trailing `/` is accepted. Anything that could never match an
`Origin` header — a missing hostname (`https://:8000`), a path or query
(`https://example.com/api`), a non-http(s) scheme, a wildcard (`*`), an
empty entry (stray comma), or a blank value — fails fast at startup, like
the other env settings.

The rest of the policy is fixed to what the API actually uses: methods
`GET`, `POST`, `DELETE`, `HEAD`, `OPTIONS`; request headers
`Authorization` (auth tokens) and `Content-Type` (JSON bodies). Headers
the CORS spec safelists (`Accept`, `Accept-Language`, `Content-Language`,
`Content-Type`) remain allowed regardless. Credentials
(`Access-Control-Allow-Credentials`) stay off: the app has no cookie auth,
and credentials must never be combined with a wildcard.

### Durability

The database runs in WAL journal mode, so live checks never block backups
(or any other reader) and vice versa. Every `PROJECTFIVE_BACKUP_INTERVAL_SECONDS`
a background task snapshots the database into `PROJECTFIVE_BACKUP_DIR` with
the SQLite online backup API, naming files `monitors-YYYYMMDD-HHMMSS.db`
(UTC) and pruning the directory to the newest `PROJECTFIVE_BACKUP_KEEP`
files. A failing backup is logged and skipped; it never affects the app.
Each backup file is a self-contained copy of the database: to restore,
stop the app and copy the newest backup over the database path.

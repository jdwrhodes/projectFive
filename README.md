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
disk (`static/index.html`) against a local server, thanks to open CORS.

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
- A raw check is an HTTP GET (redirects followed, 10 s timeout). Status < 400
  is a successful raw check; error statuses, DNS failures, refused connections,
  and timeouts are failures. Every check stores its timestamp, status code,
  latency in ms, and error.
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
- No authentication: this is meant to run on a machine you control
  (localhost, a LAN box, or a private network), not exposed publicly as-is.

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

Monitor intervals stay 15 s – 1 h (`MIN_INTERVAL` / `MAX_INTERVAL` in
`app.py`), chosen per monitor in the UI; those bounds are fixed by design.

### Durability

The database runs in WAL journal mode, so live checks never block backups
(or any other reader) and vice versa. Every `PROJECTFIVE_BACKUP_INTERVAL_SECONDS`
a background task snapshots the database into `PROJECTFIVE_BACKUP_DIR` with
the SQLite online backup API, naming files `monitors-YYYYMMDD-HHMMSS.db`
(UTC) and pruning the directory to the newest `PROJECTFIVE_BACKUP_KEEP`
files. A failing backup is logged and skipped; it never affects the app.
Each backup file is a self-contained copy of the database: to restore,
stop the app and copy the newest backup over the database path.

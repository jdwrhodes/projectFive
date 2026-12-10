# projectFive

A self-hosted uptime monitor and status page. You define monitors (a name,
a URL, and how often to check them); a background task pings each one on
schedule and records the HTTP status and response time. The status page
shows the current state of everything, uptime percentages, and a stripe
history of recent checks — the classic status-page look, in one dark page.
Continues the app series started in
[projectOne](../projectOne) → [projectTwo](../projectTwo) →
[projectThree](../projectThree) → [projectFour](../projectFour).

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

## How it works

- The backend is FastAPI + SQLite (`monitors.db`, two tables: `monitors`
  and `checks`). On startup a background `asyncio` task wakes every 5 s and
  runs any monitor whose interval has elapsed, concurrently via `httpx`.
  The *Check all now* button force-checks every monitor at once, which also
  re-aligns their schedules so later checks keep firing in the same tick.
- A check is an HTTP GET (redirects followed, 10 s timeout). It counts as
  **up** for status < 400; anything else — error status, DNS failure,
  refused connection, timeout — is **down**, with the reason recorded.
  Every check stores its timestamp, status code, latency in ms, and error.
- Uptime % and average latency are computed over the last 100 checks; the
  newest 2000 checks per monitor are kept (older ones are pruned).
- The status page (`static/index.html`, inline CSS + JS) renders one row
  per monitor: name, status pill, URL, uptime / latency / last-checked
  stats, the last 100 checks as colored stripes (hover for details), plus
  *Check now*, *Check all now*, and *Delete* buttons. It polls the API every
  5 s and skips polling while the tab is hidden.
- No authentication: this is meant to run on a machine you control
  (localhost, a LAN box, or a private network), not exposed publicly as-is.

## API

| Method | Path | Description |
| --- | --- | --- |
| GET | `/api/monitors` | All monitors with latest check + uptime summary |
| POST | `/api/monitors` | Add a monitor `{name, url, interval_seconds}` |
| DELETE | `/api/monitors/{id}` | Remove a monitor and its history |
| POST | `/api/monitors/{id}/check` | Run one check immediately |
| POST | `/api/check-all` | Check every monitor at once (re-syncs schedules) |
| GET | `/api/monitors/{id}/checks?limit=` | Recent checks, newest first |

## Configuration

Tunables live at the top of `app.py`: scheduler tick (5 s), check timeout
(10 s), stats window (100 checks), retained history (2000 per monitor).
Monitor intervals are 15 s – 1 h, chosen per monitor in the UI.

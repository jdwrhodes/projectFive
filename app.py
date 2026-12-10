"""projectFive — an uptime monitor with a self-hosted status page.

You define monitors (name + URL + check interval); a background asyncio task
pings each one when it is due and records HTTP status and latency in SQLite.
The status page in static/ shows current state, uptime %, and a stripe
history of recent checks.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

log = logging.getLogger("projectFive")

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "monitors.db"
STATIC_DIR = BASE_DIR / "static"

TICK_SECONDS = 5             # how often the scheduler looks for due monitors
CHECK_TIMEOUT_SECONDS = 10   # per-request timeout for a check
HISTORY_WINDOW = 100         # checks used for uptime % / avg latency
KEEP_PER_MONITOR = 2000      # older checks are pruned beyond this

MIN_INTERVAL = 15
MAX_INTERVAL = 3600


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
            ts REAL NOT NULL,
            ok INTEGER NOT NULL,
            status_code INTEGER,
            latency_ms REAL,
            error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_checks_monitor_ts
            ON checks(monitor_id, ts DESC);
        """
    )
    conn.commit()
    conn.close()


def row_to_check(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "monitor_id": row["monitor_id"],
        "ts": row["ts"],
        "ok": bool(row["ok"]),
        "status_code": row["status_code"],
        "latency_ms": row["latency_ms"],
        "error": row["error"],
    }


def record_check(
    monitor_id: int,
    ts: float,
    ok: bool,
    status_code: int | None,
    latency_ms: float | None,
    error: str | None,
) -> dict:
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO checks (monitor_id, ts, ok, status_code, latency_ms, error)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (monitor_id, ts, int(ok), status_code, latency_ms, error),
        )
        # Keep only the newest KEEP_PER_MONITOR checks for this monitor.
        conn.execute(
            """
            DELETE FROM checks
            WHERE monitor_id = ? AND id <= (
                SELECT id FROM checks WHERE monitor_id = ?
                ORDER BY id DESC LIMIT 1 OFFSET ?
            )
            """,
            (monitor_id, monitor_id, KEEP_PER_MONITOR - 1),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM checks WHERE id = ?", (cur.lastrowid,)).fetchone()
    finally:
        conn.close()
    return row_to_check(row)


def monitor_summary(conn: sqlite3.Connection, monitor_id: int) -> dict:
    latest = conn.execute(
        "SELECT * FROM checks WHERE monitor_id = ? ORDER BY ts DESC LIMIT 1",
        (monitor_id,),
    ).fetchone()
    rows = conn.execute(
        "SELECT ok, latency_ms FROM checks WHERE monitor_id = ? ORDER BY ts DESC LIMIT ?",
        (monitor_id, HISTORY_WINDOW),
    ).fetchall()
    total = len(rows)
    ups = sum(1 for r in rows if r["ok"])
    latencies = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
    return {
        "last_check": row_to_check(latest) if latest else None,
        "uptime_pct": round(100 * ups / total, 1) if total else None,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "checks_in_window": total,
    }


def monitor_out(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    out = {
        "id": row["id"],
        "name": row["name"],
        "url": row["url"],
        "interval_seconds": row["interval_seconds"],
        "created_at": row["created_at"],
    }
    out.update(monitor_summary(conn, row["id"]))
    return out


def get_monitor(conn: sqlite3.Connection, monitor_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()


async def check_once(client: httpx.AsyncClient, monitor: dict) -> dict:
    """Run a single HTTP check for a monitor and record the result."""
    started = time.perf_counter()
    ok, status_code, error = False, None, None
    try:
        resp = await client.get(monitor["url"])
        status_code = resp.status_code
        ok = status_code < 400
        if not ok:
            error = f"HTTP {status_code}"
    except Exception as exc:  # timeouts, DNS, refused connections, ...
        msg = str(exc).strip()
        error = type(exc).__name__ + (f": {msg}" if msg else "")
    latency_ms = (time.perf_counter() - started) * 1000
    return record_check(
        monitor["id"],
        time.time(),
        ok,
        status_code,
        latency_ms if status_code is not None else None,
        error,
    )


def due_monitors() -> list[dict]:
    """All monitors whose interval has elapsed (never-checked ones are due)."""
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT m.*, MAX(c.ts) AS last_ts
            FROM monitors m
            LEFT JOIN checks c ON c.monitor_id = m.id
            GROUP BY m.id
            """
        ).fetchall()
    finally:
        conn.close()
    now = time.time()
    return [
        dict(r)
        for r in rows
        if r["last_ts"] is None or now - r["last_ts"] >= r["interval_seconds"]
    ]


async def scheduler_loop(app: FastAPI) -> None:
    client: httpx.AsyncClient = app.state.http
    while True:
        try:
            due = due_monitors()
            if due:
                await asyncio.gather(*(check_once(client, m) for m in due))
        except Exception:
            log.exception("check tick failed")
        await asyncio.sleep(TICK_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(CHECK_TIMEOUT_SECONDS),
        follow_redirects=True,
        headers={"User-Agent": "projectFive-uptime/1.0"},
    )
    task = asyncio.create_task(scheduler_loop(app))
    log.info("uptime scheduler started (tick=%ss)", TICK_SECONDS)
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await app.state.http.aclose()


app = FastAPI(title="projectFive", lifespan=lifespan)

# Allow the status page to talk to the API when it is opened directly as a
# file (file:// origin) instead of being served by this server.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class MonitorIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2000)
    interval_seconds: int = Field(default=60, ge=MIN_INTERVAL, le=MAX_INTERVAL)


@app.get("/api/monitors")
def list_monitors() -> list[dict]:
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM monitors ORDER BY id").fetchall()
        return [monitor_out(conn, r) for r in rows]
    finally:
        conn.close()


@app.post("/api/monitors", status_code=201)
def create_monitor(monitor: MonitorIn) -> dict:
    url = monitor.url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=422, detail="url must be an http(s) URL")
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO monitors (name, url, interval_seconds, created_at)"
            " VALUES (?, ?, ?, ?)",
            (monitor.name.strip(), url, monitor.interval_seconds, time.time()),
        )
        conn.commit()
        return monitor_out(conn, get_monitor(conn, cur.lastrowid))
    finally:
        conn.close()


@app.delete("/api/monitors/{monitor_id}", status_code=204)
def delete_monitor(monitor_id: int) -> None:
    conn = get_conn()
    try:
        conn.execute("DELETE FROM checks WHERE monitor_id = ?", (monitor_id,))
        cur = conn.execute("DELETE FROM monitors WHERE id = ?", (monitor_id,))
        conn.commit()
    finally:
        conn.close()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="monitor not found")


@app.post("/api/monitors/{monitor_id}/check", status_code=201)
async def check_now(monitor_id: int) -> dict:
    conn = get_conn()
    try:
        row = get_monitor(conn, monitor_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="monitor not found")
    return await check_once(app.state.http, dict(row))


@app.post("/api/check-all")
async def check_all() -> list[dict]:
    """Force-check every monitor at once. Because all checks record (nearly)
    the same timestamp, this also re-aligns the monitors' schedules: later
    checks fall due in the same tick and keep firing together."""
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM monitors ORDER BY id").fetchall()
    finally:
        conn.close()
    return await asyncio.gather(*(check_once(app.state.http, dict(r)) for r in rows))


@app.get("/api/monitors/{monitor_id}/checks")
def list_checks(
    monitor_id: int, limit: int = Query(default=HISTORY_WINDOW, ge=1, le=500)
) -> list[dict]:
    conn = get_conn()
    try:
        if get_monitor(conn, monitor_id) is None:
            raise HTTPException(status_code=404, detail="monitor not found")
        rows = conn.execute(
            "SELECT * FROM checks WHERE monitor_id = ? ORDER BY ts DESC LIMIT ?",
            (monitor_id, limit),
        ).fetchall()
        return [row_to_check(r) for r in rows]
    finally:
        conn.close()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)

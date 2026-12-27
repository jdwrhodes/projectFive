"""projectFive — an uptime monitor with a self-hosted status page.

You define monitors (name + URL + check interval); a background asyncio task
pings each one when it is due and records HTTP status and latency in SQLite.
The status page in static/ shows current state, uptime %, and a stripe
history of recent checks.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

log = logging.getLogger("projectFive")


def _env_int(
    name: str, default: int, minimum: int | None = None, maximum: int | None = None
) -> int:
    """Read an integer tunable from the environment, failing fast on bad input.

    An unset variable falls back to *default*. A present-but-unparseable or
    out-of-range value raises ValueError at import time, so a typo in a
    PROJECTFIVE_* variable never silently runs the app with a wrong setting.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value}")
    return value


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("PROJECTFIVE_DB_PATH", str(BASE_DIR / "monitors.db")))
STATIC_DIR = BASE_DIR / "static"
HOST = os.getenv("PROJECTFIVE_HOST", "0.0.0.0")
PORT = int(os.getenv("PROJECTFIVE_PORT", "8000"))

# Tunables, configurable via PROJECTFIVE_* variables; the defaults keep the
# historical hardcoded values (see the Configuration section in README.md).
TICK_SECONDS = _env_int("PROJECTFIVE_TICK_SECONDS", 5, minimum=1)
CHECK_TIMEOUT_SECONDS = _env_int("PROJECTFIVE_CHECK_TIMEOUT_SECONDS", 10, minimum=1)
HISTORY_WINDOW = _env_int("PROJECTFIVE_STATS_WINDOW", 100, minimum=1)
KEEP_PER_MONITOR = _env_int("PROJECTFIVE_RETENTION_CHECKS", 2000, minimum=1)
FAILURE_THRESHOLD = _env_int("PROJECTFIVE_FAILURE_THRESHOLD", 2, minimum=1)
# Reserved for roadmap 3a (degraded state): latency above which an
# otherwise-up monitor is reported as degraded. No consumer yet.
DEGRADED_LATENCY_MS = _env_int("PROJECTFIVE_DEGRADED_LATENCY_MS", 2000, minimum=1)

# Fixed by design (roadmap 1c keeps the interval bounds out of env config).
MIN_INTERVAL = 15
MAX_INTERVAL = 3600

STATE_UP = "up"
STATE_DOWN = "down"
STATE_UNKNOWN = "unknown"


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def backfill_monitor_states(conn: sqlite3.Connection) -> None:
    """Infer state for monitors from a pre-flap-safe database schema."""
    monitors = conn.execute("SELECT id FROM monitors").fetchall()
    for monitor in monitors:
        checks = conn.execute(
            """
            SELECT id, ts, ok, status_code, error
            FROM checks
            WHERE monitor_id = ?
            ORDER BY ts DESC, id DESC
            """,
            (monitor["id"],),
        ).fetchall()
        if not checks:
            continue

        latest = checks[0]
        confirmed = None
        if latest["ok"]:
            state, failures = STATE_UP, 0
        else:
            trailing_failures = []
            for check in checks:
                if check["ok"]:
                    break
                trailing_failures.append(check)
            failures = len(trailing_failures)
            if failures >= FAILURE_THRESHOLD:
                state = STATE_DOWN
                # In newest-first order, this is the check that reached the
                # failure threshold and confirmed the incident.
                confirmed = trailing_failures[len(trailing_failures) - FAILURE_THRESHOLD]
            elif len(checks) == failures:
                state = STATE_UNKNOWN
            else:
                # A single failure after an earlier success has not yet
                # confirmed a down incident.
                state = STATE_UP

        conn.execute(
            """
            UPDATE monitors
            SET state = ?, consecutive_failures = ?
            WHERE id = ?
            """,
            (state, failures, monitor["id"]),
        )

        if state == STATE_DOWN and confirmed is not None:
            open_incident = conn.execute(
                "SELECT id FROM incidents WHERE monitor_id = ? AND resolved_at IS NULL",
                (monitor["id"],),
            ).fetchone()
            if open_incident is None:
                reason = confirmed["error"] or (
                    f"HTTP {confirmed['status_code']}"
                    if confirmed["status_code"] is not None
                    else "check failed"
                )
                conn.execute(
                    """
                    INSERT INTO incidents (monitor_id, started_at, resolved_at, reason)
                    VALUES (?, ?, NULL, ?)
                    """,
                    (monitor["id"], confirmed["ts"], reason),
                )


class Migration(NamedTuple):
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


def _migrate_initial_schema(conn: sqlite3.Connection) -> None:
    """Create the baseline tables and indexes.

    Every statement is guarded with IF NOT EXISTS, so this is a no-op for
    databases created by older versions of the app: they may already have
    monitors/checks (without the state columns or the incidents table), and
    those are upgraded by the later migrations instead of being replaced.

    The statements are executed individually rather than via executescript:
    executescript() commits any open transaction before running, which
    would break the per-migration transaction run_migrations() opens.
    """
    for statement in (
        """
        CREATE TABLE IF NOT EXISTS monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            created_at REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'unknown',
            consecutive_failures INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
            ts REAL NOT NULL,
            ok INTEGER NOT NULL,
            status_code INTEGER,
            latency_ms REAL,
            error TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
            started_at REAL NOT NULL,
            resolved_at REAL,
            reason TEXT
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_checks_monitor_ts
            ON checks(monitor_id, ts DESC)
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_incidents_open_monitor
            ON incidents(monitor_id) WHERE resolved_at IS NULL
        """,
    ):
        conn.execute(statement)


def _migrate_state_columns_and_backfill(conn: sqlite3.Connection) -> None:
    """Add the flap-safe state columns to pre-state databases and infer
    their initial values from the existing check history.

    Fresh databases already have both columns (migration 1 creates them),
    so this is a no-op there; only legacy databases get the ALTERs and the
    backfill, exactly as the ad-hoc upgrade code did before migrations.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(monitors)")}
    legacy_schema = "state" not in columns or "consecutive_failures" not in columns
    if "state" not in columns:
        conn.execute("ALTER TABLE monitors ADD COLUMN state TEXT NOT NULL DEFAULT 'unknown'")
    if "consecutive_failures" not in columns:
        conn.execute(
            "ALTER TABLE monitors ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0"
        )
    if legacy_schema:
        backfill_monitor_states(conn)


# Ordered list of schema migrations. Append new migrations at the end with
# the next version number; never edit an already-released migration.
MIGRATIONS: list[Migration] = [
    Migration(1, "initial_schema", _migrate_initial_schema),
    Migration(2, "state_columns_and_backfill", _migrate_state_columns_and_backfill),
]


def run_migrations(conn: sqlite3.Connection) -> None:
    """Apply every pending migration in version order and record it.

    Design note: applied versions are tracked in a `schema_migrations`
    table (version, name, applied_at) rather than PRAGMA user_version, so
    the database is self-documenting -- any SQL client can see which
    migrations ran and when -- and per-migration metadata stays available
    without overloading a single integer. Each migration runs at most once
    per database, which makes init_db() safe to call repeatedly.

    Atomicity: each migration, including its schema_migrations row, runs
    inside one explicit BEGIN IMMEDIATE ... COMMIT transaction, so an
    exception or crash mid-migration leaves no version record and no
    partial DDL/DML behind, and the next init_db() retries the migration
    from scratch. isolation_level = None disables the sqlite3 module's
    implicit transaction handling, which would otherwise auto-commit DDL
    (CREATE TABLE / ALTER TABLE) outside the explicit transaction.

    Concurrency: BEGIN IMMEDIATE takes the write lock up front, and the
    applied versions are re-checked after it is held, so concurrent
    init_db() callers (which serialize on the lock, see the busy_timeout
    in init_db) skip migrations another process recorded in the meantime
    instead of colliding on the schema_migrations primary key.
    """
    conn.isolation_level = None

    for migration in MIGRATIONS:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Created inside the transaction so a failing first migration
            # leaves no bookkeeping table behind either.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at REAL NOT NULL
                )
                """
            )
            # Re-check inside the lock (see docstring).
            applied = {
                row["version"]
                for row in conn.execute("SELECT version FROM schema_migrations")
            }
            if migration.version in applied:
                conn.execute("ROLLBACK")
                continue
            log.info(
                "applying schema migration %d: %s", migration.version, migration.name
            )
            migration.apply(conn)
            conn.execute(
                """
                INSERT INTO schema_migrations (version, name, applied_at)
                VALUES (?, ?, ?)
                """,
                (migration.version, migration.name, time.time()),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Wait for other writers instead of failing immediately, so concurrent
    # init_db() calls serialize on the BEGIN IMMEDIATE lock taken by
    # run_migrations() (which re-checks applied versions inside the lock).
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        run_migrations(conn)
    finally:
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


def row_to_incident(row: sqlite3.Row) -> dict:
    end = row["resolved_at"] if row["resolved_at"] is not None else time.time()
    return {
        "id": row["id"],
        "monitor_id": row["monitor_id"],
        "started_at": row["started_at"],
        "resolved_at": row["resolved_at"],
        "reason": row["reason"],
        "duration_seconds": round(max(0, end - row["started_at"]), 3),
    }


def next_verdict(state: str, consecutive_failures: int, ok: bool) -> tuple[str, int]:
    """Apply the flap-safe state transition for one raw HTTP check."""
    if ok:
        return STATE_UP, 0

    failures = consecutive_failures + 1
    if state == STATE_DOWN or failures >= FAILURE_THRESHOLD:
        return STATE_DOWN, failures
    return state, failures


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
        # Serialize state changes so simultaneous manual and scheduled checks
        # cannot both start or resolve the same incident.
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "INSERT INTO checks (monitor_id, ts, ok, status_code, latency_ms, error)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (monitor_id, ts, int(ok), status_code, latency_ms, error),
        )
        monitor = conn.execute(
            "SELECT * FROM monitors WHERE id = ?", (monitor_id,)
        ).fetchone()
        if monitor is None:
            raise ValueError(f"monitor {monitor_id} not found")

        previous_state = monitor["state"]
        state, failures = next_verdict(
            previous_state, monitor["consecutive_failures"], ok
        )
        conn.execute(
            """
            UPDATE monitors
            SET state = ?, consecutive_failures = ?
            WHERE id = ?
            """,
            (state, failures, monitor_id),
        )

        if previous_state != STATE_DOWN and state == STATE_DOWN:
            reason = error or (
                f"HTTP {status_code}" if status_code is not None else "check failed"
            )
            conn.execute(
                """
                INSERT INTO incidents (monitor_id, started_at, resolved_at, reason)
                VALUES (?, ?, NULL, ?)
                """,
                (monitor_id, ts, reason),
            )
        elif previous_state == STATE_DOWN and state == STATE_UP:
            conn.execute(
                """
                UPDATE incidents
                SET resolved_at = ?
                WHERE monitor_id = ? AND resolved_at IS NULL
                """,
                (ts, monitor_id),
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
    except Exception:
        conn.rollback()
        raise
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
        "state": row["state"],
        "consecutive_failures": row["consecutive_failures"],
    }
    out.update(monitor_summary(conn, row["id"]))
    incident = conn.execute(
        """
        SELECT * FROM incidents
        WHERE monitor_id = ? AND resolved_at IS NULL
        ORDER BY started_at DESC LIMIT 1
        """,
        (row["id"],),
    ).fetchone()
    out["active_incident"] = row_to_incident(incident) if incident else None
    return out


def get_monitor(conn: sqlite3.Connection, monitor_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()


async def check_once(client: httpx.AsyncClient, monitor: dict) -> dict:
    """Run a single HTTP check and record its raw result and verdict."""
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
    app.state.scheduler_running = True
    while True:
        try:
            app.state.last_tick = time.time()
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
    app.state.last_tick = time.time()
    app.state.scheduler_running = True
    task = asyncio.create_task(scheduler_loop(app))
    log.info("uptime scheduler started (tick=%ss)", TICK_SECONDS)
    try:
        yield
    finally:
        app.state.scheduler_running = False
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


@app.get("/health")
def health() -> JSONResponse:
    running = getattr(app.state, "scheduler_running", False)
    last_tick = getattr(app.state, "last_tick", None)
    age = max(0, time.time() - last_tick) if last_tick is not None else None
    return JSONResponse(
        status_code=200 if running else 503,
        content={
            "status": "ok" if running else "error",
            "scheduler_running": running,
            "last_tick_age_seconds": round(age, 3) if age is not None else None,
            "failure_threshold": FAILURE_THRESHOLD,
        },
    )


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
        conn.execute("DELETE FROM incidents WHERE monitor_id = ?", (monitor_id,))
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
        return [row_to_check(row) for row in rows]
    finally:
        conn.close()


@app.get("/api/monitors/{monitor_id}/incidents")
def list_incidents(
    monitor_id: int, limit: int = Query(default=HISTORY_WINDOW, ge=1, le=500)
) -> list[dict]:
    conn = get_conn()
    try:
        if get_monitor(conn, monitor_id) is None:
            raise HTTPException(status_code=404, detail="monitor not found")
        rows = conn.execute(
            """
            SELECT * FROM incidents
            WHERE monitor_id = ?
            ORDER BY started_at DESC
            LIMIT ?
            """,
            (monitor_id, limit),
        ).fetchall()
        return [row_to_incident(row) for row in rows]
    finally:
        conn.close()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT)

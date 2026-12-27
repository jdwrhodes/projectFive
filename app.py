"""projectFive — an uptime monitor with a self-hosted status page.

You define monitors (name + URL + check interval); a background asyncio task
pings each one when it is due and records HTTP status and latency in SQLite.
The status page in static/ shows current state, uptime %, and a stripe
history of recent checks.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import math
import os
import socket
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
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


def _env_dir(name: str) -> Path | None:
    """Read a directory path from the environment, failing fast on bad input.

    An unset variable returns None (callers apply their own default). A
    present-but-blank value raises ValueError at import time, matching the
    fail-fast contract of _env_int().
    """
    raw = os.environ.get(name)
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        raise ValueError(f"{name} must not be blank")
    return Path(value)


def _env_token(name: str) -> str | None:
    """Read an optional auth token from the environment.

    Auth is opt-in: an unset variable returns None (auth off). A blank or
    whitespace-only value is deliberately treated the same way rather than
    failing -- only the viewer-without-admin combination is a hard
    misconfiguration (validated where ADMIN_TOKEN/VIEWER_TOKEN are read).
    """
    raw = os.environ.get(name)
    if raw is None:
        return None
    return raw.strip() or None


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean tunable from the environment, failing fast on bad input.

    Accepts 1/0, true/false, yes/no, on/off (case-insensitive, surrounding
    whitespace ignored). An unset variable falls back to *default*; any other
    value raises ValueError at import time, matching the fail-fast contract
    of _env_int().
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ValueError(
        f"{name} must be a boolean (1/0, true/false, yes/no, on/off), got {raw!r}"
    )


def _normalize_origin(name: str, entry: str) -> str:
    """Validate one comma-separated entry of a PROJECTFIVE_*_ORIGINS list.

    A valid entry is the literal ``null`` -- the origin browsers report for
    documents with no origin, such as pages opened from ``file://`` -- or an
    absolute http(s) origin: scheme, host, optional port, and nothing else
    (no path, query, fragment, or userinfo; a single trailing "/" is
    accepted and normalized away). Entries are canonicalized to the exact
    form a browser sends in an ``Origin`` header -- scheme and host
    lowercased, default ports (80/443) stripped -- so an accepted entry can
    never silently fail to match. Anything else raises ValueError: an entry
    that could never match an Origin header is a typo, not a policy.
    """
    value = entry.strip()
    if not value:
        raise ValueError(f"{name} contains an empty origin entry (stray comma?)")
    if any(ch.isspace() for ch in value):
        raise ValueError(
            f"{name} entry {entry.strip()!r} contains whitespace; an Origin "
            "header never does"
        )
    if value == "null":
        return value
    if "*" in value:
        raise ValueError(
            f"{name} entry {value!r} uses a wildcard; the allowlist must be "
            "explicit -- list each origin separately"
        )
    try:
        parsed = urlparse(value)
    except ValueError:
        # urlparse itself rejects malformed IPv6 literals ("[::1" and
        # friends); name the variable like every other failure here.
        raise ValueError(
            f"{name} entry {value!r} is not a parseable URL"
        ) from None
    if parsed.scheme not in ("http", "https"):
        raise ValueError(
            f"{name} entry {value!r} is not an origin: expected "
            "http(s)://host[:port] or the literal null"
        )
    if not parsed.netloc or "@" in parsed.netloc:
        raise ValueError(
            f"{name} entry {value!r} is not an origin: expected "
            "http(s)://host[:port] (no userinfo)"
        )
    # A non-empty netloc is not enough: "https://:8000" has a netloc but no
    # hostname, and such an entry could never match an Origin header.
    host = parsed.hostname  # lowercased; IPv6 literals come back bracket-less
    if not host:
        raise ValueError(
            f"{name} entry {value!r} is not an origin: missing hostname"
        )
    if parsed.netloc.endswith(":"):
        raise ValueError(f"{name} entry {value!r} has an empty port")
    if parsed.query or parsed.fragment:
        raise ValueError(
            f"{name} entry {value!r} is not an origin: no query or fragment"
        )
    path = parsed.path
    if path == "/":
        path = ""
    if path:
        raise ValueError(
            f"{name} entry {value!r} is not an origin: no path (paths like "
            f"{path!r} belong to a URL, not an Origin header)"
        )
    try:
        port = parsed.port  # raises ValueError on a malformed port
    except ValueError:
        raise ValueError(
            f"{name} entry {value!r} has an invalid port"
        ) from None
    # Browsers serialize an Origin without a default port, so strip 80/443
    # to keep the canonical form matchable; non-default ports are kept.
    if (parsed.scheme, port) in (("http", 80), ("https", 443)):
        port = None
    # parsed.hostname drops the IPv6 brackets; put them back.
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"{parsed.scheme}://{netloc}"


def _env_origins(name: str, default: tuple[str, ...]) -> list[str]:
    """Read a comma-separated origin allowlist from the environment.

    An unset variable falls back to *default*. A present value is split on
    commas and every entry is validated by _normalize_origin(); a blank
    value or a single bad entry raises ValueError at import time, matching
    the fail-fast contract of _env_int().
    """
    raw = os.environ.get(name)
    if raw is None:
        return list(default)
    value = raw.strip()
    if not value:
        raise ValueError(f"{name} must not be blank")
    return [_normalize_origin(name, entry) for entry in value.split(",")]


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

# Durability (roadmap 1d): periodic snapshots of the SQLite database,
# written with the online backup API and pruned to the newest BACKUP_KEEP
# files. BACKUP_DIR is a path rather than an integer, so it is parsed by
# _env_dir(); None means "a backups directory next to the database file"
# (see resolve_backup_dir()).
BACKUP_DIR = _env_dir("PROJECTFIVE_BACKUP_DIR")
BACKUP_INTERVAL_SECONDS = _env_int("PROJECTFIVE_BACKUP_INTERVAL_SECONDS", 3600, minimum=1)
BACKUP_KEEP = _env_int("PROJECTFIVE_BACKUP_KEEP", 7, minimum=1)

# Rate limiting (roadmap 2b): the mutating /api/* endpoints (create/check/
# check-all/delete) are limited per client IP so one client cannot use this
# server to hammer the monitored sites. Sliding window, in-memory only:
# at most RATE_LIMIT_REQUESTS mutating requests per RATE_LIMIT_WINDOW_SECONDS
# per IP. GET routes, /health, and the static UI are never limited.
RATE_LIMIT_REQUESTS = _env_int("PROJECTFIVE_RATE_LIMIT_REQUESTS", 30, minimum=1)
RATE_LIMIT_WINDOW_SECONDS = _env_int(
    "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS", 60, minimum=1
)

# SSRF guard (roadmap 2c): monitor URLs must point at public internet
# addresses -- this server never fetches loopback/private/link-local
# (169.254.0.0/16 includes the cloud-metadata endpoint)/multicast/reserved/
# unspecified targets, whether the URL is created, checked, or redirected
# through. PROJECTFIVE_ALLOW_PRIVATE_URLS disables the guard entirely for
# trusted LAN monitoring; the default (false) is the safe one.
ALLOW_PRIVATE_URLS = _env_bool("PROJECTFIVE_ALLOW_PRIVATE_URLS", False)

# Optional token auth (roadmap 2a): off unless PROJECTFIVE_ADMIN_TOKEN is
# configured. PROJECTFIVE_VIEWER_TOKEN adds a read-only token on top of the
# admin token; it is only valid together with one, because a viewer token
# on its own would leave every write open -- that combination fails fast.
ADMIN_TOKEN = _env_token("PROJECTFIVE_ADMIN_TOKEN")
VIEWER_TOKEN = _env_token("PROJECTFIVE_VIEWER_TOKEN")
if VIEWER_TOKEN is not None and ADMIN_TOKEN is None:
    raise ValueError(
        "PROJECTFIVE_VIEWER_TOKEN requires PROJECTFIVE_ADMIN_TOKEN: a viewer "
        "token on its own would leave every write open, so the combination "
        "is refused instead of running with writes unauthenticated"
    )

# CORS (roadmap 2d): the status page is served by this app itself, so the
# normal use is same-origin and needs no CORS headers at all -- including
# behind a path-prefix proxy (e.g. code-server's /proxy/8000/), which keeps
# the page and the API on one origin. The only documented cross-origin
# caller is the page opened directly from disk (file://), whose Origin
# header is the literal "null"; the default allowlist covers exactly that
# and nothing else. PROJECTFIVE_CORS_ORIGINS replaces the default with an
# explicit comma-separated list (include "null" to keep file:// support).
# Note: "null" is also what sandboxed iframes report, so drop it from the
# list when exposing the API beyond trusted local use.
CORS_ORIGINS: list[str] = _env_origins("PROJECTFIVE_CORS_ORIGINS", ("null",))

# Fixed by design (roadmap 1c keeps the interval bounds out of env config).
MIN_INTERVAL = 15
MAX_INTERVAL = 3600

STATE_UP = "up"
STATE_DOWN = "down"
STATE_UNKNOWN = "unknown"


class RateLimiter:
    """Sliding-window, in-memory rate limiter (roadmap 2b).

    Tracks the timestamp of every accepted request per key, pruning
    timestamps older than the window on each check, so a key is accepted
    only while fewer than *max_requests* of its requests were accepted
    within the last *window_seconds* seconds. Rejected requests are not
    recorded, so a blocked client cannot extend its own block. The lock
    keeps concurrent requests (the API runs sync handlers on a threadpool)
    from racing on a bucket.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def hit(
        self,
        key: str,
        max_requests: int,
        window_seconds: int,
        now: float | None = None,
    ) -> tuple[bool, int]:
        """Record one request against *key*; return (allowed, retry_after).

        On refusal, *retry_after* is the whole number of seconds to wait
        until the oldest request still in the window expires (always at
        least 1). *now* injects the clock for deterministic tests and
        defaults to ``time.monotonic()`` (immune to wall-clock jumps).
        """
        if now is None:
            now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._hits.setdefault(key, [])
            bucket[:] = [ts for ts in bucket if ts > cutoff]
            if len(bucket) >= max_requests:
                retry_after = max(1, math.ceil(bucket[0] + window_seconds - now))
                return False, retry_after
            bucket.append(now)
            return True, 0

    def clear(self) -> None:
        """Drop every recorded hit (used by tests for isolation)."""
        with self._lock:
            self._hits.clear()


rate_limiter = RateLimiter()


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
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        # Wait for other writers instead of failing immediately, so concurrent
        # init_db() calls serialize on the BEGIN IMMEDIATE lock taken by
        # run_migrations() (which re-checks applied versions inside the lock).
        conn.execute("PRAGMA busy_timeout = 5000")
        # WAL journaling (roadmap 1d): readers never block the writer and the
        # writer never blocks readers, which keeps the online backups (and any
        # SQL client peeking at the database) from interfering with checks.
        # WAL is a persistent property of the database file, so setting it
        # here once is enough -- every later connection inherits it. It runs
        # outside any transaction (the pragma may not run inside one) and
        # before the migrations. synchronous is deliberately left at its FULL
        # default: WAL alone gives the concurrency benefit, and lowering it
        # would trade committed-check durability on power loss for speed this
        # single-writer app does not need.
        #
        # The delete->WAL switch needs a brief exclusive lock that the busy
        # handler does not cover, and the pragma does not necessarily raise
        # when the switch cannot complete -- it *returns the current mode*
        # instead. A caller losing the race to a concurrent init_db() can
        # therefore get "database is locked" or a "delete" return. Both
        # failure shapes are retried until the deadline (the winner holds the
        # lock only for the switch itself), and only a "wal" return proceeds:
        # the migrations must never run on a database that is not in WAL mode.
        deadline = time.monotonic() + 5.0
        wal_error: sqlite3.OperationalError | None = None
        mode: str | None = None
        while True:
            try:
                mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            except sqlite3.OperationalError as exc:
                if wal_error is None:
                    wal_error = exc
            else:
                if str(mode).lower() == "wal":
                    break
            if time.monotonic() >= deadline:
                if wal_error is not None:
                    raise wal_error
                raise RuntimeError(
                    f"could not enable WAL journal mode (still {mode!r})"
                )
            time.sleep(0.05)
        run_migrations(conn)
    finally:
        conn.close()


def resolve_backup_dir() -> Path:
    """Directory holding the periodic backups: PROJECTFIVE_BACKUP_DIR when
    set, otherwise a "backups" directory next to the database file. Resolved
    on demand so a reconfigured DB_PATH takes effect."""
    return BACKUP_DIR if BACKUP_DIR is not None else DB_PATH.parent / "backups"


def backup_database(
    db_path: Path | str,
    backup_dir: Path | str,
    keep: int,
    timestamp: str | None = None,
) -> Path:
    """Snapshot *db_path* into *backup_dir* with the SQLite online backup API.

    The source is opened read-only and copied page by page through
    Connection.backup(), which produces a consistent snapshot without
    disturbing the live app's connections: under WAL a backup reader never
    blocks the checker's writes, and the read-only source connection can
    never modify the database. The result is a self-contained copy of the
    database -- copying a backup file back over the database path restores
    it (that is the restore procedure; no restore endpoint exists).

    Filenames are timestamped (``monitors-YYYYMMDD-HHMMSS.db``, UTC) so
    sorting them orders backups chronologically; after each backup the
    directory is pruned to the newest *keep* files. *timestamp* overrides
    the stamp in the filename (tests use it for deterministic names).
    """
    source_path = Path(db_path)
    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    if timestamp is None:
        timestamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    target_path = target_dir / f"monitors-{timestamp}.db"

    source = sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        target = sqlite3.connect(target_path)
        try:
            source.backup(target)
        finally:
            target.close()
    except BaseException:
        # A failed backup must not leave a partial file behind: pruning
        # would count it as a valid (newest) backup and a restore would
        # trip over it.
        target_path.unlink(missing_ok=True)
        raise
    finally:
        source.close()

    # Prune to the newest *keep* backups. The timestamped names sort
    # chronologically, so the oldest files are the leading ones. Only
    # files with the backup prefix are touched; the directory is dedicated
    # to backups.
    backups = sorted(target_dir.glob("monitors-*.db"))
    for stale in backups[: max(0, len(backups) - keep)]:
        stale.unlink()
    return target_path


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


class SSRFGuardError(ValueError):
    """A monitor URL (or redirect hop) points at a non-public destination.

    Raised by the SSRF guard (roadmap 2c) when a URL's host is, or resolves
    to, an address outside the public internet: loopback, private (RFC1918),
    link-local (169.254.0.0/16 covers the cloud-metadata endpoint),
    multicast, reserved, or unspecified. Monitor creation answers 422; a
    check records a failed check instead of fetching the target.
    """


# Redirect hops a single check follows before failing. The guard
# re-validates every hop; this bound also breaks redirect loops.
MAX_REDIRECT_HOPS = 10


def _is_public_address(address: str) -> bool:
    """True if *address* is a globally-routable public IP address.

    Every non-public category is rejected explicitly -- loopback, private,
    link-local, multicast, reserved, unspecified -- and the address must
    additionally pass ``is_global``. The explicit checks are not redundant:
    Python's ``is_global`` has quirks (it reports multicast addresses such
    as 224.0.0.1 as global, and its special-purpose ranges differ between
    Python versions), while ``is_global`` alone would let ranges like
    100.64.0.0/10 (CGNAT, not globally routable) slip through on versions
    that do not mark them private. IPv4-mapped IPv6 literals are unwrapped
    to their embedded v4 address first, so ``::ffff:127.0.0.1`` cannot
    bypass the classification.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _resolve_addresses(host: str) -> list[str]:
    """Every address *host* maps to.

    Literal IP hosts short-circuit (no DNS needed); hostnames go through
    the system resolver. Blocking by design -- callers on the event loop
    (check_once) offload it to a worker thread.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return [host]
    return [
        info[4][0]
        for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ]


def validate_public_url(url: str) -> None:
    """Reject *url* unless its host is a public internet address (SSRF
    guard, roadmap 2c).

    Raises SSRFGuardError for a non-http(s) scheme, a missing hostname, a
    host that resolves to no addresses at all, or any host that is -- or
    resolves to -- a non-public address. Literal IP hosts are classified
    directly; hostnames are resolved via DNS first.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SSRFGuardError(f"url scheme {parsed.scheme!r} is not http(s)")
    host = parsed.hostname
    if not host:
        raise SSRFGuardError("url has no hostname")
    addresses = _resolve_addresses(host)
    if not addresses:
        # Fail closed: a host that resolves to nothing at all must not
        # vacuously pass the loop below.
        raise SSRFGuardError(f"{host!r} resolved to no addresses")
    for address in addresses:
        if not _is_public_address(address):
            raise SSRFGuardError(f"{host!r} is not a public address ({address})")


async def _validate_url_async(url: str) -> None:
    """validate_public_url() for the async check path: the blocking
    resolver call runs in a worker thread so the event loop keeps serving."""
    await asyncio.to_thread(validate_public_url, url)


async def _guarded_get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    """GET *url* under the SSRF guard, following redirects manually.

    Every request -- the first one and every redirect hop -- is validated
    (its host must be, or resolve to, public addresses) before it is
    issued. Redirects are deliberately *not* left to httpx
    (``follow_redirects=False`` per request, overriding whatever the client
    was configured with): httpx would connect to a redirect target before
    any validation could see it, which is exactly the hole a public URL
    302-ing to an internal address would exploit. With
    ALLOW_PRIVATE_URLS set the guard is skipped entirely and redirects are
    still followed, but capped at MAX_REDIRECT_HOPS (httpx's own default
    cap was 20).
    """
    guard = not ALLOW_PRIVATE_URLS
    if guard:
        await _validate_url_async(url)
    current = url
    for _ in range(MAX_REDIRECT_HOPS + 1):
        resp = await client.get(current, follow_redirects=False)
        if not resp.has_redirect_location:
            return resp
        next_url = str(resp.url.join(resp.headers["location"]))
        if guard:
            await _validate_url_async(next_url)
        current = next_url
    raise SSRFGuardError(f"too many redirects (limit {MAX_REDIRECT_HOPS})")


async def check_once(client: httpx.AsyncClient, monitor: dict) -> dict:
    """Run a single HTTP check and record its raw result and verdict.

    The SSRF guard (roadmap 2c) validates the URL before *every* request,
    not just at creation: a hostname that resolved publicly when the
    monitor was created can resolve privately by check time (DNS
    rebinding), so check_once re-resolves and re-classifies before the
    request -- and again for every redirect hop. Residual risk: between
    this validation and httpx's own connect-time resolution, a malicious
    DNS server could answer the guard with a public address and the
    connection with a private one; closing that gap entirely would mean
    pinning the validated IP into the connection (custom transport with
    Host/SNI handling), which is out of scope here. With
    PROJECTFIVE_ALLOW_PRIVATE_URLS set, the guard is disabled.
    """
    started = time.perf_counter()
    ok, status_code, error = False, None, None
    try:
        resp = await _guarded_get(client, monitor["url"])
        status_code = resp.status_code
        ok = status_code < 400
        if not ok:
            error = f"HTTP {status_code}"
    except SSRFGuardError as exc:
        error = f"SSRF guard: {exc}"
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


async def backup_loop() -> None:
    """Periodic database backups (roadmap 1d).

    Sleeps BACKUP_INTERVAL_SECONDS between runs, so a backup never runs
    more often than the configured interval (and not at startup, which
    keeps restarts cheap). A failing backup is logged and skipped -- it
    must never take the app down.
    """
    while True:
        await asyncio.sleep(BACKUP_INTERVAL_SECONDS)
        try:
            path = backup_database(DB_PATH, resolve_backup_dir(), BACKUP_KEEP)
            log.info("wrote database backup %s", path)
        except Exception:
            log.exception("database backup failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    app.state.http = httpx.AsyncClient(
        timeout=httpx.Timeout(CHECK_TIMEOUT_SECONDS),
        # Redirects are policed hop by hop by check_once()'s SSRF guard
        # (roadmap 2c), which re-validates every Location target before
        # following it -- the client itself must never follow one.
        follow_redirects=False,
        headers={"User-Agent": "projectFive-uptime/1.0"},
    )
    app.state.last_tick = time.time()
    app.state.scheduler_running = True
    task = asyncio.create_task(scheduler_loop(app))
    backup_task = asyncio.create_task(backup_loop())
    log.info("uptime scheduler started (tick=%ss)", TICK_SECONDS)
    log.info(
        "backup loop started (interval=%ss keep=%s dir=%s)",
        BACKUP_INTERVAL_SECONDS,
        BACKUP_KEEP,
        resolve_backup_dir(),
    )
    try:
        yield
    finally:
        app.state.scheduler_running = False
        task.cancel()
        backup_task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        try:
            await backup_task
        except asyncio.CancelledError:
            pass
        await app.state.http.aclose()


app = FastAPI(title="projectFive", lifespan=lifespan)

# CORS (roadmap 2d): an explicit, env-configurable origin allowlist replaces
# the old wildcard (allow_origins/methods/headers = ["*"]). Same-origin use
# -- the app serving the status page itself, including behind a path-prefix
# proxy like code-server -- is unaffected: CORS only matters cross-origin,
# and same-origin requests need no CORS headers. The default allowlist
# covers the one documented cross-origin caller: the page opened directly
# from disk (file://), whose Origin is the literal "null". Methods and
# headers are restricted to what the API actually uses; credentials stay
# off (no cookie auth exists, and credentials must never be combined with
# a wildcard). See CORS_ORIGINS above and README -> Configuration/CORS.
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "DELETE", "HEAD", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    allow_credentials=False,
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def require_api_auth(request: Request) -> None:
    """Gate every /api/* route (wired once via the api router's dependencies).

    With no PROJECTFIVE_ADMIN_TOKEN configured this is a no-op and the API
    stays open, exactly as before auth existed. Otherwise every request must
    present ``Authorization: Bearer <token>``:

    - the admin token may do anything (reads and mutations);
    - the viewer token may only read (GET/HEAD): a mutating method with a
      valid viewer token gets 403 -- authenticated, but insufficient
      privilege;
    - a missing, malformed, or wrong token gets 401.

    Tokens are compared with hmac.compare_digest (constant time) on UTF-8
    bytes -- never with ``==`` -- so comparison timing does not leak the
    token and non-ASCII tokens cannot raise.
    """
    if ADMIN_TOKEN is None:
        return
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = presented.strip().encode("utf-8")
    if not token:
        raise HTTPException(status_code=401, detail="missing bearer token")
    if hmac.compare_digest(token, ADMIN_TOKEN.encode("utf-8")):
        return
    if VIEWER_TOKEN is not None and hmac.compare_digest(
        token, VIEWER_TOKEN.encode("utf-8")
    ):
        if request.method in ("GET", "HEAD"):
            return
        raise HTTPException(status_code=403, detail="viewer token is read-only")
    raise HTTPException(status_code=401, detail="invalid token")


# Shared bucket for requests that carry no client address at all (some
# proxies strip it): every such request spends one budget together.
_UNKNOWN_CLIENT = "unknown"


def rate_limit_mutation(request: Request) -> None:
    """Gate the mutating /api/* routes with the in-memory limiter.

    Wired onto the four mutating handlers only (create monitor, check one,
    check all, delete); GET routes, /health, and the static UI never reach
    it. The budget is keyed by client IP, so one busy client cannot
    exhaust another's -- and it is *not* exempt for the admin token: the
    point is protecting the monitored sites from being hammered through
    this server, whoever the caller is. Over the limit: 429 with a
    ``Retry-After`` header telling the client how long to wait.
    """
    client = request.client
    key = client.host if client is not None and client.host else _UNKNOWN_CLIENT
    allowed, retry_after = rate_limiter.hit(
        key, RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW_SECONDS
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="rate limit exceeded: too many mutating requests",
            headers={"Retry-After": str(retry_after)},
        )


# Every /api/* route lives on this router, so the auth dependency is declared
# in exactly one place (roadmap 2a) and no endpoint decorator repeats it.
# /health, /, and /static stay on the app itself and are never gated: health
# probes and the page shell must work; only the API calls from the page are
# authenticated. The rate-limit dependency (roadmap 2b) is the opposite case:
# it is wired onto the mutating handlers only, where hammering is possible.
api = APIRouter(prefix="/api", dependencies=[Depends(require_api_auth)])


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


@api.get("/monitors")
def list_monitors() -> list[dict]:
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM monitors ORDER BY id").fetchall()
        return [monitor_out(conn, r) for r in rows]
    finally:
        conn.close()


@api.post(
    "/monitors",
    status_code=201,
    dependencies=[Depends(rate_limit_mutation)],
)
def create_monitor(monitor: MonitorIn) -> dict:
    url = monitor.url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=422, detail="url must be an http(s) URL")
    if not ALLOW_PRIVATE_URLS:
        # SSRF guard (roadmap 2c): fail closed -- an unresolvable hostname
        # is rejected too, since the guard cannot prove it public. This is
        # the early check; check_once() re-validates before every request,
        # so a hostname that later stops resolving fails its checks rather
        # than blocking creation forever.
        try:
            validate_public_url(url)
        except SSRFGuardError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except socket.gaierror:
            raise HTTPException(
                status_code=422, detail="url hostname could not be resolved"
            ) from None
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


@api.delete(
    "/monitors/{monitor_id}",
    status_code=204,
    dependencies=[Depends(rate_limit_mutation)],
)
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


@api.post(
    "/monitors/{monitor_id}/check",
    status_code=201,
    dependencies=[Depends(rate_limit_mutation)],
)
async def check_now(monitor_id: int) -> dict:
    conn = get_conn()
    try:
        row = get_monitor(conn, monitor_id)
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="monitor not found")
    return await check_once(app.state.http, dict(row))


@api.post("/check-all", dependencies=[Depends(rate_limit_mutation)])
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


@api.get("/monitors/{monitor_id}/checks")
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


@api.get("/monitors/{monitor_id}/incidents")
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


# Attach the gated /api/* routes to the app (the router must be fully
# populated by the decorators above first).
app.include_router(api)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT)

import asyncio
import importlib
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module

# Every PROJECTFIVE_* variable the app reads at import time. The env-config
# tests clear all of them before reloading so they see a known state.
ENV_CONFIG_VARS = (
    "PROJECTFIVE_HOST",
    "PROJECTFIVE_PORT",
    "PROJECTFIVE_DB_PATH",
    "PROJECTFIVE_TICK_SECONDS",
    "PROJECTFIVE_CHECK_TIMEOUT_SECONDS",
    "PROJECTFIVE_FAILURE_THRESHOLD",
    "PROJECTFIVE_STATS_WINDOW",
    "PROJECTFIVE_RETENTION_CHECKS",
    "PROJECTFIVE_DEGRADED_LATENCY_MS",
    "PROJECTFIVE_BACKUP_DIR",
    "PROJECTFIVE_BACKUP_INTERVAL_SECONDS",
    "PROJECTFIVE_BACKUP_KEEP",
    "PROJECTFIVE_ADMIN_TOKEN",
    "PROJECTFIVE_VIEWER_TOKEN",
    "PROJECTFIVE_RATE_LIMIT_REQUESTS",
    "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS",
    "PROJECTFIVE_ALLOW_PRIVATE_URLS",
    "PROJECTFIVE_CORS_ORIGINS",
)


@pytest.fixture(autouse=True)
def clear_rate_limiter():
    """Start every test with an empty limiter: the in-memory buckets are
    module state, so without this a mutation-heavy test could leak its
    budget into the next one (reloads create a fresh limiter anyway)."""
    app_module.rate_limiter.clear()


# The public address every mocked hostname resolves to by default (the
# real address of example.com, for flavour).
PUBLIC_TEST_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def mock_dns(monkeypatch):
    """Keep the SSRF guard's DNS off the real network (roadmap 2c).

    Every hostname resolves to a public address by default -- localhost
    resolves to 127.0.0.1, like the real world -- and a test can override
    individual hosts through the yielded mapping (e.g. to simulate a
    hostname that resolves privately; an empty list simulates a hostname
    that resolves to nothing at all). socket.getaddrinfo is patched (not
    an app-module attribute) so the mock also survives importlib.reload()
    in the env-config tests.
    """
    overrides: dict[str, list[str]] = {}

    def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if host in overrides:
            addresses = overrides[host]
            if not addresses:
                return []
            address = addresses[0]
        elif host == "localhost":
            address = "127.0.0.1"
        else:
            address = PUBLIC_TEST_IP
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return overrides


@pytest.fixture
def reload_app_with_env():
    """Reload app_module so its constants are re-read from the environment.

    The returned callable takes a dict of PROJECTFIVE_* overrides; every
    other PROJECTFIVE_* variable is cleared first so the test sees a known
    state. The environment and the module constants are restored afterwards
    so other tests are unaffected.
    """
    saved = {name: os.environ[name] for name in ENV_CONFIG_VARS if name in os.environ}

    def reload_with(overrides):
        for name in ENV_CONFIG_VARS:
            os.environ.pop(name, None)
        os.environ.update({name: str(value) for name, value in overrides.items()})
        importlib.reload(app_module)

    yield reload_with

    for name in ENV_CONFIG_VARS:
        os.environ.pop(name, None)
    os.environ.update(saved)
    importlib.reload(app_module)


@pytest.fixture
def db(tmp_path, monkeypatch):
    db_path = tmp_path / "monitors.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    return db_path


def create_monitor(db_path, name="example"):
    conn = sqlite3.connect(db_path)
    cur = conn.execute(
        """
        INSERT INTO monitors (name, url, interval_seconds, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (name, "https://example.com", 60, 0.0),
    )
    conn.commit()
    monitor_id = cur.lastrowid
    conn.close()
    return monitor_id


def monitor_row(db_path, monitor_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,)).fetchone()
    conn.close()
    return row


def incident_rows(db_path, monitor_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM incidents WHERE monitor_id = ? ORDER BY started_at",
        (monitor_id,),
    ).fetchall()
    conn.close()
    return rows


def migration_rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version"
    ).fetchall()
    conn.close()
    return rows


def table_dump(db_path):
    """Full contents of every table, as {table: [row-tuples]}, for
    comparing a database against its backup."""
    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in tables
        }
    finally:
        conn.close()


def make_legacy_db(db_path):
    """Build a pre-migration database: monitors + checks only (no state /
    consecutive_failures columns, no incidents table) with a check history
    that implies the monitor is DOWN. Returns the monitor id."""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
            ts REAL NOT NULL,
            ok INTEGER NOT NULL,
            status_code INTEGER,
            latency_ms REAL,
            error TEXT
        );
        """
    )
    monitor_id = conn.execute(
        """
        INSERT INTO monitors (name, url, interval_seconds, created_at)
        VALUES ('legacy', 'https://example.com', 60, 0)
        """
    ).lastrowid
    conn.executemany(
        """
        INSERT INTO checks (monitor_id, ts, ok, status_code, latency_ms, error)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (monitor_id, 1, 1, 200, 8, None),
            (monitor_id, 2, 0, 500, 10, "HTTP 500"),
            (monitor_id, 3, 0, 500, 10, "HTTP 500"),
            (monitor_id, 4, 0, 500, 10, "HTTP 500"),
        ],
    )
    conn.commit()
    conn.close()
    return monitor_id


def test_next_verdict_requires_consecutive_failures():
    assert app_module.next_verdict(app_module.STATE_UNKNOWN, 0, False) == (
        app_module.STATE_UNKNOWN,
        1,
    )
    assert app_module.next_verdict(app_module.STATE_UNKNOWN, 1, False) == (
        app_module.STATE_DOWN,
        2,
    )
    assert app_module.next_verdict(app_module.STATE_UP, 0, False) == (
        app_module.STATE_UP,
        1,
    )
    assert app_module.next_verdict(app_module.STATE_UP, 1, False) == (
        app_module.STATE_DOWN,
        2,
    )
    assert app_module.next_verdict(app_module.STATE_DOWN, 2, False) == (
        app_module.STATE_DOWN,
        3,
    )
    assert app_module.next_verdict(app_module.STATE_DOWN, 2, True) == (
        app_module.STATE_UP,
        0,
    )


def test_record_check_tracks_incident_lifecycle(db):
    monitor_id = create_monitor(db)

    app_module.record_check(monitor_id, 100, False, 500, 12, "HTTP 500")
    row = monitor_row(db, monitor_id)
    assert row["state"] == app_module.STATE_UNKNOWN
    assert row["consecutive_failures"] == 1
    assert incident_rows(db, monitor_id) == []

    app_module.record_check(monitor_id, 101, False, 500, 12, "HTTP 500")
    row = monitor_row(db, monitor_id)
    assert row["state"] == app_module.STATE_DOWN
    assert row["consecutive_failures"] == 2
    incidents = incident_rows(db, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["started_at"] == 101
    assert incidents[0]["resolved_at"] is None

    app_module.record_check(monitor_id, 102, False, 503, 12, "HTTP 503")
    assert len(incident_rows(db, monitor_id)) == 1
    assert monitor_row(db, monitor_id)["consecutive_failures"] == 3

    app_module.record_check(monitor_id, 103, True, 200, 8, None)
    row = monitor_row(db, monitor_id)
    assert row["state"] == app_module.STATE_UP
    assert row["consecutive_failures"] == 0
    incidents = incident_rows(db, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["resolved_at"] == 103

    # A single failure after recovery does not create another incident.
    app_module.record_check(monitor_id, 104, False, 500, 12, "HTTP 500")
    assert monitor_row(db, monitor_id)["state"] == app_module.STATE_UP
    assert len(incident_rows(db, monitor_id)) == 1
    app_module.record_check(monitor_id, 105, True, 200, 8, None)

    # Two new failures start a new incident.
    app_module.record_check(monitor_id, 106, False, 500, 12, "HTTP 500")
    app_module.record_check(monitor_id, 107, False, 500, 12, "HTTP 500")
    incidents = incident_rows(db, monitor_id)
    assert len(incidents) == 2
    assert incidents[-1]["started_at"] == 107
    assert incidents[-1]["resolved_at"] is None


def test_success_after_first_failure_does_not_create_incident(db):
    monitor_id = create_monitor(db)
    app_module.record_check(monitor_id, 1, False, 500, 10, "HTTP 500")
    app_module.record_check(monitor_id, 2, True, 200, 8, None)

    row = monitor_row(db, monitor_id)
    assert row["state"] == app_module.STATE_UP
    assert row["consecutive_failures"] == 0
    assert incident_rows(db, monitor_id) == []


@pytest.mark.parametrize("status_code, expected_ok", [(200, True), (500, False)])
def test_check_once_records_http_result(db, status_code, expected_ok):
    monitor_id = create_monitor(db)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status_code, request=request)
    )

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "https://example.com"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is expected_ok
    row = monitor_row(db, monitor_id)
    if expected_ok:
        assert row["state"] == app_module.STATE_UP
    else:
        assert row["state"] == app_module.STATE_UNKNOWN
        assert row["consecutive_failures"] == 1


def test_legacy_schema_is_backfilled(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
            ts REAL NOT NULL,
            ok INTEGER NOT NULL,
            status_code INTEGER,
            latency_ms REAL,
            error TEXT
        );
        """
    )
    monitor_id = conn.execute(
        """
        INSERT INTO monitors (name, url, interval_seconds, created_at)
        VALUES ('legacy', 'https://example.com', 60, 0)
        """
    ).lastrowid
    conn.executemany(
        """
        INSERT INTO checks (monitor_id, ts, ok, status_code, latency_ms, error)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (monitor_id, 1, 1, 200, 8, None),
            (monitor_id, 2, 0, 500, 10, "HTTP 500"),
            (monitor_id, 3, 0, 500, 10, "HTTP 500"),
            (monitor_id, 4, 0, 500, 10, "HTTP 500"),
        ],
    )
    conn.commit()
    conn.close()

    app_module.init_db()
    row = monitor_row(db_path, monitor_id)
    assert row["state"] == app_module.STATE_DOWN
    assert row["consecutive_failures"] == 3
    incidents = incident_rows(db_path, monitor_id)
    assert len(incidents) == 1
    # The second consecutive failure confirmed the incident.
    assert incidents[0]["started_at"] == 3


def test_fresh_db_gets_full_schema_and_latest_version(tmp_path, monkeypatch):
    db_path = tmp_path / "fresh.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)

    app_module.init_db()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"monitors", "checks", "incidents", "schema_migrations"} <= tables
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(monitors)")}
    assert {"state", "consecutive_failures"} <= columns
    indexes = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert {"idx_checks_monitor_ts", "idx_incidents_open_monitor"} <= indexes
    conn.close()

    expected = [(m.version, m.name) for m in app_module.MIGRATIONS]
    assert expected, "no migrations defined"
    recorded = [(r["version"], r["name"]) for r in migration_rows(db_path)]
    assert recorded == expected


def test_legacy_db_is_migrated_and_backfilled(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy-migrations.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    monitor_id = make_legacy_db(db_path)

    app_module.init_db()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "incidents" in tables
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(monitors)")}
    assert {"state", "consecutive_failures"} <= columns
    conn.close()

    expected = [(m.version, m.name) for m in app_module.MIGRATIONS]
    recorded = [(r["version"], r["name"]) for r in migration_rows(db_path)]
    assert recorded == expected

    # Backfill inferred the same state/incident as before migrations.
    row = monitor_row(db_path, monitor_id)
    assert row["state"] == app_module.STATE_DOWN
    assert row["consecutive_failures"] == 3
    incidents = incident_rows(db_path, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["started_at"] == 3


def test_init_db_is_idempotent(tmp_path, monkeypatch):
    db_path = tmp_path / "twice.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    monitor_id = make_legacy_db(db_path)

    app_module.init_db()
    first_run = migration_rows(db_path)
    assert len(first_run) == len(app_module.MIGRATIONS)

    # Simulate the monitor recovering after the backfill: if the second
    # init_db() re-ran the backfill migration it would flip the state back
    # to DOWN and open a duplicate incident.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE monitors SET state = 'up', consecutive_failures = 0 WHERE id = ?",
        (monitor_id,),
    )
    conn.execute(
        "UPDATE incidents SET resolved_at = 10 WHERE monitor_id = ?", (monitor_id,)
    )
    conn.commit()
    conn.close()

    app_module.init_db()

    assert migration_rows(db_path) == first_run
    row = monitor_row(db_path, monitor_id)
    assert row["state"] == app_module.STATE_UP
    assert row["consecutive_failures"] == 0
    incidents = incident_rows(db_path, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["resolved_at"] == 10


def test_failed_migration_rolls_back_and_retry_backfills(tmp_path, monkeypatch):
    db_path = tmp_path / "failing.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    monitor_id = make_legacy_db(db_path)
    real_backfill = app_module.backfill_monitor_states

    def explode(conn):
        raise RuntimeError("backfill exploded")

    monkeypatch.setattr(app_module, "backfill_monitor_states", explode)
    with pytest.raises(RuntimeError, match="backfill exploded"):
        app_module.init_db()

    # Migration 1 committed on its own; migration 2 failed, so it left no
    # version record and its ALTER TABLEs were rolled back with the failed
    # transaction (a crash between the ALTERs and the version insert must
    # not silently skip the backfill on the next run).
    versions = [r["version"] for r in migration_rows(db_path)]
    assert 1 in versions
    assert 2 not in versions
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(monitors)")}
    conn.close()
    assert "state" not in columns
    assert "consecutive_failures" not in columns

    # A later successful init_db() performs the full upgrade.
    monkeypatch.setattr(app_module, "backfill_monitor_states", real_backfill)
    app_module.init_db()

    row = monitor_row(db_path, monitor_id)
    assert row["state"] == app_module.STATE_DOWN
    assert row["consecutive_failures"] == 3
    incidents = incident_rows(db_path, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["started_at"] == 3
    recorded = [(r["version"], r["name"]) for r in migration_rows(db_path)]
    assert recorded == [(m.version, m.name) for m in app_module.MIGRATIONS]


def test_monitors_only_legacy_db_is_upgraded(tmp_path, monkeypatch):
    db_path = tmp_path / "monitors-only.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )
    monitor_id = conn.execute(
        """
        INSERT INTO monitors (name, url, interval_seconds, created_at)
        VALUES ('ancient', 'https://example.com', 60, 0)
        """
    ).lastrowid
    conn.commit()
    conn.close()

    app_module.init_db()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    conn.close()
    assert {"monitors", "checks", "incidents", "schema_migrations"} <= tables
    # No check history exists, so the backfill leaves the column defaults.
    row = monitor_row(db_path, monitor_id)
    assert row["state"] == app_module.STATE_UNKNOWN
    assert row["consecutive_failures"] == 0
    assert incident_rows(db_path, monitor_id) == []
    recorded = [(r["version"], r["name"]) for r in migration_rows(db_path)]
    assert recorded == [(m.version, m.name) for m in app_module.MIGRATIONS]


def test_zero_byte_db_file_is_initialized(tmp_path, monkeypatch):
    db_path = tmp_path / "zero-bytes.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    db_path.write_bytes(b"")

    app_module.init_db()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    conn.close()
    assert {"monitors", "checks", "incidents", "schema_migrations"} <= tables
    recorded = [(r["version"], r["name"]) for r in migration_rows(db_path)]
    assert recorded == [(m.version, m.name) for m in app_module.MIGRATIONS]


def test_partial_column_db_gets_missing_column_and_backfill(tmp_path, monkeypatch):
    db_path = tmp_path / "partial.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            created_at REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'unknown'
        );
        CREATE TABLE checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
            ts REAL NOT NULL,
            ok INTEGER NOT NULL,
            status_code INTEGER,
            latency_ms REAL,
            error TEXT
        );
        """
    )
    monitor_id = conn.execute(
        """
        INSERT INTO monitors (name, url, interval_seconds, created_at, state)
        VALUES ('partial', 'https://example.com', 60, 0, 'unknown')
        """
    ).lastrowid
    conn.executemany(
        """
        INSERT INTO checks (monitor_id, ts, ok, status_code, latency_ms, error)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (monitor_id, 1, 1, 200, 8, None),
            (monitor_id, 2, 0, 500, 10, "HTTP 500"),
            (monitor_id, 3, 0, 500, 10, "HTTP 500"),
            (monitor_id, 4, 0, 500, 10, "HTTP 500"),
        ],
    )
    conn.commit()
    conn.close()

    app_module.init_db()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(monitors)")}
    conn.close()
    assert {"state", "consecutive_failures"} <= columns
    row = monitor_row(db_path, monitor_id)
    assert row["state"] == app_module.STATE_DOWN
    assert row["consecutive_failures"] == 3
    incidents = incident_rows(db_path, monitor_id)
    assert len(incidents) == 1
    assert incidents[0]["started_at"] == 3
    recorded = [(r["version"], r["name"]) for r in migration_rows(db_path)]
    assert recorded == [(m.version, m.name) for m in app_module.MIGRATIONS]


def test_concurrent_init_db_calls_serialize(tmp_path, monkeypatch):
    db_path = tmp_path / "concurrent.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)

    errors = []

    def run_init():
        try:
            app_module.init_db()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run_init) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)

    # BEGIN IMMEDIATE + busy_timeout serialize the callers; each re-checks
    # the recorded versions inside the lock, so no caller fails on a
    # duplicate schema_migrations insert and every migration ran once.
    assert errors == []
    recorded = [(r["version"], r["name"]) for r in migration_rows(db_path)]
    assert recorded == [(m.version, m.name) for m in app_module.MIGRATIONS]

    # The four-way race on the delete->WAL switch must also have ended in
    # WAL mode: init_db() only proceeds past the pragma when it reports
    # "wal", so a caller that silently lost the race would have failed
    # here (or earlier) instead of leaving the database in delete mode.
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_init_db_enables_wal(tmp_path, monkeypatch):
    db_path = tmp_path / "wal.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)

    app_module.init_db()

    # WAL is a persistent property of the database file: even a fresh,
    # app-independent connection sees it.
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_backup_writes_valid_copy(tmp_path, monkeypatch):
    db_path = tmp_path / "backup-source.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    monitor_id = create_monitor(db_path)
    app_module.record_check(monitor_id, 1, True, 200, 5.0, None)
    app_module.record_check(monitor_id, 2, False, 500, 7.0, "HTTP 500")

    # The backup directory does not exist yet and must be created.
    backup_dir = tmp_path / "backups"
    path = app_module.backup_database(
        db_path, backup_dir, keep=7, timestamp="20260102-030405"
    )

    assert path == backup_dir / "monitors-20260102-030405.db"
    assert path.exists()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        monitor = conn.execute(
            "SELECT * FROM monitors WHERE id = ?", (monitor_id,)
        ).fetchone()
        assert monitor["name"] == "example"
        assert monitor["url"] == "https://example.com"
        checks = conn.execute(
            "SELECT * FROM checks WHERE monitor_id = ? ORDER BY ts", (monitor_id,)
        ).fetchall()
        assert len(checks) == 2
        assert [check["status_code"] for check in checks] == [200, 500]
        assert [check["ok"] for check in checks] == [1, 0]
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"monitors", "checks", "incidents", "schema_migrations"} <= tables
    finally:
        conn.close()


def test_backup_restore_matches_source(tmp_path, monkeypatch):
    """Restore verification: the backup file is a self-contained copy of
    the database, so restoring it (copying it back over the database path)
    yields exactly the source contents -- monitors, checks and the
    incident they opened, queryable without any sidecar files."""
    db_path = tmp_path / "restore-source.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    monitor_id = create_monitor(db_path)
    app_module.record_check(monitor_id, 1, False, 500, 7.0, "HTTP 500")
    app_module.record_check(monitor_id, 2, False, 500, 7.0, "HTTP 500")
    assert len(incident_rows(db_path, monitor_id)) == 1

    backup_path = app_module.backup_database(
        db_path, tmp_path / "backups", keep=7, timestamp="20260102-030405"
    )

    # Same data as the source, table for table.
    assert table_dump(backup_path) == table_dump(db_path)

    # And a bare copy of the backup file is a fully working database.
    restored_path = tmp_path / "restored.db"
    restored_path.write_bytes(backup_path.read_bytes())
    conn = sqlite3.connect(restored_path)
    conn.row_factory = sqlite3.Row
    try:
        monitor = conn.execute(
            "SELECT * FROM monitors WHERE id = ?", (monitor_id,)
        ).fetchone()
        assert monitor["state"] == app_module.STATE_DOWN
        assert monitor["consecutive_failures"] == 2
        assert len(
            conn.execute(
                "SELECT * FROM checks WHERE monitor_id = ?", (monitor_id,)
            ).fetchall()
        ) == 2
        incidents = conn.execute(
            "SELECT * FROM incidents WHERE monitor_id = ?", (monitor_id,)
        ).fetchall()
        assert len(incidents) == 1
        assert incidents[0]["resolved_at"] is None
    finally:
        conn.close()


def test_backup_retention_keeps_newest(tmp_path, monkeypatch):
    db_path = tmp_path / "retention-backup.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    create_monitor(db_path)

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    # Decoys: pruning only touches files with the backup prefix.
    (backup_dir / "notes.txt").write_text("keep me")
    (backup_dir / "other.db").write_bytes(b"not a backup")

    stamps = ("20260101-000001", "20260101-000002", "20260101-000003")
    for stamp in stamps:
        app_module.backup_database(db_path, backup_dir, keep=2, timestamp=stamp)

    # With keep=2 only the two newest timestamped files survive; the decoys
    # are preserved untouched.
    remaining = sorted(entry.name for entry in backup_dir.iterdir())
    assert remaining == [
        "monitors-20260101-000002.db",
        "monitors-20260101-000003.db",
        "notes.txt",
        "other.db",
    ]
    assert (backup_dir / "notes.txt").read_text() == "keep me"


def test_backup_does_not_disturb_live_connection(tmp_path, monkeypatch):
    """A backup running while the app holds a live (read) connection must
    neither block that connection nor miss its data -- under WAL the
    backup reads a consistent snapshot alongside live readers/writers."""
    db_path = tmp_path / "live.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    monitor_id = create_monitor(db_path)
    app_module.record_check(monitor_id, 1, True, 200, 5.0, None)

    live = sqlite3.connect(db_path)
    live.row_factory = sqlite3.Row
    try:
        # An open read transaction on the live connection...
        live.execute("BEGIN")
        live.execute("SELECT * FROM monitors").fetchall()
        # ...must not stop a concurrent backup...
        path = app_module.backup_database(
            db_path, tmp_path / "backups", keep=7, timestamp="20260102-030405"
        )
        conn = sqlite3.connect(path)
        try:
            assert len(conn.execute("SELECT * FROM checks").fetchall()) == 1
        finally:
            conn.close()
        # ...and must not disturb the live connection afterwards.
        assert live.execute("SELECT count(*) FROM checks").fetchone()[0] == 1
        live.rollback()
    finally:
        live.close()


def test_backup_loop_survives_failures(tmp_path, monkeypatch):
    """A failing backup (here: a missing database file) is logged and
    skipped; the loop keeps running instead of taking the app down."""
    monkeypatch.setattr(app_module, "BACKUP_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "missing.db")

    async def run():
        task = asyncio.create_task(app_module.backup_loop())
        try:
            await asyncio.sleep(0.1)
            assert not task.done(), "backup loop died on a failing backup"
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(run())


def test_backup_loop_writes_backups(tmp_path, monkeypatch):
    """The periodic loop's success path: with a short interval it wakes up
    after each sleep and writes a valid backup. Sleep-first design: the
    first backup appears only after the first interval has elapsed."""
    db_path = tmp_path / "loop.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    monitor_id = create_monitor(db_path)
    app_module.record_check(monitor_id, 1, True, 200, 5.0, None)

    interval = 0.2
    monkeypatch.setattr(app_module, "BACKUP_INTERVAL_SECONDS", interval)
    backup_dir = tmp_path / "backups"

    async def run():
        started = time.monotonic()
        task = asyncio.create_task(app_module.backup_loop())
        try:
            deadline = started + 5.0
            while not any(backup_dir.glob("monitors-*.db")):
                if time.monotonic() >= deadline:
                    pytest.fail("backup_loop never wrote a backup")
                await asyncio.sleep(0.005)
            # Sleep-first: the first backup shows up only after the first
            # interval elapsed, not immediately at startup.
            assert time.monotonic() - started >= interval * 0.75
            paths = sorted(backup_dir.glob("monitors-*.db"))
            conn = sqlite3.connect(paths[-1])
            try:
                assert len(conn.execute("SELECT * FROM monitors").fetchall()) == 1
                assert len(conn.execute("SELECT * FROM checks").fetchall()) == 1
            finally:
                conn.close()
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(run())


def test_backup_failure_leaves_no_partial_file(tmp_path, monkeypatch):
    """A backup that dies mid-copy must not leave a partial file behind
    that a later prune would count as a valid (newest) backup."""
    db_path = tmp_path / "fail-backup.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    create_monitor(db_path)
    backup_dir = tmp_path / "backups"

    class ExplodingConnection(sqlite3.Connection):
        def backup(self, target, *args, **kwargs):
            # Write part of the database, then die mid-copy.
            target.execute("CREATE TABLE partial(x)")
            target.commit()
            raise sqlite3.OperationalError("backup exploded")

    real_connect = sqlite3.connect

    def exploding_connect(*args, **kwargs):
        kwargs.setdefault("factory", ExplodingConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(app_module.sqlite3, "connect", exploding_connect)
    with pytest.raises(sqlite3.OperationalError, match="backup exploded"):
        app_module.backup_database(
            db_path, backup_dir, keep=7, timestamp="20260102-030405"
        )

    # The partially written target is gone; only the (empty) backup
    # directory, created up front, remains.
    assert list(backup_dir.iterdir()) == []


def test_health_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "health.db")
    with TestClient(app_module.app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["scheduler_running"] is True
        assert body["last_tick_age_seconds"] >= 0
        assert body["failure_threshold"] == app_module.FAILURE_THRESHOLD

        app_module.app.state.scheduler_running = False
        response = client.get("/health")
        assert response.status_code == 503
        assert response.json()["status"] == "error"


def test_api_crud_and_incidents(tmp_path, monkeypatch):
    async def quiet_scheduler(app):
        app.state.scheduler_running = True
        app.state.last_tick = time.time()
        await asyncio.sleep(3600)

    monkeypatch.setattr(app_module, "scheduler_loop", quiet_scheduler)
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "api.db")

    with TestClient(app_module.app) as client:
        response = client.post(
            "/api/monitors",
            json={
                "name": "example",
                "url": "https://example.com",
                "interval_seconds": 60,
            },
        )
        assert response.status_code == 201
        monitor = response.json()
        assert monitor["state"] == app_module.STATE_UNKNOWN
        monitor_id = monitor["id"]

        invalid = client.post(
            "/api/monitors",
            json={"name": "bad", "url": "ftp://example.com", "interval_seconds": 60},
        )
        assert invalid.status_code == 422

        app_module.record_check(monitor_id, 100, False, 500, 10, "HTTP 500")
        app_module.record_check(monitor_id, 101, False, 500, 10, "HTTP 500")

        incidents = client.get(f"/api/monitors/{monitor_id}/incidents")
        assert incidents.status_code == 200
        assert len(incidents.json()) == 1
        assert incidents.json()[0]["started_at"] == 101

        monitors = client.get("/api/monitors").json()
        assert monitors[0]["state"] == app_module.STATE_DOWN
        assert monitors[0]["active_incident"]["started_at"] == 101

        assert client.delete(f"/api/monitors/{monitor_id}").status_code == 204
        assert client.get(f"/api/monitors/{monitor_id}/incidents").status_code == 404


def test_env_int_helper(monkeypatch):
    helper = app_module._env_int

    # Unset -> default; no range constraints apply to the default.
    monkeypatch.delenv("PROJECTFIVE_HELPER_TEST", raising=False)
    assert helper("PROJECTFIVE_HELPER_TEST", 5) == 5
    assert helper("PROJECTFIVE_HELPER_TEST", 5, minimum=100, maximum=100) == 5

    monkeypatch.setenv("PROJECTFIVE_HELPER_TEST", "42")
    assert helper("PROJECTFIVE_HELPER_TEST", 5) == 42
    assert helper("PROJECTFIVE_HELPER_TEST", 1, minimum=42, maximum=42) == 42

    # Non-numeric and out-of-range values fail fast with a clear message.
    monkeypatch.setenv("PROJECTFIVE_HELPER_TEST", "nope")
    with pytest.raises(ValueError, match="PROJECTFIVE_HELPER_TEST"):
        helper("PROJECTFIVE_HELPER_TEST", 5)
    monkeypatch.setenv("PROJECTFIVE_HELPER_TEST", "")
    with pytest.raises(ValueError, match="PROJECTFIVE_HELPER_TEST"):
        helper("PROJECTFIVE_HELPER_TEST", 5)
    monkeypatch.setenv("PROJECTFIVE_HELPER_TEST", "0")
    with pytest.raises(ValueError, match=r"must be >= 1"):
        helper("PROJECTFIVE_HELPER_TEST", 1, minimum=1)
    monkeypatch.setenv("PROJECTFIVE_HELPER_TEST", "11")
    with pytest.raises(ValueError, match=r"must be <= 10"):
        helper("PROJECTFIVE_HELPER_TEST", 1, minimum=1, maximum=10)


def test_config_defaults_without_env(reload_app_with_env):
    reload_app_with_env({})
    assert app_module.TICK_SECONDS == 5
    assert app_module.CHECK_TIMEOUT_SECONDS == 10
    assert app_module.FAILURE_THRESHOLD == 2
    assert app_module.HISTORY_WINDOW == 100
    assert app_module.KEEP_PER_MONITOR == 2000
    assert app_module.DEGRADED_LATENCY_MS == 2000
    # Backup defaults (roadmap 1d).
    assert app_module.BACKUP_DIR is None
    assert app_module.BACKUP_INTERVAL_SECONDS == 3600
    assert app_module.BACKUP_KEEP == 7
    # Rate-limit defaults (roadmap 2b).
    assert app_module.RATE_LIMIT_REQUESTS == 30
    assert app_module.RATE_LIMIT_WINDOW_SECONDS == 60
    # SSRF guard default (roadmap 2c): private URLs are blocked.
    assert app_module.ALLOW_PRIVATE_URLS is False
    # CORS default (roadmap 2d): only the file:// origin ("null") is allowed
    # cross-origin; same-origin use needs no CORS headers at all.
    assert app_module.CORS_ORIGINS == ["null"]
    # Without PROJECTFIVE_BACKUP_DIR, backups go to "backups" next to the DB.
    assert app_module.resolve_backup_dir() == app_module.DB_PATH.parent / "backups"
    # Pre-existing env config and the fixed interval bounds are unchanged.
    assert app_module.HOST == "0.0.0.0"
    assert app_module.PORT == 8000
    assert app_module.DB_PATH == app_module.BASE_DIR / "monitors.db"
    assert app_module.MIN_INTERVAL == 15
    assert app_module.MAX_INTERVAL == 3600


def test_config_env_overrides(reload_app_with_env):
    reload_app_with_env(
        {
            "PROJECTFIVE_TICK_SECONDS": 7,
            "PROJECTFIVE_CHECK_TIMEOUT_SECONDS": 3,
            "PROJECTFIVE_FAILURE_THRESHOLD": 3,
            "PROJECTFIVE_STATS_WINDOW": 25,
            "PROJECTFIVE_RETENTION_CHECKS": 50,
            "PROJECTFIVE_DEGRADED_LATENCY_MS": 750,
            "PROJECTFIVE_BACKUP_DIR": "/tmp/projectfive-backup-dir-test",
            "PROJECTFIVE_BACKUP_INTERVAL_SECONDS": 60,
            "PROJECTFIVE_BACKUP_KEEP": 3,
            "PROJECTFIVE_HOST": "127.0.0.1",
            "PROJECTFIVE_PORT": 9001,
            "PROJECTFIVE_RATE_LIMIT_REQUESTS": 10,
            "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS": 5,
            "PROJECTFIVE_ALLOW_PRIVATE_URLS": "true",
            "PROJECTFIVE_CORS_ORIGINS": "https://example.com,http://localhost:8000",
        }
    )
    assert app_module.TICK_SECONDS == 7
    assert app_module.CHECK_TIMEOUT_SECONDS == 3
    assert app_module.FAILURE_THRESHOLD == 3
    assert app_module.HISTORY_WINDOW == 25
    assert app_module.KEEP_PER_MONITOR == 50
    assert app_module.DEGRADED_LATENCY_MS == 750
    assert app_module.BACKUP_DIR == Path("/tmp/projectfive-backup-dir-test")
    assert app_module.BACKUP_INTERVAL_SECONDS == 60
    assert app_module.BACKUP_KEEP == 3
    assert app_module.resolve_backup_dir() == app_module.BACKUP_DIR
    assert app_module.HOST == "127.0.0.1"
    assert app_module.PORT == 9001
    assert app_module.RATE_LIMIT_REQUESTS == 10
    assert app_module.RATE_LIMIT_WINDOW_SECONDS == 5
    assert app_module.ALLOW_PRIVATE_URLS is True
    # CORS allowlist replaces the default entirely (roadmap 2d).
    assert app_module.CORS_ORIGINS == ["https://example.com", "http://localhost:8000"]


@pytest.mark.parametrize(
    "var, value",
    [
        ("PROJECTFIVE_TICK_SECONDS", "abc"),
        ("PROJECTFIVE_TICK_SECONDS", ""),
        ("PROJECTFIVE_TICK_SECONDS", "0"),
        ("PROJECTFIVE_CHECK_TIMEOUT_SECONDS", "-1"),
        ("PROJECTFIVE_FAILURE_THRESHOLD", "0"),
        ("PROJECTFIVE_STATS_WINDOW", "0"),
        ("PROJECTFIVE_RETENTION_CHECKS", "0"),
        ("PROJECTFIVE_DEGRADED_LATENCY_MS", "0"),
        ("PROJECTFIVE_BACKUP_INTERVAL_SECONDS", "abc"),
        ("PROJECTFIVE_BACKUP_INTERVAL_SECONDS", ""),
        ("PROJECTFIVE_BACKUP_INTERVAL_SECONDS", "0"),
        ("PROJECTFIVE_BACKUP_INTERVAL_SECONDS", "-1"),
        ("PROJECTFIVE_BACKUP_KEEP", "abc"),
        ("PROJECTFIVE_BACKUP_KEEP", "0"),
        ("PROJECTFIVE_BACKUP_KEEP", "-1"),
        ("PROJECTFIVE_BACKUP_DIR", ""),
        ("PROJECTFIVE_BACKUP_DIR", "   "),
        ("PROJECTFIVE_RATE_LIMIT_REQUESTS", "abc"),
        ("PROJECTFIVE_RATE_LIMIT_REQUESTS", "0"),
        ("PROJECTFIVE_RATE_LIMIT_REQUESTS", "-1"),
        ("PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS", "abc"),
        ("PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS", "0"),
        ("PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS", "-5"),
        ("PROJECTFIVE_ALLOW_PRIVATE_URLS", "maybe"),
        ("PROJECTFIVE_ALLOW_PRIVATE_URLS", ""),
        # CORS origins (roadmap 2d): blank values, empty entries, wildcards,
        # non-http(s) schemes, paths/queries/fragments, userinfo, missing
        # hostnames, malformed IPv6, and malformed ports are all refused --
        # an entry that could never match an Origin header is a typo, not
        # a policy.
        ("PROJECTFIVE_CORS_ORIGINS", ""),
        ("PROJECTFIVE_CORS_ORIGINS", "   "),
        ("PROJECTFIVE_CORS_ORIGINS", "https://example.com,"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://a.example,,https://b.example"),
        ("PROJECTFIVE_CORS_ORIGINS", "*"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://*.example.com"),
        ("PROJECTFIVE_CORS_ORIGINS", "example.com"),
        ("PROJECTFIVE_CORS_ORIGINS", "ftp://example.com"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://example.com/api"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://example.com?x=1"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://example.com#frag"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://user@example.com"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://:8000"),
        ("PROJECTFIVE_CORS_ORIGINS", "http://:80"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://[::1"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://example.com:abc"),
        ("PROJECTFIVE_CORS_ORIGINS", "https://example.com:"),
    ],
)
def test_invalid_config_fails_fast(reload_app_with_env, var, value):
    with pytest.raises(ValueError, match=var):
        reload_app_with_env({var: value})


def test_failure_threshold_override_changes_verdict(reload_app_with_env):
    reload_app_with_env({"PROJECTFIVE_FAILURE_THRESHOLD": 3})
    # With a threshold of 3, two failures are no longer enough to go DOWN.
    assert app_module.next_verdict(app_module.STATE_UNKNOWN, 0, False) == (
        app_module.STATE_UNKNOWN,
        1,
    )
    assert app_module.next_verdict(app_module.STATE_UNKNOWN, 1, False) == (
        app_module.STATE_UNKNOWN,
        2,
    )
    assert app_module.next_verdict(app_module.STATE_UNKNOWN, 2, False) == (
        app_module.STATE_DOWN,
        3,
    )


def test_retention_override_prunes_history(reload_app_with_env, tmp_path, monkeypatch):
    reload_app_with_env({"PROJECTFIVE_RETENTION_CHECKS": 2})
    db_path = tmp_path / "retention.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    monitor_id = create_monitor(db_path)

    for i in range(4):
        app_module.record_check(monitor_id, float(i), True, 200, 5.0, None)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        ids = [row["id"] for row in conn.execute("SELECT id FROM checks ORDER BY id")]
    finally:
        conn.close()
    # With the default retention (2000) all four checks would be kept; the
    # low override must actually prune, keeping only the newest ones.
    assert len(ids) <= 2
    assert ids[-1] == 4


# --- Token auth (roadmap 2a) -------------------------------------------------

TEST_ADMIN_TOKEN = "test-admin-token"
TEST_VIEWER_TOKEN = "test-viewer-token"
MONITOR_PAYLOAD = {
    "name": "example",
    "url": "https://example.com",
    "interval_seconds": 60,
}


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def quiet_scheduler(app):
    """Stand-in for the real scheduler loop in API tests: the health fields
    stay set, but no due-monitor check ever fires (and touches the network)."""
    app.state.scheduler_running = True
    app.state.last_tick = time.time()
    await asyncio.sleep(3600)


def use_quiet_scheduler(monkeypatch, db_path):
    """Point the app at a fresh test database and swap in the quiet
    scheduler loop. Call after reload_app_with_env so the patched module is
    the reloaded one."""
    monkeypatch.setattr(app_module, "scheduler_loop", quiet_scheduler)
    monkeypatch.setattr(app_module, "DB_PATH", db_path)


def stub_check_once(monkeypatch):
    """Replace check_once so the force-check endpoints record a successful
    check without any network traffic."""

    async def fake_check_once(client, monitor):
        return app_module.record_check(monitor["id"], time.time(), True, 200, 5.0, None)

    monkeypatch.setattr(app_module, "check_once", fake_check_once)


def test_auth_disabled_by_default(reload_app_with_env, tmp_path, monkeypatch):
    """Auth is opt-in: with neither token set the API is open exactly as
    before auth existed, and a blank token value counts as unset."""
    reload_app_with_env({})
    assert app_module.ADMIN_TOKEN is None
    assert app_module.VIEWER_TOKEN is None
    # Blank/whitespace values are treated as "not configured".
    reload_app_with_env(
        {"PROJECTFIVE_ADMIN_TOKEN": "   ", "PROJECTFIVE_VIEWER_TOKEN": ""}
    )
    assert app_module.ADMIN_TOKEN is None
    assert app_module.VIEWER_TOKEN is None

    use_quiet_scheduler(monkeypatch, tmp_path / "auth-default.db")
    with TestClient(app_module.app) as client:
        assert client.get("/api/monitors").status_code == 200
        created = client.post("/api/monitors", json=MONITOR_PAYLOAD)
        assert created.status_code == 201
        monitor_id = created.json()["id"]
        assert client.delete(f"/api/monitors/{monitor_id}").status_code == 204
        assert client.get("/health").status_code == 200


def test_admin_token_gates_api(reload_app_with_env, tmp_path, monkeypatch):
    """With PROJECTFIVE_ADMIN_TOKEN set, every /api/* route demands a valid
    bearer token; health probes and the static shell stay open."""
    reload_app_with_env({"PROJECTFIVE_ADMIN_TOKEN": TEST_ADMIN_TOKEN})
    use_quiet_scheduler(monkeypatch, tmp_path / "auth-admin.db")
    stub_check_once(monkeypatch)

    with TestClient(app_module.app) as client:
        # Unauthenticated: every API route refuses, reads and writes alike.
        assert client.get("/api/monitors").status_code == 401
        assert client.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 401
        assert client.post("/api/check-all").status_code == 401
        assert client.delete("/api/monitors/1").status_code == 401
        # Right scheme but wrong token -- and a header without the Bearer
        # scheme -- are both 401, never a pass.
        assert client.get("/api/monitors", headers=bearer("wrong-token")).status_code == 401
        assert (
            client.get(
                "/api/monitors", headers={"Authorization": TEST_ADMIN_TOKEN}
            ).status_code
            == 401
        )

        # The admin token works for everything.
        admin = bearer(TEST_ADMIN_TOKEN)
        assert client.get("/api/monitors", headers=admin).status_code == 200
        created = client.post("/api/monitors", json=MONITOR_PAYLOAD, headers=admin)
        assert created.status_code == 201
        monitor_id = created.json()["id"]
        assert (
            client.post(f"/api/monitors/{monitor_id}/check", headers=admin).status_code
            == 201
        )
        assert client.post("/api/check-all", headers=admin).status_code == 200
        assert (
            client.delete(f"/api/monitors/{monitor_id}", headers=admin).status_code
            == 204
        )

        # Health probes and the page shell are not gated.
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/static/index.html").status_code == 200


def test_viewer_token_is_read_only(reload_app_with_env, tmp_path, monkeypatch):
    """The viewer token reads but never writes: mutations answer 403
    (authenticated, insufficient privilege) while the admin token still
    does everything."""
    reload_app_with_env(
        {
            "PROJECTFIVE_ADMIN_TOKEN": TEST_ADMIN_TOKEN,
            "PROJECTFIVE_VIEWER_TOKEN": TEST_VIEWER_TOKEN,
        }
    )
    use_quiet_scheduler(monkeypatch, tmp_path / "auth-viewer.db")

    admin = bearer(TEST_ADMIN_TOKEN)
    viewer = bearer(TEST_VIEWER_TOKEN)
    with TestClient(app_module.app) as client:
        # The viewer token does not make the API anonymous: without any
        # token, reads are still 401.
        assert client.get("/api/monitors").status_code == 401

        created = client.post("/api/monitors", json=MONITOR_PAYLOAD, headers=admin)
        assert created.status_code == 201
        monitor_id = created.json()["id"]
        app_module.record_check(monitor_id, 100, True, 200, 5.0, None)

        # Reads: monitors, checks, incidents.
        assert client.get("/api/monitors", headers=viewer).status_code == 200
        assert (
            client.get(f"/api/monitors/{monitor_id}/checks", headers=viewer).status_code
            == 200
        )
        assert (
            client.get(f"/api/monitors/{monitor_id}/incidents", headers=viewer).status_code
            == 200
        )

        # Mutations: refused with 403 (the dependency answers before any
        # handler runs), and nothing changed.
        assert (
            client.post("/api/monitors", json=MONITOR_PAYLOAD, headers=viewer).status_code
            == 403
        )
        assert (
            client.delete(f"/api/monitors/{monitor_id}", headers=viewer).status_code
            == 403
        )
        assert (
            client.post(f"/api/monitors/{monitor_id}/check", headers=viewer).status_code
            == 403
        )
        assert client.post("/api/check-all", headers=viewer).status_code == 403
        assert client.get("/api/monitors", headers=admin).json()[0]["id"] == monitor_id

        # The admin token still works for everything.
        assert client.get("/api/monitors", headers=admin).status_code == 200
        assert (
            client.delete(f"/api/monitors/{monitor_id}", headers=admin).status_code
            == 204
        )


def test_viewer_token_without_admin_fails_fast(reload_app_with_env):
    """A viewer token alone is a misconfiguration -- it would leave every
    write open -- so the app refuses to import with one."""
    with pytest.raises(
        ValueError,
        match="PROJECTFIVE_VIEWER_TOKEN requires PROJECTFIVE_ADMIN_TOKEN",
    ):
        reload_app_with_env({"PROJECTFIVE_VIEWER_TOKEN": TEST_VIEWER_TOKEN})


# --- Rate limiting (roadmap 2b) ------------------------------------------------


def test_mutating_requests_are_rate_limited(reload_app_with_env, tmp_path, monkeypatch):
    """With a low limit the first N mutations succeed and the N+1th gets a
    429 with a Retry-After header and a JSON error body. The budget is
    shared across all four mutating endpoints -- they protect the same
    monitored sites, so hammering via any of them counts."""
    reload_app_with_env(
        {
            "PROJECTFIVE_RATE_LIMIT_REQUESTS": 3,
            "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS": 60,
        }
    )
    use_quiet_scheduler(monkeypatch, tmp_path / "rl-budget.db")
    stub_check_once(monkeypatch)

    with TestClient(app_module.app) as client:
        for _ in range(3):
            assert client.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 201
        # The budget spans endpoints: one more mutation of any kind is 429.
        limited = client.post("/api/check-all")
        assert limited.status_code == 429
        assert limited.json()["detail"]
        retry_after = int(limited.headers["Retry-After"])
        assert 1 <= retry_after <= 60


def test_rate_limit_leaves_reads_and_health_unlimited(
    reload_app_with_env, tmp_path, monkeypatch
):
    """Exhausting the mutation budget must not touch GETs, /health, or the
    static UI: the limiter exists to protect the monitored sites from
    mutations, not to gate the status page."""
    reload_app_with_env(
        {
            "PROJECTFIVE_RATE_LIMIT_REQUESTS": 1,
            "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS": 60,
        }
    )
    use_quiet_scheduler(monkeypatch, tmp_path / "rl-reads.db")

    with TestClient(app_module.app) as client:
        created = client.post("/api/monitors", json=MONITOR_PAYLOAD)
        assert created.status_code == 201
        monitor_id = created.json()["id"]
        assert client.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 429

        assert client.get("/api/monitors").status_code == 200
        assert client.get(f"/api/monitors/{monitor_id}/checks").status_code == 200
        assert client.get(f"/api/monitors/{monitor_id}/incidents").status_code == 200
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200
        assert client.get("/static/index.html").status_code == 200


def test_rate_limit_window_expires(reload_app_with_env, tmp_path, monkeypatch):
    """A blocked request is allowed again once the window has passed: the
    limiter prunes timestamps older than the window on every check. One
    short sleep (just over the 1 s window) keeps this deterministic."""
    reload_app_with_env(
        {
            "PROJECTFIVE_RATE_LIMIT_REQUESTS": 1,
            "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS": 1,
        }
    )
    use_quiet_scheduler(monkeypatch, tmp_path / "rl-expiry.db")

    with TestClient(app_module.app) as client:
        assert client.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 201
        assert client.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 429
        time.sleep(1.05)
        assert client.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 201


def test_rate_limiter_pruning_and_retry_after():
    """Unit test of the window logic with an injected clock (no sleeping):
    per-key buckets, pruning of stale timestamps, refusals that do not
    extend the window, Retry-After = seconds until the oldest request in
    the window expires (never below 1), and clear() resetting everything."""
    limiter = app_module.RateLimiter()

    # Two hits within the window are accepted for key "a"...
    assert limiter.hit("a", 2, 10, now=0.0) == (True, 0)
    assert limiter.hit("a", 2, 10, now=1.0) == (True, 0)
    # ...the third is refused, Retry-After until t=0.0 expires (10 - 2).
    assert limiter.hit("a", 2, 10, now=2.0) == (False, 8)
    # A refusal must not extend the block: at t=9.5 both original hits are
    # still in the window, and Retry-After clamps to at least 1 second.
    assert limiter.hit("a", 2, 10, now=9.5) == (False, 1)
    # At t=10.5 the t=0.0 hit has been pruned (only t=1.0 remains), so the
    # request is accepted again.
    assert limiter.hit("a", 2, 10, now=10.5) == (True, 0)

    # Keys are independent: "b" has its own budget.
    assert limiter.hit("b", 2, 10, now=10.6) == (True, 0)
    assert limiter.hit("b", 2, 10, now=10.7) == (True, 0)
    assert limiter.hit("b", 2, 10, now=10.8) == (False, 10)  # expires at 20.6

    # clear() resets every bucket.
    limiter.clear()
    assert limiter.hit("a", 2, 10, now=10.9) == (True, 0)


def test_rate_limit_is_per_client_ip(reload_app_with_env, tmp_path, monkeypatch):
    """Each client IP gets its own budget: TestClient's `client` argument
    sets the peer address the ASGI scope reports, so two distinct clients
    can be exercised against the same app."""
    reload_app_with_env(
        {
            "PROJECTFIVE_RATE_LIMIT_REQUESTS": 2,
            "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS": 60,
        }
    )
    use_quiet_scheduler(monkeypatch, tmp_path / "rl-per-ip.db")
    stub_check_once(monkeypatch)

    client_a = TestClient(app_module.app, client=("10.0.0.1", 5555))
    client_b = TestClient(app_module.app, client=("10.0.0.2", 5556))
    with client_a, client_b:
        # Client A exhausts its budget...
        assert client_a.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 201
        assert client_a.post("/api/check-all").status_code == 200
        assert client_a.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 429
        # ...without touching client B's.
        assert client_b.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 201
        assert client_b.post("/api/check-all").status_code == 200
        assert client_b.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 429


def test_admin_token_is_not_exempt_and_auth_runs_first(
    reload_app_with_env, tmp_path, monkeypatch
):
    """The limiter protects the monitored sites, not the callers: a valid
    admin token is rate-limited like anyone else. And because the auth
    dependency (router-level) runs before the rate-limit dependency
    (endpoint-level), refused unauthenticated requests spend nobody's
    budget."""
    reload_app_with_env(
        {
            "PROJECTFIVE_ADMIN_TOKEN": TEST_ADMIN_TOKEN,
            "PROJECTFIVE_RATE_LIMIT_REQUESTS": 2,
            "PROJECTFIVE_RATE_LIMIT_WINDOW_SECONDS": 60,
        }
    )
    use_quiet_scheduler(monkeypatch, tmp_path / "rl-admin.db")
    admin = bearer(TEST_ADMIN_TOKEN)

    with TestClient(app_module.app) as client:
        # Unauthenticated mutations are refused by auth (401) without
        # spending any budget...
        for _ in range(5):
            assert client.post("/api/monitors", json=MONITOR_PAYLOAD).status_code == 401
        # ...so the two authenticated mutations still go through...
        for _ in range(2):
            created = client.post("/api/monitors", json=MONITOR_PAYLOAD, headers=admin)
            assert created.status_code == 201
        # ...and the third is 429 even with a valid admin token.
        limited = client.post("/api/monitors", json=MONITOR_PAYLOAD, headers=admin)
        assert limited.status_code == 429
        assert 1 <= int(limited.headers["Retry-After"]) <= 60


# --- SSRF guard (roadmap 2c) --------------------------------------------------

PRIVATE_URLS = [
    "http://127.0.0.1/",
    "http://localhost/",
    "http://10.0.0.1/",
    "http://192.168.1.1/",
    "http://172.16.0.1/",
    "http://169.254.169.254/",
    "http://[::1]/",
    "http://0.0.0.0/",
]


def test_is_public_address_classification():
    """Direct test of the IP classifier: public addresses pass; every
    non-public category is rejected -- including the multicast quirk
    (Python reports 224.0.0.1 as is_global) and CGNAT (100.64.0.0/10 is
    not globally routable)."""
    classify = app_module._is_public_address
    assert classify("8.8.8.8")
    assert classify("93.184.216.34")
    assert classify("2001:4860:4860::8888")
    for address in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "100.64.0.1",
        "::1",
        "::",
        "fe80::1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "not-an-ip",
    ):
        assert not classify(address), address


@pytest.mark.parametrize("url", PRIVATE_URLS)
def test_create_rejects_private_urls(url, reload_app_with_env, tmp_path, monkeypatch):
    """The guard rejects loopback, private, link-local/metadata, multicast,
    reserved, and unspecified targets at creation -- with 422, like every
    other bad URL. (The non-http scheme case keeps its original 422 from
    test_api_crud_and_incidents.)"""
    reload_app_with_env({})
    use_quiet_scheduler(monkeypatch, tmp_path / "ssrf-create.db")

    with TestClient(app_module.app) as client:
        response = client.post(
            "/api/monitors",
            json={"name": "sneaky", "url": url, "interval_seconds": 60},
        )
        assert response.status_code == 422
        assert "public" in response.json()["detail"]
        # Nothing was stored.
        assert client.get("/api/monitors").json() == []


@pytest.mark.parametrize("url", ["https://example.com", "http://93.184.216.34/"])
def test_create_accepts_public_urls(url, reload_app_with_env, tmp_path, monkeypatch):
    """Public hostnames (resolved through the mocked DNS) and literal
    public IPs are accepted at creation."""
    reload_app_with_env({})
    use_quiet_scheduler(monkeypatch, tmp_path / "ssrf-public.db")

    with TestClient(app_module.app) as client:
        response = client.post(
            "/api/monitors",
            json={"name": "public", "url": url, "interval_seconds": 60},
        )
        assert response.status_code == 201
        assert response.json()["url"] == url


def test_create_rejects_unresolvable_hostname(
    reload_app_with_env, tmp_path, monkeypatch
):
    """Fail closed: a hostname DNS cannot resolve is rejected too, since
    the guard cannot prove it public."""
    reload_app_with_env({})
    use_quiet_scheduler(monkeypatch, tmp_path / "ssrf-nxdomain.db")

    def no_dns(*args, **kwargs):
        raise socket.gaierror("nodename nor servname provided, or not known")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    with TestClient(app_module.app) as client:
        response = client.post(
            "/api/monitors",
            json={"name": "ghost", "url": "https://nx.example/", "interval_seconds": 60},
        )
        assert response.status_code == 422
        assert "could not be resolved" in response.json()["detail"]


def test_create_rejects_empty_dns_resolution(
    reload_app_with_env, tmp_path, monkeypatch, mock_dns
):
    """Fail closed: a hostname that resolves to no addresses at all is
    rejected too -- an empty resolution must not vacuously pass the
    guard's address loop."""
    reload_app_with_env({})
    use_quiet_scheduler(monkeypatch, tmp_path / "ssrf-empty-dns.db")
    mock_dns["empty.example"] = []

    with TestClient(app_module.app) as client:
        response = client.post(
            "/api/monitors",
            json={
                "name": "ghost",
                "url": "https://empty.example/",
                "interval_seconds": 60,
            },
        )
        assert response.status_code == 422
        assert "no addresses" in response.json()["detail"]


def test_check_once_blocks_redirect_to_private_address(db, mock_dns):
    """A public URL that 302s to a loopback address must fail the check
    without the private target ever being fetched."""
    monitor_id = create_monitor(db)
    requested: list[str] = []

    def handler(request):
        requested.append(str(request.url))
        if request.url.host == "example.com":
            return httpx.Response(
                302, headers={"location": "http://127.0.0.1/admin"}, request=request
            )
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(handler)

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "https://example.com/"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is False
    assert result["status_code"] is None
    assert "SSRF guard" in result["error"]
    # Only the public URL was fetched; the private hop never was.
    assert requested == ["https://example.com/"]


def test_check_once_blocks_redirect_to_private_hostname(db, mock_dns):
    """Same, for a redirect whose hostname resolves privately (the
    mock DNS maps internal.corp to an RFC1918 address)."""
    monitor_id = create_monitor(db)
    mock_dns["internal.corp"] = ["10.0.0.5"]
    requested: list[str] = []

    def handler(request):
        requested.append(str(request.url))
        if request.url.host == "example.com":
            return httpx.Response(
                302, headers={"location": "http://internal.corp/"}, request=request
            )
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(handler)

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "https://example.com/"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is False
    assert "SSRF guard" in result["error"]
    assert requested == ["https://example.com/"]


def test_check_once_follows_public_redirects(db, mock_dns):
    """Normal public redirects still work: each hop is validated and
    followed, and the final response is recorded."""
    monitor_id = create_monitor(db)
    requested: list[str] = []

    def handler(request):
        requested.append(str(request.url))
        if request.url.path == "/":
            return httpx.Response(302, headers={"location": "/final"}, request=request)
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(handler)

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "https://example.com/"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is True
    assert result["status_code"] == 200
    assert requested == ["https://example.com/", "https://example.com/final"]


def test_check_once_caps_redirect_hops(db, mock_dns):
    """A redirect chain that never ends must fail with a too-many-
    redirects error after exactly MAX_REDIRECT_HOPS + 1 requests (the
    initial request plus 10 hops) -- the target of the final redirect is
    computed but never fetched."""
    monitor_id = create_monitor(db)
    requested: list[str] = []

    def handler(request):
        requested.append(str(request.url))
        # Every response redirects to the next hop: the chain never ends.
        return httpx.Response(
            302, headers={"location": f"/hop/{len(requested)}"}, request=request
        )

    transport = httpx.MockTransport(handler)

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "https://example.com/"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is False
    assert "too many redirects" in result["error"]
    assert len(requested) == app_module.MAX_REDIRECT_HOPS + 1
    assert requested[-1] == "https://example.com/hop/10"
    # The 11th redirect target was never fetched.
    assert "https://example.com/hop/11" not in requested


def test_check_once_allows_exactly_max_redirect_hops(db, mock_dns):
    """Boundary: a chain of exactly MAX_REDIRECT_HOPS redirects ending in
    a 200 succeeds -- initial request plus 10 hops, final status recorded
    as success."""
    monitor_id = create_monitor(db)
    requested: list[str] = []

    def handler(request):
        requested.append(str(request.url))
        if len(requested) <= app_module.MAX_REDIRECT_HOPS:
            # Requests 1..10 redirect to the next hop; the 11th request
            # (the final hop target) gets the 200.
            return httpx.Response(
                302, headers={"location": f"/hop/{len(requested)}"}, request=request
            )
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(handler)

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "https://example.com/"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is True
    assert result["status_code"] == 200
    assert len(requested) == app_module.MAX_REDIRECT_HOPS + 1
    assert requested[-1] == "https://example.com/hop/10"


def test_check_once_validates_target_before_request(db, mock_dns):
    """Check-time validation (not just creation-time): a monitor whose
    host resolves privately -- DNS changed after creation, the rebinding
    case -- fails before any request is issued."""
    monitor_id = create_monitor(db)
    mock_dns["sneaky.example"] = ["192.168.1.1"]
    requested: list[str] = []

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(handler)

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "http://sneaky.example/"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is False
    assert "SSRF guard" in result["error"]
    assert requested == []


def test_private_urls_allowed_with_opt_out(reload_app_with_env, tmp_path, monkeypatch):
    """PROJECTFIVE_ALLOW_PRIVATE_URLS disables the guard entirely: a
    private URL is accepted at creation."""
    reload_app_with_env({"PROJECTFIVE_ALLOW_PRIVATE_URLS": "true"})
    assert app_module.ALLOW_PRIVATE_URLS is True
    use_quiet_scheduler(monkeypatch, tmp_path / "ssrf-optout.db")

    with TestClient(app_module.app) as client:
        response = client.post(
            "/api/monitors",
            json={"name": "lan", "url": "http://192.168.1.10:8080/", "interval_seconds": 60},
        )
        assert response.status_code == 201


def test_opt_out_lets_private_checks_run(reload_app_with_env, tmp_path, monkeypatch):
    """With the opt-out set, check_once skips validation too: a monitor
    pointed at a private address is fetched like before the guard."""
    reload_app_with_env({"PROJECTFIVE_ALLOW_PRIVATE_URLS": "1"})
    db_path = tmp_path / "ssrf-optout-check.db"
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    app_module.init_db()
    conn = sqlite3.connect(db_path)
    cur = conn.execute(
        "INSERT INTO monitors (name, url, interval_seconds, created_at)"
        " VALUES (?, ?, ?, ?)",
        ("lan", "http://127.0.0.1/", 60, 0.0),
    )
    conn.commit()
    monitor_id = cur.lastrowid
    conn.close()

    fetched: list[str] = []

    def handler(request):
        fetched.append(str(request.url))
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(handler)

    async def run_check():
        async with httpx.AsyncClient(transport=transport) as client:
            return await app_module.check_once(
                client, {"id": monitor_id, "url": "http://127.0.0.1/"}
            )

    result = asyncio.run(run_check())
    assert result["ok"] is True
    assert fetched == ["http://127.0.0.1/"]


# --- CORS tightening (roadmap 2d) ------------------------------------------------


def test_cors_origins_are_normalized(reload_app_with_env):
    """Entries are canonicalized to the exact form a browser sends in an
    Origin header: scheme and host lowercased, one trailing "/" removed,
    default ports stripped, surrounding whitespace stripped -- so an
    accepted entry can never silently fail to match."""
    reload_app_with_env(
        {
            "PROJECTFIVE_CORS_ORIGINS":
            " https://Example.com/ , http://LOCALHOST:8000 , null ,"
            " https://Status.example.com:443 , http://localhost:80/ ,"
            " https://example.com:8443 , http://[::1]:80 "
        }
    )
    assert app_module.CORS_ORIGINS == [
        "https://example.com",        # scheme/host lowercased, "/" removed
        "http://localhost:8000",      # host lowercased, port kept
        "null",                       # the file:// origin, verbatim
        "https://status.example.com", # default https port stripped
        "http://localhost",           # default http port stripped
        "https://example.com:8443",   # non-default port preserved
        "http://[::1]",               # IPv6 literal, default port stripped
    ]


def test_cors_default_allows_only_file_origin(reload_app_with_env, tmp_path, monkeypatch):
    """Default allowlist: the literal "null" origin (the page opened from
    file://) and no http origin. Same-origin use needs no CORS headers,
    and any other website gets no Access-Control-Allow-Origin echo."""
    reload_app_with_env({})
    use_quiet_scheduler(monkeypatch, tmp_path / "cors-default.db")

    with TestClient(app_module.app) as client:
        # A cross-origin page (e.g. https://evil.example) is refused: the
        # request itself still succeeds (CORS is browser-enforced), but no
        # allow header is sent, so the browser blocks the response.
        evil = client.get("/api/monitors", headers={"Origin": "https://evil.example"})
        assert evil.status_code == 200
        assert "access-control-allow-origin" not in evil.headers
        assert "access-control-allow-credentials" not in evil.headers

        # The file:// origin is allowed and echoed.
        local = client.get("/api/monitors", headers={"Origin": "null"})
        assert local.status_code == 200
        assert local.headers["access-control-allow-origin"] == "null"

        # The file:// page's real write flow preflights (JSON POST with a
        # content-type) and is allowed by the default.
        preflight = client.options(
            "/api/monitors",
            headers={
                "Origin": "null",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == "null"


def test_cors_env_allowlist(reload_app_with_env, tmp_path, monkeypatch):
    """PROJECTFIVE_CORS_ORIGINS replaces the default entirely: listed
    origins get the echo, everything else -- including the default
    "null" -- gets none."""
    reload_app_with_env(
        {"PROJECTFIVE_CORS_ORIGINS": "https://example.com,http://localhost:8000"}
    )
    use_quiet_scheduler(monkeypatch, tmp_path / "cors-env.db")

    with TestClient(app_module.app) as client:
        for origin in ("https://example.com", "http://localhost:8000"):
            allowed = client.get("/api/monitors", headers={"Origin": origin})
            assert allowed.status_code == 200
            assert allowed.headers["access-control-allow-origin"] == origin
        for refused in ("https://evil.example", "null"):
            denied = client.get("/api/monitors", headers={"Origin": refused})
            assert denied.status_code == 200
            assert "access-control-allow-origin" not in denied.headers


def test_cors_preflight_for_allowed_origin(reload_app_with_env, tmp_path, monkeypatch):
    """A preflight from an allowlisted origin succeeds and echoes the
    origin, the method set the API uses, and the request headers the
    client sends (Authorization for auth, Content-Type for JSON bodies)."""
    reload_app_with_env({"PROJECTFIVE_CORS_ORIGINS": "https://example.com"})
    use_quiet_scheduler(monkeypatch, tmp_path / "cors-preflight.db")

    with TestClient(app_module.app) as client:
        response = client.options(
            "/api/monitors",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "https://example.com"
        allowed_methods = {
            method.strip()
            for method in response.headers["access-control-allow-methods"].split(",")
        }
        assert {"GET", "POST", "DELETE", "HEAD", "OPTIONS"} <= allowed_methods
        allowed_headers = response.headers["access-control-allow-headers"].lower()
        assert "authorization" in allowed_headers
        assert "content-type" in allowed_headers


def test_cors_preflight_refuses_unlisted(reload_app_with_env, tmp_path, monkeypatch):
    """Preflights are refused with 400 (and no origin echo) when the origin
    is not allowlisted, the method is one the API never uses, or the client
    asks for a header outside the allowlist."""
    reload_app_with_env({"PROJECTFIVE_CORS_ORIGINS": "https://example.com"})
    use_quiet_scheduler(monkeypatch, tmp_path / "cors-preflight-deny.db")

    def preflight(client, origin, method, request_headers=None):
        headers = {
            "Origin": origin,
            "Access-Control-Request-Method": method,
        }
        if request_headers is not None:
            headers["Access-Control-Request-Headers"] = request_headers
        return client.options("/api/monitors", headers=headers)

    with TestClient(app_module.app) as client:
        # Unlisted origin.
        response = preflight(client, "https://evil.example", "POST")
        assert response.status_code == 400
        assert "access-control-allow-origin" not in response.headers
        # Listed origin, but a method the API never uses (no PUT/PATCH).
        assert preflight(client, "https://example.com", "PUT").status_code == 400
        # Listed origin and method, but a header outside the allowlist.
        assert (
            preflight(
                client, "https://example.com", "POST", request_headers="x-custom"
            ).status_code
            == 400
        )


def test_cors_requests_without_origin_are_unaffected(
    reload_app_with_env, tmp_path, monkeypatch
):
    """Requests without an Origin header -- curl, health probes, and the
    normal same-origin page (the app serving itself, including behind a
    path-prefix proxy like code-server) never see CORS headers: CORS only
    matters cross-origin."""
    reload_app_with_env({})
    use_quiet_scheduler(monkeypatch, tmp_path / "cors-no-origin.db")

    with TestClient(app_module.app) as client:
        response = client.get("/api/monitors")
        assert response.status_code == 200
        # No allow header (the middleware's Vary: Origin hint is sent for
        # every response, allowed or not, and changes nothing for
        # same-origin or non-browser callers).
        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200

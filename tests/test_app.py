import asyncio
import sqlite3
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module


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

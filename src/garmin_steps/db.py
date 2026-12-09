"""SQLite storage. Timestamps are stored as UTC ISO-8601 strings; dates as YYYY-MM-DD."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily (
    date          TEXT PRIMARY KEY,
    steps         INTEGER,
    step_goal     INTEGER,
    moderate_min  INTEGER,
    vigorous_min  INTEGER,
    fetched_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activities (
    activity_id   INTEGER PRIMARY KEY,
    date          TEXT NOT NULL,
    type          TEXT,
    name          TEXT,
    start_local   TEXT,
    duration_s    REAL,
    distance_m    REAL,
    calories      REAL,
    fetched_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS activities_date ON activities(date);
CREATE TABLE IF NOT EXISTS sync_log (
    run_at        TEXT NOT NULL,
    ok            INTEGER NOT NULL,
    message       TEXT
);
"""


def connect(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the database for writing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.executescript(SCHEMA)
    return conn


def connect_readonly(path: Path) -> sqlite3.Connection:
    """Open an existing database read-only; never creates a file."""
    if not path.exists():
        raise FileNotFoundError(path)
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def upsert_daily(conn: sqlite3.Connection, rows: list[dict], fetched_at: datetime) -> None:
    conn.executemany(
        """
        INSERT INTO daily (date, steps, step_goal, moderate_min, vigorous_min, fetched_at)
        VALUES (:date, :steps, :step_goal, :moderate_min, :vigorous_min, :fetched_at)
        ON CONFLICT(date) DO UPDATE SET
            steps = excluded.steps,
            step_goal = excluded.step_goal,
            moderate_min = excluded.moderate_min,
            vigorous_min = excluded.vigorous_min,
            fetched_at = excluded.fetched_at
        """,
        [{**r, "fetched_at": utc_iso(fetched_at)} for r in rows],
    )


def replace_activities(
    conn: sqlite3.Connection, start: date, end: date, rows: list[dict], fetched_at: datetime
) -> int:
    """Upsert activities and drop ones in [start, end] that Garmin no longer returns.

    Returns the number of rows deleted (activities removed/merged on Garmin's side).
    """
    conn.executemany(
        """
        INSERT INTO activities
            (activity_id, date, type, name, start_local, duration_s, distance_m, calories, fetched_at)
        VALUES
            (:activity_id, :date, :type, :name, :start_local, :duration_s, :distance_m, :calories, :fetched_at)
        ON CONFLICT(activity_id) DO UPDATE SET
            date = excluded.date,
            type = excluded.type,
            name = excluded.name,
            start_local = excluded.start_local,
            duration_s = excluded.duration_s,
            distance_m = excluded.distance_m,
            calories = excluded.calories,
            fetched_at = excluded.fetched_at
        """,
        [{**r, "fetched_at": utc_iso(fetched_at)} for r in rows],
    )
    ids = [r["activity_id"] for r in rows]
    placeholders = ",".join("?" * len(ids))
    cur = conn.execute(
        f"DELETE FROM activities WHERE date BETWEEN ? AND ?"
        + (f" AND activity_id NOT IN ({placeholders})" if ids else ""),
        [start.isoformat(), end.isoformat(), *ids],
    )
    return cur.rowcount


def log_sync(conn: sqlite3.Connection, run_at: datetime, ok: bool, message: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO sync_log (run_at, ok, message) VALUES (?, ?, ?)",
            (utc_iso(run_at), int(ok), message),
        )

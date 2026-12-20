"""SQLite storage. Timestamps are stored as UTC ISO-8601 strings; dates as YYYY-MM-DD."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

# Each migration runs once, in order, inside a transaction; its number is
# recorded in schema_migrations. Never edit a released migration: append a new one.
MIGRATIONS: list[tuple[int, list[str]]] = [
    # 1: the original 0.1.0 schema. IF NOT EXISTS makes it a no-op on DBs created
    # before schema_migrations existed, which are then simply marked as version 1.
    (1, [
        """CREATE TABLE IF NOT EXISTS daily (
            date          TEXT PRIMARY KEY,
            steps         INTEGER,
            step_goal     INTEGER,
            moderate_min  INTEGER,
            vigorous_min  INTEGER,
            fetched_at    TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS activities (
            activity_id   INTEGER PRIMARY KEY,
            date          TEXT NOT NULL,
            type          TEXT,
            name          TEXT,
            start_local   TEXT,
            duration_s    REAL,
            distance_m    REAL,
            calories      REAL,
            fetched_at    TEXT NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS activities_date ON activities(date)",
        """CREATE TABLE IF NOT EXISTS sync_log (
            run_at        TEXT NOT NULL,
            ok            INTEGER NOT NULL,
            message       TEXT
        )""",
    ]),
    # 2: sleep, weight, resting HR (0.2.0).
    (2, [
        "ALTER TABLE daily ADD COLUMN resting_hr INTEGER",
        """CREATE TABLE sleep (
            date               TEXT PRIMARY KEY,  -- Garmin calendarDate: the morning you woke up
            sleep_start_local  TEXT,
            sleep_end_local    TEXT,
            total_s            INTEGER,
            deep_s             INTEGER,
            light_s            INTEGER,
            rem_s              INTEGER,
            awake_s            INTEGER,
            sleep_score        INTEGER,
            avg_overnight_hrv  REAL,
            hrv_status         TEXT,
            fetched_at         TEXT NOT NULL
        )""",
        """CREATE TABLE weight (
            sample_pk          INTEGER PRIMARY KEY,
            date               TEXT NOT NULL,
            measured_at_local  TEXT,
            weight_g           REAL,
            body_fat_pct       REAL,
            source             TEXT,
            fetched_at         TEXT NOT NULL
        )""",
        "CREATE INDEX weight_date ON weight(date)",
    ]),
]
SCHEMA_VERSION = MIGRATIONS[-1][0]


def schema_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    conn.commit()
    return conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> list[int]:
    """Apply pending migrations; returns the versions applied."""
    applied = []
    current = schema_version(conn)
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        try:
            # Take the write lock first, then re-check: another process (cron sync vs
            # report) may have applied this migration while we waited.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,)).fetchone():
                conn.rollback()
                continue
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, utc_iso(datetime.now(timezone.utc))),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        applied.append(version)
    return applied


def connect(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the database and bring its schema up to date."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    migrate(conn)
    return conn


def connect_existing(path: Path) -> sqlite3.Connection:
    """Open an existing database (migrating it if needed); never creates a file."""
    if not path.exists():
        raise FileNotFoundError(path)
    return connect(path)


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def upsert_daily(conn: sqlite3.Connection, rows: list[dict], fetched_at: datetime) -> None:
    conn.executemany(
        """
        INSERT INTO daily (date, steps, step_goal, moderate_min, vigorous_min, resting_hr, fetched_at)
        VALUES (:date, :steps, :step_goal, :moderate_min, :vigorous_min, :resting_hr, :fetched_at)
        ON CONFLICT(date) DO UPDATE SET
            steps = excluded.steps,
            step_goal = excluded.step_goal,
            moderate_min = excluded.moderate_min,
            vigorous_min = excluded.vigorous_min,
            resting_hr = excluded.resting_hr,
            fetched_at = excluded.fetched_at
        """,
        [{"resting_hr": None, **r, "fetched_at": utc_iso(fetched_at)} for r in rows],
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


def upsert_sleep(conn: sqlite3.Connection, rows: list[dict], fetched_at: datetime) -> None:
    conn.executemany(
        """
        INSERT INTO sleep
            (date, sleep_start_local, sleep_end_local, total_s, deep_s, light_s, rem_s, awake_s,
             sleep_score, avg_overnight_hrv, hrv_status, fetched_at)
        VALUES
            (:date, :sleep_start_local, :sleep_end_local, :total_s, :deep_s, :light_s, :rem_s,
             :awake_s, :sleep_score, :avg_overnight_hrv, :hrv_status, :fetched_at)
        ON CONFLICT(date) DO UPDATE SET
            sleep_start_local = excluded.sleep_start_local,
            sleep_end_local = excluded.sleep_end_local,
            total_s = excluded.total_s,
            deep_s = excluded.deep_s,
            light_s = excluded.light_s,
            rem_s = excluded.rem_s,
            awake_s = excluded.awake_s,
            sleep_score = excluded.sleep_score,
            avg_overnight_hrv = excluded.avg_overnight_hrv,
            hrv_status = excluded.hrv_status,
            fetched_at = excluded.fetched_at
        """,
        [{**r, "fetched_at": utc_iso(fetched_at)} for r in rows],
    )


def replace_weight(
    conn: sqlite3.Connection, start: date, end: date, rows: list[dict], fetched_at: datetime
) -> int:
    """Upsert weigh-ins and drop ones in [start, end] that Garmin no longer returns."""
    conn.executemany(
        """
        INSERT INTO weight (sample_pk, date, measured_at_local, weight_g, body_fat_pct, source, fetched_at)
        VALUES (:sample_pk, :date, :measured_at_local, :weight_g, :body_fat_pct, :source, :fetched_at)
        ON CONFLICT(sample_pk) DO UPDATE SET
            date = excluded.date,
            measured_at_local = excluded.measured_at_local,
            weight_g = excluded.weight_g,
            body_fat_pct = excluded.body_fat_pct,
            source = excluded.source,
            fetched_at = excluded.fetched_at
        """,
        [{**r, "fetched_at": utc_iso(fetched_at)} for r in rows],
    )
    ids = [r["sample_pk"] for r in rows]
    placeholders = ",".join("?" * len(ids))
    cur = conn.execute(
        "DELETE FROM weight WHERE date BETWEEN ? AND ?"
        + (f" AND sample_pk NOT IN ({placeholders})" if ids else ""),
        [start.isoformat(), end.isoformat(), *ids],
    )
    return cur.rowcount


def log_sync(conn: sqlite3.Connection, run_at: datetime, ok: bool, message: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO sync_log (run_at, ok, message) VALUES (?, ?, ?)",
            (utc_iso(run_at), int(ok), message),
        )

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
    # 3: last successful sync per source (0.2.1), seeded from sync_log. Only runs that
    # actually fetched sleep/weight mention "nights of sleep"/"weigh-ins".
    (3, [
        """CREATE TABLE source_sync (
            source        TEXT PRIMARY KEY,  -- one of SOURCES
            last_success  TEXT NOT NULL
        )""",
        """INSERT INTO source_sync
            SELECT 'steps', t FROM (SELECT MAX(run_at) AS t FROM sync_log WHERE ok = 1)
            WHERE t IS NOT NULL""",
        """INSERT INTO source_sync
            SELECT 'sleep', t FROM (SELECT MAX(run_at) AS t FROM sync_log
            WHERE ok = 1 AND message LIKE '% nights of sleep%')
            WHERE t IS NOT NULL""",
        """INSERT INTO source_sync
            SELECT 'weight', t FROM (SELECT MAX(run_at) AS t FROM sync_log
            WHERE ok = 1 AND message LIKE '% weigh-ins%')
            WHERE t IS NOT NULL""",
    ]),
    # 4: step-goal nudges (0.3.0).
    (4, [
        "ALTER TABLE daily ADD COLUMN data_through TEXT",  # UTC: end of the watch data Garmin has
        "ALTER TABLE activities ADD COLUMN avg_cadence REAL",  # steps/min
        """CREATE TABLE nudge_log (
            sent_at       TEXT NOT NULL,
            date          TEXT NOT NULL,  -- local day the message was about
            level         TEXT NOT NULL,  -- NUDGE, PUSH, OUT_OF_REACH, STALE (pre-0.3.2), RECAP, DONE, WEEK_COMPLETE
            message       TEXT NOT NULL
        )""",
        "CREATE INDEX nudge_log_date ON nudge_log(date)",
    ]),
    # 5: one row per real `nudge` run (0.3.2). nudge_log keeps the messages sent.
    (5, [
        """CREATE TABLE nudge_runs (
            run_at             TEXT NOT NULL,     -- UTC
            date               TEXT NOT NULL,     -- local day evaluated
            level              TEXT NOT NULL,     -- OK, NUDGE, PUSH, OUT_OF_REACH, RECAP, DONE, WEEK_COMPLETE
            today_steps        INTEGER,           -- NULL: no data for today
            needed             INTEGER NOT NULL,  -- today's floor share (goal share once the floor is secured)
            data_through       TEXT,              -- UTC freshness of the data used; NULL: none
            sent               INTEGER NOT NULL,  -- 1 if the message was printed
            suppressed_reason  TEXT               -- why a message wasn't sent; NULL otherwise
        )""",
        "CREATE INDEX nudge_runs_date ON nudge_runs(date)",
    ]),
]
SCHEMA_VERSION = MIGRATIONS[-1][0]

# Independently synced data sources; "steps" covers daily stats and activities.
SOURCES = ("steps", "sleep", "weight")


class SchemaOutdated(Exception):
    """The database predates this version; only `sync` may migrate it."""


def schema_version(conn: sqlite3.Connection) -> int:
    """The applied schema version (0 if migrations were never tracked). Never writes."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone():
        return 0
    return conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> list[int]:
    """Apply pending migrations; returns the versions applied."""
    applied = []
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    conn.commit()
    current = schema_version(conn)
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        try:
            # Take the write lock first, then re-check: another process (cron sync vs
            # a manual one) may have applied this migration while we waited.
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


def connect_existing(path: Path, writable: bool = False) -> sqlite3.Connection:
    """Open an existing, up-to-date database (read-only by default); never creates or migrates it."""
    if not path.exists():
        raise FileNotFoundError(path)
    # as_uri() percent-encodes characters like ? and # that would break the URI.
    mode = "rw" if writable else "ro"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=30)
    try:
        version = schema_version(conn)
        if version < SCHEMA_VERSION:
            raise SchemaOutdated(f"schema version {version} < {SCHEMA_VERSION}")
    except Exception:
        conn.close()
        raise
    return conn


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def upsert_daily(conn: sqlite3.Connection, rows: list[dict], fetched_at: datetime) -> None:
    conn.executemany(
        """
        INSERT INTO daily (date, steps, step_goal, moderate_min, vigorous_min, resting_hr,
                           data_through, fetched_at)
        VALUES (:date, :steps, :step_goal, :moderate_min, :vigorous_min, :resting_hr,
                :data_through, :fetched_at)
        ON CONFLICT(date) DO UPDATE SET
            steps = excluded.steps,
            step_goal = excluded.step_goal,
            moderate_min = excluded.moderate_min,
            vigorous_min = excluded.vigorous_min,
            resting_hr = excluded.resting_hr,
            data_through = excluded.data_through,
            fetched_at = excluded.fetched_at
        """,
        [{"resting_hr": None, "data_through": None, **r, "fetched_at": utc_iso(fetched_at)} for r in rows],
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
            (activity_id, date, type, name, start_local, duration_s, distance_m, calories,
             avg_cadence, fetched_at)
        VALUES
            (:activity_id, :date, :type, :name, :start_local, :duration_s, :distance_m, :calories,
             :avg_cadence, :fetched_at)
        ON CONFLICT(activity_id) DO UPDATE SET
            date = excluded.date,
            type = excluded.type,
            name = excluded.name,
            start_local = excluded.start_local,
            duration_s = excluded.duration_s,
            distance_m = excluded.distance_m,
            calories = excluded.calories,
            avg_cadence = excluded.avg_cadence,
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


def record_source_success(conn: sqlite3.Connection, source: str, run_at: datetime) -> None:
    """Note a successful fetch. Call inside the transaction that saves the source's rows."""
    conn.execute(
        "INSERT INTO source_sync (source, last_success) VALUES (?, ?) "
        "ON CONFLICT(source) DO UPDATE SET last_success = excluded.last_success",
        (source, utc_iso(run_at)),
    )


def source_last_success(conn: sqlite3.Connection) -> dict[str, datetime | None]:
    """Last successful sync of every source; None = never."""
    found = dict(conn.execute("SELECT source, last_success FROM source_sync"))
    return {s: datetime.fromisoformat(found[s]) if s in found else None for s in SOURCES}


def log_nudge(conn: sqlite3.Connection, sent_at: datetime, day: date, level: str, message: str) -> None:
    conn.execute(
        "INSERT INTO nudge_log (sent_at, date, level, message) VALUES (?, ?, ?, ?)",
        (utc_iso(sent_at), day.isoformat(), level, message),
    )


def log_nudge_run(conn: sqlite3.Connection, run_at: datetime, day: date, level: str,
                  today_steps: int | None, needed: int, data_through: datetime | None, sent: bool,
                  suppressed_reason: str | None) -> None:
    conn.execute(
        "INSERT INTO nudge_runs (run_at, date, level, today_steps, needed, data_through, sent, "
        "suppressed_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (utc_iso(run_at), day.isoformat(), level, today_steps, needed,
         data_through and utc_iso(data_through), int(sent), suppressed_reason),
    )


def log_sync(conn: sqlite3.Connection, run_at: datetime, ok: bool, message: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO sync_log (run_at, ok, message) VALUES (?, ?, ?)",
            (utc_iso(run_at), int(ok), message),
        )

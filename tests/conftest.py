from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from garmin_steps import db
from garmin_steps.config import Config

LA = ZoneInfo("America/Los_Angeles")

# Reference week: Mon 2026-12-07 .. Sun 2026-12-13 (previous week Mon 2026-11-30 .. Sun 12-06).
MON = date(2026, 12, 7)


def day(offset: int) -> date:
    """MON + offset days (negative = last week)."""
    return MON + timedelta(days=offset)


def la_morning(d: date, hour: int = 7) -> datetime:
    """A UTC instant that is `hour`:00 on day d in Los Angeles."""
    return datetime(d.year, d.month, d.day, hour, tzinfo=LA).astimezone(timezone.utc)


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(db_path=tmp_path / "test.db", tokens_dir=tmp_path / "tokens")


@pytest.fixture
def make_db(cfg):
    """Build a fixture DB.

    steps:      {date: steps} (or {date: (steps, moderate_min, vigorous_min)})
    activities: [(date, type, duration_s)]
    syncs:      [(run_at_utc, ok)]; ok=True counts as a success for every source
    """

    def _make(steps=None, activities=(), syncs=()):
        conn = db.connect(cfg.db_path)
        fetched = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = []
        for d, v in (steps or {}).items():
            s, mod, vig = v if isinstance(v, tuple) else (v, 0, 0)
            rows.append({"date": d.isoformat(), "steps": s, "step_goal": 7000,
                         "moderate_min": mod, "vigorous_min": vig})
        with conn:
            db.upsert_daily(conn, rows, fetched)
            for i, (d, type_key, dur) in enumerate(activities):
                conn.execute(
                    "INSERT INTO activities (activity_id, date, type, name, start_local, "
                    "duration_s, distance_m, calories, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (1000 + i, d.isoformat(), type_key, f"act {i}", f"{d} 07:00:00",
                     dur, 0, 0, fetched.isoformat()),
                )
        for run_at, ok in syncs:
            db.log_sync(conn, run_at, ok, "fixture")
            if ok:
                with conn:
                    for source in db.SOURCES:
                        db.record_source_success(conn, source, run_at)
        return conn

    return _make

"""Fetch the last N days from Garmin and upsert them into SQLite."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from . import db
from .config import Config
from .garmin import call_with_backoff

# Garmin's usersummary range endpoints cap a request at 28 days.
CHUNK_DAYS = 28


@dataclass
class SyncResult:
    start: date
    end: date
    days: int
    activities: int
    removed: int

    def message(self) -> str:
        msg = (
            f"synced {self.start}..{self.end}: {self.days} daily rows, "
            f"{self.activities} activities"
        )
        return msg + (f", removed {self.removed} deleted activities" if self.removed else "")


def _int_or_none(value: Any) -> int | None:
    return None if value is None else int(value)


def parse_daily(record: dict) -> dict | None:
    """Map one get_daily_summaries / get_user_summary record to a `daily` row."""
    day = record.get("calendarDate")
    if not day:
        return None
    return {
        "date": str(day)[:10],
        "steps": _int_or_none(record.get("totalSteps")),
        "step_goal": _int_or_none(record.get("dailyStepGoal")),
        "moderate_min": _int_or_none(record.get("moderateIntensityMinutes")),
        "vigorous_min": _int_or_none(record.get("vigorousIntensityMinutes")),
    }


def parse_activity(record: dict) -> dict | None:
    """Map one get_activities_by_date record to an `activities` row."""
    activity_id = record.get("activityId")
    start_local = record.get("startTimeLocal")
    if activity_id is None or not start_local:
        return None
    return {
        "activity_id": int(activity_id),
        "date": str(start_local)[:10],  # startTimeLocal is "YYYY-MM-DD HH:MM:SS" (activity-local)
        "type": (record.get("activityType") or {}).get("typeKey"),
        "name": record.get("activityName"),
        "start_local": str(start_local),
        "duration_s": record.get("duration"),
        "distance_m": record.get("distance"),
        "calories": record.get("calories"),
    }


def fetch_daily(client: Any, start: date, end: date, sleep: Callable[[float], None]) -> list[dict]:
    rows: dict[str, dict] = {}
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=CHUNK_DAYS - 1), end)
        resp = call_with_backoff(
            client.get_daily_summaries, chunk_start.isoformat(), chunk_end.isoformat(), sleep=sleep
        )
        records = resp.get("data", []) if isinstance(resp, dict) else (resp or [])
        for record in records:
            row = parse_daily(record) if isinstance(record, dict) else None
            if row and start.isoformat() <= row["date"] <= end.isoformat():
                rows[row["date"]] = row
        chunk_start = chunk_end + timedelta(days=1)
    return sorted(rows.values(), key=lambda r: r["date"])


def fetch_activities(client: Any, start: date, end: date, sleep: Callable[[float], None]) -> list[dict]:
    resp = call_with_backoff(
        client.get_activities_by_date, start.isoformat(), end.isoformat(), sleep=sleep
    )
    rows = {}
    for record in resp or []:
        row = parse_activity(record) if isinstance(record, dict) else None
        if row:
            rows[row["activity_id"]] = row
    return list(rows.values())


def run_sync(
    conn: sqlite3.Connection,
    client: Any,
    cfg: Config,
    days: int,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SyncResult:
    """Fetch both datasets first, then write them in a single transaction."""
    now = now or datetime.now(timezone.utc)
    end = now.astimezone(cfg.tz).date()
    start = end - timedelta(days=days - 1)

    daily_rows = fetch_daily(client, start, end, sleep)
    activity_rows = fetch_activities(client, start, end, sleep)

    with conn:
        db.upsert_daily(conn, daily_rows, now)
        removed = db.replace_activities(conn, start, end, activity_rows, now)
    return SyncResult(start, end, len(daily_rows), len(activity_rows), removed)

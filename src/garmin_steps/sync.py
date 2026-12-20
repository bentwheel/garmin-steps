"""Fetch the last N days from Garmin and upsert them into SQLite."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from . import db
from .config import Config
from .garmin import RateLimited, call_with_backoff

# Garmin's usersummary range endpoints cap a request at 28 days.
CHUNK_DAYS = 28

# Pause between the per-date sleep requests (sleep has no verified range endpoint).
SLEEP_PACING_S = 0.5


@dataclass
class SyncResult:
    start: date
    end: date
    days: int
    activities: int
    removed: int
    sleep_nights: int | None = None  # None = not fetched (failed or skipped)
    weigh_ins: int | None = None
    failures: list[str] = field(default_factory=list)

    @property
    def partial(self) -> bool:
        return bool(self.failures)

    def message(self) -> str:
        msg = (
            f"synced {self.start}..{self.end}: {self.days} daily rows, "
            f"{self.activities} activities"
        )
        msg += f", removed {self.removed} deleted activities" if self.removed else ""
        if self.weigh_ins is not None:
            msg += f", {self.weigh_ins} weigh-ins"
        if self.sleep_nights is not None:
            msg += f", {self.sleep_nights} nights of sleep"
        if self.failures:
            msg += "; PARTIAL: " + "; ".join(self.failures)
        return msg


def _int_or_none(value: Any) -> int | None:
    return None if value is None else int(value)


def _utc_iso(gmt: str | None) -> str | None:
    """Garmin's "...Gmt" strings ("2026-12-10T15:00:00.0") are UTC without saying so."""
    return None if not gmt else db.utc_iso(datetime.fromisoformat(gmt).replace(tzinfo=timezone.utc))


def parse_daily(record: dict) -> dict | None:
    """Map one get_daily_summaries record to a `daily` row.

    The range endpoint nests its metrics (movement.steps.value), unlike the flat
    single-day user summary (totalSteps).
    """
    day = record.get("calendarDate")
    if not day:
        return None
    steps = (record.get("movement") or {}).get("steps") or {}
    intensity = record.get("intensityMinutes") or {}
    heart_rate = record.get("heartRate") or {}
    return {
        "date": str(day)[:10],
        "steps": _int_or_none(steps.get("value")),
        "step_goal": _int_or_none(steps.get("goal")),
        "moderate_min": _int_or_none(intensity.get("moderate")),
        "vigorous_min": _int_or_none(intensity.get("vigorous")),
        "resting_hr": _int_or_none(heart_rate.get("restingValue")),
        "data_through": _utc_iso((record.get("wellnessChronology") or {}).get("endTimestampGmt")),
    }


def _local_from_ms(local_ms: Any, gmt_ms: Any, tz) -> str | None:
    """Garmin "local" epoch-ms fields encode wall-clock time as if it were UTC.

    Prefer them (they reflect where you actually were); fall back to the GMT
    field converted into the configured TZ.
    """
    if local_ms is not None:
        dt = datetime.fromtimestamp(local_ms / 1000, timezone.utc)
    elif gmt_ms is not None:
        dt = datetime.fromtimestamp(gmt_ms / 1000, timezone.utc).astimezone(tz)
    else:
        return None
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_sleep(resp: Any, tz) -> dict | None:
    """Map one get_daily_sleep response to a `sleep` row (None if no night recorded)."""
    if not isinstance(resp, dict):
        return None
    dto = resp.get("dailySleepDTO") or {}
    day = dto.get("calendarDate")
    if not day or dto.get("sleepTimeSeconds") is None:
        return None  # Garmin returns an all-null DTO for nights without data
    score = ((dto.get("sleepScores") or {}).get("overall") or {}).get("value")
    return {
        "date": str(day)[:10],
        "sleep_start_local": _local_from_ms(
            dto.get("sleepStartTimestampLocal"), dto.get("sleepStartTimestampGMT"), tz),
        "sleep_end_local": _local_from_ms(
            dto.get("sleepEndTimestampLocal"), dto.get("sleepEndTimestampGMT"), tz),
        "total_s": _int_or_none(dto.get("sleepTimeSeconds")),
        "deep_s": _int_or_none(dto.get("deepSleepSeconds")),
        "light_s": _int_or_none(dto.get("lightSleepSeconds")),
        "rem_s": _int_or_none(dto.get("remSleepSeconds")),
        "awake_s": _int_or_none(dto.get("awakeSleepSeconds")),
        "sleep_score": _int_or_none(score),
        "avg_overnight_hrv": resp.get("avgOvernightHrv"),  # top level, not in the DTO
        "hrv_status": resp.get("hrvStatus"),
    }


def parse_weigh_in(record: dict, tz) -> dict | None:
    """Map one get_weight_snapshot `dateWeightList` entry to a `weight` row."""
    sample_pk = record.get("samplePk")
    day = record.get("calendarDate")
    if sample_pk is None or not day or record.get("weight") is None:
        return None
    return {
        "sample_pk": int(sample_pk),
        "date": str(day)[:10],
        "measured_at_local": _local_from_ms(record.get("date"), record.get("timestampGMT"), tz),
        "weight_g": float(record["weight"]),  # Garmin reports grams
        "body_fat_pct": record.get("bodyFat"),
        "source": record.get("sourceType"),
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
        "avg_cadence": record.get("averageRunningCadenceInStepsPerMinute"),  # walks use it too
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


def fetch_weight(client: Any, start: date, end: date, tz, sleep: Callable[[float], None]) -> list[dict]:
    rows: dict[int, dict] = {}
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=CHUNK_DAYS - 1), end)
        resp = call_with_backoff(
            client.get_weight_snapshot, chunk_start.isoformat(), chunk_end.isoformat(), sleep=sleep
        )
        # No weigh-ins is an empty list. Anything unrecognizable must fail the source:
        # treating it as "none" would delete the stored weigh-ins in this window.
        if not isinstance(resp, dict) or "dateWeightList" not in resp:
            raise ValueError("unexpected weight response (no dateWeightList)")
        records = resp["dateWeightList"] or []
        parsed = [row for r in records if isinstance(r, dict) and (row := parse_weigh_in(r, tz))]
        if records and not parsed:
            raise ValueError("unexpected weight response (no readable weigh-ins)")
        rows.update((row["sample_pk"], row) for row in parsed)
        chunk_start = chunk_end + timedelta(days=1)
    return list(rows.values())


def fetch_sleep(client: Any, start: date, end: date, tz, sleep: Callable[[float], None]) -> list[dict]:
    rows = []
    day = start
    while day <= end:
        if day > start:
            sleep(SLEEP_PACING_S)
        row = parse_sleep(call_with_backoff(client.get_daily_sleep, day.isoformat(), sleep=sleep), tz)
        if row:
            rows.append(row)
        day += timedelta(days=1)
    return rows


def run_sync(
    conn: sqlite3.Connection,
    client: Any,
    cfg: Config,
    days: int,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SyncResult:
    """Sync steps/activities (core), then weight and sleep.

    Core failures raise. Weight/sleep failures are recorded in result.failures and
    don't discard the data that did arrive; a 429 skips any remaining fetches.
    """
    now = now or datetime.now(timezone.utc)
    end = now.astimezone(cfg.tz).date()
    start = end - timedelta(days=days - 1)

    daily_rows = fetch_daily(client, start, end, sleep)
    activity_rows = fetch_activities(client, start, end, sleep)

    with conn:
        db.upsert_daily(conn, daily_rows, now)
        removed = db.replace_activities(conn, start, end, activity_rows, now)
        db.record_source_success(conn, "steps", now)
    result = SyncResult(start, end, len(daily_rows), len(activity_rows), removed)

    rate_limited = False
    for name in ("weight", "sleep"):
        if rate_limited:
            result.failures.append(f"{name} skipped after rate limit")
            continue
        try:
            if name == "weight":
                weight_rows = fetch_weight(client, start, end, cfg.tz, sleep)
                with conn:
                    db.replace_weight(conn, start, end, weight_rows, now)
                    db.record_source_success(conn, "weight", now)
                result.weigh_ins = len(weight_rows)
            else:
                sleep_rows = fetch_sleep(client, start, end, cfg.tz, sleep)
                with conn:
                    db.upsert_sleep(conn, sleep_rows, now)
                    db.record_source_success(conn, "sleep", now)
                result.sleep_nights = len(sleep_rows)
        except RateLimited as e:
            rate_limited = True
            result.failures.append(f"{name} failed: rate limited ({e})")
        except Exception as e:
            result.failures.append(f"{name} failed: {type(e).__name__}: {e}")
    return result

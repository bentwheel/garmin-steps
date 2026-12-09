"""Weekly step-goal report, computed offline from the SQLite database.

Definitions (report date D, in the configured timezone):
  week            = the 7 days starting on the most recent `week_start` day <= D
  completed       = sum(steps) over week days strictly before D
  days_elapsed    = number of week days before D (0 on the first day of the week)
  days_left       = 7 - days_elapsed (includes D)
  needed_today    = ceil(max(0, target - completed) / days_left)
  expected_by_now = target * days_elapsed / 7
  pace_delta      = completed - expected_by_now (positive = ahead)
"""

from __future__ import annotations

import math
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import WEEKDAYS, Config

SCHEMA_VERSION = 1

# Short labels for the text report; JSON always uses Garmin's raw typeKey.
TYPE_LABELS = {
    "running": "run",
    "treadmill_running": "run",
    "trail_running": "trail run",
    "track_running": "run",
    "indoor_running": "run",
    "walking": "walk",
    "casual_walking": "walk",
    "speed_walking": "walk",
    "hiking": "hike",
    "cycling": "ride",
    "road_biking": "ride",
    "mountain_biking": "ride",
    "gravel_cycling": "ride",
    "indoor_cycling": "indoor ride",
    "virtual_ride": "indoor ride",
    "strength_training": "strength",
    "lap_swimming": "swim",
    "open_water_swimming": "swim",
    "yoga": "yoga",
    "pilates": "pilates",
    "hiit": "HIIT",
    "elliptical": "elliptical",
    "stair_climbing": "stairs",
    "indoor_rowing": "row",
    "rowing": "row",
}


def today_in(tz, now: datetime | None = None) -> date:
    """The current calendar date in `tz` — never the server's local date."""
    return (now or datetime.now(timezone.utc)).astimezone(tz).date()


def week_bounds(day: date, week_start: int) -> tuple[date, date]:
    start = day - timedelta(days=(day.weekday() - week_start) % 7)
    return start, start + timedelta(days=6)


def _daterange(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _daily(conn: sqlite3.Connection, start: date, end: date) -> dict[str, tuple]:
    rows = conn.execute(
        "SELECT date, steps, step_goal, moderate_min, vigorous_min FROM daily "
        "WHERE date BETWEEN ? AND ?",
        (start.isoformat(), end.isoformat()),
    )
    return {r[0]: r[1:] for r in rows}


def _workouts(conn: sqlite3.Connection, start: date, end: date) -> dict:
    rows = conn.execute(
        "SELECT type, duration_s FROM activities WHERE date BETWEEN ? AND ?",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    by_type: dict[str, dict] = defaultdict(lambda: {"count": 0, "duration_s": 0})
    for type_key, duration in rows:
        entry = by_type[type_key or "other"]
        entry["count"] += 1
        entry["duration_s"] += round(duration or 0)
    ordered = dict(sorted(by_type.items(), key=lambda kv: (-kv[1]["count"], -kv[1]["duration_s"], kv[0])))
    return {
        "count": len(rows),
        "duration_s": sum(e["duration_s"] for e in ordered.values()),
        "by_type": ordered,
    }


def _intensity(daily: dict[str, tuple], days: list[date]) -> dict:
    moderate = sum((daily.get(d.isoformat()) or (None,) * 4)[2] or 0 for d in days)
    vigorous = sum((daily.get(d.isoformat()) or (None,) * 4)[3] or 0 for d in days)
    return {"moderate": moderate, "vigorous": vigorous, "total": moderate + 2 * vigorous}


def _steps_of(daily: dict[str, tuple], day: date) -> int | None:
    row = daily.get(day.isoformat())
    return None if row is None else row[0]


def _last_ok_sync(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT MAX(run_at) FROM sync_log WHERE ok = 1").fetchone()
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def build_report(conn: sqlite3.Connection, cfg: Config, report_date: date | None = None,
                 now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    d = report_date or today_in(cfg.tz, now)
    target = cfg.weekly_target

    week_start, week_end = week_bounds(d, cfg.week_start)
    prev_start, prev_end = week_start - timedelta(days=7), week_start - timedelta(days=1)
    daily = _daily(conn, prev_start, max(week_end, d))

    before_d = _daterange(week_start, d - timedelta(days=1)) if d > week_start else []
    days_elapsed = len(before_d)
    days_left = 7 - days_elapsed
    completed = sum(_steps_of(daily, x) or 0 for x in before_d)
    missing = [x.isoformat() for x in before_d if _steps_of(daily, x) is None]
    remaining = max(0, target - completed)
    expected = target * days_elapsed / 7
    pace_delta = round(completed - expected)
    goal_met = completed >= target
    today_row = daily.get(d.isoformat())

    prev_days = _daterange(prev_start, prev_end)
    week_so_far = _daterange(week_start, d)

    # Staleness: sync age is measured against real "now"; "yesterday" is relative to D.
    yesterday = d - timedelta(days=1)
    last_sync = _last_ok_sync(conn)
    reasons = []
    age_hours = None
    if last_sync is None:
        reasons.append("no successful sync recorded")
    else:
        age_hours = round((now - last_sync).total_seconds() / 3600, 1)
        if age_hours > cfg.stale_hours:
            reasons.append(f"last successful sync {age_hours:g}h ago (> {cfg.stale_hours:g}h)")
    if _steps_of(daily, yesterday) is None:
        reasons.append(f"no step data for yesterday ({yesterday.isoformat()})")

    return {
        "schema_version": SCHEMA_VERSION,
        "report_date": d.isoformat(),
        "timezone": cfg.tz.key,
        "generated_at": now.astimezone(cfg.tz).isoformat(timespec="seconds"),
        "stale": bool(reasons),
        "stale_reasons": reasons,
        "last_sync": last_sync.astimezone(cfg.tz).isoformat(timespec="seconds") if last_sync else None,
        "last_sync_age_hours": age_hours,
        "week": {
            "start": week_start.isoformat(),
            "end": week_end.isoformat(),
            "week_start_day": WEEKDAYS[cfg.week_start],
            "days_elapsed": days_elapsed,
            "days_left": days_left,
        },
        "steps": {
            "target": target,
            "completed": completed,
            "remaining": remaining,
            "needed_today": 0 if goal_met else math.ceil(remaining / days_left),
            "goal_met": goal_met,
            "expected_by_now": round(expected),
            "pace_delta": pace_delta,
            "pace_status": "ahead" if pace_delta > 0 else "behind" if pace_delta < 0 else "on_pace",
            "today_so_far": today_row[0] if today_row else None,
            "missing_dates": missing,
            "daily": [
                {"date": x.isoformat(), "steps": _steps_of(daily, x),
                 "step_goal": (daily.get(x.isoformat()) or (None, None))[1]}
                for x in week_so_far
            ],
        },
        "workouts": {
            **_workouts(conn, week_start, d),
            "intensity_minutes": _intensity(daily, week_so_far),
        },
        "last_week": {
            "start": prev_start.isoformat(),
            "end": prev_end.isoformat(),
            "steps": sum(_steps_of(daily, x) or 0 for x in prev_days),
            "missing_dates": [x.isoformat() for x in prev_days if _steps_of(daily, x) is None],
            "workouts": {
                k: v for k, v in _workouts(conn, prev_start, prev_end).items() if k != "by_type"
            },
            "intensity_minutes": _intensity(daily, prev_days),
        },
    }


# ---------------------------------------------------------------- text output

def fmt_duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    h, m = divmod(minutes, 60)
    return f"{h}h {m}m" if h else f"{m}m"


def _dow(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%a")


def render_text(r: dict) -> str:
    s, w, lw = r["steps"], r["workouts"], r["last_week"]
    lines = []

    if r["stale"]:
        when = "never"
        if r["last_sync"]:
            ts = datetime.fromisoformat(r["last_sync"]).astimezone(ZoneInfo(r["timezone"]))
            when = f"{ts:%a %b %-d %H:%M %Z} ({r['last_sync_age_hours']:g}h ago)"
        lines.append(
            f"⚠ STALE DATA — last sync {when}; " + "; ".join(r["stale_reasons"])
            + ". Numbers below may be incomplete."
        )

    elapsed = r["week"]["days_elapsed"]
    if elapsed == 0:
        span = "week starts today"
    else:
        last = (date.fromisoformat(r["report_date"]) - timedelta(days=1)).isoformat()
        span = _dow(r["week"]["start"]) + ("" if elapsed == 1 else f"–{_dow(last)}")
    if s["goal_met"]:
        pace = "weekly goal met ✓"
    elif s["pace_status"] == "on_pace":
        pace = "on pace"
    else:
        pace = f"{abs(s['pace_delta']):,} {'ahead of' if s['pace_delta'] > 0 else 'behind'} pace"
    line = f"Steps: {s['completed']:,} / {s['target']:,} this week ({span}) — {pace}"
    if s["missing_dates"]:
        line += " · no data for " + ", ".join(_dow(x) for x in s["missing_dates"])
    lines.append(line)

    left = f"{r['week']['days_left']} day{'s' if r['week']['days_left'] != 1 else ''} left"
    if s["goal_met"]:
        line = f"Today: nothing needed — weekly goal already met ({left})"
    else:
        line = f"Today: {s['needed_today']:,} needed to stay on track ({left})"
    if s["today_so_far"] is not None:
        line += f" · {s['today_so_far']:,} so far"
    lines.append(line)

    if w["count"]:
        labels = Counter()
        for type_key, entry in w["by_type"].items():
            labels[TYPE_LABELS.get(type_key, type_key.replace("_", " "))] += entry["count"]
        breakdown = ", ".join(f"{n} {label}" for label, n in labels.most_common())
        noun = "activity" if w["count"] == 1 else "activities"
        line = f"Workouts: {fmt_duration(w['duration_s'])} across {w['count']} {noun} ({breakdown})"
    else:
        line = "Workouts: none yet this week"
    im = w["intensity_minutes"]
    line += f" · {im['total']} intensity min"
    line += f" · last week {fmt_duration(lw['workouts']['duration_s'])}, {lw['steps']:,} steps"
    lines.append(line)
    return "\n".join(lines)

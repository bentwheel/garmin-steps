"""Weekly step-goal report, computed offline from the SQLite database.

Definitions (report date D, in the configured timezone):
  week            = the 7 days starting on the most recent `week_start` day <= D
  target          = the weekly floor; the weekly goal uses the same formulas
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

from . import db
from .config import WEEKDAYS, Config

SCHEMA_VERSION = 1

# A source with no successful sync for longer than this gets its own warning line.
SOURCE_FAILING_HOURS = 36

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


def build_sources(conn: sqlite3.Connection, cfg: Config, now: datetime) -> dict:
    """Per-source freshness, independent of `stale` (which covers steps only)."""
    sources = {}
    for name, last in db.source_last_success(conn).items():
        age = None if last is None else (now - last).total_seconds() / 3600
        sources[name] = {
            "last_success": last and last.astimezone(cfg.tz).isoformat(timespec="seconds"),
            "last_success_age_hours": None if age is None else round(age, 1),
            "failing": age is None or age > SOURCE_FAILING_HOURS,
        }
    return sources


def _target_progress(target: int, completed: int, days_elapsed: int) -> dict:
    remaining = max(0, target - completed)
    expected = target * days_elapsed / 7
    pace_delta = round(completed - expected)
    return {
        "target": target,
        "remaining": remaining,
        "needed_today": math.ceil(remaining / (7 - days_elapsed)),
        "met": completed >= target,
        "expected_by_now": round(expected),
        "pace_delta": pace_delta,
        "pace_status": "ahead" if pace_delta > 0 else "behind" if pace_delta < 0 else "on_pace",
    }


def build_report(conn: sqlite3.Connection, cfg: Config, report_date: date | None = None,
                 now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    d = report_date or today_in(cfg.tz, now)

    week_start, week_end = week_bounds(d, cfg.week_start)
    prev_start, prev_end = week_start - timedelta(days=7), week_start - timedelta(days=1)
    daily = _daily(conn, prev_start, max(week_end, d))

    before_d = _daterange(week_start, d - timedelta(days=1)) if d > week_start else []
    days_elapsed = len(before_d)
    days_left = 7 - days_elapsed
    completed = sum(_steps_of(daily, x) or 0 for x in before_d)
    missing = [x.isoformat() for x in before_d if _steps_of(daily, x) is None]
    floor = _target_progress(cfg.weekly_floor, completed, days_elapsed)
    goal = _target_progress(cfg.weekly_goal, completed, days_elapsed)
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
        "sources": build_sources(conn, cfg, now),
        "week": {
            "start": week_start.isoformat(),
            "end": week_end.isoformat(),
            "week_start_day": WEEKDAYS[cfg.week_start],
            "days_elapsed": days_elapsed,
            "days_left": days_left,
        },
        "steps": {
            # The flat fields predate the floor/goal split (0.3.0) and describe the floor.
            "target": floor["target"],
            "completed": completed,
            "remaining": floor["remaining"],
            "needed_today": floor["needed_today"],
            "goal_met": floor["met"],
            "expected_by_now": floor["expected_by_now"],
            "pace_delta": floor["pace_delta"],
            "pace_status": floor["pace_status"],
            "floor": floor,
            "goal": goal,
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


def fmt_k(n: int) -> str:
    """50000 -> '50k', 52500 -> '52.5k', 52340 -> '52,340'."""
    return f"{n / 1000:g}k" if n % 100 == 0 else f"{n:,}"


def round_up_10(n: int) -> int:
    return -(-n // 10) * 10


def _dow(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%a")


def _stale_line(r: dict) -> str:
    when = "never"
    if r["last_sync"]:
        ts = datetime.fromisoformat(r["last_sync"]).astimezone(ZoneInfo(r["timezone"]))
        when = f"{ts:%a %b %-d %H:%M %Z} ({r['last_sync_age_hours']:g}h ago)"
    return (
        f"⚠ STALE DATA — last sync {when}; " + "; ".join(r["stale_reasons"])
        + ". Numbers below may be incomplete."
    )


def _source_lines(sources: dict) -> list[str]:
    lines = []
    for name, s in sources.items():
        if not s["failing"]:
            continue
        if s["last_success"]:
            since = f"failing since {datetime.fromisoformat(s['last_success']):%b %-d}"
        else:
            since = "has never succeeded"
        lines.append(f"⚠ {name.capitalize()} sync {since}")
    return lines


def _steps_lines(r: dict) -> list[str]:
    s = r["steps"]
    elapsed = r["week"]["days_elapsed"]
    if elapsed == 0:
        span = "week starts today"
    else:
        last = (date.fromisoformat(r["report_date"]) - timedelta(days=1)).isoformat()
        span = _dow(r["week"]["start"]) + ("" if elapsed == 1 else f"–{_dow(last)}")
    def pace(p: dict) -> str:
        return "met ✓" if p["met"] else f"{-p['pace_delta']:,} behind" if p["pace_delta"] < 0 else "on pace"

    targets = (("floor", s["floor"]), ("goal", s["goal"]))
    first = f"Steps: {s['completed']:,} this week ({span}) — " + " · ".join(
        f"{name} {fmt_k(p['target'])}: {pace(p)}" for name, p in targets)
    if s["missing_dates"]:
        first += " · no data for " + ", ".join(_dow(x) for x in s["missing_dates"])

    left = f"{r['week']['days_left']} day{'s' if r['week']['days_left'] != 1 else ''} left"
    needed = " · ".join(f"{round_up_10(p['needed_today']):,} for the {name}"
                        for name, p in targets if not p["met"])
    second = f"Today: {needed or 'nothing needed'} ({left})"
    if s["today_so_far"] is not None:
        second += f" · {s['today_so_far']:,} so far"
    return [first, second]


def _workouts_line(r: dict) -> str:
    w, lw = r["workouts"], r["last_week"]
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
    return line


def render_text(r: dict) -> str:
    """Render whichever sections the report contains; lines without data are omitted."""
    lines = [_stale_line(r)] if r["stale"] else []
    # Shown whatever the sections: a failing source must never just disappear.
    lines += _source_lines(r.get("sources", {}))
    if "steps" in r:
        lines += _steps_lines(r)
    if "workouts" in r:
        lines.append(_workouts_line(r))
    if "sleep" in r:
        lines += _sleep_lines(r["sleep"])
    if "weight" in r:
        lines += _weight_lines(r["weight"])
    return "\n".join(lines)


# ---------------------------------------------------------------- sleep & weight

SECTIONS = ("steps", "workouts", "sleep", "weight")

# A sleep section is shown at all only if some night exists in this lookback.
SLEEP_LOOKBACK_DAYS = 14
# Weight: no weigh-in for this many days => one "no recent weigh-in" line instead of trends.
WEIGHT_LAPSED_DAYS = 14
GRAMS_PER = {"lb": 453.59237, "kg": 1000.0}


def _sleep_rows(conn: sqlite3.Connection, start: date, end: date) -> list[dict]:
    cur = conn.execute(
        "SELECT date, sleep_start_local, sleep_end_local, total_s, deep_s, light_s, rem_s, awake_s, "
        "sleep_score, avg_overnight_hrv, hrv_status FROM sleep "
        "WHERE date BETWEEN ? AND ? AND total_s IS NOT NULL ORDER BY date",
        (start.isoformat(), end.isoformat()),
    )
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur]


def _sleep_week(rows: list[dict]) -> dict:
    scores = [r["sleep_score"] for r in rows if r["sleep_score"] is not None]
    return {
        "nights": len(rows),
        "avg_total_s": round(sum(r["total_s"] for r in rows) / len(rows)) if rows else None,
        "avg_score": round(sum(scores) / len(scores)) if scores else None,
    }


def build_sleep(conn: sqlite3.Connection, cfg: Config, d: date) -> dict:
    week_start, _ = week_bounds(d, cfg.week_start)
    prev_start = week_start - timedelta(days=7)
    target_s = round(cfg.sleep_target_hours * 3600)

    this_week = _sleep_rows(conn, week_start, d)
    last_week = _sleep_rows(conn, prev_start, week_start - timedelta(days=1))
    recent = _sleep_rows(conn, d - timedelta(days=SLEEP_LOOKBACK_DAYS), d)
    last = next((r for r in this_week if r["date"] == d.isoformat()), None)
    rhr = conn.execute("SELECT resting_hr FROM daily WHERE date = ?", (d.isoformat(),)).fetchone()

    return {
        "target_hours": cfg.sleep_target_hours,
        "has_recent_data": bool(recent),
        "last_night": None if last is None else {
            "date": last["date"],
            "start_local": last["sleep_start_local"],
            "end_local": last["sleep_end_local"],
            "total_s": last["total_s"],
            "deep_s": last["deep_s"],
            "light_s": last["light_s"],
            "rem_s": last["rem_s"],
            "awake_s": last["awake_s"],
            "score": last["sleep_score"],
            "avg_overnight_hrv": last["avg_overnight_hrv"],
            "hrv_status": last["hrv_status"],
            "resting_hr": rhr[0] if rhr else None,
        },
        "this_week": {
            "start": week_start.isoformat(),
            "end": d.isoformat(),
            **_sleep_week(this_week),
            # Positive = short of target; negative = surplus.
            "sleep_debt_s": sum(target_s - r["total_s"] for r in this_week),
        },
        "last_week": {
            "start": prev_start.isoformat(),
            "end": (week_start - timedelta(days=1)).isoformat(),
            **_sleep_week(last_week),
        },
    }


def _clock(local: str | None) -> str | None:
    """'2026-12-09 23:38:00' -> '11:38p'."""
    if not local:
        return None
    t = datetime.fromisoformat(local)
    return f"{t.hour % 12 or 12}:{t.minute:02d}{'a' if t.hour < 12 else 'p'}"


def _hours(h: float) -> str:
    return f"{h:g}h"


def _sleep_lines(sl: dict) -> list[str]:
    if not sl["has_recent_data"] and sl["this_week"]["nights"] == 0 and sl["last_week"]["nights"] == 0:
        return []
    lines = []
    ln = sl["last_night"]
    if ln is None:
        lines.append("Sleep: last night's sleep not synced yet")
    else:
        line = f"Sleep: {fmt_duration(ln['total_s'])} last night"
        start, end = _clock(ln["start_local"]), _clock(ln["end_local"])
        if start and end:
            line += f" ({start}–{end})"
        if ln["score"] is not None:
            line += f", score {ln['score']}"
        stages = [(label, ln[key]) for label, key in
                  (("deep", "deep_s"), ("REM", "rem_s"), ("light", "light_s"), ("awake", "awake_s"))
                  if ln[key] is not None]
        if stages:
            line += " · " + ", ".join(f"{label} {fmt_duration(v)}" for label, v in stages)
        if ln["hrv_status"]:
            hrv = ln["hrv_status"].replace("_", " ").lower()
            if ln["avg_overnight_hrv"] is not None:
                hrv += f" ({round(ln['avg_overnight_hrv'])} ms)"
            line += f" · HRV {hrv}"
        if ln["resting_hr"] is not None:
            line += f" · RHR {ln['resting_hr']}"
        lines.append(line)

    tw, lw = sl["this_week"], sl["last_week"]
    prev = ""
    if lw["nights"]:
        prev = f"last wk {fmt_duration(lw['avg_total_s'])}"
        if lw["avg_score"] is not None:
            prev += f", score {lw['avg_score']}"
    if tw["nights"]:
        line = f"Sleep week: avg {fmt_duration(tw['avg_total_s'])}"
        if tw["avg_score"] is not None:
            line += f", score {tw['avg_score']}"
        if prev:
            line += f" ({prev})"
        target = f"{_hours(sl['target_hours'])}/night"
        nights = f"{tw['nights']} night{'s' if tw['nights'] != 1 else ''}"
        debt = tw["sleep_debt_s"]
        if round(debt / 60) == 0:
            line += f" · right at {target} over {nights}"
        else:
            line += f" · {fmt_duration(abs(debt))} {'short of' if debt > 0 else 'ahead of'} {target} over {nights}"
        lines.append(line)
    elif prev:
        lines.append(f"Sleep week: no nights recorded yet this week ({prev})")
    return lines


def _weigh_ins(conn: sqlite3.Connection, start: date, end: date) -> list[tuple]:
    return conn.execute(
        "SELECT date, measured_at_local, weight_g, body_fat_pct FROM weight "
        "WHERE date BETWEEN ? AND ? AND weight_g IS NOT NULL "
        "ORDER BY date, measured_at_local, sample_pk",
        (start.isoformat(), end.isoformat()),
    ).fetchall()


def _daily_means(rows: list[tuple]) -> dict[str, float]:
    by_day: dict[str, list[float]] = defaultdict(list)
    for day, _, grams, _ in rows:
        by_day[day].append(grams)
    return {day: sum(v) / len(v) for day, v in by_day.items()}


def build_weight(conn: sqlite3.Connection, cfg: Config, d: date) -> dict:
    """Weight trends from sparse weigh-ins: daily means only, never interpolated."""
    unit = cfg.weight_unit

    def conv(grams: float | None) -> float | None:
        return None if grams is None else round(grams / GRAMS_PER[unit], 1)

    def window(start: date, end: date) -> dict:
        rows = _weigh_ins(conn, start, end)
        means = _daily_means(rows)
        avg_g = sum(means.values()) / len(means) if means else None
        return {"start": start.isoformat(), "end": end.isoformat(), "weigh_ins": len(rows),
                "days_with_weigh_ins": len(means), "avg_g": None if avg_g is None else round(avg_g),
                "avg": conv(avg_g)}

    latest_row = conn.execute(
        "SELECT date, measured_at_local, weight_g, body_fat_pct FROM weight "
        "WHERE date <= ? AND weight_g IS NOT NULL "
        "ORDER BY date DESC, measured_at_local DESC, sample_pk DESC LIMIT 1",
        (d.isoformat(),),
    ).fetchone()
    latest = None
    if latest_row:
        day, measured, grams, fat = latest_row
        latest = {"date": day, "measured_at_local": measured, "weight_g": round(grams),
                  "weight": conv(grams), "body_fat_pct": fat,
                  "days_ago": (d - date.fromisoformat(day)).days}

    last7 = window(d - timedelta(days=6), d)
    prior7 = window(d - timedelta(days=13), d - timedelta(days=7))
    change_week = None
    if last7["avg_g"] is not None and prior7["avg_g"] is not None:
        change_week = conv(last7["avg_g"] - prior7["avg_g"])

    # ~30 days: the weigh-in day nearest D-30 within ±3 days (earlier wins a tie),
    # compared with the latest weigh-in day's mean.
    vs_30 = None
    target = d - timedelta(days=30)
    ref_means = _daily_means(_weigh_ins(conn, target - timedelta(days=3), target + timedelta(days=3)))
    if ref_means and latest:
        ref_day = min(ref_means, key=lambda x: (abs((date.fromisoformat(x) - target).days), x))
        latest_mean = _daily_means(_weigh_ins(conn, date.fromisoformat(latest["date"]),
                                              date.fromisoformat(latest["date"])))[latest["date"]]
        vs_30 = {"reference_date": ref_day, "reference": conv(ref_means[ref_day]),
                 "change": conv(latest_mean - ref_means[ref_day])}

    return {
        "unit": unit,
        "latest": latest,
        "lapsed": latest is None or latest["days_ago"] >= WEIGHT_LAPSED_DAYS,
        "last_7_days": last7,
        "prior_7_days": prior7,
        "change_vs_prior_week": change_week,
        "vs_30_days": vs_30,
    }


def _ago(days: int) -> str:
    return "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago"


def _direction(change: float) -> str:
    if change == 0:
        return "no change"
    return f"{'down' if change < 0 else 'up'} {abs(change):.1f}"


def _weight_lines(wt: dict) -> list[str]:
    latest, unit = wt["latest"], wt["unit"]
    if latest is None:
        return []
    if wt["lapsed"]:
        when = date.fromisoformat(latest["date"]).strftime("%b %-d")
        return [f"Weight: no weigh-in in {latest['days_ago']} days "
                f"(last {latest['weight']:.1f} {unit} on {when})"]
    line = f"Weight: {latest['weight']:.1f} {unit} ({_ago(latest['days_ago'])})"
    l7 = wt["last_7_days"]
    trend = []
    if l7["avg"] is not None:
        days = l7["days_with_weigh_ins"]
        avg = f"7-day avg {l7['avg']:.1f} over {days} day{'s' if days != 1 else ''}"
        if wt["change_vs_prior_week"] is not None:
            avg += f", {_direction(wt['change_vs_prior_week'])} vs prior week"
        trend.append(avg)
    if wt["vs_30_days"] is not None:
        trend.append(f"{_direction(wt['vs_30_days']['change'])} vs 30 days ago")
    if trend:
        line += " · " + ", ".join(trend)
    return [line]


def compose_report(conn: sqlite3.Connection, cfg: Config, report_date: date | None = None,
                   now: datetime | None = None, sections: tuple[str, ...] = SECTIONS) -> dict:
    """The full report: build_report's steps/workouts plus sleep and weight, filtered to `sections`.

    Top-level metadata (dates, staleness, sources) is always present; `last_week` is kept
    whenever steps or workouts are.
    """
    r = build_report(conn, cfg, report_date=report_date, now=now)
    d = date.fromisoformat(r["report_date"])
    if "sleep" in sections:
        r["sleep"] = build_sleep(conn, cfg, d)
    if "weight" in sections:
        r["weight"] = build_weight(conn, cfg, d)
    for name in ("steps", "workouts"):
        if name not in sections:
            del r[name]
    if "steps" not in sections and "workouts" not in sections:
        del r["last_week"]
    r["sections"] = [name for name in SECTIONS if name in sections]
    return r

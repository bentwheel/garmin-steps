"""Intraday step-floor alerts, computed offline from the database.

All numbers are about the weekly floor. For the current local day:
  floor_needed_today = ceil((floor - completed) / days_left), from days before today
  window_elapsed     = fraction of the active window that has passed (0..1)
  projected_today    = today_so_far / window_elapsed

Levels, first match wins:
  OK            floor secured, or today_so_far >= floor_needed_today * window_elapsed * 0.8
  OUT_OF_REACH  max_reasonable_daily on every remaining day still misses the floor
  PUSH          if today ends as projected, the days after it would each need more than
                max_reasonable_daily (on the last day: the floor would be missed)
  NUDGE         otherwise behind pace
An alert based on data older than STALE_DATA_HOURS becomes a STALE notice instead. Steps
only accumulate, so old data that already says OK is still OK.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
from datetime import date, datetime, timezone

from . import db
from .config import Config
from .report import TYPE_LABELS, build_report, fmt_k, round_up_10

SCHEMA_VERSION = 1
PACE_FACTOR = 0.8
STALE_DATA_HOURS = 3
MAX_PER_DAY = 3  # everything sent counts, including the STALE notice
NO_ALERT = "NO_ALERT"  # printed by `nudge --sentinel` when there is nothing to send
DEFAULT_CADENCE = 105  # steps/min
WALK_TYPES = tuple(k for k, label in TYPE_LABELS.items() if label == "walk")
RANK = {"NUDGE": 1, "PUSH": 2, "OUT_OF_REACH": 3}

# One is picked per day in rotation. Keep each under ~150 characters when filled in, which
# leaves room for the "no data" suffix.
TEMPLATES = {
    "NUDGE": (
        "👟 {gap} more steps today keeps the {floor} floor on track. That's ~{minutes} min of walking.",
        "🚶 A little behind pace: {so_far} of {needed} so far today. {gap} to go, ~{minutes} min of walking.",
        "🌤️ Good moment for a walk? {gap} steps left for today's share of the {floor} floor, ~{minutes} min.",
    ),
    "PUSH": (
        "🥾 Shoes. On. {gap} more steps needed today (~{minutes} min of walking) or the {floor} floor is in real trouble.",
        "📢 The couch will survive without you. {gap} steps to go today, ~{minutes} min of walking. The {floor} floor is at risk.",
        "⏰ Me again. The {floor} floor won't walk itself: {gap} more steps today, ~{minutes} min. Go go go.",
    ),
    "OUT_OF_REACH": (
        "🏁 The {floor} floor is out of reach this week. Best realistic total: {best}, starting with {gap} more steps today (~{minutes} min).",
        "🧮 The math says no to {floor} this week. {best} is still doable: {gap} more steps today, ~{minutes} min of walking.",
    ),
}

# Out of reach, but today already reached max_reasonable_daily: nothing left to ask for.
BIG_DAY = "🏁 The {floor} floor is out of reach this week, but {so_far} steps today is a great day. Best realistic total: {best}."


def _template(level: str, day: date, gap: int) -> str:
    if gap == 0:
        return BIG_DAY
    options = TEMPLATES[level]
    return options[day.toordinal() % len(options)]


def walking_cadence(conn: sqlite3.Connection) -> tuple[float, int]:
    """(median steps/min over synced walks, number of walks); the default if there are none."""
    rows = conn.execute(
        f"SELECT avg_cadence FROM activities WHERE avg_cadence > 0 "
        f"AND type IN ({','.join('?' * len(WALK_TYPES))})", WALK_TYPES).fetchall()
    return (statistics.median(r[0] for r in rows), len(rows)) if rows else (DEFAULT_CADENCE, 0)


def data_as_of(conn: sqlite3.Connection, day: date) -> datetime | None:
    """The moment up to which Garmin has watch data, looking no later than `day`.

    Falls back to the fetch time for rows without a data_through.
    """
    row = conn.execute(
        "SELECT MIN(COALESCE(data_through, fetched_at), fetched_at) FROM daily "
        "WHERE date <= ? AND (steps IS NOT NULL OR data_through IS NOT NULL) "
        "ORDER BY date DESC LIMIT 1", (day.isoformat(),)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def window_elapsed(cfg: Config, local: datetime) -> tuple[float, bool]:
    """(fraction of the active window elapsed, whether `local` is inside it), to the minute."""
    start, end = (t.hour * 60 + t.minute for t in cfg.active_window)
    minute = local.hour * 60 + local.minute
    return min(1.0, max(0.0, (minute - start) / (end - start))), start <= minute <= end


def _stale_message(as_of: datetime | None, local: datetime) -> str:
    if as_of is None:
        return "⌚ Your watch hasn't synced yet, so I can't check today's steps."
    seen = as_of.astimezone(local.tzinfo)
    when = f"{seen:%H:%M}" + ("" if seen.date() == local.date() else f" on {seen:%a %b %-d}")
    return f"⌚ Your watch hasn't synced since {when}, so I can't check today's steps."


def _suppress_reason(sent: list[str], level: str, inside: bool) -> str | None:
    if not inside:
        return "outside active window"
    if level in sent:
        return f"{level} already sent today"
    if level in RANK and any(RANK.get(x, 0) > RANK[level] for x in sent):
        return "a higher level was already sent today"
    if len(sent) >= MAX_PER_DAY:
        return f"{MAX_PER_DAY} messages already sent today"
    return None


def evaluate(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> dict:
    """Decide what, if anything, to say right now. Never writes."""
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(cfg.tz)
    today = local.date()
    report = build_report(conn, cfg, report_date=today, now=now)
    steps, days_left = report["steps"], report["week"]["days_left"]
    floor, completed = cfg.weekly_floor, steps["completed"]
    needed, so_far = steps["floor"]["needed_today"], steps["today_so_far"] or 0
    days_after = days_left - 1
    max_daily = cfg.max_reasonable_daily

    elapsed, inside = window_elapsed(cfg, local)
    projected = so_far / elapsed if elapsed else None
    best = completed + max(so_far, max_daily) + max_daily * days_after
    secured = completed + so_far >= floor

    if secured or so_far >= needed * elapsed * PACE_FACTOR:
        level = "OK"
    elif best < floor:
        level = "OUT_OF_REACH"
    elif floor - completed - projected > max_daily * days_after:
        level = "PUSH"
    else:
        level = "NUDGE"

    as_of = data_as_of(conn, today)
    age_hours = None if as_of is None else (now - as_of).total_seconds() / 3600
    data_stale = age_hours is None or age_hours > STALE_DATA_HOURS

    # Out of reach: aim for the best achievable day, not the impossible share.
    aim = max_daily if level == "OUT_OF_REACH" else needed
    gap = max(0, aim - so_far)
    cadence, walks = walking_cadence(conn)
    minutes = math.ceil(gap / cadence)

    message = None
    if level != "OK" and data_stale:
        level, message = "STALE", _stale_message(as_of, local)
    elif level != "OK":
        message = _template(level, today, gap).format(
            gap=f"{round_up_10(gap):,}", minutes=math.ceil(minutes / 5) * 5, floor=fmt_k(floor),
            so_far=f"{so_far:,}", needed=f"{round_up_10(needed):,}", best=f"{best:,}")
        if steps["missing_dates"]:
            days = ", ".join(f"{date.fromisoformat(x):%a}" for x in steps["missing_dates"])
            message += f" (No data for {days}.)"

    sent = [r[0] for r in conn.execute(
        "SELECT level FROM nudge_log WHERE date = ? ORDER BY sent_at", (today.isoformat(),))]
    reason = _suppress_reason(sent, level, inside) if message else None
    send = message is not None and reason is None
    return {
        "schema_version": SCHEMA_VERSION,
        "evaluated_at": local.isoformat(timespec="seconds"),
        "date": today.isoformat(),
        "level": level,
        "message": message,
        "send": send,
        "sentinel": not send,  # `--sentinel` text output would be NO_ALERT
        "suppressed": reason is not None,
        "suppressed_reason": reason,
        "sent_today": sent,
        "numbers": {
            "weekly_floor": floor,
            "completed": completed,
            "missing_dates": steps["missing_dates"],
            "days_left": days_left,
            "today_so_far": steps["today_so_far"],
            "floor_needed_today": needed,
            "floor_secured": secured,
            "window_elapsed": round(elapsed, 3),
            "pace_threshold": math.ceil(needed * elapsed * PACE_FACTOR),
            "projected_today": None if projected is None else round(projected),
            "max_reasonable_daily": max_daily,
            "best_achievable_total": best,
            "steps_to_go_today": gap,
            "walking_minutes": minutes,
            "cadence_spm": cadence,
            "cadence_walks": walks,  # 0 = default cadence
            "data_as_of": as_of and as_of.astimezone(cfg.tz).isoformat(timespec="seconds"),
            "data_age_hours": None if age_hours is None else round(age_hours, 1),
        },
    }


def run_nudge(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None,
              dry_run: bool = False) -> dict:
    """Evaluate and, unless dry_run, record the message as sent."""
    now = now or datetime.now(timezone.utc)
    if dry_run:
        return evaluate(conn, cfg, now)
    # Lock before reading nudge_log so overlapping runs can't both send.
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        result = evaluate(conn, cfg, now)
        if result["send"]:
            db.log_nudge(conn, now, date.fromisoformat(result["date"]), result["level"], result["message"])
    return result

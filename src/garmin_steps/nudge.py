"""Intraday step nudges, computed offline from the database.

For the current local day:
  floor share   = ceil((floor - completed) / days_left), from days before today
  goal share    = the same for the weekly goal
  window_elapsed = fraction of the active window that has passed (0..1)
  projected_today = today_so_far / window_elapsed
  data age      = now - data_through (the end of the watch data Garmin has)

Levels, first match wins:
  WEEK_COMPLETE  the goal was secured before today: once a week, then quiet
  DONE           today's steps >= today's floor share (the goal share once the floor was
                 secured before today): once a day, whatever the data age, then quiet
  RECAP          once a day: no data from today, or data older than STALE_DATA_HOURS while
                 behind pace
  OK             floor secured, or today_so_far >= floor share * window_elapsed * 0.8
  OUT_OF_REACH   max_reasonable_daily on every remaining day still misses the floor
  PUSH           if today ends as projected, the days after it would each need more than
                 max_reasonable_daily (on the last day: the floor would be missed)
  NUDGE          otherwise behind pace
NUDGE, PUSH and OUT_OF_REACH on data older than STALE_DATA_HOURS still go out, marked
"(as of HH:MM sync)": old data never silences an alert.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
from datetime import date, datetime, timezone

from . import db
from .config import Config
from .report import TYPE_LABELS, build_report, fmt_k, round_up_10, week_bounds

SCHEMA_VERSION = 2
PACE_FACTOR = 0.8
STALE_DATA_HOURS = 3
MAX_PER_DAY = 3  # NUDGE, PUSH and OUT_OF_REACH only; DONE, WEEK_COMPLETE and RECAP don't count
NO_ALERT = "NO_ALERT"  # printed by `nudge --sentinel` when there is nothing to send
DEFAULT_CADENCE = 105  # steps/min
WALK_TYPES = tuple(k for k, label in TYPE_LABELS.items() if label == "walk")
RANK = {"NUDGE": 1, "PUSH": 2, "OUT_OF_REACH": 3}
RECAP_LEVELS = {"RECAP", "STALE"}  # STALE: the pre-0.3.2 name, in older nudge_log rows

# One is picked per day in rotation. Keep each under ~150 characters when filled in, which
# leaves room for the "no data" and "as of" suffixes.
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

DONE = "✅ Today's {target} share is done: {so_far} steps today, {week_total} this week."
GOAL_LEFT = " The {goal} goal still needs {goal_left}."
GOAL_REACHED = " That's the {goal} goal reached! 🎉"
WEEK_COMPLETE = "🏆 Week complete: {completed} steps through yesterday clears the {goal} goal. Anything more is a bonus."
RECAP = "📋 Step recap: {sync}. {week} Today's share: {shares}."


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


def _sync_time(as_of: datetime, local: datetime) -> str:
    """"14:05", "yesterday 22:10" or "Thu Dec 24 22:10", relative to `local`."""
    seen = as_of.astimezone(local.tzinfo)
    days = (local.date() - seen.date()).days
    if days <= 0:
        return f"{seen:%H:%M}"
    return f"{'yesterday' if days == 1 else f'{seen:%a %b %-d}'} {seen:%H:%M}"


def _recap_sync(as_of: datetime | None, local: datetime, today_steps: int | None) -> str:
    if as_of is None:
        return "no watch data synced yet"
    when = _sync_time(as_of, local)
    if as_of.astimezone(local.tzinfo).date() < local.date():
        return f"no sync since {when}"
    return f"last sync {when}" + ("" if today_steps is None else f", {today_steps:,} steps so far")


def _week_sentence(completed: int, days_elapsed: int) -> str:
    return "New week, nothing counted yet." if days_elapsed == 0 else \
        f"Week through yesterday: {completed:,}."


def _shares(floor_p: dict, goal_p: dict) -> str:
    def one(name: str, p: dict) -> str:
        if p["met"]:
            return f"the {fmt_k(p['target'])} {name} is secured"
        return f"{round_up_10(p['needed_today']):,} for the {fmt_k(p['target'])} {name}"
    return f"{one('floor', floor_p)}, {one('goal', goal_p)}"


def _suppress_reason(level: str, sent: list[str], week_complete_sent: bool, inside: bool) -> str | None:
    if not inside:
        return "outside active window"
    if level == "WEEK_COMPLETE":
        return "week complete already sent this week" if week_complete_sent else None
    if "DONE" in sent:
        return "DONE already sent today"
    if level == "RECAP":
        return None  # only picked when none was sent today
    if level in sent:
        return f"{level} already sent today"
    if level in RANK and any(RANK.get(x, 0) > RANK[level] for x in sent):
        return "a higher level was already sent today"
    if sum(x in RANK for x in sent) >= MAX_PER_DAY:
        return f"{MAX_PER_DAY} alerts already sent today"
    return None


def evaluate(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> dict:
    """Decide what, if anything, to say right now. Never writes."""
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(cfg.tz)
    today = local.date()
    report = build_report(conn, cfg, report_date=today, now=now)
    steps, week = report["steps"], report["week"]
    floor_p, goal_p = steps["floor"], steps["goal"]
    floor, goal = cfg.weekly_floor, cfg.weekly_goal
    completed, days_left = steps["completed"], week["days_left"]
    today_steps = steps["today_so_far"]  # None: no row for today
    needed, so_far = floor_p["needed_today"], today_steps or 0
    days_after = days_left - 1
    max_daily = cfg.max_reasonable_daily

    elapsed, inside = window_elapsed(cfg, local)
    projected = so_far / elapsed if elapsed else None
    best = completed + max(so_far, max_daily) + max_daily * days_after
    secured = completed + so_far >= floor
    week_total = completed + so_far
    goal_left = max(0, goal - week_total)

    if secured or so_far >= needed * elapsed * PACE_FACTOR:
        pace = "OK"
    elif best < floor:
        pace = "OUT_OF_REACH"
    elif floor - completed - projected > max_daily * days_after:
        pace = "PUSH"
    else:
        pace = "NUDGE"

    as_of = data_as_of(conn, today)
    age_hours = None if as_of is None else (now - as_of).total_seconds() / 3600
    data_stale = age_hours is None or age_hours > STALE_DATA_HOURS
    has_today = today_steps is not None and as_of is not None and as_of.astimezone(cfg.tz).date() == today

    # What today's DONE is measured against.
    if not floor_p["met"]:
        share_of, share = "floor", needed
    elif not goal_p["met"]:
        share_of, share = "goal", goal_p["needed_today"]
    else:
        share_of, share = None, 0

    sent = [r[0] for r in conn.execute(
        "SELECT level FROM nudge_log WHERE date = ? ORDER BY sent_at", (today.isoformat(),))]
    week_start, week_end = week_bounds(today, cfg.week_start)
    week_complete_sent = conn.execute(
        "SELECT 1 FROM nudge_log WHERE level = 'WEEK_COMPLETE' AND date BETWEEN ? AND ?",
        (week_start.isoformat(), week_end.isoformat())).fetchone() is not None

    if share_of is None:
        level = "WEEK_COMPLETE"
    elif today_steps is not None and so_far >= share:
        level = "DONE"
    elif (not has_today or (data_stale and pace != "OK")) and not RECAP_LEVELS & set(sent):
        level = "RECAP"
    else:
        level = pace

    # Out of reach: aim for the best achievable day, not the impossible share.
    aim = max_daily if level == "OUT_OF_REACH" else needed
    gap = max(0, aim - so_far)
    cadence, walks = walking_cadence(conn)
    minutes = math.ceil(gap / cadence)
    missing = ""
    if steps["missing_dates"]:
        missing = f" (No data for {', '.join(f'{date.fromisoformat(x):%a}' for x in steps['missing_dates'])}.)"

    message = None
    if level == "WEEK_COMPLETE":
        message = WEEK_COMPLETE.format(completed=f"{completed:,}", goal=fmt_k(goal))
    elif level == "DONE":
        message = DONE.format(target=share_of, so_far=f"{so_far:,}", week_total=f"{week_total:,}") + (
            GOAL_LEFT.format(goal=fmt_k(goal), goal_left=f"{round_up_10(goal_left):,}") if goal_left
            else GOAL_REACHED.format(goal=fmt_k(goal)))
    elif level == "RECAP":
        message = RECAP.format(
            sync=_recap_sync(as_of, local, today_steps if has_today else None),
            week=_week_sentence(completed, week["days_elapsed"]), shares=_shares(floor_p, goal_p)) + missing
    elif level != "OK":
        message = _template(level, today, gap).format(
            gap=f"{round_up_10(gap):,}", minutes=math.ceil(minutes / 5) * 5, floor=fmt_k(floor),
            so_far=f"{so_far:,}", needed=f"{round_up_10(needed):,}", best=f"{best:,}") + missing
        if data_stale:
            message += " (no synced data)" if as_of is None else f" (as of {_sync_time(as_of, local)} sync)"

    reason = _suppress_reason(level, sent, week_complete_sent, inside) if message else None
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
            "weekly_goal": goal,
            "completed": completed,
            "missing_dates": steps["missing_dates"],
            "days_left": days_left,
            "today_so_far": today_steps,
            "week_total": week_total,
            "floor_needed_today": needed,
            "goal_needed_today": goal_p["needed_today"],
            "share_of": share_of,
            "share_today": share,
            "goal_remaining": goal_left,
            "floor_secured": secured,
            "window_elapsed": round(elapsed, 3),
            "pace_threshold": math.ceil(needed * elapsed * PACE_FACTOR),
            "pace_level": pace,
            "projected_today": None if projected is None else round(projected),
            "max_reasonable_daily": max_daily,
            "best_achievable_total": best,
            "steps_to_go_today": gap,
            "walking_minutes": minutes,
            "cadence_spm": cadence,
            "cadence_walks": walks,  # 0 = default cadence
            "data_as_of": as_of and as_of.astimezone(cfg.tz).isoformat(timespec="seconds"),
            "data_age_hours": None if age_hours is None else round(age_hours, 1),
            "data_stale": data_stale,
            "has_today_data": has_today,
        },
    }


def run_nudge(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None,
              dry_run: bool = False) -> dict:
    """Evaluate and, unless dry_run, record the run in nudge_runs and any message in nudge_log."""
    now = now or datetime.now(timezone.utc)
    if dry_run:
        return evaluate(conn, cfg, now)
    # Lock before reading nudge_log so overlapping runs can't both send.
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        result = evaluate(conn, cfg, now)
        day = date.fromisoformat(result["date"])
        if result["send"]:
            db.log_nudge(conn, now, day, result["level"], result["message"])
        n = result["numbers"]
        as_of = n["data_as_of"] and datetime.fromisoformat(n["data_as_of"])
        db.log_nudge_run(conn, now, day, result["level"], n["today_so_far"], n["share_today"],
                         as_of, result["send"], result["suppressed_reason"])
    return result

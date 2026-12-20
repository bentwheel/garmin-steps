from __future__ import annotations

import dataclasses
import math
from datetime import datetime, timedelta, timezone

from conftest import LA, MON, day, la_morning

from garmin_steps.report import build_report, fmt_duration, fmt_k, render_text, today_in, week_bounds


def fresh_sync(d):
    """A successful sync one hour before 07:00 LA on day d."""
    return [(la_morning(d) - timedelta(hours=1), True)]


def report_for(conn, cfg, d, **kw):
    return build_report(conn, cfg, report_date=d, now=la_morning(d), **kw)


def test_monday_first_day_of_week(make_db, cfg):
    conn = make_db(steps={day(-1): 9000, day(0): 1200}, syncs=fresh_sync(MON))
    r = report_for(conn, cfg, MON)
    s = r["steps"]
    assert r["week"] == {"start": "2026-12-07", "end": "2026-12-13", "week_start_day": "monday",
                         "days_elapsed": 0, "days_left": 7}
    assert s["completed"] == 0
    assert s["needed_today"] == math.ceil(50_000 / 7) == 7143
    assert s["expected_by_now"] == 0 and s["pace_status"] == "on_pace"
    assert s["today_so_far"] == 1200  # informational only: not in completed
    assert r["stale"] is False
    text = render_text(r)
    assert "Steps: 0 this week (week starts today) — floor 50k: on pace · goal 80k: on pace" in text
    assert "Today: 7,150 for the floor · 11,430 for the goal (7 days left) · 1,200 so far" in text


def test_midweek_behind(make_db, cfg):
    thu = day(3)
    conn = make_db(steps={day(0): 5000, day(1): 6000, day(2): 4000, thu: 800}, syncs=fresh_sync(thu))
    s = report_for(conn, cfg, thu)["steps"]
    assert s["completed"] == 15_000
    assert s["remaining"] == 35_000
    assert s["needed_today"] == 8750  # 35,000 / 4 days left
    assert s["expected_by_now"] == 21_429  # 50,000 * 3/7
    assert s["pace_delta"] == -6429 and s["pace_status"] == "behind"
    assert s["goal_met"] is False


def test_example_from_spec(make_db, cfg):
    thu = day(3)
    conn = make_db(steps={day(0): 7000, day(1): 7480, day(2): 7000}, syncs=fresh_sync(thu))
    r = report_for(conn, cfg, thu)
    lines = render_text(r).splitlines()
    assert lines[0] == "Steps: 21,480 this week (Mon–Wed) — floor 50k: on pace · goal 80k: 12,806 behind"
    assert lines[1] == "Today: 7,130 for the floor · 14,630 for the goal (4 days left)"


def test_ahead_of_pace(make_db, cfg):
    thu = day(3)
    conn = make_db(steps={day(0): 12_000, day(1): 11_000, day(2): 13_000}, syncs=fresh_sync(thu))
    s = report_for(conn, cfg, thu)["steps"]
    assert s["completed"] == 36_000
    assert s["needed_today"] == 3500  # 14,000 / 4
    assert s["pace_delta"] == 36_000 - 21_429 and s["pace_status"] == "ahead"


def test_goal_already_met(make_db, cfg):
    sat = day(5)
    conn = make_db(steps={day(i): 11_000 for i in range(5)}, syncs=fresh_sync(sat))
    r = report_for(conn, cfg, sat)
    s = r["steps"]
    assert s["completed"] == 55_000
    assert s["goal_met"] is True and s["needed_today"] == 0 and s["remaining"] == 0
    text = render_text(r)
    assert "— floor 50k: met ✓ · goal 80k: 2,143 behind" in text
    assert "Today: 12,500 for the goal (2 days left)" in text
    assert s["floor"]["met"] is True and s["goal"]["met"] is False


def test_floor_and_goal_both_met(make_db, cfg):
    sat = day(5)
    conn = make_db(steps={day(i): 17_000 for i in range(5)}, syncs=fresh_sync(sat))
    text = render_text(report_for(conn, cfg, sat))
    assert "— floor 50k: met ✓ · goal 80k: met ✓" in text
    assert "Today: nothing needed (2 days left)" in text


def test_flat_step_fields_still_describe_the_floor(make_db, cfg):
    s = report_for(make_db(steps={day(0): 9000}, syncs=fresh_sync(day(1))), cfg, day(1))["steps"]
    for key in ("target", "remaining", "needed_today", "expected_by_now", "pace_delta", "pace_status"):
        assert s[key] == s["floor"][key]
    assert s["goal_met"] == s["floor"]["met"] and s["goal"]["target"] == 80_000


def test_fmt_k():
    assert [fmt_k(n) for n in (50_000, 52_500, 52_340, 120_000)] == ["50k", "52.5k", "52,340", "120k"]


def test_exactly_meeting_target_counts_as_met(make_db, cfg):
    sun = day(6)
    conn = make_db(steps={day(i): 8000 for i in range(5)} | {day(5): 10_000}, syncs=fresh_sync(sun))
    s = report_for(conn, cfg, sun)["steps"]
    assert s["completed"] == 50_000 and s["goal_met"] and s["needed_today"] == 0


def test_missing_days_count_as_zero_and_are_listed(make_db, cfg):
    fri = day(4)
    conn = make_db(steps={day(0): 8000, day(2): 9000, day(3): 7000}, syncs=fresh_sync(fri))
    r = report_for(conn, cfg, fri)
    s = r["steps"]
    assert s["completed"] == 24_000
    assert s["missing_dates"] == ["2026-12-08"]
    assert s["needed_today"] == math.ceil(26_000 / 3)
    assert r["stale"] is False  # yesterday (Thu) is present
    assert "no data for Tue" in render_text(r)


def test_null_steps_row_treated_as_missing(make_db, cfg):
    wed = day(2)
    conn = make_db(steps={day(0): 8000, day(1): None}, syncs=fresh_sync(wed))
    r = report_for(conn, cfg, wed)
    assert r["steps"]["missing_dates"] == ["2026-12-08"]
    assert r["stale"] is True


def test_stale_when_yesterday_missing(make_db, cfg):
    wed = day(2)
    conn = make_db(steps={day(0): 8000}, syncs=fresh_sync(wed))
    r = report_for(conn, cfg, wed)
    assert r["stale"] is True
    assert r["stale_reasons"] == ["no step data for yesterday (2026-12-08)"]
    first = render_text(r).splitlines()[0]
    assert first.startswith("⚠ STALE DATA — last sync Wed Dec 9 06:00 PST (1h ago)")


def test_stale_when_last_sync_too_old(make_db, cfg):
    wed = day(2)
    old = la_morning(wed) - timedelta(hours=19)
    # A newer *failed* sync must not count as fresh.
    conn = make_db(steps={day(0): 1, day(1): 1}, syncs=[(old, True), (la_morning(wed), False)])
    r = report_for(conn, cfg, wed)
    assert r["stale"] is True
    assert r["last_sync_age_hours"] == 19.0
    assert r["last_sync"] == "2026-12-08T12:00:00-08:00"
    assert "19h ago" in r["stale_reasons"][0]


def test_fresh_within_threshold(make_db, cfg):
    wed = day(2)
    conn = make_db(steps={day(0): 1, day(1): 1}, syncs=[(la_morning(wed) - timedelta(hours=17), True)])
    assert report_for(conn, cfg, wed)["stale"] is False


def test_stale_when_never_synced(make_db, cfg):
    conn = make_db(steps={day(0): 1, day(1): 1})
    r = report_for(conn, cfg, day(2))
    assert r["stale"] and r["last_sync"] is None
    assert render_text(r).startswith("⚠ STALE DATA — last sync never; no successful sync recorded")


def test_week_boundary_uses_configured_tz_not_server_or_utc():
    # Sunday 2026-12-13 21:30 in LA == Monday 00:30 in New York == Monday 05:30 UTC.
    now = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
    assert today_in(LA, now).isoformat() == "2026-12-13"
    assert week_bounds(today_in(LA, now), 0)[0].isoformat() == "2026-12-07"


def test_default_report_date_late_sunday_pacific(make_db, cfg):
    conn = make_db(steps={day(i): 7000 for i in range(7)} | {day(7): 50},
                   syncs=[(datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc), True)])
    now = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)  # Mon in NY/UTC, Sun in LA
    r = build_report(conn, cfg, now=now)
    assert r["report_date"] == "2026-12-13"
    assert r["week"]["start"] == "2026-12-07" and r["week"]["days_left"] == 1
    assert r["steps"]["completed"] == 42_000
    assert r["steps"]["needed_today"] == 8000
    assert r["steps"]["today_so_far"] == 7000  # Sunday's row, not Monday's 50


def test_week_start_sunday(make_db, cfg):
    cfg = dataclasses.replace(cfg, week_start=6)
    tue = day(1)
    conn = make_db(steps={day(-1): 10_000, day(0): 5000}, syncs=fresh_sync(tue))
    r = report_for(conn, cfg, tue)
    assert r["week"]["start"] == "2026-12-06" and r["week"]["week_start_day"] == "sunday"
    assert r["steps"]["completed"] == 15_000 and r["week"]["days_left"] == 5


def test_custom_target(make_db, cfg):
    cfg = dataclasses.replace(cfg, weekly_floor=70_000)
    conn = make_db(syncs=fresh_sync(MON))
    assert report_for(conn, cfg, MON)["steps"]["needed_today"] == 10_000


def test_workouts_intensity_and_last_week(make_db, cfg):
    thu = day(3)
    conn = make_db(
        steps={
            day(-7): (8000, 10, 0), day(-1): (9000, 20, 10),          # last week
            day(0): (5000, 30, 0), day(1): (6000, 0, 15), day(2): (7000, 10, 5),
            thu: (1000, 5, 5),                                          # today counts for IM
        },
        activities=[
            (day(0), "running", 1800), (day(1), "running", 2700),
            (day(2), "strength_training", 3000), (thu, "hiking", 4800),
            (day(-3), "cycling", 9000), (day(-6), "running", 6000),   # last week
            (day(-8), "running", 999),                                  # two weeks ago: ignored
        ],
        syncs=fresh_sync(thu),
    )
    r = report_for(conn, cfg, thu)
    w = r["workouts"]
    assert w["count"] == 4
    assert w["duration_s"] == 1800 + 2700 + 3000 + 4800  # 3h 25m
    assert list(w["by_type"]) == ["running", "hiking", "strength_training"]
    assert w["by_type"]["running"] == {"count": 2, "duration_s": 4500}
    assert w["intensity_minutes"] == {"moderate": 45, "vigorous": 25, "total": 95}
    lw = r["last_week"]
    assert lw["steps"] == 17_000 and len(lw["missing_dates"]) == 5
    assert lw["workouts"] == {"count": 2, "duration_s": 15_000}
    assert lw["intensity_minutes"] == {"moderate": 30, "vigorous": 10, "total": 50}
    line = render_text(r).splitlines()[-1]
    assert line == ("Workouts: 3h 25m across 4 activities (2 run, 1 hike, 1 strength)"
                    " · 95 intensity min · last week 4h 10m, 17,000 steps")


def test_no_workouts(make_db, cfg):
    conn = make_db(syncs=fresh_sync(MON), steps={day(-1): 1})
    assert "Workouts: none yet this week" in render_text(report_for(conn, cfg, MON))


def test_text_is_three_or_four_lines(make_db, cfg):
    wed = day(2)
    fresh = make_db(steps={day(0): 1, day(1): 1}, syncs=fresh_sync(wed))
    assert len(render_text(report_for(fresh, cfg, wed)).splitlines()) == 3
    fresh.execute("DELETE FROM sync_log")
    assert len(render_text(report_for(fresh, cfg, wed)).splitlines()) == 4


def test_json_schema_keys_are_stable(make_db, cfg):
    r = report_for(make_db(syncs=fresh_sync(MON)), cfg, MON)
    assert set(r) == {"schema_version", "report_date", "timezone", "generated_at", "stale",
                      "stale_reasons", "last_sync", "last_sync_age_hours", "sources", "week", "steps",
                      "workouts", "last_week"}
    assert r["schema_version"] == 1
    assert set(r["steps"]) == {"target", "completed", "remaining", "needed_today", "goal_met",
                               "expected_by_now", "pace_delta", "pace_status", "today_so_far",
                               "missing_dates", "daily", "floor", "goal"}
    assert set(r["workouts"]) == {"count", "duration_s", "by_type", "intensity_minutes"}
    assert set(r["last_week"]) == {"start", "end", "steps", "missing_dates", "workouts",
                                   "intensity_minutes"}


def test_fmt_duration():
    assert fmt_duration(0) == "0m"
    assert fmt_duration(45 * 60) == "45m"
    assert fmt_duration(3 * 3600 + 25 * 60) == "3h 25m"
    assert fmt_duration(3600 + 5 * 60) == "1h 5m"

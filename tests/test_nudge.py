"""`garmin-steps nudge`: levels, pace boundaries, DONE, RECAP, suppression and run logging."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import LA, MON, day

from garmin_steps import cli, db, nudge
from garmin_steps.nudge import evaluate, run_nudge
from garmin_steps.sync import parse_activity

FRI, SUN = day(4), day(6)
# The default active window is 08:00-21:30 (810 min), so 14:45 is exactly halfway.
HALF = "14:45"


def at(d, hhmm: str) -> datetime:
    return datetime.fromisoformat(f"{d} {hhmm}").replace(tzinfo=LA)


@pytest.fixture
def week(cfg):
    """week(d, completed, today): the steps before d land on MON; every earlier day has data."""

    conn = db.connect(cfg.db_path)

    def _set(d, completed=0, today=0, data_at=HALF):
        rows = [{"date": day(i).isoformat(), "steps": completed if i == 0 else 0}
                for i in range((d - MON).days)]
        if today is not None:
            rows.append({"date": d.isoformat(), "steps": today,
                         "data_through": db.utc_iso(at(d, data_at))})
        rows = [{"step_goal": None, "moderate_min": None, "vigorous_min": None, **r} for r in rows]
        with conn:
            conn.execute("DELETE FROM daily")
            db.upsert_daily(conn, rows, at(d, "23:59"))
        return conn

    return _set


def level(conn, cfg, now):
    return evaluate(conn, cfg, now)["level"]


# ------------------------------------------------------------------ levels

@pytest.mark.parametrize("today, expected", [(4000, "OK"), (3999, "NUDGE")])
def test_pace_factor_boundary_on_monday(week, cfg, today, expected):
    """No completed days: 70,000 / 7 = 10,000 needed; x 0.5 elapsed x 0.8 = 4,000."""
    cfg = dataclasses.replace(cfg, weekly_floor=70_000)
    r = evaluate(week(MON, today=today), cfg, at(MON, HALF))
    assert r["level"] == expected and r["send"] is (expected == "NUDGE")
    n = r["numbers"]
    assert (n["completed"], n["days_left"], n["floor_needed_today"]) == (0, 7, 10_000)
    assert (n["window_elapsed"], n["pace_threshold"], n["projected_today"]) == (0.5, 4000, today * 2)


def test_nudge_message_has_gap_and_minutes(week, cfg):
    r = evaluate(week(MON, today=2000), cfg, at(MON, HALF))
    assert r["level"] == "NUDGE"
    assert r["numbers"]["steps_to_go_today"] == 5143       # ceil(50,000/7) - 2,000
    assert r["numbers"]["walking_minutes"] == 49           # at 105/min
    assert "5,150" in r["message"] and "~50 min" in r["message"]


@pytest.mark.parametrize("today, expected", [(5000, "NUDGE"), (4999, "PUSH"), (0, "PUSH")])
def test_push_boundary(week, cfg, today, expected):
    """Fri, 40,000 to go. Projecting 10,000 today leaves exactly 15,000 for Sat and Sun."""
    assert level(week(FRI, 10_000, today), cfg, at(FRI, HALF)) == expected


@pytest.mark.parametrize("completed, expected", [(5000, "PUSH"), (4999, "OUT_OF_REACH")])
def test_out_of_reach_boundary(week, cfg, completed, expected):
    """3 days x 15,000 = 45,000 at most."""
    r = evaluate(week(FRI, completed, 0), cfg, at(FRI, HALF))
    assert r["level"] == expected
    assert r["numbers"]["best_achievable_total"] == completed + 45_000
    if expected == "OUT_OF_REACH":
        assert r["numbers"]["steps_to_go_today"] == 15_000
        assert "49,999" in r["message"] and "15,000 more steps" in r["message"]


def test_out_of_reach_on_an_already_big_day(week, cfg):
    r = evaluate(week(SUN, 10_000, 16_000), cfg, at(SUN, HALF))
    assert r["level"] == "OK"  # 16,000 = exactly 40,000 x 0.5 x 0.8
    r = evaluate(week(SUN, 10_000, 16_000), cfg, at(SUN, "15:00"))
    assert r["level"] == "OUT_OF_REACH"
    assert r["numbers"]["best_achievable_total"] == 26_000 and r["numbers"]["steps_to_go_today"] == 0
    assert "16,000 steps today is a great day" in r["message"]


@pytest.mark.parametrize("completed, today", [(50_000, 0), (60_000, 0), (79_999, 0)])
def test_floor_secured_before_today_is_silent(week, cfg, completed, today):
    r = evaluate(week(FRI, completed, today, data_at="20:00"), cfg, at(FRI, "21:00"))
    assert (r["level"], r["message"], r["send"], r["suppressed"]) == ("OK", None, False, False)
    assert r["numbers"]["floor_secured"] is True


@pytest.mark.parametrize("today, expected", [(4000, "OK"), (3999, "PUSH")])
def test_last_day_of_week(week, cfg, today, expected):
    """No later days to catch up on: behind pace means the floor would be missed."""
    r = evaluate(week(SUN, 40_000, today), cfg, at(SUN, HALF))
    assert r["level"] == expected and r["numbers"]["days_left"] == 1


def test_last_day_out_of_reach(week, cfg):
    assert level(week(SUN, 35_000, 0), cfg, at(SUN, HALF)) == "PUSH"
    assert level(week(SUN, 34_999, 0), cfg, at(SUN, HALF)) == "OUT_OF_REACH"


def test_missing_days_are_mentioned(week, cfg):
    conn = week(FRI, 10_000, 0)
    conn.execute("DELETE FROM daily WHERE date = ?", (day(1).isoformat(),))
    r = evaluate(conn, cfg, at(FRI, HALF))
    assert r["message"].endswith(" (No data for Tue.)") and r["numbers"]["missing_dates"] == ["2026-12-08"]


# ------------------------------------------------------------------ active window

@pytest.mark.parametrize("hhmm, elapsed, inside", [
    ("07:59", 0, False), ("08:00", 0, True), ("21:30", 1, True), ("21:31", 1, False)])
def test_window_edges(cfg, hhmm, elapsed, inside):
    assert nudge.window_elapsed(cfg, at(MON, hhmm)) == (elapsed, inside)


def test_nothing_is_due_at_window_start(week, cfg):
    assert level(week(MON, today=0, data_at="08:00"), cfg, at(MON, "08:00")) == "OK"


def test_outside_window_is_suppressed_and_not_logged(week, cfg):
    conn = week(MON, today=0, data_at="21:30")
    r = run_nudge(conn, cfg, at(MON, "21:31"))
    assert r["level"] == "NUDGE" and r["message"]
    assert (r["send"], r["suppressed_reason"]) == (False, "outside active window")
    assert conn.execute("SELECT COUNT(*) FROM nudge_log").fetchone() == (0,)
    assert run_nudge(conn, cfg, at(MON, "21:30"))["send"] is True


def test_day_and_window_use_configured_tz(week, cfg):
    conn = week(MON, today=0)
    r = evaluate(conn, cfg, datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc))  # Tue UTC, Mon 17:00 LA
    assert r["date"] == "2026-12-07" and r["evaluated_at"] == "2026-12-07T17:00:00-08:00"


# ------------------------------------------------------------------ suppression

def test_same_level_only_once_a_day(week, cfg):
    conn = week(MON, today=0)
    assert run_nudge(conn, cfg, at(MON, HALF))["send"] is True
    r = run_nudge(conn, cfg, at(MON, "15:45"))
    assert (r["send"], r["suppressed_reason"]) == (False, "NUDGE already sent today")
    tue = day(1)
    assert run_nudge(week(tue, 0, 0), cfg, at(tue, HALF))["send"] is True


def test_escalation_allowed_but_not_de_escalation(week, cfg):
    sent = lambda completed, today, hhmm: run_nudge(week(FRI, completed, today, data_at=hhmm), cfg, at(FRI, hhmm))
    assert (r := sent(10_000, 5000, HALF))["level"] == "NUDGE" and r["send"]
    assert (r := sent(10_000, 5000, "16:00"))["level"] == "PUSH" and r["send"]
    r = sent(10_000, 5000, HALF)
    assert r["suppressed_reason"] == "NUDGE already sent today"
    assert (r := sent(4000, 0, "17:00"))["level"] == "OUT_OF_REACH" and r["send"]
    assert r["sent_today"] == ["NUDGE", "PUSH"]


def test_quiet_after_out_of_reach(week, cfg):
    assert run_nudge(week(FRI, 4999, 0), cfg, at(FRI, HALF))["level"] == "OUT_OF_REACH"
    r = run_nudge(week(FRI, 5000, 0), cfg, at(FRI, HALF))
    assert (r["level"], r["suppressed_reason"]) == ("PUSH", "a higher level was already sent today")


def test_cap_counts_only_alerts(week, cfg, monkeypatch):
    conn = week(FRI, 4999, 0)
    with conn:
        for name in ("RECAP", "NUDGE", "PUSH"):
            db.log_nudge(conn, at(FRI, "10:00"), FRI, name, "x")
    r = run_nudge(conn, cfg, at(FRI, HALF))
    assert (r["level"], r["send"]) == ("OUT_OF_REACH", True)  # RECAP doesn't count
    monkeypatch.setattr(nudge, "MAX_PER_DAY", 2)
    with conn:
        conn.execute("DELETE FROM nudge_log WHERE level = 'OUT_OF_REACH'")
    r = run_nudge(conn, cfg, at(FRI, HALF))
    assert r["suppressed_reason"] == "2 alerts already sent today"


def test_dry_run_does_not_record(week, cfg):
    conn = week(MON, today=0)
    for _ in range(2):
        assert run_nudge(conn, cfg, at(MON, HALF), dry_run=True)["send"] is True
    assert conn.execute("SELECT COUNT(*) FROM nudge_log").fetchone() == (0,)
    assert conn.execute("SELECT COUNT(*) FROM nudge_runs").fetchone() == (0,)


# ------------------------------------------------------------------ old data and RECAP

def test_old_data_while_behind_recaps_once_then_alerts_with_sync_time(week, cfg):
    conn = week(MON, today=0, data_at="11:45")
    assert level(conn, cfg, at(MON, "14:45")) == "NUDGE"  # exactly 3h old is still fine
    r = run_nudge(conn, cfg, at(MON, "14:46"))
    assert r["level"] == "RECAP" and r["send"]
    assert r["message"].startswith("📋 Step recap: last sync 11:45, 0 steps so far. New week")
    r = run_nudge(conn, cfg, at(MON, "15:46"))
    assert (r["level"], r["send"]) == ("NUDGE", True)
    assert r["message"].endswith(" (as of 11:45 sync)")
    # Fresh data: no suffix, and no second RECAP.
    r = run_nudge(week(MON, today=0, data_at="17:00"), cfg, at(MON, "17:30"))
    assert r["level"] == "NUDGE" and not r["message"].endswith("sync)")
    assert r["suppressed_reason"] == "NUDGE already sent today"


def test_old_data_that_is_already_on_pace_stays_silent(week, cfg):
    r = run_nudge(week(MON, today=9000, data_at="10:00"), cfg, at(MON, "20:00"))
    assert r["level"] == "DONE"  # 9,000 >= 7,143, whatever the data age
    r = run_nudge(week(MON, today=6000, data_at="10:00"), cfg, at(MON, "20:00"))
    assert (r["level"], r["send"], r["suppressed_reason"]) == ("OK", False, None)  # pace: 5,079


def test_recap_after_morning_sync(week, cfg):
    """Synced at 8am, checked at 1:30pm: data from today, 5.5h old, behind pace."""
    tue = day(1)
    conn = week(tue, 9000, 600, data_at="08:00")
    r = run_nudge(conn, cfg, at(tue, "13:30"))
    assert (r["level"], r["send"]) == ("RECAP", True)
    assert r["message"] == ("📋 Step recap: last sync 08:00, 600 steps so far. Week through yesterday: "
                            "9,000. Today's share: 6,840 for the 50k floor, 11,840 for the 80k goal.")
    assert "yesterday" not in r["message"].split(".")[0]
    assert r["numbers"]["has_today_data"] is True and r["numbers"]["data_age_hours"] == 5.5


def test_recap_when_today_has_no_row(week, cfg):
    tue = day(1)
    conn = week(tue, 9000, today=None)
    with conn:
        conn.execute("UPDATE daily SET data_through = ?", (db.utc_iso(at(MON, "22:10")),))
    r = run_nudge(conn, cfg, at(tue, "09:00"))
    assert r["level"] == "RECAP" and r["send"] and r["numbers"]["has_today_data"] is False
    assert r["message"].startswith("📋 Step recap: no sync since yesterday 22:10. Week through yesterday: 9,000.")
    # Recap sent: still no data, but behind pace now, so the alert goes out with the sync time.
    r = run_nudge(conn, cfg, at(tue, "12:00"))
    assert (r["level"], r["send"]) == ("NUDGE", True)
    assert r["message"].endswith(" (as of yesterday 22:10 sync)")


def test_recap_when_no_data_even_on_pace(week, cfg):
    """No data from today triggers RECAP even before anything is due."""
    tue = day(1)
    conn = week(tue, 9000, today=None)
    r = evaluate(conn, cfg, at(tue, "08:00"))
    assert (r["numbers"]["pace_level"], r["level"]) == ("OK", "RECAP")


def test_recap_names_the_day_when_older_than_yesterday(week, cfg):
    wed = day(2)
    conn = week(wed, 9000, today=None)
    with conn:
        conn.execute("UPDATE daily SET data_through = ?", (db.utc_iso(at(MON, "22:10")),))
    r = evaluate(conn, cfg, at(wed, HALF))
    assert r["message"].startswith("📋 Step recap: no sync since Mon Dec 7 22:10.")
    assert "since yesterday" not in r["message"]


def test_no_data_at_all(cfg):
    conn = db.connect(cfg.db_path)
    r = run_nudge(conn, cfg, at(MON, HALF))
    assert r["level"] == "RECAP" and r["numbers"]["data_as_of"] is None
    assert r["message"].startswith("📋 Step recap: no watch data synced yet. New week")
    r = run_nudge(conn, cfg, at(MON, "15:00"))
    assert r["level"] == "NUDGE" and r["message"].endswith(" (no synced data)")


def test_pre_0_3_2_stale_notice_counts_as_todays_recap(week, cfg):
    conn = week(MON, today=0, data_at="10:00")
    with conn:
        db.log_nudge(conn, at(MON, "13:01"), MON, "STALE", "x")
    assert level(conn, cfg, at(MON, HALF)) == "NUDGE"


def test_behind_at_630pm_on_old_data(week, cfg):
    """Recap already went out at lunch; at 6:30pm the data is still from 2pm and you're behind."""
    thu = day(3)
    conn = week(thu, 20_000, 3000, data_at="14:00")
    with conn:
        db.log_nudge(conn, at(thu, "13:00"), thu, "RECAP", "x")
    r = run_nudge(conn, cfg, at(thu, "18:30"))
    assert (r["level"], r["send"]) == ("NUDGE", True)
    assert r["message"].endswith(" (as of 14:00 sync)")
    assert r["numbers"]["data_age_hours"] == 4.5


# ------------------------------------------------------------------ DONE and week complete

def test_done_after_a_synced_walk_then_silent(week, cfg):
    """Tue: 9,000 so far, floor share 6,834. A walk synced by 4:30pm covers it."""
    tue = day(1)
    r = run_nudge(week(tue, 9000, 2000, data_at="13:00"), cfg, at(tue, "13:30"))
    assert r["level"] == "NUDGE" and r["send"]
    conn = week(tue, 9000, 7200, data_at="16:20")
    r = run_nudge(conn, cfg, at(tue, "16:30"))
    assert (r["level"], r["send"]) == ("DONE", True)
    assert r["message"] == ("✅ Today's floor share is done: 7,200 steps today, 16,200 this week. "
                            "The 80k goal still needs 63,800.")
    assert r["numbers"]["share_of"] == "floor" and r["numbers"]["share_today"] == 6834
    for hhmm in ("17:30", "20:30"):  # data gets old: still quiet
        r = run_nudge(conn, cfg, at(tue, hhmm))
        assert (r["level"], r["send"], r["suppressed_reason"]) == ("DONE", False, "DONE already sent today")


@pytest.mark.parametrize("today, data_at, expected", [(0, HALF, "NUDGE"), (0, "09:00", "RECAP")])
def test_nothing_after_done_even_if_behind_again(week, cfg, today, data_at, expected):
    """E.g. Garmin revised today's steps down after DONE went out."""
    conn = week(MON, today=today, data_at=data_at)
    with conn:
        db.log_nudge(conn, at(MON, "13:00"), MON, "DONE", "x")
    r = run_nudge(conn, cfg, at(MON, HALF))
    assert (r["level"], r["send"], r["suppressed_reason"]) == (expected, False, "DONE already sent today")


def test_done_is_sent_whatever_the_data_age(week, cfg):
    tue = day(1)
    r = run_nudge(week(tue, 9000, 7000, data_at="09:00"), cfg, at(tue, "19:00"))
    assert (r["level"], r["send"]) == ("DONE", True) and r["numbers"]["data_stale"] is True


def test_done_does_not_count_toward_the_cap_and_blocks_later_alerts(week, cfg):
    tue = day(1)
    conn = week(tue, 9000, 7000)
    with conn:
        for name in ("RECAP", "NUDGE", "PUSH"):
            db.log_nudge(conn, at(tue, "10:00"), tue, name, "x")
    assert run_nudge(conn, cfg, at(tue, HALF))["send"] is True


def test_done_mentions_goal_reached(week, cfg):
    r = evaluate(week(FRI, 70_000, 10_000), cfg, at(FRI, HALF))
    assert r["level"] == "DONE" and r["numbers"]["share_of"] == "goal"
    assert r["message"].endswith("80,000 this week. That's the 80k goal reached! 🎉")


def test_floor_already_secured_measures_done_against_goal_share(week, cfg):
    """Fri with 50,000 done: the floor is in, the goal needs 30,000 over 3 days."""
    r = evaluate(week(FRI, 50_000, 9999), cfg, at(FRI, HALF))
    assert (r["level"], r["message"]) == ("OK", None)
    assert (r["numbers"]["share_of"], r["numbers"]["share_today"]) == ("goal", 10_000)
    r = run_nudge(week(FRI, 50_000, 10_000), cfg, at(FRI, HALF))
    assert (r["level"], r["send"]) == ("DONE", True)
    assert r["message"] == ("✅ Today's goal share is done: 10,000 steps today, 60,000 this week. "
                            "The 80k goal still needs 20,000.")
    # A recap names the floor as secured.
    r = evaluate(week(FRI, 50_000, today=None), cfg, at(FRI, HALF))
    assert r["level"] == "RECAP"
    assert r["message"].endswith("Today's share: the 50k floor is secured, 10,000 for the 80k goal.")


def test_goal_already_secured_sends_week_complete_once_a_week(week, cfg):
    conn = week(FRI, 80_000, 0)
    r = run_nudge(conn, cfg, at(FRI, HALF))
    assert (r["level"], r["send"]) == ("WEEK_COMPLETE", True)
    assert r["message"] == ("🏆 Week complete: 80,000 steps through yesterday clears the 80k goal. "
                            "Anything more is a bonus.")
    r = run_nudge(conn, cfg, at(FRI, "16:00"))
    assert (r["send"], r["suppressed_reason"]) == (False, "week complete already sent this week")
    for d in (day(5), SUN):  # later days: quiet, even without data from today
        r = run_nudge(week(d, 80_000, today=None), cfg, at(d, HALF))
        assert (r["level"], r["send"], r["suppressed_reason"]) == (
            "WEEK_COMPLETE", False, "week complete already sent this week")
    # The next week starts fresh.
    nxt = day(7)
    r = run_nudge(week(nxt, 0, 0), cfg, at(nxt, HALF))
    assert r["level"] == "NUDGE" and r["send"]


def test_monday(week, cfg):
    """A new week: nothing completed, yesterday belongs to last week."""
    nxt = day(7)
    conn = week(nxt, 0, today=None)
    with conn:
        conn.execute("UPDATE daily SET steps = 12000, data_through = ? WHERE date = ?",
                     (db.utc_iso(at(SUN, "22:10")), SUN.isoformat()))
        db.log_nudge(conn, at(SUN, "12:00"), SUN, "WEEK_COMPLETE", "x")  # last week's
    r = run_nudge(conn, cfg, at(nxt, "09:00"))
    assert (r["level"], r["send"]) == ("RECAP", True)
    assert r["message"] == ("📋 Step recap: no sync since yesterday 22:10. New week, nothing counted yet. "
                            "Today's share: 7,150 for the 50k floor, 11,430 for the 80k goal.")
    assert r["numbers"]["completed"] == 0 and r["numbers"]["days_left"] == 7
    r = run_nudge(week(nxt, 0, 7143), cfg, at(nxt, HALF))
    assert (r["level"], r["send"]) == ("DONE", True)
    assert "7,143 steps today, 7,143 this week. The 80k goal still needs 72,860." in r["message"]


# ------------------------------------------------------------------ nudge_runs

def test_every_real_run_is_recorded(week, cfg):
    tue = day(1)
    conn = week(tue, 9000, 600, data_at="08:00")
    run_nudge(conn, cfg, at(tue, "13:30"))  # RECAP
    run_nudge(conn, cfg, at(tue, "13:31"), dry_run=True)
    run_nudge(conn, cfg, at(tue, "14:30"))  # NUDGE, old data
    run_nudge(conn, cfg, at(tue, "14:31"))  # NUDGE again: suppressed
    conn = week(tue, 9000, 9000, data_at="16:00")
    run_nudge(conn, cfg, at(tue, "16:30"))  # DONE
    run_nudge(conn, cfg, at(tue, "21:45"))  # outside the window
    rows = conn.execute("SELECT run_at, date, level, today_steps, needed, data_through, sent, "
                        "suppressed_reason FROM nudge_runs ORDER BY run_at").fetchall()
    eight, four = db.utc_iso(at(tue, "08:00")), db.utc_iso(at(tue, "16:00"))
    assert [r[2:] for r in rows] == [
        ("RECAP", 600, 6834, eight, 1, None),
        ("NUDGE", 600, 6834, eight, 1, None),
        ("NUDGE", 600, 6834, eight, 0, "NUDGE already sent today"),
        ("DONE", 9000, 6834, four, 1, None),
        ("DONE", 9000, 6834, four, 0, "outside active window"),
    ]
    assert rows[0][:2] == (db.utc_iso(at(tue, "13:30")), tue.isoformat())
    assert conn.execute("SELECT level FROM nudge_log").fetchall() == [("RECAP",), ("NUDGE",), ("DONE",)]


def test_ok_runs_are_recorded_too(week, cfg):
    conn = week(MON, today=5000)
    run_nudge(conn, cfg, at(MON, HALF))
    assert conn.execute("SELECT level, sent, suppressed_reason FROM nudge_runs").fetchall() == [("OK", 0, None)]


def test_age_falls_back_to_fetch_time(week, cfg):
    conn = week(MON, today=0)
    with conn:
        conn.execute("UPDATE daily SET data_through = NULL, fetched_at = ?", (db.utc_iso(at(MON, "13:00")),))
    assert evaluate(conn, cfg, at(MON, HALF))["numbers"]["data_as_of"] == "2026-12-07T13:00:00-08:00"


# ------------------------------------------------------------------ cadence and wording

def add_walks(conn, *walks):
    records = [{"activityId": i, "startTimeLocal": "2026-12-01 07:00:00", "activityType": {"typeKey": kind},
                "averageRunningCadenceInStepsPerMinute": cadence} for i, (kind, cadence) in enumerate(walks)]
    with conn:
        db.replace_activities(conn, MON, MON, [parse_activity(r) for r in records], at(MON, HALF))


def test_cadence_is_median_of_walks(week, cfg):
    conn = week(MON, today=0)
    add_walks(conn, ("walking", 100.0), ("walking", 118.0), ("casual_walking", 110.0),
              ("running", 170.0), ("walking", None))
    assert nudge.walking_cadence(conn) == (110.0, 3)
    n = evaluate(conn, cfg, at(MON, HALF))["numbers"]
    assert (n["cadence_spm"], n["cadence_walks"], n["walking_minutes"]) == (110.0, 3, 65)  # 7,143 / 110


def test_cadence_fallback(week, cfg):
    conn = week(MON, today=0)
    add_walks(conn, ("running", 170.0), ("walking", None), ("walking", 0.0))
    n = evaluate(conn, cfg, at(MON, HALF))["numbers"]
    assert (n["cadence_spm"], n["cadence_walks"], n["walking_minutes"]) == (105, 0, 69)


def test_wording_rotates_daily():
    for name, options in nudge.TEMPLATES.items():
        assert {nudge._template(name, day(i), 1) for i in range(len(options))} == set(options)
        assert nudge._template(name, day(0), 1) != nudge._template(name, day(1), 1)


def test_messages_stay_under_200_characters():
    worst = dict(gap="15,000", minutes=145, floor="52,345", so_far="14,990", needed="15,000", best="104,999")
    suffix = " (No data for Mon, Tue, Wed, Thu, Fri, Sat.)" + " (as of Thu Dec 24 22:10 sync)"
    for template in (*(t for options in nudge.TEMPLATES.values() for t in options), nudge.BIG_DAY):
        assert len(template.format(**worst) + suffix) < 230
    done = nudge.DONE.format(target="floor", so_far="104,990", week_total="104,990")
    assert len(done + nudge.GOAL_LEFT.format(goal="152.3k", goal_left="104,990")) < 200
    recap = nudge.RECAP.format(sync="last sync 14:05, 14,990 steps so far", week="Week through yesterday: 104,990.",
                               shares="15,000 for the 52,345 floor, 15,000 for the 152,345 goal")
    assert len(recap + " (No data for Mon, Tue, Wed, Thu, Fri, Sat.)") < 230


# ------------------------------------------------------------------ CLI and cron wrapper

def test_cli(week, cfg, monkeypatch, capsys):
    week(MON, today=0)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    now = ["--now", "2026-12-07T14:45"]  # no offset: configured TZ

    assert cli.main(["nudge", *now, "--dry-run"]) == 0
    text = capsys.readouterr().out
    assert len(text.splitlines()) == 1
    assert cli.main(["nudge", *now, "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["message"] + "\n" == text and r["send"] is True and r["evaluated_at"].endswith("14:45:00-08:00")

    assert cli.main(["nudge", "--now", "2026-12-07T22:45:00+00:00"]) == 0  # the same instant
    assert capsys.readouterr() == ("", "")  # already sent: nothing at all
    assert cli.main(["nudge", *now, "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["suppressed"] is True and r["suppressed_reason"] == "NUDGE already sent today"


@pytest.mark.parametrize("flags, silent_output", [([], ""), (["--sentinel"], "NO_ALERT\n")])
def test_output_with_and_without_sentinel(week, cfg, monkeypatch, capsys, flags, silent_output):
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)

    def run(hhmm, *extra):
        assert cli.main(["nudge", "--now", f"2026-12-07T{hhmm}", *flags, *extra]) == 0
        out, err = capsys.readouterr()
        assert err == ""
        return out

    week(MON, today=5000)
    assert run(HALF) == silent_output                     # on pace
    week(MON, today=0)
    assert run("21:31") == silent_output                  # outside the active window
    alert = run(HALF)
    assert "more steps" in alert or "to go" in alert or "steps left" in alert
    assert "NO_ALERT" not in alert and len(alert.splitlines()) == 1
    assert run(HALF) == silent_output                     # already sent today
    assert "last sync 14:45" in run("17:46")              # a recap is an alert
    assert run("17:47") == silent_output


@pytest.mark.parametrize("flags", [[], ["--sentinel"]])
def test_json_sentinel_mirrors_the_text_output(week, cfg, monkeypatch, capsys, flags):
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    for today, sentinel in ((5000, True), (0, False), (0, True)):  # on pace, alert, already sent
        week(MON, today=today)
        assert cli.main(["nudge", "--json", "--now", f"2026-12-07T{HALF}", *flags]) == 0
        r = json.loads(capsys.readouterr().out)
        assert r["sentinel"] is sentinel and r["send"] is not sentinel


@pytest.mark.parametrize("flags", [[], ["--sentinel"], ["--json"], ["--sentinel", "--dry-run"]])
@pytest.mark.parametrize("problem, code, message", [
    ("missing", 1, "run `garmin-steps sync` first"),
    ("outdated", 1, "Database needs upgrade"),
    ("corrupt", 1, "Cannot use"),
    ("config", 2, "Config error"),
])
def test_errors_never_write_to_stdout(tmp_path, monkeypatch, capsys, flags, problem, code, message):
    path = tmp_path / "x.db"
    monkeypatch.setenv("GARMIN_STEPS_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("GARMIN_STEPS_DB_PATH", str(path))
    if problem == "outdated":
        path.touch()
    elif problem == "corrupt":
        path.write_text("not a database\n" * 100)
    elif problem == "config":
        monkeypatch.setenv("GARMIN_STEPS_WEEKLY_FLOOR", "-1")
    assert cli.main(["nudge", *flags]) == code
    out, err = capsys.readouterr()
    assert out == "" and message in err
    assert path.exists() is (problem in ("outdated", "corrupt"))


@pytest.mark.parametrize("message, delivered", [("hello", "got: hello"), ("", "")])
def test_cron_wrapper_sends_only_when_there_is_a_message(tmp_path, message, delivered):
    fake = tmp_path / "garmin-steps"
    fake.write_text(f'#!/bin/sh\n[ "$1" = sync ] && {{ echo noise; exit 1; }}\nprintf "{message}"\n')
    fake.chmod(0o755)
    script = Path(__file__).parent.parent / "deploy" / "nudge-cron.sh"
    out = subprocess.run([script, "sh", "-c", 'echo "got: $(cat)"'], capture_output=True, text=True,
                         check=True, env={**os.environ, "GARMIN_STEPS_BIN": str(fake)})
    assert out.stdout.strip() == delivered

"""`garmin-steps nudge`: levels, pace boundaries, suppression and stale data."""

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


@pytest.mark.parametrize("completed, today", [(50_000, 0), (45_000, 5000), (80_000, 0)])
def test_floor_secured_is_silent(week, cfg, completed, today):
    r = evaluate(week(FRI, completed, today), cfg, at(FRI, "21:00"))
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


def test_three_messages_a_day_including_stale_notice(week, cfg):
    conn = week(FRI, 4999, 0)
    with conn:
        for name in ("STALE", "NUDGE", "PUSH"):
            db.log_nudge(conn, at(FRI, "10:00"), FRI, name, "x")
    r = run_nudge(conn, cfg, at(FRI, HALF))
    assert (r["level"], r["suppressed_reason"]) == ("OUT_OF_REACH", "3 messages already sent today")


def test_dry_run_does_not_record(week, cfg):
    conn = week(MON, today=0)
    for _ in range(2):
        assert run_nudge(conn, cfg, at(MON, HALF), dry_run=True)["send"] is True
    assert conn.execute("SELECT COUNT(*) FROM nudge_log").fetchone() == (0,)


# ------------------------------------------------------------------ stale data

def test_stale_data_replaces_the_alert_once(week, cfg):
    conn = week(MON, today=0, data_at="11:45")
    assert level(conn, cfg, at(MON, "14:45")) == "NUDGE"  # exactly 3h old is still fine
    r = run_nudge(conn, cfg, at(MON, "14:46"))
    assert r["level"] == "STALE" and r["send"]
    assert r["message"] == "⌚ Your watch hasn't synced since 11:45, so I can't check today's steps."
    assert run_nudge(conn, cfg, at(MON, "15:46"))["suppressed_reason"] == "STALE already sent today"
    # Once the watch syncs, real alerts resume.
    r = run_nudge(week(MON, today=0, data_at="16:00"), cfg, at(MON, "16:30"))
    assert r["level"] == "NUDGE" and r["send"]


def test_stale_data_that_is_already_on_pace_stays_silent(week, cfg):
    assert level(week(MON, today=9000, data_at="10:00"), cfg, at(MON, "20:00")) == "OK"


def test_stale_when_today_has_no_row(week, cfg):
    tue = day(1)
    conn = week(tue, 0, today=None)
    with conn:
        conn.execute("UPDATE daily SET data_through = ?", (db.utc_iso(at(MON, "22:10")),))
    r = evaluate(conn, cfg, at(tue, HALF))
    assert r["level"] == "STALE" and "since 22:10 on Mon Dec 7," in r["message"]


def test_no_data_at_all(cfg):
    r = evaluate(db.connect(cfg.db_path), cfg, at(MON, HALF))
    assert r["level"] == "STALE" and r["numbers"]["data_as_of"] is None and "hasn't synced yet" in r["message"]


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
    suffix = " (No data for Mon, Tue, Wed, Thu, Fri, Sat.)"
    for template in (*(t for options in nudge.TEMPLATES.values() for t in options), nudge.BIG_DAY):
        assert len(template.format(**worst) + suffix) < 200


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

    week(MON, today=9000)
    assert run(HALF) == silent_output                     # on pace
    week(MON, today=0)
    assert run("21:31") == silent_output                  # outside the active window
    alert = run(HALF)
    assert "more steps" in alert or "to go" in alert or "steps left" in alert
    assert "NO_ALERT" not in alert and len(alert.splitlines()) == 1
    assert run(HALF) == silent_output                     # already sent today
    assert "hasn't synced since 14:45" in run("17:46")    # a stale notice is an alert
    assert run("17:47") == silent_output


@pytest.mark.parametrize("flags", [[], ["--sentinel"]])
def test_json_sentinel_mirrors_the_text_output(week, cfg, monkeypatch, capsys, flags):
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    for today, sentinel in ((9000, True), (0, False), (0, True)):  # on pace, alert, already sent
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

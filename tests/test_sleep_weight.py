"""Sleep, weight, migrations and --section filtering."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import LA, day, la_morning
from garminconnect import GarminConnectConnectionError, GarminConnectTooManyRequestsError

from garmin_steps import cli, db, garmin
from garmin_steps.report import build_sleep, build_weight, compose_report, render_text
from garmin_steps.sync import SLEEP_PACING_S, parse_daily, parse_sleep, parse_weigh_in, run_sync

FIXTURES = Path(__file__).parent / "fixtures"
THU = day(3)  # 2026-12-10, week Mon 12-07 .. Sun 12-13
NOW = la_morning(THU)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


# ------------------------------------------------------------------ parsing

def test_parse_sleep_fixture():
    assert parse_sleep(fixture("daily_sleep"), LA) == {
        "date": "2026-12-10",
        "sleep_start_local": "2026-12-09 23:38:00",
        "sleep_end_local": "2026-12-10 07:02:00",
        "total_s": 25920, "deep_s": 4800, "light_s": 15420, "rem_s": 5700, "awake_s": 1620,
        "sleep_score": 78, "avg_overnight_hrv": 48.0, "hrv_status": "BALANCED",
    }


def test_parse_sleep_empty_night_is_none():
    assert parse_sleep(fixture("daily_sleep_empty"), LA) is None
    assert parse_sleep(None, LA) is None


def test_parse_sleep_fallbacks():
    resp = fixture("daily_sleep")
    dto = resp["dailySleepDTO"]
    del dto["sleepStartTimestampLocal"], dto["sleepEndTimestampLocal"]
    del resp["avgOvernightHrv"], resp["hrvStatus"]
    row = parse_sleep(resp, LA)
    # GMT converted into the configured TZ gives the same wall-clock times.
    assert (row["sleep_start_local"], row["sleep_end_local"]) == ("2026-12-09 23:38:00", "2026-12-10 07:02:00")
    assert row["avg_overnight_hrv"] is None and row["hrv_status"] is None


def test_parse_weigh_ins_fixture():
    rows = [parse_weigh_in(r, LA) for r in fixture("weight_snapshot")["dateWeightList"]]
    assert rows[0] == {"sample_pk": 1001, "date": "2026-12-08", "measured_at_local": "2026-12-08 07:05:00",
                       "weight_g": 82735.0, "body_fat_pct": 21.3, "source": "INDEX_SCALE"}
    assert rows[1]["body_fat_pct"] is None and rows[1]["source"] == "MANUAL"
    assert parse_weigh_in({"samplePk": 1, "calendarDate": "2026-12-01"}, LA) is None  # no weight


def test_parse_daily_nested_live_shape():
    """0.2.0 looked for flat keys (totalSteps, ...) and silently stored NULL steps."""
    record = fixture("daily_summaries")["data"][0]
    assert "totalSteps" not in record
    assert parse_daily(record) == {"date": "2026-12-10", "steps": 8123, "step_goal": 7000,
                                   "moderate_min": 12, "vigorous_min": 4, "resting_hr": 54,
                                   "data_through": "2026-12-10T15:00:00+00:00"}


def test_parse_daily_without_metrics():
    row = parse_daily({"calendarDate": "2026-12-10", "movement": {}, "heartRate": None})
    assert row == {"date": "2026-12-10", "steps": None, "step_goal": None,
                   "moderate_min": None, "vigorous_min": None, "resting_hr": None,
                   "data_through": None}


# ------------------------------------------------------------------ sync

class FixtureGarmin:
    """Fake client serving the recorded fixtures."""

    def __init__(self, sleep_error=None, weight_error=None):
        self.calls = []
        self.sleep_error, self.weight_error = sleep_error, weight_error

    def get_daily_summaries(self, start, end):
        self.calls.append(("get_daily_summaries", start, end))
        return fixture("daily_summaries")

    def get_activities_by_date(self, start, end):
        self.calls.append(("get_activities_by_date", start, end))
        return []

    def get_weight_snapshot(self, start, end):
        self.calls.append(("get_weight_snapshot", start, end))
        if self.weight_error:
            raise self.weight_error
        return fixture("weight_snapshot")

    def get_daily_sleep(self, cdate):
        self.calls.append(("get_daily_sleep", cdate))
        if self.sleep_error:
            raise self.sleep_error
        if cdate == "2026-12-10":
            return fixture("daily_sleep")
        empty = fixture("daily_sleep_empty")
        empty["dailySleepDTO"]["calendarDate"] = cdate
        return empty


def q(conn, sql):
    return conn.execute(sql).fetchall()


def test_sync_saves_sleep_weight_and_resting_hr(cfg):
    conn = db.connect(cfg.db_path)
    client, sleeps = FixtureGarmin(), []
    result = run_sync(conn, client, cfg, days=3, now=NOW, sleep=sleeps.append)
    assert not result.partial and result.sleep_nights == 1 and result.weigh_ins == 3
    # Sleep is per-date: exactly the three dates in the window, politely paced.
    assert [c[1] for c in client.calls if c[0] == "get_daily_sleep"] == [
        "2026-12-08", "2026-12-09", "2026-12-10"]
    assert sleeps == [SLEEP_PACING_S, SLEEP_PACING_S]
    assert ("get_weight_snapshot", "2026-12-08", "2026-12-10") in client.calls
    assert q(conn, "SELECT date, total_s, sleep_score FROM sleep") == [("2026-12-10", 25920, 78)]
    assert q(conn, "SELECT sample_pk, weight_g FROM weight ORDER BY 1") == [
        (1001, 82735.0), (1002, 83189.0), (1003, 82554.0)]
    assert q(conn, "SELECT resting_hr FROM daily") == [(54,)]
    assert "3 weigh-ins, 1 nights of sleep" in result.message()

    run_sync(conn, client, cfg, days=3, now=NOW, sleep=sleeps.append)  # idempotent
    assert q(conn, "SELECT COUNT(*) FROM sleep") == [(1,)]
    assert q(conn, "SELECT COUNT(*) FROM weight") == [(3,)]


def test_weigh_in_deleted_on_garmin_is_removed(cfg):
    conn = db.connect(cfg.db_path)
    run_sync(conn, FixtureGarmin(), cfg, days=3, now=NOW, sleep=lambda s: None)
    client = FixtureGarmin()
    snapshot = fixture("weight_snapshot")
    snapshot["dateWeightList"] = snapshot["dateWeightList"][:2]
    client.get_weight_snapshot = lambda start, end: snapshot
    run_sync(conn, client, cfg, days=3, now=NOW, sleep=lambda s: None)
    assert q(conn, "SELECT sample_pk FROM weight ORDER BY 1") == [(1001,), (1002,)]


def test_empty_weight_list_is_a_clean_success(cfg):
    conn = db.connect(cfg.db_path)
    client = FixtureGarmin()
    client.get_weight_snapshot = lambda start, end: fixture("weight_snapshot_empty")
    result = run_sync(conn, client, cfg, days=3, now=NOW, sleep=lambda s: None)
    assert not result.partial and result.weigh_ins == 0
    assert db.source_last_success(conn)["weight"] == NOW
    r = compose_report(conn, cfg, THU, now=NOW)
    assert r["weight"]["latest"] is None
    assert "eight" not in render_text(r)  # no line and no warning


@pytest.mark.parametrize("bad", [None, {}, {"dateWeightList": [{"newShape": 1}]}])
def test_unrecognized_weight_response_fails_and_keeps_stored_weigh_ins(cfg, bad):
    conn = db.connect(cfg.db_path)
    client = FixtureGarmin()
    run_sync(conn, client, cfg, days=3, now=NOW, sleep=lambda s: None)
    client.get_weight_snapshot = lambda start, end: bad
    later = NOW + timedelta(hours=1)
    result = run_sync(conn, client, cfg, days=3, now=later, sleep=lambda s: None)
    assert result.failures == [f for f in result.failures if f.startswith("weight failed: ValueError")] != []
    assert q(conn, "SELECT COUNT(*) FROM weight") == [(3,)]
    assert db.source_last_success(conn) == {"steps": later, "sleep": later, "weight": NOW}


def test_partial_failure_keeps_other_data(cfg, monkeypatch, capsys):
    client = FixtureGarmin(sleep_error=GarminConnectConnectionError("boom"))
    monkeypatch.setattr(garmin, "open_session", lambda tokens_dir: client)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr("garmin_steps.sync.SLEEP_PACING_S", 0)
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(cli, "datetime", FrozenDatetime)
    assert cli.main(["sync", "--days", "3"]) == 0
    assert "partial sync — sleep failed: GarminConnectConnectionError: boom" in capsys.readouterr().err
    conn = db.connect(cfg.db_path)
    assert q(conn, "SELECT COUNT(*) FROM daily") == [(1,)]
    assert q(conn, "SELECT COUNT(*) FROM weight") == [(3,)]
    assert q(conn, "SELECT COUNT(*) FROM sleep") == [(0,)]
    ok, message = q(conn, "SELECT ok, message FROM sync_log")[0]
    assert ok == 1 and "PARTIAL: sleep failed" in message


def test_rate_limit_on_weight_skips_sleep(cfg):
    conn = db.connect(cfg.db_path)
    client = FixtureGarmin(weight_error=GarminConnectTooManyRequestsError("429"))
    result = run_sync(conn, client, cfg, days=3, now=NOW, sleep=lambda s: None)
    assert result.failures[0].startswith("weight failed: rate limited")
    assert result.failures[1] == "sleep skipped after rate limit"
    assert not [c for c in client.calls if c[0] == "get_daily_sleep"]
    assert q(conn, "SELECT COUNT(*) FROM daily") == [(1,)]  # core data still saved


# ------------------------------------------------------------------ migrations

PRE_0_2_SCHEMA = """
CREATE TABLE daily (date TEXT PRIMARY KEY, steps INTEGER, step_goal INTEGER,
    moderate_min INTEGER, vigorous_min INTEGER, fetched_at TEXT NOT NULL);
CREATE TABLE activities (activity_id INTEGER PRIMARY KEY, date TEXT NOT NULL, type TEXT, name TEXT,
    start_local TEXT, duration_s REAL, distance_m REAL, calories REAL, fetched_at TEXT NOT NULL);
CREATE INDEX activities_date ON activities(date);
CREATE TABLE sync_log (run_at TEXT NOT NULL, ok INTEGER NOT NULL, message TEXT);
INSERT INTO daily VALUES ('2026-12-08', 9000, 7000, 10, 5, '2026-12-09T13:00:00+00:00');
INSERT INTO activities VALUES (7, '2026-12-08', 'running', 'Run', '2026-12-08 07:00:00',
    1800, 5000, 300, '2026-12-09T13:00:00+00:00');
INSERT INTO sync_log VALUES ('2026-12-09T13:00:00+00:00', 1, 'synced');
"""


def test_pre_0_2_db_upgrades_and_keeps_data(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(PRE_0_2_SCHEMA)
    old.close()

    conn = db.connect(path)
    assert db.schema_version(conn) == db.SCHEMA_VERSION == 5
    assert q(conn, "SELECT date, steps, resting_hr FROM daily") == [("2026-12-08", 9000, None)]
    assert q(conn, "SELECT activity_id, type FROM activities") == [(7, "running")]
    assert q(conn, "SELECT ok, message FROM sync_log") == [(1, "synced")]
    assert q(conn, "SELECT COUNT(*) FROM sleep") == [(0,)]
    assert q(conn, "SELECT COUNT(*) FROM weight") == [(0,)]
    assert db.migrate(conn) == []  # idempotent
    conn.close()
    assert db.schema_version(db.connect(path)) == 5


def test_fresh_db_is_current(tmp_path):
    assert db.migrate(sqlite3.connect(tmp_path / "new.db")) == [1, 2, 3, 4, 5]


def test_report_refuses_old_db_until_sync_migrates_it(cfg, monkeypatch, capsys):
    old = sqlite3.connect(cfg.db_path)
    old.executescript(PRE_0_2_SCHEMA)
    old.close()
    before = cfg.db_path.read_bytes()
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    assert cli.main(["report"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and err == "Database needs upgrade — run `garmin-steps sync`\n"
    assert cfg.db_path.read_bytes() == before

    assert cli.main(["sync"]) == cli.EXIT_AUTH  # no tokens, but the schema is migrated first
    capsys.readouterr()
    assert cli.main(["report", "--date", "2026-12-09", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["steps"]["completed"] == 9000 and r["sleep"]["last_night"] is None


def test_migration_3_seeds_sources_from_sync_log(tmp_path, monkeypatch):
    conn = sqlite3.connect(tmp_path / "v2.db")
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:2])
        assert db.migrate(conn) == [1, 2]
    t = [NOW - timedelta(days=n) for n in (4, 3, 2, 1)]
    base = "synced a..b: 10 daily rows, 2 activities"
    db.log_sync(conn, t[0], True, base + ", 1 weigh-ins, 9 nights of sleep")
    db.log_sync(conn, t[1], True, base + ", 1 weigh-ins; PARTIAL: sleep failed: X: y")
    db.log_sync(conn, t[2], True, base + "; PARTIAL: weight failed: X: y; sleep failed: X: y")
    db.log_sync(conn, t[3], False, "auth expired: z")
    assert db.migrate(conn) == [3, 4, 5]
    assert db.source_last_success(conn) == {"steps": t[2], "sleep": t[0], "weight": t[1]}


def test_readonly_connection_cannot_write(tmp_path):
    path = tmp_path / "odd #name?.db"  # characters that are special in a URI
    db.connect(path).close()
    conn = db.connect_existing(path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.log_sync(conn, NOW, True, "x")


def test_report_on_unreadable_db(cfg, monkeypatch, capsys):
    cfg.db_path.write_text("this is not a database, just a text file\n" * 50)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    assert cli.main(["report"]) == 1
    assert capsys.readouterr().err.startswith("Cannot use ")


# ------------------------------------------------------------------ per-source freshness

def synced(conn, **hours_ago):
    with conn:
        for source, h in hours_ago.items():
            db.record_source_success(conn, source, NOW - timedelta(hours=h))


def test_failing_source_warns_without_making_steps_stale(make_db, cfg):
    conn = make_db(steps={day(i): 7000 for i in range(4)}, syncs=[(NOW, True)])
    synced(conn, sleep=48)
    r = compose_report(conn, cfg, THU, now=NOW)
    assert r["stale"] is False
    assert r["sources"] == {
        "steps": {"last_success": "2026-12-10T07:00:00-08:00", "last_success_age_hours": 0.0,
                  "failing": False},
        "sleep": {"last_success": "2026-12-08T07:00:00-08:00", "last_success_age_hours": 48.0,
                  "failing": True},
        "weight": {"last_success": "2026-12-10T07:00:00-08:00", "last_success_age_hours": 0.0,
                   "failing": False}}
    lines = render_text(r).splitlines()
    assert lines[0] == "⚠ Sleep sync failing since Dec 8"
    assert lines[1].startswith("Steps:")
    # Still visible when the sleep section itself isn't requested.
    r = compose_report(conn, cfg, THU, now=NOW, sections=("steps",))
    assert render_text(r).splitlines()[0] == "⚠ Sleep sync failing since Dec 8"


def test_source_threshold_is_36_hours(make_db, cfg):
    conn = make_db(syncs=[(NOW, True)])
    synced(conn, sleep=36, weight=36.02)
    sources = compose_report(conn, cfg, THU, now=NOW)["sources"]
    assert (sources["sleep"]["failing"], sources["weight"]["failing"]) == (False, True)


def test_never_synced_source_is_reported(cfg):
    conn = db.connect(cfg.db_path)
    run_sync(conn, FixtureGarmin(sleep_error=GarminConnectConnectionError("boom")), cfg, days=3,
             now=NOW, sleep=lambda s: None)
    r = compose_report(conn, cfg, THU, now=NOW)
    assert r["sources"]["sleep"] == {"last_success": None, "last_success_age_hours": None, "failing": True}
    assert "⚠ Sleep sync has never succeeded" in render_text(r).splitlines()


def test_failed_source_keeps_its_previous_last_success(cfg):
    conn = db.connect(cfg.db_path)
    run_sync(conn, FixtureGarmin(), cfg, days=1, now=NOW, sleep=lambda s: None)
    later = NOW + timedelta(days=2)
    client = FixtureGarmin(weight_error=GarminConnectTooManyRequestsError("429"))
    run_sync(conn, client, cfg, days=1, now=later, sleep=lambda s: None)  # sleep is skipped
    assert db.source_last_success(conn) == {"steps": later, "sleep": NOW, "weight": NOW}


# ------------------------------------------------------------------ sleep report

def add_sleep(conn, nights: dict[date, int], score: int | None = 80):
    rows = [{"date": d.isoformat(), "sleep_start_local": f"{d - timedelta(days=1)} 23:00:00",
             "sleep_end_local": f"{d} 07:00:00", "total_s": total, "deep_s": None, "light_s": None,
             "rem_s": None, "awake_s": None, "sleep_score": score, "avg_overnight_hrv": None,
             "hrv_status": None} for d, total in nights.items()]
    with conn:
        db.upsert_sleep(conn, rows, NOW)


H = 3600


def test_sleep_last_night_full_line(make_db, cfg):
    conn = make_db()
    with conn:
        db.upsert_sleep(conn, [parse_sleep(fixture("daily_sleep"), LA)], NOW)
    sl = build_sleep(conn, cfg, THU)
    assert sl["last_night"]["total_s"] == 25920 and sl["last_night"]["hrv_status"] == "BALANCED"
    lines = render_text({"stale": False, "sleep": sl}).splitlines()
    assert lines[0] == ("Sleep: 7h 12m last night (11:38p–7:02a), score 78 · deep 1h 20m, REM 1h 35m, "
                        "light 4h 17m, awake 27m · HRV balanced (48 ms)")
    assert lines[1] == "Sleep week: avg 7h 12m, score 78 · 48m short of 8h/night over 1 night"


def test_sleep_line_shows_resting_hr(cfg):
    conn = db.connect(cfg.db_path)
    run_sync(conn, FixtureGarmin(), cfg, days=3, now=NOW, sleep=lambda s: None)
    sl = build_sleep(conn, cfg, THU)
    assert sl["last_night"]["resting_hr"] == 54
    assert render_text({"stale": False, "sleep": sl}).splitlines()[0].endswith(
        " · HRV balanced (48 ms) · RHR 54")
    with conn:
        conn.execute("UPDATE daily SET resting_hr = NULL")
    assert "RHR" not in render_text({"stale": False, "sleep": build_sleep(conn, cfg, THU)})


def test_sleep_missing_last_night_is_not_stale(make_db, cfg):
    conn = make_db(steps={day(i): 7000 for i in range(4)}, syncs=[(NOW - timedelta(hours=1), True)])
    add_sleep(conn, {day(0): 7 * H, day(1): 7 * H, day(2): 8 * H})
    r = compose_report(conn, cfg, THU, now=NOW)
    assert r["stale"] is False
    assert r["sleep"]["last_night"] is None
    text = render_text(r)
    assert "Sleep: last night's sleep not synced yet" in text
    assert "Sleep week: avg 7h 20m, score 80 · 2h 0m short of 8h/night over 3 nights" in text
    assert not text.startswith("⚠")


def test_sleep_partial_week_vs_last_week(make_db, cfg):
    conn = make_db()
    add_sleep(conn, {day(1): 7 * H, THU: int(6.5 * H)})             # Tue + Thu only
    add_sleep(conn, {day(-6): 8 * H, day(-3): 7 * H}, score=70)    # last week
    sl = build_sleep(conn, cfg, THU)
    assert sl["this_week"] | {} == {"start": "2026-12-07", "end": "2026-12-10", "nights": 2,
                                    "avg_total_s": int(6.75 * H), "avg_score": 80,
                                    "sleep_debt_s": int(2.5 * H)}
    assert sl["last_week"]["nights"] == 2 and sl["last_week"]["avg_total_s"] == int(7.5 * H)
    line = render_text({"stale": False, "sleep": sl}).splitlines()[1]
    assert line == ("Sleep week: avg 6h 45m, score 80 (last wk 7h 30m, score 70) · "
                    "2h 30m short of 8h/night over 2 nights")


def test_sleep_surplus_and_custom_target(make_db, cfg):
    conn = make_db()
    add_sleep(conn, {day(0): 9 * H, day(1): 9 * H, day(2): 9 * H})
    sl = build_sleep(conn, cfg, THU)
    assert sl["this_week"]["sleep_debt_s"] == -3 * H
    assert "3h 0m ahead of 8h/night over 3 nights" in render_text({"stale": False, "sleep": sl})
    sl = build_sleep(conn, dataclasses.replace(cfg, sleep_target_hours=9), THU)
    assert sl["this_week"]["sleep_debt_s"] == 0
    assert "right at 9h/night over 3 nights" in render_text({"stale": False, "sleep": sl})


def test_no_sleep_data_omits_lines(make_db, cfg):
    sl = build_sleep(make_db(), cfg, THU)
    assert sl["last_night"] is None and sl["this_week"]["nights"] == 0
    assert render_text({"stale": False, "sleep": sl}) == ""


# ------------------------------------------------------------------ weight report

def add_weight(conn, entries: list[tuple[date, str, float]]):
    rows = [{"sample_pk": 5000 + i, "date": d.isoformat(), "measured_at_local": f"{d} {t}:00",
             "weight_g": g, "body_fat_pct": None, "source": "INDEX_SCALE"}
            for i, (d, t, g) in enumerate(entries)]
    with conn:
        db.replace_weight(conn, date(2000, 1, 1), date(2000, 1, 1), rows, NOW)


def test_weight_no_data(make_db, cfg):
    wt = build_weight(make_db(), cfg, THU)
    assert wt["latest"] is None and wt["lapsed"] is True and wt["vs_30_days"] is None
    assert wt["last_7_days"]["weigh_ins"] == 0 and wt["last_7_days"]["avg"] is None
    assert render_text({"stale": False, "weight": wt}) == ""


def test_weight_multiple_weigh_ins_per_day_use_daily_means(make_db, cfg):
    conn = make_db()
    add_weight(conn, [(day(1), "07:05", 82735), (day(1), "21:40", 83189), (THU, "06:50", 82554),
                      (day(-5), "07:00", 83500),            # prior week
                      (THU - timedelta(days=30), "07:00", 84000)])
    wt = build_weight(conn, cfg, THU)
    assert wt["latest"] == {"date": "2026-12-10", "measured_at_local": "2026-12-10 06:50:00",
                            "weight_g": 82554, "weight": 182.0, "body_fat_pct": None, "days_ago": 0}
    l7 = wt["last_7_days"]
    assert (l7["weigh_ins"], l7["days_with_weigh_ins"], l7["avg_g"], l7["avg"]) == (3, 2, 82758, 182.5)
    assert wt["change_vs_prior_week"] == -1.6
    assert wt["vs_30_days"] == {"reference_date": "2026-11-10", "reference": 185.2, "change": -3.2}
    assert render_text({"stale": False, "weight": wt}) == (
        "Weight: 182.0 lb (today) · 7-day avg 182.5 over 2 days, down 1.6 vs prior week, "
        "down 3.2 vs 30 days ago")


def test_weight_kg(make_db, cfg):
    conn = make_db()
    add_weight(conn, [(day(1), "07:05", 82735), (day(1), "21:40", 83189), (THU, "06:50", 82554),
                      (day(-5), "07:00", 83500)])
    wt = build_weight(conn, dataclasses.replace(cfg, weight_unit="kg"), THU)
    assert (wt["unit"], wt["latest"]["weight"], wt["last_7_days"]["avg"]) == ("kg", 82.6, 82.8)
    assert wt["change_vs_prior_week"] == -0.7
    assert render_text({"stale": False, "weight": wt}).startswith("Weight: 82.6 kg (today)")


def test_weight_sparse_never_interpolates(make_db, cfg):
    conn = make_db()
    # D-32 and D-28 are both 2 days from D-30: the earlier one wins. Nothing in the
    # last-7/prior-7 windows except the latest, so no week-over-week change.
    add_weight(conn, [(THU - timedelta(days=32), "07:00", 84000), (THU - timedelta(days=28), "07:00", 83000),
                      (THU - timedelta(days=2), "07:00", 82735)])
    wt = build_weight(conn, cfg, THU)
    assert wt["latest"]["days_ago"] == 2 and wt["lapsed"] is False
    assert wt["prior_7_days"]["weigh_ins"] == 0 and wt["change_vs_prior_week"] is None
    assert wt["vs_30_days"]["reference_date"] == "2026-11-08"
    assert render_text({"stale": False, "weight": wt}) == (
        "Weight: 182.4 lb (2 days ago) · 7-day avg 182.4 over 1 day, down 2.8 vs 30 days ago")


def test_weight_reference_outside_window_is_omitted(make_db, cfg):
    conn = make_db()
    add_weight(conn, [(THU - timedelta(days=34), "07:00", 84000), (THU - timedelta(days=1), "07:00", 82735)])
    wt = build_weight(conn, cfg, THU)
    assert wt["vs_30_days"] is None
    assert render_text({"stale": False, "weight": wt}) == (
        "Weight: 182.4 lb (yesterday) · 7-day avg 182.4 over 1 day")


def test_weight_lapsed_14_days(make_db, cfg):
    conn = make_db()
    add_weight(conn, [(THU - timedelta(days=20), "07:00", 82735), (THU + timedelta(days=1), "07:00", 1)])
    wt = build_weight(conn, cfg, THU)  # the future weigh-in (after D) is ignored
    assert wt["lapsed"] is True and wt["latest"]["days_ago"] == 20
    assert render_text({"stale": False, "weight": wt}) == "Weight: no weigh-in in 20 days (last 182.4 lb on Nov 20)"


# ------------------------------------------------------------------ composition / --section

def test_compose_default_has_all_sections_and_keeps_existing_keys(make_db, cfg):
    r = compose_report(make_db(), cfg, THU, now=NOW)
    assert {"steps", "workouts", "last_week", "sleep", "weight", "week", "stale"} <= set(r)
    assert r["sections"] == ["steps", "workouts", "sleep", "weight"]
    assert r["schema_version"] == 1


def test_section_filtering(make_db, cfg):
    conn = make_db(syncs=[(NOW, True)], steps={day(2): 1})
    add_sleep(conn, {THU: 7 * H})
    r = compose_report(conn, cfg, THU, now=NOW, sections=("sleep",))
    assert "steps" not in r and "workouts" not in r and "last_week" not in r and "weight" not in r
    assert render_text(r).splitlines()[0].startswith("Sleep: 7h 0m last night")
    r = compose_report(conn, cfg, THU, now=NOW, sections=("workouts",))
    assert "last_week" in r and render_text(r).startswith("Workouts:")


def test_cli_section_flag(make_db, cfg, monkeypatch, capsys):
    make_db(syncs=[(datetime.now(timezone.utc), True)])
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    assert cli.main(["report", "--json", "--section", "weight, steps"]) == 0
    assert json.loads(capsys.readouterr().out)["sections"] == ["steps", "weight"]
    with pytest.raises(SystemExit) as e:
        cli.main(["report", "--section", "steps,mood"])
    assert e.value.code == 2


def test_migration_already_applied_by_another_process(tmp_path, monkeypatch):
    path = tmp_path / "race.db"
    old = sqlite3.connect(path)
    old.executescript(PRE_0_2_SCHEMA)
    old.close()
    a, b = sqlite3.connect(path), sqlite3.connect(path)
    assert db.migrate(a) == [1, 2, 3, 4, 5]
    # b read the version before a finished: simulate that stale read.
    monkeypatch.setattr(db, "schema_version", lambda conn: 0)
    assert db.migrate(b) == []  # re-checked under the lock: no duplicate ALTER TABLE

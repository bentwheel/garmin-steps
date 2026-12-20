"""Sync tests against a fake Garmin client (no network)."""

from __future__ import annotations

import os
import stat
from datetime import date, datetime, timezone

import pytest
from conftest import la_morning
from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError

from garmin_steps import cli, db, garmin
from garmin_steps.garmin import AuthExpired, RateLimited
from garmin_steps.sync import run_sync

NOW = la_morning(date(2026, 12, 9))  # Wed 07:00 PT; days=3 -> 12-07..12-09


def summary(d, steps, goal=7000, mod=10, vig=5):
    return {"calendarDate": d, "movement": {"steps": {"value": steps, "goal": goal}},
            "intensityMinutes": {"goal": 150, "moderate": mod, "vigorous": vig},
            "otherField": "ignored"}


def activity(aid, start_local, type_key="running", duration=1800.5):
    return {"activityId": aid, "activityName": f"Run {aid}", "startTimeLocal": start_local,
            "activityType": {"typeId": 1, "typeKey": type_key}, "duration": duration,
            "distance": 5000.0, "calories": 300.0}


class FakeGarmin:
    def __init__(self, summaries=None, activities=None, errors=None):
        self.summaries = summaries or []
        self.activities = activities or []
        self.errors = list(errors or [])  # raised (in order) before returning data
        self.calls = []

    def _maybe_raise(self):
        if self.errors:
            raise self.errors.pop(0)

    def get_daily_summaries(self, start, end):
        self.calls.append(("get_daily_summaries", start, end))
        self._maybe_raise()
        return {"data": [s for s in self.summaries if start <= s["calendarDate"] <= end]}

    def get_activities_by_date(self, start, end):
        self.calls.append(("get_activities_by_date", start, end))
        self._maybe_raise()
        return [a for a in self.activities if start <= a["startTimeLocal"][:10] <= end]


def rows(conn, sql):
    return conn.execute(sql).fetchall()


def test_sync_writes_rows_for_requested_window(cfg):
    conn = db.connect(cfg.db_path)
    client = FakeGarmin(
        summaries=[summary("2026-12-06", 1), summary("2026-12-07", 8000),
                   summary("2026-12-08", 9000), summary("2026-12-09", 1200)],
        activities=[activity(1, "2026-12-07 06:30:00"), activity(2, "2026-12-09 05:00:00", "hiking")],
    )
    result = run_sync(conn, client, cfg, days=3, now=NOW)
    assert (result.start.isoformat(), result.end.isoformat()) == ("2026-12-07", "2026-12-09")
    assert client.calls == [("get_daily_summaries", "2026-12-07", "2026-12-09"),
                            ("get_activities_by_date", "2026-12-07", "2026-12-09")]
    assert rows(conn, "SELECT date, steps, step_goal, moderate_min, vigorous_min FROM daily") == [
        ("2026-12-07", 8000, 7000, 10, 5), ("2026-12-08", 9000, 7000, 10, 5),
        ("2026-12-09", 1200, 7000, 10, 5)]
    assert rows(conn, "SELECT activity_id, date, type, name, start_local, duration_s FROM activities "
                      "ORDER BY activity_id") == [
        (1, "2026-12-07", "running", "Run 1", "2026-12-07 06:30:00", 1800.5),
        (2, "2026-12-09", "hiking", "Run 2", "2026-12-09 05:00:00", 1800.5)]


def test_sync_window_uses_configured_tz(cfg):
    # 2026-12-10 06:00 UTC is still Wed 12-09 in LA (but Thu in UTC).
    conn = db.connect(cfg.db_path)
    client = FakeGarmin()
    run_sync(conn, client, cfg, days=10, now=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert client.calls[0] == ("get_daily_summaries", "2026-11-30", "2026-12-09")


def test_sync_is_idempotent_and_takes_revisions(cfg):
    conn = db.connect(cfg.db_path)
    client = FakeGarmin(summaries=[summary("2026-12-08", 9000)],
                        activities=[activity(1, "2026-12-08 06:30:00")])
    run_sync(conn, client, cfg, days=3, now=NOW)
    run_sync(conn, client, cfg, days=3, now=NOW)
    assert rows(conn, "SELECT COUNT(*) FROM daily") == [(1,)]
    assert rows(conn, "SELECT COUNT(*) FROM activities") == [(1,)]

    client.summaries = [summary("2026-12-08", 9500)]  # Garmin revised the day upward
    client.activities = [activity(1, "2026-12-08 06:30:00", duration=2000)]
    run_sync(conn, client, cfg, days=3, now=NOW)
    assert rows(conn, "SELECT steps FROM daily") == [(9500,)]
    assert rows(conn, "SELECT duration_s FROM activities") == [(2000,)]


def test_sync_removes_activities_deleted_on_garmin_only_inside_window(cfg):
    conn = db.connect(cfg.db_path)
    client = FakeGarmin(activities=[activity(1, "2026-12-01 06:00:00"),
                                    activity(2, "2026-12-08 06:00:00"),
                                    activity(3, "2026-12-09 06:00:00")])
    run_sync(conn, client, cfg, days=10, now=NOW)
    client.activities = [activity(3, "2026-12-09 06:00:00")]  # #2 deleted, #1 now outside window
    result = run_sync(conn, client, cfg, days=3, now=NOW)
    assert result.removed == 1
    assert rows(conn, "SELECT activity_id FROM activities ORDER BY 1") == [(1,), (3,)]


def test_long_windows_are_chunked(cfg):
    conn = db.connect(cfg.db_path)
    client = FakeGarmin()
    run_sync(conn, client, cfg, days=60, now=NOW)
    summary_calls = [c for c in client.calls if c[0] == "get_daily_summaries"]
    assert summary_calls == [("get_daily_summaries", "2026-10-11", "2026-11-07"),
                             ("get_daily_summaries", "2026-11-08", "2026-12-05"),
                             ("get_daily_summaries", "2026-12-06", "2026-12-09")]


def test_429_backs_off_then_succeeds(cfg):
    conn = db.connect(cfg.db_path)
    sleeps = []
    client = FakeGarmin(summaries=[summary("2026-12-09", 10)],
                        errors=[GarminConnectTooManyRequestsError("429")])
    run_sync(conn, client, cfg, days=1, now=NOW, sleep=sleeps.append)
    assert sleeps == [30]
    assert rows(conn, "SELECT steps FROM daily") == [(10,)]


def test_persistent_429_gives_up_after_bounded_retries(cfg):
    conn = db.connect(cfg.db_path)
    sleeps = []
    client = FakeGarmin(errors=[GarminConnectTooManyRequestsError("429")] * 10)
    with pytest.raises(RateLimited):
        run_sync(conn, client, cfg, days=1, now=NOW, sleep=sleeps.append)
    assert sleeps == list(garmin.BACKOFF_DELAYS)
    assert len(client.calls) == len(garmin.BACKOFF_DELAYS) + 1
    assert rows(conn, "SELECT COUNT(*) FROM daily") == [(0,)]  # nothing half-written


def test_auth_error_during_fetch_is_auth_expired(cfg):
    conn = db.connect(cfg.db_path)
    client = FakeGarmin(errors=[GarminConnectAuthenticationError("401")])
    with pytest.raises(AuthExpired):
        run_sync(conn, client, cfg, days=1, now=NOW, sleep=lambda s: None)
    assert len(client.calls) == 1  # no retries on auth failures


# ------------------------------------------------------------------ CLI level

def test_cli_sync_success_logs_run(cfg, monkeypatch, capsys):
    client = FakeGarmin(summaries=[summary("2026-12-09", 10)])
    monkeypatch.setattr(garmin, "open_session", lambda tokens_dir: client)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    assert cli.main(["sync", "--days", "2"]) == 0
    assert "synced" in capsys.readouterr().out
    conn = db.connect(cfg.db_path)
    assert rows(conn, "SELECT ok, message FROM sync_log")[0][0] == 1


def test_cli_sync_without_tokens_reports_auth_expired(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    assert cli.main(["sync"]) == cli.EXIT_AUTH
    assert capsys.readouterr().err.strip() == "Garmin auth expired — run `garmin-steps login`"
    conn = db.connect(cfg.db_path)
    assert rows(conn, "SELECT ok FROM sync_log") == [(0,)]


def test_open_session_maps_rejected_tokens_to_auth_expired(cfg, monkeypatch):
    import garminconnect

    cfg.tokens_dir.mkdir()
    (cfg.tokens_dir / garmin.TOKEN_FILENAME).write_text("{}")

    class Rejecting:
        def __init__(self, *a, **kw):
            assert not a and "email" not in kw and "password" not in kw  # tokens only
        def login(self, tokenstore):
            raise GarminConnectAuthenticationError("Username and password are required")

    monkeypatch.setattr(garminconnect, "Garmin", Rejecting)
    with pytest.raises(AuthExpired):
        garmin.open_session(cfg.tokens_dir)


def test_interactive_login_saves_tokens_with_0600(cfg, monkeypatch):
    import garminconnect

    seen = {}

    class FakeLoginGarmin:
        def __init__(self, email=None, password=None, prompt_mfa=None, **kw):
            seen.update(email=email, password=password, mfa=prompt_mfa)
        def login(self, tokenstore):
            seen["mfa_code"] = seen["mfa"]()
            path = os.path.join(tokenstore, garmin.TOKEN_FILENAME)
            with open(path, "w") as f:
                f.write("{}")
            os.chmod(path, 0o644)  # simulate a lax write; we must tighten it
        def get_full_name(self):
            return "Test User"

    monkeypatch.setattr(garminconnect, "Garmin", FakeLoginGarmin)
    answers = iter(["me@example.com", "123456"])
    msg = garmin.interactive_login(cfg.tokens_dir, prompt=lambda p: next(answers),
                                   prompt_secret=lambda p: "hunter2")
    assert "Logged in as Test User" in msg
    assert seen["email"] == "me@example.com" and seen["mfa_code"] == "123456"
    token = cfg.tokens_dir / garmin.TOKEN_FILENAME
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert stat.S_IMODE(cfg.tokens_dir.stat().st_mode) == 0o700
    assert "hunter2" not in token.read_text()

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from garmin_steps import cli, db
from garmin_steps.config import ConfigError, load_config


def test_defaults(tmp_path):
    cfg = load_config(tmp_path / "missing.toml", env={})
    assert cfg.weekly_floor == 50_000 and cfg.weekly_goal == 80_000 and cfg.week_start == 0
    assert cfg.tz.key == "America/Los_Angeles" and cfg.stale_hours == 18
    assert cfg.db_path.name == "garmin-steps.db"


def test_file_then_env_precedence(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('db_path = "~/x.db"\nweekly_target = 60000\nweek_start = "sunday"\ntz = "UTC"\n')
    cfg = load_config(path, env={"GARMIN_STEPS_WEEKLY_TARGET": "70000"})
    assert cfg.weekly_floor == 70_000  # env wins
    assert cfg.week_start == 6 and cfg.tz.key == "UTC"
    assert cfg.db_path == Path("~/x.db").expanduser()


@pytest.mark.parametrize("text, env, expected", [
    ("weekly_target = 60000", {}, (60_000, 80_000)),
    ("weekly_target = 90000", {}, (90_000, 90_000)),  # old config above the new default goal
    ("weekly_target = 60000\nweekly_floor = 40000", {}, (40_000, 80_000)),
    ("weekly_floor = 40000", {"WEEKLY_TARGET": "45000"}, (45_000, 80_000)),
    ("", {"WEEKLY_TARGET": "45000", "WEEKLY_FLOOR": "41000", "WEEKLY_GOAL": "70000"}, (41_000, 70_000)),
])
def test_weekly_target_is_read_as_floor(tmp_path, text, env, expected):
    path = tmp_path / "config.toml"
    path.write_text(text + "\n")
    cfg = load_config(path, env={"GARMIN_STEPS_" + k: v for k, v in env.items()})
    assert (cfg.weekly_floor, cfg.weekly_goal) == expected


def test_active_window(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('active_window = "09:15 – 20:00"\nmax_reasonable_daily = 12000\n')
    cfg = load_config(path, env={})
    assert [t.isoformat("minutes") for t in cfg.active_window] == ["09:15", "20:00"]
    assert cfg.max_reasonable_daily == 12_000


def test_config_path_from_env(tmp_path):
    path = tmp_path / "elsewhere.toml"
    path.write_text('tz = "America/New_York"\n')
    assert load_config(env={"GARMIN_STEPS_CONFIG": str(path)}).tz.key == "America/New_York"


@pytest.mark.parametrize("text", ['tz = "Mars/Base"', 'week_start = "funday"',
                                  "weekly_target = -5", "nonsense = 1", "weekly_target = ",
                                  "weekly_floor = 60000\nweekly_goal = 50000", "max_reasonable_daily = 0",
                                  'active_window = "21:00-08:00"', 'active_window = "8am-9pm"'])
def test_bad_config_rejected(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text + "\n")
    with pytest.raises(ConfigError):
        load_config(path, env={})


def test_report_without_db(cfg, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    assert cli.main(["report"]) == 1
    assert "run `garmin-steps sync` first" in capsys.readouterr().err
    assert not cfg.db_path.exists()  # report never creates the DB


def test_report_cli_text_and_json(cfg, monkeypatch, capsys):
    conn = db.connect(cfg.db_path)
    db.log_sync(conn, datetime.now(timezone.utc) - timedelta(hours=1), True, "ok")
    conn.close()
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)

    assert cli.main(["report", "--date", "2026-12-09"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("⚠ STALE DATA")  # no row for yesterday
    assert "Steps: 0 this week (Mon–Tue)" in out

    assert cli.main(["report", "--json", "--date", "2026-12-09"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["report_date"] == "2026-12-09" and data["stale"] is True


def test_bad_date_is_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["report", "--date", "12/09/2026"])
    assert e.value.code == 2

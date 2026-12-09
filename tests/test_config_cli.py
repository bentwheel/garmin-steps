from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from garmin_steps import cli, db
from garmin_steps.config import ConfigError, load_config


def test_defaults(tmp_path):
    cfg = load_config(tmp_path / "missing.toml", env={})
    assert cfg.weekly_target == 50_000 and cfg.week_start == 0
    assert cfg.tz.key == "America/Los_Angeles" and cfg.stale_hours == 18
    assert cfg.db_path.name == "garmin-steps.db"


def test_file_then_env_precedence(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('db_path = "~/x.db"\nweekly_target = 60000\nweek_start = "sunday"\ntz = "UTC"\n')
    cfg = load_config(path, env={"GARMIN_STEPS_WEEKLY_TARGET": "70000"})
    assert cfg.weekly_target == 70_000  # env wins
    assert cfg.week_start == 6 and cfg.tz.key == "UTC"
    assert cfg.db_path == Path("~/x.db").expanduser()


def test_config_path_from_env(tmp_path):
    path = tmp_path / "elsewhere.toml"
    path.write_text('tz = "America/New_York"\n')
    assert load_config(env={"GARMIN_STEPS_CONFIG": str(path)}).tz.key == "America/New_York"


@pytest.mark.parametrize("text", ['tz = "Mars/Base"', 'week_start = "funday"',
                                  "weekly_target = -5", "nonsense = 1", "weekly_target = "])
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
    assert "Steps: 0 / 50,000 this week (Mon–Tue)" in out

    assert cli.main(["report", "--json", "--date", "2026-12-09"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["report_date"] == "2026-12-09" and data["stale"] is True


def test_bad_date_is_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["report", "--date", "12/09/2026"])
    assert e.value.code == 2

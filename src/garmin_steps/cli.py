"""garmin-steps command line.

Exit codes: 0 ok, 1 error, 2 usage/config error, 3 Garmin auth expired, 4 Garmin rate limited.
A partial sync (steps saved, sleep and/or weight failed) exits 0 with a stderr warning.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path

from . import db
from .config import Config, ConfigError, load_config

EXIT_ERROR, EXIT_USAGE, EXIT_AUTH, EXIT_RATE_LIMIT = 1, 2, 3, 4


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def cmd_login(cfg: Config, args: argparse.Namespace) -> int:
    from .garmin import AuthExpired, interactive_login

    try:
        print(interactive_login(cfg.tokens_dir, force=args.force))
    except AuthExpired as e:
        _err(f"Login failed: {e}")
        return EXIT_AUTH
    except Exception as e:  # garminconnect auth/connection/429 errors carry readable messages
        _err(f"Login failed: {e}")
        return EXIT_ERROR
    return 0


def cmd_sync(cfg: Config, args: argparse.Namespace) -> int:
    from .garmin import AUTH_EXPIRED_MSG, AuthExpired, RateLimited, open_session
    from .sync import run_sync

    started = datetime.now(timezone.utc)
    conn = db.connect(cfg.db_path)
    try:
        client = open_session(cfg.tokens_dir)  # one session per run
        result = run_sync(conn, client, cfg, args.days, now=started)
        db.log_sync(conn, started, True, result.message())
    except AuthExpired as e:
        db.log_sync(conn, started, False, f"auth expired: {e}")
        _err(AUTH_EXPIRED_MSG)
        return EXIT_AUTH
    except RateLimited as e:
        db.log_sync(conn, started, False, f"rate limited: {e}")
        _err(f"Garmin is rate limiting us (429); giving up until the next run. {e}")
        return EXIT_RATE_LIMIT
    except Exception as e:
        db.log_sync(conn, started, False, f"{type(e).__name__}: {e}")
        _err(f"Sync failed: {type(e).__name__}: {e}")
        return EXIT_ERROR
    finally:
        conn.close()
    print(result.message())
    if result.partial:
        # Steps/activities are saved and the run counts as successful (ok=1) for
        # staleness; the failed data types are listed in sync_log and here.
        _err("Warning: partial sync — " + "; ".join(result.failures))
    return 0


def _with_db(cfg: Config, use, writable: bool = False):
    """Return use(conn) on the existing database, or None after printing why it can't be used."""
    try:
        with closing(db.connect_existing(cfg.db_path, writable=writable)) as conn:
            return use(conn)
    except FileNotFoundError:
        _err(f"No database at {cfg.db_path} — run `garmin-steps sync` first.")
    except db.SchemaOutdated:
        _err("Database needs upgrade — run `garmin-steps sync`")
    except sqlite3.Error as e:
        _err(f"Cannot use {cfg.db_path}: {e}")
    return None


def cmd_report(cfg: Config, args: argparse.Namespace) -> int:
    from .report import compose_report, render_text

    report = _with_db(cfg, lambda conn: compose_report(
        conn, cfg, report_date=args.date, sections=args.section))
    if report is None:
        return EXIT_ERROR
    print(json.dumps(report, indent=2) if args.json else render_text(report))
    return 0


def cmd_nudge(cfg: Config, args: argparse.Namespace) -> int:
    from .nudge import NO_ALERT, run_nudge

    now = args.now
    if now and now.tzinfo is None:
        now = now.replace(tzinfo=cfg.tz)
    result = _with_db(cfg, lambda conn: run_nudge(conn, cfg, now=now, dry_run=args.dry_run),
                      writable=not args.dry_run)
    if result is None:
        return EXIT_ERROR
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["send"]:
        print(result["message"])
    elif args.sentinel:
        print(NO_ALERT)
    return 0


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from None


def _datetime(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an ISO date and time, got {value!r}") from None


def _sections(value: str) -> tuple[str, ...]:
    from .report import SECTIONS

    names = tuple(dict.fromkeys(x.strip().lower() for x in value.split(",") if x.strip()))
    bad = [x for x in names if x not in SECTIONS]
    if bad or not names:
        raise argparse.ArgumentTypeError(
            f"unknown section(s) {', '.join(bad) or '(none)'}; choose from {','.join(SECTIONS)}")
    return names


def _days(value: str) -> int:
    n = int(value)
    if not 1 <= n <= 365:
        raise argparse.ArgumentTypeError("--days must be between 1 and 365")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="garmin-steps", description=__doc__.splitlines()[0])
    p.add_argument("--config", type=Path, help="config file (default ~/.config/garmin-steps/config.toml)")
    sub = p.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="interactive Garmin login; saves tokens (never the password)")
    login.add_argument("--force", action="store_true", help="discard saved tokens and log in again")
    login.set_defaults(func=cmd_login)

    sync = sub.add_parser("sync", help="fetch recent days from Garmin into the database")
    sync.add_argument("--days", type=_days, default=10, help="how many days back to sync (default 10)")
    sync.set_defaults(func=cmd_sync)

    report = sub.add_parser("report", help="print the weekly step report (offline, from the DB)")
    report.add_argument("--json", action="store_true", help="machine-readable output (see README)")
    report.add_argument("--date", type=_date, help="report date YYYY-MM-DD (default: today in configured TZ)")
    report.add_argument("--section", type=_sections, default=("steps", "workouts", "sleep", "weight"),
                        help="comma-separated: steps,workouts,sleep,weight (default: all)")
    report.set_defaults(func=cmd_report)

    nudge = sub.add_parser("nudge", help="print a step alert, recap or done message when one is due, "
                                         "else nothing (offline; run `sync --days 1` first)")
    nudge.add_argument("--now", type=_datetime, help="evaluate at this ISO time (default: now; "
                                                     "configured TZ unless it has an offset)")
    nudge.add_argument("--json", action="store_true", help="always print the full evaluation (see README)")
    nudge.add_argument("--dry-run", action="store_true", help="write nothing: no nudge_log, no nudge_runs")
    nudge.add_argument("--sentinel", action="store_true",
                       help="print NO_ALERT instead of nothing when there is no alert to send")
    nudge.set_defaults(func=cmd_nudge)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        _err(f"Config error: {e}")
        return EXIT_USAGE
    return args.func(cfg, args)


if __name__ == "__main__":
    sys.exit(main())

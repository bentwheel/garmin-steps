"""garmin-steps command line.

Exit codes: 0 ok, 1 error, 2 usage/config error, 3 Garmin auth expired, 4 Garmin rate limited.
"""

from __future__ import annotations

import argparse
import json
import sys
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
    return 0


def cmd_report(cfg: Config, args: argparse.Namespace) -> int:
    from .report import build_report, render_text

    try:
        conn = db.connect_readonly(cfg.db_path)
    except FileNotFoundError:
        _err(f"No database at {cfg.db_path} — run `garmin-steps sync` first.")
        return EXIT_ERROR
    with conn:
        report = build_report(conn, cfg, report_date=args.date)
    conn.close()
    print(json.dumps(report, indent=2) if args.json else render_text(report))
    return 0


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from None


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
    report.set_defaults(func=cmd_report)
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

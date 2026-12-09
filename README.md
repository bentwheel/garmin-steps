# garmin-steps

A small CLI that pulls daily steps, intensity minutes and activities from Garmin Connect
into SQLite, and prints a weekly step-goal report for an AI agent's morning briefing.

```
$ garmin-steps report
Steps: 21,480 / 50,000 this week (Mon–Wed) — 51 ahead of pace
Today: 7,130 needed to stay on track (4 days left) · 1,240 so far
Workouts: 3h 25m across 4 activities (2 run, 1 hike, 1 strength) · 95 intensity min · last week 4h 10m, 61,020 steps
```

If the data is stale, the report begins with an extra line:

```
⚠ STALE DATA — last sync Tue Dec 8 05:30 PST (25.5h ago); last successful sync 25.5h ago (> 18h); no step data for yesterday (2026-12-08). Numbers below may be incomplete.
```

- `garmin-steps login`: interactive login (email, password, MFA). Saves only OAuth tokens, never the password.
- `garmin-steps sync [--days N]`: upserts the last N days (default 10) of daily stats and activities. It's idempotent, because Garmin revises recent days.
- `garmin-steps report [--json] [--date YYYY-MM-DD]`: runs fully offline from the DB.

Uses [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) 0.3.x (the
post-March-2026 auth flow; it does not use `garth`). That library needs Python ≥ 3.12, so
Python and the venv are managed with [uv](https://docs.astral.sh/uv/). You don't need the
system Python or sudo.

## Install (Ubuntu 22.04, as user `openclaw`, no sudo)

```bash
# 1. uv (installs to ~/.local/bin)
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env            # or open a new shell

# 2. Code (private repo: use a deploy key or `gh auth login` on the host)
git clone git@github.com:bentwheel/garmin-steps.git ~/garmin-steps
cd ~/garmin-steps

# 3. Python 3.12 + pinned dependencies from uv.lock into ./.venv
#    (uv downloads a user-level CPython 3.12; the system 3.10 is untouched)
uv sync --frozen --no-dev

# 4. Put the command on PATH
ln -sf ~/garmin-steps/.venv/bin/garmin-steps ~/.local/bin/garmin-steps
garmin-steps --help
```

To upgrade later, run `cd ~/garmin-steps && git pull && uv sync --frozen --no-dev`.

## First login

```bash
garmin-steps login
# Garmin email: you@example.com
# Garmin password: (hidden)
# MFA code: 123456            (only if your account uses MFA)
# Logged in as …; tokens saved to ~/.config/garmin-steps/tokens/garmin_tokens.json
```

- Tokens are written with mode `0600` inside a `0700` directory. Treat them like a password,
  because the refresh token grants ongoing account access.
- Access tokens refresh automatically. You only need to log in again if the refresh token
  expires or is revoked. When that happens, `sync` exits with code 3 and prints
  `Garmin auth expired — run `garmin-steps login``.
- `garmin-steps login --force` discards the saved tokens and logs in again.

Then run `garmin-steps sync && garmin-steps report`.

## Scheduling the sync

wavebeam's clock is America/New_York, and all report logic uses the configured `tz`
(default America/Los_Angeles). Only the scheduler needs to know about the server time.

### cron (recommended, no sudo)

```bash
deploy/install-cron.sh 05:30                  # 05:30 Pacific → converted to server time
deploy/install-cron.sh 05:30 America/Denver   # or any other TZ
crontab -l                                    # verify
```

The script converts your local time to server time with GNU `date`, because Ubuntu's cron
doesn't support `CRON_TZ`. It replaces any earlier `# garmin-steps` entry. See
[deploy/crontab.example](deploy/crontab.example) for hand-written lines. PT is ET − 3h
all year, so `30 8 * * *` means 05:30 PT. Logs go to `~/.local/state/garmin-steps/sync.log`.

Schedule the sync a little before the agent's briefing runs. A second midday sync keeps
"so far" current.

### systemd user timer (optional)

[deploy/systemd/](deploy/systemd/) has a service and timer that use
`OnCalendar=… America/Los_Angeles` directly. User timers only fire while `openclaw` has a
login session, unless lingering is enabled. Enabling lingering needs root once:
`sudo loginctl enable-linger openclaw`. Without sudo, use cron.

## Configuration

Settings are read from `~/.config/garmin-steps/config.toml`, or from the file named by
`GARMIN_STEPS_CONFIG` or `--config`. Environment variables override the file. See
[deploy/config.example.toml](deploy/config.example.toml).

| key | env var | default |
| --- | --- | --- |
| `db_path` | `GARMIN_STEPS_DB_PATH` | `~/.local/share/garmin-steps/garmin-steps.db` |
| `tokens_dir` | `GARMIN_STEPS_TOKENS_DIR` | `~/.config/garmin-steps/tokens` |
| `weekly_target` | `GARMIN_STEPS_WEEKLY_TARGET` | `50000` |
| `week_start` | `GARMIN_STEPS_WEEK_START` | `monday` |
| `tz` | `GARMIN_STEPS_TZ` | `America/Los_Angeles` |
| `stale_hours` | `GARMIN_STEPS_STALE_HOURS` | `18` |

## Report logic

For report date **D**, which defaults to today in `tz`:

- **week**: the 7 days starting at the most recent `week_start` on or before D.
- **completed**: the sum of steps over the week days strictly before D. A missing day counts as 0 and is listed in `missing_dates`.
- **days_left**: the days remaining in the week, including D.
- **needed_today**: `ceil(max(0, target − completed) / days_left)`. This is 0 once the goal is met.
- **pace**: `expected_by_now = target × days_elapsed / 7`, and `pace_delta = completed − expected_by_now`.
- **today_so_far**: D's steps, if synced. This is informational only and isn't part of `completed`.
- **workouts**: activities dated from the week start through D. The total is the sum of `duration`. `count` and a per-type breakdown are also reported.
- **intensity minutes**: from the week start through D. `total = moderate + 2 × vigorous`, Garmin-style, and the raw values are also given.
- **last_week**: total steps, workout time and intensity minutes for the previous full week.
- **stale**: true when there has been no successful sync in the last `stale_hours`, or when D−1 has no step data.

## JSON schema (`report --json`, `schema_version` 1)

Field names and meanings stay stable within a `schema_version`. Fields may be added, but
changing or removing one bumps the version.

```jsonc
{
  "schema_version": 1,
  "report_date": "2026-12-10",          // D, YYYY-MM-DD in `timezone`
  "timezone": "America/Los_Angeles",
  "generated_at": "2026-12-10T07:00:00-08:00",
  "stale": false,                       // true ⇒ treat numbers as possibly incomplete
  "stale_reasons": [],                  // human-readable strings, empty when fresh
  "last_sync": "2026-12-10T05:30:12-08:00",  // last *successful* sync, or null
  "last_sync_age_hours": 1.5,           // or null
  "week": {
    "start": "2026-12-07", "end": "2026-12-13",
    "week_start_day": "monday",
    "days_elapsed": 3,                  // week days before D
    "days_left": 4                      // including D
  },
  "steps": {
    "target": 50000,
    "completed": 21480,                 // week days before D
    "remaining": 28520,                 // max(0, target - completed)
    "needed_today": 7130,
    "goal_met": false,
    "expected_by_now": 21429,           // rounded
    "pace_delta": 51,                   // + ahead, - behind
    "pace_status": "ahead",             // "ahead" | "behind" | "on_pace"
    "today_so_far": 1240,               // D's steps, or null if not synced
    "missing_dates": [],                // days before D with no step data
    "daily": [                          // week start .. D; steps null = no data
      {"date": "2026-12-07", "steps": 7000, "step_goal": 7000}
    ]
  },
  "workouts": {                         // week start .. D inclusive
    "count": 4,
    "duration_s": 12300,
    "by_type": {                        // Garmin typeKey -> totals, most frequent first
      "running": {"count": 2, "duration_s": 4500}
    },
    "intensity_minutes": {"moderate": 45, "vigorous": 25, "total": 95}
  },
  "last_week": {
    "start": "2026-11-30", "end": "2026-12-06",
    "steps": 61020,
    "missing_dates": [],
    "workouts": {"count": 5, "duration_s": 15000},
    "intensity_minutes": {"moderate": 120, "vigorous": 40, "total": 200}
  }
}
```

## Exit codes

| code | meaning |
| --- | --- |
| 0 | success (a stale report still exits 0; check `stale`) |
| 1 | error (network failure, or no database yet for `report`) |
| 2 | usage or config error |
| 3 | Garmin auth expired. Run `garmin-steps login` |
| 4 | Garmin rate limit (429) persisted after backoff |

## Being polite to Garmin

Each `sync` makes one session from saved tokens and then two data requests:
`get_daily_summaries` (one per 28 days) and `get_activities_by_date` (paginated by 20). If
Garmin returns HTTP 429, the sync waits 30s and then 120s, then gives up until the next
scheduled run. Auth failures never retry, and `sync` never falls back to a password login.

## Data

The SQLite tables are:

- `daily(date PK, steps, step_goal, moderate_min, vigorous_min, fetched_at)`
- `activities(activity_id PK, date, type, name, start_local, duration_s, distance_m, calories, fetched_at)`
- `sync_log(run_at, ok, message)`

Timestamps are UTC ISO-8601. An activity's `date` is the local date of its `startTimeLocal`.
When a sync covers a window, it also removes any activities in that window that were deleted
on Garmin.

## Development

```bash
uv sync          # includes pytest
uv run pytest
```

The tests use fixture DBs and a fake Garmin client, so they need no network access or
credentials.

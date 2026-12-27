# garmin-steps

A small CLI that pulls daily steps, intensity minutes, activities, sleep and weight from
Garmin Connect into SQLite, and prints a weekly report for an AI agent's morning briefing.
The text output is final and human-readable, so the agent can paste it as-is.

```
$ garmin-steps report
Steps: 21,480 this week (Mon–Wed) — floor 50k: on pace · goal 80k: 12,806 behind
Today: 7,130 for the floor · 14,630 for the goal (4 days left) · 1,240 so far
Workouts: 3h 25m across 4 activities (2 run, 1 hike, 1 strength) · 95 intensity min · last week 4h 10m, 61,020 steps
Sleep: 7h 12m last night (11:38p–7:02a), score 78 · deep 1h 20m, REM 1h 35m, light 4h 17m, awake 27m · HRV balanced (48 ms) · RHR 52
Sleep week: avg 7h 1m, score 76 (last wk 7h 25m, score 80) · 2h 57m short of 8h/night over 3 nights
Weight: 182.4 lb (2 days ago) · 7-day avg 182.9 over 3 days, down 0.6 vs prior week, down 2.1 vs 30 days ago
```

A line is left out when its data doesn't exist, for example when you have no weigh-ins. Nothing is printed as "null".

If the data is stale, the report begins with an extra line:

```
⚠ STALE DATA — last sync Tue Dec 8 05:30 PST (25.5h ago); last successful sync 25.5h ago (> 18h); no step data for yesterday (2026-12-08). Numbers below may be incomplete.
```

Each data source (steps and activities, sleep, weight) is also tracked separately. If one
hasn't synced successfully in more than 36 hours, the report says so on its own line:

```
⚠ Sleep sync failing since Dec 18
```

- `garmin-steps login`: interactive login (email, password, MFA). Saves only OAuth tokens, never the password.
- `garmin-steps sync [--days N]`: upserts the last N days (default 10) of daily stats, activities, sleep and weigh-ins. It's idempotent, because Garmin revises recent days.
- `garmin-steps report [--json] [--date YYYY-MM-DD] [--section steps,workouts,sleep,weight]`: runs fully offline and opens the DB read-only. The default is all sections.
- `garmin-steps nudge [--now ISO] [--json] [--dry-run] [--sentinel]`: prints a one-line message when one is due (an alert that the weekly step floor is at risk, a daily recap, or "today's share is done"), and otherwise nothing (or `NO_ALERT` with `--sentinel`). See [Nudges](#nudges).

Uses [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) 0.3.x (the
post-March-2026 auth flow; it does not use `garth`). That library needs Python ≥ 3.12, so
Python and the venv are managed with [uv](https://docs.astral.sh/uv/). You don't need the
system Python or sudo.

## Install (Ubuntu 22.04, as user `openclaw`, no sudo)

| what | where |
| --- | --- |
| code and venv | `/home/openclaw/apps/garmin-steps` |
| command | `~/.local/bin/garmin-steps`, a symlink into the venv |
| config | `~/.config/garmin-steps/config.toml` |
| tokens | `~/.config/garmin-steps/tokens/` |
| database | `~/.local/share/garmin-steps/garmin-steps.db` |

```bash
# 1. uv (installs to ~/.local/bin)
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.local/bin/env            # or open a new shell

# 2. Code (public repo: no credentials needed)
mkdir -p ~/apps
git clone https://github.com/bentwheel/garmin-steps.git ~/apps/garmin-steps
cd ~/apps/garmin-steps

# 3. Python 3.12 + pinned dependencies from uv.lock into ./.venv
#    (uv downloads a user-level CPython 3.12; the system 3.10 is untouched)
uv sync --frozen --no-dev

# 4. Put the command on PATH
mkdir -p ~/.local/bin
ln -sfn ~/apps/garmin-steps/.venv/bin/garmin-steps ~/.local/bin/garmin-steps
garmin-steps --help

# 5. Config (optional: every key has a default)
mkdir -p ~/.config/garmin-steps
cp deploy/config.example.toml ~/.config/garmin-steps/config.toml
```

To upgrade later:

```bash
cd ~/apps/garmin-steps && git pull --ff-only && uv sync --frozen --no-dev
garmin-steps sync    # also applies any database upgrade; `report` refuses to run until it has
```

The repo is public. Tokens, config and the database live outside the checkout, and
`.gitignore` covers them in case a copy ends up inside it.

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

Then backfill about five weeks of history, which the weight comparison against 30 days ago
needs. After that, the daily 10-day sync is enough:

```bash
garmin-steps sync --days 45 && garmin-steps report
```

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
| `weekly_floor` | `GARMIN_STEPS_WEEKLY_FLOOR` | `50000`. `nudge` alerts when this is at risk. |
| `weekly_goal` | `GARMIN_STEPS_WEEKLY_GOAL` | `80000`, or the floor if that's higher. Stretch target, shown in the report. |
| `week_start` | `GARMIN_STEPS_WEEK_START` | `monday` |
| `tz` | `GARMIN_STEPS_TZ` | `America/Los_Angeles` |
| `stale_hours` | `GARMIN_STEPS_STALE_HOURS` | `18` |
| `sleep_target_hours` | `GARMIN_STEPS_SLEEP_TARGET_HOURS` | `8` |
| `weight_unit` | `GARMIN_STEPS_WEIGHT_UNIT` | `lb` (or `kg`). This affects display only, because weights are stored in grams. |
| `active_window` | `GARMIN_STEPS_ACTIVE_WINDOW` | `08:00-21:30`, in `tz`. `nudge` is silent outside it. |
| `max_reasonable_daily` | `GARMIN_STEPS_MAX_REASONABLE_DAILY` | `15000`. The most steps a day `nudge` considers realistic. |

The old `weekly_target` key and its env var still work as `weekly_floor`. If both names are
set in the same place, `weekly_floor` wins.

## Report logic

For report date **D**, which defaults to today in `tz`:

- **week**: the 7 days starting at the most recent `week_start` on or before D.
- **completed**: the sum of steps over the week days strictly before D. A missing day counts as 0 and is listed in `missing_dates`.
- **days_left**: the days remaining in the week, including D.
- **target**: the weekly floor, and separately the weekly goal. The formulas below apply to each.
- **needed_today**: `ceil(max(0, target − completed) / days_left)`. This is 0 once the target is met. The text rounds it up to the next 10.
- **pace**: `expected_by_now = target × days_elapsed / 7`, and `pace_delta = completed − expected_by_now`. The text says "on pace" when the delta is zero or more.
- **today_so_far**: D's steps, if synced. This is informational only and isn't part of `completed`.
- **workouts**: activities dated from the week start through D. The total is the sum of `duration`. `count` and a per-type breakdown are also reported.
- **intensity minutes**: from the week start through D. `total = moderate + 2 × vigorous`, Garmin-style, and the raw values are also given.
- **last_week**: total steps, workout time and intensity minutes for the previous full week.
- **stale**: true when there has been no successful sync in the last `stale_hours`, or when D−1 has no step data. A missing night of sleep or a missing weigh-in never makes the report stale.
- **sources**: for each of steps (with activities), sleep and weight, the time of its last successful sync. A source is `failing` after more than 36 hours without one, or if it has never had one. The warning appears even when `--section` leaves that source out. Success means that Garmin answered, so a night without data or a week without weigh-ins is not a failure. This is independent of `stale`.

### Sleep

Each night is dated by Garmin's `calendarDate`, which is the morning you woke up.

- **last night**: the sleep row dated D. It shows total sleep, bed→wake times, sleep score,
  the deep/REM/light/awake breakdown, and the HRV status and overnight average when Garmin
  provides them, then the day's resting heart rate (RHR). If the row is missing, the report says "last night's sleep not synced yet".
  That's normal when the watch hasn't synced since you woke up.
- **this week**: nights dated from the week start through D. It reports the night count,
  average duration and average score, compared with last week's averages.
- **sleep debt**: `Σ (target − actual)` over the nights recorded this week. A negative value
  is a surplus. The text says how many nights were counted.
- The sleep lines are left out entirely when there's no sleep data for the last 14 days or
  for either week.

### Weight

Weigh-ins are sparse, so the report never interpolates between them.

- **Daily means**: when a day has several weigh-ins, their mean is that day's value for averages.
- **latest**: the most recent weigh-in on or before D, and how many days ago it was.
- **last 7 days / prior 7 days**: the average of daily means over D−6..D and D−13..D−7. The
  weigh-in counts and the number of days with a weigh-in are reported.
- **vs 30 days**: uses the weigh-in day nearest D−30, within ±3 days. If two days are equally
  near, the earlier one wins. The change is the latest day's mean minus that day's mean. It's
  left out if there's no weigh-in in that range.
- **lapsed**: when there's been no weigh-in for 14 or more days, the text shows one short line
  ("no weigh-in in N days") instead of trend numbers.

## Nudges

`garmin-steps nudge` checks today's steps against the weekly floor and goal. It reads only
the database, so run `garmin-steps sync --days 1` first. When there's nothing to say it
prints nothing and exits 0.

```
👟 5,150 more steps today keeps the 50k floor on track. That's ~50 min of walking.
✅ Today's floor share is done: 7,200 steps today, 16,200 this week. The 80k goal still needs 63,800.
📋 Step recap: last sync 08:00, 600 steps so far. Week through yesterday: 9,000. Today's share: 6,840 for the 50k floor, 11,840 for the 80k goal.
```

### Output

| situation | stdout | stderr | exit code |
| --- | --- | --- | --- |
| message to send (any level below except `OK`) | the message | empty | 0 |
| nothing to send (`OK` or suppressed) | empty, or exactly `NO_ALERT` with `--sentinel` | empty | 0 |
| error: no database, schema behind, bad config | empty | the reason | non-zero |

Use `--sentinel` when a model relays the output. An explicit marker is easier to match than
empty output, which can look like a failed command. Leave it off for `deploy/nudge-cron.sh`
and anything else that sends stdout whenever it isn't empty.

### Levels

The first match wins. *Floor share* and *goal share* are today's `needed_today` for each
target (see [Report logic](#report-logic)). *Elapsed* is the fraction of the active window
that has passed. *Data age* is measured from `daily.data_through`, the end of the watch
data Garmin has; it is old when it is more than 3 hours behind.

| level | when | message |
| --- | --- | --- |
| `WEEK_COMPLETE` | The goal was secured before today | once a week: the week total. Nothing else is sent for the rest of the week. |
| `DONE` | Today's steps ≥ today's floor share. Once the floor was secured before today, the goal share instead. | once a day, whatever the data age: today's steps, the week total, and what the goal still needs. Nothing else is sent for the rest of the day. |
| `RECAP` | No data from today yet, or the data is old and today is behind pace (one of the three alerts below would fire) | once a day: the last sync time, the week total through yesterday, and today's floor and goal shares. It says "no sync since yesterday" only when the last sync was yesterday, and names the day when it was earlier. |
| `OK` | The floor is secured, or `today ≥ floor share × elapsed × 0.8` | none |
| `OUT_OF_REACH` | `max_reasonable_daily` on every remaining day, today included, would still miss the floor | the best achievable total |
| `PUSH` | Today is projected to end at `today / elapsed`, and each day after it would then need more than `max_reasonable_daily`. On the last day of the week: the floor would be missed. | firmer |
| `NUDGE` | Otherwise behind pace | friendly |

Once the day's `RECAP` is out, old data goes through the normal levels, and an alert on it
ends with "(as of 14:00 sync)" (or "(as of yesterday 22:10 sync)"). Old data never silences an
alert when you're behind. Old data that says `OK` stays silent, because steps only go up.

Each alert gives the steps still needed today and the walking time, using your median cadence
over all synced walks (105 steps/min if there are none). For `OUT_OF_REACH`, the steps are
those left to reach `max_reasonable_daily`. The alert wording rotates daily. If an earlier day
this week has no step data it counts as 0, and alerts and the recap say which day.

### Suppression

- Nothing is sent outside `active_window`. Both ends are inclusive.
- `DONE` and `RECAP` are sent at most once a day, and `WEEK_COMPLETE` at most once a week.
  After `DONE` or `WEEK_COMPLETE`, the rest of the day is quiet.
- Each alert level is sent at most once a day, and only a higher one can follow
  (`NUDGE` → `PUSH` → `OUT_OF_REACH`). After `OUT_OF_REACH`, no more alerts that day.
- At most 3 alerts are sent per day. `DONE`, `WEEK_COMPLETE` and `RECAP` don't count.

Every run, sent or not, adds a row to `nudge_runs`, and a printed message is also recorded in
`nudge_log`. `--dry-run` writes nothing. `--json` writes like a normal run, and always prints
the full evaluation, with or without `--sentinel`:

```jsonc
{
  "schema_version": 2,
  "evaluated_at": "2026-12-07T14:45:00-08:00", "date": "2026-12-07",
  "level": "NUDGE",                     // WEEK_COMPLETE | DONE | RECAP | OK | NUDGE | PUSH | OUT_OF_REACH
  "message": "👟 5,150 more …",          // null when OK; still present when suppressed
  "send": true,                         // whether the plain command prints the message
  "sentinel": false,                    // the opposite: true if `--sentinel` would print NO_ALERT
  "suppressed": false, "suppressed_reason": null,
  "sent_today": [],                     // levels sent earlier today
  "numbers": {
    "weekly_floor": 50000, "weekly_goal": 80000, "completed": 0, "missing_dates": [], "days_left": 7,
    "today_so_far": 2000,               // null: no row for today
    "week_total": 2000,                 // completed + today
    "floor_needed_today": 7143, "goal_needed_today": 11429,
    "share_of": "floor",                // what DONE is measured against: floor | goal | null (week complete)
    "share_today": 7143,
    "goal_remaining": 78000,            // goal - week_total, at least 0
    "floor_secured": false,
    "window_elapsed": 0.5, "pace_threshold": 2858,
    "pace_level": "NUDGE",              // OK | NUDGE | PUSH | OUT_OF_REACH, before DONE/RECAP
    "projected_today": 4000,
    "max_reasonable_daily": 15000, "best_achievable_total": 105000,
    "steps_to_go_today": 5143, "walking_minutes": 49,
    "cadence_spm": 105, "cadence_walks": 0,   // walks behind the median; 0 = default cadence
    "data_as_of": "2026-12-07T14:45:00-08:00", "data_age_hours": 0.0,
    "data_stale": false,                // data_age_hours > 3, or no data
    "has_today_data": true
  }
}
```

Schema version 2 (0.3.2) replaced the `STALE` level with `RECAP`, added `DONE` and
`WEEK_COMPLETE`, and added the `numbers` fields from `weekly_goal` on.

To try it at another time of day without side effects:
`garmin-steps nudge --dry-run --json --now 2026-12-07T18:00`. Without an offset, the time is
in `tz`. Only the clock changes: the steps are still whatever is in the database now.

### Scheduling nudges

[deploy/nudge-cron.sh](deploy/nudge-cron.sh) syncs today, runs `nudge`, and pipes the message
to a command you choose, which only runs when there is a message. For example, hourly from
11:00 to 20:00 PT on a server in Eastern time:

```cron
0 14-23 * * * $HOME/apps/garmin-steps/deploy/nudge-cron.sh /path/to/send-command 2>> $HOME/.local/state/garmin-steps/nudge.log # garmin-steps-nudge
```

Starting late in the morning avoids alerts about steps you haven't had a chance to take. Each
run makes about four requests to Garmin. `deploy/install-cron.sh` leaves this line alone.

## JSON schema (`report --json`, `schema_version` 1)

Field names and meanings stay stable within a `schema_version`. Fields may be added, but
changing or removing one bumps the version. 0.2.0 added `sleep`, `weight` and `sections`,
0.2.1 added `sources` and `sleep.last_night.resting_hr`, and 0.3.0 added `steps.floor` and
`steps.goal`, without changing any existing field.

`--section` keeps the top-level metadata (everything up to `week`) and only the chosen
sections. `last_week` is included whenever `steps` or `workouts` is.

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
  "sources": {                          // always all three, whatever --section says
    "steps":  {"last_success": "2026-12-10T05:30:12-08:00",   // or null if never
               "last_success_age_hours": 1.5,                 // or null
               "failing": false},                             // > 36h ago, or never
    "sleep":  {"last_success": "2026-12-10T05:30:12-08:00", "last_success_age_hours": 1.5, "failing": false},
    "weight": {"last_success": "2026-12-10T05:30:12-08:00", "last_success_age_hours": 1.5, "failing": false}
  },
  "week": {
    "start": "2026-12-07", "end": "2026-12-13",
    "week_start_day": "monday",
    "days_elapsed": 3,                  // week days before D
    "days_left": 4                      // including D
  },
  "steps": {
    "target": 50000,                    // the weekly floor, like every flat field down to pace_status
    "completed": 21480,                 // week days before D
    "remaining": 28520,                 // max(0, target - completed)
    "needed_today": 7130,
    "goal_met": false,                  // the floor, despite the name
    "expected_by_now": 21429,           // rounded
    "pace_delta": 51,                   // + ahead, - behind
    "pace_status": "ahead",             // "ahead" | "behind" | "on_pace"
    "today_so_far": 1240,               // D's steps, or null if not synced
    "floor": {"target": 50000, "remaining": 28520, "needed_today": 7130, "met": false,
              "expected_by_now": 21429, "pace_delta": 51, "pace_status": "ahead"},
    "goal":  {"target": 80000, "remaining": 58520, "needed_today": 14630, "met": false,
              "expected_by_now": 34286, "pace_delta": -12806, "pace_status": "behind"},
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
  },
  "sleep": {
    "target_hours": 8.0,
    "has_recent_data": true,            // any night in the last 14 days
    "last_night": {                     // null if D's night isn't synced
      "date": "2026-12-10",             // calendarDate = morning you woke up
      "start_local": "2026-12-09 23:38:00", "end_local": "2026-12-10 07:02:00",
      "total_s": 25920, "deep_s": 4800, "light_s": 15420, "rem_s": 5700, "awake_s": 1620,
      "score": 78,                      // nullable, as are all fields below
      "avg_overnight_hrv": 48.0,        // ms
      "hrv_status": "BALANCED",         // Garmin's label, e.g. BALANCED, UNBALANCED, LOW
      "resting_hr": 52                  // bpm, from that day's daily stats
    },
    "this_week": {
      "start": "2026-12-07", "end": "2026-12-10",
      "nights": 3, "avg_total_s": 25260, "avg_score": 76,   // averages null if nights = 0
      "sleep_debt_s": 10620             // + short of target, - surplus
    },
    "last_week": {"start": "2026-11-30", "end": "2026-12-06",
                  "nights": 7, "avg_total_s": 26700, "avg_score": 80}
  },
  "weight": {
    "unit": "lb",                       // display unit for every non-_g value below
    "latest": {                         // null if no weigh-in on or before D
      "date": "2026-12-08", "measured_at_local": "2026-12-08 07:05:00",
      "weight_g": 82735, "weight": 182.4, "body_fat_pct": 21.3,   // body_fat_pct nullable
      "days_ago": 2
    },
    "lapsed": false,                    // true if no weigh-in in 14+ days (or none at all)
    "last_7_days":  {"start": "2026-12-04", "end": "2026-12-10", "weigh_ins": 4,
                     "days_with_weigh_ins": 3, "avg_g": 82962, "avg": 182.9},  // avg null if none
    "prior_7_days": {"start": "2026-11-27", "end": "2026-12-03", "weigh_ins": 2,
                     "days_with_weigh_ins": 2, "avg_g": 83234, "avg": 183.5},
    "change_vs_prior_week": -0.6,       // null unless both windows have data
    "vs_30_days": {"reference_date": "2026-11-09", "reference": 184.5, "change": -2.1}  // or null
  },
  "sections": ["steps", "workouts", "sleep", "weight"]
}
```

## Exit codes

| code | meaning |
| --- | --- |
| 0 | success (a stale report still exits 0; check `stale`). A partial sync also exits 0: steps were saved, but sleep and/or weight failed. It prints a warning to stderr and logs `PARTIAL: …` in `sync_log`. |
| 1 | error (network failure, or for `report` and `nudge`: no database yet, or one that needs `garmin-steps sync` to upgrade it) |
| 2 | usage or config error |
| 3 | Garmin auth expired. Run `garmin-steps login` |
| 4 | Garmin rate limit (429) persisted after backoff |

## Being polite to Garmin

Each `sync` opens one session from saved tokens and then makes these requests:

- `get_daily_summaries`: one request per 28 days.
- `get_activities_by_date`: paginated, 20 activities per request.
- `get_weight_snapshot`: one request per 28 days.
- `get_daily_sleep`: one request per date in the window, 0.5s apart. Sleep has no verified
  range endpoint. That's 10 requests with the default window.

If Garmin returns HTTP 429, the sync waits 30s and then 120s, then gives up. Any fetches
still pending are skipped until the next scheduled run. Auth failures never retry, and
`sync` never falls back to a password login.

Steps and activities are the core of a sync. If weight or sleep fails, everything that did
arrive is still saved and the run is logged as partial. Staleness is based on the core data
only.

## Data

The SQLite tables are:

- `daily(date PK, steps, step_goal, moderate_min, vigorous_min, resting_hr, data_through, fetched_at)`. `data_through` is how far into the day Garmin has watch data.
- `activities(activity_id PK, date, type, name, start_local, duration_s, distance_m, calories, avg_cadence, fetched_at)`
- `sleep(date PK, sleep_start_local, sleep_end_local, total_s, deep_s, light_s, rem_s, awake_s, sleep_score, avg_overnight_hrv, hrv_status, fetched_at)`
- `weight(sample_pk PK, date, measured_at_local, weight_g, body_fat_pct, source, fetched_at)`. A day can have several weigh-ins.
- `sync_log(run_at, ok, message)`
- `source_sync(source PK, last_success)`, with one row each for `steps`, `sleep` and `weight`
- `nudge_log(sent_at, date, level, message)`: every message `nudge` printed. Rows from before 0.3.2 may have level `STALE`.
- `nudge_runs(run_at, date, level, today_steps, needed, data_through, sent, suppressed_reason)`: one row per `nudge` run that wasn't `--dry-run`. `needed` is today's floor share, or the goal share once the floor is secured. `data_through` is the freshness of the data the run used.
- `schema_migrations(version PK, applied_at)`

Values are stored in raw metric units (seconds, grams, metres) and converted only for
display. `fetched_at` and `run_at` are UTC ISO-8601. The `*_local` columns hold wall-clock
time where the event happened. When a sync covers a window, it also removes activities and
weigh-ins in that window that were deleted on Garmin.

Schema changes are numbered migrations in `db.py`. Only `sync` applies them. `report` and
`nudge` never do: if the schema is behind they exit 1 with "Database needs upgrade — run
`garmin-steps sync`". `report` and `nudge --dry-run` open the database read-only, and
`nudge` writes only to `nudge_log` and `nudge_runs`. Upgrades keep all existing data.

## Development

Development happens in a separate clone under a different user from the deployment. The
development user has no Garmin tokens and no access to the `openclaw` user's files, so
anything that talks to Garmin (`login`, `sync`, recording fixtures) runs as `openclaw` in
`/home/openclaw/apps/garmin-steps`.

```bash
git clone https://github.com/bentwheel/garmin-steps.git && cd garmin-steps
uv sync          # includes pytest
uv run pytest
```

The tests use fixture DBs and a fake Garmin client that serves the JSON responses in
[tests/fixtures/](tests/fixtures/), so they need no network access or credentials.

### Recording fixtures

As `openclaw`, in the deployed checkout:

```bash
uv run python scripts/record_fixtures.py --date 2026-12-10   # a date with a recorded night
```

It makes three read-only requests. The raw responses go to `tests/fixtures/raw/`, which is
gitignored because it contains your health data. The committed fixtures keep only Garmin's
key structure: every value is replaced with a constant, and the fields the parser reads are
then set to synthetic test values. The script checks each fixture before writing it and
refuses if anything else is left. The output depends only on the response's structure, so
`git diff tests/fixtures` after a recording shows exactly what Garmin changed, and is empty
if nothing did. It also reports any field the parser expects that the live response doesn't contain.

If there are no weigh-ins in the 30 days up to the date, the script updates
`weight_snapshot_empty.json` and leaves `weight_snapshot.json` alone.

To rebuild the fixtures from raw files you already have, without any requests, use
`--from-raw` in place of `--date`. Re-run `uv run pytest` afterwards. Discard local fixture
changes with `git restore tests/fixtures` before the next `git pull`.

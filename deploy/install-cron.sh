#!/usr/bin/env bash
# Install a daily `garmin-steps sync` cron entry at a time given in YOUR timezone.
#
#   deploy/install-cron.sh 05:30                      # 05:30 America/Los_Angeles
#   deploy/install-cron.sh 05:30 America/Chicago
#
# cron fires in server-local time, so the time is converted with GNU date. Re-running
# replaces the previous garmin-steps entry (lines tagged "# garmin-steps").
# Caveat: if your TZ and the server's TZ change DST on different dates, re-run after a change.
set -euo pipefail

time_local="${1:?usage: $0 HH:MM [TZ]}"
user_tz="${2:-${GARMIN_STEPS_TZ:-America/Los_Angeles}}"
bin="${GARMIN_STEPS_BIN:-$HOME/.local/bin/garmin-steps}"
log_dir="$HOME/.local/state/garmin-steps"

[[ "$time_local" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || { echo "time must be HH:MM (24h)" >&2; exit 2; }
[[ -x "$bin" ]] || { echo "not executable: $bin (set GARMIN_STEPS_BIN)" >&2; exit 2; }

read -r minute hour < <(date -d "TZ=\"$user_tz\" $time_local" '+%-M %-H')
mkdir -p "$log_dir"
line="$minute $hour * * * $bin sync >> $log_dir/sync.log 2>&1 # garmin-steps"

{ crontab -l 2>/dev/null | grep -v '# garmin-steps$' || true; echo "$line"; } | crontab -
echo "Installed (server time $(date +%Z)): $line"

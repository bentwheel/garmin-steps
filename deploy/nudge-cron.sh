#!/usr/bin/env bash
# Refresh today's steps, then pipe a nudge (if there is one) to a command of your choice.
#
#   deploy/nudge-cron.sh CMD [ARGS...]      # CMD gets the message on stdin
#   deploy/nudge-cron.sh cat                # just print it
#
# CMD doesn't run when there's nothing to say. A failed sync doesn't stop the check: the
# data then gets old, and `nudge` says so instead of alerting on it.
set -euo pipefail

(( $# )) || { echo "usage: $0 CMD [ARGS...]" >&2; exit 2; }
bin="${GARMIN_STEPS_BIN:-$HOME/.local/bin/garmin-steps}"

"$bin" sync --days 1 >&2 || true
message="$("$bin" nudge)"
[[ -z "$message" ]] || printf '%s\n' "$message" | "$@"

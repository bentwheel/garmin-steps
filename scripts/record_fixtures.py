"""Record live Garmin responses and turn them into scrubbed test fixtures.

    uv run python scripts/record_fixtures.py --date 2026-12-10 [--tokens DIR]

- Raw responses go to tests/fixtures/raw/ (gitignored; contains your health data).
- Scrubbed copies go to tests/fixtures/<name>.json: the live key structure is kept,
  but every value is replaced — identifiers and free text are redacted, numbers
  zeroed — and then the fields the parser reads are set to the synthetic values
  the tests expect. Only keys that exist in the live response are filled in, so a
  field Garmin doesn't actually send is reported, not invented.

Makes 3 read-only requests (plus the token login): one sleep date, one weight
range, one daily summary.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

from garmin_steps.config import load_config
from garmin_steps.garmin import open_session

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
IDENTIFYING = re.compile(r"(^id$|pk$|Pk$|uuid|user|profile|device|displayname|name|email)", re.I)
ENUM_LIKE = re.compile(r"^[A-Z][A-Z0-9_]{0,39}$")
MAX_LIST = 1

# Fields the parsers read, with the synthetic values the tests expect (they
# mirror the hand-written fixtures). Paths are tuples; ints index lists.
EXPECTED = {
    "daily_sleep": {
        ("dailySleepDTO", "calendarDate"): "2026-12-10",
        ("dailySleepDTO", "sleepTimeSeconds"): 25920,
        ("dailySleepDTO", "deepSleepSeconds"): 4800,
        ("dailySleepDTO", "lightSleepSeconds"): 15420,
        ("dailySleepDTO", "remSleepSeconds"): 5700,
        ("dailySleepDTO", "awakeSleepSeconds"): 1620,
        ("dailySleepDTO", "sleepStartTimestampLocal"): 1796859480000,
        ("dailySleepDTO", "sleepEndTimestampLocal"): 1796886120000,
        ("dailySleepDTO", "sleepStartTimestampGMT"): 1796888280000,
        ("dailySleepDTO", "sleepEndTimestampGMT"): 1796914920000,
        ("dailySleepDTO", "sleepScores", "overall", "value"): 78,
        ("dailySleepDTO", "avgSleepHRV"): 47.0,
        ("avgOvernightHrv",): 48.0,
        ("hrvStatus",): "BALANCED",
    },
    "weight_snapshot": {
        ("dateWeightList", 0, "samplePk"): 1001,
        ("dateWeightList", 0, "calendarDate"): "2026-12-08",
        ("dateWeightList", 0, "weight"): 82735.0,
        ("dateWeightList", 0, "bodyFat"): 21.3,
        ("dateWeightList", 0, "sourceType"): "INDEX_SCALE",
        ("dateWeightList", 0, "date"): 1796713500000,
        ("dateWeightList", 0, "timestampGMT"): 1796742300000,
    },
    "daily_summaries": {
        ("data", 0, "calendarDate"): "2026-12-10",
        ("data", 0, "totalSteps"): 8123,
        ("data", 0, "dailyStepGoal"): 7000,
        ("data", 0, "moderateIntensityMinutes"): 12,
        ("data", 0, "vigorousIntensityMinutes"): 4,
        ("data", 0, "restingHeartRate"): 54,
    },
}


def scrub(value, key: str = ""):
    if isinstance(value, dict):
        return {k: scrub(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, key) for v in value[:MAX_LIST]]
    if value is None or isinstance(value, bool):
        return value
    if IDENTIFYING.search(key):
        return 12345 if isinstance(value, int) else "REDACTED"
    if isinstance(value, int):
        return 0
    if isinstance(value, float):
        return 0.0
    if isinstance(value, str) and ENUM_LIKE.match(value):
        return value  # e.g. BALANCED, INDEX_SCALE: categories, not personal data
    return "REDACTED"


def overlay(obj, expected: dict) -> list[str]:
    """Set expected fields that exist in obj; return the paths that don't."""
    missing = []
    for path, synthetic in expected.items():
        node = obj
        try:
            for part in path[:-1]:
                node = node[part]
            if isinstance(node, dict) and path[-1] not in node:
                raise KeyError(path[-1])
            node[path[-1]] = synthetic
        except (KeyError, IndexError, TypeError):
            missing.append(".".join(map(str, path)))
    return missing


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--date", type=date.fromisoformat, required=True,
                   help="a date with a recorded night of sleep (the morning you woke up)")
    p.add_argument("--tokens", type=Path, help="tokens dir (default: from garmin-steps config)")
    args = p.parse_args()

    client = open_session(args.tokens or load_config().tokens_dir)
    d = args.date.isoformat()
    month_ago = (args.date - timedelta(days=30)).isoformat()
    responses = {
        "daily_sleep": client.get_daily_sleep(d),
        "weight_snapshot": client.get_weight_snapshot(month_ago, d),
        "daily_summaries": client.get_daily_summaries(d, d),
    }

    raw_dir = FIXTURES / "raw"
    raw_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    problems = 0
    for name, resp in responses.items():
        (raw_dir / f"{name}.json").write_text(json.dumps(resp, indent=2) + "\n")
        scrubbed = scrub(resp)
        missing = overlay(scrubbed, EXPECTED[name])
        scrubbed = {"_fixture_note": f"Recorded live {date.today()}; all values scrubbed/synthetic.",
                    **scrubbed}
        (FIXTURES / f"{name}.json").write_text(json.dumps(scrubbed, indent=2) + "\n")
        for path in missing:
            problems += 1
            print(f"{name}: field NOT in live response: {path}", file=sys.stderr)
        print(f"{name}: wrote tests/fixtures/{name}.json ({len(missing)} missing fields)")
    print("Raw responses (personal data, gitignored): tests/fixtures/raw/")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

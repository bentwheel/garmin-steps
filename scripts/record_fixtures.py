"""Record live Garmin responses and turn them into synthetic test fixtures.

    uv run python scripts/record_fixtures.py --date 2026-12-10 [--tokens DIR]
    uv run python scripts/record_fixtures.py --from-raw      # offline, from saved raw files

- Raw responses go to tests/fixtures/raw/ (gitignored; contains your health data).
- tests/fixtures/<name>.json gets the live *structure* only. Every value is replaced
  by a constant for its type, whatever it is, and then the fields the parser reads
  are set to the synthetic values in EXPECTED. No live value is ever passed through,
  and each fixture is re-checked leaf by leaf before it's written.
- Only keys that exist in the live response are filled in, so a field Garmin doesn't
  actually send is reported, not invented.
- A weight range without weigh-ins updates weight_snapshot_empty.json and leaves
  weight_snapshot.json alone.

The output depends only on the response's structure, so re-recording an unchanged API
produces no diff.

Makes 3 read-only requests (plus the token login): one sleep date, one weight
range, one daily summary.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from copy import deepcopy
from datetime import date, timedelta
from pathlib import Path

from garmin_steps.config import load_config
from garmin_steps.garmin import open_session

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
NAMES = ("daily_sleep", "weight_snapshot", "daily_summaries")
NOTE = ("Key structure recorded live from Garmin by scripts/record_fixtures.py; "
        "every value is synthetic.")
MAX_LIST = 1
REDACTED = "REDACTED"
# Field names only. Anything else (a date, an ID) would be data used as a key.
SAFE_KEY = re.compile(r"^[A-Za-z][A-Za-z_]*[0-9]?[A-Za-z_]*$")


def _weigh_in(i: int, pk: int, day: str, grams: float, fat: float | None, source: str,
              local_ms: int, gmt_ms: int) -> dict:
    values = {"samplePk": pk, "calendarDate": day, "weight": grams, "bodyFat": fat,
              "sourceType": source, "date": local_ms, "timestampGMT": gmt_ms}
    return {("dateWeightList", i, key): value for key, value in values.items()}


# Fields the parsers read, with the synthetic values the tests expect.
# Paths are tuples; ints index lists.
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
        ("avgOvernightHrv",): 48.0,
        ("hrvStatus",): "BALANCED",
    },
    "weight_snapshot": {
        **_weigh_in(0, 1001, "2026-12-08", 82735.0, 21.3, "INDEX_SCALE", 1796713500000, 1796742300000),
        **_weigh_in(1, 1002, "2026-12-08", 83189.0, None, "MANUAL", 1796766000000, 1796794800000),
        **_weigh_in(2, 1003, "2026-12-10", 82554.0, 21.1, "INDEX_SCALE", 1796885400000, 1796914200000),
    },
    "weight_snapshot_empty": {},
    "daily_summaries": {
        ("data", 0, "calendarDate"): "2026-12-10",
        ("data", 0, "wellnessChronology", "endTimestampGmt"): "2026-12-10T15:00:00.0",
        ("data", 0, "movement", "steps", "value"): 8123,
        ("data", 0, "movement", "steps", "goal"): 7000,
        ("data", 0, "intensityMinutes", "moderate"): 12,
        ("data", 0, "intensityMinutes", "vigorous"): 4,
        ("data", 0, "heartRate", "restingValue"): 54,
    },
}


def scrub(value):
    """Keep the structure; replace every value with a constant for its type."""
    if isinstance(value, dict):
        return {(k if SAFE_KEY.match(k) else REDACTED): scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v) for v in value[:MAX_LIST]]
    if value is None:
        return None
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0
    if isinstance(value, float):
        return 0.0
    return REDACTED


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


def check_synthetic(node, expected: dict, path: tuple = ()) -> None:
    """Raise unless every key is a field name and every leaf a placeholder or EXPECTED value."""
    if isinstance(node, dict):
        for k, v in node.items():
            if not SAFE_KEY.match(k):
                raise ValueError(f"refusing to write fixture: data-like key under {path}")
            check_synthetic(v, expected, (*path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            check_synthetic(v, expected, (*path, i))
    elif not (node is None or node is False or node == 0 or node == REDACTED
              or (path in expected and node == expected[path])):
        raise ValueError(f"refusing to write fixture: non-synthetic value at {path}")


def build_fixture(name: str, resp) -> tuple[str, dict, list[str]]:
    """Turn a live response into (fixture name, committable fixture, missing field paths)."""
    body = scrub(resp)
    if name == "weight_snapshot":
        entries = body.get("dateWeightList")
        if entries == []:
            name = "weight_snapshot_empty"
        elif entries:  # the tests need several weigh-ins: repeat the recorded structure
            body["dateWeightList"] = [deepcopy(entries[0]) for _ in range(3)]
    missing = overlay(body, EXPECTED[name])
    check_synthetic(body, EXPECTED[name])
    return name, {"_fixture_note": NOTE, **body}, missing


def fetch(day: date, tokens_dir: Path) -> dict:
    client = open_session(tokens_dir)
    d = day.isoformat()
    month_ago = (day - timedelta(days=30)).isoformat()
    return {
        "daily_sleep": client.get_daily_sleep(d),
        "weight_snapshot": client.get_weight_snapshot(month_ago, d),
        "daily_summaries": client.get_daily_summaries(d, d),
    }


def write_raw(raw_dir: Path, responses: dict) -> None:
    raw_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, resp in responses.items():
        path = raw_dir / f"{name}.json"
        path.touch(mode=0o600)
        os.chmod(path, 0o600)
        path.write_text(json.dumps(resp, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--date", type=date.fromisoformat,
                        help="a date with a recorded night of sleep (the morning you woke up)")
    source.add_argument("--from-raw", action="store_true",
                        help="rebuild the fixtures from tests/fixtures/raw/ without any requests")
    p.add_argument("--tokens", type=Path, help="tokens dir (default: from garmin-steps config)")
    args = p.parse_args(argv)

    raw_dir = FIXTURES / "raw"
    if args.from_raw:
        responses = {name: json.loads((raw_dir / f"{name}.json").read_text()) for name in NAMES}
    else:
        responses = fetch(args.date, args.tokens or load_config().tokens_dir)
        write_raw(raw_dir, responses)
        print("Raw responses (personal data, gitignored): tests/fixtures/raw/")

    problems = 0
    for name, resp in responses.items():
        target, fixture, missing = build_fixture(name, resp)
        (FIXTURES / f"{target}.json").write_text(json.dumps(fixture, indent=2) + "\n")
        for path in missing:
            problems += 1
            print(f"{name}: field NOT in live response: {path}", file=sys.stderr)
        note = "no weigh-ins in range, " if target == "weight_snapshot_empty" else ""
        print(f"{name}: {note}wrote tests/fixtures/{target}.json ({len(missing)} missing fields)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

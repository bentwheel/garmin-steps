"""The fixture recorder must never let a live value into a committed fixture."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FIXTURES = ROOT / "tests" / "fixtures"

spec = importlib.util.spec_from_file_location("record_fixtures", ROOT / "scripts" / "record_fixtures.py")
rec = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rec)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def fill(node, n: int):
    """The same structure with every value replaced by fake "live" data derived from n."""
    if isinstance(node, dict):
        return {k: fill(v, n) for k, v in node.items()}
    if isinstance(node, list):
        return [fill(v, n) for v in node for _ in range(n)]  # list lengths vary too
    if node is None:
        return None
    if isinstance(node, bool):
        return n % 2 == 0
    if isinstance(node, (int, float)):
        return node.__class__(9000 + n)
    return f"LIVE_VALUE_{n}"  # looks like an enum, which 0.2.0 passed through


@pytest.mark.parametrize("name", list(rec.EXPECTED))
def test_committed_fixture_is_exactly_what_the_recorder_produces(name):
    committed = fixture(name)
    del committed["_fixture_note"]
    target, rebuilt, missing = rec.build_fixture(name.removesuffix("_empty"), committed)
    del rebuilt["_fixture_note"]
    assert (target, missing) == (name, [])
    assert rebuilt == committed


@pytest.mark.parametrize("name", rec.NAMES)
def test_output_depends_only_on_structure(name):
    """Different live values in, byte-identical fixture out."""
    committed = fixture(name)
    a, b = (json.dumps(rec.build_fixture(name, fill(committed, n))) for n in (2, 3))
    assert a == b
    assert "LIVE_VALUE" not in a and "900" not in a


def test_data_used_as_a_key_is_redacted():
    _, out, _ = rec.build_fixture("daily_summaries", {"byDate": {"2026-01-02": 5}, "ids": {"987654": 1}})
    assert out["byDate"] == {"REDACTED": 0} and out["ids"] == {"REDACTED": 0}


@pytest.mark.parametrize("leak", [{"steps": 11234}, {"status": "LOW"}, {"worn": True}, {"2026-01-02": 0}])
def test_write_is_refused_if_scrubbing_ever_regresses(leak, monkeypatch):
    monkeypatch.setattr(rec, "scrub", lambda value: value)
    with pytest.raises(ValueError, match="refusing to write"):
        rec.build_fixture("daily_summaries", leak)


def test_from_raw_writes_fixtures_offline(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rec, "FIXTURES", tmp_path)
    monkeypatch.setattr(rec, "open_session", lambda tokens: pytest.fail("no live calls"))
    rec.write_raw(tmp_path / "raw", {
        "daily_sleep": fill(fixture("daily_sleep"), 2),
        "weight_snapshot": fill(fixture("weight_snapshot_empty"), 2),
        "daily_summaries": fill(fixture("daily_summaries"), 2)})
    assert (tmp_path / "raw" / "daily_sleep.json").stat().st_mode & 0o777 == 0o600
    assert rec.main(["--from-raw"]) == 0
    # An empty range must not overwrite the weigh-in fixture.
    assert sorted(p.name for p in tmp_path.glob("*.json")) == [
        "daily_sleep.json", "daily_summaries.json", "weight_snapshot_empty.json"]
    assert "no weigh-ins in range" in capsys.readouterr().out
    assert "LIVE_VALUE" not in "".join(p.read_text() for p in tmp_path.glob("*.json"))

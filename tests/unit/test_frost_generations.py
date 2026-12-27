import json
import runpy
from pathlib import Path

import pytest

runner = runpy.run_path(str(Path(__file__).parents[2] / "scripts" / "frost-generations.py"))
promote = runner["promote"]


def site(kills, seconds=100, stall=False):
    return dict(kills=kills, death=kills < 6 and not stall, complete=kills == 6, seconds=seconds)


def test_speed_cannot_hide_a_death_or_timeout():
    incumbent = [site(6)] * 6
    assert not promote(incumbent, [site(6, 80)] * 5 + [site(5, 50)])
    assert not promote([site(4)] * 6, [site(6)] * 5 + [site(0, 1, stall=True)])
    assert not promote([site(6)] * 3 + [site(3)] * 3, [site(5)] * 6)
    assert promote([site(4)] * 6, [site(6)] + [site(4)] * 5)


def test_speed_gate_requires_both_overall_and_paired_gains():
    incumbent = [site(6)] * 6
    assert not promote(incumbent, [site(6, 96)] * 6)
    assert not promote(incumbent, [site(6, 70)] * 3 + [site(6, 105)] * 3)
    assert promote(incumbent, [site(6, 90)] * 4 + [site(6)] * 2)
    assert not promote([site(4)] * 6, [site(5)] + [site(4)] * 5)
    assert promote([site(4)] * 6, [site(5)] * 2 + [site(4)] * 4)
    assert not promote([site(1)] + [site(5)] * 5, [site(5), site(4)] + [site(5)] * 4)


def test_unfinished_and_dead_targets_are_scored_separately():
    rounds = [dict(combat=dict(alive=True, dead=True))] * 5
    for last, death in [
        ({}, False),
        ({"combat": dict(alive=True, dead=False)}, False),
        ({"combat": dict(alive=False, dead=True)}, True),
    ]:
        result = runner["score"](dict(rounds=[*rounds, last], seconds=82))
        assert result == dict(kills=5, death=death, complete=False, seconds=82)


def test_memory_keeps_rejected_revisions_and_rejects_different_history(tmp_path):
    original = tmp_path / "original"
    candidate = tmp_path / "candidate"
    for path, choice in [(original, "basic"), (candidate, "wait")]:
        path.mkdir()
        (path / runner["PROGRAM"]).write_text(
            "def prepare(s): return 'done'\n"
            f"def combat(s): return '{choice}'\ndef recover(s): return 'done'\n"
        )
    (candidate / "submission.json").write_text(json.dumps({"hypothesis": "try waiting"}))
    record = runner["entry"](1, original, candidate, [site(6)] * 6, [site(1)] * 6, False)
    assert record["skill"] == "combat" and not record["promoted"]
    assert record["before"]["complete"] == 6 and record["after"]["deaths"] == 6
    assert "wait" in record["patch"] and record["hypothesis"] == "try waiting"
    (tmp_path / "memory.json").write_text("{}")
    with pytest.raises(ValueError, match="Different experimental memory"):
        runner["review"](tmp_path, original, [], [record], 27, tmp_path / "Frost.json")

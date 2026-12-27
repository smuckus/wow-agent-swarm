import json
import runpy
from pathlib import Path

import pytest

from wowswarm.evaluation.simulation import SimulationLab, summarize_trial

driver = runpy.run_path(str(Path(__file__).parents[2] / "scripts/interactive-review.py"))


def report(command="done"):
    start = dict(hp=100, max_hp=100, power=80, max_power=100, buffs=[], inventory_counts={"10": 1})
    step = dict(command=command, ready=["drink", "wait", "done"], before=start)
    phase = dict(
        actions=[step] * 6,
        seconds=4,
        status="deadline" if command == "drink" else "done",
        end=start,
    )
    return dict(
        tree="Frost",
        cycle=True,
        pulls=1,
        entry=2248,
        seconds=5,
        rounds=[dict(number=1, start=start, prepare=phase)],
    )


def lab(execute):
    from wowswarm.evaluation.skill_review import session

    return SimulationLab(
        dict(
            prepare="def prepare(s): return 'done'",
            combat="def combat(s): return 'basic'",
            recover="def recover(s): return 'done'",
        ),
        dict(spellbook=[], talents={"class": "mage"}),
        [session([], report())],
        execute,
    )


def test_experiment_is_checked_before_running_and_required_before_submission():
    calls = []

    def execute(number, source, config):
        calls.append((number, source, config))
        return report("drink")

    reviewer = lab(execute)
    reviewer.edit_skill(
        "prepare", "def prepare(s): return 'drink' if 'drink' in s.ready else 'done'"
    )
    with pytest.raises(ValueError, match="run_trial"):
        reviewer.submit_for_trial(1, 1, 1, "drink", "prediction", "measure")
    good = dict(draft=1, opponent="Cave Yeti", distance=9, fights=1, prediction="check")
    for bad in (
        dict(draft=True),
        dict(draft=-1),
        dict(draft=2),
        dict(fights=7),
        dict(opponent="unknown"),
        dict(fights=0),
        dict(fights=True),
        dict(distance=70),
        dict(prediction=" "),
    ):
        with pytest.raises(ValueError):
            reviewer.run_trial(**(good | bad))
    assert not calls
    assert reviewer.call(dict(tool="run_trial", **good))["rows"][0][2] == "deadline"
    assert calls == [(1, reviewer.drafts[1].field, dict(entry=2248, fights=1, distance=9))]
    assert reviewer.inspect_trial(1, 1, "prepare")["next"] == 5
    assert len(reviewer.inspect_trial(1, 1, "prepare", 5)["actions"]) == 1
    for args in [(1, 1, "combat"), (0, 1, "prepare"), (1, 2, "prepare"), (1, 1, "prepare", -1)]:
        with pytest.raises(ValueError):
            reviewer.inspect_trial(*args)
    for _ in range(5):
        reviewer.run_trial(**good)
    with pytest.raises(ValueError, match="budget"):
        reviewer.run_trial(**good)
    assert reviewer.submit_for_trial(1, 1, 1, "drink", "prediction", "measure")["accepted"]
    with pytest.raises(ValueError, match="frozen"):
        reviewer.call(dict(tool="run_trial", **good))


def test_summary_distinguishes_actual_changes_from_listed_costs():
    data = report()
    row = data["rounds"][0]
    stage = row["prepare"]
    stage["actions"] = [dict(command="Buff", before=row["start"])]
    stage["end"] = dict(row["start"], power=72)
    spell = dict(name="Buff", rank="Rank 1", passive=False, power_cost=25)
    s = summarize_trial(data, dict(spellbook=[spell]))
    assert s["spellbook_rank_and_base_cost"] == {"Buff": ["Rank 1", 25]}
    assert s["rows"][0][-1]["power_lost"] == 8


def test_model_receives_evidence_and_can_change_draft_mid_review(tmp_path):
    requests = iter(
        [
            dict(tool="run_trial", draft=0, opponent="Cave Yeti", fights=1, prediction="baseline"),
            dict(tool="inspect_trial", trial=1, fight=1, phase="prepare"),
            dict(
                tool="edit_skill",
                skill="prepare",
                source="def prepare(s): return 'drink' if 'drink' in s.ready else 'done'",
            ),
            dict(tool="run_trial", draft=1, opponent="Cave Yeti", fights=1, prediction="changed"),
            dict(
                tool="submit_for_trial",
                draft=1,
                event=1,
                step=1,
                command="drink",
                hypothesis="check",
                measure="time",
            ),
        ]
    )

    def execute(number, source, scenario):
        return report("drink" if number == 2 else "done")

    def ask(messages):
        assert "run_trial" in messages[0]["content"]
        req = next(requests)
        if req["tool"] in ("inspect_trial", "submit_for_trial"):
            receipt = json.loads(messages[-1]["content"])["result"]
            assert receipt["trial"] == (1 if req["tool"] == "inspect_trial" else 2)
        return dict(message=dict(content=json.dumps(req)), prompt_eval_count=120)

    driver["run"](lab(execute), tmp_path / "review", ask, build="Frost")
    with pytest.raises(ValueError, match="mismatch"):
        lab(lambda *_: report("drink")).run_trial(0, "Cave Yeti", 1, "baseline")


def test_simulator_never_runs_on_main_or_during_cached_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("WOWSWARM_HOST", "127.0.0.1")
    runner = driver["simulator"](tmp_path / "trials")
    request = dict(entry=2248, fights=1, distance=11)
    with pytest.raises(RuntimeError, match="isolated realm"):
        runner(1, "source", request)
    cached = driver["simulator"](tmp_path / "trials", cached_only=True)
    with pytest.raises(RuntimeError, match="Missing result"):
        cached(1, "source", request)
    target = tmp_path / "trials/trial-01/run-1"
    target.mkdir()
    (target / "pytest.log").write_text("1 passed")
    (target / "exit").write_text("0")
    (target / "Frost.cycle.json").write_text(json.dumps(report()))
    assert cached(1, "source", request) == report()
    with pytest.raises(RuntimeError, match="Different draft"):
        cached(1, "changed", request)
    with pytest.raises(RuntimeError, match="Different draft"):
        cached(1, "source", request | dict(distance=14))
    with pytest.raises(RuntimeError, match="Missing simulation"):
        cached(2, "source", request)


def test_an_unexercised_change_requires_another_trial():
    def execute(number, source, config):
        if number == 1:
            result = report("done")
            for a in result["rounds"][0]["prepare"]["actions"]:
                a["ready"] = ["done", "wait"]
            return result
        return report("drink")

    workshop = lab(execute)
    workshop.edit_skill(
        "prepare", "def prepare(s): return 'drink' if 'drink' in s.ready else 'done'"
    )
    workshop.run_trial(1, "Cave Yeti", 1, "test")
    with pytest.raises(ValueError, match="0 of 6 observed prepare decisions"):
        workshop.submit_for_trial(1, 1, 1, "drink", "why", "measure")
    assert workshop.selected is None
    workshop.run_trial(1, "River Crocolisk", 1, "test")
    assert workshop.submit_for_trial(1, 1, 1, "drink", "why", "measure")["accepted"]

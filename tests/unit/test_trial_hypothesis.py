import pytest

from wowswarm.runtime import Skill, SkillLibrary, SkillRef
from wowswarm.runtime.hypothesis import assess_hypothesis, validate_hypothesis
from wowswarm.runtime.skill_workspace import SkillWorkspace

HYPOTHESIS = {
    "claim": "Confirm a nearby target with less movement.",
    "evidence": {"kind": "target_nearby", "input": "target", "within_yards": 25},
    "metric": "displacement_yards",
    "minimum_improvement": 5,
}
INPUTS = {"target": "Deputy Willem"}


def measurement(displacement, *, origin=None, target_distance=15):
    target = {"guid": "0x1234", "name": "Deputy Willem", "distance": 15}
    return {
        "map": 0,
        "level": 1,
        "origin": origin or [10, 20, 30],
        "in_combat": False,
        "start_health": 1,
        "start_mana": 0,
        "start_rage": 0,
        "alive": True,
        "status": "done",
        "metrics": {"displacement_yards": displacement, "elapsed_seconds": 1, "health_lost": 0},
        "targets": {"target": {"before": target, "after": {**target, "distance": target_distance}}},
        "events": [],
    }


def test_hypothesis_requires_observable_evidence_beyond_return_status():
    inputs = {"target": {"type": "string"}}
    validate_hypothesis(HYPOTHESIS, inputs)
    with pytest.raises(ValueError, match="must name a public input"):
        validate_hypothesis(HYPOTHESIS, {})
    weaker = assess_hypothesis(
        HYPOTHESIS,
        INPUTS,
        measurement(0, target_distance=40),
        measurement(20),
    )
    assert weaker["verdict"] == "missing_candidate_evidence"
    even = assess_hypothesis(HYPOTHESIS, INPUTS, measurement(17), measurement(20))
    assert even["verdict"] == "not_improved" and even["improvement"] == 3


def test_trial_compares_against_matching_starter_and_records_the_judgment(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {"search": lambda _: Skill("search", None)})
    starter = SkillRef("search", "43")
    library.save(starter, "search", input_schema={"target": {"type": "string", "required": True}})
    definition = {
        "name": "search",
        "description": "Confirm the requested target.",
        "input_schema": {},
        "hypothesis": HYPOTHESIS,
        "body": [
            {
                "call": {
                    "skill": "search",
                    "inputs": {"target": {"get": ["inputs", "target"]}},
                }
            }
        ],
    }
    trial = SkillWorkspace(tmp_path / "skills.git", library).prepare(
        [definition],
        "search",
        "search-episode.json",
    )
    library.publish_workspace(trial.programs, trial.entry, episode="search-episode.json")
    assert library.authored_definition(trial.entry)["hypothesis"] == HYPOTHESIS
    library.record_observation(starter, "starter-a", INPUTS, measurement(16))
    library.record_observation(
        starter,
        "different-input",
        {"target": "Someone else"},
        measurement(2),
    )
    library.record_observation(
        starter,
        "different-position",
        INPUTS,
        measurement(1, origin=[1, 2, 3]),
    )
    library.record_observation(trial.entry, "wrong-revision", INPUTS, measurement(1))
    unmatched = library.compare_trial(
        trial.entry,
        HYPOTHESIS,
        INPUTS,
        measurement(0, origin=[50, 20, 30]),
    )
    assert unmatched["verdict"] == "no_comparable_starter"
    assessment = library.compare_trial(trial.entry, HYPOTHESIS, INPUTS, measurement(0))
    assert assessment["starter_attempt"] == "starter-a"
    assert assessment["verdict"] == "improved" and assessment["improvement"] == 16
    assert (
        library.assess_trial(
            trial.entry,
            "candidate",
            died=False,
            proof=assessment,
            assessment=assessment,
        )
        == "accepted"
    )
    assert library.latest_assessment(trial.entry) == assessment


def test_read_only_candidate_has_to_prove_its_effect_in_the_sandbox(tmp_path):
    import asyncio

    from wowswarm.runtime.learning import _validate_candidate

    library = SkillLibrary(tmp_path / "skills.sqlite", {})
    ref = SkillRef("search", "authored-example")
    program = {
        "name": "search",
        "description": "Confirm a visible target.",
        "hypothesis": HYPOTHESIS,
        "input_schema": {"target": {"type": "string", "required": True}},
        "body": [{"return": {"status": "done", "reason": "Target located."}}],
    }
    episode = {
        "attempts": [{"args": INPUTS}],
        "observations_before_action": {
            "nearby": [
                {"name": "Deputy Willem", "guid": "0x1234", "distance": 15, "alive": True},
            ]
        },
    }

    def validate():
        return asyncio.run(
            _validate_candidate(
                library,
                {ref: program},
                ref,
                episode,
                edited_skills={"search"},
            )
        )

    assert validate() == {"result": "done", "calls": []}
    episode["observations_before_action"]["nearby"][0]["distance"] = 26
    with pytest.raises(ValueError, match="did not prove its declared read-only effect"):
        validate()

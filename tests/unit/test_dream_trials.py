import asyncio

import pytest

from wowswarm.runtime.dream_cycle import DreamFleet
from wowswarm.runtime.dream_trials import DreamTrials


def private_agent(tmp_path):
    def validate(text):
        if text == "invalid":
            raise ValueError("bad draft")

    return DreamTrials(tmp_path / "skills.sqlite", "Frost", "first", validate)


def sleep(agent, episode, draft, log):
    async def disconnect():
        log.append("sleep")

    async def review(source):
        log.append(("review", source))
        return draft

    async def unload():
        log.append("unload")

    async def wake():
        log.append(("wake", agent.current()[1]))

    async def warn(*args):
        raise AssertionError("No active client at trial end")

    fleet = DreamFleet(disconnect, unload, wake, warn)
    return asyncio.run(agent.sleep(episode, fleet, review, start=1))


@pytest.mark.parametrize(
    "changed, improved, expected",
    [(0, True, "rejected"), (7, False, "rejected"), (2, True, "accepted")],
)
def test_private_dream_trial_survives_restart(tmp_path, changed, improved, expected):
    agent = private_agent(tmp_path)
    log = []
    assert sleep(agent, "one", "second", log) == {"Frost": "reviewed"}
    assert log == ["sleep", ("review", "first"), "unload", ("wake", "second")]
    ref, _ = agent.current()
    assert agent.library.trial_status(ref) == "pending"
    assert agent.current(released_only=True)[1] == "first"
    with pytest.raises(KeyError):
        agent.library.resolve(ref, {})
    agent = private_agent(tmp_path)
    log = []
    sleep(agent, "one", "duplicate", log)
    assert log == ["sleep", "unload", ("wake", "second")]
    assert sleep(agent, "two", "overwrites", [])["Frost"].startswith("failed")
    with pytest.raises(ValueError):
        agent.conclude("two", ref, changed=1, improved=True, comparison={})
    for _ in range(2):
        assert (
            agent.conclude(
                "one",
                ref,
                changed=changed,
                improved=improved,
                comparison=dict(before={"deaths": 5}, after={"deaths": 4}),
            )
            == expected
        )
    agent = private_agent(tmp_path)
    assert agent.library.latest_assessment(ref)["changed_decisions"] == changed
    assert agent.result("one")["status"] == expected
    assert agent.result("one")["before"]["deaths"] == 5
    assert agent.result("one")["promoted"] == (expected == "accepted")
    assert agent.result("two") is None
    selected = "second" if expected == "accepted" else "first"
    assert agent.current()[1] == selected
    log = []
    sleep(agent, "two", "third", log)
    assert ("review", selected) in log
    assert agent.current()[1] == "third"


def test_decline_or_invalid_draft_preserves_original(tmp_path):
    agent = private_agent(tmp_path)
    for draft in [None, "invalid", "first"]:
        log = []
        result = sleep(agent, "one", draft, log)
        assert (result["Frost"] == "reviewed") == (draft is None)
        assert log[-2:] == ["unload", ("wake", "first")]
        assert agent.library.trial_for_episode("one") is None


def test_dream_artifact_cannot_shadow_normal_skills(tmp_path):
    from wowswarm.runtime import SkillLibrary, SkillRef

    lib = SkillLibrary(tmp_path / "skills.sqlite", {"trusted": lambda args: None})
    lib.save(SkillRef("Frost", "1"), "trusted")
    with pytest.raises(ValueError, match="cannot replace"):
        private_agent(tmp_path)
    assert lib.latest("Frost").ref.revision == "1"


def test_exposure_measured_on_live_states_not_entire_source():
    import runpy
    from pathlib import Path

    exposure = runpy.run_path(str(Path(__file__).parents[2] / "scripts/frost-sleep.py"))["exposure"]
    first = """def prepare(s): return 'done'
def combat(s): return 'basic'
def recover(s): return 'done'
"""
    proposed = first.replace(
        "def prepare(s): return 'done'",
        """def prepare(s):
    if s.hp < 0.5 and 'eat' in s.ready:
        return 'eat'
    return 'done'""",
    )

    def state(hp, decision):
        before = dict(hp=hp, max_hp=100, power=100, max_power=100, buffs=[])
        action = dict(before=before, command=decision, ready=["done", "eat"])
        step = dict(actions=[action], end=before, status="done", seconds=1)
        return dict(rounds=[dict(number=1, prepare=step)])

    assert exposure(proposed, first, [state(100, "done")])["prepare"] == 0
    assert exposure(proposed, first, [state(30, "eat")])["prepare"] == 1
    with pytest.raises(ValueError, match="Original action mismatch"):
        exposure(proposed, first, [state(30, "done")])

from pathlib import Path

import pytest

from wowswarm.evaluation.encounter_script import PHASES, EncounterScript
from wowswarm.evaluation.rotation_trial import check, cycle_probes, initial_messages
from wowswarm.evaluation.skill_lab import SkillLab
from wowswarm.evaluation.skill_review import TOWN, functions, town_scripts

RAW = dict(
    talents={"tabs": [], "class": "priest"},
    level=40,
    spellbook=[
        dict(
            name=name,
            rank="",
            passive=False,
            power_cost=40,
            power_type="mana",
            max_range_yards=30,
            description="",
        )
        for name in (
            "Vampiric Embrace",
            "Shadowform",
            "Power Word: Shield",
            "Mind Blast",
            "Shadow Word: Pain",
            "Mind Flay",
            "Smite",
            "Greater Heal",
            "Flash Heal",
        )
    ],
)
TOWN_SRC = {name: f"def {name}(s): return 'done'" for name in TOWN}
TRIALS = Path(__file__).parents[2] / "docs/rotation-trials"
TYPED = """def prepare(s):
    return Action.DONE

def combat(s):
    if 'Vampiric Embrace' in s.ready and 'Vampiric Embrace' not in s.target_effects:
        return 'Vampiric Embrace'
    return Action.BASIC

def recover(s):
    if s.power_fraction < 1.0 and Action.DRINK in s.ready:
        return Action.DRINK
    return Action.DONE
"""


def test_recorded_failures_rejected_before_replay_and_good_revision_still_works():
    def skills(name):
        return functions((TRIALS / name).read_text(), PHASES)

    original = skills("series/Shadow.py.txt")
    fresh = skills("reasoning/fresh.py.txt")
    retry = skills("reasoning/retry/retry.py.txt")
    good = skills("reasoning/prior.py.txt")
    first = SkillLab(TOWN_SRC | original, RAW, [])
    with pytest.raises(ValueError, match=r"recover line .*power_fraction"):
        first.edit_skill("recover", fresh["recover"])
    start = dict(hp=1137, max_hp=1137, power=1, max_power=2011, buffs=[])
    action = dict(before=start, ready=["drink", "wait", "done"], command="done")
    event = dict(skill="recover", start=start, actions=[action])
    lab = SkillLab(TOWN_SRC | fresh, RAW, [[event]])
    with pytest.raises(ValueError, match=r"combat line .*Vampiric Embrace.*target_effects"):
        lab.edit_skill("combat", retry["combat"])
    assert not first.drafts and not lab.drafts
    assert lab.edit_skill("recover", good["recover"])["changes"][0]["revision"] == "drink"


def test_enums_in_every_phase_and_live_readiness():
    assert not check(RAW, TYPED, cycle=True)["errors"]
    script = EncounterScript(TYPED, cycle=True)
    state = dict(power=1, max_power=2011, ready={"drink", "done"})
    assert script.decide(state, phase="recover") == "drink"
    state.update(power=2011)
    assert script.decide(state, phase="recover") == "done"
    state.update(power=1, ready={"done"})
    assert script.decide(state, phase="recover") == "done"
    assert script.decide(state, phase="prepare") == "done"
    state.update(ready={"basic", "Vampiric Embrace"}, debuffs=set())
    assert script.decide(state) == "Vampiric Embrace"
    state["debuffs"].add("Vampiric Embrace")
    assert script.decide(state) == "basic"
    state["ready"].remove("basic")
    with pytest.raises(ValueError, match="unavailable command"):
        script.decide(state)
    probes = {s["power"] for phase, s in cycle_probes(RAW) if phase == "recover"}
    assert {0, 1, 900, 1799, 1800} <= probes


@pytest.mark.parametrize(
    ("expression", "error"),
    [
        ("s.power_points < s.health_fraction", "incompatible units"),
        ("s.power_points + s.distance_yards > 0", "incompatible units"),
        ("s.power < 1", "s.power_points"),
        ("s.health_fraction < 75", "0..1"),
        ("s.casting + 2 > 0", "expected a number"),
        ("s.power_fraction in s.ready", "expected command"),
        ("Action.EAT in s.target_effects", "not an effect"),
        ("'Shadowform' in s.target_effects", "self_effects"),
        ("'Vampiric Embrace' in s.ready", "not a recover command"),
        ("'Drik' in s.ready", "Allowed"),
        ("Action.DIRNK in s.ready", "unknown Action"),
        ("Action.__class__", "unknown Action"),
        ("Action.DRINK.value", "invalid Attribute"),
        ("Action.DRINK()", "invalid Call"),
        ("s.self_effects < s.ready", "expected a number"),
        ("s.hp", "expected a boolean"),
        ("s.health_fraction and s.ready", "expected a boolean"),
    ],
)
def test_invalid_expressions_in_unprobed_branches(expression, error):
    source = TYPED.replace("s.power_fraction < 1.0", f"s.distance == 123 and ({expression})")
    assert error in check(RAW, source, cycle=True)["errors"][0]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("cmd = Action.MOVE if s.combat else Action.DONE\n    return cmd", "not a recover command"),
        (
            "power = s.power\n    threshold = 1.0\n"
            "    return 'done' if power < threshold else 'wait'",
            "power_fraction",
        ),
        ("if s.combat: cmd = 'done'\n    return cmd", "possibly unassigned"),
        ("if s.combat: return Action.DONE", "path ends"),
        ("Action = 3\n    return 'done'", "invalid Assign"),
        ("return 3", "expected command"),
    ],
)
def test_assignments_and_control_flow(body, error):
    source = TYPED.split("def recover")[0] + "def recover(s):\n    " + body
    assert error in check(RAW, source, cycle=True)["errors"][0]


def test_town_enums_and_build_specific_prompt():
    action = dict(command="done", ready=["done", "move"], distance=8)
    lab = SkillLab(
        TOWN_SRC | functions(TYPED, PHASES), RAW, [[dict(skill="navigate", actions=[action])]]
    )
    with pytest.raises(ValueError, match="not a navigate command"):
        lab.edit_skill("navigate", "def navigate(s): return Action.CLAIM")
    lab.edit_skill(
        "navigate", "def navigate(s): return Action.MOVE if s.distance_yards > 4 else Action.DONE"
    )
    nav = town_scripts(lab.drafts[1].town)["navigate"]
    assert nav.decide(dict(ready={"move"}, distance=8)) == "move"
    docs = {name: lab.read_skill(name) for name in lab.sources}
    assert "Action.CLAIM" in docs["quest"]["api"]
    assert "Vampiric Embrace" in docs["combat"]["api"]
    assert "Vampiric Embrace" not in docs["prepare"]["api"]
    assert "Action.DRINK" in docs["recover"]["api"]
    assert "power_fraction" in initial_messages(RAW, cycle=True)[0]["content"]


def test_supply_effects_reach_cycle_and_review_prompts():
    lab = SkillLab(TOWN_SRC | functions(TYPED, PHASES), RAW, [])
    overview = lab.overview()["implementations"]
    for text in (
        initial_messages(RAW, cycle=True)[0]["content"],
        overview["prepare"]["api"],
        overview["recover"]["api"],
        lab.call(dict(tool="read_skill", skill="recover"))["api"],
    ):
        assert "Action.EAT ('eat') consumes food to restore health" in text
        assert "Action.DRINK ('drink') consumes water or juice to restore mana" in text
        assert "Drinks do not restore rage" in text
        assert "31 seconds" in text
    assert "Action.DRINK" not in overview["combat"]["api"]
    assert "Action.EAT" not in initial_messages(RAW)[0]["content"]

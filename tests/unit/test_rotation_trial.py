import pytest

from wowswarm.evaluation.encounter_script import EncounterScript
from wowswarm.evaluation.rotation_trial import abilities, available, check, matched_mages, profile


def spell(name, rank=1, **kw):
    return (
        dict(
            name=name,
            rank=f"Rank {rank}",
            power_type="mana",
            power_cost=100,
            max_range_yards=30,
            description="damage",
            passive=False,
            ready=True,
        )
        | kw
    )


def mage(tree, active):
    return {
        "level": 40,
        "talents": {
            "class": "mage",
            "tabs": [
                dict(
                    name=tree,
                    talents=[
                        dict(name=name, current_rank=1, ranks=[dict(description=name)])
                        for name in (active, "Improved " + tree)
                    ],
                )
            ],
        },
        "spellbook": [
            spell("Bolt", 2),
            spell("Bolt"),
            spell(active),
            spell("Improved " + tree, passive=True),
        ],
    }


def test_matched_spellbooks_preserve_passives_and_original_input():
    fire = mage("Fire", "Combustion")
    frost = mage("Frost", "Ice Barrier")
    pair = matched_mages(fire, frost)
    a, b = [profile(m) for m in pair.values()]
    assert a["spellbook"] == b["spellbook"] == {"Bolt": ["Rank 2", 100, 30, "damage"]}
    assert a["learned_talents"] != b["learned_talents"]
    assert list(profile(fire)["spellbook"]) == ["Bolt", "Combustion"]


def test_runtime_checks_the_current_ready_set_even_after_successful_probes():
    source = """def rotation(s):
    if 'Bolt' in s.ready and 'Bolt' not in s.debuffs:
        return 'Bolt'
    return 'basic'
"""
    raw = mage("Fire", "Combustion")
    assert not check(raw, source)["errors"]
    assert check(raw, source.replace("return 'basic'", "return 'Improved Fire'"))["errors"]
    assert check(raw, "def rotation(s): return 'Bolt'")["invalid"] > 0
    s = dict(ready={"Bolt", "basic"}, debuffs=set())
    script = EncounterScript(source, rotation=True)
    assert script.decide(s) == "Bolt"
    s["debuffs"].add("Bolt")
    assert script.decide(s) == "basic"
    s["ready"].clear()
    with pytest.raises(ValueError, match="unavailable"):
        script.decide(s)


def test_cooldown_cost_range_and_form():
    book = abilities(
        [spell("Smite"), spell("Blast", ready=False), spell("Bolt", min_range_yards=5)]
    )
    state = dict(buffs={"Shadowform"}, power=0, distance=2)
    assert available(book, state) == {"wait", "basic"}
    assert available(book, state, live=True) == {"wait", "basic"}
    state.update(power=200, distance=10)
    assert available(book, state, live=True) == {"wait", "basic", "Bolt"}
    assert available(book, state) == {"wait", "basic", "Bolt", "Blast"}


@pytest.mark.parametrize(
    "source",
    [
        "def rotation(s, routes): return 'wait'",
        "def rotation(s): return s.shot_ready",
        "def rotation(s): return s.__dict__",
        "def rotation(s): return s.cast('Bolt')",
        "def rotation(s):\n    for r in routes: return r.id",
        "def rotation(s): return 'basic'\ndef rotation(s): return 'wait'",
    ],
)
def test_rotation_has_no_client_or_routes(source):
    with pytest.raises(ValueError):
        EncounterScript(source, rotation=True)


CYCLE = """
def prepare(s):
    if 'Ice Armor' in s.ready and 'Ice Armor' not in s.buffs:
        return 'Ice Armor'
    return 'done'

def combat(s):
    if 'Bolt' in s.ready:
        return 'Bolt'
    return 'basic'

def recover(s):
    if s.power < s.max_power and 'drink' in s.ready:
        return 'drink'
    return 'done'
"""


def test_cycle_decisions_follow_carry_over_and_ready_sets():
    from wowswarm.evaluation.rotation_trial import outside_ready

    raw = mage("Frost", "Ice Armor")
    book = abilities(raw["spellbook"])
    assert not check(raw, CYCLE, cycle=True)["errors"]
    script = EncounterScript(CYCLE, cycle=True)
    state = dict(hp=1, power=200, max_power=200, distance=3, buffs=set(), combat=False)
    state["ready"] = outside_ready(book, state, {"eat", "drink"})
    assert state["ready"] == {"Ice Armor", "wait", "done"}
    assert script.decide(state, phase="prepare") == "Ice Armor"
    state["buffs"].add("Ice Armor")
    assert script.decide(state, phase="prepare") == "done"
    state["ready"] = available(book, state)
    assert script.decide(state) == "Bolt"
    state.update(power=80, hp=0.5)
    state["ready"] = outside_ready(book, state, {"eat", "drink"})
    assert state["ready"] == {"eat", "drink", "wait", "done"}
    assert script.decide(state, phase="recover") == "drink"
    state["ready"] = outside_ready(book, state, set())
    assert script.decide(state, phase="recover") == "done"
    with pytest.raises(ValueError, match="unavailable"):
        script.decide(state, phase="combat")


@pytest.mark.parametrize(
    "source",
    [
        CYCLE.replace("def recover(s):", "def other(s):"),
        CYCLE.replace("def prepare(s):", "def prepare(s, routes):"),
        CYCLE.replace("s.buffs", "s.__dict__"),
        CYCLE.replace("s.buffs", "s.get_buffs()"),
        CYCLE.replace("s.buffs", "routes"),
        CYCLE + "\ndef combat(s): return 'basic'",
    ],
)
def test_each_phase_is_sandboxed(source):
    with pytest.raises(ValueError):
        EncounterScript(source, cycle=True)


def test_cycle_rejects_nonterminating_preparation_and_wrong_phase():
    raw = mage("Frost", "Ice Armor")
    for source in (
        CYCLE.replace(" and 'Ice Armor' not in s.buffs", ""),
        CYCLE.replace("return 'done'", "return 'wait'"),
        CYCLE.replace("return 'done'", "return 'basic'"),
        CYCLE.replace("return 'basic'", "return 'done'"),
    ):
        assert check(raw, source, cycle=True)["errors"]


def test_review_changes_only_recovery_and_keeps_diagnosis():
    from wowswarm.evaluation.rotation_trial import replace_recovery

    original = "# def recover(s) is last\n" + CYCLE
    draft = "# diagnosis\ndef recover(s): return 'done'"
    revised = replace_recovery(original, draft)
    assert revised == original.rsplit("def recover(", 1)[0] + draft + "\n"
    state = dict(power=0, max_power=100, ready={"drink", "done"})
    assert EncounterScript(original, cycle=True).decide(state, phase="recover") == "drink"
    assert EncounterScript(revised, cycle=True).decide(state, phase="recover") == "done"


@pytest.mark.parametrize(
    "draft",
    [
        "def combat(s): return 'wait'",
        "def recover(s): return 'done'\ndef prepare(s): return 'done'",
        "def recover(s): return s.client",
        "def recover(s): return open('anything')",
    ],
)
def test_review_rejects_changes_outside_recovery_sandbox(draft):
    from wowswarm.evaluation.rotation_trial import replace_recovery

    with pytest.raises(ValueError):
        replace_recovery(CYCLE, draft)

import pytest

from wowswarm.evaluation.encounter_script import PHASES
from wowswarm.evaluation.skill_review import (
    TOWN,
    compare_decisions,
    functions,
    index,
    inspect,
    replace_skill,
    town_scripts,
)


def test_unranked_history_and_paging():
    state = dict(hp=10, power=5)
    sample = dict(target="inn", start=state, end=state, seconds=1, actions=list(range(7)))
    first = dict(sample, skill="navigate", result="arrived")
    second = dict(sample, skill="quest", result="accepted")
    history = index([[first], [second]])["history"]
    assert [row[:3] for row in history] == [[1, 1, "navigate"], [2, 2, "quest"]]
    events = [first, second]
    page = inspect([2], events)[0]
    assert page["actions"] == list(range(5))
    assert inspect([2], events, page["next"])[0]["actions"] == [5, 6]
    for invalid in ([0], [1] * 5, [3], []):
        with pytest.raises(ValueError):
            inspect(invalid, events)


def test_any_skill_can_be_replaced_in_isolation():
    raw = dict(spellbook=[], talents={"class": "priest"})
    sources = {n: f"def {n}(s): return 'done'" for n in (*TOWN, *PHASES)}
    sources["combat"] = "def combat(s): return 'basic'"
    for selected in sources:
        draft = sources[selected].replace("return", "x = 1; return")
        town, field = replace_skill(sources, selected, draft, raw)
        assert functions(town, TOWN) | functions(field, PHASES) == {**sources, selected: draft}
    with pytest.raises(ValueError):
        replace_skill(sources, "browse", "def quest(s): return 'done'", raw)
    with pytest.raises(ValueError):
        replace_skill(sources, "browse", "def browse(s): return s.client", raw)
    with pytest.raises(ValueError):
        town_scripts(town)["quest"].decide(dict(ready={"talk"}))


def test_replay_detects_changed_and_equivalent_logic_and_fails_closed():
    sources = {n: f"def {n}(s): return 'done'" for n in PHASES}
    sources["combat"] = "def combat(s): return 'basic'"
    original = "\n".join(sources.values())
    state = dict(max_hp=100, max_power=100)
    action = dict(
        command="basic", ready=["basic", "wait"], hp=50, power=10, distance=2, buffs=[], debuffs=[]
    )
    event = dict(skill="combat", start=state, actions=[action])
    behavior = original.replace("return 'basic'", "return 'wait' if s.distance > 3 else 'basic'")
    (row,) = compare_decisions(original, behavior, [[event]], "combat")
    assert row["original"] == row["revision"] == "basic"
    action["distance"] = 4
    (row,) = compare_decisions(original, behavior, [[event]], "combat")
    assert row["revision"] == "wait"
    with pytest.raises(ValueError, match="mismatch"):
        compare_decisions(behavior, original, [[event]], "combat")
    with pytest.raises(ValueError, match="invalid decision"):
        compare_decisions(
            original, behavior.replace("s.distance", "s.enemies"), [[event]], "combat"
        )
    with pytest.raises(ValueError, match="Same code"):
        replace_skill(sources, "combat", "# no change\n" + sources["combat"], {})


def test_expanded_index_includes_all_skills_without_selection():
    state = dict(hp=10, power=20)
    action = dict(command="done", ready=["done", "other"])
    events = [
        dict(
            skill=name,
            start=state,
            end=state,
            actions=[action],
            result="done",
            target="x",
            seconds=1,
        )
        for name in (*TOWN, *PHASES)
    ]
    plain = index([events])
    full = index([events], expanded=True)
    for before, after in zip(plain["history"], full["history"], strict=True):
        assert before == after[:-3]
        assert after[-2:] == ["done", ["done", "other"]]


def test_combat_replay_retains_target_and_encounter_observations():
    source = """
def prepare(s): return 'done'
def combat(s):
    if s.enemy_hp < 0.25 and s.combat and s.casting and s.enemies > 1:
        return 'wait'
    return 'basic'
def recover(s): return 'done'
"""
    action = dict(
        command="wait",
        ready=["wait", "basic"],
        hp=100,
        power=30,
        distance=4,
        enemy_hp=0.2,
        combat=True,
        casting=True,
        enemies=2,
        buffs=[],
        debuffs=[],
    )
    event = dict(skill="combat", start=dict(max_hp=100, max_power=100), actions=[action])
    (row,) = compare_decisions(source, source.replace("0.25", "0.10"), [[event]], "combat")
    assert row["original"] == "wait" and row["revision"] == "basic"
    del action["casting"]
    with pytest.raises(ValueError, match="invalid decision"):
        compare_decisions(source, source, [[event]], "combat")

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


def test_successful_activity_retains_gross_changes_and_item_starts_without_inferring_stock():
    full = dict(hp=100, power=75)
    use = dict(
        command="eat", before=dict(hp=60, power=70), receipt=dict(item="one", result="started")
    )
    actions = [
        dict(
            command="buff", ready=["buff"], before=full, receipt=dict(spell=12, result="launched")
        ),
        use,
        dict(command="eat", before=full, receipt=dict(item="two", result="failed")),
        dict(use, receipt=dict(item="two", result="launched")),
    ]
    event = dict(
        skill="prepare",
        start=full,
        end=full,
        actions=actions,
        target="first",
        seconds=5,
        result="done",
    )
    view = index([[event]], expanded=True)
    changes = view["history"][0][view["columns"].index("observed changes")]
    assert changes == dict(
        hp_lost=80, hp_gained=80, power_lost=10, power_gained=10, item_uses={"eat": 2}
    )
    assert "observed changes" not in index([[event]], deltas=False)["columns"]


def test_inventory_delta_uses_observed_counts_and_handles_partial_observations():
    start = dict(hp=100, power=5, money=50, inventory_counts={"123": 3, "321": 2, "1": 1})
    end = dict(hp=90, power=5, money=43, inventory_counts={"123": 1, "9": 2, "1": 1})
    event = dict(
        skill="combat",
        start=start,
        end=end,
        target="x",
        seconds=2,
        result="kill",
        actions=[dict(command="basic", hp=75, power=15), dict(command="wait")],
    )
    view = index([[event]])
    assert view["history"][0][-1] == dict(
        hp_lost=25,
        hp_gained=15,
        power_gained=10,
        power_lost=10,
        money_lost=7,
        inventory_delta={"123": -2, "321": -2, "9": 2},
    )
    del end["inventory_counts"]
    assert "inventory_delta" not in index([[event]])["history"][0][-1]

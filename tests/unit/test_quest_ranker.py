"""Offline binding tests and an opt-in replay with the trained CPU checkpoint."""

import random
from types import SimpleNamespace

from wowswarm.evaluation.quest_actions import action, make_group, pair, verified_tool


def test_ranker_input_contains_only_visible_fields():
    candidate = action("use", "Bird", False, "Charm", "Use on a corpse.")
    candidate.update(id=12345, family="secret", correct=True)
    doc, option = pair("Help the birds.", False, candidate)
    assert doc == "Objective pending. Help the birds."
    assert option == "use Charm on Bird (dead). Use on a corpse."
    assert pair("Help the birds.", True, candidate)[0] != doc
    assert "near Bird" in pair("", False, dict(candidate, implicit=True))[1]


def test_counterfactual_life_states_and_other_valid_targets():
    row = dict(id=1, split="test", family=1)
    valid = {("One", False), ("Two", False)}
    group = make_group(
        row,
        "use",
        valid,
        ["one", "Two", "Other", "Other", "Third"],
        random.Random(1),
        "item_required_target",
    )
    candidates = group["candidates"]
    assert len(candidates) == 6
    assert [i for i, a in enumerate(candidates) if (a["target"], a["alive"]) in valid] == [
        group["correct"]
    ]
    assert len({(a["target"], a["alive"]) for a in candidates}) == 6
    assert len({a["target"] for a in candidates}) == 3


def test_no_false_negative_when_both_life_states_work():
    group = make_group(
        dict(id=1, family=1, split="dev"),
        "use",
        {("Bird", True), ("Bird", False)},
        ["Bird", "A", "B", "C", "D", "E"],
        random.Random(1),
        "spell_script_target",
    )
    assert sum(a["target"] == "Bird" for a in group["candidates"]) == 1


def test_item_restrictions_require_compatible_spell_and_unconditional_binding():
    labels = dict(
        supplied=[dict(name="Tool", activations=[5])],
        tool_target=[
            dict(name="Bird", mode=2, via="item_required_target"),
            dict(name="Wolf", mode=1, via="spell_script_target"),
        ],
    )
    catalog = {
        5: SimpleNamespace(
            description="Tooltip", nearby_entry=False, around_caster=False, caster_only=False
        )
    }
    assert verified_tool(labels, ({5: {1}}, {}, catalog)) is None
    assert verified_tool(labels, ({5: {25}}, {}, catalog))[1] == {("Bird", False)}
    assert verified_tool(labels, ({5: {38}}, {5: [(1, 3, 9, 0)]}, catalog)) is None
    assert verified_tool(labels, ({5: {38}}, {5: [(1, 3, 0, 0)]}, catalog))[1] == {("Wolf", True)}


def test_proxy_or_mixed_counter_does_not_supply_combat_labels():
    from wowswarm.evaluation.quest_actions import direct_kills

    label = {"creature": [dict(id=3, name="Wolf")]}
    assert direct_kills(label, 0, {3}) == {("Wolf", True)}
    assert not direct_kills(label, 2, {3})
    assert not direct_kills(dict(label, supplied=[1]), 0, {3})
    assert not direct_kills(dict(label, spell=[4]), 0, {3})
    assert not direct_kills(label, 0, {})
    label["creature"].append(dict(id=4, name="Event credit"))
    assert not direct_kills(label, 0, {3})


def test_verifier_rejects_hidden_second_positive():
    import pytest

    from wowswarm.evaluation.quest_actions import verify_group

    row = dict(
        id=1, split="dev", family=1, labels=dict(recipient=[dict(kind="creature", name="A")])
    )
    g = make_group(
        row, "turn_in", {("A", True)}, list("BCDEF"), random.Random(2), "creature_involvedrelation"
    )
    verify_group(g, row)
    row["labels"]["recipient"].append(dict(kind="creature", name="E"))
    with pytest.raises(ValueError, match="Invalid action group"):
        verify_group(g, row)


def test_frozen_weights_change_live_planner_binding():
    import asyncio
    import os

    import pytest

    from wowswarm.evaluation.local_tasks import LocalQuestPlanner
    from wowswarm.runtime.skill_effects import STARTER_EFFECTS

    if not os.environ.get("WOWSWARM_RANKER_ROOT"):
        pytest.skip("requires the external CPU checkpoint")

    from wowswarm.evaluation.quest_ranker import load

    score, threshold = load()
    planner = LocalQuestPlanner(sustained=True)
    state = dict(
        character=dict(map_id=1, guid="0xA", alive=True),
        quest_log={1: {}},
        quests={1: dict(title="Cutting Teeth")},
        nearby=[
            dict(type="creature", name=name, guid=guid, distance=3, alive=True)
            for name, guid in [("Scorpid Worker", "0xB"), ("Mottled Boar", "0xC")]
        ],
    )

    async def decide():
        while not await planner.prepare(state, {}, score, threshold):
            pass
        return planner.choose(state, [], {}, STARTER_EFFECTS.get)[0]

    for target, guid in [("Mottled Boars", "0xC"), ("Scorpid Workers", "0xB")]:
        state["quests"][1]["objective_text"] = f"Kill 10 {target}, then return to Gornek."
        selected = asyncio.run(decide())
        assert selected.skill == "fight" and selected.inputs == {"target": guid}
    # A cached score never retains the disappeared spawn's identity.
    state["nearby"][0]["guid"] = "0xD"
    assert asyncio.run(decide()).inputs == {"target": "0xD"}

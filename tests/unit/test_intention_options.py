import pytest

from wowswarm.evaluation.intention_options import IntentionOptions
from wowswarm.evaluation.quest_baseline import _planner_response_schema


def proposal(**kwargs):
    return {
        "objective": "Earn credit",
        "prerequisites": [],
        "progress": "XP gained",
        "reconsider_when": ["dead"],
        "fallback": "Find a safer area",
        **kwargs,
    }


def test_quest_selectors_freeze_observed_identity_even_if_titles_collide():
    snapshot = {
        "quests": {21: {"title": "Orders"}, 13: {"title": "Orders"}},
        "quest_log": {21: {}},
        "dialog": {"quest_id": 13, "title": "Orders"},
    }
    options = IntentionOptions(snapshot)
    assert "accept Orders [#21]" not in options.proofs
    assert "credit Orders [#21]" in options.proofs
    assert "dialog opened" not in options.proofs
    snapshot["dialog"]["quest_id"] = 21
    with pytest.raises(ValueError, match="this turn"):
        options.resolve(proposal(progress="accept Orders"))
    selected = options.resolve(proposal(progress="accept Orders [#13]"))
    assert selected["progress"] == {"event": "quest_accepted", "match": {"quest_id": 13}}
    assert selected["max_unproven_attempts"] == 6


def test_craft_receipt_is_distinct_from_inventory_increase():
    options = IntentionOptions(
        {
            "recipes": [
                {"recipe": 123, "name": "Potion", "outputs": [{"entry": 999, "name": "Potion"}]}
            ]
        }
    )
    selected = options.resolve(
        proposal(
            prerequisites=["can craft Potion"], progress="craft Potion", max_unproven_attempts=2
        )
    )
    assert selected["progress"] == {"event": "crafted", "match": {"recipe": 123}}
    assert selected["prerequisites"][0]["path"] == ["recipes", "123", "can_craft"]
    assert selected["max_unproven_attempts"] == 2
    assert options.resolve(proposal(progress="more Potion"))["progress"] == {
        "path": ["inventory", "999"],
        "op": "increase",
    }


def test_first_goal_and_reconsideration_are_distinct_schema_requirements():
    def action(**kwargs):
        schema = _planner_response_schema(control=IntentionOptions({}), **kwargs)
        return next(c for c in schema["anyOf"] if c["properties"]["action"]["const"] == "fight")

    first = action(need_intention=True)
    assert {"intention", "stance"}.issubset(first["required"])
    later = action(reconsider=True)
    assert "intention_mode" in later["required"]
    assert "pursue" not in later["properties"]["intention_mode"]["enum"]
    assert "intention" not in later["required"]

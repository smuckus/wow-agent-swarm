import asyncio

import pytest

from wowswarm.client.objects import UNIT_NPC_FLAG_REPAIR, UNIT_NPC_FLAG_VENDOR
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.runtime.consequences import Horizon, context, effects
from wowswarm.runtime.prediction import WINDOWS, Example, OutcomeModel, features
from wowswarm.runtime.services import sale_stacks
from wowswarm.runtime.skill_effects import STARTER_EFFECTS


def npc(x):
    return dict(map_id=0, position=dict(x=x, y=0, z=0), npc_flags=UNIT_NPC_FLAG_VENDOR)


@pytest.fixture
def state():
    return dict(
        character=dict(map_id=0, guid="0xA", alive=True, position=dict(x=0, y=0, z=0), money=1000),
        inventory=[
            dict(
                guid=f"0x{i}",
                entry=i,
                quality="poor",
                count=2,
                name="Scrap",
                category="Miscellaneous",
                sell_price=i,
            )
            for i in range(1, 6)
        ],
        storage_capacity=dict(free_slots=0),
        quest_log={},
        quests={},
        nearby=[],
    )


def choose(p, s, m, seen):
    options = {"talk": ("target", []), "approach_known_target": ("target", list(seen))}
    return p.choose(s, [], options, lambda n: STARTER_EFFECTS.get(n, ()), m, sightings=seen)[0]


def sale_inputs(state, item="0x1"):
    return features(state) | context(state, "skill:sell", dict(item=item, count=2))


def test_trip_then_sale_by_exact_stack(state):
    p = LocalQuestPlanner(sustained=True)
    m = OutcomeModel()
    m.learn(Example("skill:sell", sale_inputs(state), {"work_120s": 1}))
    seen = {"island": npc(10), "store": npc(70)}

    class Routes:
        async def walkable_route(self, dest):
            return [(0, 0, 0), (10, 200, 0), dest] if dest[0] == 10 else [(0, 0, 0), dest]

    async def preview():
        assert await p.adventure.inventory.preview(Routes(), state, seen, False, True)
        assert not await p.adventure.inventory.preview(Routes(), state, seen, False, True)

    asyncio.run(preview())
    travel = choose(p, state, m, seen)
    assert travel.skill == "approach_known_target" and travel.inputs == {"target": "store"}
    assert all(k[0] != "sell" for k in p.adventure.inventory.gains)
    state["nearby"] = [dict(name="Store", guid="0xF", distance=2, alive=True, is_vendor=True)]
    sale = choose(p, state, m, seen)
    assert sale.skill == "sell" and sale.inputs["target"] == "Store"
    assert sale.inputs["item"] in {r["guid"] for r in state["inventory"]}
    assert sale.inputs["count"] == 2


def test_learned_outcomes_can_justify_travel_before_full(state):
    state["storage_capacity"]["free_slots"] = 2
    p = LocalQuestPlanner(sustained=True)
    m = OutcomeModel()
    seen = {"store": npc(70)}
    assert (choice := choose(p, state, m, seen)) is None or choice.skill != "approach_known_target"
    m.learn(Example("skill:sell", sale_inputs(state), {"work_120s": 1}))
    assert choose(p, state, m, seen).skill == "approach_known_target"
    assert (
        choice := choose(p, state, m, {"store": npc(1000)})
    ) is None or choice.skill != "approach_known_target"


def test_repair_uses_same_memory_and_excludes_unreachable(state):
    state.update(inventory=[], equipment=[dict(guid="0x8", broken=True, slot_name="legs")])
    p = LocalQuestPlanner(sustained=True)
    m = OutcomeModel()
    seen = {"smith": npc(70) | dict(npc_flags=UNIT_NPC_FLAG_REPAIR)}
    assert choose(p, state, m, seen).inputs == dict(target="smith")

    class Routes:
        async def walkable_route(self, dest):
            return None

    asyncio.run(p.adventure.inventory.preview(Routes(), state, seen, False, True))
    assert (choice := choose(p, state, m, seen)) is None or choice.skill != "approach_known_target"


def test_personal_use_and_item_class_are_features_not_vetoes(state):
    state.update(
        quest_log={7: dict(complete=True)},
        quests={7: dict(objectives=[dict(required_item_id=1)])},
        recipes=[dict(reagents=[dict(item=2)])],
    )
    state["inventory"][2].update(activation="use")
    state["inventory"][3].update(inventory_type=5, category="Armor", quality="rare")
    state["inventory"][4].update(inventory_type=18, category="Bag", quality="uncommon")
    assert len(sale_stacks(state)) == 5
    for i, key in enumerate(
        ("sale_objective", "sale_reagent", "sale_usable", "sale_wearable", "sale_wearable"), 1
    ):
        assert context(state, "skill:sell", {"item": f"0x{i}"})[key] == 1
    state.update(equipment=[state["inventory"][3]])
    state["inventory"][4]["equipped_bag"] = True
    state["inventory"][0]["count"] = 0
    state["inventory"][1]["sell_price"] = 0
    assert [row["stack"] for row in sale_stacks(state)] == ["0x3"]


@pytest.mark.parametrize(
    "remaining,events,expected",
    [(2, [], 2), (0, [], None), (3, ["item_sold"], None), (3, ["item_equipped"], None)],
)
def test_slot_forecast_excludes_full_bags_and_capacity_changes(state, remaining, events, expected):
    state["storage_capacity"]["free_slots"] = 4
    h = Horizon(0, "journal", 0, state)
    after = state | dict(
        journal_id="journal",
        event_sequence=len(events),
        storage_capacity=dict(free_slots=remaining),
    )
    labels = h.observe(
        WINDOWS[0], after, [dict(kind=e, sequence=i + 1) for i, e in enumerate(events)]
    )
    assert labels.get(f"slots_used_{WINDOWS[0]}s") == expected


def test_sale_cash_is_not_progress_but_other_earnings_and_quest_progress_count(state):
    receipt = dict(kind="item_sold", money_received=16, sequence=1)
    after = state | dict(
        character=state["character"] | dict(money=1016), journal_id="j", event_sequence=1
    )
    assert effects(state, after, [receipt])["work"] == 0
    h = Horizon(0, "j", 0, state)
    assert h.observe(5, after, [receipt])["work_5s"] == 0
    after["event_sequence"] = 2
    assert h.observe(30, after, [dict(kind="quest_rewarded", sequence=2)])["work_30s"] == 1
    after["character"]["money"] += 1
    assert effects(state, after, [receipt])["work"] == 1


def test_old_sale_credit_does_not_teach_liquidation(state):
    m = OutcomeModel()
    x = sale_inputs(state)
    m.learn(Example("skill:sell", x, dict(money=16, work=1, work_120s=1, xp_120s=8)))
    assert m.predict("skill:sell", x).mean == dict(money=16, xp_120s=8)


@pytest.mark.parametrize("free", [0, 1, 4])
def test_same_space_different_experience_changes_decision(state, free):
    state["storage_capacity"]["free_slots"] = free
    state["nearby"] = [dict(name="Store", guid="0xF", distance=2, alive=True, is_vendor=True)]
    for progress in (False, True):
        p = LocalQuestPlanner(sustained=True)
        m = OutcomeModel()
        m.learn(Example("skill:loot", features(state), {"slots_used_120s": 0.61}))
        m.learn(
            Example(
                "skill:sell",
                sale_inputs(state),
                {
                    "effect:sold": 1,
                    "work_120s": int(progress),
                    "seconds": 1,
                },
            )
        )
        choice = choose(p, state, m, {"far": npc(600)})
        assert (choice is not None and choice.skill == "sell") is progress
        assert len(p.adventure.inventory.gains) == 5


def test_experience_changes_choice_between_same_price_stacks(state):
    state["nearby"] = [dict(name="Store", guid="0xF", distance=2, alive=True, is_vendor=True)]
    state["inventory"] = state["inventory"][:2]
    for item in state["inventory"]:
        item.update(category="Bag", quality="uncommon", inventory_type=18, sell_price=5)
    p = LocalQuestPlanner(sustained=True)
    m = OutcomeModel()
    first = choose(p, state, m, {})
    assert first.skill == "sell"
    for i in state["inventory"]:
        args = dict(item=i["guid"], count=2)
        inputs = features(state) | context(state, "skill:sell", args)
        m.learn(
            Example(
                "skill:sell",
                inputs,
                {"work_120s": int(i["guid"] != first.inputs["item"]), "seconds": 1},
            )
        )
    second = choose(p, state, m, {})
    assert second.skill == "sell" and second.inputs["item"] != first.inputs["item"]


def test_capacity_feedback_changes_disposition_and_travel_tradeoff(state):
    m = OutcomeModel()
    p = LocalQuestPlanner(sustained=True)
    choose(p, state, m, {})
    assert p.adventure.inventory.gains.get(("discard", None, "0x1")) is None
    inputs = features(state) | context(state, "skill:loot", {})
    assert inputs["free_slots"] == 0 and inputs["bag_full"]
    y = effects(state, state, [dict(kind="action_failed", reason="inventory_full")])
    assert y["capacity_denied"] and y["loot"] == 0
    m.learn(Example("skill:loot", inputs, y))
    choice = choose(p, state, m, {"far": npc(600)})
    assert choice.skill == "discard" and choice.inputs == dict(item="0x1", count=2)
    state["nearby"] = [
        dict(
            guid="0xA0",
            name="Store",
            type="creature",
            alive=True,
            is_vendor=True,
            distance=1,
            static_faction_reaction="friendly",
        )
    ]
    assert choose(p, state, m, {}).skill == "sell"
    state["storage_capacity"]["free_slots"] = 1
    choose(p, state, m, {})
    assert not any(k[0] == "discard" for k in p.adventure.inventory.gains)

import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.evaluation.quest_baseline import (
    SKILL_SPECS,
    QuestBaseline,
    _observed_skill_inputs,
    _planner_response_schema,
    decision,
)
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.runtime import SkillLibrary, SkillRef


def position(x):
    return {"x": x, "y": 0, "z": 0}


def test_planner_gets_observed_quest_state_and_dialog_without_objective_selection(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.rewards = {}
    baseline.required_rewards = None
    baseline.goal = "Clear Net with Escape Artist."
    baseline.goal_hint = None
    baseline.scenario_skills = None
    baseline.sightings = {}
    baseline.described_skill = None
    baseline.professions = None
    baseline.stalled_skills = frozenset()
    baseline.recent = []
    item_use = {"item_name": "Minor Healing Potion", "entry": 118, "result": "started"}
    baseline.player = SimpleNamespace(events=lambda _: [item_use])
    baseline._observe_rewards = lambda: None
    baseline.memory_path = tmp_path / "sightings.json"
    snapshot = {
        "character": {"map_id": 0, "guid": "01", "in_combat": True},
        "nearby": [
            {
                "type": "creature",
                "name": "Defias Cutpurse",
                "guid": "02",
                "alive": True,
                "target": "01",
                "distance": 4,
            }
        ],
        "dialog": {
            "kind": "request_items",
            "completable": "not_completable",
            "quest_id": 790,
            "quests": [{"quest_id": 790}, {"quest_id": 804}],
        },
        "quest_log": {790: {"counts": [1], "complete": False}},
        "quests": {790: {"objective_text": "Return to Hana'zua", "objectives": []}},
        "spellbook": [
            {"id": spell, "name": "Passive", "passive": True, "power_cost": 0}
            for spell in range(1, 20)
        ] + [{"id": 20589, "name": "Escape Artist", "power_cost": 0, "ready": True}],
        "travel": {
            "places": [{"name": "Brill", "position": position(50)}, {"name": "Unknown endpoint"}]
        },
    }
    context = baseline._supplement(snapshot)
    accepted, offered = context["quests_and_directions"]
    assert accepted["accepted"] is True and accepted["state"]["counts"] == [1]
    assert offered["accepted"] is False and offered["state"] is None
    assert context["current_dialog"]["completable"] == "not_completable"
    assert "next_objective" not in context
    assert "targets" not in accepted
    assert context["known_travel_destinations"] == ["Brill"]
    assert context["active_attackers"] == [{"name": "Defias Cutpurse", "guid": "02", "distance": 4}]
    assert context["spellbook"][0][:2] == [20589, "Escape Artist"]
    assert context["confirmed_item_uses"] == [item_use]


def test_loot_retries_a_matching_container_and_reports_failed_coin_collection():
    async def scenario():
        scopes = []
        for guid in ("01", "02"):
            scopes.append(
                {
                    "name": "Crate",
                    "type": "gameobject",
                    "gameobject_type": 3,
                    "guid": guid,
                    "distance": 1,
                    "position": position(0),
                }
            )
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "loot" and args == (1,):
                return {"result": "failed", "reason": "chest_in_use"}
            if name == "loot":
                return {"result": "opened", "items": [{"item": 790, "slot": 0}], "gold": 5}
            if name == "loot_item":
                return {"result": "stored"}
            if name == "loot_money":
                return {"result": "failed", "reason": "timeout"}
            return {"result": "closed"}

        context = SimpleNamespace(
            snapshot=lambda **_: {"nearby": scopes}, inputs={"target": "Crate"}, action=action
        )
        result = await QuestSkills({}).loot(context)
        assert result.status == "progress"
        assert "timeout" in result.reason
        assert calls == [
            ("loot", (1,)),
            ("loot", (2,)),
            ("loot_item", (0,)),
            ("loot_money", ()),
            ("release_loot", ()),
        ]

    asyncio.run(scenario())


def test_targeted_item_use_requires_a_visible_target():
    async def scenario():
        actions = []
        nearby = []
        context = SimpleNamespace(
            inputs={"item": 117, "target": "Grave"},
            snapshot=lambda **_: {"inventory": [{"entry": 117, "guid": "03"}], "nearby": nearby},
        )

        async def action(name, *args):
            actions.append((name, args))
            return {"result": "launched"}

        context.action = action
        skill = QuestSkills({})
        assert (await skill.use(context)).status == "needs_replan"
        assert not actions
        nearby.append({"name": "Grave", "guid": "02", "type": "gameobject", "distance": 1})
        assert (await skill.use(context)).status == "done"
        assert actions == [("use_item", (3, 2))]

    asyncio.run(scenario())


def test_named_items_and_spells_reach_existing_id_actions():
    async def scenario():
        health = 25
        calls = []
        inventory = [{"entry": 117, "name": "Tough Jerky", "guid": "0x07"}]
        spells = [
            {"id": 133, "name": "Fireball", "rank": "Rank 1", "ready": True},
            {"id": 143, "name": "Fireball", "rank": "Rank 2", "ready": True},
            {"id": 145, "name": "Fireball", "rank": "Rank 3", "ready": False},
        ]

        def snapshot(**_options):
            return {
                "character": {
                    "alive": True,
                    "health": health,
                    "max_health": 100,
                    "name": "Scout",
                    "guid": "0x01",
                },
                "nearby": [],
                "inventory": inventory,
                "spellbook": spells,
            }

        async def action(name, *args):
            nonlocal health
            calls.append((name, args))
            if name == "use_item":
                health = 100
            return {"result": "launched"}

        context = SimpleNamespace(snapshot=snapshot, action=action, inputs={})
        skill = QuestSkills({})
        context.inputs = {"spell": " fireBall "}
        assert (await skill.cast(context)).status == "done"
        context.inputs = {"spell": 133, "target": "self"}
        assert (await skill.cast(context)).status == "done"
        context.inputs = {"spell": 133, "target": "Scout"}
        assert (await skill.cast(context)).status == "done"
        context.inputs = {"item": "Tough Jerky"}
        assert (await skill.rest(context)).status == "done"
        context.inputs = {"item": "Tough Jerky", "target": "0x01"}
        assert (await skill.use(context)).status == "done"
        inventory.append({"entry": 999, "name": "Tough Jerky", "guid": "0x08"})
        assert (await skill.use(context)).status == "needs_replan"
        assert calls == [
            ("cast", (143, None)),
            ("cast", (133, None)),
            ("cast", (133, None)),
            ("use_item", (7,)),
            ("use_item", (7, None)),
        ]

    asyncio.run(scenario())


def test_named_item_inputs_are_advertised_and_validated(tmp_path):
    ref = SkillRef("use", "1")
    library = SkillLibrary(tmp_path / "skills.sqlite", {"use": lambda _: None})
    library.save(ref, "use", input_schema=SKILL_SPECS["use"]["input_schema"])
    snapshot = {
        "character": {"map_id": 0},
        "nearby": [],
        "quest_log": {},
        "inventory": [{"entry": 117, "name": "Tough Jerky"}],
    }
    observed = _observed_skill_inputs(snapshot, {})
    schema = _planner_response_schema(observed_inputs=observed)
    properties = next(
        row["properties"]
        for row in schema["anyOf"]
        if row["properties"]["action"]["const"] == "use"
    )
    assert properties["item"]["enum"] == [117, "Tough Jerky"]
    for value in properties["item"]["enum"]:
        assert library.validate_inputs(ref, {"item": value}) == {"item": value}
    for invalid in ("", 0, True, {"id": 117}):
        with pytest.raises(ValueError):
            library.validate_inputs(ref, {"item": invalid})


def test_known_target_keeps_partial_sighting_then_rechecks_and_chases_a_moving_unit():
    async def scenario():
        character = {"map_id": 0, "position": position(0)}
        target = {
            "name": "Scout",
            "guid": "01",
            "distance": 12,
            "alive": True,
            "position": position(30),
        }
        calls = []
        nearby = []

        async def action(name, x, *_position, **_options):
            assert name == "move_to"
            calls.append(x)
            if len(calls) == 1:
                return {"result": "partial"}
            if len(calls) == 2:
                nearby.append(target)
            elif len(calls) == 3:
                target.update(distance=8, position=position(38))
            else:
                target.update(distance=3)
            return {"result": "arrived"}

        sightings = {"scout": {"position": position(20), "map_id": 0}}
        skill = QuestSkills(sightings)
        ctx = SimpleNamespace(
            inputs={"target": "Scout"},
            snapshot=lambda **_: {"character": character, "nearby": nearby},
            action=action,
        )
        assert (await skill.search(ctx)).status == "progress"
        assert "scout" in sightings
        assert (await skill.goto(ctx)).status == "done"
        assert calls == [20, 20, 30, 38]
        nearby.clear()
        assert (await skill.goto(ctx)).status == "needs_replan"
        assert "scout" not in sightings

    asyncio.run(scenario())


def test_search_skips_corpses_and_resets_when_the_character_changes_maps():
    async def scenario():
        moves = []
        character = {"map_id": 0, "position": position(0)}
        corpse = {"name": "Scout", "guid": "01", "alive": False, "distance": 1}

        async def action(name, x, y, z, **options):
            if name == "project_walkable":
                assert options == {"search": (4.0, 4.0, 10.0)}
                return (x, y, z)
            assert options == {"max_yards": 150.0}
            moves.append((name, x, z))
            return {"result": "arrived"}

        ctx = SimpleNamespace(
            inputs={"target": "Scout"},
            snapshot=lambda **_: {"character": character, "nearby": [corpse]},
            action=action,
        )
        skill = QuestSkills({})
        assert (await skill.search(ctx)).status == "progress"
        character.update(map_id=1, position=position(500))
        assert (await skill.search(ctx)).status == "progress"
        assert len(moves) == 6
        assert moves[0] == ("move_to", 40.0, 0)
        assert moves[3] == ("move_to", 540.0, 0)

    asyncio.run(scenario())


def test_explicit_travel_and_loot_inputs():
    travel = decision('{"action":"travel","destination":"Brill"}')
    assert travel.skill.name == "travel"
    assert travel.inputs == {"destination": "Brill"}
    loot = decision('{"action":"loot","target":"Crate"}')
    assert loot.skill.name == "loot"
    assert loot.inputs == {"target": "Crate"}


def test_goto_uses_a_learned_local_map_pin_when_the_target_is_not_visible():
    async def scenario():
        snapshot = {
            "character": {"map_id": 0},
            "nearby": [],
            "quest_log": {},
            "travel": {"places": [{
                "name": "Deeprun Tram",
                "map_id": 0,
                "position": {"x": 125.0, "y": 50.0},
                "evidence": [{"source": "npc_gossip_poi"}],
            }]},
        }

        async def action(command, destination):
            assert (command, destination) == ("travel_to", "Deeprun Tram")
            return {"result": "arrived"}

        ctx = SimpleNamespace(
            inputs={"target": "Deeprun Tram"}, snapshot=lambda **_: snapshot, action=action
        )
        assert _observed_skill_inputs(snapshot, {})["goto"] == ("target", ["Deeprun Tram"])
        result = await QuestSkills({}).goto(ctx)
        assert result.reason == "Arrived at the learned map pin for Deeprun Tram"

    asyncio.run(scenario())


def test_search_uses_heading_and_skips_off_mesh_or_previously_attempted_points():
    async def scenario():
        requests = []
        moves = []
        character = {"map_id": 0, "position": position(0)}

        async def action(name, x, y, z, **options):
            if name == "project_walkable":
                assert options == {"search": (4.0, 4.0, 10.0)}
                requests.append((x, y, z))
                return None if x == -65 else (x, y, 8)
            assert options == {"max_yards": 150.0}
            moves.append((x, y, z))
            return {"result": "arrived"} if x == -35 else {"result": "no_path", "reason": "wall"}

        ctx = SimpleNamespace(
            inputs={"target": "Vendor", "heading": "S"},
            snapshot=lambda **_: {"character": character, "nearby": []},
            action=action,
        )
        skill = QuestSkills({})
        assert (await skill.search(ctx)).status == "progress"
        exhausted = await skill.search(ctx)
        assert exhausted.status == "needs_replan"
        assert "Reached 1 of 4 walkable waypoints" in exhausted.reason
        assert {round(x) for x, _, _ in requests} == {-35, -65, -82, -95}
        assert all(x != -65 and z == 8 for x, _, z in moves)

        cached = await skill.search(ctx)
        assert cached.status == "needs_replan"
        assert "different position" in cached.reason
        assert (await skill.search(ctx)) == cached
        assert len(requests) == 5
        assert len(moves) == 4

        character["position"] = position(-90)
        assert (await skill.search(ctx)).status == "progress"
        assert len(requests) == 8
        assert all(x < -90 for x, _, _ in requests[5:])

    asyncio.run(scenario())


def test_directed_search_can_step_around_a_walkable_bend():
    async def scenario():
        moves = []
        character = {"map_id": 1, "position": position(0)}

        async def action(name, x, y, z, **kwargs):
            if name == "project_walkable":
                return (0, -25, 0) if abs(x) < 0.01 and y == -25 else None
            assert name == "move_to" and kwargs == {"max_yards": 150.0}
            moves.append((x, y, z))
            character["position"] = {"x": x, "y": y, "z": z}
            return {"result": "arrived"}

        ctx = SimpleNamespace(
            inputs={"target": "Innkeeper", "heading": "NE"},
            snapshot=lambda **_: {"character": character, "nearby": []},
            action=action,
        )
        await QuestSkills({}).search(ctx)
        assert moves == [(0, -25, 0)]

    asyncio.run(scenario())


def test_scout_only_moves_to_projected_ground():
    async def scenario():
        calls = []

        async def action(name, *point, **options):
            assert options == {"search": (4.0, 4.0, 10.0)}
            calls.append((name, point))
            return None

        ctx = SimpleNamespace(
            inputs={"heading": "S", "yards": 50},
            snapshot=lambda: {"character": {"position": position(0)}},
            action=action,
        )
        result = await QuestSkills({}).scout(ctx)

        assert result.status == "needs_replan"
        assert len(calls) == 1
        assert calls[0][0] == "project_walkable"

    asyncio.run(scenario())

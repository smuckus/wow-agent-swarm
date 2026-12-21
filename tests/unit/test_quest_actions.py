import asyncio
from types import SimpleNamespace

from wowswarm.evaluation.quest_baseline import QuestBaseline, decision
from wowswarm.evaluation.quest_skills import QuestSkills


def position(x):
    return {"x": x, "y": 0, "z": 0}


def test_planner_gets_observed_quest_state_and_dialog_without_objective_selection(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.rewards = {}
    baseline.required_rewards = None
    baseline.goal_hint = None
    baseline.scenario_skills = None
    baseline.sightings = {}
    baseline.described_skill = None
    baseline.professions = None
    baseline.stalled_skills = frozenset()
    baseline.recent = []
    baseline._observe_rewards = lambda: None
    baseline.memory_path = tmp_path / "sightings.json"
    snapshot = {
        "character": {"map_id": 0},
        "nearby": [],
        "dialog": {
            "kind": "request_items",
            "completable": "not_completable",
            "quest_id": 790,
            "quests": [{"quest_id": 790}, {"quest_id": 804}],
        },
        "quest_log": {790: {"counts": [1], "complete": False}},
        "quests": {790: {"objective_text": "Return to Hana'zua", "objectives": []}},
        "spellbook": [],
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

        async def action(name, x, y, z):
            if name == "project_walkable":
                return (x, y, z)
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


def test_search_uses_heading_and_skips_off_mesh_or_previously_attempted_points():
    async def scenario():
        requests = []
        moves = []
        character = {"map_id": 0, "position": position(0)}

        async def action(name, x, y, z):
            if name == "project_walkable":
                requests.append((x, y, z))
                return None if x == -65 else (x, y, 8)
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

        await skill.search(ctx)
        await skill.search(ctx)
        assert len(requests) == 5
        assert len(moves) == 4

        character["position"] = position(-90)
        assert (await skill.search(ctx)).status == "progress"
        assert len(requests) == 8
        assert all(x < -90 for x, _, _ in requests[5:])

    asyncio.run(scenario())


def test_scout_only_moves_to_projected_ground():
    async def scenario():
        calls = []

        async def action(name, *point):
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

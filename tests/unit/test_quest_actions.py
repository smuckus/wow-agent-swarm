import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.evaluation.mob_labels import MobLabels
from wowswarm.evaluation.planner_targets import RejectedTargets
from wowswarm.evaluation.quest_baseline import (
    BUILTIN_SKILL_REVISION,
    SKILL_SPECS,
    QuestBaseline,
    TrialTracker,
    _dialog_entries,
    _observed_skill_inputs,
    _planner_response_schema,
    decision,
)
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.runtime import SkillLibrary, SkillRef
from wowswarm.runtime.context import PlannerContext, StateInspection


def position(x):
    return {"x": x, "y": 0, "z": 0}


def test_progress_inspection_distinguishes_craft_and_travel_inputs_from_outcomes():
    snapshot = {
        "recipes": [
            {
                "recipe": 2330,
                "name": "Minor Healing Potion",
                "can_craft": True,
                "outputs": [{"item": 118, "name": "Minor Healing Potion"}],
            }
        ],
        "inventory": [],
        "travel": {"places": [{"name": "Goldshire", "position": position(5)}]},
    }
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.goal, baseline.goal_hint = "Craft a potion, then travel to Goldshire.", None
    baseline.recent = []
    receipts = []
    baseline.player = SimpleNamespace(events=lambda _: receipts)
    context = PlannerContext(
        baseline.player,
        None,
        lambda _: 1,
        inspection_sources={"progress_evidence": baseline._progress_evidence},
    )

    async def inspect(subject):
        answer = await context.answer_inspection(
            snapshot,
            StateInspection("progress_evidence", subject),
        )
        assert answer.matches == 1
        [row] = answer.rows
        assert row in baseline._progress_evidence(snapshot)
        return row

    async def scenario():
        craft = await inspect("Minor Healing Potion")
        assert craft["confirmed"] == ["Recipe ready with carried reagents."]
        assert craft["needs_verification"] == "Craft output receipt."
        travel = await inspect("Goldshire")
        assert travel["confirmed"] == ["Destination has an observed position."]
        assert travel["needs_verification"] == "Arrival."

        snapshot["inventory"] = [{"entry": 118, "count": 1}]
        craft = await inspect("Minor Healing Potion")
        assert "Carrying 1 × Minor Healing Potion." in craft["confirmed"]
        assert craft["needs_verification"] == "Craft output receipt."
        receipts.append({"recipe": 2330, "outputs": [{"item": 118, "count": 1}]})
        baseline.recent.append(
            {
                "action": "travel_to_known_place",
                "args": {"destination": "Goldshire"},
                "revision": BUILTIN_SKILL_REVISION,
                "status": "done",
                "result": "arrived",
            }
        )
        craft = await inspect("Minor Healing Potion")
        assert "Craft and output receipt observed earlier." in craft["confirmed"]
        assert "Carrying 1 × Minor Healing Potion." in craft["confirmed"]
        assert craft["needs_verification"] is None
        travel = await inspect("Goldshire")
        assert "Arrival verified on the last travel attempt." in travel["confirmed"]
        assert travel["needs_verification"] is None

        baseline.recent.append(
            {
                "action": "travel_to_known_place",
                "args": {"destination": "Goldshire"},
                "revision": BUILTIN_SKILL_REVISION,
                "status": "needs_replan",
                "result": "blocked",
            }
        )
        assert (await inspect("Goldshire"))["needs_verification"] == "Arrival."

    asyncio.run(scenario())


def test_planner_gets_observed_quest_state_and_dialog_without_objective_selection(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.rewards = {15: {"quest": 15, "xp": 250, "title": "Investigate Echo Ridge"}}
    baseline.required_rewards = None
    baseline.skill_specs = SKILL_SPECS
    baseline.mob_labels = MobLabels(tmp_path / "mob-label-sequence")
    baseline.rejected_targets = RejectedTargets()
    baseline.response_schema = _planner_response_schema()
    baseline.library = SimpleNamespace(authored_cards=lambda: [])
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
    baseline._observe_rewards = lambda _quests: None
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.tracker = TrialTracker(tmp_path)
    snapshot = {
        "character": {"map_id": 0, "guid": "01", "level": 4, "in_combat": True},
        "nearby": [
            {
                "type": "creature",
                "name": "Defias Cutpurse",
                "guid": "02",
                "alive": True,
                "level": 7,
                "target": "01",
                "distance": 4,
            },
            {"type": "creature", "name": "Gornek", "guid": "03", "distance": 2, "alive": True},
        ],
        "dialog": {
            "kind": "request_items",
            "completable": "not_completable",
            "quest_id": 790,
            "guid": 3,
            "quests": [{"quest_id": 790, "level": 3}, {"quest_id": 804, "level": 11}],
        },
        "quest_log": {790: {"counts": [1], "complete": False}},
        "quests": {
            790: {
                "quest_level": 5,
                "objective_text": "Return to Hana'zua",
                "details": "Follow the road south.",
                "last_reward_offer_source": "Gornek",
                "objectives": [
                    {
                        "target_name": "Young Wolf",
                        "creature_id": 1,
                        "kill_count": 1,
                        "server_count": 1,
                    },
                    {"target_name": "Wolf", "creature_id": 2, "kill_count": 3, "server_count": 1},
                ],
            }
        },
        "spellbook": [
            {"id": spell, "name": "Passive", "passive": True, "power_cost": 0}
            for spell in range(1, 20)
        ]
        + [{"id": 20589, "name": "Escape Artist", "power_cost": 0, "ready": True}],
        "travel": {
            "places": [{"name": "Brill", "position": position(50)}, {"name": "Unknown endpoint"}]
        },
    }
    snapshot["minimap_turn_ins"] = [
        {"name": "Hidden Recipient", "bearing": "NW", "approx_yards": 45}
    ]
    context = baseline._supplement(snapshot)
    assert context["minimap_turn_ins"] == snapshot["minimap_turn_ins"]
    assert "Hidden Recipient" not in context.get("visible_reward_npcs", [])
    assert context["reward_confirmations"] == [
        {
            "quest": "Investigate Echo Ridge",
            "xp": 250,
            "title": "Investigate Echo Ridge",
            "status": "already_claimed",
        }
    ]
    accepted, offered = context["quests_and_directions"]
    assert accepted["accepted"] is True and accepted["state"]["counts"] == [1]
    assert accepted["quest_level"] == 5
    assert offered["accepted"] is False and offered["state"] is None
    assert offered["quest_level"] == 11
    assert context["current_dialog"]["completable"] == "not_completable"
    assert context["current_dialog"]["source_name"] == "Gornek"
    assert context["quest_progress"] == [
        {
            "quest": 790,
            "title": None,
            "quest_level": 5,
            "complete": False,
            "stage": "objectives_pending",
            "objective": "Return to Hana'zua",
            "quest_details": "Follow the road south.",
            "remaining_objectives": [{"kill": "Wolf", "current": 1, "needed": 3, "remaining": 2}],
            "satisfied_objectives": [
                {"kill": "Young Wolf", "current": 1, "needed": 1, "remaining": 0},
            ],
            "last_reward_offer_source": "Gornek",
        }
    ]
    assert "next_objective" not in context
    assert "targets" not in accepted
    assert context["known_travel_destinations"] == ["Brill"]
    assert context["active_attackers"] == [
        {"name": "Defias Cutpurse", "guid": "02", "distance": 4, "level": 7},
    ]
    assert context["visible_creatures_name_distance_state_lootable_level"] == [
        ["Defias Cutpurse", 4, "alive", False, 7],
        ["Gornek", 2, "alive", False, None],
    ]
    assert context["spellbook"][0][:2] == [20589, "Escape Artist"]
    assert context["confirmed_item_uses"] == [item_use]
    snapshot["quest_log"][790]["counts"] = [1, 3]
    snapshot["quests"][790]["objectives"][1]["server_count"] = 3
    met = baseline._supplement(snapshot)["quest_progress"][0]
    assert met["stage"] == "requirements_met_check_turn_in"
    assert "complete" not in met
    quest_evidence = baseline._supplement(snapshot)["progress_evidence"][0]
    assert "All observed objective requirements are met." in quest_evidence["confirmed"]
    [inspected] = list(baseline._inspect_quests(snapshot, active_only=True))
    assert inspected["confirmed"] == quest_evidence["confirmed"]
    assert inspected["needs_verification"] == quest_evidence["needs_verification"]

    snapshot["quests"][790]["source_item_id"] = 42
    snapshot["quests"][790]["objectives"].append(
        {
            "item_name": "Sealed Letter",
            "required_item_id": 42,
            "required_item_count": 1,
            "inventory_count": 1,
        }
    )
    delivery = baseline._supplement(snapshot)["quest_progress"][0]
    assert delivery["stage"] == "requirements_met_check_turn_in"
    assert delivery["satisfied_objectives"][-1]["item"] == "Sealed Letter"
    snapshot["quests"][790]["objectives"].pop()
    snapshot["quests"][790].pop("source_item_id")

    snapshot["character"].update({"position": position(5), "alive": True})
    for alive in (True, False, True, False, True):
        snapshot["character"]["alive"] = alive
        baseline.tracker.observe(snapshot)
    snapshot["quests"][790]["quest_level"] = 7
    snapshot["quests"][790]["title"] = "A finished scouting quest"
    snapshot["quest_log"][790]["complete"] = True
    snapshot["quests"][804] = {"title": "A difficult fight", "quest_level": 8}
    snapshot["quest_log"][804] = {"complete": False}
    snapshot["quests"][805] = {"title": "An easier collection", "quest_level": 4}
    snapshot["quest_log"][805] = {"complete": False}
    baseline.rewards[806] = {"quest": 806, "xp": 225}
    snapshot["quests"][806] = {"title": "An already rewarded quest", "quest_level": 4}
    review = baseline._supplement(snapshot)
    assert review["reward_confirmations"] == [
        {
            "quest": "Investigate Echo Ridge",
            "xp": 250,
            "title": "Investigate Echo Ridge",
            "status": "already_claimed",
        },
        {
            "quest": "An already rewarded quest",
            "xp": 225,
            "title": "An already rewarded quest",
            "status": "already_claimed",
        },
    ]
    assert [(row["map"], row["x"], row["y"]) for row in review["recent_deaths"]] == [
        (0, 5, 0),
        (0, 5, 0),
    ]
    assert "quest_reconsideration" not in review
    assert "named_recipient" not in review["quest_progress"][0]
    assert {row["quest"]: row["complete"] for row in review["quest_progress"]} == {
        790: True,
        804: False,
        805: False,
    }


def test_dialog_entries_distinguish_quest_choices_services_and_reward_offers():
    trainer = {
        "guid": "0x000000000000000A",
        "name": "Trainer",
        "type": "creature",
        "alive": True,
        "distance": 2,
        "quest_marker": "yellow_question_mark",
    }
    snapshot = {
        "nearby": [trainer],
        "quest_log": {3089: {"complete": False}},
        "quests": {3089: {"title": "Parchment"}, 792: {"title": "Another quest"}},
        "dialog": {
            "guid": 10,
            "kind": "gossip",
            "quests": [
                {"quest_id": 3089, "quest_icon": 4},
                {"quest_id": 792, "quest_icon": 5},
            ],
            "options": [{"id": 0, "message": "Train me."}],
        },
    }
    assert _dialog_entries(snapshot, snapshot["dialog"], gossip_enabled=True) == [
        {
            "label": "Turn in Parchment",
            "call": {"action": "turn_in", "target": "Trainer", "quest": 3089},
        },
        {"label": "Accept Another quest", "call": {"action": "accept", "quest": 792}},
        {"label": "Train me.", "call": {"action": "choose_dialog_option", "option": 0}},
    ]
    snapshot["dialog"] = {
        "guid": 10,
        "kind": "offer_reward",
        "quest_id": 3089,
        "choice_item_rewards": [{"item": 4656, "name": "Small Pumpkin"}, {"item": 159}],
    }
    assert _dialog_entries(snapshot, snapshot["dialog"], gossip_enabled=True) == [
        {
            "label": "Small Pumpkin",
            "call": {
                "action": "turn_in",
                "target": "Trainer",
                "quest": 3089,
                "choice": "0 (Small Pumpkin)",
            },
        },
        {
            "label": "Reward item #159",
            "call": {
                "action": "turn_in",
                "target": "Trainer",
                "quest": 3089,
                "choice": 1,
            },
        },
    ]
    trainer["quest_marker"] = "none"
    assert _dialog_entries(snapshot, snapshot["dialog"], gossip_enabled=True) == []


def test_turn_in_passes_the_selected_reward_name_to_the_player_api():
    async def scenario():
        snapshot = {
            "nearby": [
                {"name": "Innkeeper", "guid": "0x0A", "alive": True, "distance": 1},
            ],
            "dialog": {
                "kind": "offer_reward",
                "guid": 10,
                "quest_id": 2158,
                "choice_item_rewards": [{"item": 4656}, {"item": 159}],
            },
        }
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "quest_status":
                return {"result": "read", "marker": "yellow_question_mark"}
            return {"result": "rewarded"}

        ctx = SimpleNamespace(
            inputs={"target": "Innkeeper", "quest": 2158, "choice": "Small Pumpkin"},
            snapshot=lambda **_: snapshot,
            action=action,
        )
        skills = QuestSkills({})
        assert (await skills.turn_in(ctx)).status == "done"
        assert calls == [("choose_reward", (10, 2158, "Small Pumpkin"))]
        ctx.inputs.pop("choice")
        result = await skills.turn_in(ctx)
        assert result.status == "waiting_for_reward_selection"
        assert result.reason == "Select a reward from the open offer."
        assert calls[-1] == ("quest_status", (10,))

    asyncio.run(scenario())


@pytest.mark.parametrize("cached_offer", [True, False])
def test_turn_in_ignores_choice_only_for_an_explicitly_empty_offer(cached_offer):
    async def scenario():
        offer = {"kind": "offer_reward", "guid": 10, "quest_id": 2158}
        snapshot = {
            "nearby": [{"name": "Innkeeper", "guid": "0x0A", "alive": True, "distance": 1}],
            "dialog": offer if cached_offer else None,
        }
        selections = []

        async def action(name, *args):
            if name == "complete_quest":
                return offer
            assert name == "choose_reward"
            selections.append(args[-1])
            return {"result": "rewarded"}

        ctx = SimpleNamespace(
            inputs={"target": "Innkeeper", "quest": 2158, "choice": "?"},
            snapshot=lambda **_: snapshot,
            action=action,
        )
        skills = QuestSkills({})
        await skills.turn_in(ctx)
        offer["choice_item_rewards"] = []
        assert (await skills.turn_in(ctx)).status == "done"
        offer["choice_item_rewards"] = [{"item": 4656}]
        await skills.turn_in(ctx)
        assert selections == ["?", 0, "?"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("choice", "marker"),
    [(None, "none"), ("0", "yellow_exclamation"), ("Small Pumpkin", "gray_question_mark")],
)
def test_reward_preview_without_a_reward_marker_prioritizes_the_recipient_issue(choice, marker):
    async def action(name, *_):
        if name == "quest_status":
            return {"result": "read", "marker": marker}
        if choice == "0":
            return {"choices": [{"choice_index": 0, "name": "Small Pumpkin"}]}
        return {"result": "failed", "reason": "timeout"}

    ctx = SimpleNamespace(
        inputs={"target": "Scout", "quest": 2158, "choice": choice},
        snapshot=lambda **_: {
            "nearby": [{"name": "Scout", "guid": "0x0A", "alive": True, "distance": 1}],
            "dialog": {
                "kind": "offer_reward",
                "guid": 10,
                "quest_id": 2158,
                "choice_item_rewards": [{"item": 4656}, {"item": 159}],
            },
        },
        action=action,
    )
    result = asyncio.run(QuestSkills({}).turn_in(ctx))
    assert result.status == "needs_replan"
    assert "Scout showed the reward choices" in result.reason
    assert "server reports no reward marker" in result.reason
    assert "Check the objective for the recipient" in result.reason


@pytest.mark.parametrize(
    ("pending_action", "message"),
    [
        ("complete_quest", "Requesting the quest 2158 reward from Innkeeper timed out."),
        (
            "choose_reward",
            "Claiming the quest 2158 reward from Innkeeper timed out after an offer.",
        ),
    ],
)
def test_turn_in_reports_which_reward_action_timed_out(pending_action, message):
    async def scenario():
        async def action(name, *_):
            if name == pending_action:
                return {"result": "failed", "reason": "timeout"}
            return {"kind": "offer_reward"}

        ctx = SimpleNamespace(
            inputs={"target": "Innkeeper", "quest": 2158},
            snapshot=lambda **_: {
                "nearby": [{"name": "Innkeeper", "guid": "0x0A", "alive": True, "distance": 1}],
                "dialog": None,
            },
            action=action,
        )
        result = await QuestSkills({}).turn_in(ctx)
        assert result.status == "needs_replan"
        assert result.reason == message

    asyncio.run(scenario())


def test_turn_in_uses_the_selected_observed_npc_and_reports_the_server_result():
    calls = []

    async def action(name, *args):
        calls.append((name, args))
        return {"kind": "request_items", "completable": "not_completable"}

    ctx = SimpleNamespace(
        inputs={"target": "Quartermaster", "quest": 54},
        snapshot=lambda **_: {
            "nearby": [{"name": "Quartermaster", "guid": "0x0A", "alive": True, "distance": 1}],
            "dialog": None,
            "quests": {54: {"objective_text": "Take the documents to the outpost."}},
        },
        action=action,
    )
    result = asyncio.run(QuestSkills({}).turn_in(ctx))
    assert calls == [("complete_quest", (10, 54))]
    assert result.reason == "server reports unmet quest requirements"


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
        assert (await skill.search_nearby(ctx)).status == "progress"
        assert "scout" in sightings
        assert (await skill.approach_known_target(ctx)).status == "done"
        assert calls == [20, 20, 30, 38]
        nearby.clear()
        assert (await skill.approach_known_target(ctx)).status == "needs_replan"
        assert "scout" in sightings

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
        assert (await skill.search_nearby(ctx)).status == "progress"
        character.update(map_id=1, position=position(500))
        assert (await skill.search_nearby(ctx)).status == "progress"
        assert len(moves) == 6
        assert moves[0] == ("move_to", 40.0, 0)
        assert moves[3] == ("move_to", 540.0, 0)

    asyncio.run(scenario())


def test_search_resolves_plural_against_observed_names_without_switching_targets():
    snapshot = {
        "character": {"map_id": 0, "position": position(0)},
        "nearby": [
            {"name": "Young Test Spider", "guid": "01", "alive": True, "distance": 1},
            {"name": "Test Spider", "guid": "02", "alive": True, "distance": 2},
        ],
    }
    ctx = SimpleNamespace(
        inputs={"target": "Test Spiders"},
        snapshot=lambda **_: snapshot,
    )
    result = asyncio.run(QuestSkills({}).search_nearby(ctx))
    assert result.status == "done"
    assert result.reason == "within 4 yards of Test Spider"


def test_explicit_travel_and_loot_inputs():
    travel = decision('{"action":"travel_to_known_place","destination":"Brill"}')
    assert travel.skill.name == "travel_to_known_place"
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
            "travel": {
                "places": [
                    {
                        "name": "Deeprun Tram",
                        "map_id": 0,
                        "position": {"x": 125.0, "y": 50.0},
                        "evidence": [{"source": "npc_gossip_poi"}],
                    }
                ]
            },
        }

        async def action(command, destination):
            assert (command, destination) == ("travel_to", "Deeprun Tram")
            return {"result": "arrived"}

        ctx = SimpleNamespace(
            inputs={"target": "Deeprun Tram"}, snapshot=lambda **_: snapshot, action=action
        )
        assert _observed_skill_inputs(snapshot, {})["approach_known_target"] == (
            "target",
            ["Deeprun Tram"],
        )
        result = await QuestSkills({}).approach_known_target(ctx)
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
        skill = QuestSkills({"vendor": {"map_id": 0, "position": position(250)}})
        assert (await skill.search_nearby(ctx)).status == "progress"
        exhausted = await skill.search_nearby(ctx)
        assert exhausted.status == "needs_replan"
        assert "Reached 1 of 4 walkable waypoints" in exhausted.reason
        assert {round(x) for x, _, _ in requests} == {-35, -65, -82, -95}
        assert all(x != -65 and z == 8 for x, _, z in moves)

        cached = await skill.search_nearby(ctx)
        assert cached.status == "needs_replan"
        assert "different position" in cached.reason
        assert (await skill.search_nearby(ctx)) == cached
        assert len(requests) == 5
        assert len(moves) == 4

        character["position"] = position(-90)
        assert (await skill.search_nearby(ctx)).status == "progress"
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
        await QuestSkills({}).search_nearby(ctx)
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
        result = await QuestSkills({}).move_by_bearing(ctx)

        assert result.status == "needs_replan"
        assert len(calls) == 1
        assert calls[0][0] == "project_walkable"

    asyncio.run(scenario())


@pytest.mark.parametrize("height", [55, -35, 0])
def test_named_minimap_dot_allows_only_a_coarse_approach_until_visible(height):
    async def scenario():
        dot = {"name": "Guide", "bearing": "W", "approx_yards": 10, "approx_vertical_yards": height}
        snapshot = {
            "character": {"map_id": 0, "position": {"x": 1, "y": 2, "z": 3}},
            "nearby": [],
            "quest_log": {},
            "minimap_turn_ins": [dot],
        }
        options = _observed_skill_inputs(snapshot, {})
        assert options["approach_known_target"] == ("target", ["Guide"])
        assert not options["talk"][1] and not options["turn_in"][1]

        async def action(command, *args, **kwargs):
            assert args == pytest.approx((1, 12, 3 + height))
            if command == "project_walkable":
                assert kwargs["search"] == (6, 6, 6)
                return args
            assert command == "move_to"
            snapshot["character"]["position"] = {"x": 1, "y": 12, "z": 3 + height}
            dot.update(approx_yards=0, approx_vertical_yards=0)
            return {"result": "arrived"}

        ctx = SimpleNamespace(
            inputs={"target": "Guide"}, snapshot=lambda **_: snapshot, action=action
        )
        skills = QuestSkills({})
        assert (await skills.approach_known_target(ctx)).status == "progress"
        assert not skills.sightings
        snapshot["minimap_turn_ins"].append(dict(dot, bearing="E"))
        assert not _observed_skill_inputs(snapshot, {})["approach_known_target"][1]
        assert (await skills.approach_known_target(ctx)).status == "needs_replan"
        snapshot["minimap_turn_ins"].clear()
        assert (await skills.approach_known_target(ctx)).status == "needs_replan"
        assert not skills.sightings

    asyncio.run(scenario())


@pytest.mark.parametrize("returns", [True, False])
def test_approach_rechecks_same_guid_after_transient_sight_loss(returns):
    async def scenario():
        unit = dict(guid="0x01", name="Guide", distance=12, position=dict(x=1, y=2, z=3))
        other = dict(unit, guid="0x02", distance=1)
        frames = iter([[other], [other, dict(unit, distance=2)] if returns else [other]])

        async def action(command, *args):
            assert command == "move_to"
            return {"result": "arrived"}

        ctx = SimpleNamespace(snapshot=lambda **_: {"nearby": next(frames)}, action=action)
        result = await QuestSkills._approach(ctx, unit)
        assert result.status == ("done" if returns else "needs_replan")

    asyncio.run(scenario())


def test_minimap_moving_on_an_unreachable_floor_is_not_progress():
    async def scenario():
        snapshot = {
            "character": {"map_id": 0, "position": {"x": 1, "y": 2, "z": 3}},
            "nearby": [],
            "quest_log": {},
            "minimap_turn_ins": [
                dict(name="Guide", bearing="W", approx_yards=10, approx_vertical_yards=55)
            ],
        }

        async def action(command, *args, **kwargs):
            if command == "project_walkable":
                return args
            assert command == "move_to"
            snapshot["character"]["position"] = {"x": 1, "y": 10, "z": 3}
            return {"result": "partial"}

        ctx = SimpleNamespace(
            inputs={"target": "Guide"}, snapshot=lambda **_: snapshot, action=action
        )
        assert (await QuestSkills({}).approach_known_target(ctx)).status == "needs_replan"

    asyncio.run(scenario())


def test_planner_uses_its_own_self_and_optional_loot_syntax(tmp_path):
    from wowswarm.evaluation.quest_skills import self_target

    assert self_target({}, "$self")
    assert not self_target({}, "$attacker")
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.library = SkillLibrary(tmp_path / "skills.sqlite", {"loot": lambda _: None})
    ref = SkillRef("loot", "43")
    baseline.library.save(ref, "loot", input_schema=SKILL_SPECS["loot"]["input_schema"])
    card = baseline.library.card(ref)
    for item in ("omit", "all", None):
        assert baseline._planner_skill_inputs(card, {"target": "Wolf", "item": item}, {}) == {
            "target": "Wolf"
        }
    assert (
        baseline._planner_skill_inputs(card, {"target": "Wolf", "item": "Fang"}, {})["item"]
        == "Fang"
    )


def test_equip_resolves_spare_bag_when_identical_bag_is_worn():
    class Context:
        inputs = dict(item=4496)

        def snapshot(self):
            bag = dict(entry=4496, name="Pouch", count=1)
            return dict(
                equipment=[],
                inventory=[bag | dict(guid="0x01", equipped_bag=True), bag | dict(guid="0x02")],
            )

        async def action(self, name, *args):
            assert (name, args) == ("equip_item", (2, None))
            return dict(result="equipped", slot_name="bag")

    assert asyncio.run(QuestSkills({}).equip(Context())).status == "done"


def test_partial_scout_is_not_arrival():
    async def action(name, *point, **kwargs):
        if name == "project_walkable":
            return point
        return {"result": "partial", "reason": "path ends short"}

    ctx = SimpleNamespace(
        inputs={"heading": "S", "yards": 30},
        snapshot=lambda: {"character": {"position": position(0)}},
        action=action,
    )
    result = asyncio.run(QuestSkills({}).move_by_bearing(ctx))
    assert result.status == "needs_replan" and result.reason == "path ends short"


@pytest.mark.parametrize("skill", ["search_nearby", "explore_for"])
def test_exact_area_entry_verifies_search_without_needing_a_unit(skill):
    from wowswarm.runtime.skill_effects import STARTER_EFFECTS, measure

    char = dict(map_id=0, guid="0x1", position=position(0))
    before = dict(
        character=dict(char, location=dict(zone="Hills", subzone="Camp")), nearby=[], journal_id="a"
    )
    after = dict(before, character=dict(char, location=dict(zone="Hills", subzone="West Pass")))
    args = dict(target="west pass")
    contract = STARTER_EFFECTS[skill]
    assert measure(contract, args, before, after, [])[0]["status"] == "verified"
    for name in ("West", "Hills", "Camp"):
        assert measure(contract, dict(target=name), before, after, [])[0]["status"] != "verified"


def test_search_stops_on_entry_to_a_named_subzone():
    char = dict(map_id=0, position=position(0), location=dict(zone="Hills"))
    moves = []

    async def action(name, *point, **kwargs):
        if name == "project_walkable":
            return point
        moves.append(point)
        char["location"]["subzone"] = "West Pass"
        return dict(result="arrived")

    ctx = SimpleNamespace(
        inputs=dict(target="West Pass"),
        snapshot=lambda **kw: dict(character=char, nearby=[]),
        action=action,
    )
    skill = QuestSkills({})
    assert asyncio.run(skill.search_nearby(ctx)).status == "done"
    assert asyncio.run(skill.search_nearby(ctx)).status == "done"
    assert len(moves) == 1


def test_combined_dialog_dispatches_only_current_unique_entries():
    from unittest.mock import AsyncMock

    from wowswarm.evaluation.scenario_skills import ScenarioSkills

    skills = ScenarioSkills({}, None, (), None)
    skills.dialog_entries = _dialog_entries
    guide = dict(
        guid="0x000000000000000A",
        name="Trainer",
        type="creature",
        alive=True,
        distance=2,
        quest_marker="yellow_question_mark",
    )
    dialog = dict(
        guid=10,
        kind="gossip",
        quests=[dict(quest_id=7, quest_icon=5)],
        options=[dict(id=0, message="Supplies")],
    )
    state = dict(
        character=dict(map_id=0),
        nearby=[guide],
        quests={7: dict(title="Delivery")},
        quest_log={},
        dialog=dialog,
    )
    action = AsyncMock(return_value=dict(result="accepted"))

    def choose(label):
        ctx = SimpleNamespace(inputs=dict(option=label), action=action, snapshot=lambda **_: state)
        return asyncio.run(skills.choose_dialog_option(ctx))

    assert choose("Accept Delivery").status == "done"
    action.assert_awaited_once_with("accept_quest", 10, 7)
    action.reset_mock()
    state["quest_log"][7] = {}
    state["dialog"] = dict(
        guid=10,
        kind="offer_reward",
        quest_id=7,
        choice_item_rewards=[dict(item=1, name="Belt"), dict(item=2, name="Boots")],
    )
    assert choose("Accept Delivery").status == "needs_replan"
    action.assert_not_awaited()
    action.return_value = dict(result="rewarded")
    assert choose("Boots").status == "done"
    action.assert_awaited_once_with("choose_reward", 10, 7, "1 (Boots)")
    action.reset_mock()
    state["dialog"]["choice_item_rewards"][0]["name"] = "Boots"
    assert choose("Boots").status == "needs_replan"
    action.assert_not_awaited()


@pytest.mark.parametrize("failure", ["inventory_full", "didnt_kill"])
def test_slot_failure_does_not_hide_other_slots_or_money(failure):
    async def scenario():
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "loot":
                return dict(
                    result="opened", items=[dict(slot=0, item=12), dict(slot=1, item=14)], gold=2
                )
            if name == "loot_item" and args == (0,):
                return dict(result="failed", reason=failure)
            return dict(result="collected" if name == "loot_money" else "stored")

        ctx = SimpleNamespace(
            snapshot=lambda **_: dict(
                nearby=[
                    dict(
                        name="Crate",
                        guid="01",
                        distance=1,
                        position=position(0),
                        type="gameobject",
                        gameobject_type=3,
                    )
                ]
            ),
            inputs=dict(target="Crate"),
            action=action,
        )
        r = await QuestSkills({}).loot(ctx)
        assert r.status == "progress" and failure in r.reason
        assert calls[-3:] == [("loot_item", (1,)), ("loot_money", ()), ("release_loot", ())]

    asyncio.run(scenario())


def test_discard_refuses_changed_stack_even_if_identically_named():
    from wowswarm.evaluation.scenario_skills import ScenarioSkills

    async def scenario():
        calls = []

        async def action(*args):
            calls.append(args)
            return dict(result="destroyed")

        ctx = SimpleNamespace(
            snapshot=lambda: dict(inventory=[dict(guid="0xB", count=2, name="Scrap")]),
            inputs=dict(item="0xA", count=2),
            action=action,
        )
        assert (await ScenarioSkills.discard(None, ctx)).status == "needs_replan"
        ctx.inputs.update(item="0xB", count=1)
        assert (await ScenarioSkills.discard(None, ctx)).status == "needs_replan"
        assert not calls
        ctx.inputs.update(count=2)
        assert (await ScenarioSkills.discard(None, ctx)).status == "done"
        assert calls == [("destroy_item", 11, 2)]

    asyncio.run(scenario())

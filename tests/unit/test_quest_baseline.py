import asyncio
import time
from types import SimpleNamespace

import pytest

from wowswarm.client import packets
from wowswarm.evaluation.quest_baseline import (
    BUILTIN_SKILL_REVISION,
    GAME_ACTIONS,
    AuditedBackend,
    PlannerDecision,
    QuestBaseline,
    TrialTracker,
    decision,
)
from wowswarm.evaluation.quest_skills import (
    QuestSkills,
    healing_spell,
    lootable_visible,
    matching_visible,
    offensive_spell,
    quest_summary,
    repair_cost_floor,
    repair_funding_plan,
    return_npc_guard,
    vendor_sell_proceeds,
)
from wowswarm.inference import ModelReply
from wowswarm.runtime import AgentTelemetry, SkillLibrary, SkillRef, SkillResult


def test_decision_uses_skill_refs_and_accepts_legacy_action_shape():
    assert decision(
        '{"skill":{"name":"goto","revision":"2"},"inputs":{"target":"Hana\'zua"},'
        '"reason":"return to the quest giver"}'
    ) == PlannerDecision(
        "skill",
        SkillRef("goto", "2"),
        {"target": "Hana'zua"},
        "return to the quest giver",
    )
    assert decision(
        '{"action":"accept","args":{"quest":790},"reason":"take the bounty"}'
    ) == PlannerDecision(
        "skill",
        SkillRef("accept", "latest"),
        {"quest": 790},
        "take the bounty",
    )
    assert decision(
        '{"action":"describe_skill","skill":{"name":"turn_in","revision":"2"},'
        '"reason":"check reward inputs"}'
    ) == PlannerDecision(
        "describe_skill",
        SkillRef("turn_in", "2"),
        reason="check reward inputs",
    )
    assert decision(
        '{"skill":{"name":"describe_skill","revision":"2"},'
        '"inputs":{"skill":{"name":"talk","revision":"2"}},"reason":"inspect"}'
    ) == PlannerDecision(
        "describe_skill",
        SkillRef("talk", "2"),
        reason="inspect",
    )
    assert decision('{"action":"finish","reason":"level 20 reached"}') == PlannerDecision(
        "finish", reason="level 20 reached"
    )
    assert decision(
        '{"skill":"scout@2","inputs":{"heading":"N","yards":20},"reason":"explore"}'
    ).skill == SkillRef("scout", "2")

    for content in (
        '{"action":"accept","args":{"quest":790},"quest":790,"reason":"duplicate"}',
        '{"action":"finish","reason":false}',
        '{"skill":{"name":"goto"},"inputs":[],"reason":"bad inputs"}',
        '{"skill":{"name":"goto"},"action":"goto","reason":"duplicate"}',
    ):
        with pytest.raises(ValueError):
            decision(content)

    stripped = decision(
        '{"skill":{"name":"scout","revision":"3"},'
        '"inputs":{"heading":"N","yards":30,"_step":"runtime-only"},"reason":"explore"}'
    )
    assert stripped.inputs == {"heading": "N", "yards": 30}
    omitted = decision(
        '{"skill":{"name":"fight","revision":"6"},'
        '"inputs":{"target":"Mindless Zombie","spell":null},"reason":"attack"}'
    )
    assert omitted.inputs == {"target": "Mindless Zombie"}


def test_skill_results_bind_by_active_step_without_planner_input():
    async def scenario():
        baseline = QuestBaseline.__new__(QuestBaseline)
        baseline.results = {}
        baseline._active_step_id = "current-step"

        async def run(_context):
            return SkillResult("done", "finished")

        skill = baseline._bind("scout", run)({"heading": "N", "yards": 30})
        result = await skill.run(SimpleNamespace(inputs={"heading": "N", "yards": 30}))
        assert result == SkillResult("done", "finished")
        assert baseline.results == {"current-step": result}

    asyncio.run(scenario())


def test_planner_skill_revision_falls_back_to_the_catalog_revision(tmp_path):
    library = SkillLibrary(tmp_path / "skills.sqlite", {"run": lambda _inputs: None})
    library.save(SkillRef("read", "15"), "run", description="Read a quest.")
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.library = library

    card, corrected = baseline._resolve_planner_skill(SkillRef("read", "3482"))
    assert corrected is True
    assert card.ref == SkillRef("read", "15")

    exact, corrected = baseline._resolve_planner_skill(SkillRef("read", "15"))
    assert corrected is False
    assert exact.ref == SkillRef("read", "15")

    with pytest.raises(KeyError):
        baseline._resolve_planner_skill(SkillRef("missing", "15"))


def test_invalid_planner_input_falls_back_to_the_derived_objective():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._supplement = lambda _snapshot: {
        "next_objective": {
            "skill": "goto",
            "inputs": {"target": "Rot Hide Graverobber"},
            "quest": 358,
        }
    }
    malformed = decision(
        '{"skill":{"name":"turn_in","revision":"1.0"},'
        '"inputs":{"quest_id":358},"reason":"finish the quest"}'
    )
    fallback, objective = baseline._derived_override_for({}, malformed)
    assert fallback is not None and fallback.skill is not None
    assert fallback.skill == SkillRef("goto", BUILTIN_SKILL_REVISION)
    assert fallback.inputs == {"target": "Rot Hide Graverobber"}
    assert objective["quest"] == 358

    aligned = decision(
        '{"skill":{"name":"goto","revision":"15"},'
        '"inputs":{"target":"Rot Hide Graverobber"},"reason":"go"}'
    )
    assert baseline._derived_override_for({}, aligned) == (None, None)


def test_quest_summary_parses_bring_target_after_paragraph_markup():
    quest = {
        "title": "Graverobbers",
        "objective_text": (
            "Kill Rot Hide Graverobbers and Rot Hide Mongrels.  "
            "$B$BBring 8 Embalming Ichors to Magistrate Sevren in Brill."
        ),
        "objectives": [
            {
                "creature_id": 1941,
                "kill_count": 8,
                "required_item_id": 2834,
                "required_item_count": 8,
            },
            {"creature_id": 1675, "kill_count": 5},
        ],
    }
    snapshot = {
        "character": {"position": {"x": 2265, "y": 251, "z": 41}},
        "nearby": [],
        "creature_names": {1941: "Rot Hide Graverobber", 1675: "Rot Hide Mongrel"},
        "item_names": {2834: "Embalming Ichor"},
        "inventory": [],
        "quest_log": {358: {"complete": False, "failed": False, "counts": [0, 0, 0, 0]}},
        "quests": {358: quest},
    }

    summary = quest_summary(snapshot, quest)
    assert summary["speak_with"] == ["Magistrate Sevren"]
    assert summary["speak_with_role"] == "turn_in"
    blocked = return_npc_guard(snapshot, "Magistrate Sevren")
    assert blocked is not None and "return NPC" in blocked


def test_quest_summary_uses_kill_clauses_not_later_item_counts():
    quest = {
        "title": "Graverobbers",
        "objective_text": (
            "Kill Rot Hide Graverobbers and Rot Hide Mongrels.  "
            "$B$BBring 8 Embalming Ichors to Magistrate Sevren in Brill."
        ),
        "objectives": [
            {"creature_id": 1941, "kill_count": 8},
            {"creature_id": 1675, "kill_count": 5},
            {"creature_id": 0, "kill_count": 0, "required_item_id": 2834, "required_item_count": 8},
        ],
    }
    snapshot = {
        "character": {"position": {"x": 2300.0, "y": 250.0, "z": 39.0}},
        "nearby": [],
        "creature_names": {},
        "item_names": {2834: "Embalming Ichor"},
        "inventory": [],
    }

    summary = quest_summary(snapshot, quest)

    assert [
        target.get("name") or target.get("text_name") for target in summary["kill_targets"]
    ] == ["Rot Hide Graverobber", "Rot Hide Mongrel"]
    assert summary["item_targets"] == [
        {"index": 2, "item_id": 2834, "count": 8, "name": "Embalming Ichor"}
    ]


def test_supplement_targets_graverobber_not_embalming_ichor(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "rot hide graverobber": {
            "map_id": 0,
            "type": "creature",
            "position": {"x": 2448.92, "y": 478.1, "z": 44.56},
        },
        "rot hide mongrel": {
            "map_id": 0,
            "type": "creature",
            "position": {"x": 2470.0, "y": 470.0, "z": 44.0},
        },
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    baseline._objective_mismatches = 0
    quest = {
        "title": "Graverobbers",
        "objective_text": (
            "Kill Rot Hide Graverobbers and Rot Hide Mongrels.  "
            "$B$BBring 8 Embalming Ichors to Magistrate Sevren in Brill."
        ),
        "objectives": [
            {"creature_id": 1941, "kill_count": 8},
            {"creature_id": 1675, "kill_count": 5},
            {"creature_id": 0, "kill_count": 0, "required_item_id": 2834, "required_item_count": 8},
        ],
        "quest_level": 8,
    }
    snapshot = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 2300.0, "y": 250.0, "z": 39.0},
            "level": 7,
            "xp": 0,
            "next_level_xp": 4500,
            "money": 61,
            "class": "priest",
            "health": 137,
            "max_health": 137,
        },
        "nearby": [],
        "quest_log": {358: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {358: quest},
        "creature_names": {},
        "item_names": {2834: "Embalming Ichor"},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(snapshot)

    assert planned["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Rot Hide Graverobber"},
        "quest": 358,
        "remaining": 8,
        "return_npc": ["Magistrate Sevren"],
    }


def test_trial_metrics_survive_a_process_restart(tmp_path):
    first = TrialTracker(tmp_path)
    assert first.begin() == 1
    first.observe({"character": {"alive": True}})
    first.observe({"character": {"alive": False}})
    first.observe({"character": {"alive": False}})
    first.record_rewards({790: {"quest": 790, "xp": 450}})

    restarted = TrialTracker(tmp_path)
    assert restarted.begin() == 2
    restarted.observe({"character": {"alive": True}})
    restarted.finish("both quests rewarded")

    final = TrialTracker(tmp_path)
    assert final.data["runs"] == 2
    assert final.data["deaths"] == 1
    assert final.data["completed"] is True
    assert final.rewards == {790: {"quest": 790, "xp": 450}}
    assert final.data["started_at"] == first.data["started_at"]


def test_turn_in_reuses_an_open_reward_offer_and_honors_reward_choice():
    async def scenario():
        actions = []

        class Context:
            def __init__(self, choice=None):
                self.inputs = {"target": "Hana'zua", "quest": 790}
                if choice is not None:
                    self.inputs["choice"] = choice

            def snapshot(self, **_options):
                return {
                    "quest_log": {790: {"complete": True, "failed": False, "counts": [0, 0, 0, 0]}},
                    "quests": {},
                    "nearby": [
                        {
                            "guid": "0x0000000000000010",
                            "name": "Hana'zua",
                            "type": "creature",
                            "distance": 2.0,
                            "position": {"x": 1.0, "y": 2.0, "z": 3.0},
                        }
                    ],
                    "dialog": {
                        "kind": "offer_reward",
                        "guid": 16,
                        "quest_id": 790,
                        "choice_item_rewards": [{"item": 1}, {"item": 2}],
                    },
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                return {"result": "rewarded", "quest_id": 790}

        skill = QuestSkills({})
        needs_choice = await skill.turn_in(Context())
        assert needs_choice.status == "needs_replan"
        assert actions == []

        rewarded = await skill.turn_in(Context(choice=1))
        assert rewarded.status == "done"
        assert actions == [("choose_reward", 16, 790, 1)]

    asyncio.run(scenario())


def test_equip_and_train_use_observed_carried_items_and_affordable_offers():
    async def scenario():
        actions = []

        class Context:
            def __init__(self, inputs, snapshot):
                self.inputs = inputs
                self._snapshot = snapshot

            def snapshot(self, **_options):
                return self._snapshot

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "equip_item":
                    return {"result": "equipped"}
                if name == "list_trainer":
                    return {
                        "result": "opened",
                        "offers": [
                            {"offer": 11, "state": "available", "price": 25, "required_level": 2},
                            {"offer": 12, "state": "available", "price": 500, "required_level": 4},
                        ],
                    }
                if name == "train_spell":
                    return {"result": "trained"}
                raise AssertionError(name)

        base = {
            "character": {"money": 100},
            "equipment": [{"guid": "0x1", "entry": 25}],
            "inventory": [
                {"guid": "0x1", "entry": 25, "item_level": 2, "required_level": 1},
                {"guid": "0x2", "entry": 117, "item_level": 5, "required_level": 1},
            ],
            "nearby": [
                {
                    "guid": "0x10",
                    "name": "Deathguard Trainer",
                    "type": "creature",
                    "distance": 2.0,
                    "position": {"x": 1.0, "y": 2.0, "z": 3.0},
                    "alive": True,
                }
            ],
        }
        skill = QuestSkills({})
        assert (await skill.equip(Context({"item": 117}, base))).status == "done"
        assert (await skill.train(Context({"target": "Deathguard Trainer"}, base))).status == "done"
        assert actions == [("equip_item", 2), ("list_trainer", 16), ("train_spell", 16, 11)]

    asyncio.run(scenario())


def test_repair_uses_visible_vendor_and_restores_damaged_equipment():
    async def scenario():
        actions = []
        snapshot = {
            "character": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}},
            "equipment": [
                {
                    "slot_name": "legs",
                    "guid": "0x102",
                    "entry": 139,
                    "max_durability": 25,
                    "durability": 0,
                    "broken": True,
                },
                {
                    "slot_name": "chest",
                    "guid": "0x101",
                    "entry": 6125,
                    "max_durability": 40,
                    "durability": 0,
                    "broken": True,
                },
                {
                    "slot_name": "main_hand",
                    "guid": "0x100",
                    "entry": 25,
                    "max_durability": 20,
                    "durability": 0,
                    "broken": True,
                },
            ],
            "nearby": [
                {
                    "guid": "0x20",
                    "name": "Abe Winters",
                    "type": "creature",
                    "distance": 3.0,
                    "alive": True,
                    "can_repair": True,
                    "position": {"x": 3.0, "y": 0.0, "z": 0.0},
                }
            ],
        }

        class Context:
            inputs = {"target": "Abe Winters"}

            def snapshot(self, **_options):
                return snapshot

            async def action(self, name, *args, **_kwargs):
                actions.append((name, args))
                if name == "repair_item":
                    return {
                        "result": "repaired",
                        "money_spent": 5,
                    }
                raise AssertionError(name)

        result = await QuestSkills({}).repair(Context())
        assert result.status == "done"
        assert "repaired 3 items for 15 copper with Abe Winters" in result.reason
        assert actions == [
            ("repair_item", (0x100, 0x20)),
            ("repair_item", (0x101, 0x20)),
            ("repair_item", (0x102, 0x20)),
        ]

    asyncio.run(scenario())


def test_repair_prioritizes_weapons_and_stops_when_copper_runs_out():
    async def scenario():
        actions = []
        snapshot = {
            "character": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}},
            "equipment": [
                {
                    "slot_name": "chest",
                    "guid": "0x101",
                    "entry": 6125,
                    "max_durability": 40,
                    "durability": 0,
                },
                {
                    "slot_name": "main_hand",
                    "guid": "0x100",
                    "entry": 25,
                    "max_durability": 20,
                    "durability": 0,
                },
            ],
            "nearby": [
                {
                    "guid": "0x20",
                    "name": "Abe Winters",
                    "type": "creature",
                    "distance": 3.0,
                    "alive": True,
                    "can_repair": True,
                    "position": {"x": 3.0, "y": 0.0, "z": 0.0},
                }
            ],
        }

        class Context:
            inputs = {"target": "Abe Winters"}

            def snapshot(self, **_options):
                return snapshot

            async def action(self, name, *args, **_kwargs):
                actions.append((name, args))
                if name == "repair_item" and args[0] == 0x100:
                    return {"result": "repaired", "money_spent": 12}
                if name == "repair_item" and args[0] == 0x101:
                    return {"result": "failed", "reason": "no_repair_update"}
                raise AssertionError(name)

        result = await QuestSkills({}).repair(Context())
        assert result.status == "done"
        assert "partially repaired equipment: 1 items repaired, 1 still damaged" in result.reason
        assert actions == [
            ("repair_item", (0x100, 0x20)),
            ("repair_item", (0x101, 0x20)),
        ]

    asyncio.run(scenario())


def repair_funding_snapshot(money=8):
    return {
        "character": {
            "class": "warrior",
            "money": money,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
        },
        "equipment": [
            {
                "slot_name": "main_hand",
                "guid": "0x100",
                "entry": 3268,
                "name": "Forsaken Dagger",
                "category": "Weapon",
                "subtype": "Dagger",
                "item_level": 5,
                "quality": "normal",
                "max_durability": 20,
                "durability": 0,
                "broken": True,
            }
        ],
        "inventory": [
            {
                "guid": "0x100",
                "entry": 3268,
                "name": "Forsaken Dagger",
                "category": "Weapon",
                "subtype": "Dagger",
                "item_level": 5,
                "quality": "normal",
                "count": 1,
                "sell_price": 25,
                "max_durability": 20,
                "durability": 0,
                "broken": True,
            },
            {
                "guid": "0x200",
                "entry": 25,
                "name": "Worn Shortsword",
                "category": "Weapon",
                "subtype": "One-handed Sword",
                "item_level": 2,
                "quality": "normal",
                "count": 1,
                "sell_price": 7,
                "max_durability": 20,
                "durability": 0,
                "broken": True,
            },
            {
                "guid": "0x201",
                "entry": 159,
                "name": "Refreshing Spring Water",
                "category": "Consumable",
                "subtype": "",
                "item_level": 5,
                "quality": "normal",
                "count": 5,
                "sell_price": 1,
                "item_spells": ((430, 0, -1, -1, 0, -1),),
            },
            {
                "guid": "0x202",
                "entry": 3277,
                "name": "Executor Staff",
                "category": "Weapon",
                "subtype": "Staff",
                "item_level": 5,
                "quality": "normal",
                "count": 1,
                "sell_price": 30,
                "max_durability": 35,
                "durability": 0,
                "broken": True,
            },
            {
                "guid": "0x203",
                "entry": 3274,
                "name": "Flax Boots",
                "category": "Armor",
                "subtype": "Cloth Armor",
                "item_level": 5,
                "count": 1,
                "sell_price": 7,
            },
            {
                "guid": "0x204",
                "entry": 2855,
                "name": "Putrid Claw",
                "category": "Quest item",
                "subtype": "Quest",
                "count": 1,
                "sell_price": 5,
            },
            {
                "guid": "0x205",
                "entry": 6948,
                "name": "Hearthstone",
                "category": "Miscellaneous",
                "subtype": "Junk",
                "count": 1,
                "sell_price": 5,
            },
        ],
        "quest_log": {404: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {
            404: {
                "title": "A Putrid Task",
                "objectives": [{"required_item_id": 2855, "required_item_count": 7}],
            }
        },
        "spellbook": [
            {"id": 1180, "name": "Daggers"},
            {"id": 201, "name": "One-Handed Swords"},
        ],
        "nearby": [
            {
                "guid": "0x20",
                "name": "Eliza Callen",
                "type": "creature",
                "distance": 3.0,
                "alive": True,
                "can_repair": True,
                "is_vendor": True,
                "position": {"x": 3.0, "y": 0.0, "z": 0.0},
            }
        ],
    }


def repair_last_resort_snapshot(money=12):
    snapshot = repair_funding_snapshot(money)
    snapshot["equipment"] = [
        snapshot["equipment"][0],
        {
            "slot_name": "legs",
            "guid": "0x300",
            "entry": 139,
            "name": "Brawler's Pants",
            "category": "Armor",
            "subtype": "Cloth Armor",
            "item_level": 1,
            "quality": "poor",
            "count": 1,
            "sell_price": 1,
            "max_durability": 25,
            "durability": 0,
            "broken": True,
        },
        {
            "slot_name": "wrist",
            "guid": "0x301",
            "entry": 6060,
            "name": "Flax Bracers",
            "category": "Armor",
            "subtype": "Cloth Armor",
            "item_level": 5,
            "quality": "normal",
            "count": 1,
            "sell_price": 4,
            "max_durability": 14,
            "durability": 0,
            "broken": True,
        },
        {
            "slot_name": "waist",
            "guid": "0x302",
            "entry": 11848,
            "name": "Flax Belt",
            "category": "Armor",
            "subtype": "Cloth Armor",
            "item_level": 5,
            "quality": "normal",
            "count": 1,
            "sell_price": 5,
            "max_durability": 14,
            "durability": 0,
            "broken": True,
        },
        {
            "slot_name": "chest",
            "guid": "0x303",
            "entry": 3270,
            "name": "Flax Vest",
            "category": "Armor",
            "subtype": "Cloth Armor",
            "item_level": 5,
            "quality": "normal",
            "count": 1,
            "sell_price": 10,
            "max_durability": 40,
            "durability": 0,
            "broken": True,
        },
        {
            "slot_name": "off_hand",
            "guid": "0x304",
            "entry": 2362,
            "name": "Worn Wooden Shield",
            "category": "Armor",
            "subtype": "Shield",
            "item_level": 1,
            "quality": "poor",
            "count": 1,
            "sell_price": 1,
            "max_durability": 20,
            "durability": 0,
            "broken": True,
        },
    ]
    snapshot["inventory"] = [
        snapshot["inventory"][0],
        {
            "guid": "0x305",
            "entry": 3274,
            "name": "Flax Boots",
            "category": "Armor",
            "subtype": "Cloth Armor",
            "item_level": 5,
            "quality": "normal",
            "count": 1,
            "sell_price": 7,
            "max_durability": 20,
            "durability": 0,
            "broken": True,
        },
    ]
    return snapshot


def test_repair_funding_plan_liquidates_broken_armor_as_last_resort():
    snapshot = repair_last_resort_snapshot()

    plan = repair_funding_plan(snapshot)

    assert plan is not None
    assert [
        (row["name"], row["count"], row["vendor_copper"], row["requires_unequip"]) for row in plan
    ] == [
        ("Flax Boots", 1, 1, False),
        ("Brawler's Pants", 1, 1, True),
        ("Flax Bracers", 1, 1, True),
        ("Flax Belt", 1, 1, True),
    ]
    assert sum(row["count"] * row["vendor_copper"] for row in plan) == 4
    assert not any(
        row["name"] in {"Forsaken Dagger", "Worn Wooden Shield", "Flax Vest"} for row in plan
    )


def test_repair_funding_plan_liquidates_only_safe_spares(tmp_path):
    snapshot = repair_funding_snapshot()
    assert repair_cost_floor(snapshot) == 16

    plan = repair_funding_plan(snapshot)
    assert plan is not None
    assert [(row["name"], row["count"]) for row in plan] == [
        ("Refreshing Spring Water", 5),
        ("Worn Shortsword", 1),
        ("Executor Staff", 1),
    ]
    assert sum(row["count"] * row["vendor_copper"] for row in plan) == 8
    assert not any(row["name"] in {"Putrid Claw", "Hearthstone", "Flax Boots"} for row in plan)
    assert repair_funding_plan(repair_funding_snapshot(money=4)) is None

    affordable = {**snapshot, "character": {**snapshot["character"], "money": 16}}
    assert repair_funding_plan(affordable) == []

    unbroken = {
        **snapshot,
        "equipment": [{**snapshot["equipment"][0], "durability": 5, "broken": False}],
    }
    assert repair_funding_plan(unbroken) is None

    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.recent = []
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    objective = baseline._repair_objective(snapshot)
    assert objective == {
        "skill": "repair",
        "inputs": {"target": "Eliza Callen"},
        "reason": (
            "equipment is damaged; repair it with Eliza Callen; "
            "selling items to cover the shortfall"
        ),
    }


def test_repair_skill_sells_safe_spares_before_repairing_weapon():
    async def scenario():
        actions = []
        snapshot = repair_funding_snapshot()

        class Context:
            inputs = {"target": "Eliza Callen"}

            def snapshot(self, **_options):
                return snapshot

            async def action(self, name, *args, **_kwargs):
                actions.append((name, args))
                if name == "sell_item":
                    item_guid, _vendor_guid, count = args
                    item = next(
                        row for row in snapshot["inventory"] if int(row["guid"], 16) == item_guid
                    )
                    received = vendor_sell_proceeds(item) * count
                    snapshot["character"]["money"] += received
                    item["count"] -= count
                    return {"result": "sold", "count": count, "money_received": received}
                if name == "repair_item":
                    if snapshot["character"]["money"] < 16:
                        return {"result": "failed", "reason": "no_repair_update"}
                    snapshot["character"]["money"] -= 16
                    return {"result": "repaired", "money_spent": 16}
                raise AssertionError(name)

        result = await QuestSkills({}).repair(Context())
        assert result.status == "done"
        assert "sold 7 items for 8 copper; repaired 1 items for 16 copper" in result.reason
        assert actions == [
            ("sell_item", (0x201, 0x20, 5)),
            ("sell_item", (0x200, 0x20, 1)),
            ("sell_item", (0x202, 0x20, 1)),
            ("repair_item", (0x100, 0x20)),
        ]

    asyncio.run(scenario())


def test_repair_skill_unequips_broken_armor_before_selling_it():
    assert "unequip_item" in GAME_ACTIONS

    async def scenario():
        actions = []
        snapshot = repair_last_resort_snapshot()

        class Context:
            inputs = {"target": "Eliza Callen"}

            def snapshot(self, **_options):
                return snapshot

            async def action(self, name, *args, **_kwargs):
                actions.append((name, args))
                if name == "unequip_item":
                    item_guid = args[0]
                    item = next(
                        row for row in snapshot["equipment"] if int(row["guid"], 16) == item_guid
                    )
                    snapshot["equipment"].remove(item)
                    snapshot["inventory"].append({**item, "count": 1})
                    return {"result": "unequipped"}
                if name == "sell_item":
                    item_guid, _vendor_guid, count = args
                    item = next(
                        row for row in snapshot["inventory"] if int(row["guid"], 16) == item_guid
                    )
                    received = vendor_sell_proceeds(item) * count
                    snapshot["character"]["money"] += received
                    return {"result": "sold", "count": count, "money_received": received}
                if name == "repair_item":
                    if snapshot["character"]["money"] < 16:
                        return {"result": "failed", "reason": "no_repair_update"}
                    snapshot["character"]["money"] -= 16
                    return {"result": "repaired", "money_spent": 16}
                raise AssertionError(name)

        result = await QuestSkills({}).repair(Context())

        assert result.status == "done"
        assert (
            "sold 4 items for 4 copper; partially repaired equipment: "
            "1 items repaired, 2 still damaged"
        ) in result.reason
        assert actions == [
            ("sell_item", (0x305, 0x20, 1)),
            ("unequip_item", (0x300,)),
            ("sell_item", (0x300, 0x20, 1)),
            ("unequip_item", (0x301,)),
            ("sell_item", (0x301, 0x20, 1)),
            ("unequip_item", (0x302,)),
            ("sell_item", (0x302, 0x20, 1)),
            ("repair_item", (0x100, 0x20)),
            ("repair_item", (0x304, 0x20)),
        ]

    asyncio.run(scenario())


def test_search_sweeps_bounded_waypoints_and_finds_an_unseen_target():
    async def scenario():
        moves = []

        class Context:
            def __init__(self):
                self.inputs = {"target": "Shadow Priest Sarvis"}
                self.position = {"x": 0.0, "y": 0.0, "z": 10.0}
                self.move_count = 0

            def snapshot(self, **_options):
                nearby = (
                    [
                        {
                            "guid": "0x10",
                            "name": "Shadow Priest Sarvis",
                            "type": "creature",
                            "distance": 2.0,
                            "position": {"x": 0.0, "y": 0.0, "z": 10.0},
                            "alive": True,
                        }
                    ]
                    if self.move_count >= 5
                    else []
                )
                return {"character": {"position": self.position}, "nearby": nearby}

            async def action(self, name, *args, **_kwargs):
                assert name == "move_to"
                moves.append(args)
                self.move_count += 1
                self.position = {"x": args[0], "y": args[1], "z": args[2]}
                return {"result": "arrived"}

        skill = QuestSkills({})
        context = Context()
        first = await skill.search(context)
        assert first.status == "progress"
        assert len(moves) == 3
        second = await skill.search(context)
        assert second.status == "done"
        assert "found Shadow Priest Sarvis; within 4 yards" in second.reason
        assert len(moves) == 5

    asyncio.run(scenario())


def test_goto_reports_already_there_without_claiming_another_move():
    async def scenario():
        actions = []

        class Context:
            inputs = {"target": "Undertaker Mordo"}

            def snapshot(self, **_options):
                return {
                    "character": {"position": {"x": 1.0, "y": 2.0, "z": 3.0}, "map_id": 0},
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Undertaker Mordo",
                            "type": "creature",
                            "distance": 0.0,
                            "position": {"x": 1.0, "y": 2.0, "z": 3.0},
                        }
                    ],
                }

            async def action(self, *args):
                actions.append(args)
                return {"result": "arrived"}

        result = await QuestSkills({}).goto(Context())
        assert result.status == "needs_replan"
        assert "already within 4 yards" in result.reason
        assert actions == []

    asyncio.run(scenario())


def test_goto_falls_back_to_bounded_search_for_an_unseen_target():
    async def scenario():
        moves = []

        class Context:
            inputs = {"target": "Shadow Priest Sarvis"}

            def __init__(self):
                self.position = {"x": 0.0, "y": 0.0, "z": 10.0}

            def snapshot(self, **_options):
                return {
                    "character": {"position": self.position, "map_id": 0},
                    "nearby": [],
                }

            async def action(self, name, *args):
                assert name == "move_to"
                moves.append(args)
                self.position = {"x": args[0], "y": args[1], "z": args[2]}
                return {"result": "arrived"}

        result = await QuestSkills({}).goto(Context())
        assert result.status == "progress"
        assert len(moves) == 3

    asyncio.run(scenario())


def test_goto_keeps_remembered_target_during_step_limited_progress():
    async def scenario():
        moves = []
        sightings = {
            "shadow priest sarvis": {
                "position": {"x": 400.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }

        class Context:
            inputs = {"target": "Shadow Priest Sarvis"}

            def __init__(self):
                self.position = {"x": 0.0, "y": 0.0, "z": 0.0}

            def snapshot(self, **_options):
                return {
                    "character": {"position": self.position, "map_id": 0},
                    "nearby": [],
                }

            async def action(self, name, *args, **_kwargs):
                assert name == "move_to"
                moves.append(args)
                self.position = {"x": 150.0, "y": 0.0, "z": 0.0}
                return {"result": "partial", "stopped": "step_limit", "remaining_yards": 250.0}

        skill = QuestSkills(sightings)
        result = await skill.goto(Context())
        assert result.status == "progress"
        assert "moving toward Shadow Priest Sarvis" in result.reason
        assert "250 yards remaining" in result.reason
        assert "shadow priest sarvis" in sightings
        assert moves and set(moves) == {(400.0, 0.0, 0.0)}

    asyncio.run(scenario())


def test_goto_routes_long_remembered_target_along_roads():
    async def scenario():
        actions = []

        class Context:
            inputs = {"target": "Mindless Zombie"}

            @staticmethod
            def supports_action(name):
                return name == "travel_road_to"

            @staticmethod
            def snapshot(**_options):
                return {
                    "character": {
                        "alive": True,
                        "health": 100,
                        "max_health": 100,
                        "in_combat": False,
                        "map_id": 0,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "nearby": [],
                }

            async def action(self, name, *args, **kwargs):
                actions.append((name, args, kwargs))
                return {"result": "partial", "stopped": "max_yards", "remaining_yards": 80.0}

        sightings = {
            "mindless zombie": {
                "position": {"x": 200.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }
        result = await QuestSkills(sightings).goto(Context())
        assert result.status == "progress"
        assert len(actions) == 4
        assert all(
            name == "travel_road_to" and kwargs["max_yards"] == 20.0
            for name, _args, kwargs in actions
        )

    asyncio.run(scenario())


def test_goto_falls_back_to_direct_move_when_no_road_route_exists():
    async def scenario():
        actions = []

        class Context:
            inputs = {"target": "Mindless Zombie"}

            @staticmethod
            def supports_action(name):
                return name == "travel_road_to"

            @staticmethod
            def snapshot(**_options):
                return {
                    "character": {
                        "alive": True,
                        "health": 100,
                        "max_health": 100,
                        "in_combat": False,
                        "map_id": 0,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "nearby": [],
                }

            async def action(self, name, *args, **kwargs):
                actions.append((name, args, kwargs))
                if name == "travel_road_to":
                    return {"result": "no_road", "reason": "no_nearby_road"}
                return {"result": "partial", "stopped": "step_limit", "remaining_yards": 50.0}

        sightings = {
            "mindless zombie": {
                "position": {"x": 200.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }
        result = await QuestSkills(sightings).goto(Context())
        assert result.status == "progress"
        assert actions[0][0] == "travel_road_to"
        assert any(name == "move_to" for name, _args, _kwargs in actions)

    asyncio.run(scenario())


def test_goto_keeps_a_quest_spawn_sighting_while_the_target_respawns():
    async def scenario():
        moves = []
        sightings = {
            "samuel fipps": {
                "position": {"x": 100.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }

        class Context:
            inputs = {"target": "Samuel Fipps"}

            def __init__(self):
                self.position = {"x": 0.0, "y": 0.0, "z": 0.0}

            def snapshot(self, **_options):
                return {
                    "character": {"position": self.position, "map_id": 0},
                    "nearby": [],
                    "quest_log": {6395: {"complete": False, "counts": [0, 0, 0, 0]}},
                    "quests": {
                        6395: {
                            "objective_text": (
                                "Bring Samuel Fipps' Remains to Marla's Grave, then return "
                                "to Novice Elreth."
                            )
                        }
                    },
                }

            async def action(self, name, *args, **_kwargs):
                assert name == "move_to"
                moves.append(args)
                self.position = {"x": args[0], "y": args[1], "z": args[2]}
                return {"result": "arrived"}

        result = await QuestSkills(sightings).goto(Context())
        assert result.status == "progress"
        assert "searched 3/12 waypoints for Samuel Fipps" in result.reason
        assert "samuel fipps" in sightings
        assert len(moves) == 4

    asyncio.run(scenario())


def test_goto_skips_a_corpse_and_searches_for_a_living_copy():
    async def scenario():
        moves = []
        dead = {
            "guid": "0x10",
            "name": "Mindless Zombie",
            "type": "creature",
            "distance": 0.5,
            "alive": False,
            "position": {"x": 0.5, "y": 0.0, "z": 0.0},
        }
        living = {
            "guid": "0x11",
            "name": "Mindless Zombie",
            "type": "creature",
            "distance": 10.0,
            "alive": True,
            "position": {"x": 10.0, "y": 0.0, "z": 0.0},
        }

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def __init__(self, nearby):
                self.nearby = [dict(unit) for unit in nearby]
                self.position = {"x": 0.0, "y": 0.0, "z": 0.0}

            def snapshot(self, **_options):
                for unit in self.nearby:
                    unit["distance"] = abs(unit["position"]["x"] - self.position["x"])
                return {
                    "character": {"position": self.position, "map_id": 0},
                    "nearby": self.nearby,
                }

            async def action(self, name, *args):
                moves.append((name, *args))
                self.position = {"x": args[0], "y": args[1], "z": args[2]}
                return {"result": "arrived"}

        skill = QuestSkills({})
        result = await skill.goto(Context([dead, living]))
        assert result.status == "done"
        assert moves == [("move_to", 10.0, 0.0, 0.0)]

        moves.clear()
        result = await skill.goto(Context([dead]))
        assert result.status == "progress"
        assert len(moves) == 3

    asyncio.run(scenario())


def test_goto_searches_after_reaching_a_stale_sighting():
    async def scenario():
        moves = []

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def __init__(self):
                self.position = {"x": 0.0, "y": 0.0, "z": 0.0}

            def snapshot(self, **_options):
                return {
                    "character": {"position": self.position, "map_id": 0},
                    "nearby": [],
                }

            async def action(self, name, *args, **_kwargs):
                moves.append((name, *args))
                self.position = {"x": args[0], "y": args[1], "z": args[2]}
                return {"result": "arrived"}

        sightings = {
            "mindless zombie": {
                "position": {"x": 10.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }
        result = await QuestSkills(sightings).goto(Context())
        assert result.status == "progress"
        assert "mindless zombie" not in sightings
        assert len(moves) == 4

    asyncio.run(scenario())


def test_goto_chases_a_moving_target_after_reaching_a_sighting():
    async def scenario():
        moves = []

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def __init__(self):
                self.position = {"x": 0.0, "y": 0.0, "z": 0.0}
                self.nearby = []

            def snapshot(self, **_options):
                for unit in self.nearby:
                    unit["distance"] = abs(unit["position"]["x"] - self.position["x"])
                return {
                    "character": {"position": self.position, "map_id": 0},
                    "nearby": self.nearby,
                }

            async def action(self, name, *args, **_kwargs):
                moves.append((name, *args))
                self.position = {"x": args[0], "y": args[1], "z": args[2]}
                if len(moves) == 1:
                    self.nearby = [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 15.0,
                            "alive": True,
                            "position": {"x": 25.0, "y": 0.0, "z": 0.0},
                        }
                    ]
                return {"result": "arrived"}

        sightings = {
            "mindless zombie": {
                "position": {"x": 10.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }
        result = await QuestSkills(sightings).goto(Context())
        assert result.status == "done"
        assert [call[1] for call in moves] == [10.0, 25.0]

    asyncio.run(scenario())


def test_search_ignores_corpses_until_the_target_is_found_alive():
    async def scenario():
        moves = []

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                return {
                    "character": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "map_id": 0},
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 0.0,
                            "alive": False,
                            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                }

            async def action(self, name, *args):
                moves.append((name, *args))
                return {"result": "arrived"}

        skill = QuestSkills({})
        context = Context()
        for _ in range(3):
            result = await skill.search(context)
            assert result.status == "progress"
        result = await skill.search(context)
        assert result.status == "needs_replan"
        assert "not seen alive" in result.reason
        assert len(moves) == 12

    asyncio.run(scenario())


def test_fight_prefers_the_living_target_over_a_nearer_corpse():
    async def scenario():
        actions = []
        attacked = False

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                living_alive = not attacked
                return {
                    "character": {"alive": True},
                    "spellbook": [],
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 0.5,
                            "alive": False,
                            "position": {"x": 0.5, "y": 0.0, "z": 0.0},
                        },
                        {
                            "guid": "0x11",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 3.0,
                            "alive": living_alive,
                            "position": {"x": 3.0, "y": 0.0, "z": 0.0},
                        },
                    ],
                }

            async def action(self, name, *args):
                nonlocal attacked
                actions.append((name, *args))
                if name == "attack":
                    attacked = True
                    return {"result": "started"}
                if name == "face":
                    return {"result": "faced"}
                raise AssertionError(name)

        result = await QuestSkills({}).fight(Context())
        assert result.status == "done"
        assert actions == [("face", 17), ("attack", 17)]

    asyncio.run(scenario())


def test_fight_avoids_a_mob_another_player_is_already_fighting():
    async def scenario():
        actions = []
        attacked = False

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                return {
                    "character": {"alive": True, "guid": "0x1"},
                    "spellbook": [],
                    "nearby": [
                        {
                            "guid": "0x11",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 1.0,
                            "alive": True,
                            "in_combat": True,
                            "target": "0x2",
                            "position": {"x": 1.0, "y": 0.0, "z": 0.0},
                        },
                        {
                            "guid": "0x12",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 3.0,
                            "alive": not attacked,
                            "in_combat": attacked,
                            "target": "0x1" if attacked else None,
                            "position": {"x": 3.0, "y": 0.0, "z": 0.0},
                        },
                    ],
                }

            async def action(self, name, *args):
                nonlocal attacked
                actions.append((name, *args))
                if name == "attack":
                    attacked = True
                    return {"result": "started"}
                if name == "face":
                    return {"result": "faced"}
                raise AssertionError(name)

        result = await QuestSkills({}).fight(Context())
        assert result.status == "done"
        assert actions == [("face", 18), ("attack", 18)]

    asyncio.run(scenario())


def test_matching_visible_avoids_a_mob_claimed_by_a_nearby_player():
    snapshot = {
        "character": {"guid": "0x1"},
        "nearby": [
            {
                "guid": "0x11",
                "name": "Mindless Zombie",
                "type": "creature",
                "distance": 1.0,
                "alive": True,
            },
            {
                "guid": "0x12",
                "name": "Mindless Zombie",
                "type": "creature",
                "distance": 3.0,
                "alive": True,
            },
            {
                "guid": "0x2",
                "name": "Lyssa",
                "type": "player",
                "distance": 1.0,
                "alive": True,
                "target": "0x11",
            },
        ],
    }
    assert matching_visible(snapshot, "Mindless Zombie")["guid"] == "0x12"
    assert matching_visible(snapshot, "Mindless Zombie", allow_contested=False)["guid"] == "0x12"
    only_claimed = {**snapshot, "nearby": snapshot["nearby"][:1] + snapshot["nearby"][2:]}
    assert matching_visible(only_claimed, "Mindless Zombie", allow_contested=False) is None


def test_search_skips_a_player_claimed_mob_and_sweeps():
    async def scenario():
        moves = []
        claimed = {
            "guid": "0x11",
            "name": "Mindless Zombie",
            "type": "creature",
            "distance": 1.0,
            "alive": True,
            "position": {"x": 1.0, "y": 0.0, "z": 0.0},
        }
        player = {
            "guid": "0x2",
            "name": "Lyssa",
            "type": "player",
            "distance": 1.0,
            "alive": True,
            "target": "0x11",
        }

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def __init__(self):
                self.position = {"x": 0.0, "y": 0.0, "z": 0.0}

            def snapshot(self, **_options):
                return {
                    "character": {
                        "guid": "0x1",
                        "position": self.position,
                        "map_id": 0,
                    },
                    "nearby": [claimed, player],
                }

            async def action(self, name, *args):
                moves.append((name, *args))
                self.position = {"x": args[0], "y": args[1], "z": args[2]}
                return {"result": "arrived"}

        result = await QuestSkills({}).search(Context())
        assert result.status == "progress"
        assert len(moves) == 3

    asyncio.run(scenario())


def test_fight_refuses_a_claimed_mob_without_an_uncontested_copy():
    async def scenario():
        actions = []

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                return {
                    "character": {"guid": "0x1", "alive": True},
                    "spellbook": [],
                    "nearby": [
                        {
                            "guid": "0x11",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 1.0,
                            "alive": True,
                            "in_combat": False,
                            "target": None,
                        },
                        {
                            "guid": "0x2",
                            "name": "Lyssa",
                            "type": "player",
                            "distance": 1.0,
                            "alive": True,
                            "target": "0x11",
                        },
                    ],
                }

            async def action(self, *args):
                actions.append(args)
                raise AssertionError("must not attack a claimed mob")

        result = await QuestSkills({}).fight(Context())
        assert result.status == "needs_replan"
        assert "already claimed by another player" in result.reason
        assert actions == []

    asyncio.run(scenario())


def test_fight_auto_casts_a_ready_damage_spell_without_planner_input():
    async def scenario():
        actions = []
        attacked = False
        target_died = False

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                return {
                    "character": {
                        "guid": "0x1",
                        "alive": True,
                        "health": 100,
                        "max_health": 100,
                        "mana": 100,
                        "in_combat": attacked,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "spellbook": [
                        {
                            "id": 133,
                            "name": "Fireball",
                            "power_type": "mana",
                            "power_cost": 25,
                            "ready": True,
                        }
                    ],
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 2.0,
                            "alive": not target_died,
                            "health": 0 if target_died else 50,
                            "max_health": 100,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                }

            async def action(self, name, *args, **_kwargs):
                nonlocal attacked, target_died
                actions.append((name, args))
                if name == "face":
                    return {"result": "sent"}
                if name == "attack":
                    attacked = True
                    return {"result": "started"}
                if name == "cast":
                    target_died = True
                    return {"result": "launched"}
                raise AssertionError(name)

        result = await QuestSkills({}).fight(Context())
        assert result.status == "done"
        assert actions == [
            ("face", (0x10,)),
            ("attack", (0x10,)),
            ("face", (0x10,)),
            ("cast", (133, 0x10)),
        ]

    asyncio.run(scenario())


def test_fight_caster_holds_range_instead_of_walking_into_melee():
    async def scenario():
        actions = []
        state = {"x": 0.0, "target_died": False}

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                return {
                    "character": {
                        "guid": "0x1",
                        "alive": True,
                        "health": 100,
                        "max_health": 100,
                        "mana": 100,
                        "in_combat": False,
                        "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                    },
                    "spellbook": [
                        {
                            "id": 133,
                            "name": "Fireball",
                            "power_type": "mana",
                            "power_cost": 25,
                            "ready": True,
                        }
                    ],
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 30.0 - state["x"],
                            "alive": not state["target_died"],
                            "health": 0 if state["target_died"] else 100,
                            "max_health": 100,
                            "position": {"x": 30.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                }

            async def action(self, name, *args, **_kwargs):
                actions.append((name, args))
                if name == "move_to":
                    state["x"] = args[0]
                    return {"result": "arrived"}
                if name == "face":
                    return {"result": "sent"}
                if name == "attack":
                    raise AssertionError("caster should not autoattack from 26 yards")
                if name == "cast":
                    state["target_died"] = True
                    return {"result": "launched"}
                raise AssertionError(name)

        result = await QuestSkills({}).fight(Context())

        assert result.status == "done"
        assert state["x"] == 4.0
        assert actions == [
            ("move_to", (4.0, 0.0, 0.0)),
            ("face", (0x10,)),
            ("face", (0x10,)),
            ("cast", (133, 0x10)),
        ]

    asyncio.run(scenario())


def test_fight_heals_when_hurt_by_one_attacker():
    async def scenario():
        actions = []
        attacked = False
        healed = False
        target_died = False

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                return {
                    "character": {
                        "guid": "0x1",
                        "alive": True,
                        "health": 90 if healed else (50 if attacked else 100),
                        "max_health": 100,
                        "mana": 100,
                        "in_combat": attacked,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "spellbook": [
                        {
                            "id": 2050,
                            "name": "Lesser Heal",
                            "power_type": "mana",
                            "power_cost": 30,
                            "ready": True,
                        },
                        {
                            "id": 585,
                            "name": "Smite",
                            "power_type": "mana",
                            "power_cost": 20,
                            "ready": True,
                        },
                    ],
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 2.0,
                            "alive": not target_died,
                            "health": 0 if target_died else 60,
                            "max_health": 100,
                            "target": "0x1" if attacked else None,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                }

            async def action(self, name, *args, **_kwargs):
                nonlocal attacked, healed, target_died
                actions.append((name, args))
                if name == "face":
                    return {"result": "sent"}
                if name == "attack":
                    attacked = True
                    return {"result": "started"}
                if name == "cast" and args == (2050,):
                    healed = True
                    return {"result": "launched"}
                if name == "cast" and args == (585, 0x10):
                    target_died = True
                    return {"result": "launched"}
                raise AssertionError((name, args))

        result = await QuestSkills({}).fight(Context())
        assert result.status == "done"
        assert ("cast", (2050,)) in actions
        assert ("cast", (585, 0x10)) in actions

    asyncio.run(scenario())


def test_fight_retreats_when_outnumbered_and_low_health():
    async def scenario():
        actions = []
        attacked = False
        retreated = False

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                if retreated:
                    character = {
                        "guid": "0x1",
                        "alive": True,
                        "health": 55,
                        "max_health": 100,
                        "in_combat": False,
                        "position": {"x": 45.0, "y": 0.0, "z": 0.0},
                    }
                    nearby = []
                else:
                    character = {
                        "guid": "0x1",
                        "alive": True,
                        "health": 55 if attacked else 100,
                        "max_health": 100,
                        "in_combat": attacked,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    }
                    nearby = [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 2.0,
                            "alive": True,
                            "health": 80,
                            "max_health": 100,
                            "target": "0x1" if attacked else None,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        },
                        {
                            "guid": "0x11",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 3.0,
                            "alive": True,
                            "health": 100,
                            "max_health": 100,
                            "target": "0x1" if attacked else None,
                            "position": {"x": 3.0, "y": 0.0, "z": 0.0},
                        },
                    ]
                return {"character": character, "spellbook": [], "nearby": nearby}

            async def action(self, name, *args, **kwargs):
                nonlocal attacked, retreated
                actions.append((name, args, kwargs))
                if name == "face":
                    return {"result": "sent"}
                if name == "attack":
                    attacked = True
                    return {"result": "started"}
                if name == "move_to":
                    retreated = True
                    return {"result": "partial"}
                if name == "stop_attack":
                    return {"result": "stopped"}
                raise AssertionError(name)

        result = await QuestSkills({}).fight(Context())
        assert result.status == "needs_replan"
        assert "retreated from Mindless Zombie" in result.reason
        assert [action[0] for action in actions] == ["face", "attack", "move_to", "stop_attack"]
        move = actions[2]
        assert move[2]["max_yards"] == 45.0
        assert move[1][0] < 0.0

    asyncio.run(scenario())


def test_goto_retreats_when_multiple_mobs_attack_during_a_long_move():
    async def scenario():
        actions = []
        attacked = False
        retreated = False

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                if retreated:
                    return {
                        "character": {
                            "guid": "0x1",
                            "alive": True,
                            "health": 140,
                            "max_health": 140,
                            "in_combat": False,
                            "map_id": 0,
                            "position": {"x": -45.0, "y": 0.0, "z": 0.0},
                        },
                        "nearby": [],
                    }
                if attacked:
                    return {
                        "character": {
                            "guid": "0x1",
                            "alive": True,
                            "health": 140,
                            "max_health": 140,
                            "in_combat": True,
                            "map_id": 0,
                            "position": {"x": 15.0, "y": 0.0, "z": 0.0},
                        },
                        "nearby": [
                            {
                                "guid": "0x10",
                                "name": "Mindless Zombie",
                                "type": "creature",
                                "alive": True,
                                "target": "0x1",
                                "position": {"x": 16.0, "y": 0.0, "z": 0.0},
                            },
                            {
                                "guid": "0x11",
                                "name": "Mindless Zombie",
                                "type": "creature",
                                "alive": True,
                                "target": "0x1",
                                "position": {"x": 17.0, "y": 0.0, "z": 0.0},
                            },
                        ],
                    }
                return {
                    "character": {
                        "guid": "0x1",
                        "alive": True,
                        "health": 140,
                        "max_health": 140,
                        "in_combat": False,
                        "map_id": 0,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "nearby": [],
                }

            async def action(self, name, *args, **kwargs):
                nonlocal attacked, retreated
                actions.append((name, args, kwargs))
                if name == "move_to" and kwargs.get("max_yards") == 45.0:
                    retreated = True
                    return {"result": "partial"}
                if name == "move_to":
                    attacked = True
                    return {"result": "partial", "remaining_yards": 85.0}
                if name == "stop_attack":
                    return {"result": "stopped"}
                raise AssertionError(name)

        sightings = {
            "mindless zombie": {
                "position": {"x": 100.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }
        result = await QuestSkills(sightings).goto(Context())
        assert result.status == "needs_replan"
        assert "retreated from Mindless Zombie" in result.reason
        assert [action[0] for action in actions] == ["move_to", "move_to", "stop_attack"]
        assert actions[0][2]["max_yards"] == 15.0
        assert actions[1][2]["max_yards"] == 45.0

    asyncio.run(scenario())


def test_rest_disengages_and_tries_another_direction_when_retreat_has_no_path():
    async def scenario():
        actions = []
        safe = False

        class Context:
            inputs = {}

            def snapshot(self, **_options):
                if safe:
                    return {
                        "character": {
                            "guid": "0x1",
                            "alive": True,
                            "ghost": False,
                            "health": 80,
                            "max_health": 100,
                            "in_combat": False,
                            "map_id": 0,
                            "position": {"x": -20.0, "y": 0.0, "z": 0.0},
                        },
                        "nearby": [],
                    }
                return {
                    "character": {
                        "guid": "0x1",
                        "alive": True,
                        "ghost": False,
                        "health": 80,
                        "max_health": 100,
                        "in_combat": True,
                        "map_id": 0,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Ravaged Corpse",
                            "type": "creature",
                            "alive": True,
                            "target": "0x1",
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                }

            async def action(self, name, *args, **kwargs):
                nonlocal safe
                actions.append((name, args, kwargs))
                if name == "move_to" and len(actions) == 1:
                    return {"result": "failed", "reason": "end is off the mesh"}
                if name == "move_to":
                    safe = True
                    return {"result": "partial"}
                if name == "stop_attack":
                    return {"result": "stopped"}
                raise AssertionError(name)

        result = await QuestSkills({}).rest(Context())
        assert result.status == "needs_replan"
        assert "retreated from attacker" in result.reason
        assert [action[0] for action in actions] == ["move_to", "move_to", "stop_attack"]

    asyncio.run(scenario())


def test_matching_visible_spreads_parallel_choices_by_character_guid():
    nearby = [
        {
            "guid": "0x11",
            "name": "Young Scavenger",
            "type": "creature",
            "distance": 1.0,
            "alive": True,
        },
        {
            "guid": "0x12",
            "name": "Young Scavenger",
            "type": "creature",
            "distance": 2.0,
            "alive": True,
        },
    ]
    chosen = {
        matching_visible({"character": {"guid": guid}, "nearby": nearby}, "Young Scavenger")["guid"]
        for guid in ("0x00000000000003AF", "0x00000000000003B1")
    }
    assert chosen == {"0x11", "0x12"}


def test_fight_explains_when_only_a_corpse_is_visible():
    async def scenario():
        actions = []

        class Context:
            inputs = {"target": "Mindless Zombie"}

            def snapshot(self, **_options):
                return {
                    "character": {"alive": True},
                    "spellbook": [],
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Mindless Zombie",
                            "type": "creature",
                            "distance": 0.5,
                            "alive": False,
                            "position": {"x": 0.5, "y": 0.0, "z": 0.0},
                        }
                    ],
                }

            async def action(self, *args):
                actions.append(args)
                raise AssertionError("must not attack a corpse")

        result = await QuestSkills({}).fight(Context())
        assert result.status == "needs_replan"
        assert "is dead" in result.reason
        assert actions == []

    asyncio.run(scenario())


def test_quest_hint_distinguishes_incomplete_kill_objectives_from_turn_in():
    snapshot = {
        "quest_log": {364: {"complete": False, "counts": [0, 0, 0, 0]}},
        "creature_names": {1501: "Mindless Zombie", 1502: "Wretched Zombie"},
        "quests": {
            364: {
                "title": "The Mindless Ones",
                "objective_text": (
                    "Shadow Priest Sarvis wants you to kill 8 Mindless Zombies "
                    "and 8 Wretched Zombies."
                ),
                "objectives": [
                    {"creature_id": 1501, "kill_count": 8},
                    {"creature_id": 1502, "kill_count": 8},
                ],
            }
        },
    }
    hint = QuestBaseline._quest_target_hint(snapshot)
    assert "INCOMPLETE" in hint and "do not turn in yet" in hint
    assert "counts=[0, 0, 0, 0]" in hint
    assert "Mindless Zombie x8" in hint and "Wretched Zombie x8" in hint
    assert "do not go to or talk to return NPC Shadow Priest Sarvis" in hint
    assert "only after objectives complete" in hint

    unlabelled = {**snapshot, "creature_names": {}}
    text_hint = QuestBaseline._quest_target_hint(unlabelled)
    assert "Mindless Zombie x8" in text_hint and "Wretched Zombie x8" in text_hint

    reconnected = QuestBaseline._quest_target_hint(
        unlabelled, {"mindless zombie": {}, "wretched zombie": {}}
    )
    assert "Mindless Zombie x8" in reconnected and "Wretched Zombie x8" in reconnected
    summary = quest_summary(
        unlabelled,
        snapshot["quests"][364],
        known_names={"mindless zombie": {}, "wretched zombie": {}},
    )
    assert [target["name"] for target in summary["kill_targets"]] == [
        "Mindless Zombie",
        "Wretched Zombie",
    ]


def test_turn_in_refuses_missing_or_incomplete_quest_without_actions():
    async def scenario():
        actions = []

        class Context:
            inputs = {"quest": 364, "target": "Shadow Priest Sarvis"}

            def __init__(self, quest_log):
                self.quest_log = quest_log

            def snapshot(self, **_options):
                return {
                    "quest_log": self.quest_log,
                    "quests": {
                        364: {
                            "title": "The Mindless Ones",
                            "objective_text": (
                                "Shadow Priest Sarvis wants you to kill 8 Mindless Zombies "
                                "and 8 Wretched Zombies."
                            ),
                            "objectives": [
                                {"creature_id": 1501, "kill_count": 8},
                                {"creature_id": 1502, "kill_count": 8},
                            ],
                        }
                    },
                    "creature_names": {1501: "Mindless Zombie", 1502: "Wretched Zombie"},
                    "inventory": [],
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Shadow Priest Sarvis",
                            "type": "creature",
                            "distance": 2.0,
                            "position": {"x": 1.0, "y": 2.0, "z": 3.0},
                        }
                    ],
                    "dialog": None,
                }

            async def action(self, *args):
                actions.append(args)
                raise AssertionError("a refused turn-in must not touch the game")

        skill = QuestSkills({})
        missing = await skill.turn_in(Context({}))
        assert missing.status == "needs_replan"
        assert "not in your quest_log; you do not have it accepted" in missing.reason
        incomplete = await skill.turn_in(
            Context({364: {"complete": False, "counts": [0, 0, 0, 0]}})
        )
        assert incomplete.status == "needs_replan"
        assert "INCOMPLETE" in incomplete.reason
        assert "Mindless Zombie x8" in incomplete.reason
        assert actions == []

    asyncio.run(scenario())


def test_return_npc_guard_blocks_incomplete_kill_quest_but_allows_speak_quest():
    async def scenario():
        actions = []
        npc = {
            "guid": "0x10",
            "name": "Shadow Priest Sarvis",
            "type": "creature",
            "distance": 2.0,
            "position": {"x": 1.0, "y": 2.0, "z": 3.0},
        }

        class Context:
            inputs = {"target": "Shadow Priest Sarvis"}

            def __init__(self, quest_log, quests):
                self.quest_log = quest_log
                self.quests = quests

            def snapshot(self, **_options):
                return {
                    "character": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "map_id": 0},
                    "quest_log": self.quest_log,
                    "quests": self.quests,
                    "creature_names": {1501: "Mindless Zombie", 1502: "Wretched Zombie"},
                    "inventory": [],
                    "nearby": [npc],
                    "dialog": None,
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "talk_to":
                    return {"result": "opened", "kind": "gossip"}
                return {"result": "arrived"}

        kill_quest = {
            "title": "The Mindless Ones",
            "objective_text": (
                "Shadow Priest Sarvis wants you to kill 8 Mindless Zombies and 8 Wretched Zombies."
            ),
            "objectives": [
                {"creature_id": 1501, "kill_count": 8},
                {"creature_id": 1502, "kill_count": 8},
            ],
        }
        skill = QuestSkills({})
        incomplete = Context({364: {"complete": False, "counts": [0, 0, 0, 0]}}, {364: kill_quest})
        for call in (skill.goto, skill.talk, skill.search):
            result = await call(incomplete)
            assert result.status == "needs_replan"
            assert "return NPC for incomplete quest 364" in result.reason
        assert actions == []

        npc["quest_status"] = "available"
        available = await skill.talk(incomplete)
        assert available.status == "done"
        assert actions[-1] == ("talk_to", 16)
        actions.clear()
        npc["quest_status"] = "incomplete"

        speak_quest = {
            "title": "Rude Awakening",
            "objective_text": "Speak with Shadow Priest Sarvis.",
            "objectives": [],
        }
        speak_context = Context(
            {363: {"complete": True, "counts": [0, 0, 0, 0]}}, {363: speak_quest}
        )
        result = await skill.talk(speak_context)
        assert result.status == "done"
        assert actions == [("talk_to", 16)]

    asyncio.run(scenario())


def test_fight_feedback_redirects_nonobjective_targets():
    snapshot = {
        "quest_log": {364: {"complete": False, "counts": [1, 0, 0, 0]}},
        "quests": {
            364: {
                "objective_text": (
                    "Shadow Priest Sarvis wants you to kill 8 Mindless Zombies "
                    "and 8 Wretched Zombies."
                ),
                "objectives": [
                    {"creature_id": 1501, "kill_count": 8},
                    {"creature_id": 1502, "kill_count": 8},
                ],
            }
        },
        "creature_names": {1501: "Mindless Zombie", 1502: "Wretched Zombie"},
        "inventory": [],
    }
    assert QuestBaseline._fight_feedback(snapshot, "Mindless Zombie") is None
    feedback = QuestBaseline._fight_feedback(snapshot, "Young Scavenger")
    assert "not an objective target" in feedback
    assert "Mindless Zombie x8" in feedback and "Wretched Zombie x8" in feedback


def test_fight_feedback_does_not_flag_another_quests_item_source():
    snapshot = {
        "character": {"position": {"x": 2300, "y": 500, "z": 35}},
        "nearby": [],
        "quest_log": {
            404: {"complete": False, "failed": False, "counts": [6, 0, 0, 0]},
            427: {"complete": False, "failed": False, "counts": [0, 0, 0, 0]},
        },
        "quests": {
            404: {
                "title": "A Putrid Task",
                "objective_text": "Bring 7 Putrid Claws to Deathguard Dillinger in Brill.",
                "details": (
                    "Go west of Brill, beat back the rotting dead and ravaged corpses, "
                    "and bring back their putrid claws."
                ),
                "objectives": [
                    {
                        "creature_id": 0,
                        "kill_count": 0,
                        "required_item_id": 2855,
                        "required_item_count": 7,
                    }
                ],
            },
            427: {
                "title": "At War With The Scarlet Crusade",
                "objective_text": (
                    "Executor Zygand of Brill wants you to kill 10 Scarlet Warriors."
                ),
                "objectives": [{"creature_id": 1535, "kill_count": 10}],
            },
        },
        "creature_names": {1535: "Scarlet Warrior", 1525: "Rotting Dead"},
        "item_names": {2855: "Putrid Claw"},
        "inventory": [],
    }
    sightings = {
        "rotting dead": {
            "type": "creature",
            "map_id": 0,
            "position": {"x": 2320, "y": 540, "z": 35},
        }
    }

    assert QuestBaseline._fight_feedback(snapshot, "Rotting Dead", sightings) is None
    assert QuestBaseline._fight_feedback(snapshot, "Scarlet Warrior", sightings) is None
    unrelated = QuestBaseline._fight_feedback(snapshot, "Rat", sightings)
    assert unrelated is not None and "not an objective target" in unrelated


def test_supplement_separates_offered_and_accepted_quests(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    quest = {
        "title": "The Mindless Ones",
        "objective_text": (
            "Shadow Priest Sarvis wants you to kill 8 Mindless Zombies and 8 Wretched Zombies."
        ),
        "objectives": [
            {"creature_id": 1501, "kill_count": 8},
            {"creature_id": 1502, "kill_count": 8},
        ],
    }
    base = {
        "character": {
            "map_id": 0,
            "level": 1,
            "xp": 40,
            "next_level_xp": 400,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {},
        "quests": {364: quest},
        "creature_names": {1501: "Mindless Zombie", 1502: "Wretched Zombie"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
    }
    offered = baseline._supplement(
        {
            **base,
            "dialog": {
                "kind": "quest_details",
                "guid": 16,
                "quest_id": 364,
                "title": quest["title"],
            },
        }
    )
    assert offered["quests_and_directions"] == []
    assert offered["offered_quest"]["id"] == 364
    assert offered["offered_quest"]["accepted"] is False

    accepted = baseline._supplement(
        {
            **base,
            "quest_log": {364: {"complete": False, "counts": [0, 0, 0, 0]}},
            "dialog": {
                "kind": "gossip",
                "guid": 16,
                "quests": [{"quest_id": 364, "title": quest["title"]}],
            },
        }
    )
    active = accepted["quests_and_directions"][0]
    assert active["accepted"] is True
    assert [row["name"] for row in active["targets"]["kill_targets"]] == [
        "Mindless Zombie",
        "Wretched Zombie",
    ]
    assert accepted["dialog_quest_choices"] == [
        {"quest_id": 364, "title": quest["title"], "accepted": True}
    ]
    assert "offered_quest" not in accepted
    assert accepted["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Mindless Zombie"},
        "quest": 364,
        "remaining": 8,
        "return_npc": ["Shadow Priest Sarvis"],
    }

    partial = baseline._supplement(
        {
            **base,
            "quest_log": {364: {"complete": False, "counts": [2, 0, 0, 0]}},
            "dialog": None,
        }
    )
    assert partial["next_objective"]["remaining"] == 6

    nearby = [
        {
            "guid": "0x10",
            "name": "Mindless Zombie",
            "type": "creature",
            "distance": 2.0,
            "alive": True,
            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
        }
    ]
    in_range = baseline._supplement(
        {
            **base,
            "quest_log": {364: {"complete": False, "counts": [2, 0, 0, 0]}},
            "dialog": None,
            "nearby": nearby,
        }
    )
    assert in_range["next_objective"]["skill"] == "fight"
    assert in_range["next_objective"]["inputs"] == {"target": "Mindless Zombie"}

    baseline.sightings = {}
    plural = baseline._supplement(
        {
            **base,
            "creature_names": {},
            "quest_log": {364: {"complete": False, "counts": [2, 0, 0, 0]}},
            "dialog": None,
            "nearby": nearby,
        }
    )
    assert plural["next_objective"]["skill"] == "fight"
    assert plural["next_objective"]["inputs"] == {"target": "Mindless Zombie"}

    far = baseline._supplement(
        {
            **base,
            "quest_log": {364: {"complete": False, "counts": [2, 0, 0, 0]}},
            "dialog": None,
            "nearby": [{**nearby[0], "distance": 20.0}],
        }
    )
    assert far["next_objective"]["skill"] == "goto"

    offered_details = baseline._supplement(
        {
            **base,
            "quests": {376: {"title": "A New Plague"}},
            "dialog": {
                "kind": "quest_details",
                "guid": 16,
                "quest_id": 376,
                "title": "A New Plague",
            },
        }
    )
    assert offered_details["next_objective"] == {
        "skill": "read",
        "inputs": {"quest": 376},
        "quest": 376,
        "offered": True,
    }

    read_details = baseline._supplement(
        {
            **base,
            "quests": {
                376: {
                    "title": "A New Plague",
                    "objective_text": "Kill 8 Wretched Zombies.",
                }
            },
            "dialog": {
                "kind": "quest_details",
                "guid": 16,
                "quest_id": 376,
                "title": "A New Plague",
            },
        }
    )
    assert read_details["next_objective"]["skill"] == "accept"

    gossip = baseline._supplement(
        {
            **base,
            "quests": {
                3095: {"title": "First Choice"},
                3901: {"title": "Second Choice"},
            },
            "dialog": {
                "kind": "gossip",
                "guid": 16,
                "quests": [{"quest_id": 3095}, {"quest_id": 3901}],
            },
        }
    )
    assert gossip["next_objective"] == {
        "skill": "read",
        "inputs": {"quest": 3095},
        "quest": 3095,
        "offered": True,
    }

    cached_gossip = baseline._supplement(
        {
            **base,
            "quests": {
                3095: {"title": "First Choice", "objective_text": "Kill 8 Mindless Zombies."},
                3901: {"title": "Second Choice"},
            },
            "dialog": {
                "kind": "gossip",
                "guid": 16,
                "quests": [{"quest_id": 3095}, {"quest_id": 3901}],
            },
        }
    )
    assert cached_gossip["next_objective"] == {
        "skill": "accept",
        "inputs": {"quest": 3095},
        "quest": 3095,
        "offered": True,
    }


def test_completed_known_quest_turn_in_precedes_other_objectives(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    baseline._objective_mismatches = 0
    quests = {
        3901: {
            "title": "Rattling the Rattlecages",
            "objective_text": (
                "Kill 12 Rattlecage Skeletons, and then return to Shadow Priest Sarvis "
                "in Deathknell when you are done."
            ),
            "objectives": [{"creature_id": 1890, "kill_count": 12}],
        },
        6395: {
            "title": "Marla's Last Wish",
            "objective_text": (
                "Bring Samuel Fipps' Remains to Marla's Grave, then return to Novice Elreth."
            ),
            "details": "Samuel Fipps roams at a ruined camp northeast of Deathknell.",
            "objectives": [
                {
                    "creature_id": 0x8002B7AA,
                    "kill_count": 1,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
        },
    }
    sarvis = {
        "guid": "0x10",
        "name": "Shadow Priest Sarvis",
        "type": "creature",
        "distance": 2.0,
        "alive": True,
        "position": {"x": 1.0, "y": 1.0, "z": 0.0},
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Deathknell"},
            "level": 3,
            "xp": 0,
            "next_level_xp": 1000,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {
            3901: {"complete": True, "counts": [12, 0, 0, 0]},
            6395: {"complete": False, "counts": [0, 0, 0, 0]},
        },
        "quests": quests,
        "creature_names": {1890: "Rattlecage Skeleton"},
        "item_names": {},
        "gameobject_names": {178090: "Marla's Grave"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    ready = baseline._supplement({**base, "nearby": [sarvis]})
    assert ready["next_objective"] == {
        "skill": "turn_in",
        "inputs": {"quest": 3901, "target": "Shadow Priest Sarvis"},
        "quest": 3901,
    }
    hint = QuestBaseline._quest_target_hint({**base, "nearby": [sarvis]}, baseline.sightings)
    assert "quest 3901 objectives are COMPLETE" in hint
    assert "turn in to Shadow Priest Sarvis" in hint

    baseline.sightings = {
        "shadow priest sarvis": {"position": {"x": 10.0, "y": 0.0, "z": 0.0}, "map_id": 0}
    }
    returning = baseline._supplement(base)
    assert returning["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Shadow Priest Sarvis"},
        "quest": 3901,
    }
    hint = QuestBaseline._quest_target_hint(base, baseline.sightings)
    assert "quest 3901 objectives are COMPLETE" in hint
    assert hint == QuestBaseline._quest_target_hint(base, baseline.sightings, preferred_quest=3901)

    baseline.sightings = {}
    unknown = baseline._supplement(base)
    assert unknown["next_objective"]["quest"] == 6395
    hint = QuestBaseline._quest_target_hint(base, baseline.sightings)
    assert "quest 6395 is INCOMPLETE" in hint


def test_generic_area_markers_are_not_remembered_as_destinations(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    snapshot = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 3,
            "xp": 0,
            "next_level_xp": 1000,
            "money": 0,
        },
        "nearby": [
            {
                "guid": "0x10",
                "name": "Deathknell",
                "type": "gameobject",
                "entry": 1638,
                "gameobject_type": 5,
                "distance": 10.0,
                "position": {"x": 10.0, "y": 0.0, "z": 0.0},
            },
            {
                "guid": "0x11",
                "name": "Marla's Grave",
                "type": "gameobject",
                "entry": 178090,
                "gameobject_type": 10,
                "distance": 12.0,
                "position": {"x": 12.0, "y": 0.0, "z": 0.0},
            },
        ],
        "quest_log": {},
        "quests": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    baseline._supplement(snapshot)
    assert "deathknell" not in baseline.sightings
    assert "marla's grave" in baseline.sightings


def test_repeated_off_mesh_scouts_return_to_the_known_quest_hub(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "novice elreth": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "map_id": 0}
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    quest = {
        "title": "Marla's Last Wish",
        "objective_text": (
            "Bring Samuel Fipps' Remains to Marla's Grave, then return to Novice Elreth."
        ),
        "details": "Samuel Fipps roams at a ruined camp northeast of Deathknell.",
        "objectives": [
            {
                "creature_id": 0x8002B7AA,
                "kill_count": 1,
                "required_item_id": 0,
                "required_item_count": 0,
            }
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 200.0, "y": 200.0, "z": 0.0},
            "level": 3,
            "xp": 0,
            "next_level_xp": 1000,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {6395: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {6395: quest},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {178090: "Marla's Grave"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    far = baseline._supplement(
        {
            **base,
            "character": {
                **base["character"],
                "position": {"x": 500.0, "y": 500.0, "z": 0.0},
            },
        }
    )
    assert far["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Novice Elreth", "waypoint": True},
        "quest": 6395,
    }

    baseline._scout_recovery = {}
    baseline.recent = [
        {
            "action": "scout",
            "args": {"heading": "NE", "yards": 30},
            "result": "end is off the mesh",
        },
        {
            "action": "scout",
            "args": {"heading": "NE", "yards": 30},
            "result": "end is off the mesh",
        },
    ]
    recovering = baseline._supplement(base)
    assert recovering["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Novice Elreth", "waypoint": True},
        "quest": 6395,
    }

    elreth = {
        "guid": "0x20",
        "name": "Novice Elreth",
        "type": "creature",
        "distance": 2.0,
        "alive": True,
        "position": {"x": 201.0, "y": 200.0, "z": 0.0},
    }
    scouting = baseline._supplement({**base, "nearby": [elreth]})
    assert scouting["next_objective"] == {
        "skill": "scout",
        "inputs": {"heading": "NE", "yards": 30},
        "quest": 6395,
    }


def test_missing_return_npc_sighting_uses_a_dense_known_hub(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "anna": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "map_id": 0},
        "bob": {"position": {"x": 1.0, "y": 0.0, "z": 0.0}, "map_id": 0},
        "cara": {"position": {"x": 0.0, "y": 1.0, "z": 0.0}, "map_id": 0},
        "dan": {"position": {"x": 1.0, "y": 1.0, "z": 0.0}, "map_id": 0},
        "eve": {"position": {"x": 2.0, "y": 0.0, "z": 0.0}, "map_id": 0},
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    quest = {
        "title": "Marla's Last Wish",
        "objective_text": (
            "Bring Samuel Fipps' Remains to Marla's Grave, then return to Novice Elreth."
        ),
        "details": "Samuel Fipps roams at a ruined camp northeast of Deathknell.",
        "objectives": [
            {
                "creature_id": 0x8002B7AA,
                "kill_count": 1,
                "required_item_id": 0,
                "required_item_count": 0,
            }
        ],
    }
    planned = baseline._supplement(
        {
            "character": {
                "guid": "0x1",
                "map_id": 0,
                "position": {"x": 500.0, "y": 500.0, "z": 0.0},
                "level": 3,
                "xp": 0,
                "next_level_xp": 1000,
                "money": 0,
            },
            "nearby": [],
            "quest_log": {6395: {"complete": False, "counts": [0, 0, 0, 0]}},
            "quests": {6395: quest},
            "creature_names": {},
            "item_names": {},
            "gameobject_names": {178090: "Marla's Grave"},
            "equipment": [],
            "inventory": [],
            "spellbook": [],
            "dialog": None,
        }
    )
    assert planned["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "bob", "waypoint": True},
        "quest": 6395,
    }


def test_objective_guard_overrides_stale_or_repeated_plans():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._objective_mismatches = 0
    snapshot = {
        "character": {"in_combat": False},
        "quest_log": {3901: {"complete": True, "counts": [12, 0, 0, 0]}},
        "quests": {
            3901: {
                "objective_text": (
                    "Kill 12 Rattlecage Skeletons and return to Shadow Priest Sarvis."
                ),
                "objectives": [{"creature_id": 1890, "kill_count": 12}],
            }
        },
    }
    objective = {
        "skill": "turn_in",
        "inputs": {"quest": 3901, "target": "Shadow Priest Sarvis"},
        "quest": 3901,
    }
    stale = PlannerDecision(
        "skill",
        SkillRef("scout", BUILTIN_SKILL_REVISION),
        {"heading": "NE", "yards": 30},
        "find Rattlecage Skeletons",
    )
    overridden, reason = baseline._enforce_next_objective(snapshot, stale, objective)
    assert overridden.skill == SkillRef("turn_in", BUILTIN_SKILL_REVISION)
    assert overridden.inputs == objective["inputs"]
    assert reason == "an accepted quest is ready to turn in"

    route = {
        "skill": "goto",
        "inputs": {"target": "Novice Elreth", "waypoint": True},
        "quest": 6395,
    }
    bare_goto = PlannerDecision(
        "skill", SkillRef("goto", BUILTIN_SKILL_REVISION), {"target": "Novice Elreth"}, "go"
    )
    routed, route_reason = baseline._enforce_next_objective(
        {"character": {}, "quest_log": {}, "quests": {}}, bare_goto, route
    )
    assert routed.inputs == route["inputs"]
    assert route_reason == "the return NPC is a route waypoint"

    incomplete = {
        "skill": "goto",
        "inputs": {"target": "Mindless Zombie"},
        "quest": 364,
    }
    first, first_reason = baseline._enforce_next_objective(
        {"character": {"in_combat": False}, "quest_log": {}, "quests": {}}, stale, incomplete
    )
    assert first is stale and first_reason is None
    second, second_reason = baseline._enforce_next_objective(
        {"character": {"in_combat": False}, "quest_log": {}, "quests": {}}, stale, incomplete
    )
    assert second.skill == SkillRef("goto", BUILTIN_SKILL_REVISION)
    assert second.inputs == incomplete["inputs"]
    assert "did not advance" in second_reason

    search = PlannerDecision(
        "skill",
        SkillRef("search", BUILTIN_SKILL_REVISION),
        {"target": "Mindless Zombie"},
        "search locally instead of returning to the remembered sighting",
    )
    first, first_reason = baseline._enforce_next_objective(
        {"character": {"in_combat": False}, "quest_log": {}, "quests": {}}, search, incomplete
    )
    assert first is search and first_reason is None
    recalled, recall_reason = baseline._enforce_next_objective(
        {"character": {"in_combat": False}, "quest_log": {}, "quests": {}}, search, incomplete
    )
    assert recalled.skill == SkillRef("goto", BUILTIN_SKILL_REVISION)
    assert recalled.inputs == incomplete["inputs"]
    assert "did not advance" in recall_reason

    read = PlannerDecision(
        "skill", SkillRef("read", BUILTIN_SKILL_REVISION), {"quest": 3098}, "read again"
    )
    accept = {"skill": "accept", "inputs": {"quest": 3098}, "quest": 3098}
    accepted, accept_reason = baseline._enforce_next_objective(
        {"character": {}, "quest_log": {}, "quests": {}}, read, accept
    )
    assert accepted.skill == SkillRef("accept", BUILTIN_SKILL_REVISION)
    assert accepted.inputs == {"quest": 3098}
    assert accept_reason == "the offered quest is already read"


def test_objective_guard_rejects_unrelated_navigation_targets():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._objective_mismatches = 0
    baseline.sightings = {}
    snapshot = {
        "character": {"in_combat": False},
        "quest_log": {404: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {
            404: {
                "title": "A Putrid Task",
                "objective_text": "Bring 7 Putrid Claws to Deathguard Dillinger in Brill.",
                "details": "Beat back the rotting dead and ravaged corpses west of Brill.",
                "objectives": [
                    {
                        "creature_id": 0,
                        "kill_count": 0,
                        "required_item_id": 2855,
                        "required_item_count": 7,
                    }
                ],
            }
        },
        "creature_names": {1525: "Rotting Dead", 1526: "Ravaged Corpse"},
        "item_names": {2855: "Putrid Claw"},
        "gameobject_names": {},
        "inventory": [],
        "nearby": [
            {
                "guid": "0x10",
                "name": "Eliza Callen",
                "type": "creature",
                "alive": True,
                "can_repair": True,
                "is_questgiver": False,
                "quest_status": "none",
            },
            {
                "guid": "0x11",
                "name": "Apothecary Johaan",
                "type": "creature",
                "alive": True,
                "is_questgiver": True,
                "quest_status": "available",
            },
            {
                "guid": "0x12",
                "name": "Caretaker Caice",
                "type": "creature",
                "alive": True,
                "is_trainer": True,
                "is_questgiver": False,
                "quest_status": "none",
            },
        ],
    }
    objective = {
        "skill": "goto",
        "inputs": {"target": "Ravaged Corpse"},
        "quest": 404,
        "remaining": 7,
        "item": "Putrid Claw",
    }
    invented = PlannerDecision(
        "skill",
        SkillRef("goto", BUILTIN_SKILL_REVISION),
        {"target": "Eliza Callen"},
        "turn in the completed quest",
    )
    overridden, reason = baseline._enforce_next_objective(snapshot, invented, objective)
    assert overridden.skill == SkillRef("goto", BUILTIN_SKILL_REVISION)
    assert overridden.inputs == {"target": "Ravaged Corpse"}
    assert reason == "the planned target is not part of the current derived objective"

    wrong_trip = PlannerDecision(
        "skill",
        SkillRef("travel", BUILTIN_SKILL_REVISION),
        {"destination": "Brill"},
        "turn in the completed quest",
    )
    redirected, redirected_reason = baseline._enforce_next_objective(
        snapshot, wrong_trip, objective
    )
    assert redirected.skill == SkillRef("goto", BUILTIN_SKILL_REVISION)
    assert redirected.inputs == {"target": "Ravaged Corpse"}
    assert redirected_reason == "the planned target is not part of the current derived objective"

    item_target = PlannerDecision(
        "skill",
        SkillRef("goto", BUILTIN_SKILL_REVISION),
        {"target": "Putrid Claw"},
        "travel to the quest item",
    )
    item_overridden, item_reason = baseline._enforce_next_objective(
        snapshot, item_target, objective
    )
    assert item_overridden.skill == SkillRef("goto", BUILTIN_SKILL_REVISION)
    assert item_overridden.inputs == {"target": "Ravaged Corpse"}
    assert item_reason == "the planned target is not part of the current derived objective"

    other_source = PlannerDecision(
        "skill",
        SkillRef("goto", BUILTIN_SKILL_REVISION),
        {"target": "Rotting Dead"},
        "try another likely Putrid Claw source",
    )
    assert baseline._enforce_next_objective(snapshot, other_source, objective) == (
        other_source,
        None,
    )
    for target in ("Apothecary Johaan", "Caretaker Caice"):
        choice = PlannerDecision(
            "skill",
            SkillRef("goto", BUILTIN_SKILL_REVISION),
            {"target": target},
            "talk to a useful NPC",
        )
        baseline._objective_mismatches = 0
        assert baseline._enforce_next_objective(snapshot, choice, objective) == (choice, None)


def test_goto_and_search_reject_quest_item_names():
    async def scenario():
        class Context:
            def __init__(self, target):
                self.inputs = {"target": target}

            def snapshot(self, **_options):
                return {
                    "character": {
                        "guid": "0x1",
                        "map_id": 0,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                        "alive": True,
                    },
                    "quest_log": {358: {"complete": False, "counts": [0, 0, 0, 0]}},
                    "quests": {
                        358: {
                            "title": "Graverobbers",
                            "objective_text": "Collect 8 Embalming Ichors.",
                            "objectives": [
                                {
                                    "creature_id": 0,
                                    "kill_count": 0,
                                    "required_item_id": 2834,
                                    "required_item_count": 8,
                                }
                            ],
                        }
                    },
                    "item_names": {2834: "Embalming Ichor"},
                    "creature_names": {},
                    "gameobject_names": {},
                    "nearby": [],
                }

            async def action(self, *_args, **_kwargs):
                raise AssertionError("item-name navigation must not touch the game")

        for method in ("goto", "search"):
            result = await getattr(QuestSkills({}), method)(Context("Embalming Ichor"))
            assert result.status == "needs_replan"
            assert "is an item" in result.reason

    asyncio.run(scenario())


def test_objective_guard_rejects_incomplete_return_npc_as_navigation_target():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._objective_mismatches = 0
    baseline.sightings = {
        "decrepit darkhound": {
            "map_id": 0,
            "type": "creature",
            "position": {"x": 2167.16, "y": 267.49, "z": 42.57},
        }
    }
    snapshot = {
        "character": {
            "in_combat": False,
            "map_id": 0,
            "position": {"x": 2246.33, "y": 308.24, "z": 35.19},
        },
        "quest_log": {367: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {
            367: {
                "title": "A New Plague",
                "objective_text": (
                    "Apothecary Johaan in the town of Brill wants you to collect "
                    "5 Vials of Darkhound Blood."
                ),
                "objectives": [
                    {
                        "creature_id": 0,
                        "kill_count": 0,
                        "required_item_id": 2858,
                        "required_item_count": 5,
                    }
                ],
            }
        },
        "item_names": {2858: "Darkhound Blood"},
        "creature_names": {},
        "gameobject_names": {},
        "inventory": [],
        "nearby": [
            {
                "guid": "0x10",
                "name": "Apothecary Johaan",
                "type": "creature",
                "alive": True,
                "is_questgiver": True,
                "quest_status": "incomplete",
                "distance": 40.0,
            }
        ],
    }
    objective = {
        "skill": "goto",
        "inputs": {"target": "Decrepit Darkhound"},
        "quest": 367,
        "remaining": 5,
        "item": "Darkhound Blood",
    }
    plan = PlannerDecision(
        "skill",
        SkillRef("goto", BUILTIN_SKILL_REVISION),
        {"target": "Apothecary Johaan"},
        "return to the quest giver",
    )

    overridden, reason = baseline._enforce_next_objective(snapshot, plan, objective)

    assert overridden.skill == SkillRef("goto", BUILTIN_SKILL_REVISION)
    assert overridden.inputs == {"target": "Decrepit Darkhound"}
    assert reason == "the planned target is not part of the current derived objective"


def test_active_attacker_takes_priority_over_looting(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._objective_mismatches = 0
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "quest_level": 5,
        "title": "Gordo's Task",
        "objective_text": (
            "Collect 3 Gloom Weed and deliver them to Junior Apothecary Holland in the "
            "Brill graveyard."
        ),
        "details": "Us need gloom weed. Many weeds around here and near road.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 12737,
                "required_item_count": 3,
            }
        ],
    }
    weed = {
        "guid": "0xweed",
        "name": "Gloom Weed",
        "type": "gameobject",
        "entry": 175566,
        "gameobject_type": 3,
        "distance": 2.0,
        "position": {"x": 2.0, "y": 0.0, "z": 0.0},
    }
    attacker = {
        "guid": "0xattacker",
        "name": "Rotting Dead",
        "type": "creature",
        "alive": True,
        "distance": 4.5,
        "target": "0x00000000000003B0",
        "position": {"x": 4.5, "y": 0.0, "z": 0.0},
    }
    snapshot = {
        "character": {
            "guid": "0x00000000000003B0",
            "map_id": 0,
            "level": 5,
            "xp": 2573,
            "next_level_xp": 2800,
            "money": 4,
            "health": 100,
            "max_health": 146,
            "rage": 200,
            "in_combat": True,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Stillwater Pond"},
        },
        "nearby": [weed, attacker],
        "quest_log": {5481: {"complete": False, "counts": [1, 0, 0, 0]}},
        "quests": {5481: quest},
        "creature_names": {1525: "Rotting Dead"},
        "item_names": {12737: "Gloom Weed"},
        "gameobject_names": {175566: "Gloom Weed"},
        "equipment": [],
        "inventory": [{"guid": "0xitem", "entry": 12737, "name": "Gloom Weed", "count": 1}],
        "spellbook": [
            {
                "id": 78,
                "name": "Heroic Strike",
                "power_type": "rage",
                "power_cost": 150,
                "ready": True,
            }
        ],
        "dialog": None,
    }

    defended = baseline._supplement(snapshot)
    assert defended["next_objective"] == {
        "skill": "fight",
        "inputs": {"target": "Rotting Dead", "spell": 78},
        "reason": "defend against attacking Rotting Dead",
    }
    loot_plan = PlannerDecision(
        "skill",
        SkillRef("loot", BUILTIN_SKILL_REVISION),
        {"target": "Gloom Weed", "item": 12737},
        "loot while attacked",
    )
    corrected, reason = baseline._enforce_next_objective(
        snapshot, loot_plan, defended["next_objective"]
    )
    assert corrected.skill == SkillRef("fight", BUILTIN_SKILL_REVISION)
    assert corrected.inputs == {"target": "Rotting Dead", "spell": 78}
    assert reason == "an attacker is active; fight back before other actions"

    low_health = {**snapshot, "character": {**snapshot["character"], "health": 52}}
    retreat = baseline._supplement(low_health)
    assert retreat["next_objective"] == {"skill": "rest", "inputs": {}}
    corrected, reason = baseline._enforce_next_objective(
        low_health, loot_plan, retreat["next_objective"]
    )
    assert corrected.skill == SkillRef("rest", BUILTIN_SKILL_REVISION)
    assert corrected.inputs == {}
    assert reason == "health is low; resting before combat"
    fight_plan = PlannerDecision(
        "skill",
        SkillRef("fight", BUILTIN_SKILL_REVISION),
        {"target": "Rotting Dead"},
        "keep fighting at low health",
    )
    corrected, reason = baseline._enforce_next_objective(
        low_health, fight_plan, retreat["next_objective"]
    )
    assert corrected.skill == SkillRef("rest", BUILTIN_SKILL_REVISION)
    assert reason == "health is low; resting before combat"


def test_loot_skill_checks_combat_before_opening():
    async def scenario():
        actions = []
        state = {"in_combat": True}
        attacker = {
            "guid": "0xattacker",
            "name": "Rotting Dead",
            "type": "creature",
            "alive": True,
            "distance": 3.0,
            "target": "0x00000000000003B0",
            "position": {"x": 3.0, "y": 0.0, "z": 0.0},
        }

        class Context:
            inputs = {"target": "Gloom Weed", "item": 12737}

            def __init__(self):
                self.health = 100

            def snapshot(self, **_options):
                return {
                    "character": {
                        "guid": "0x00000000000003B0",
                        "alive": True,
                        "in_combat": state["in_combat"],
                        "health": self.health,
                        "max_health": 100,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "nearby": [attacker],
                }

            async def action(self, name, *args, **kwargs):
                actions.append((name, args, kwargs))
                if name == "move_to":
                    state["in_combat"] = False
                    attacker["target"] = None
                    return {"result": "arrived"}
                if name == "stop_attack":
                    return {"result": "stopped"}
                raise AssertionError(f"unexpected action {name}")

        skill = QuestSkills({})
        healthy = await skill.loot(Context())
        assert healthy.status == "needs_replan"
        assert "in combat" in healthy.reason
        assert actions == []

        state["in_combat"] = True
        attacker["target"] = "0x00000000000003B0"
        low = Context()
        low.health = 20
        retreated = await skill.loot(low)
        assert retreated.status == "needs_replan"
        assert "retreated from attacker" in retreated.reason
        assert actions[0][0] == "move_to"
        assert actions[-1][0] == "stop_attack"
        assert all(name != "loot" for name, _args, _kwargs in actions)

    asyncio.run(scenario())


def test_fight_stops_retrying_spell_rejected_for_equipped_weapon():
    async def scenario():
        actions = []
        state = {"snapshots": 0, "cast_failed": False}
        target = {
            "guid": "0x10",
            "name": "Rotting Dead",
            "type": "creature",
            "alive": True,
            "distance": 3.0,
            "health": 50,
            "max_health": 50,
            "position": {"x": 1.0, "y": 0.0, "z": 0.0},
        }

        class Context:
            inputs = {"target": "Rotting Dead", "spell": 78}

            def snapshot(self, **_options):
                state["snapshots"] += 1
                if state["cast_failed"] and state["snapshots"] >= 4:
                    target["alive"] = False
                    target["health"] = 0
                return {
                    "character": {
                        "guid": "0x1",
                        "alive": True,
                        "health": 100,
                        "max_health": 100,
                        "in_combat": True,
                        "rage": 200,
                        "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                    },
                    "nearby": [target],
                    "spellbook": [
                        {
                            "id": 78,
                            "name": "Heroic Strike",
                            "power_type": "rage",
                            "power_cost": 150,
                            "ready": True,
                        }
                    ],
                }

            async def action(self, name, *_args, **_kwargs):
                actions.append(name)
                if name == "face":
                    return {"result": "faced"}
                if name == "attack":
                    return {"result": "started"}
                if name == "cast":
                    state["cast_failed"] = True
                    return {"result": "failed", "reason": "equipped_item_class_mainhand"}
                return {"result": "ok"}

        result = await QuestSkills({}).fight(Context())

        assert result.status == "done"
        assert actions.count("cast") == 1

    asyncio.run(scenario())


def test_in_combat_fight_retargets_a_gameobject_to_the_living_attacker():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._objective_mismatches = 0
    snapshot = {
        "character": {"guid": "0x1", "in_combat": True},
        "nearby": [
            {
                "guid": "0x10",
                "name": "Rot Hide Graverobber",
                "type": "creature",
                "alive": True,
                "target": "0x1",
                "distance": 3.0,
            },
            {
                "guid": "0x20",
                "name": "Gloom Weed",
                "type": "gameobject",
                "distance": 1.0,
            },
        ],
    }
    objective = {
        "skill": "loot",
        "inputs": {"target": "Gloom Weed", "item": 12737},
        "quest": 5481,
    }
    plan = PlannerDecision(
        "skill",
        SkillRef("fight", BUILTIN_SKILL_REVISION),
        {"target": "Gloom Weed"},
        "fight while attacked",
    )

    retargeted, reason = baseline._enforce_next_objective(snapshot, plan, objective)
    assert retargeted.skill == plan.skill
    assert retargeted.inputs == {"target": "Rot Hide Graverobber"}
    assert reason == "retargeted fight to the active attacker"


def test_in_combat_fight_without_a_living_target_follows_the_derived_objective():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._objective_mismatches = 0
    snapshot = {
        "character": {"guid": "0x1", "in_combat": True},
        "nearby": [
            {
                "guid": "0x20",
                "name": "Gloom Weed",
                "type": "gameobject",
                "distance": 1.0,
            }
        ],
    }
    objective = {
        "skill": "loot",
        "inputs": {"target": "Gloom Weed", "item": 12737},
        "quest": 5481,
    }
    plan = PlannerDecision(
        "skill",
        SkillRef("fight", BUILTIN_SKILL_REVISION),
        {"target": "Gloom Weed"},
        "fight while attacked",
    )

    overridden, reason = baseline._enforce_next_objective(snapshot, plan, objective)
    assert overridden.skill == SkillRef("loot", BUILTIN_SKILL_REVISION)
    assert overridden.inputs == objective["inputs"]
    assert reason == "no living creature matches the requested fight target"


def test_fight_skill_refuses_a_gameobject_target():
    async def scenario():
        class Context:
            inputs = {"target": "Gloom Weed"}

            @staticmethod
            def snapshot(**_options):
                return {
                    "character": {"alive": True},
                    "spellbook": [],
                    "nearby": [
                        {
                            "guid": "0x20",
                            "name": "Gloom Weed",
                            "type": "gameobject",
                            "alive": True,
                            "distance": 2.0,
                        }
                    ],
                }

            async def action(self, *_args):
                raise AssertionError("must not attack a gameobject")

        result = await QuestSkills({}).fight(Context())
        assert result.status == "needs_replan"
        assert "is not a creature" in result.reason

    asyncio.run(scenario())


def test_travel_objective_overrides_local_goto_without_waiting_for_a_second_mismatch():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline._objective_mismatches = 0
    objective = {
        "skill": "travel",
        "inputs": {"destination": "Solliden Farmstead"},
        "quest": 427,
    }
    local_search = PlannerDecision(
        "skill",
        SkillRef("goto", BUILTIN_SKILL_REVISION),
        {"target": "Solliden Farmstead"},
        "walk toward the area",
    )
    overridden, reason = baseline._enforce_next_objective(
        {"character": {"in_combat": False}}, local_search, objective
    )
    assert overridden.skill == SkillRef("travel", BUILTIN_SKILL_REVISION)
    assert overridden.inputs == {"destination": "Solliden Farmstead"}
    assert reason == "use area travel to reach the derived quest destination"

    wrong_town = PlannerDecision(
        "skill",
        SkillRef("travel", BUILTIN_SKILL_REVISION),
        {"destination": "Brill"},
        "travel to Brill first",
    )
    redirected, redirected_reason = baseline._enforce_next_objective(
        {"character": {"in_combat": False}}, wrong_town, objective
    )
    assert redirected.inputs == {"destination": "Solliden Farmstead"}
    assert redirected_reason == "use area travel to reach the derived quest destination"

    fight = PlannerDecision(
        "skill",
        SkillRef("fight", BUILTIN_SKILL_REVISION),
        {"target": "Ravaged Corpse"},
        "defend against an attacker",
    )
    allowed, allowed_reason = baseline._enforce_next_objective(
        {"character": {"in_combat": True}}, fight, objective
    )
    assert allowed is fight and allowed_reason is None


def test_item_quest_guides_source_creatures_loot_and_turn_in(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "young scavenger": {
            "position": {"x": 20.0, "y": 20.0, "z": 0.0},
            "map_id": 0,
        },
        "duskbat": {"position": {"x": 25.0, "y": 25.0, "z": 0.0}, "map_id": 0},
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    quest = {
        "title": "The Damned",
        "objective_text": "Novice Elreth requires 6 Scavenger Paws and 6 Duskbat Wings.",
        "details": "You'll find a good number of wolves and bats to the south.",
        "objectives": [
            {"creature_id": 0, "kill_count": 0, "required_item_id": 3265, "required_item_count": 6},
            {"creature_id": 0, "kill_count": 0, "required_item_id": 3264, "required_item_count": 6},
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 2,
            "xp": 0,
            "next_level_xp": 1000,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {376: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {376: quest},
        "creature_names": {},
        "item_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    active = planned["quests_and_directions"][0]
    assert active["targets"]["speak_with"] == ["Novice Elreth"]
    assert active["targets"]["speak_with_role"] == "turn_in"
    assert [
        target.get("name") or target.get("text_name")
        for target in active["targets"]["item_targets"]
    ] == ["Scavenger Paws", "Duskbat Wings"]
    assert planned["next_objective"]["skill"] == "goto"
    assert planned["next_objective"]["inputs"] == {"target": "Young Scavenger"}

    living = {
        "guid": "0x10",
        "type": "creature",
        "name": "Young Scavenger",
        "distance": 3.0,
        "alive": True,
        "lootable": False,
        "position": {"x": 3.0, "y": 0.0, "z": 0.0},
    }
    spellbook = [
        {"id": 133, "name": "Fireball", "power_cost": 30, "ready": True},
        {"id": 168, "name": "Frost Armor", "power_cost": 25, "ready": True},
    ]
    hunting = baseline._supplement(
        {
            **base,
            "nearby": [living],
            "character": {**base["character"], "mana": 135},
            "spellbook": spellbook,
        }
    )
    assert hunting["next_objective"]["skill"] == "fight"
    assert hunting["next_objective"]["inputs"] == {
        "target": "Young Scavenger",
        "spell": 133,
    }

    corpse = {**living, "alive": False, "lootable": True}
    looting = baseline._supplement({**base, "nearby": [corpse]})
    assert looting["next_objective"] == {
        "skill": "loot",
        "inputs": {"target": "Young Scavenger", "item": 3265},
        "quest": 376,
        "remaining": 6,
        "item": "Scavenger Paws",
    }

    baseline.ignored_corpses = {("0x10", 3265): time.monotonic()}
    skipping = baseline._supplement({**base, "nearby": [corpse]})
    assert skipping["next_objective"]["skill"] == "goto"
    assert skipping["next_objective"]["inputs"] == {"target": "Young Scavenger"}
    baseline.ignored_corpses = {}

    baseline.sightings = {}
    exploring = baseline._supplement(base)
    assert exploring["next_objective"] == {
        "skill": "scout",
        "inputs": {"heading": "S", "yards": 30},
        "quest": 376,
        "item": "Scavenger Paws",
    }

    partial_inventory = [{"guid": "0x100", "entry": 3265, "count": 2, "name": "Scavenger Paw"}]
    partial_snapshot = {**base, "inventory": partial_inventory}
    partial_plan = baseline._supplement(partial_snapshot)
    assert partial_plan["quests_and_directions"][0]["state"]["counts"] == [2, 0, 0, 0]
    assert "counts=[2, 0, 0, 0]" in QuestBaseline._quest_target_hint(partial_snapshot)

    npc = {
        "guid": "0x20",
        "type": "creature",
        "name": "Novice Elreth",
        "distance": 2.0,
        "alive": True,
        "position": {"x": 1.0, "y": 1.0, "z": 0.0},
    }
    inventory = [
        {"guid": "0x100", "entry": 3265, "count": 6, "name": "Scavenger Paw"},
        {"guid": "0x101", "entry": 3264, "count": 6, "name": "Duskbat Wing"},
    ]
    ready = baseline._supplement({**base, "nearby": [npc], "inventory": inventory})
    assert ready["next_objective"]["skill"] == "turn_in"
    assert ready["next_objective"]["inputs"] == {"quest": 376, "target": "Novice Elreth"}


def test_item_objective_with_lowercase_connector_populates_source(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "apothecary johaan": {
            "position": {"x": 40.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        },
        "decrepit darkhound": {
            "position": {"x": 10.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        },
        "cursed darkhound": {
            "position": {"x": 500.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        },
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    baseline._objective_mismatches = 0
    quest = {
        "title": "A New Plague",
        "objective_text": (
            "Apothecary Johaan in the town of Brill wants you to collect "
            "5 Vials of Darkhound Blood."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 2858,
                "required_item_count": 5,
            }
        ],
    }
    snapshot = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 6,
            "xp": 0,
            "next_level_xp": 3600,
            "money": 0,
            "class": "priest",
            "health": 137,
            "max_health": 137,
        },
        "nearby": [],
        "quest_log": {367: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {367: quest},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(snapshot)

    targets = planned["quests_and_directions"][0]["targets"]["item_targets"]
    assert targets[0]["text_name"] == "Vials of Darkhound Blood"
    assert planned["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Decrepit Darkhound"},
        "quest": 367,
        "remaining": 5,
        "item": "Vials of Darkhound Blood",
    }


def test_item_source_hint_filters_and_rotates_scarlet_casters(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "scarlet convert": {
            "position": {"x": 10.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        },
        "scarlet initiate": {
            "position": {"x": 5.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        },
        "scarlet warrior": {
            "position": {"x": 1.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        },
        "marla's grave": {
            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        },
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "title": "The Scarlet Crusade",
        "objective_text": (
            "Bring Executor Arren 12 Scarlet Armbands from Scarlet Converts and Scarlet Initiates."
        ),
        "details": (
            "My scouts report the Scarlet Crusade camp is southeast of here. Their unholy zeal "
            "makes them dangerous, and their Lich King's Scourge allies are no better."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 3266,
                "required_item_count": 12,
            }
        ],
    }
    grave = {
        "guid": "0x178090",
        "type": "gameobject",
        "name": "Marla's Grave",
        "gameobject_type": 10,
        "distance": 2.0,
        "position": {"x": 2.0, "y": 0.0, "z": 0.0},
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 5,
            "xp": 0,
            "next_level_xp": 2800,
            "money": 0,
        },
        "nearby": [grave],
        "quest_log": {381: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {381: quest},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {178090: "Marla's Grave"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    targets = planned["quests_and_directions"][0]["targets"]["item_targets"]
    assert targets[0]["text_name"] == "Scarlet Armbands"
    assert planned["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Scarlet Initiate"},
        "quest": 381,
        "remaining": 12,
        "item": "Scarlet Armbands",
    }

    baseline.recent = [
        {
            "action": "search",
            "args": {"target": "Scarlet Initiate"},
            "result": "Scarlet Initiate was not seen alive after searching around the area",
        }
    ]
    rotated = baseline._supplement(base)
    assert rotated["next_objective"]["inputs"] == {"target": "Scarlet Convert"}

    baseline.sightings = {"marla's grave": baseline.sightings["marla's grave"]}
    scouting = baseline._supplement(base)
    assert scouting["next_objective"] == {
        "skill": "scout",
        "inputs": {"heading": "SE", "yards": 30},
        "quest": 381,
        "item": "Scarlet Armbands",
    }


def test_item_quest_uses_inventory_and_bring_recipient_after_reconnect(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "executor arren": {
            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        }
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "title": "The Scarlet Crusade",
        "objective_text": (
            "Bring Executor Arren 12 Scarlet Armbands from Scarlet Converts and Scarlet Initiates."
        ),
        "details": "My scouts report the Scarlet Crusade camp is southeast of here.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 3266,
                "required_item_count": 12,
            }
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 5,
            "xp": 0,
            "next_level_xp": 2800,
            "money": 0,
        },
        "nearby": [
            {
                "guid": "0x20",
                "type": "creature",
                "name": "Executor Arren",
                "distance": 2.0,
                "alive": True,
                "position": {"x": 2.0, "y": 0.0, "z": 0.0},
            }
        ],
        "quest_log": {381: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {381: quest},
        "creature_names": {},
        "item_names": {3266: "Scarlet Armband"},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [{"guid": "0x100", "entry": 3266, "count": 5, "name": "Scarlet Armband"}],
        "spellbook": [],
        "dialog": None,
    }

    partial = baseline._supplement(base)
    assert partial["quests_and_directions"][0]["targets"]["speak_with"] == ["Executor Arren"]
    assert partial["quests_and_directions"][0]["state"]["counts"] == [5, 0, 0, 0]
    assert "counts=[5, 0, 0, 0]" in QuestBaseline._quest_target_hint(base)

    ready = baseline._supplement(
        {
            **base,
            "inventory": [{"guid": "0x100", "entry": 3266, "count": 12, "name": "Scarlet Armband"}],
        }
    )
    assert ready["next_objective"] == {
        "skill": "turn_in",
        "inputs": {"quest": 381, "target": "Executor Arren"},
        "quest": 381,
    }


def test_completed_delivery_travels_to_named_area_before_finding_npc(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "title": "Vital Intelligence",
        "objective_text": ("Deliver the Scarlet Crusade Documents to Executor Zygand in Brill."),
        "details": "Take the road north out of Deathknell and follow the eastern fork.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 2885,
                "required_item_count": 1,
            }
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 1849.0, "y": 1580.0, "z": 94.7},
            "location": {
                "zone": "Tirisfal Glades",
                "subzone": "Deathknell",
            },
            "level": 5,
            "xp": 0,
            "next_level_xp": 2800,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {383: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {383: quest},
        "creature_names": {},
        "item_names": {2885: "Scarlet Crusade Documents"},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [
            {
                "guid": "0x100",
                "entry": 2885,
                "count": 1,
                "name": "Scarlet Crusade Documents",
            }
        ],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    assert planned["next_objective"] == {
        "skill": "travel",
        "inputs": {"destination": "Brill"},
        "quest": 383,
    }

    in_brill = {
        **base,
        "character": {
            **base["character"],
            "position": {"x": 2340.0, "y": 363.0, "z": 37.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
        },
    }
    arrived = baseline._supplement(in_brill)
    assert arrived["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Executor Zygand"},
        "quest": 383,
    }

    npc = {
        "guid": "0x1515",
        "type": "creature",
        "name": "Executor Zygand",
        "distance": 3.0,
        "alive": True,
        "position": {"x": 2342.0, "y": 363.0, "z": 37.0},
    }
    ready = baseline._supplement({**in_brill, "nearby": [npc]})
    assert ready["next_objective"] == {
        "skill": "turn_in",
        "inputs": {"quest": 383, "target": "Executor Zygand"},
        "quest": 383,
    }


def test_kill_quest_travels_to_stated_area_before_walking_to_distant_spawn(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}

    class Player:
        @staticmethod
        def events(_kinds):
            return []

        @staticmethod
        def plan_travel(destination):
            if destination == "Solliden Farmstead":
                return {"result": "routes"}
            return {"result": "unknown_destination"}

    baseline.player = Player()
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "title": "At War With The Scarlet Crusade",
        "objective_text": ("Executor Zygand of Brill wants you to kill 10 Scarlet Warriors."),
        "details": (
            "Prove to me you are capable of serving The Dark Lady by travelling west "
            "to the tower past the Solliden Farmstead and slay 10 Scarlet Warriors."
        ),
        "objectives": [
            {
                "creature_id": 1535,
                "kill_count": 10,
                "required_item_id": 0,
                "required_item_count": 0,
            }
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 2340.0, "y": 363.0, "z": 37.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
            "level": 5,
            "xp": 2522,
            "next_level_xp": 2800,
            "money": 98,
            "health": 122,
            "max_health": 122,
            "in_combat": False,
        },
        "nearby": [],
        "quest_log": {427: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {427: quest},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    expected = {
        "skill": "travel",
        "inputs": {"destination": "Solliden Farmstead"},
        "quest": 427,
        "remaining": 10,
        "return_npc": ["Executor Zygand"],
    }
    assert planned["next_objective"] == expected

    baseline.sightings = {
        "scarlet warrior": {
            "position": {"x": 2291.0, "y": 1661.0, "z": 48.8},
            "map_id": 0,
        }
    }
    assert baseline._supplement(base)["next_objective"] == expected

    arrived = baseline._supplement(
        {
            **base,
            "character": {
                **base["character"],
                "position": {"x": 2331.25, "y": 1405.25, "z": 0.0},
                "location": {"zone": "Tirisfal Glades", "subzone": "Solliden Farmstead"},
            },
        }
    )
    assert arrived["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Scarlet Warrior"},
        "quest": 427,
        "remaining": 10,
        "return_npc": ["Executor Zygand"],
    }


def test_over_level_quest_waits_for_an_easier_quest_or_available_questgiver(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(
        events=lambda _kinds: [],
        plan_travel=lambda _destination: {"result": "routes"},
    )
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    scarlet = {
        "quest_level": 8,
        "title": "At War With The Scarlet Crusade",
        "objective_text": "Executor Zygand of Brill wants you to kill 10 Scarlet Warriors.",
        "details": (
            "Prove to me you are capable of serving The Dark Lady by travelling west "
            "to the tower past the Solliden Farmstead and slay 10 Scarlet Warriors."
        ),
        "objectives": [{"creature_id": 1535, "kill_count": 10}],
    }
    putrid = {
        "quest_level": 6,
        "title": "A Putrid Task",
        "objective_text": "Deathguard Dillinger wants you to kill 8 Rotting Dead.",
        "objectives": [{"creature_id": 1525, "kill_count": 8}],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 2340.0, "y": 363.0, "z": 37.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
            "level": 5,
            "xp": 2577,
            "next_level_xp": 2800,
            "money": 98,
            "health": 122,
            "max_health": 122,
            "in_combat": False,
        },
        "nearby": [],
        "quest_log": {
            427: {"complete": False, "counts": [0, 0, 0, 0]},
            404: {"complete": False, "counts": [0, 0, 0, 0]},
        },
        "quests": {427: scarlet, 404: putrid},
        "creature_names": {1535: "Scarlet Warrior", 1525: "Rotting Dead"},
        "item_names": {},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    easier = baseline._supplement(base)
    assert easier["next_objective"]["quest"] == 404
    assert easier["next_objective"]["inputs"] == {"target": "Rotting Dead"}

    only_hard = {
        **base,
        "quest_log": {427: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {427: scarlet},
        "nearby": [
            {
                "guid": "0x20",
                "type": "creature",
                "name": "Deathguard Dillinger",
                "distance": 20.0,
                "alive": True,
                "is_questgiver": True,
                "quest_status": "available",
                "position": {"x": 2320.0, "y": 363.0, "z": 37.0},
            }
        ],
    }
    redirected = baseline._supplement(only_hard)
    assert redirected["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Deathguard Dillinger"},
    }

    ready = baseline._supplement(
        {
            **only_hard,
            "character": {**only_hard["character"], "level": 7, "xp": 100},
            "nearby": [],
        }
    )
    assert ready["next_objective"]["skill"] == "travel"
    assert ready["next_objective"]["inputs"] == {"destination": "Solliden Farmstead"}


def test_over_level_quest_travels_to_quest_hub_before_red_area(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}

    class Player:
        hub_arrived = False

        @staticmethod
        def events(_kinds):
            return []

        def plan_travel(self, destination):
            if destination == "Brill" and self.hub_arrived:
                return {"result": "arrived"}
            return {"result": "routes"}

    player = Player()
    baseline.player = player
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "quest_level": 8,
        "title": "At War With The Scarlet Crusade",
        "objective_text": "Executor Zygand of Brill wants you to kill 10 Scarlet Warriors.",
        "details": (
            "Prove to me you are capable of serving The Dark Lady by travelling west "
            "to the tower past the Solliden Farmstead and slay 10 Scarlet Warriors."
        ),
        "objectives": [{"creature_id": 1535, "kill_count": 10}],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 2331.25, "y": 1405.25, "z": 33.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Solliden Farmstead"},
            "level": 5,
            "xp": 2577,
            "next_level_xp": 2800,
            "money": 98,
            "health": 122,
            "max_health": 122,
            "in_combat": False,
        },
        "nearby": [],
        "quest_log": {427: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {427: quest},
        "creature_names": {1535: "Scarlet Warrior"},
        "item_names": {},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    away = baseline._supplement(base)
    assert away["next_objective"] == {
        "skill": "travel",
        "inputs": {"destination": "Brill"},
        "quest": 427,
    }

    in_brill = baseline._supplement(
        {
            **base,
            "character": {
                **base["character"],
                "position": {"x": 2349.71, "y": 484.75, "z": 33.37},
                "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
            },
        }
    )
    assert in_brill["next_objective"] == {
        "skill": "travel",
        "inputs": {"destination": "Brill"},
        "quest": 427,
    }

    player.hub_arrived = True
    at_hub = baseline._supplement(
        {
            **base,
            "character": {
                **base["character"],
                "position": {"x": 2278.08, "y": 295.59, "z": 36.82},
                "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
            },
        }
    )
    assert at_hub["next_objective"]["skill"] == "travel"
    assert at_hub["next_objective"]["inputs"] == {"destination": "Solliden Farmstead"}


def test_broken_equipment_routes_to_a_repair_vendor_before_questing(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "abe winters": {
            "position": {"x": 2237.77, "y": 312.29, "z": 35.0},
            "map_id": 0,
            "type": "creature",
            "can_repair": True,
        }
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(
        events=lambda _kinds: [],
        plan_travel=lambda _destination: {"result": "routes"},
    )
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "quest_level": 6,
        "title": "A Putrid Task",
        "objective_text": "Bring 7 Putrid Claws to Deathguard Dillinger in Brill.",
        "details": (
            "Scourge have infested the area west of Brill. Beat back the rotting dead "
            "and ravaged corpses and bring back their putrid claws."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 2855,
                "required_item_count": 7,
            }
        ],
    }
    broken_weapon = {
        "slot_name": "main_hand",
        "guid": "0x100",
        "entry": 25,
        "max_durability": 20,
        "durability": 0,
        "broken": True,
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 2331.25, "y": 1405.25, "z": 33.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Solliden Farmstead"},
            "level": 5,
            "xp": 2577,
            "next_level_xp": 2800,
            "money": 100,
            "health": 122,
            "max_health": 122,
            "in_combat": False,
        },
        "nearby": [],
        "quest_log": {404: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {404: quest},
        "creature_names": {1525: "Rotting Dead", 1526: "Ravaged Corpse"},
        "item_names": {2855: "Putrid Claw"},
        "gameobject_names": {},
        "equipment": [broken_weapon],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    away = baseline._supplement(base)
    assert away["next_objective"] == {
        "skill": "travel",
        "inputs": {"destination": "Brill"},
        "reason": "equipment is damaged; travel to Brill for repairs",
    }

    brill_snapshot = {
        **base,
        "character": {
            **base["character"],
            "position": {"x": 2287.66, "y": 403.37, "z": 33.92},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
        },
    }
    in_brill = baseline._supplement(brill_snapshot)
    assert in_brill["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Abe Winters"},
        "reason": "equipment is damaged; travel to repair vendor Abe Winters",
    }

    vendor = {
        "guid": "0x20",
        "name": "Abe Winters",
        "type": "creature",
        "distance": 3.0,
        "alive": True,
        "can_repair": True,
        "position": {"x": 2237.77, "y": 312.29, "z": 35.0},
    }
    at_vendor = baseline._supplement({**brill_snapshot, "nearby": [vendor]})
    assert at_vendor["next_objective"] == {
        "skill": "repair",
        "inputs": {"target": "Abe Winters"},
        "reason": "equipment is damaged; repair it with Abe Winters",
    }

    baseline.recent = [
        {
            "action": "repair",
            "args": {},
            "result": "partially repaired equipment: 2 items repaired, 4 still damaged",
        }
    ]
    after_attempt = baseline._supplement({**brill_snapshot, "nearby": [vendor]})
    assert after_attempt["next_objective"]["skill"] != "repair"


def test_repair_objective_waits_for_affordable_copper_and_material_income(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(
        events=lambda _kinds: [], plan_travel=lambda _dest: {"result": "routes"}
    )
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    baseline._objective_mismatches = 0
    vendor = {
        "guid": "0x20",
        "name": "Eliza Callen",
        "type": "creature",
        "distance": 4.0,
        "alive": True,
        "can_repair": True,
        "is_questgiver": False,
        "quest_status": "none",
    }
    quest = {
        "quest_level": 6,
        "title": "A Putrid Task",
        "objective_text": "Bring 7 Putrid Claws to Deathguard Dillinger in Brill.",
        "details": "Beat back the rotting dead and ravaged corpses west of Brill.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 2855,
                "required_item_count": 7,
            }
        ],
    }
    snapshot = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
            "level": 6,
            "xp": 292,
            "next_level_xp": 3600,
            "money": 6,
            "health": 100,
            "max_health": 137,
            "in_combat": False,
        },
        "nearby": [vendor],
        "quest_log": {404: {"complete": False, "counts": [3, 0, 0, 0]}},
        "quests": {404: quest},
        "creature_names": {1525: "Rotting Dead", 1526: "Ravaged Corpse"},
        "item_names": {2855: "Putrid Claw"},
        "gameobject_names": {},
        "equipment": [
            {
                "slot_name": "main_hand",
                "guid": "0x100",
                "entry": 35,
                "max_durability": 25,
                "durability": 1,
                "item_level": 2,
                "quality": "normal",
            },
            {
                "slot_name": "chest",
                "guid": "0x101",
                "entry": 6140,
                "max_durability": 35,
                "durability": 0,
                "broken": True,
                "item_level": 1,
                "quality": "poor",
            },
        ],
        "inventory": [{"guid": "0x200", "entry": 2855, "name": "Putrid Claw", "count": 3}],
        "spellbook": [],
        "dialog": None,
    }

    poor = baseline._supplement(snapshot)
    assert poor["next_objective"]["skill"] == "goto"
    assert poor["next_objective"]["quest"] == 404
    assert "reason" not in poor["next_objective"]

    affordable = baseline._supplement(
        {**snapshot, "character": {**snapshot["character"], "money": 25}}
    )
    assert affordable["next_objective"] == {
        "skill": "repair",
        "inputs": {"target": "Eliza Callen"},
        "reason": "equipment is damaged; repair it with Eliza Callen",
    }

    baseline.recent = []
    priority_snapshot = {
        **snapshot,
        "character": {**snapshot["character"], "money": 8},
        "equipment": [
            snapshot["equipment"][0],
            {
                "slot_name": "wrist",
                "guid": "0x102",
                "entry": 6060,
                "max_durability": 10,
                "durability": 9,
                "item_level": 5,
                "quality": "normal",
            },
        ],
    }
    waiting_on_weapon = baseline._supplement(priority_snapshot)
    assert waiting_on_weapon["next_objective"]["skill"] != "repair"
    assert baseline._repair_cost_floor(priority_snapshot) == 19

    cheap_damage = {
        **snapshot,
        "equipment": [
            {
                "slot_name": "main_hand",
                "guid": "0x100",
                "entry": 35,
                "max_durability": 4,
                "durability": 1,
                "item_level": 1,
                "quality": "poor",
            }
        ],
    }
    baseline.recent = [
        {"action": "repair", "result": "no_repair_update", "money": 6},
        *[{"action": "goto", "result": "moved", "money": 6} for _ in range(8)],
    ]
    waiting = baseline._supplement(
        {**cheap_damage, "character": {**cheap_damage["character"], "money": 15}}
    )
    assert waiting["next_objective"]["skill"] == "goto"
    assert waiting["next_objective"]["quest"] == 404
    retried = baseline._supplement(
        {**cheap_damage, "character": {**cheap_damage["character"], "money": 16}}
    )
    assert retried["next_objective"]["skill"] == "repair"


def test_equip_upgrade_objective_uses_slot_type_and_class_restrictions(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    baseline._objective_mismatches = 0

    def item(
        guid,
        entry,
        name,
        category,
        subtype,
        item_level,
        *,
        quality="normal",
        inventory_type=0,
        damage=(),
    ):
        return {
            "guid": guid,
            "entry": entry,
            "name": name,
            "category": category,
            "subtype": subtype,
            "item_level": item_level,
            "quality": quality,
            "required_level": 0,
            "inventory_type": inventory_type,
            "damage": damage,
        }

    robe = item(
        "0xrobe",
        6140,
        "Apprentice's Robe",
        "Armor",
        "Cloth Armor",
        1,
        quality="poor",
        inventory_type=20,
    )
    boots = item(
        "0xboots",
        55,
        "Apprentice's Boots",
        "Armor",
        "Miscellaneous Armor",
        1,
        inventory_type=8,
    )
    staff = item(
        "0xstaff",
        35,
        "Bent Staff",
        "Weapon",
        "Staff",
        2,
        inventory_type=17,
        damage=((3.0, 5.0, 0),),
    )
    vest = item("0xvest", 3270, "Flax Vest", "Armor", "Cloth Armor", 5, inventory_type=5)
    new_staff = item(
        "0xnewstaff",
        3277,
        "Executor Staff",
        "Weapon",
        "Staff",
        5,
        inventory_type=17,
        damage=((6.0, 9.0, 0),),
    )
    dagger = item(
        "0xdagger",
        3268,
        "Forsaken Dagger",
        "Weapon",
        "Dagger",
        5,
        inventory_type=13,
        damage=((2.0, 4.0, 0),),
    )
    new_boots = item("0xnewboots", 3274, "Flax Boots", "Armor", "Cloth Armor", 5, inventory_type=8)
    water = item("0xwater", 159, "Refreshing Spring Water", "Consumable", "", 5)
    broken_staff = item(
        "0xbrokenstaff",
        9999,
        "Broken Archmage Staff",
        "Weapon",
        "Staff",
        20,
        quality="rare",
        inventory_type=17,
        damage=((50.0, 60.0, 0),),
    )
    broken_staff.update({"durability": 0, "max_durability": 50, "broken": True})
    shortsword = item(
        "0xshortsword",
        25,
        "Worn Shortsword",
        "Weapon",
        "One-handed Sword",
        2,
        inventory_type=21,
        damage=((1.0, 3.0, 0),),
    )
    shortsword.update({"durability": 20, "max_durability": 20, "broken": False})
    equipment = [None] * 19
    equipment[4] = robe
    equipment[7] = boots
    equipment[15] = staff
    snapshot = {
        "character": {
            "guid": "0x1",
            "name": "Maelis",
            "class": "mage",
            "map_id": 0,
            "level": 6,
            "xp": 292,
            "next_level_xp": 3600,
            "money": 6,
            "health": 137,
            "max_health": 137,
            "in_combat": False,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
        },
        "nearby": [],
        "quest_log": {},
        "quests": {},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {},
        "equipment": equipment,
        "inventory": [
            robe,
            boots,
            staff,
            vest,
            new_staff,
            dagger,
            new_boots,
            water,
            broken_staff,
        ],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(snapshot)
    assert planned["next_objective"] == {
        "skill": "equip",
        "inputs": {"item": 3277},
        "reason": "equip Executor Staff as an upgrade over Bent Staff in the main_hand slot",
    }
    plan = PlannerDecision(
        "skill",
        SkillRef("goto", BUILTIN_SKILL_REVISION),
        {"target": "Ravaged Corpse"},
        "go questing first",
    )
    corrected, reason = baseline._enforce_next_objective(snapshot, plan, planned["next_objective"])
    assert corrected.skill == SkillRef("equip", BUILTIN_SKILL_REVISION)
    assert corrected.inputs == {"item": 3277}
    assert reason == "follow derived equip objective"

    baseline.recent = [{"action": "equip", "args": {"item": 3277}, "result": "cant_equip_item"}]
    after_failure = baseline._supplement(snapshot)
    assert after_failure["next_objective"] == {
        "skill": "equip",
        "inputs": {"item": 3270},
        "reason": "equip Flax Vest as an upgrade over Apprentice's Robe in the chest slot",
    }

    upgraded = {**snapshot, "equipment": list(equipment)}
    upgraded["equipment"][15] = new_staff
    baseline.recent = []
    next_upgrade = baseline._supplement(upgraded)
    assert next_upgrade["next_objective"]["inputs"] == {"item": 3270}

    priest = {
        **snapshot,
        "character": {**snapshot["character"], "class": "priest"},
        "equipment": [None] * 19,
        "inventory": [dagger, water],
    }
    assert baseline._supplement(priest).get("next_objective") is None

    broken_weapon = {
        **new_staff,
        "guid": "0xbrokenweapon",
        "durability": 0,
        "max_durability": 35,
        "broken": True,
    }
    broken_equipment = [None] * 19
    broken_equipment[15] = broken_weapon
    rescued = baseline._supplement(
        {
            **snapshot,
            "character": {**snapshot["character"], "class": "warrior"},
            "equipment": broken_equipment,
            "inventory": [broken_weapon, shortsword],
        }
    )
    assert rescued["next_objective"]["inputs"] == {"item": 25}


def test_planner_omits_inactive_questgivers_and_historical_rewards(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {3901: {"quest": 3901, "xp": 250}}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    baseline._objective_mismatches = 0
    snapshot = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
            "level": 6,
            "xp": 292,
            "next_level_xp": 3600,
            "money": 6,
            "health": 137,
            "max_health": 137,
            "in_combat": False,
        },
        "nearby": [
            {
                "guid": "0x10",
                "name": "Eliza Callen",
                "type": "creature",
                "distance": 5.0,
                "alive": True,
                "can_repair": True,
                "is_vendor": True,
                "is_questgiver": False,
                "quest_status": "none",
            },
            {
                "guid": "0x11",
                "name": "Carolai Anise",
                "type": "creature",
                "distance": 10.0,
                "alive": True,
                "is_questgiver": True,
                "quest_status": "none",
                "quest_marker": "none",
            },
            {
                "guid": "0x12",
                "name": "Deathguard Dillinger",
                "type": "creature",
                "distance": 15.0,
                "alive": True,
                "is_questgiver": True,
                "quest_status": "incomplete",
                "quest_marker": "gray_question_mark",
            },
            {
                "guid": "0x13",
                "name": "Apothecary Johaan",
                "type": "creature",
                "distance": 20.0,
                "alive": True,
                "is_questgiver": True,
                "quest_status": "available",
                "quest_marker": "yellow_exclamation",
            },
        ],
        "quest_log": {},
        "quests": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    supplement = baseline._supplement(snapshot)
    assert [row["name"] for row in supplement["visible_questgivers"]] == [
        "Deathguard Dillinger",
        "Apothecary Johaan",
    ]
    assert "reward_confirmations" not in supplement

    baseline.required_rewards = 1
    reward_goal = baseline._supplement(snapshot)
    assert reward_goal["reward_confirmations"] == [{"quest": 3901, "xp": 250}]


def test_no_active_quest_targets_nearest_available_questgiver(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    trainer = {
        "guid": "0x20",
        "type": "creature",
        "name": "Velma Warnam",
        "distance": 1.0,
        "alive": True,
        "is_trainer": True,
        "is_questgiver": False,
        "quest_status": "none",
        "position": {"x": 2240.0, "y": 308.0, "z": 36.0},
    }
    questgiver = {
        "guid": "0x21",
        "type": "creature",
        "name": "Executor Zygand",
        "distance": 20.0,
        "alive": True,
        "is_questgiver": True,
        "quest_status": "available",
        "position": {"x": 2260.0, "y": 308.0, "z": 36.0},
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 2240.0, "y": 308.0, "z": 36.0},
            "location": {"zone": "Tirisfal Glades", "subzone": "Brill"},
            "level": 5,
            "xp": 0,
            "next_level_xp": 2800,
            "money": 0,
        },
        "nearby": [trainer, questgiver],
        "quest_log": {},
        "quests": {},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    assert planned["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Executor Zygand"},
    }

    ready = baseline._supplement(
        {
            **base,
            "nearby": [{**questgiver, "distance": 3.0}, trainer],
        }
    )
    assert ready["next_objective"] == {
        "skill": "talk",
        "inputs": {"target": "Executor Zygand"},
    }


def test_travel_skill_delegates_to_travel_to():
    calls = []

    class Context:
        inputs = {"destination": "Brill"}

        @staticmethod
        async def action(name, *args):
            calls.append((name, args))
            return {"result": "arrived", "mode": "road"}

    result = asyncio.run(QuestSkills({}).travel(Context()))
    assert result.status == "done"
    assert result.reason == "arrived at Brill via road"
    assert calls == [("travel_to", ("Brill",))]


def test_item_quest_can_source_loot_from_gameobject_containers(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "equipment boxes": {
            "position": {"x": 20.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        }
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "title": "Scavenging Deathknell",
        "objective_text": (
            "Search Deathknell and the vicinity for 6 pieces of Scavenged Goods, and return "
            "them to Deathguard Saltain."
        ),
        "details": (
            "We need fresh recruits to search Deathknell for useful equipment. Most likely, "
            "they'll be in stacks of boxes."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 11127,
                "required_item_count": 6,
            }
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 4,
            "xp": 0,
            "next_level_xp": 1000,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {3902: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {3902: quest},
        "creature_names": {},
        "item_names": {11127: "Scavenged Goods"},
        "gameobject_names": {164662: "Equipment Boxes"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    remembered = baseline._supplement(base)
    assert remembered["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Equipment Boxes"},
        "quest": 3902,
        "remaining": 6,
        "item": "Scavenged Goods",
    }

    container = {
        "guid": "0x00F11002833600B00C",
        "name": "Equipment Boxes",
        "type": "gameobject",
        "entry": 164662,
        "gameobject_type": 3,
        "distance": 3.0,
        "position": {"x": 3.0, "y": 0.0, "z": 0.0},
    }
    planned = baseline._supplement({**base, "nearby": [container]})
    assert planned["next_objective"] == {
        "skill": "loot",
        "inputs": {"target": "Equipment Boxes", "item": 11127},
        "quest": 3902,
        "remaining": 6,
        "item": "Scavenged Goods",
    }


def test_item_named_like_gameobject_is_looted_instead_of_treated_as_creature(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "gloom weed": {
            "position": {"x": 20.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        }
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "quest_level": 6,
        "title": "Gordo's Task",
        "objective_text": (
            "Collect 3 Gloom Weed and deliver them to Junior Apothecary Holland in the "
            "Brill graveyard."
        ),
        "details": "Master want weeds. Us need gloom weed. Many weeds around here.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 12737,
                "required_item_count": 3,
            }
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 5,
            "xp": 2573,
            "next_level_xp": 2800,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {5481: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {5481: quest},
        # Nearby gameobjects can share an item name; never let that leak into
        # creature candidates and turn a container objective into a fight.
        "creature_names": {175566: "Gloom Weed"},
        "item_names": {12737: "Gloom Weed"},
        "gameobject_names": {175566: "Gloom Weed"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    remembered = baseline._supplement(base)
    assert remembered["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Gloom Weed"},
        "quest": 5481,
        "remaining": 3,
        "item": "Gloom Weed",
    }

    weed = {
        "guid": "0x00F11002ADE00000",
        "name": "Gloom Weed",
        "type": "gameobject",
        "entry": 175566,
        "gameobject_type": 3,
        "distance": 2.0,
        "position": {"x": 2.0, "y": 0.0, "z": 0.0},
    }
    planned = baseline._supplement({**base, "nearby": [weed]})
    assert planned["next_objective"] == {
        "skill": "loot",
        "inputs": {"target": "Gloom Weed", "item": 12737},
        "quest": 5481,
        "remaining": 3,
        "item": "Gloom Weed",
    }
    assert baseline.sightings["gloom weed"]["type"] == "gameobject"


def test_item_sources_include_creatures_named_in_the_quest_details(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "rotting dead": {
            "position": {"x": 20.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
            "type": "creature",
        },
        "ravaged corpse": {
            "position": {"x": 10.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
            "type": "creature",
        },
        "deathguard dillinger": {
            "position": {"x": 1.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
            "type": "creature",
        },
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "quest_level": 6,
        "title": "A Putrid Task",
        "objective_text": "Bring 7 Putrid Claws to Deathguard Dillinger in Brill.",
        "details": (
            "Scourge have trickled into Tirisfal Glades and have infested the area west "
            "of Brill, near the old bridge. Go there and beat back the rotting dead and "
            "ravaged corpses you find. Scatter their bones and bring back their putrid claws."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 2855,
                "required_item_count": 7,
            }
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 5,
            "xp": 2577,
            "next_level_xp": 2800,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {404: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {404: quest},
        "creature_names": {1525: "Rotting Dead", 1526: "Ravaged Corpse"},
        "item_names": {2855: "Putrid Claw"},
        "gameobject_names": {},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    assert planned["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Ravaged Corpse"},
        "quest": 404,
        "remaining": 7,
        "item": "Putrid Claw",
    }

    corpse = {
        "guid": "0x10",
        "name": "Rotting Dead",
        "type": "creature",
        "distance": 2.0,
        "alive": False,
        "lootable": True,
        "position": {"x": 2.0, "y": 0.0, "z": 0.0},
    }
    looting = baseline._supplement({**base, "nearby": [corpse]})
    assert looting["next_objective"] == {
        "skill": "loot",
        "inputs": {"target": "Rotting Dead", "item": 2855},
        "quest": 404,
        "remaining": 7,
        "item": "Putrid Claw",
    }


def test_named_kill_item_quest_targets_messenger_not_unrelated_containers(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "meven korgal": {
            "position": {"x": 10.0, "y": 0.0, "z": 0.0},
            "map_id": 0,
        }
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "title": "The Red Messenger",
        "objective_text": (
            "Kill Meven Korgal, the messenger, at the Crusader camp, then return any "
            "information you find to Executor Arren."
        ),
        "details": (
            "Reports from my superiors in Brill indicate that an agent of the Scarlet Crusade "
            "was dispatched from the Scarlet Monastery and sent here to Deathknell."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 2885,
                "required_item_count": 1,
            }
        ],
    }
    brill = {
        "guid": "0x146081",
        "type": "gameobject",
        "name": "Brill",
        "gameobject_type": 10,
        "distance": 2.0,
        "position": {"x": 2.0, "y": 0.0, "z": 0.0},
    }
    boxes = {
        "guid": "0x164662",
        "type": "gameobject",
        "name": "Equipment Boxes",
        "gameobject_type": 3,
        "distance": 3.0,
        "position": {"x": 3.0, "y": 0.0, "z": 0.0},
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 5,
            "xp": 0,
            "next_level_xp": 2800,
            "money": 0,
        },
        "nearby": [brill, boxes],
        "quest_log": {382: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {382: quest},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {146081: "Brill", 164662: "Equipment Boxes"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    assert planned["next_objective"] == {
        "skill": "goto",
        "inputs": {"target": "Meven Korgal"},
        "quest": 382,
        "remaining": 1,
        "item": "item 2885",
    }

    living = {
        "guid": "0x1667",
        "type": "creature",
        "name": "Meven Korgal",
        "distance": 3.0,
        "alive": True,
        "lootable": False,
        "position": {"x": 3.0, "y": 0.0, "z": 0.0},
    }
    fighting = baseline._supplement({**base, "nearby": [brill, boxes, living]})
    assert fighting["next_objective"]["skill"] == "fight"
    assert fighting["next_objective"]["inputs"] == {"target": "Meven Korgal"}

    corpse = {**living, "alive": False, "lootable": True}
    looting = baseline._supplement({**base, "nearby": [brill, boxes, corpse]})
    assert looting["next_objective"] == {
        "skill": "loot",
        "inputs": {"target": "Meven Korgal", "item": 2885},
        "quest": 382,
        "remaining": 1,
        "item": "item 2885",
    }


def test_loot_opens_a_visible_equipment_box():
    async def scenario():
        actions = []
        container_guid = 0x00F11002833600B00C

        class Context:
            inputs = {"target": "Equipment Boxes", "item": 11127}

            def snapshot(self, **_options):
                return {
                    "nearby": [
                        {
                            "guid": hex(container_guid),
                            "name": "Equipment Boxes",
                            "type": "gameobject",
                            "entry": 164662,
                            "gameobject_type": 3,
                            "distance": 2.0,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                    "inventory": [],
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "loot":
                    return {
                        "result": "opened",
                        "items": [{"slot": 0, "item": 11127, "count": 1}],
                        "gold": 0,
                    }
                if name == "loot_item":
                    return {"result": "stored"}
                if name == "release_loot":
                    return {"result": "released"}
                raise AssertionError(name)

        result = await QuestSkills({}).loot(Context())
        assert result.status == "done"
        assert "looted item 11127 x1" in result.reason
        assert actions == [
            ("loot", container_guid),
            ("loot_item", 0),
            ("release_loot",),
        ]

    asyncio.run(scenario())


def test_loot_with_requested_item_also_takes_coin_from_the_window():
    async def scenario():
        actions = []
        container_guid = 0x00F11002833600B00C

        class Context:
            inputs = {"target": "Equipment Boxes", "item": 11127}

            def snapshot(self, **_options):
                return {
                    "nearby": [
                        {
                            "guid": hex(container_guid),
                            "name": "Equipment Boxes",
                            "type": "gameobject",
                            "entry": 164662,
                            "gameobject_type": 3,
                            "distance": 2.0,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                    "inventory": [],
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "loot":
                    return {
                        "result": "opened",
                        "items": [{"slot": 0, "item": 11127, "count": 1}],
                        "gold": 17,
                    }
                if name == "loot_item":
                    return {"result": "stored"}
                if name == "loot_money":
                    return {"result": "collected", "copper": 17}
                if name == "release_loot":
                    return {"result": "released"}
                raise AssertionError(name)

        result = await QuestSkills({}).loot(Context())
        assert result.status == "done"
        assert result.reason == "looted item 11127 x1 and 17 copper"
        assert actions == [
            ("loot", container_guid),
            ("loot_item", 0),
            ("loot_money",),
            ("release_loot",),
        ]

    asyncio.run(scenario())


def test_loot_takes_coin_when_requested_item_is_absent():
    async def scenario():
        actions = []
        container_guid = 0x00F11002833600B00C

        class Context:
            inputs = {"target": "Equipment Boxes", "item": 11127}

            def snapshot(self, **_options):
                return {
                    "nearby": [
                        {
                            "guid": hex(container_guid),
                            "name": "Equipment Boxes",
                            "type": "gameobject",
                            "entry": 164662,
                            "gameobject_type": 3,
                            "distance": 2.0,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                    "inventory": [],
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "loot":
                    return {
                        "result": "opened",
                        "items": [{"slot": 0, "item": 22222, "count": 1}],
                        "gold": 11,
                    }
                if name == "loot_money":
                    return {"result": "collected", "copper": 11}
                if name == "release_loot":
                    return {"result": "released"}
                raise AssertionError(name)

        result = await QuestSkills({}).loot(Context())

        assert result.status == "needs_replan"
        assert result.reason == "item 11127 is not in the loot window; took 11 copper"
        assert actions == [
            ("loot", container_guid),
            ("loot_money",),
            ("release_loot",),
        ]

    asyncio.run(scenario())


def test_loot_retries_the_next_container_when_one_is_in_use():
    async def scenario():
        actions = []
        first_guid = 0x20
        second_guid = 0x21
        third_guid = 0x22
        sightings = {
            "equipment boxes": {
                "position": {"x": 3.0, "y": 0.0, "z": 0.0},
                "map_id": 0,
            }
        }

        class Context:
            inputs = {"target": "Equipment Boxes", "item": 11127}

            def snapshot(self, **_options):
                container = {
                    "name": "Equipment Boxes",
                    "type": "gameobject",
                    "entry": 164662,
                    "gameobject_type": 3,
                    "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                }
                return {
                    "character": {"guid": "0x0"},
                    "nearby": [
                        {
                            **container,
                            "guid": hex(first_guid),
                            "distance": 1.0,
                        },
                        {
                            **container,
                            "guid": hex(second_guid),
                            "distance": 1.5,
                        },
                        {
                            **container,
                            "guid": hex(third_guid),
                            "distance": 2.0,
                        },
                    ],
                    "inventory": [],
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "loot" and args == (first_guid,):
                    return {"result": "failed", "reason": "out_of_range"}
                if name == "loot" and args == (second_guid,):
                    return {"result": "failed", "reason": "chest_in_use"}
                if name == "loot" and args == (third_guid,):
                    return {
                        "result": "opened",
                        "items": [{"slot": 0, "item": 11127, "count": 1}],
                        "gold": 0,
                    }
                if name == "loot_item":
                    return {"result": "stored"}
                if name == "release_loot":
                    return {"result": "released"}
                raise AssertionError((name, args))

        skill = QuestSkills(sightings)
        result = await skill.loot(Context())
        assert result.status == "done"
        assert "looted item 11127 x1" in result.reason
        assert actions == [
            ("loot", first_guid),
            ("loot", second_guid),
            ("loot", third_guid),
            ("loot_item", 0),
            ("release_loot",),
        ]
        assert (hex(first_guid), 11127) in skill.ignored_corpses
        assert (hex(second_guid), 11127) in skill.ignored_corpses
        assert "equipment boxes" not in sightings

    asyncio.run(scenario())


def test_offensive_spell_uses_only_ready_affordable_spellbook_entries():
    snapshot = {
        "character": {"mana": 130},
        "spellbook": [
            {"id": 2050, "name": "Lesser Heal", "power_cost": 30, "ready": True},
            {"id": 585, "name": "Smite", "power_cost": 20, "ready": True},
        ],
    }
    assert offensive_spell(snapshot) == 585
    snapshot["character"]["mana"] = 10
    assert offensive_spell(snapshot) is None
    snapshot["character"]["mana"] = 130
    snapshot["spellbook"][1]["ready"] = False
    assert offensive_spell(snapshot) is None


def test_offensive_and_healing_spells_use_class_resource_types():
    snapshot = {
        "character": {"mana": 80, "rage": 0.0, "energy": 40},
        "spellbook": [
            {
                "id": 78,
                "name": "Heroic Strike",
                "power_type": "rage",
                "power_cost": 15,
                "ready": True,
            },
            {
                "id": 2050,
                "name": "Lesser Heal",
                "power_type": "mana",
                "power_cost": 30,
                "ready": True,
            },
            {
                "id": 1752,
                "name": "Sinister Strike",
                "power_type": "energy",
                "power_cost": 40,
                "ready": True,
            },
        ],
    }
    assert offensive_spell(snapshot) == 1752
    assert healing_spell(snapshot) == 2050
    snapshot["character"]["energy"] = 20
    snapshot["character"]["rage"] = 15.0
    assert offensive_spell(snapshot) == 78


def test_return_npc_guard_blocks_incomplete_item_quest_npc():
    async def scenario():
        class Context:
            inputs = {"target": "Novice Elreth"}

            def snapshot(self, **_options):
                return {
                    "character": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "map_id": 0},
                    "quest_log": {376: {"complete": False, "counts": [0, 0, 0, 0]}},
                    "quests": {
                        376: {
                            "title": "The Damned",
                            "objective_text": (
                                "Novice Elreth requires 6 Scavenger Paws and 6 Duskbat Wings."
                            ),
                            "objectives": [
                                {
                                    "creature_id": 0,
                                    "kill_count": 0,
                                    "required_item_id": 3265,
                                    "required_item_count": 6,
                                },
                                {
                                    "creature_id": 0,
                                    "kill_count": 0,
                                    "required_item_id": 3264,
                                    "required_item_count": 6,
                                },
                            ],
                        }
                    },
                    "inventory": [],
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Novice Elreth",
                            "type": "creature",
                            "distance": 2.0,
                            "alive": True,
                            "position": {"x": 1.0, "y": 1.0, "z": 0.0},
                        }
                    ],
                    "dialog": None,
                }

            async def action(self, *args):
                raise AssertionError("a refused return-NPC action must not touch the game")

        result = await QuestSkills({}).goto(Context())
        assert result.status == "needs_replan"
        assert "return NPC for incomplete quest 376" in result.reason
        assert "Scavenger Paws x6" in result.reason

    asyncio.run(scenario())


def test_loot_skips_a_checked_corpse_for_the_same_item():
    async def scenario():
        actions = []

        class Context:
            inputs = {"target": "Young Scavenger", "item": 3265}

            def snapshot(self, **_options):
                return {
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Young Scavenger",
                            "type": "creature",
                            "distance": 1.0,
                            "alive": False,
                            "lootable": True,
                        },
                        {
                            "guid": "0x11",
                            "name": "Young Scavenger",
                            "type": "creature",
                            "distance": 2.0,
                            "alive": False,
                            "lootable": True,
                        },
                    ]
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "loot":
                    return {"result": "opened", "items": [{"slot": 0, "item": 3265}]}
                if name == "loot_item":
                    return {"result": "stored"}
                if name == "release_loot":
                    return {"result": "released"}
                raise AssertionError(name)

        skill = QuestSkills({})
        skill.ignored_corpses[("0x10", 3265)] = time.monotonic()
        result = await skill.loot(Context())
        assert result.status == "done"
        assert actions == [("loot", 17), ("loot_item", 0), ("release_loot",)]
        assert ("0x11", 3265) in skill.ignored_corpses

        actions.clear()
        second = await skill.loot(Context())
        assert second.status == "needs_replan"
        assert "no unchecked Young Scavenger corpse" in second.reason
        assert actions == []

    asyncio.run(scenario())


def test_lootable_visible_filters_ignored_corpse_for_item():
    snapshot = {
        "nearby": [
            {
                "guid": "0x10",
                "name": "Young Scavenger",
                "distance": 1.0,
                "alive": False,
                "lootable": True,
            },
            {
                "guid": "0x11",
                "name": "Young Scavenger",
                "distance": 2.0,
                "alive": False,
                "lootable": True,
            },
        ]
    }
    found = lootable_visible(
        snapshot,
        "Young Scavenger",
        ignored={("0x10", 3265)},
        item_id=3265,
    )
    assert found["guid"] == "0x11"


def test_loot_without_item_takes_all_items_and_coin():
    async def scenario():
        actions = []

        class Context:
            inputs = {"target": "Samuel Fipps"}

            def snapshot(self, **_options):
                return {
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Samuel Fipps",
                            "type": "creature",
                            "distance": 2.0,
                            "alive": False,
                            "lootable": True,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ]
                }

            async def action(self, name, *args):
                actions.append((name, *args))
                if name == "loot":
                    return {
                        "result": "opened",
                        "gold": 5,
                        "items": [
                            {"slot": 0, "item": 16333, "count": 1},
                            {"slot": 1, "item": 159, "count": 2},
                        ],
                    }
                if name == "loot_item":
                    return {"result": "stored"}
                if name == "loot_money":
                    return {"result": "collected"}
                if name == "release_loot":
                    return {"result": "closed"}
                raise AssertionError(name)

        skill = QuestSkills({})
        result = await skill.loot(Context())
        assert result.status == "done"
        assert "item 16333 x1" in result.reason
        assert "item 159 x2" in result.reason
        assert "5 copper" in result.reason
        assert actions == [
            ("loot", 16),
            ("loot_item", 0),
            ("loot_item", 1),
            ("loot_money",),
            ("release_loot",),
        ]
        actions.clear()
        second = await skill.loot(Context())
        assert second.status == "needs_replan"
        assert "no unchecked Samuel Fipps corpse" in second.reason
        assert actions == []

    asyncio.run(scenario())


def test_gameobject_quest_guides_named_creature_loot_grave_and_turn_in(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {
        "samuel fipps": {"position": {"x": 30.0, "y": 30.0, "z": 0.0}, "map_id": 0}
    }
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    quest = {
        "title": "Marla's Last Wish",
        "objective_text": (
            "Bring Samuel Fipps' Remains to Marla's Grave, then return to Novice Elreth."
        ),
        "details": (
            "Samuel Fipps roams at a ruined camp northeast of Deathknell. Defeat him and "
            "bury him at Marla's grave."
        ),
        "objective_texts": ["Samuel's Remains Buried", "", "", ""],
        "objectives": [
            {
                "creature_id": 0x8002B7AA,
                "kill_count": 1,
                "required_item_id": 0,
                "required_item_count": 0,
            },
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 0,
                "required_item_count": 0,
            },
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 0,
                "required_item_count": 0,
            },
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 0,
                "required_item_count": 0,
            },
        ],
    }
    base = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 3,
            "xp": 0,
            "next_level_xp": 1000,
            "money": 0,
        },
        "nearby": [],
        "quest_log": {6395: {"complete": False, "counts": [0, 0, 0, 0]}},
        "quests": {6395: quest},
        "creature_names": {},
        "item_names": {},
        "gameobject_names": {178090: "Marla's Grave"},
        "equipment": [],
        "inventory": [],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(base)
    active = planned["quests_and_directions"][0]
    assert active["targets"]["kill_targets"] == []
    assert active["targets"]["gameobject_targets"] == [
        {"index": 0, "gameobject_id": 178090, "count": 1, "name": "Marla's Grave"}
    ]
    assert active["targets"]["speak_with"] == ["Novice Elreth"]
    assert active["targets"]["speak_with_role"] == "turn_in"
    assert planned["next_objective"]["skill"] == "goto"
    assert planned["next_objective"]["inputs"] == {"target": "Samuel Fipps"}
    hint = QuestBaseline._quest_target_hint(base)
    assert "INCOMPLETE" in hint and "Marla's Grave x1" in hint
    assert "creature 2147661738" not in hint

    living = {
        "guid": "0x10",
        "name": "Samuel Fipps",
        "type": "creature",
        "distance": 3.0,
        "alive": True,
        "position": {"x": 3.0, "y": 0.0, "z": 0.0},
    }
    fighting = baseline._supplement({**base, "nearby": [living]})
    assert fighting["next_objective"]["skill"] == "fight"
    assert fighting["next_objective"]["inputs"] == {"target": "Samuel Fipps"}

    corpse = {**living, "alive": False, "lootable": True}
    looting = baseline._supplement({**base, "nearby": [corpse]})
    assert looting["next_objective"] == {
        "skill": "loot",
        "inputs": {"target": "Samuel Fipps"},
        "quest": 6395,
    }

    inventory = [
        {
            "guid": "0x100",
            "entry": 16333,
            "count": 1,
            "name": "Samuel's Remains",
            "category": "Quest item",
        }
    ]
    travelling = baseline._supplement({**base, "inventory": inventory})
    assert travelling["next_objective"]["skill"] == "goto"
    assert travelling["next_objective"]["inputs"] == {"target": "Marla's Grave"}

    grave = {
        "guid": "0x800000000002B7AA",
        "name": "Marla's Grave",
        "type": "gameobject",
        "entry": 178090,
        "distance": 3.0,
        "position": {"x": 3.0, "y": 0.0, "z": 0.0},
    }
    burying = baseline._supplement({**base, "nearby": [grave], "inventory": inventory})
    assert burying["next_objective"]["skill"] == "use"
    assert burying["next_objective"]["inputs"] == {
        "item": 16333,
        "target": "Marla's Grave",
    }
    assert "marla's grave" in baseline.sightings

    remembered = baseline._supplement({**base, "inventory": inventory})
    assert remembered["next_objective"]["skill"] == "goto"
    assert remembered["next_objective"]["inputs"] == {"target": "Marla's Grave"}

    baseline.sightings = {
        "novice elreth": {"position": {"x": 0.0, "y": 100.0, "z": 0.0}, "map_id": 0}
    }
    steering = baseline._supplement({**base, "inventory": inventory})
    assert steering["next_objective"]["skill"] == "goto"
    assert steering["next_objective"]["inputs"] == {
        "target": "Novice Elreth",
        "waypoint": True,
    }
    assert steering["next_objective"]["target"] == "Marla's Grave"

    npc = {
        "guid": "0x20",
        "name": "Novice Elreth",
        "type": "creature",
        "distance": 2.0,
        "alive": True,
        "position": {"x": 1.0, "y": 1.0, "z": 0.0},
    }
    done = {
        **base,
        "quest_log": {6395: {"complete": True, "counts": [1, 0, 0, 0]}},
        "nearby": [npc],
        "inventory": inventory,
    }
    ready = baseline._supplement(done)
    assert ready["next_objective"]["skill"] == "turn_in"
    assert ready["next_objective"]["inputs"] == {"quest": 6395, "target": "Novice Elreth"}
    assert "COMPLETE; turn in to Novice Elreth" in QuestBaseline._quest_target_hint(done)


def test_use_quest_item_targets_visible_gameobject():
    async def scenario():
        actions = []
        item_guid = 0x4000000000000100
        grave_guid = 0xF130000002B7AA

        class Context:
            inputs = {"item": 16333, "target": "Marla's Grave"}

            def snapshot(self, **_options):
                return {
                    "nearby": [
                        {
                            "guid": hex(grave_guid),
                            "entry": 178090,
                            "name": "Marla's Grave",
                            "type": "gameobject",
                            "distance": 2.0,
                            "position": {"x": 2.0, "y": 0.0, "z": 0.0},
                        }
                    ],
                    "inventory": [
                        {
                            "guid": hex(item_guid),
                            "entry": 16333,
                            "count": 1,
                            "name": "Samuel's Remains",
                            "category": "Quest item",
                        }
                    ],
                }

            async def action(self, name, *args, **kwargs):
                actions.append((name, args, kwargs))
                return {"result": "started"}

        result = await QuestSkills({}).use(Context())
        assert result.status == "done"
        assert actions == [
            (
                "use_item",
                (item_guid, grave_guid, 0),
                {"target_flags": (packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED)},
            )
        ]

    asyncio.run(scenario())


def test_return_npc_guard_blocks_incomplete_gameobject_quest():
    async def scenario():
        class Context:
            inputs = {"target": "Novice Elreth"}

            def __init__(self, inventory=()):
                self.inventory = list(inventory)

            def snapshot(self, **_options):
                return {
                    "character": {"position": {"x": 0.0, "y": 0.0, "z": 0.0}, "map_id": 0},
                    "quest_log": {6395: {"complete": False, "counts": [0, 0, 0, 0]}},
                    "quests": {
                        6395: {
                            "title": "Marla's Last Wish",
                            "objective_text": (
                                "Bring Samuel Fipps' Remains to Marla's Grave, then return to "
                                "Novice Elreth."
                            ),
                            "details": "Samuel Fipps roams northeast of Deathknell.",
                            "objectives": [
                                {
                                    "creature_id": 0x8002B7AA,
                                    "kill_count": 1,
                                    "required_item_id": 0,
                                    "required_item_count": 0,
                                }
                            ],
                        }
                    },
                    "inventory": self.inventory,
                    "nearby": [
                        {
                            "guid": "0x10",
                            "name": "Novice Elreth",
                            "type": "creature",
                            "distance": 2.0,
                            "alive": True,
                            "position": {"x": 1.0, "y": 1.0, "z": 0.0},
                        }
                    ],
                    "dialog": None,
                }

            async def action(self, *args):
                raise AssertionError("a refused return-NPC action must not touch the game")

        result = await QuestSkills({}).goto(Context())
        assert result.status == "needs_replan"
        assert "return NPC for incomplete quest 6395" in result.reason
        assert "Marla's Grave x1" in result.reason

        snapshot = Context().snapshot()
        assert return_npc_guard(snapshot, "Novice Elreth", allow_waypoint=True)
        assert return_npc_guard(snapshot, "Novice Elreth", explicit_waypoint=True) is None
        waypoint = Context()
        waypoint.inputs = {"target": "Novice Elreth", "waypoint": True}
        allowed_waypoint = await QuestSkills({}).goto(waypoint)
        assert "already within 4 yards of Novice Elreth" in allowed_waypoint.reason
        assert "return NPC for incomplete quest" not in allowed_waypoint.reason
        remains = {
            "guid": "0x100",
            "entry": 16333,
            "count": 1,
            "name": "Samuel's Remains",
            "category": "Quest item",
        }
        carrying = Context([remains])
        assert return_npc_guard(carrying.snapshot(), "Novice Elreth", allow_waypoint=True) is None
        allowed = await QuestSkills({}).goto(carrying)
        assert allowed.status == "needs_replan"
        assert "already within 4 yards of Novice Elreth" in allowed.reason
        assert "return NPC for incomplete quest" not in allowed.reason

    asyncio.run(scenario())


def test_rest_uses_carried_food_and_waits_for_health():
    async def scenario():
        state = {"used": False, "health": 30}
        calls = []

        class Context:
            inputs = {}

            def snapshot(self, **_options):
                if state["used"] and state["health"] < 85:
                    state["health"] = 85
                return {
                    "character": {
                        "alive": True,
                        "ghost": False,
                        "health": state["health"],
                        "max_health": 100,
                        "in_combat": False,
                        "auras": [],
                    },
                    "inventory": [
                        {
                            "guid": "0x99",
                            "entry": 159,
                            "count": 3,
                            "name": "Refreshing Spring Water",
                            "category": "Consumable",
                            "item_spells": [(430, 0, -1, 0, 0, 0)],
                        },
                        {
                            "guid": "0x100",
                            "entry": 4604,
                            "count": 4,
                            "name": "Forest Mushroom Cap",
                            "category": "Consumable",
                            "item_spells": [(433, 0, -1, 0, 0, 0)],
                        },
                    ],
                }

            async def action(self, name, *args, **_kwargs):
                assert name == "use_item"
                calls.append(args)
                state["used"] = True
                return {"result": "started"}

        result = await QuestSkills({}).rest(Context())
        assert result.status == "done"
        assert "recovered to 85/100 health" in result.reason
        assert calls == [(0x100,)]

    asyncio.run(scenario())


def test_rest_waits_for_natural_regeneration_without_a_consumable():
    async def scenario():
        actions = []
        readings = iter((40, 85))

        class Context:
            inputs = {}

            def snapshot(self, **_options):
                return {
                    "character": {
                        "alive": True,
                        "ghost": False,
                        "health": next(readings, 85),
                        "max_health": 100,
                        "in_combat": False,
                        "auras": [],
                    },
                    "inventory": [],
                }

            async def action(self, name, *args, **_kwargs):
                actions.append((name, args))
                raise AssertionError("natural regeneration should not use an item")

        result = await QuestSkills({}).rest(Context())
        assert result.status == "done"
        assert "recovered to 85/100 health" in result.reason
        assert actions == []

    asyncio.run(scenario())


def test_low_health_rest_objective_overrides_combat(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.sightings = {}
    baseline.memory_path = tmp_path / "sightings.json"
    baseline.rewards = {}
    baseline.player = SimpleNamespace(events=lambda _kinds: [])
    baseline.tracker = SimpleNamespace(record_rewards=lambda _rewards: None)
    baseline.described_skill = None
    baseline.required_rewards = None
    baseline.recent = []
    baseline.ignored_corpses = {}
    snapshot = {
        "character": {
            "guid": "0x1",
            "map_id": 0,
            "position": {"x": 0.0, "y": 0.0, "z": 0.0},
            "level": 4,
            "xp": 0,
            "next_level_xp": 1000,
            "money": 0,
            "health": 20,
            "max_health": 100,
            "in_combat": False,
        },
        "nearby": [],
        "quest_log": {},
        "quests": {},
        "equipment": [],
        "inventory": [
            {
                "guid": "0x100",
                "entry": 4604,
                "count": 4,
                "name": "Forest Mushroom Cap",
                "category": "Consumable",
                "item_spells": [(433, 0, -1, 0, 0, 0)],
            }
        ],
        "spellbook": [],
        "dialog": None,
    }

    planned = baseline._supplement(snapshot)
    assert planned["next_objective"] == {"skill": "rest", "inputs": {}}
    assert baseline._supplement({**snapshot, "inventory": []})["next_objective"] == {
        "skill": "rest",
        "inputs": {},
    }
    plan = PlannerDecision(
        "skill",
        SkillRef("fight", BUILTIN_SKILL_REVISION),
        {"target": "Night Web Spider"},
        "keep fighting",
    )
    overridden, reason = baseline._enforce_next_objective(snapshot, plan, planned["next_objective"])
    assert overridden.skill == SkillRef("rest", BUILTIN_SKILL_REVISION)
    assert overridden.inputs == {}
    assert reason == "health is low; resting before combat"


def test_audited_streaming_backend_feeds_runtime_llm_telemetry():
    async def scenario():
        records = []

        class Backend:
            settings = type("Settings", (), {"model": "qwen-test"})()

            async def complete_stream(self, _messages, on_delta, *, max_tokens=None):
                assert max_tokens == 50
                on_delta("ready")
                return ModelReply(
                    "ready",
                    model="qwen-test",
                    usage={"prompt_tokens": 20, "completion_tokens": 2},
                    finish_reason="stop",
                )

        telemetry = AgentTelemetry()
        backend = telemetry.wrap_backend(
            AuditedBackend(Backend(), lambda kind, **data: records.append({"kind": kind, **data})),
            kind="planner",
        )
        reply = await backend.complete([{"role": "user", "content": "plan"}], max_tokens=50)
        assert reply.content == "ready"
        assert len(records) == 1
        assert records[0]["kind"] == "model_call"
        assert records[0]["duration_seconds"] >= 0
        assert records[0]["model"] == "qwen-test"
        assert records[0]["usage"] == {"prompt_tokens": 20, "completion_tokens": 2}
        assert records[0]["finish_reason"] == "stop"
        assert telemetry.llm()["active"] is None
        assert telemetry.llm()["recent"][0]["model"] == "qwen-test"
        assert telemetry.llm()["recent"][0]["text"] == "ready"

    asyncio.run(scenario())

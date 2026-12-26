import asyncio
import json
import math
from types import SimpleNamespace

import pytest

from wowswarm.client.journal import Journal
from wowswarm.evaluation.profession_skills import PROFESSION_SKILLS, ProfessionSkills
from wowswarm.evaluation.quest_baseline import (
    BUILTIN_SKILL_REVISION,
    SKILL_SPECS,
    AuditedBackend,
    PlannerDecision,
    PlannerReaction,
    QuestBaseline,
    TrialTracker,
    _observations_changed,
    _observed_skill_inputs,
    _planner_response_schema,
    _quest_road_directions,
    _resolve_quest_label,
    decision,
)
from wowswarm.evaluation.quest_skills import QuestSkills, observed_reference
from wowswarm.evaluation.scenario_skills import SCENARIO_SKILLS, ScenarioSkills
from wowswarm.inference import ModelReply
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry, Skill, SkillLibrary, SkillRef, SkillResult
from wowswarm.runtime.context import StateInspection, quest_labels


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


@pytest.mark.parametrize("constrain_goto", [False, True])
def test_service_schema_lists_real_npcs_but_never_forces_a_substitute_destination(constrain_goto):
    schema = _planner_response_schema(
        observed_inputs={
            "repair": ("target", ["Dermot Johns"]),
            "goto": ("target", ["Dermot Johns"]),
            "travel": ("destination", ["The Hushed Bank"]),
            "open_flight_map": ("target", ["Dungar Longdrink"]),
        },
        specs={**SKILL_SPECS, "open_flight_map": SCENARIO_SKILLS["open_flight_map"]},
        constrained_targets=frozenset({"goto", "travel"} if constrain_goto else ()),
    )
    choices = {
        choice["properties"]["action"]["const"]: choice["properties"] for choice in schema["anyOf"]
    }
    assert choices["repair"]["target"]["enum"] == ["Dermot Johns"]
    assert choices["open_flight_map"]["target"]["enum"] == ["Dungar Longdrink"]
    assert "enum" not in choices["goto"]["target"]
    assert "enum" not in choices["travel"]["destination"]


def test_quest_action_schema_and_dispatch_use_the_same_observed_labels():
    labels = quest_labels(
        {
            "quests": {1: {"title": "A Humble Task"}, 8: {"title": "Sarkoth"}},
            "quest_log": {1: {}, 9: {}},
            "dialog": {"quests": [{"quest_id": 2, "title": "A Humble Task"}]},
        }
    )
    schema = _planner_response_schema(
        observed_inputs={"accept": ("quest", [2]), "read": ("quest", [1, 2, 8, 9])},
        turn_in_quests=[1, 9],
        quest_names=labels,
    )
    choices = {
        row["properties"]["action"]["const"]: row["properties"]["quest"]
        for row in schema["anyOf"]
        if "quest" in row["properties"]
    }
    assert choices["accept"]["enum"] == ["A Humble Task [#2]"]
    assert choices["turn_in"]["enum"] == ["A Humble Task [#1]", "Quest #9"]
    assert choices["read"]["enum"] == [
        "A Humble Task [#1]",
        "A Humble Task [#2]",
        "Sarkoth",
        "Quest #9",
    ]
    assert all(row["type"] == "string" for row in choices.values())
    assert _resolve_quest_label(" a HUMBLE task [#2] ", labels) == 2
    with pytest.raises(ValueError, match="exact quest label"):
        _resolve_quest_label("A Humble Task", labels)


def test_auction_search_uses_item_text_and_an_observed_counterpart():
    async def scenario():
        unit = {
            "guid": "0x0A",
            "name": "Auctioneer",
            "alive": True,
            "distance": 2,
            "type": "creature",
            "is_auctioneer": True,
        }
        listing = {"auction_id": 7, "owner": "0x0B", "name": "Worn Shortsword"}
        rows = [listing, {**listing, "auction_id": 8, "owner": "0x0C"}]
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "open_auction":
                return {"result": "opened"}
            return {"result": "found", "auctions": rows}

        ctx = SimpleNamespace(
            inputs={"target": "Auctioneer", "name": "Seller's Worn Shortsword"},
            snapshot=lambda **_: {"nearby": [unit]},
            action=action,
        )
        skills = ScenarioSkills({}, None, ("find_auction",), ("Seller", "0x0B"))
        assert skills.observed_inputs(ctx.snapshot()) == {
            "find_auction": ("target", ["Auctioneer"]),
        }
        assert (await skills.find_auction(ctx)).status == "done"
        assert calls == [("open_auction", (10,)), ("list_auctions", (10, "Worn Shortsword"))]
        assert skills.auctions == [listing]
        rows.clear()
        assert (await skills.find_auction(ctx)).status == "needs_replan"
        assert skills.auctions == []

    asyncio.run(scenario())


def test_auction_uses_listed_prices_and_attachment_uses_observed_letter():
    async def scenario():
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "bid_auction":
                price = args[-1]
                return {"result": "bought_out" if price == 100 else "bid_placed", "price": price}
            return {"result": "done"}

        ctx = SimpleNamespace(
            inputs={"auction": 7}, action=action, snapshot=lambda: {"character": {"guid": "0xC"}}
        )
        skills = ScenarioSkills(
            {}, None, ("opening_bid", "buyout", "collect_attachment"), ("Seller", "0xB")
        )
        assert skills.observed_inputs({}) == {
            "opening_bid": ("auction", []),
            "buyout": ("auction", []),
            "collect_attachment": ("mail", []),
        }
        skills.auctioneer = 10
        skills.auctions = [
            {"auction_id": 7, "owner": "0xB", "name": "Sword", "starting_bid": 50, "buyout": 100}
        ]
        assert skills.observed_inputs({})["opening_bid"] == ("auction", [7])
        assert await skills.opening_bid(ctx) == SkillResult("done", "Bid 50 copper on Sword")
        assert skills.observed_inputs({})["opening_bid"] == ("auction", [])
        assert (await skills.opening_bid(ctx)).status == "needs_replan"
        assert skills.observed_inputs({})["buyout"] == ("auction", [7])
        assert await skills.buyout(ctx) == SkillResult("done", "Bought out Sword for 100 copper")
        assert skills.observed_inputs({})["buyout"] == ("auction", [])
        skills.inbox = [{"id": 12, "item": 25}, {"id": 13, "item": 0}]
        assert skills.observed_inputs({})["collect_attachment"] == ("mail", [12])
        ctx.inputs = {"mail": 12}
        assert (await skills.collect_attachment(ctx)).status == "done"
        assert skills.observed_inputs({})["collect_attachment"] == ("mail", [])
        assert calls == [
            ("bid_auction", (10, 7, 50)),
            ("bid_auction", (10, 7, 100)),
            ("take_mail_item", (12,)),
        ]

    asyncio.run(scenario())


def test_search_finds_a_visible_flight_master_by_service():
    async def scenario():
        character = {"map_id": 0, "position": {"x": 0, "y": 0, "z": 0}}
        units = [{"guid": "0xA", "name": "City Guard", "alive": True, "distance": 3}]
        steps = []

        async def action(name, *position, **kwargs):
            steps.append(name)
            if name == "project_walkable":
                assert kwargs == {"search": (4.0, 4.0, 10.0)}
                return position
            assert kwargs == {"max_yards": 150.0}
            units.append(
                {
                    "guid": "0xB",
                    "name": "Dungar Longdrink",
                    "alive": True,
                    "is_flightmaster": True,
                    "distance": 3.5,
                }
            )
            return {"result": "arrived"}

        ctx = SimpleNamespace(
            inputs={"target": "flight master"},
            snapshot=lambda **_: {"character": character, "nearby": units},
            action=action,
        )
        assert await QuestSkills({}).search(ctx) == SkillResult(
            "done", "within 4 yards of Dungar Longdrink"
        )
        assert steps == ["project_walkable", "move_to"]

    asyncio.run(scenario())


def test_road_planner_observes_innkeepers_separately_from_nearby_creatures():
    skills = ScenarioSkills({}, SimpleNamespace(), ("follow_road",), None)
    snapshot = {
        "nearby": [
            {"name": "Farmer", "distance": 5},
            {"name": "Innkeeper Farley", "distance": 94.1, "is_innkeeper": True},
        ],
    }
    assert skills.benchmark_observations(snapshot)["visible_innkeepers"] == [
        {"name": "Innkeeper Farley", "distance": 94.1}
    ]


def test_ordinary_quest_planner_can_follow_road_directions_with_one_bounded_leg():
    snapshot = {
        "character": {"map_id": 0},
        "nearby": [],
        "quest_log": {},
        "roads": {"distance": 2, "nearest": {"bearing_to_start": 0, "bearing_to_end": 2.3}},
    }

    def actions():
        schema = _planner_response_schema(observed_inputs=_observed_skill_inputs(snapshot, {}))
        return {
            choice["properties"]["action"]["const"]: choice["properties"]
            for choice in schema["anyOf"]
        }

    # A sign can give a general heading even when the local road bends.
    assert "S" in actions()["follow_road"]["heading"]["enum"]
    assert actions()["follow_road"]["yards"]["maximum"] == 150
    snapshot["roads"]["distance"] = 30
    assert "follow_road" not in actions()

    async def follow(name, heading, **options):
        assert name == "follow_road" and heading > 3
        assert options == {"max_yards": 100, "stop_at_junction": False}
        return {"result": "arrived", "road_distance": 100}

    result = asyncio.run(
        QuestSkills({}).follow_road(
            SimpleNamespace(
                inputs={"heading": "S", "yards": 100, "stop_at_junction": False},
                action=follow,
            )
        )
    )
    assert result == SkillResult("done", "followed the road for 100 yards")


def test_quest_road_directions_keep_verbatim_active_quest_clues():
    sentence = "Take the road west from here and turn right at the bridge."
    snapshot = {
        "quest_log": {1: {}},
        "quests": {
            1: {"details": f"I need a favor.$B$B{sentence} There is a bear by the inn."},
            2: {"objective_text": "Follow the trail south."},
        },
    }
    assert _quest_road_directions(snapshot) == [{"quest": 1, "text": sentence}]


def test_party_planner_can_approach_visible_players_and_join_a_pending_invitation():
    skills = ScenarioSkills({}, None, ("say", "join_party"), None)
    snapshot = {
        "character": {"map_id": 0},
        "nearby": [{"type": "player", "name": "Ally", "guid": "0x01"}],
        "quest_log": {},
        "party": {"invitation": None},
    }
    inputs = _observed_skill_inputs(snapshot, {})
    assert inputs["goto"] == ("target", ["Ally"])
    assert inputs["talk"] == ("target", [])
    assert "join_party" in skills.unavailable_actions(snapshot)
    snapshot["party"]["invitation"] = {"inviter": "0x01"}
    assert "join_party" not in skills.unavailable_actions(snapshot)


@pytest.mark.parametrize("already_ghost", [False, True])
def test_local_corpse_recovery_returns_to_the_body_before_reclaiming(already_ghost):
    async def scenario():
        skills = ScenarioSkills({}, None, ("recover_corpse",), None)
        character = {"alive": False, "ghost": already_ghost, "map_id": 0}
        corpse = {"result": "found", "map": 0, "x": 80, "y": 9, "z": 7, "distance_yards": 80}
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "release_spirit":
                character["ghost"] = True
                return {"result": "sent"}
            if name == "move_to":
                corpse["distance_yards"] = 2.0
                return {"result": "partial"}
            assert name == "reclaim_corpse"
            assert corpse["distance_yards"] == 2.0
            return {"result": "resurrected"}

        ctx = SimpleNamespace(
            action=action, snapshot=lambda: {"character": character, "corpse": corpse}
        )
        assert await skills.recover_corpse(ctx) == SkillResult("done", "resurrected")
        assert calls == [
            *([] if already_ghost else [("release_spirit", ())]),
            ("move_to", (80, 9, 7)),
            ("reclaim_corpse", ()),
        ]

    asyncio.run(scenario())


def test_flight_choices_follow_current_map_and_keep_landing_evidence():
    player = SimpleNamespace(events=lambda _: [{"from_node": 2, "to_node": 4, "cost": 110}])
    skills = ScenarioSkills({}, player, ("open_flight_map", "fly"), None)
    snapshot = {
        "nearby": [
            {"guid": "0x07", "name": "Dungar Longdrink", "distance": 4, "is_flightmaster": True},
            {"name": "Stormwind City Guard", "distance": 3},
        ],
        "flight": {"guid": 7, "flightmaster": "0x07", "destinations": [{"node": 4}]},
        "travel": {"taxi": {"nodes": [{"node": 2, "name": "Stormwind, Elwynn"}]}},
    }
    assert skills.observed_inputs(snapshot) == {
        "open_flight_map": ("target", []),
        "fly": ("node", [4]),
    }
    snapshot["nearby"][0]["distance"] = 12
    assert skills.observed_inputs(snapshot) == {
        "open_flight_map": ("target", ["Dungar Longdrink"]),
        "fly": ("node", []),
    }
    facts = skills.benchmark_observations(snapshot)
    assert facts["flight_map"] is None
    assert facts["known_flight_nodes"] == [{"node": 2, "name": "Stormwind, Elwynn"}]
    assert facts["confirmed_flights"] == [{"from_node": 2, "to_node": 4, "cost": 110}]


def test_boarding_choices_prioritize_scheduled_local_stops():
    def offer(guid, name, x, map_id=0):
        return {
            "transport": guid,
            "entry": int(guid, 16),
            "name": name,
            "map_id": 1,
            "next_local_stop": {
                "position": {"x": x, "y": 0, "z": 0},
                "map_id": map_id,
                "wait_ms": 5000,
                "docked": False,
            },
        }

    receipt = {"kind": "transport_left", "name": "Local Boat", "map_id": 0}
    activity = [receipt]
    player = SimpleNamespace(events=lambda _: activity)
    skills = ScenarioSkills({}, player, ("board", "wait_for_transport"), None)
    snapshot = {
        "character": {"position": {"x": 0, "y": 0, "z": 0}, "map_id": 0},
        "transport": None,
        "transports": [
            offer("0x1", "Far Boat", 550),
            offer("0x2", "Other Map Boat", 1, map_id=1),
            offer("0x3", "Local Boat", 40),
            offer("0x4", "Approachable Boat", 125),
        ],
    }
    assert skills.observed_inputs(snapshot)["board"] == (
        "target",
        ["Local Boat", "0x3", "Approachable Boat", "0x4"],
    )
    facts = skills.benchmark_observations(snapshot)
    assert facts["transport_activity"] == [receipt]
    activity.extend({"kind": "transport_stopped", "name": "Another Boat"} for _ in range(6))
    later_facts = skills.benchmark_observations(snapshot)
    assert receipt not in later_facts["transport_activity"]
    assert later_facts["last_disembarkation"] == {"name": "Local Boat", "map_id": 0}
    observed = facts["observed_transports"]
    assert observed[0]["dock_distance_yards"] == 40
    assert observed[0]["local_stop"]["wait_ms"] == 5000

    async def action(name, *args, **kwargs):
        assert name == "wait_for_transport_stop"
        assert args == ("Local Boat",)
        assert kwargs == {"map_id": 0, "max_distance": 500.0, "timeout": 30.0}
        return {"result": "stopped"}

    ctx = SimpleNamespace(inputs={"target": "Local Boat"}, action=action, snapshot=lambda: snapshot)
    assert asyncio.run(skills.wait_for_transport(ctx)) == SkillResult(
        "done", "Local Boat is docked. Use board to approach and board it."
    )
    snapshot["travel"] = {
        "places": [
            {
                "name": "Deeprun Tram",
                "map_id": 0,
                "position": {"x": 120, "y": 0},
                "evidence": [{"source": "npc_gossip_poi"}],
            }
        ]
    }
    ctx.inputs = {"target": "Deeprun Tram"}
    assert asyncio.run(skills.wait_for_transport(ctx)) == SkillResult(
        "needs_replan",
        "Deeprun Tram is a map pin. Nearby scheduled vehicles: Local Boat, Approachable Boat.",
    )


@pytest.mark.parametrize(
    ("transport_type", "projection", "ground"),
    [("ship", (125, 0, 6), (120, 3, 6)), ("elevator", (117, 0, 0), (118, 3, 0))],
)
def test_board_approaches_the_observed_dock_on_walkable_ground(transport_type, projection, ground):
    async def scenario():
        skills = ScenarioSkills({}, None, ("board",), None)
        ship = {
            "transport": "0x3",
            "name": "Local Boat",
            "transport_type": transport_type,
            "next_local_stop": {"position": {"x": 125, "y": 0, "z": 0}},
        }
        calls = []

        async def action(name, *args, **kwargs):
            calls.append((name, args, kwargs))
            if name == "transports":
                return [ship]
            if name == "project_walkable":
                return ground
            return {"result": "arrived" if name == "move_to" else "boarded"}

        ctx = SimpleNamespace(
            inputs={"target": "Local Boat"},
            snapshot=lambda: {"character": {"position": {"x": 0, "y": 0, "z": 0}}},
            action=action,
        )
        assert (await skills.board(ctx)).status == "done"
        assert calls == [
            ("transports", (), {}),
            ("project_walkable", projection, {"search": (20.0, 20.0, 15.0)}),
            ("move_to", ground, {"max_yards": 350.0}),
            ("board_transport", (3,), {}),
        ]

    asyncio.run(scenario())


def test_passenger_waits_for_next_stop_before_disembarking():
    async def scenario():
        ride = {
            "name": "Local Boat",
            "transport": "0x3",
            "node_index": 7,
            "boarded_at_node": 7,
            "last_stop_node": 7,
            "stopped": True,
            "transport_type": "ship",
            "position": {"x": 0.0, "y": 0.0, "z": 6.0},
        }
        calls = []

        async def action(name, *args, **kwargs):
            calls.append((name, args, kwargs))
            if name == "wait_for_transport_stop":
                ride.update(node_index=8, last_stop_node=8)
                return {"result": "stopped", "name": "Local Boat"}
            if name == "project_walkable":
                return (27.0, 0.0, 6.2)
            return {"result": "arrived" if name == "move_to" else "left"}

        ctx = SimpleNamespace(
            inputs={"target": "Local Boat"}, snapshot=lambda: {"transport": ride}, action=action
        )
        skills = ScenarioSkills({}, None, ("board", "wait_for_transport", "disembark"), None)
        assert skills.observed_inputs(ctx.snapshot())["board"] == ("target", [])
        assert "disembark" in skills.unavailable_actions({})
        assert "travel" not in skills.unavailable_actions({})
        assert "disembark" in skills.unavailable_actions(ctx.snapshot())
        assert "travel" in skills.unavailable_actions(ctx.snapshot())
        assert (await skills.disembark(ctx)).status == "needs_replan"
        await skills.wait_for_transport(ctx)
        assert "disembark" not in skills.unavailable_actions(ctx.snapshot())
        assert (await skills.disembark(ctx)).status == "done"
        assert calls == [
            ("wait_for_transport_stop", ("0x3",), {"after_node": 7, "timeout": 30.0}),
            ("project_walkable", (0.0, 0.0, 6.0), {"search": (30.0, 30.0, 3.0)}),
            ("leave_transport", (), {}),
            ("move_to", (27.0, 0.0, 6.2), {"pathfind": False}),
        ]

    asyncio.run(scenario())


def test_engage_returns_control_after_the_server_starts_melee():
    async def scenario():
        unit = {"name": "Trapper", "guid": "0x0F", "type": "creature", "alive": True, "distance": 2}
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            return {"result": "started"}

        ctx = SimpleNamespace(
            inputs={"target": "Trapper"}, snapshot=lambda **_: {"nearby": [unit]}, action=action
        )
        skills = ScenarioSkills({}, None, ("engage",), None)
        result = await skills.engage(ctx)
        assert result == SkillResult("done", "Started melee combat with Trapper")
        assert calls == [("face", (15,)), ("attack", (15,))]

    asyncio.run(scenario())


def test_mail_receipts_remain_visible_when_the_inbox_closes():
    receipts = {
        "mail_sent": [{"recipient": "Peer", "subject": "Hello", "body": "Meet me at the gate"}],
        "mail_read": [{"mail_id": 7, "subject": "Hello", "body": "On my way"}],
        "mail_changed": [{"mail_id": 7, "operation": "delete_mail"}],
    }
    player = SimpleNamespace(events=lambda kinds: receipts[kinds[0]])
    skills = ScenarioSkills({}, player, ("open_mail", "send_letter", "read_letter"), None)
    snapshot = {"nearby": [{"name": "Mailbox", "gameobject_type": 19, "distance": 64.5}]}
    facts = skills.benchmark_observations(snapshot)
    assert facts["visible_mailboxes"] == [{"name": "Mailbox", "distance": 64.5}]
    assert facts["mail_inbox"] is None
    assert skills.observed_inputs(snapshot)["open_mail"] == ("target", ["Mailbox"])
    assert facts["confirmed_mail"] == {
        "sent": receipts["mail_sent"],
        "read": [{"mail": 7, "subject": "Hello", "body": "On my way"}],
        "deleted": [7],
    }


def test_choose_dialog_option_resolves_text_and_preserves_numeric_option_zero():
    async def scenario():
        skills = ScenarioSkills({}, None, ("choose_dialog_option",), None)
        label = "Where is the Deeprun Tram?"
        snapshot = {
            "character": {"map_id": 0},
            "nearby": [
                {
                    "guid": "0x000000000000000F",
                    "name": "Guard",
                    "type": "creature",
                    "distance": 3,
                    "alive": True,
                },
            ],
            "quest_log": {},
            "dialog": {
                "kind": "gossip",
                "guid": 15,
                "options": [
                    {"id": 0, "message": label},
                    {"id": 1, "message": "Train me"},
                    {"id": 2, "message": "train me"},
                ],
            },
        }
        actions = []

        async def action(name, *args):
            actions.append((name, args))
            return {"result": "opened", "directions": [{"name": "The Deeprun Tram"}]}

        def schema():
            observed = _observed_skill_inputs(snapshot, {})
            return {
                row["properties"]["action"]["const"]: row["properties"]
                for row in _planner_response_schema(
                    observed_inputs=observed,
                    specs={"choose_dialog_option": SCENARIO_SKILLS["choose_dialog_option"]},
                )["anyOf"]
            }

        assert schema()["choose_dialog_option"]["option"]["enum"] == [0, 1, 2, label]
        ctx = SimpleNamespace(snapshot=lambda: snapshot, action=action)
        for option in (f" {label.lower()} ", 0):
            ctx.inputs = {"option": option}
            assert (await skills.choose_dialog_option(ctx)).reason == (
                "Learned directions from the NPC: The Deeprun Tram"
            )
        ctx.inputs = {"option": "Train me"}
        assert (await skills.choose_dialog_option(ctx)).status == "needs_replan"
        snapshot["nearby"][0]["distance"] = 20
        ctx.inputs = {"option": label}
        assert (await skills.choose_dialog_option(ctx)).status == "needs_replan"
        assert "choose_dialog_option" not in schema()
        assert actions == [("choose_dialog_option", (15, 0))] * 2

    asyncio.run(scenario())


def test_planner_omits_already_known_gossip_directions():
    snapshot = {
        "character": {"map_id": 0},
        "nearby": [
            {
                "guid": "0x000000000000000F",
                "name": "Guard",
                "alive": True,
                "type": "creature",
                "distance": 3,
            }
        ],
        "quest_log": {},
        "dialog": {
            "kind": "gossip",
            "guid": 15,
            "options": [{"id": 0, "message": "Inn"}, {"id": 1, "message": "Bank"}],
        },
        "travel": {
            "places": [
                {
                    "name": "The Inn",
                    "map_id": 0,
                    "position": {"x": 10, "y": 20},
                    "evidence": [
                        {
                            "source": "npc_gossip_poi",
                            "details": {
                                "npc_guid": "0x000000000000000F",
                                "option_id": 0,
                                "option_text": "Inn",
                            },
                        }
                    ],
                }
            ]
        },
    }
    choices = _observed_skill_inputs(snapshot, {})
    assert choices["choose_dialog_option"] == ("option", [1, "Bank"])
    assert choices["talk"] == ("target", [])
    assert _observed_skill_inputs(
        snapshot,
        {},
        dialog_choices_enabled=False,
    )["talk"] == ("target", ["Guard"])
    snapshot["dialog"]["options"].clear()
    assert _observed_skill_inputs(snapshot, {})["talk"] == ("target", [])
    snapshot["dialog"]["quests"] = [{"quest_id": 1, "quest_icon": 5}]
    assert _observed_skill_inputs(snapshot, {})["talk"] == ("target", [])
    assert _observed_skill_inputs(snapshot, {})["accept"] == ("quest", [1])


def test_skill_results_bind_by_active_step_without_planner_input():
    async def scenario():
        baseline = QuestBaseline.__new__(QuestBaseline)
        baseline.results = {}
        baseline._active_step_id = "current-step"

        async def run(_context):
            return SkillResult("done", "finished")

        skill = baseline._bind("scout", run)({"heading": "N", "yards": 30})
        ctx = SimpleNamespace(inputs={"heading": "N", "yards": 30}, cause=None)
        result = await skill.run(ctx)
        assert result == SkillResult("done", "finished")
        assert baseline.results == {"current-step": result}

    asyncio.run(scenario())


def test_target_becoming_lootable_clears_stall_but_incoming_damage_does_not():
    actor = {"guid": "agent", "health": 100, "in_combat": True}
    enemy = {"guid": "enemy", "alive": True, "lootable": False}
    before = {"character": actor, "nearby": [enemy]}
    damaged = {"character": {**actor, "health": 80}, "nearby": [enemy]}
    defeated = {**damaged, "nearby": [{**enemy, "alive": False, "lootable": True}]}
    assert not _observations_changed(before, damaged, "loot")
    assert _observations_changed(damaged, defeated, "fight")


def test_aura_application_and_removal_clear_stall_but_timer_ticks_do_not():
    aura = {"spell": 168, "slot": 0, "applications": 1, "remaining_ms": 1800}
    before = {"character": {"auras": []}, "nearby": []}
    applied = {**before, "character": {"auras": [aura]}}
    ticking = {**before, "character": {"auras": [{**aura, "remaining_ms": 1700}]}}
    assert _observations_changed(before, applied, "cast")
    assert not _observations_changed(applied, ticking, "wait")
    assert _observations_changed(ticking, before, "cancel_aura")


def test_planner_limits_contextual_actions_to_current_game_state():
    snapshot = {
        "character": {
            "map_id": 0,
            "auras": [
                {"spell": 168, "cancelable": True},
                {"spell": 99, "cancelable": False},
            ],
        },
        "nearby": [
            {"guid": "0xC", "name": "Smith", "type": "creature", "alive": True, "can_repair": True},
            {"guid": "0xD", "name": "Witness", "type": "creature", "alive": True},
        ],
        "quest_log": {42: {}},
        "quests": {43: {}},
        "inventory": [
            {"guid": "0x1", "entry": 117, "name": "Food"},
            {"guid": "0x2", "entry": 25, "name": "Spare Sword", "inventory_type": 13},
            {"guid": "0x3", "entry": 26, "name": "Equipped Sword", "inventory_type": 13},
        ],
        "equipment": [{"guid": "0x3"}],
    }
    observed = _observed_skill_inputs(snapshot, {})
    assert observed["repair"] == ("target", ["Smith"])
    assert observed["equip"] == ("item", [25, "Spare Sword"])
    assert observed["read"] == ("quest", [42, 43])
    assert observed["cancel_aura"] == ("spell", [168])
    snapshot["character"]["auras"].clear()
    assert _observed_skill_inputs(snapshot, {})["cancel_aura"] == ("spell", [])


def test_planner_schema_requires_selected_skill_inputs_without_filling_values():
    options = {
        option["properties"]["action"]["const"]: option
        for option in _planner_response_schema()["anyOf"]
    }
    assert options["accept"]["required"] == ["reason", "action", "quest"]
    assert "target" not in options["accept"]["properties"]
    assert options["turn_in"]["required"] == ["reason", "action", "target", "quest"]
    assert options["turn_in"]["properties"]["target"]["type"] == "string"
    assert options["turn_in"]["additionalProperties"] is False
    assert options["finish"]["required"] == ["reason", "action"]
    remaining = _planner_response_schema(frozenset({"turn_in"}))
    assert {row["properties"]["action"]["const"] for row in remaining["anyOf"]} == (
        options.keys() - {"turn_in"}
    )


def test_planner_schema_uses_observed_dialog_targets_and_travel_endpoints():
    snapshot = {
        "character": {"map_id": 7},
        "nearby": [
            {
                "guid": "0xA",
                "type": "creature",
                "name": "Guide",
                "alive": True,
                "distance": 3,
                "quest_marker": "yellow_question_mark",
            },
            {"guid": "0xB", "type": "creature", "name": "Corpse", "alive": False, "lootable": True},
            {"guid": "0xC", "type": "gameobject", "name": "Marker"},
            {
                "guid": "0xD",
                "type": "creature",
                "name": "Empty Corpse",
                "alive": False,
                "lootable": False,
            },
        ],
        "dialog": {"guid": 10, "quests": [{"quest_id": 40}, {"quest_id": 41}]},
        "quest_log": {40: {}},
        "inventory": [{"entry": 90}, {"entry": 90}, {"entry": 91}],
        "spellbook": [
            {"id": 81, "name": "Dodge", "passive": True},
            {"id": 133, "name": "Fireball", "rank": "Rank 1"},
            {"id": 143, "name": "Fireball", "rank": "Rank 2"},
        ],
        "travel": {
            "places": [{"name": "Crossroads", "position": [1, 2, 3]}],
            "connections": [{"destination": {"name": "Unknown"}}],
        },
    }
    sightings = {"merchant": {"map_id": 7, "type": "creature"}, "sailor": {"map_id": 8}}
    observed = _observed_skill_inputs(snapshot, sightings)
    options = {
        option["properties"]["action"]["const"]: option["properties"]
        for option in _planner_response_schema(observed_inputs=observed)["anyOf"]
    }
    assert options["accept"]["quest"]["enum"] == [41]
    assert observed["talk"] == ("target", ["Guide"])
    assert options["talk"]["target"]["enum"] == ["Guide"]
    assert observed["goto"] == ("target", ["Guide", "Marker", "merchant"])
    assert observed["travel"] == ("destination", ["Crossroads"])
    assert observed["turn_in"] == ("target", ["Guide"])
    assert "enum" not in options["turn_in"]["target"]
    assert observed["loot"] == ("target", ["Corpse"])
    assert options["loot"]["target"]["enum"] == ["Corpse"]
    assert "enum" not in options["goto"]["target"]
    assert options["use"]["item"]["enum"] == [90, 91]
    assert options["cast"]["spell"]["enum"] == [
        133,
        "Fireball",
        "Fireball (Rank 1)",
        143,
        "Fireball (Rank 2)",
    ]

    snapshot["nearby"][0]["distance"] = 12
    observed = _observed_skill_inputs(snapshot, sightings)
    assert "accept" not in {
        option["properties"]["action"]["const"]
        for option in _planner_response_schema(observed_inputs=observed)["anyOf"]
    }
    snapshot["nearby"][0]["npc_flags"] = 0
    observed = _observed_skill_inputs(snapshot, sightings)
    assert "Guide" in observed["goto"][1]
    assert "Guide" not in observed["talk"][1]
    assert "Guide" not in observed["turn_in"][1]


def test_reward_preview_and_remembered_giver_do_not_enable_turn_in():
    snapshot = {
        "character": {"map_id": 0},
        "quest_log": {42: {}},
        "nearby": [
            {
                "guid": "0xAA",
                "type": "creature",
                "name": "Sender",
                "alive": True,
                "quest_marker": "none",
                "distance": 2,
            },
        ],
        "dialog": {"kind": "offer_reward", "guid": 170, "quest_id": 42},
    }
    sightings = {"previous giver": {"map_id": 0, "type": "creature"}}

    def choices():
        inputs = _observed_skill_inputs(snapshot, sightings)
        schema = _planner_response_schema(observed_inputs=inputs, turn_in_quests=[42])
        return {row["properties"]["action"]["const"]: row["properties"] for row in schema["anyOf"]}

    assert "turn_in" not in choices()
    snapshot["nearby"].append(
        {
            "guid": "0xBB",
            "type": "creature",
            "name": "Recipient",
            "alive": True,
            "quest_marker": "yellow_question_mark",
            "distance": 50,
        }
    )
    assert _observed_skill_inputs(snapshot, sightings)["turn_in"] == ("target", ["Recipient"])
    assert "enum" not in choices()["turn_in"]["target"]
    assert choices()["turn_in"]["quest"]["enum"] == [42]


def test_reactive_turn_in_resolves_the_quest_label_and_checks_fresh_reward_evidence(tmp_path):
    baseline = QuestBaseline.__new__(QuestBaseline)
    ref = SkillRef("turn_in", BUILTIN_SKILL_REVISION)
    baseline.skill_specs = SKILL_SPECS
    baseline.library = SkillLibrary(
        tmp_path / "skills.sqlite",
        {
            "turn_in": lambda _: Skill("turn_in", lambda _: None),
        },
    )
    baseline.library.save(ref, "turn_in", input_schema=SKILL_SPECS["turn_in"]["input_schema"])
    recipient = {"type": "creature", "name": "Recipient", "alive": True, "quest_marker": "none"}
    snapshot = {"quest_log": {42: {}}, "nearby": [recipient]}
    baseline.player = SimpleNamespace(snapshot=lambda **_: snapshot)
    request = PlannerReaction(
        ("dialog",),
        {},
        ref,
        {"target": "Recipient", "quest": "A Delivery", "choice": None},
    )
    reaction = baseline._reaction(request, {42: "A Delivery"})
    assert reaction.inputs == {"target": "Recipient", "quest": 42}
    assert baseline._planner_skill_inputs(
        baseline.library.card(ref),
        {"target": "Recipient", "quest": "42", "choice": "0"},
        {42: "A Delivery"},
    ) == {"target": "Recipient", "quest": 42, "choice": 0}
    event = SimpleNamespace(data={})
    assert not reaction.condition(event, snapshot)
    recipient["quest_marker"] = "yellow_question_mark"
    assert reaction.condition(event, snapshot)
    snapshot["quest_log"].clear()
    assert not reaction.condition(event, snapshot)


def test_generic_observed_names_accept_unique_typos_and_numeric_text():
    cloak = {"entry": 10, "name": "Linen Cloak"}
    rows = [cloak, {"entry": 11, "name": "Woolen Gloves"}]
    assert observed_reference(rows, " 10 ", key="entry") is cloak
    assert observed_reference(rows, "Linen Clok", key="entry") is cloak
    rows.append({"entry": 12, "name": "Linen Cloaks"})
    assert observed_reference(rows, "Linen Clok", key="entry") is None
    assert observed_reference(rows, "Linen Cloak", key="entry") is cloak


def test_catalog_describes_validates_and_runs_the_selected_revision(tmp_path):
    async def scenario():
        journal = Journal()
        quest_reads = []
        revision = BUILTIN_SKILL_REVISION

        async def sync():
            pass

        async def quest_info(quest):
            quest_reads.append(quest)
            return {"result": "read"}

        player = PlayerAPI(
            SimpleNamespace(
                journal=journal,
                closed=asyncio.Event(),
                conn=object(),
                me=object(),
                sync=sync,
                quest_info=quest_info,
            )
        )
        player.snapshot = lambda **_options: {
            "character": {
                "guid": "agent",
                "alive": True,
                "map_id": 0,
                "position": None,
                "health": 100 - len(quest_reads),
            },
            "journal_id": journal.id,
            "state_version": journal.state_version,
            "event_sequence": journal.sequence,
            "quest_log": {},
            "quests": {790: {"title": "Sarkoth"}},
            "dialog": None,
            "nearby": [],
            "spellbook": [],
            "inventory": [
                *({"name": f"Common Item {index}", "entry": index} for index in range(1, 20)),
                {"name": "Hidden Relic", "entry": 500, "count": 2},
            ],
        }

        read = {"name": "read", "revision": revision}
        replies = iter(
            (
                {"action": "inspect_state", "section": "inventory", "match": "no such item"},
                {"action": "inspect_state", "section": "inventory", "match": "NO SUCH ITEM"},
                {"action": "inspect_state", "section": "character"},
                {"action": "describe_skill", "skill": read},
                {"action": "describe_skill", "skill": "read"},
                {"skill": {**read, "revision": "missing"}, "inputs": {"quest": 790}},
                {"skill": read, "inputs": {"quest": 0}},
                {"skill": "equip", "inputs": {"item": 25, "slot": 19}},
                {"action": "turn_in", "quest": 790},
                *[{"skill": read, "inputs": {"quest": "Sarkoth"}}] * 4,
                {"action": "describe_skill", "skill": read},
                {"action": "finish"},
            )
        )
        contexts = []
        can_inspect = []

        class Backend:
            async def complete(self, messages, **_options):
                contexts.append(json.loads(messages[1]["content"]))
                can_inspect.append(
                    any(
                        option["properties"]["action"]["const"] == "inspect_state"
                        for option in baseline.response_schema["anyOf"]
                    )
                )
                return ModelReply(json.dumps(next(replies)), model="test")

        def count_tokens(messages):
            return sum(len(message["content"]) for message in messages) // 4

        baseline = QuestBaseline(
            player, Backend(), count_tokens, tmp_path, "Read a quest", goal_hint="Ask a guide"
        )
        await baseline.run(max_decisions=16)

        assert quest_reads == [790, 790, 790]
        assert all(context["goal"] == "Read a quest" for context in contexts)
        assert contexts[0]["task_observations"]["goal_hint"] == "Ask a guide"
        first, no_match, duplicate, exhausted, *remaining = contexts
        assert "Hidden Relic" not in json.dumps(first)
        assert no_match["inspection_result"]["matches"] == 0
        assert no_match["inspection_result"]["rows"] == []
        assert duplicate["inspection_result"] == no_match["inspection_result"]
        assert exhausted["inspection_result"] == no_match["inspection_result"]
        assert "Choose a gameplay skill" in exhausted["wakeup"]["causes"][0]["reason"]
        assert can_inspect[:4] == [True, True, False, False]
        assert "inspection_result" not in contexts[-1]
        assert can_inspect[-1]
        assert baseline.report()["invalid_actions"] == 7
        contexts = [exhausted, *remaining]
        cards = {card["name"]: card for card in contexts[0]["available_skills"]}
        assert {
            "search",
            "travel",
            "loot",
            "use",
            "fight",
            "rest",
            "equip",
            "repair",
        } <= cards.keys()
        assert cards["read"]["revision"] == revision
        described = contexts[1]["task_observations"]["described_skill"]
        assert described["revision"] == revision
        assert described["inputs"]["quest"]["type"] == "string"
        assert "already inspected read@" in contexts[2]["wakeup"]["causes"][0]["reason"]
        assert "already inspected read@" in contexts[-1]["wakeup"]["causes"][0]["reason"]
        assert "described_skill" not in contexts[-1]["task_observations"]
        assert contexts[-1]["plan"]["step"] is None
        assert baseline.library.metrics(SkillRef("read", revision)).successes == 3
        assert contexts[-1]["task_observations"]["temporarily_stalled_skills"] == ["read"]
        audit = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        assert sum(row["kind"] == "state_inspection" for row in audit) == 1
        assert sum(row["kind"] == "skill_described" for row in audit) == 1
        assert sum(row["kind"] == "skill_description_repeated" for row in audit) == 2
        assert sum(row["kind"] == "skill_stalled" for row in audit) == 1

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_unseen_goto_returns_its_own_error_without_starting_map_search(tmp_path):
    async def scenario():
        journal = Journal()

        async def sync():
            pass

        player = PlayerAPI(
            SimpleNamespace(
                journal=journal,
                closed=asyncio.Event(),
                conn=object(),
                me=object(),
                sync=sync,
            )
        )
        player.snapshot = lambda **_: {
            "character": {"guid": "agent", "alive": True, "map_id": 0, "position": None},
            "journal_id": journal.id,
            "event_sequence": journal.sequence,
            "state_version": journal.state_version,
            "quest_log": {363: {}},
            "quests": {
                363: {
                    "title": "Rude Awakening",
                    "objective_text": "Find Shadow Priest Sarvis",
                }
            },
            "dialog": None,
            "nearby": [
                {
                    "type": "creature",
                    "name": "Other",
                    "guid": "0xff",
                    "alive": True,
                    "distance": 6,
                    "npc_flags": 2,
                }
            ],
            "spellbook": [],
            "inventory": [],
        }
        replies = iter(
            [
                {"action": "goto", "target": "Shadow Priest Sarvis"},
                {"action": "goto", "target": "Shadow Priest Sarvis"},
                {"action": "gossip", "option": 1},
                {"action": "finish"},
            ]
        )

        offered = []

        class Planner:
            async def complete(self, messages, **_options):
                props = {
                    x["properties"]["action"]["const"]: x["properties"]
                    for x in baseline.response_schema["anyOf"]
                }
                offered.append(props["goto"]["target"].get("enum") if "goto" in props else "paused")
                return ModelReply(json.dumps(next(replies)))

        class MapLearner:
            async def complete(self, messages, **_options):
                pytest.fail("The planner did not request map search")

        baseline = QuestBaseline(
            player,
            Planner(),
            lambda _: 1,
            tmp_path,
            "Find Shadow Priest Sarvis",
            map_search_backend=MapLearner(),
            scenario_skills=("choose_dialog_option",),
        )
        await baseline.run(max_decisions=4)
        rows = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        rejection, repeat, alias = [row for row in rows if row["kind"] == "invalid_action"]
        assert rejection["reason"].startswith("goto cannot use target 'Shadow Priest Sarvis'")
        assert "Use map_search" in rejection["reason"]
        assert repeat["reason"] == rejection["reason"]
        assert offered == [None, None, "paused", None]
        assert "unknown skill: gossip" in alias["reason"]
        assert all(row.get("action") != "map_search" for row in rows)

    asyncio.run(scenario())


def test_repeated_approaches_leave_interaction_available(tmp_path):
    async def scenario():
        journal = Journal()
        target = {"name": "Guide", "guid": "0x0A", "distance": 3, "type": "creature", "alive": True}
        conversations = []

        async def sync():
            pass

        async def talk_to(guid):
            conversations.append(guid)
            return {"result": "opened", "kind": "gossip"}

        player = PlayerAPI(
            SimpleNamespace(
                journal=journal,
                closed=asyncio.Event(),
                conn=object(),
                me=object(),
                sync=sync,
                talk_to=talk_to,
            )
        )
        player.snapshot = lambda **_: {
            "character": {"guid": "agent", "alive": True, "map_id": 0, "position": None},
            "journal_id": journal.id,
            "event_sequence": journal.sequence,
            "state_version": journal.state_version,
            "quest_log": {},
            "quests": {},
            "dialog": None,
            "nearby": [target],
            "spellbook": [],
            "inventory": [],
        }
        replies = iter(
            [
                {"action": "goto", "target": "Guide"},
                {"action": "goto", "target": "Guide"},
                {"action": "goto", "target": "Guide"},
                {"action": "talk", "target": "Guide"},
                {"action": "finish"},
            ]
        )
        choices = []

        class Backend:
            async def complete(self, messages, **_options):
                choices.append(
                    {
                        option["properties"]["action"]["const"]
                        for option in baseline.response_schema["anyOf"]
                    }
                )
                return ModelReply(json.dumps(next(replies)))

        baseline = QuestBaseline(player, Backend(), lambda _: 1, tmp_path, "Find a guide")
        await baseline.run(max_decisions=5)
        assert "goto" in choices[1]
        assert "goto" in choices[2]
        assert "goto" not in choices[3] and "talk" in choices[3]
        assert conversations == [10]
        assert baseline.report()["invalid_actions"] == 0
        rows = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        assert any(row.get("result") == "conversation opened" for row in rows)

    asyncio.run(scenario())


@pytest.mark.parametrize("completes_during_reply", [False, True])
def test_planner_completion_requires_observed_evidence(tmp_path, completes_during_reply):
    async def scenario():
        journal = Journal()
        read = False
        reads = []

        async def sync():
            pass

        async def quest_info(quest):
            nonlocal read
            assert quest == 790
            reads.append(quest)
            read = True
            return {"result": "read"}

        client = SimpleNamespace(
            journal=journal,
            closed=asyncio.Event(),
            conn=object(),
            me=object(),
            sync=sync,
            quest_info=quest_info,
        )
        player = PlayerAPI(client)
        player.snapshot = lambda **_: {
            "character": {"guid": "agent", "alive": True, "map_id": 0, "position": None},
            "journal_id": journal.id,
            "event_sequence": journal.sequence,
            "state_version": journal.state_version,
            "quest_log": {},
            "quests": {790: {"title": "Sarkoth"}},
            "dialog": None,
            "nearby": [],
            "spellbook": [],
            "inventory": [],
        }
        replies = iter(
            [
                {"action": "finish"},
                *[{"action": "read", "quest": 791}] * 3,
                {"action": "read", "quest": 790},
            ]
        )

        class Backend:
            async def complete(self, messages, **_options):
                nonlocal read
                available = {
                    row["properties"]["action"]["const"]
                    for row in baseline.response_schema["anyOf"]
                }
                assert "finish" not in available
                assert "read" in available
                if completes_during_reply:
                    read = True
                    return ModelReply(json.dumps({"action": "read", "quest": 790}))
                return ModelReply(json.dumps(next(replies)))

        baseline = QuestBaseline(
            player,
            Backend(),
            lambda messages: 1,
            tmp_path,
            "Read the known quest.",
            completion_check=lambda: "quest was read" if read else None,
        )
        await baseline.run(max_decisions=6)
        assert read
        assert reads == ([] if completes_during_reply else [790])
        assert baseline.report()["invalid_actions"] == (0 if completes_during_reply else 4)
        assert baseline.report()["completed"] is True
        assert baseline.report()["finish_reason"] == "quest was read"

    asyncio.run(scenario())


def test_trial_metrics_survive_a_process_restart(tmp_path):
    first = TrialTracker(tmp_path)
    assert first.begin() == 1
    location = {"map_id": 0, "position": {"x": 10, "y": 20, "z": 0}}
    first.observe({"character": {**location, "alive": True}})
    first.observe({"character": {**location, "alive": False}})
    first.observe({"character": {**location, "alive": False}})
    first.record_rewards({790: {"quest": 790, "xp": 450}})

    restarted = TrialTracker(tmp_path)
    assert restarted.begin() == 2
    restarted.observe({"character": {"alive": True}})
    restarted.finish("both quests rewarded")

    final = TrialTracker(tmp_path)
    assert final.data["runs"] == 2
    assert final.data["deaths"] == 1
    assert [{k: row[k] for k in ("map", "x", "y")} for row in final.recent_deaths()] == [
        {"map": 0, "x": 10, "y": 20},
    ]
    assert final.data["completed"] is True
    assert final.rewards == {790: {"quest": 790, "xp": 450}}
    assert final.data["started_at"] == first.data["started_at"]


def test_reward_titles_are_backfilled_from_observations_and_survive_reconnect(tmp_path):
    journal = tmp_path / "client.jsonl"
    journal.write_text(
        "\n".join(
            map(
                json.dumps,
                (
                    {"kind": "quest_info", "quest_id": 15, "title": "Investigate Echo Ridge"},
                    {
                        "kind": "quest_accepted",
                        "guid": 123,
                        "giver_name": "Marshal McBride",
                        "map_id": 0,
                        "quest_id": 15,
                    },
                    {
                        "kind": "dialog",
                        "dialog": {
                            "kind": "quest_details",
                            "guid": 123,
                            "quest_id": 21,
                            "title": "Skirmish at Echo Ridge",
                        },
                    },
                    {"kind": "quest_rewarded", "quest_id": 7, "title": "Kobold Camp Cleanup"},
                ),
            )
        )
    )
    first = TrialTracker(tmp_path)
    first.record_rewards({15: {"quest": 15, "xp": 250}, 7: {"quest": 7, "xp": 170}})
    restored = TrialTracker(tmp_path)
    assert restored.restore_quest_history(journal) == {
        21: {"quest": "Skirmish at Echo Ridge", "giver": "Marshal McBride", "map_id": 0}
    }
    journal.unlink()

    after_reconnect = TrialTracker(tmp_path)
    after_reconnect.restore_quest_history(journal)
    assert after_reconnect.rewards == {
        15: {"quest": 15, "xp": 250, "title": "Investigate Echo Ridge"},
        7: {"quest": 7, "xp": 170, "title": "Kobold Camp Cleanup"},
    }


def test_turn_in_reuses_an_open_reward_offer_and_honors_reward_choice():
    async def scenario():
        actions = []

        class Context:
            def __init__(self, choice=None, *, incomplete=False, away=False):
                self.incomplete = incomplete
                self.away = away
                self.inputs = {"target": "Hana'zua", "quest": 790}
                if choice is not None:
                    self.inputs["choice"] = choice

            def snapshot(self, **_options):
                return {
                    "character": {"map_id": 1},
                    "nearby": []
                    if self.away
                    else [
                        {
                            "guid": "0x0000000000000010",
                            "name": "Hana'zua",
                            "type": "creature",
                            "distance": 2.0,
                            "position": {"x": 1.0, "y": 2.0, "z": 3.0},
                        }
                    ],
                    "dialog": None
                    if self.incomplete
                    else {
                        "kind": "offer_reward",
                        "guid": 16,
                        "quest_id": 790,
                        "choice_item_rewards": [{"item": 1}, {"item": 2}],
                    },
                }

            async def action(self, name, *args, **kwargs):
                actions.append((name, *args))
                if name == "move_to":
                    assert kwargs == {"max_yards": 150.0}
                    self.away = False
                    return {"result": "arrived"}
                if name == "complete_quest":
                    return {"kind": "request_items", "completable": "not_completable"}
                if name == "quest_status":
                    return {"result": "read", "marker": "yellow_question_mark"}
                return {"result": "rewarded", "quest_id": 790}

        skill = QuestSkills({"hana'zua": {"position": {"x": 1.0, "y": 2.0, "z": 3.0}, "map_id": 1}})
        needs_choice = await skill.turn_in(Context())
        assert needs_choice.status == "waiting_for_reward_selection"
        assert actions == [("quest_status", 16)]
        actions.clear()

        rewarded = await skill.turn_in(Context(choice=1, away=True))
        assert rewarded.status == "done"
        assert actions == [("move_to", 1.0, 2.0, 3.0), ("choose_reward", 16, 790, 1)]

        blocked = await skill.turn_in(Context(incomplete=True))
        assert blocked.status == "needs_replan"
        assert blocked.reason == "server reports unmet quest requirements"
        assert actions[-1] == ("complete_quest", 16, 790)

    asyncio.run(scenario())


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
            AuditedBackend(
                Backend(),
                lambda kind, **data: records.append({"kind": kind, **data}),
                capture_inputs=True,
            ),
            kind="planner",
        )
        messages = [{"role": "user", "content": "plan"}]
        reply = await backend.complete(messages, max_tokens=50)
        assert reply.content == "ready"
        request, result = records
        assert request == {"kind": "planner_input", "messages": messages, "max_tokens": 50}
        assert result["kind"] == "model_call"
        assert result["duration_seconds"] >= 0
        assert result["model"] == "qwen-test"
        assert result["usage"] == {"prompt_tokens": 20, "completion_tokens": 2}
        assert result["finish_reason"] == "stop"
        assert telemetry.llm()["active"] is None
        assert telemetry.llm()["recent"][0]["model"] == "qwen-test"
        assert telemetry.llm()["recent"][0]["text"] == "ready"

    asyncio.run(scenario())


def test_profession_schema_uses_current_offers_and_craftable_recipes():
    skills = ProfessionSkills({})
    skills.trainer = {
        "guid": "0xA",
        "offers": [
            {"offer": 42, "state": "available", "price": 10},
            {"offer": 43, "state": "known", "price": 10},
        ],
    }
    snapshot = {
        "character": {"money": 20},
        "nearby": [{"guid": "0xA", "distance": 3, "is_trainer": True, "name": "Trainer"}],
        "professions": [{"id": 182, "value": 1, "max": 75}],
        "tracked_resources": {"herbs": False},
        "tracked_nodes": [],
        "recipes": [{"recipe": 12, "can_craft": True}, {"recipe": 13, "can_craft": False}],
        "roads": {"distance": 1, "nearest": {"bearing_to_start": 0, "bearing_to_end": 3.14}},
    }

    def choices():
        observed = skills.observed_inputs(snapshot)
        return {
            option["properties"]["action"]["const"]: option["properties"]
            for option in _planner_response_schema(
                observed_inputs=observed, specs=PROFESSION_SKILLS
            )["anyOf"]
        }

    assert choices()["train"]["offer"]["enum"] == [42]
    assert choices()["track"]["skill_id"]["enum"] == [182]
    assert choices()["craft"]["recipe"]["enum"] == [12]
    assert "follow_road" in choices()
    assert "buy" not in choices()
    assert "gather" not in choices()
    assert "open_trainer" not in choices()

    snapshot["nearby"][0]["distance"] = 20
    assert "train" not in choices()
    assert "open_trainer" in choices()

    snapshot["roads"]["distance"] = 50
    assert "follow_road" not in choices()


def test_profession_observations_keep_recipe_materials_beyond_the_first_inventory_rows():
    missing = {"item": 765, "name": "Silverleaf", "missing": 1}
    snapshot = {
        "nearby": [
            {
                "guid": "0x0000000000000003",
                "name": "Silverleaf",
                "distance": 4.0,
                "gathering_requirements": [{"skill_id": 182, "required_skill": 0}],
            }
        ],
        "professions": [{"name": "Alchemy", "id": 171, "value": 1}],
        "tracked_resources": {"mask": 0, "herbs": False, "minerals": False},
        "tracked_nodes": [],
        "recipes": [
            {
                "recipe": 2330,
                "name": "Minor Healing Potion",
                "reagents": [
                    {"item": 3371, "name": "Empty Vial"},
                    {"item": 765, "name": "Silverleaf"},
                ],
                "outputs": [{"item": 118, "name": "Minor Healing Potion"}],
                "can_craft": False,
                "missing_reagents": [missing],
            },
        ],
        "inventory": [
            *({"entry": entry, "count": 1} for entry in range(30, 48)),
            {"entry": 3371, "count": 3},
            {"entry": 3371, "count": 2},
        ],
    }

    observations = ProfessionSkills({}).observations(snapshot)

    assert next(iter(observations)) == "current_profession_state"
    assert observations["unavailable_resource_nodes"] == [
        {
            "name": "Silverleaf",
            "distance": 4.0,
            "resource": "herbs",
            "skill_id": 182,
            "required_skill": 0,
            "profession_known": False,
            "current_skill": 0,
        }
    ]
    current = observations["current_profession_state"]
    assert current["learned_professions"] == [
        {"name": "Alchemy", "skill_id": 171, "skill_value": 1}
    ]
    assert current["carried_items"][0] == {"item": 3371, "name": "Empty Vial", "count": 5}
    assert len(current["carried_items"]) == 12
    assert current["recipes"] == [
        {
            "name": "Minor Healing Potion",
            "recipe": 2330,
            "can_craft": False,
            "missing_reagents": [missing],
        }
    ]


def test_planner_can_arm_a_skill_on_arbitrary_observation_kinds():
    reaction = {
        "events": ["weather_changed", "area_discovered"],
        "match": {"weather": "rain"},
        "skill": "search",
        "inputs": {"target": "Shelter"},
    }
    plan = decision(
        json.dumps({"action": "scout", "heading": "N", "yards": 50, "reaction": reaction})
    )

    assert plan.inputs == {"heading": "N", "yards": 50}
    assert plan.reaction.events == ("weather_changed", "area_discovered")
    assert plan.reaction.match == {"weather": "rain"}
    assert plan.reaction.skill == SkillRef("search", "latest")
    assert plan.reaction.inputs == {"target": "Shelter"}

    with pytest.raises(ValueError, match="only movement and wait"):
        decision(json.dumps({"action": "finish", "reaction": reaction}))


def test_gather_retries_the_same_visible_node_on_try_again():
    async def scenario():
        node = {"guid": "0x42", "name": "Peacebloom", "distance": 1}
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "gather" and len(calls) == 1:
                return {"result": "failed", "reason": "try_again"}
            if name == "gather":
                return {"result": "opened", "items": [{"slot": 0}]}
            return {"result": "stored"}

        context = SimpleNamespace(
            cause=SimpleNamespace(data={"type": "gameobject", "guid": "0x42"}),
            inputs={"target": "Peacebloom"},
            snapshot=lambda **_: {"character": {"in_combat": False}, "tracked_nodes": [node]},
            action=action,
        )
        assert (await ProfessionSkills({}).gather(context)).status == "done"
        assert calls == [
            ("gather", (0x42,)),
            ("gather", (0x42,)),
            ("loot_item", (0,)),
            ("release_loot", ()),
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("skill", "field", "label", "ident", "result"),
    [
        ("track", "skill_id", "Herbalism", 182, "tracking"),
        ("craft", "recipe", "Minor Healing Potion", 2330, "crafted"),
    ],
)
def test_profession_skills_accept_names_and_numeric_ids(skill, field, label, ident, result):
    async def scenario():
        mechanism = ProfessionSkills({})
        snapshot = {
            "professions": [{"name": "Herbalism", "id": 182}],
            "recipes": [{"name": "Minor Healing Potion", "recipe": 2330}],
        }
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            return {"result": result}

        ctx = SimpleNamespace(snapshot=lambda **_: snapshot, action=action)
        for reference in (label, ident):
            ctx.inputs = {field: reference}
            assert (await getattr(mechanism, skill)(ctx)).status == "done"
        assert calls == [(skill, (ident,)), (skill, (ident,))]

    asyncio.run(scenario())


def test_trainer_rank_resolves_observed_offer_and_inspection_keeps_receipt():
    async def scenario():
        skills = ProfessionSkills({})
        snapshot = {
            "character": {"level": 60, "money": 20},
            "nearby": [
                {
                    "guid": "0x0A",
                    "distance": 2,
                    "is_trainer": True,
                    "alive": True,
                    "name": "Mage Trainer",
                }
            ],
            "professions": [],
            "event_sequence": 13,
        }
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "list_trainer":
                return {
                    "result": "opened",
                    "offers": [
                        {
                            "offer": ident,
                            "name": "Fireball",
                            "rank": f"Rank {rank}",
                            "state": "available",
                            "price": 10,
                        }
                        for ident, rank in [(133, 1), (143, 2)]
                    ],
                }
            return {"result": "trained"} if name == "train_spell" else []

        ctx = SimpleNamespace(
            snapshot=lambda **_: snapshot, action=action, inputs={"target": "Mage Trainer"}
        )
        opened = await skills.open_trainer(ctx)
        assert opened.status == "done"
        assert "Fireball (offer 143)" in opened.reason
        ctx.inputs = {"offer": "Fireball"}
        assert (await skills.train(ctx)).status == "needs_replan"
        assert calls == [("list_trainer", (10,))]
        ctx.inputs = {"offer": "fireball (rank 2)"}
        assert await skills.train(ctx) == SkillResult("done", "Learned Fireball from Mage Trainer.")
        assert calls[1:] == [("train_spell", (10, 143)), ("observe_recipes", ())]
        snapshot["nearby"].clear()
        ranks = StateInspection("trainers", "fireball").rows(skills.trainer_inspection(snapshot))
        assert [(row["offer"], row["state"], row["trainable"]) for row in ranks] == [
            (133, "available", False),
            (143, "known", False),
        ]
        assert ranks[1]["observed_sequence"] == 13

    asyncio.run(scenario())


def test_exhausted_trainer_screens_survive_switching_and_refresh_when_eligibility_changes():
    async def scenario():
        skills = ProfessionSkills({})
        names = {"0xA": "Herbalist", "0xB": "Alchemist"}
        snapshot = {
            "character": {"level": 60, "money": 40},
            "nearby": [
                {"guid": guid, "distance": 3, "is_trainer": True, "alive": True, "name": name}
                for guid, name in names.items()
            ],
            "professions": [],
            "tracked_resources": {"herbs": False, "minerals": False},
            "tracked_nodes": [],
            "recipes": [],
        }
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "list_trainer":
                trainer = args[0]
                return {
                    "result": "opened",
                    "offers": [
                        {
                            "offer": trainer,
                            "name": "Apprentice",
                            "rank": "",
                            "state": "available",
                            "price": 10,
                        },
                        {
                            "offer": trainer + 10,
                            "name": "Journeyman",
                            "rank": "",
                            "state": "unavailable",
                            "price": 50,
                        },
                    ],
                }
            if name == "train_spell":
                snapshot["character"]["money"] -= 10
                return {"result": "trained"}
            assert name == "observe_recipes"
            return []

        ctx = SimpleNamespace(snapshot=lambda **_: snapshot, action=action, inputs={})
        for guid, name in names.items():
            ctx.inputs = {"target": name}
            assert (await skills.open_trainer(ctx)).status == "done"
            ctx.inputs = {"offer": int(guid, 16)}
            assert (await skills.train(ctx)).status == "done"

        assert skills.observed_inputs(snapshot)["open_trainer"] == ("target", [])
        assert skills.observed_inputs(snapshot)["train"] == ("offer", [])
        assert skills.exhausted_local_trainer_targets(snapshot) == {
            "herbalist",
            "alchemist",
            "0xa",
            "0xb",
        }
        ctx.inputs = {"target": "Herbalist"}
        assert (await skills.goto(ctx)).status == "needs_replan"
        assert (await skills.open_trainer(ctx)).status == "needs_replan"
        assert len(calls) == 6

        snapshot["character"]["money"] = 50
        assert skills.observed_inputs(snapshot)["open_trainer"] == ("target", [])
        snapshot["professions"] = [{"id": 182, "value": 50, "max": 75}]
        assert skills.observed_inputs(snapshot)["open_trainer"] == ("target", ["Herbalist"])
        assert (await skills.open_trainer(ctx)).status == "done"

    asyncio.run(scenario())


def test_trainer_rejection_remains_visible_after_reopening_until_training_state_changes():
    async def scenario():
        skills = ProfessionSkills({})
        npc = {
            "guid": "0xA",
            "distance": 3,
            "is_trainer": True,
            "alive": True,
            "name": "Trainer",
        }
        snapshot = {
            "character": {"level": 60, "money": 20},
            "nearby": [npc],
            "professions": [],
            "tracked_resources": {"herbs": False, "minerals": False},
            "tracked_nodes": [],
            "recipes": [],
        }
        attempts = []

        async def action(name, *args):
            if name == "list_trainer":
                return {
                    "result": "opened",
                    "offers": [
                        {
                            "offer": offer,
                            "name": f"Lesson {offer}",
                            "rank": "",
                            "state": "available",
                            "price": 10,
                        }
                        for offer in (11, 12)
                    ],
                }
            assert name == "train_spell"
            attempts.append(args)
            return {"result": "failed", "reason": "not_enough_skill"}

        ctx = SimpleNamespace(snapshot=lambda **_: snapshot, action=action, inputs={})
        ctx.inputs = {"target": "Trainer"}
        assert (await skills.open_trainer(ctx)).status == "done"
        ctx.inputs = {"offer": "lesson 11"}
        assert (await skills.train(ctx)).reason == "not_enough_skill"

        ctx.inputs = {"target": "Trainer"}
        assert (await skills.open_trainer(ctx)).status == "done"
        assert skills.observed_inputs(snapshot)["train"] == ("offer", [12, "Lesson 12"])
        ctx.inputs = {"offer": 11}
        assert (
            await skills.train(ctx)
        ).reason == "offer is unavailable, unaffordable, or ambiguous"
        assert attempts == [(10, 11)]

        snapshot["professions"] = [{"id": 182, "value": 50, "max": 75}]
        assert skills.observed_inputs(snapshot)["train"] == (
            "offer",
            [11, 12, "Lesson 11", "Lesson 12"],
        )

    asyncio.run(scenario())


def test_vendor_catalogues_are_remembered_and_reopened_only_for_new_options():
    async def scenario():
        skills = ProfessionSkills({})
        vendors = {"0xA": "First vendor", "0xB": "Second vendor"}
        snapshot = {
            "character": {"money": 20},
            "nearby": [
                {"guid": guid, "distance": 3, "is_vendor": True, "alive": True, "name": name}
                for guid, name in vendors.items()
            ],
            "professions": [],
            "tracked_resources": {"herbs": False, "minerals": False},
            "tracked_nodes": [],
            "recipes": [],
            "inventory": [],
        }
        visits = []

        async def action(name, vendor, *args):
            visits.append((name, vendor, args))
            if name == "list_vendor_stock":
                stock = (
                    [(3371, "Empty Vial", 20), (117, "Jerky", 50)]
                    if vendor == 10
                    else [(159, "Spring Water", 10)]
                )
                return {
                    "result": "opened",
                    "items": [
                        {
                            "entry": entry,
                            "name": item,
                            "price": price,
                            "bundle_size": 1,
                            "available": None,
                        }
                        for entry, item, price in stock
                    ],
                }
            assert args == (3371,)
            snapshot["character"]["money"] -= 20
            snapshot["inventory"].append({"entry": 3371, "count": 5, "name": "Empty Vial"})
            return {"result": "bought", "available": 0, "count": 5}

        ctx = SimpleNamespace(snapshot=lambda **_: snapshot, action=action, inputs={})
        for name in vendors.values():
            ctx.inputs = {"target": name}
            assert (await skills.open_vendor(ctx)).status == "done"

        assert skills.observed_inputs(snapshot)["open_vendor"] == ("target", [])
        assert skills.observed_inputs(snapshot)["buy"] == (
            "item",
            [159, 3371, "Empty Vial", "Spring Water"],
        )
        observations = skills.observations(snapshot)["observed_vendor_catalogues"]
        assert [row["vendor"] for row in observations] == list(vendors.values())
        assert [row["stock_count"] for row in observations] == [2, 1]
        rows = StateInspection("vendors", "3371").rows(skills.vendor_inspection(snapshot))
        assert [(row["vendor"], row["price"], row["affordable"]) for row in rows] == [
            ("First vendor", 20, True)
        ]
        for name in vendors.values():
            ctx.inputs = {"target": name}
            assert (await skills.open_vendor(ctx)).status == "needs_replan"
            assert (await skills.goto(ctx)).status == "needs_replan"
            assert (await skills.search(ctx)).status == "needs_replan"
        assert visits == [("list_vendor_stock", 10, ()), ("list_vendor_stock", 11, ())]

        ctx.inputs = {"item": "Empty Vial", "vendor": "First vendor"}
        assert (await skills.buy(ctx)).status == "done"
        assert visits[-2:] == [("list_vendor_stock", 10, ()), ("buy_item", 10, (3371,))]
        assert (await skills.buy(ctx)).status == "needs_replan"
        assert skills.observed_inputs(snapshot)["buy"] == ("item", [])
        assert skills.vendors["0xA"]["items"][0]["available"] == 0
        snapshot["nearby"][0]["distance"] = 20
        observed = skills.observations(snapshot)
        assert observed["open_vendor"] is None
        assert observed["current_profession_state"]["confirmed_purchases"] == [
            {
                "vendor": "First vendor",
                "name": "Empty Vial",
                "item": 3371,
                "quantity_bought": 5,
                "quantity_carried": 5,
            }
        ]
        snapshot["nearby"][0]["distance"] = 3

        snapshot["character"]["money"] = 50
        assert skills.observed_inputs(snapshot)["open_vendor"] == ("target", ["First vendor"])
        ctx.inputs = {"target": "First vendor"}
        assert (await skills.open_vendor(ctx)).status == "done"

        snapshot["recipes"] = [{"missing_reagents": [{"item": 159}], "can_craft": False}]
        assert skills.observed_inputs(snapshot)["open_vendor"] == ("target", ["Second vendor"])

    asyncio.run(scenario())


def test_planner_can_select_a_published_authored_revision(tmp_path):
    async def scenario():
        journal = Journal()

        async def sync():
            return None

        player = PlayerAPI(
            SimpleNamespace(
                journal=journal,
                closed=asyncio.Event(),
                conn=object(),
                me=object(),
                sync=sync,
            )
        )
        player.snapshot = lambda **_options: {
            "character": {"guid": "agent", "alive": True, "map_id": 0, "position": None},
            "journal_id": journal.id,
            "state_version": journal.state_version,
            "event_sequence": journal.sequence,
            "quest_log": {},
            "quests": {},
            "dialog": None,
            "nearby": [],
            "spellbook": [],
            "inventory": [],
        }

        class Backend:
            calls = 0

            async def complete(self, messages, **_kwargs):
                self.calls += 1
                if self.calls > 1:
                    return ModelReply('{"action":"finish"}')
                options = baseline.response_schema["anyOf"]
                assert any(
                    option["properties"]["action"]["const"] == "confirm_position"
                    for option in options
                )
                return ModelReply('{"action":"confirm_position","reason":"Inspect the location"}')

        baseline = QuestBaseline(player, Backend(), lambda _: 1, tmp_path, "Confirm the position")
        ref = baseline.library.publish_authored(
            {
                "name": "confirm_position",
                "description": "Confirm the position.",
                "input_schema": {},
                "body": [{"return": {"status": "done", "reason": "position checked"}}],
            }
        )
        await baseline.run(max_decisions=2)
        assert baseline.library.metrics(ref).successes == 1
        assert baseline.report()["steps"] == 1
        assert baseline.store.load().status == "done"

    asyncio.run(scenario())


def test_inspection_accepts_a_batch_and_rejects_an_overlarge_batch():
    batch = [
        {"section": "interactables", "match": " APPLE "},
        {"section": "recent_actions", "match": "apple"},
    ]
    assert decision(json.dumps({"action": "inspect_state", "queries": batch})).inspection_batch == (
        StateInspection("interactables", "apple"),
        StateInspection("recent_actions", "apple"),
    )
    with pytest.raises(ValueError, match="one to three"):
        decision(json.dumps({"action": "inspect_state", "queries": batch * 2}))


def test_combat_context_distinguishes_the_failed_target_from_the_attacker():
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.recent = [
        {
            "action": "fight",
            "status": "needs_replan",
            "args": {"target": "Mangy Nightsaber", "spell": "Wrath"},
            "result": "living fight target is not visible",
        }
    ]
    snapshot = {
        "character": {"guid": "self", "in_combat": True},
        "nearby": [
            {
                "type": "creature",
                "name": "Webwood Lurker",
                "guid": "0xDEAD",
                "alive": True,
                "target": "self",
                "distance": 2,
            }
        ],
    }
    result = baseline._combat_context(snapshot)
    assert result["active_attackers"][0]["name"] == "Webwood Lurker"
    assert result["last_failed_fight"]["target"] == "Mangy Nightsaber"
    assert result["last_failed_fight"]["target_visible_now"] is False


def test_planner_fight_schema_has_only_target_and_cast_keeps_spell():
    schema = _planner_response_schema()
    actions = {row["properties"]["action"]["const"]: row for row in schema["anyOf"]}
    assert set(actions["fight"]["properties"]) == {"action", "reason", "target"}
    assert "spell" in actions["cast"]["required"]


def test_new_call_after_completed_run_executes_again_on_same_connection(tmp_path):
    async def scenario():
        journal = Journal()
        conversations = []

        async def synchronize():
            pass

        async def talk_to(guid):
            conversations.append(guid)
            return {"result": "opened", "kind": "gossip"}

        player = PlayerAPI(
            SimpleNamespace(
                journal=journal,
                closed=asyncio.Event(),
                conn=object(),
                me=object(),
                sync=synchronize,
                talk_to=talk_to,
            )
        )
        player.snapshot = lambda **_: {
            "character": {"guid": "agent", "alive": True, "map_id": 0, "position": None},
            "journal_id": journal.id,
            "event_sequence": journal.sequence,
            "state_version": journal.state_version,
            "quest_log": {},
            "quests": {},
            "dialog": None,
            "spellbook": [],
            "inventory": [],
            "nearby": [
                {"name": "Guide", "guid": "0x0A", "distance": 3, "type": "creature", "alive": True},
            ],
        }

        class Backend:
            async def complete(self, _messages, **_options):
                return ModelReply('{"action":"talk","target":"Guide"}')

        baseline = QuestBaseline(player, Backend(), lambda _: 1, tmp_path, "Speak to the guide")
        for _ in range(2):
            with pytest.raises(RuntimeError, match="planner decision budget exhausted"):
                await baseline.run(max_decisions=1)
        assert conversations == [10, 10]

    asyncio.run(scenario())


def test_local_reclaim_chooses_reachable_ground_away_from_hostiles():
    async def scenario():
        skills = ScenarioSkills({}, None, ("recover_corpse",), None)
        character = {
            "alive": False,
            "ghost": True,
            "map_id": 0,
            "position": {"x": 0, "y": 0, "z": 0},
        }
        corpse = {"result": "found", "map": 0, "x": 0, "y": 0, "z": 0, "distance_yards": 0}
        snapshot = {
            "character": character,
            "corpse": corpse,
            "nearby": [
                {
                    "type": "creature",
                    "name": "Defias Thug",
                    "alive": True,
                    "static_faction_reaction": "hostile",
                    "position": {"x": 12, "y": 0, "z": 0},
                },
            ],
        }
        moves = []
        logs = []
        reclaims = 0

        async def action(name, *args, **kwargs):
            nonlocal reclaims
            if name == "project_walkable":
                return args
            if name == "can_route_to":
                return args[0][1] < -1
            if name == "move_to":
                moves.append(args)
                character["position"] = dict(zip(("x", "y", "z"), args, strict=True))
                corpse["distance_yards"] = math.dist((0, 0, 0), args)
                return {"result": "arrived"}
            assert name == "reclaim_corpse"
            assert 20 < corpse["distance_yards"] <= 35
            assert math.dist(tuple(character["position"].values()), (12, 0, 0)) > 30
            reclaims += 1
            return (
                {"result": "delayed", "retry_after": 42}
                if reclaims == 1
                else {
                    "result": "resurrected",
                }
            )

        ctx = SimpleNamespace(action=action, snapshot=lambda: snapshot, log=logs.append)
        assert (await skills.recover_corpse(ctx)).status == "needs_replan"
        assert (await skills.recover_corpse(ctx)).status == "done"
        assert len(moves) == 1
        assert len(logs) == 1

    asyncio.run(scenario())


def test_spirit_heal_uses_the_healer_at_the_observed_release_graveyard():
    async def scenario():
        from wowswarm.client.objects import UNIT_NPC_FLAG_SPIRITHEALER

        graveyard = {"x": 10, "y": 20, "z": 30}
        events = [
            {"kind": "spirit_released", "t": 1},
            {"kind": "teleported", "t": 2, "map": 0, "position": graveyard},
        ]
        skills = ScenarioSkills({}, SimpleNamespace(events=lambda kinds: events), (), None)
        snapshot = {"character": {"ghost": True, "map_id": 0}, "nearby": []}
        calls = []

        async def action(name, *args):
            calls.append((name, args))
            if name == "move_to":
                snapshot["nearby"] = [
                    {
                        "guid": "0x0504",
                        "distance": 3,
                        "position": graveyard,
                        "npc_flags": UNIT_NPC_FLAG_SPIRITHEALER,
                        "name": "Spirit Healer",
                    }
                ]
                return {"result": "arrived"}
            return {"result": "resurrected"}

        context = SimpleNamespace(action=action, snapshot=lambda **kwargs: snapshot)
        assert (await skills.spirit_heal(context)).status == "done"
        assert calls == [("move_to", (10, 20, 30)), ("spirit_heal", (0x0504,))]
        events.append({"kind": "resurrected", "t": 3})
        assert skills.release_graveyard(snapshot) is None

    asyncio.run(scenario())


def test_passing_contact_while_planner_pending_is_remembered_for_navigation(tmp_path):
    async def scenario():
        journal = Journal()
        player = PlayerAPI(SimpleNamespace(journal=journal))
        dot = {"name": "Guide", "bearing": "NE", "approx_yards": 40}
        player.snapshot = lambda **_: {
            "character": {"guid": "agent", "alive": True, "map_id": 0, "position": None},
            "journal_id": journal.id,
            "event_sequence": journal.sequence,
            "state_version": journal.state_version,
            "quest_log": {},
            "quests": {},
            "dialog": None,
            "nearby": [],
            "spellbook": [],
            "inventory": [],
            "minimap_turn_ins": [dot],
        }

        def start():
            return QuestBaseline(player, SimpleNamespace(), lambda _: 1, tmp_path, "Find a guide")

        baseline = start()
        assert "guide" not in baseline._observed_selectors(player.snapshot())["goto"][1]
        position = {"x": 8, "y": -10, "z": 25}
        npc = dict(type="creature", guid="0x1", map_id=0, npc_flags=3, position=position)
        journal.record("appeared", **npc)
        journal.record("identified", **npc, name="Guide")
        journal.record("disappeared", guid="0x1", name="Guide")
        journal.record(
            "appeared", guid="0x2", type="player", name="Visitor", map_id=0, position=position
        )
        journal.record("questgiver_status", **npc, name="Unseen")
        # Validate the pending response before the periodic observer gets a turn.
        options = baseline._observed_selectors(player.snapshot())
        assert "guide" in options["goto"][1]
        assert not options["talk"][1] and not options["turn_in"][1]
        assert not player.snapshot()["nearby"]
        assert set(baseline.sightings) == {"guide"}
        journal = Journal()
        player._client.journal = journal
        restored = start()
        assert restored.sightings["guide"] == {
            "map_id": 0,
            "position": position,
            "type": "creature",
            "npc_flags": 3,
        }
        # A batch including an old sighting cannot resurrect an invalidated location.
        async with restored.memory.watch(player, on_events=restored._remember_sighting_events):
            journal.record(
                "appeared", guid="0x3", type="gameobject", name="Crate", map_id=1, position=position
            )
            journal.record("disappeared", guid="0x3")
            async with asyncio.timeout(3):
                while "crate" not in restored.sightings:
                    await asyncio.sleep(0.01)
            assert "crate" not in restored._observed_selectors(player.snapshot())["goto"][1]
            journal.record("appeared", **npc, name="Guide")
            restored._observed_selectors(player.snapshot())
            restored.sightings.pop("guide")
        assert "guide" not in restored.sightings
        assert start().sightings["crate"]["position"] == position

    asyncio.run(scenario())


def test_ghost_can_combine_safe_reclaim_and_verified_home_cast():
    async def scenario():
        skills = ScenarioSkills({}, None, ("recover_and_hearth",), None)
        char = dict(alive=False, ghost=True, map_id=0, position=dict(x=0, y=0, z=0))
        snapshot = dict(
            character=char,
            nearby=[],
            inventory=[dict(entry=6948, guid="0x01", count=1)],
            event_sequence=14,
            corpse=dict(result="found", map=0, x=0, y=0, z=0, distance_yards=0),
            home_travel=dict(destination={"name": "Town"}, cooldown_ms=0),
        )
        skills.death_sites = lambda: [dict(map=0, x=0, y=0)] * 3
        calls = []

        async def action(name, *args, **kwargs):
            calls.append(name)
            if name == "project_walkable":
                return args
            if name == "can_route_to":
                return True
            if name == "move_to":
                assert 30 <= math.dist((0, 0, 0), args) <= 35
                char["position"] = dict(zip("xyz", args, strict=True))
                return {"result": "arrived"}
            if name == "reclaim_corpse":
                char.update(alive=True, ghost=False)
                snapshot["home_travel"]["call"] = {"action": "use"}
                return {"result": "resurrected"}
            if name == "use_item":
                assert args == (1, None)
                return {"result": "started"}
            assert name == "wait_for_hearthstone" and args == (14,)
            return {"result": "arrived"}

        ctx = SimpleNamespace(snapshot=lambda: snapshot, action=action, log=lambda _: None)
        assert (await skills.recover_and_hearth(ctx)).status == "done"
        assert calls[-4:] == ["move_to", "reclaim_corpse", "use_item", "wait_for_hearthstone"]
        char.update(alive=False, ghost=True)
        snapshot["home_travel"]["cooldown_ms"] = 8000
        calls.clear()
        assert (await skills.recover_and_hearth(ctx)).status == "needs_replan"
        assert not calls

    asyncio.run(scenario())


def test_sell_named_interchangeable_stacks_preserves_ambiguous_variants():
    async def scenario():
        skills = ScenarioSkills({}, None, ("sell",), None)
        items = [
            dict(guid="0x01", name="Pelt", entry=100, count=5),
            dict(guid="0x02", name="Pelt", entry=100, count=2),
        ]

        async def near(*args):
            return 3, SkillResult("done")

        skills._near = near

        async def action(name, *args):
            assert name == "sell_item" and args == (2, 3, 1)
            return {"result": "sold"}

        ctx = SimpleNamespace(
            snapshot=lambda: {"inventory": items},
            inputs={"target": "Vendor", "item": "Pelt", "count": 1},
            action=action,
        )
        assert (await skills.sell(ctx)).status == "done"
        items[0]["durability"] = 4
        assert (await skills.sell(ctx)).status == "needs_replan"
        ctx.inputs["item"] = "0x00000002"
        assert (await skills.sell(ctx)).status == "done"
        ctx.inputs["item"] = "0x64"  # stale stack, even if 100 is a valid entry
        assert (await skills.sell(ctx)).status == "needs_replan"

    asyncio.run(scenario())


def test_reclaim_delay_is_rechecked_after_walking_from_the_graveyard(monkeypatch):
    async def scenario():
        skills = ScenarioSkills({}, None, (), None)
        corpse = dict(
            result="found", x=30, y=0, z=0, map=1, distance_yards=80, reclaim_in_seconds=120
        )
        char = dict(map_id=1, alive=False, ghost=True)
        calls = []

        async def sleep(seconds):
            assert seconds == 97
            calls.append("wait")
            corpse["reclaim_in_seconds"] = 0

        async def action(name, *args):
            calls.append(name)
            if name == "move_to":
                corpse.update(distance_yards=2, reclaim_in_seconds=97)
                return {"result": "arrived"}
            assert not corpse["reclaim_in_seconds"]
            return {"result": "resurrected"}

        monkeypatch.setattr(asyncio, "sleep", sleep)
        ctx = SimpleNamespace(action=action, snapshot=lambda: dict(character=char, corpse=corpse))
        assert (await skills.recover_corpse(ctx)).status == "done"
        assert calls == ["move_to", "wait", "reclaim_corpse"]

    asyncio.run(scenario())


def test_ghost_retains_nearby_threats_while_testing_another_reclaim_position(monkeypatch):
    skills = ScenarioSkills({}, None, (), None)
    corpse = dict(map=0, x=0, y=0, z=0)
    enemy = dict(
        type="creature",
        guid="0x1",
        position=dict(x=15, y=0, z=0),
        static_faction_reaction="hostile",
        alive=True,
    )
    clock = 100
    monkeypatch.setattr("wowswarm.evaluation.scenario_skills.time.monotonic", lambda: clock)

    def observe(*units):
        return skills._reclaim_threats({"nearby": units}, corpse)

    assert observe(enemy) == [((15, 0, 0), 30)]
    clock += 20
    assert observe() == [((15, 0, 0), 30)]
    enemy["position"]["x"] = 10
    assert observe(enemy) == [((10, 0, 0), 30)]
    assert observe(dict(enemy, skull=True)) == [((10, 0, 0), 45)]
    assert not observe(dict(enemy, alive=False))
    assert observe(enemy)
    clock += 61
    assert not observe()


def test_emergency_return_keeps_the_cast_when_a_patrol_moves(monkeypatch):
    from wowswarm.evaluation.scenario_skills import CORPSE_DANGER

    async def scenario():
        skills = ScenarioSkills({}, None, (), None)
        char = dict(alive=False, ghost=True)
        snapshot = dict(
            character=char,
            inventory=[dict(entry=6948, guid="0x1", count=1)],
            event_sequence=100,
            home_travel=dict(destination={"name": "Town"}, cooldown_ms=0),
        )
        calls = []

        async def recover(ctx, require_clear):
            assert require_clear
            calls.append("check")
            if len(calls) == 1:
                return SkillResult("needs_replan", CORPSE_DANGER)
            char.update(alive=True, ghost=False)
            snapshot["home_travel"]["call"] = {"action": "use"}
            return SkillResult("done", "resurrected")

        async def sleep(seconds):
            calls.append("wait")

        async def action(name, *args):
            calls.append(name)
            return {"result": "started" if name == "use_item" else "arrived"}

        skills.recover_corpse = recover
        monkeypatch.setattr(asyncio, "sleep", sleep)
        ctx = SimpleNamespace(snapshot=lambda: snapshot, action=action)
        assert (await skills.recover_and_hearth(ctx)).status == "done"
        assert calls == ["check", "wait", "check", "use_item", "wait_for_hearthstone"]

    asyncio.run(scenario())


def test_reclaim_prefers_clearance_from_transient_skull_over_old_death_sites():
    import time

    async def scenario():
        corpse = dict(map=1, x=0, y=0, z=0)
        skull = dict(
            type="creature",
            map_id=1,
            alive=True,
            skull=True,
            guid="0x1",
            static_faction_reaction="hostile",
            t=time.time() - 10,
            position=dict(x=32, y=0, z=0),
        )

        def events(kinds, since, after):
            assert kinds == ("appeared",) and since < skull["t"]
            return (
                [dict(skull, map_id=0, position=dict(x=-30, y=0, z=0)), skull] if after < 8 else []
            )

        skills = ScenarioSkills({}, SimpleNamespace(events=events), (), None)
        skills.death_sites = lambda: [dict(map=1, x=-22, y=0)] * 5
        snapshot = dict(character=dict(position=dict(x=0, y=0, z=0)), event_sequence=9)

        async def action(name, *args, **kwargs):
            return args if name == "project_walkable" else True

        candidate = await skills._safer_reclaim_position(
            SimpleNamespace(action=action), snapshot, corpse
        )
        assert math.dist(candidate, (32, 0, 0)) > 45
        assert math.dist(candidate, (-22, 0, 0)) > 30
        assert skills._reclaim_threats(snapshot, corpse) == [((32, 0, 0), 45)]

    asyncio.run(scenario())


def test_stalled_recall_links_separated_words_only_in_active_text_to_personal_sightings():
    def plateau():
        return dict(repeated={"search": 10}, areas_sampled=8)

    baseline = SimpleNamespace(
        predictions=SimpleNamespace(mode="active", history=SimpleNamespace(plateau=plateau)),
        recent=[],
        intention="Find supplies",
        sightings={
            "equipment boxes": dict(map_id=0, position=dict(x=20, y=0)),
            "equipment crates": dict(map_id=0, position=dict(x=6, y=0)),
            "useful boxes": dict(map_id=1, position=dict(x=10, y=0)),
            "food crates": dict(map_id=0, position=dict(x=16, y=0)),
        },
    )
    snapshot = dict(
        character=dict(map_id=0, alive=True, position=dict(x=0, y=0)),
        quest_log={1: {}},
        quests={
            1: dict(details="Find useful equipment in stacks of boxes."),
            2: dict(details="Food crates."),
        },
    )
    row = QuestBaseline._stalled_attempts(baseline, snapshot)
    assert [r["name"] for r in row["last_seen_goto_targets"]] == ["equipment boxes"]
    assert "unverified" in row["last_seen_goto_targets"][0]["clue"]
    snapshot["quest_log"].clear()
    assert "last_seen_goto_targets" not in QuestBaseline._stalled_attempts(baseline, snapshot)


def test_stale_living_sighting_guides_ghost_without_blocking_reclaim():
    import time

    async def scenario():
        skull = dict(
            type="creature",
            map_id=1,
            alive=True,
            skull=True,
            guid="0x1",
            static_faction_reaction="hostile",
            t=time.time() - 128,
            position=dict(x=16, y=0, z=0),
        )

        def events(kinds, since, after):
            return [skull] if after < 3 and since < skull["t"] else []

        skills = ScenarioSkills({}, SimpleNamespace(events=events), (), None)
        snap = dict(character=dict(position=dict(x=0, y=0, z=0)), event_sequence=4)
        corpse = dict(map=1, x=0, y=0, z=0)

        async def action(name, *args, **kwargs):
            return args if name == "project_walkable" else True

        point = await skills._safer_reclaim_position(SimpleNamespace(action=action), snap, corpse)
        assert point[0] < -25
        assert skills._reclaim_threats(snap, corpse) == []

    asyncio.run(scenario())

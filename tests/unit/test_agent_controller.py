import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from wowswarm.agent.backend import InferenceUnavailable, ModelReply
from wowswarm.agent.controller import (
    AgentDecision,
    AgentLimits,
    AgentRunner,
    DecisionError,
    LongTermReflection,
    _event_progress_changes,
    _recent_route_points,
    active_quest_summaries,
    analyze_stuck_episodes,
    compact_dialog,
    diagnose_policy_report,
    parse_decision,
    parse_long_term_reflection,
    policy_fingerprint,
    quest_target_summary,
    summarize_events,
    summarize_situation,
    system_prompt,
)
from wowswarm.agent.memory import AgentMemory, MemoryUpdate, SkillDraft
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.journal import Journal
from wowswarm.client.objects import GAMEOBJECT_TYPE_ID, F, Position, WorldObject
from wowswarm.client.quests import QUEST_LOG_START
from wowswarm.config import ServerSettings
from wowswarm.policy.api import METHODS


class ScriptedBackend:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def complete(self, messages):
        self.requests.append(json.loads(json.dumps(messages)))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response if isinstance(response, ModelReply) else ModelReply(json.dumps(response))


class ClockedBackend(ScriptedBackend):
    def __init__(self, responses, clock, *, step):
        super().__init__(responses)
        self.clock = clock
        self.step = step

    async def complete(self, messages):
        reply = await super().complete(messages)
        self.clock[0] += self.step
        return reply


def offline_client():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.character = SimpleNamespace(name="Kalore")
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player", name="Kalore")
    return client


def test_decision_parser_handles_fences_and_clamps_policy_limits():
    reply = """Thinking first.
```json
{"action":"run_policy","intent":"Travel","plan":["Go"],
 "policy":"async def policy(g):\\n    return 1\\n","timeout":999,
 "memory_updates":[{"kind":"procedural","text":"Walk on a mesh route"}]}
```"""
    decision = parse_decision(reply)
    assert decision.action == "run_policy" and decision.intent == "Travel"
    assert decision.timeout == 120 and len(decision.memory_updates) == 1
    assert parse_decision('{"action":"run_policy","policy":"x","timeout":1}').timeout == 30
    with pytest.raises(DecisionError):
        parse_decision("not json")
    with pytest.raises(DecisionError):
        parse_decision('{"action":"shell"}')
    reuse = parse_decision('{"action":"run_skill","name":"find_npc","params":{"name":"Willem"}}')
    assert reuse.action == "run_skill" and reuse.skill_name == "find_npc"
    filtered = parse_decision(
        '{"action":"run_policy","policy":"async def policy(g): pass",'
        '"memory_updates":[{"kind":"semantic","text":"durable lesson"}]}'
    )
    assert filtered.memory_updates == ()
    with pytest.raises(DecisionError):
        parse_decision(
            '{"action":"run_policy","policy":"async def policy(g): pass",'
            '"save_skill":{"name":"Bad Name","description":"x","parameters":[]}}'
        )


def test_long_term_reflection_parser_only_allows_research_and_saving():
    query = parse_long_term_reflection(
        '{"action":"query_journal","kinds":["chat"],"limit":5}'
    )
    assert query.action == "query_journal"

    reflection = parse_long_term_reflection(
        json.dumps(
            {
                "action": "save_reflection",
                "summary": "The repeated route never reaches the target.",
                "diagnosis": "The route returns to the same field after each move.",
                "next_test": "Move to the nearest unvisited map waypoint instead of repeating.",
                "memory_updates": [
                    {"kind": "semantic", "text": "The north road loops back"},
                    {"kind": "procedural", "text": "Try the east road"},
                    {"kind": "semantic", "text": "overflow"},
                ],
                "strategy": {
                    "intent": "Take the east road",
                    "plan": ["Leave the field"],
                    "expectation": "The target appears",
                },
            }
        ),
        max_memory_updates=2,
    )
    assert isinstance(reflection, LongTermReflection)
    assert reflection.summary == "The repeated route never reaches the target."
    assert reflection.diagnosis == "The route returns to the same field after each move."
    assert reflection.next_test.startswith("Move to the nearest unvisited")
    assert [item.text for item in reflection.memory_updates] == [
        "The north road loops back",
        "Try the east road",
    ]
    assert reflection.strategy["intent"] == "Take the east road"
    placeholders = parse_long_term_reflection(
        json.dumps(
            {
                "action": "save_reflection",
                "summary": "x",
                "memory_updates": [
                    {"kind": "semantic", "text": "durable lesson"},
                    {"kind": "semantic", "text": "Sten Stoutarm stands beside the road."},
                ],
            }
        )
    )
    assert [item.text for item in placeholders.memory_updates] == [
        "Sten Stoutarm stands beside the road."
    ]

    for invalid in (
        '{"action":"run_policy","policy":"async def policy(g): pass"}',
        '{"action":"save_reflection"}',
        '{"action":"save_reflection","summary":"x","strategy":{"plan":"not a list"}}',
        '{"action":"save_reflection","summary":"x","diagnosis":7}',
    ):
        with pytest.raises(DecisionError):
            parse_long_term_reflection(invalid)


def test_summary_keeps_say_verbatim_and_separates_failures():
    events = [
        {"kind": "chat", "chat_type": "say", "message": "Keep this exact sentence"},
        {"kind": "unit_changed", "guid": "0x1"},
        {"kind": "action_failed", "action": "move_to", "reason": "no_path"},
        {"kind": "policy_log", "message": "looking"},
    ]
    summary = summarize_events(events)
    assert summary["say"] == [events[0]]
    assert summary["failed_observations"] == [events[2]]
    assert summary["event_count"] == 4 and summary["counts"]["unit_changed"] == 1


def test_reconnect_quest_log_refresh_is_not_objective_progress():
    reconnect = [
        {"kind": "connected"},
        {"kind": "entered_world"},
        {"kind": "quest_log", "quests": []},
        {"kind": "spellbook", "spells": []},
    ]
    assert _event_progress_changes(reconnect) == []
    assert _event_progress_changes([{"kind": "quest_kill"}]) == ["quest_log"]


def test_recent_route_points_are_bounded_chronological_and_map_scoped():
    events = [
        {"kind": "entered_world", "map": 0, "position": {"x": 0, "y": 0, "z": 0}},
        {"kind": "move_sample", "position": {"x": 3, "y": 0, "z": 0}},
        {"kind": "move_finished", "position": {"x": 20, "y": 0, "z": 0}},
        {"kind": "teleported", "map": 1, "position": {"x": 50, "y": 50, "z": 0}},
        {"kind": "move_finished", "position": {"x": 70, "y": 50, "z": 0}},
    ]

    assert [point["x"] for point in _recent_route_points(events, 0)] == [0.0, 20.0]
    assert [point["x"] for point in _recent_route_points(events, 1)] == [50.0, 70.0]
    assert len(_recent_route_points(events, 1, limit=1)) == 1


def test_policy_diagnosis_explains_observed_failures_without_choosing_a_strategy():
    notes = diagnose_policy_report(
        {
            "result": {"result": "target_not_observed"},
            "progress": {"changed": False},
            "failed_actions": [
                {"action": "loot", "reason": "didnt_kill"},
                {"action": "attack", "reason": "server_rejected"},
            ],
        }
    )
    assert any("not currently visible" in note for note in notes)
    assert any("not dead" in note for note in notes)
    assert any("attack rejection" in note for note in notes)


def test_policy_diagnosis_explains_early_combat_return_and_quest_list_mismatch():
    alive = diagnose_policy_report(
        {
            "result": {"result": "kobold_still_alive"},
            "progress": {"changed": True, "changes": ["combat"]},
        }
    )
    no_corpse = diagnose_policy_report(
        {
            "result": {"result": "failed", "reason": "no_lootable_corpse_observed"},
            "progress": {"changed": True, "changes": ["combat"]},
        }
    )
    quest = diagnose_policy_report(
        {
            "result": {"result": "no_quest_found"},
            "progress": {"changed": False, "changes": []},
        }
    )
    dialog = diagnose_policy_report(
        {
            "result": {"result": "opened", "kind": "quest_details", "quest_id": 783},
            "progress": {"changed": False, "changes": []},
        }
    )
    observed = diagnose_policy_report(
        {
            "result": {"result": "observed", "dialog_kind": "quest_details"},
            "progress": {"changed": False, "changes": []},
        }
    )
    no_new = diagnose_policy_report(
        {
            "result": {"result": "no_new_quest"},
            "progress": {"changed": False, "changes": []},
        }
    )
    not_in_log = diagnose_policy_report(
        {
            "result": None,
            "progress": {"changed": False, "changes": []},
            "failed_actions": [{"action": "complete_quest", "reason": "not_in_log"}],
        }
    )
    timed_out = diagnose_policy_report(
        {
            "reason": "timeout",
            "result": None,
            "progress": {"changed": False, "changes": []},
        }
    )

    assert any("target was still alive" in note for note in alive)
    assert any("No lootable corpse" in note for note in no_corpse)
    assert any("reply['quests']" in note for note in quest)
    assert any("does not accept" in note for note in dialog)
    assert any("observed a quest dialog" in note for note in observed)
    assert any("no new offer" in note for note in no_new)
    assert any("not currently in g.quest_log" in note for note in not_in_log)
    assert any("hit its time limit" in note for note in timed_out)


def test_policy_diagnosis_reconciles_a_reoffered_accepted_quest():
    notes = diagnose_policy_report(
        {
            "result": {
                "result": "opened",
                "kind": "gossip",
                "quests": [{"quest_id": 179, "title": "Dwarven Outfitters"}],
            },
            "progress": {"changed": False, "changes": []},
        },
        active_quest_ids={179, 233},
        active_quests=[
            {
                "quest_id": 179,
                "title": "Dwarven Outfitters",
                "objective_text": "Bring 8 Tough Wolf Meat to Sten Stoutarm.",
                "counts": [0, 0, 0, 0],
                "complete": False,
            },
            {
                "quest_id": 233,
                "title": "Coldridge Valley Mail Delivery",
                "objective_text": "Speak with Talin Keeneye.",
                "counts": [0, 0, 0, 0],
                "complete": False,
            },
        ],
    )

    assert any("already in g.quest_log" in note and "[179]" in note for note in notes)
    assert any("Bring 8 Tough Wolf Meat" in note for note in notes)
    assert any("Speak with Talin Keeneye" in note for note in notes)
    assert any("advance or turn in an active quest" in note for note in notes)
    assert not any("call accept_quest in the same policy" in note for note in notes)


def test_situation_summary_classifies_observed_blockers_without_choosing_a_route():
    client_state = {
        "me": {"map": 0},
        "nearby": [],
        "visible_quest_givers": [],
        "current_quest_offers": [],
    }
    quest = {
        "quest_id": 457,
        "title": "The Balance of Nature",
        "complete": False,
        "objective_text": "Kill the required creatures.",
        "speak_with": [],
        "kill_targets": [{"creature_id": 2032, "count": 5}],
        "item_targets": [],
    }
    map_view = {
        "map": 0,
        "discovered_areas": ["Shadowglen"],
        "zone_map": {
            "name": "Teldrassil",
            "subzone": "Shadowglen",
            "bounds": {"left": 50.0, "right": -50.0, "top": 50.0, "bottom": -50.0},
            "position": {"percent": [50.0, 40.0], "world": {"x": 10.0, "y": 10.0}},
            "visited_points": [],
            "quest_sightings": [],
        },
        "world_map": {"continent": "Kalimdor", "position": {"percent": [40.0, 10.0]}},
    }
    details = {"457": {"details": "They live near the road."}}

    unseen = summarize_situation(
        client_state,
        [quest],
        details,
        map_view,
        [
            {
                "turn": 10,
                "report": {
                    "result": {"result": "target_not_observed"},
                    "progress": {"changed": False, "changes": [], "moved_yards": 0},
                },
            }
        ],
    )
    combat = summarize_situation(
        client_state,
        [quest],
        details,
        map_view,
        [
            {
                "turn": 11,
                "report": {
                    "result": {"result": "failed", "reason": "no_lootable_corpse_observed"},
                    "progress": {"changed": True, "changes": ["combat"], "moved_yards": 0},
                },
            }
        ],
    )
    complete = summarize_situation(
        client_state, [{**quest, "complete": True}], details, map_view, []
    )

    assert unseen["likely_blocker"] == "target_unseen_and_no_search_movement"
    assert unseen["active_quests"][0]["objective_text"] == "Kill the required creatures."
    assert unseen["active_quests"][0]["directions"] == "They live near the road."
    assert unseen["location"]["zone_frame_edges_yards"] == {
        "north_yards": 40.0,
        "south_yards": 60.0,
        "west_yards": 40.0,
        "east_yards": 60.0,
    }
    assert combat["likely_blocker"] == "combat_not_resolved_before_policy_return"
    assert complete["likely_blocker"] == "quest_ready_to_turn_in"


def test_situation_reconciles_dialog_offers_with_active_quests_and_route_evidence():
    map_view = {
        "map": 0,
        "discovered_areas": ["Coldridge Valley"],
        "zone_map": {
            "name": "Dun Morogh",
            "subzone": "Coldridge Valley",
            "bounds": {"left": 50.0, "right": -50.0, "top": 50.0, "bottom": -50.0},
            "position": {"percent": [60.0, 40.0], "world": {"x": 10.0, "y": 10.0}},
            "visited_points": [],
            "quest_sightings": [],
        },
        "world_map": {"continent": "Eastern Kingdoms", "position": {"percent": [40.0, 10.0]}},
        "minimap": {
            "recent_waypoints": [
                {"yards": 32.5, "bearing": "south", "position": {"x": 0.0, "y": 0.0, "z": 1.0}}
            ]
        },
    }
    client_state = {
        "me": {"map": 0},
        "nearby": [],
        "visible_quest_givers": [
            {
                "name": "Sten Stoutarm",
                "distance": 1.0,
                "quest_marker": "gray_question_mark",
                "quest_status": "incomplete",
            }
        ],
        "current_quest_offers": [],
        "dialog": {
            "kind": "gossip",
            "guid": 1,
            "quests": [{"quest_id": 179, "title": "Dwarven Outfitters"}],
        },
        "quest_log": {
            "179": {"counts": [0, 2, 0, 0], "complete": False},
            "233": {"counts": [0, 0, 0, 0], "complete": False},
        },
        "quest_targets": {
            "179": {
                "objective_text": "Bring 8 Chunks of Boar Meat.",
                "objective_lines": ["Chunks of Boar Meat: 0/8"],
                "speak_with": [],
                "kill_targets": [],
                "item_targets": [{"item_id": 769, "count": 8}],
            },
            "233": {
                "objective_text": "Deliver the mail to Talin Keeneye.",
                "objective_lines": ["Speak with Talin Keeneye."],
                "speak_with": ["Talin Keeneye"],
                "kill_targets": [],
                "item_targets": [],
            },
        },
        "quests": {
            "179": {"title": "Dwarven Outfitters"},
            "233": {"title": "Coldridge Valley Mail Delivery"},
        },
    }
    active = active_quest_summaries(client_state)
    situation = summarize_situation(
        client_state,
        active,
        {},
        map_view,
        [
            {
                "turn": 15,
                "report": {
                    "result": {
                        "result": "opened",
                        "kind": "gossip",
                        "quests": [{"quest_id": 179}],
                    },
                    "progress": {"changed": False, "changes": [], "moved_yards": 0},
                },
            }
        ],
    )

    assert active[0]["counts"] == [0, 2, 0, 0]
    assert active[0]["objective_lines"] == ["Chunks of Boar Meat: 0/8"]
    assert situation["active_quests"][0]["counts"] == [0, 2, 0, 0]
    assert situation["last_attempt"]["offered_already_accepted_quest_ids"] == [179]
    assert situation["last_attempt"]["offered_new_quest_ids"] == []
    assert situation["recent_route_waypoints"][0]["bearing"] == "south"
    assert situation["likely_blocker"] == "dialogue_only_offered_already_accepted_quests"

    fresh_state = {
        **client_state,
        "visible_quest_givers": [
            {
                "name": "Marshal McBride",
                "distance": 1.0,
                "quest_marker": "yellow_exclamation",
                "quest_status": "available",
            }
        ],
        "current_quest_offers": [7],
        "dialog": {
            "kind": "gossip",
            "guid": 2,
            "quests": [{"quest_id": 7, "title": "Kobold Camp Cleanup"}],
        },
        "quest_log": {},
        "quest_targets": {},
        "quests": {"7": {"title": "Kobold Camp Cleanup"}},
    }
    fresh = summarize_situation(
        fresh_state,
        [],
        {},
        map_view,
        [
            {
                "turn": 16,
                "report": {
                    "result": {"result": "no_new_quests"},
                    "progress": {"changed": False, "changes": []},
                },
            }
        ],
    )
    assert fresh["last_attempt"]["offered_new_quest_ids"] == [7]
    assert fresh["available_quest_givers"] == ["Marshal McBride"]
    assert fresh["likely_blocker"] == "dialogue_offer_not_handled"

    quiet_state = {
        **fresh_state,
        "visible_quest_givers": [],
        "current_quest_offers": [],
        "dialog": None,
    }
    quiet = summarize_situation(quiet_state, [], {}, map_view, [])
    assert quiet["likely_blocker"] == "no_active_quest_or_visible_giver"


def test_runner_tells_the_model_not_to_reaccept_quests_already_in_the_log(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 7
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[7] = {
            "quest_id": 7,
            "quest_method": 2,
            "title": "Kobold Camp Cleanup",
            "objective_text": "Kill 10 Kobold Vermin.",
            "objectives": [
                {
                    "creature_id": 6,
                    "kill_count": 10,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
            "objective_texts": [""],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Accept quest from Deputy Willem",
                    "policy": "async def policy(g):\n    return 'no progress'\n",
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete a quest",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )

        result = await runner.run(max_model_calls=2)

        assert result.reason == "model_finished"
        context = json.loads(backend.requests[1][1]["content"])
        system = backend.requests[1][0]["content"]
        assert "host_feedback" not in context
        feedback = json.loads(
            system.split("CURRENT HOST FEEDBACK (highest priority for this decision):\n", 1)[
                1
            ].split("\nCorrect the reported error", 1)[0]
        )
        assert feedback["active_quest_ids_in_log"] == [7]
        assert "already accepted" in feedback["quest_state_note"]
        assert feedback["active_quest_objectives"][0]["objective_text"] == (
            "Kill 10 Kobold Vermin."
        )
        memory.close()

    asyncio.run(scenario())


def test_event_summary_compacts_large_quest_and_dialog_payloads():
    events = [
        {
            "kind": "quest_info",
            "quest_id": 783,
            "title": "A Threat Within",
            "objective_text": "Speak with Marshal McBride.",
            "details": "x" * 10_000,
            "objectives": [{"creature_id": 6, "kill_count": 10}],
        },
        {
            "kind": "dialog",
            "dialog": {
                "kind": "gossip",
                "guid": 123,
                "texts": ["y" * 10_000],
                "quests": [{"quest_id": 783, "title": "A Threat Within"}],
            },
        },
        {"kind": "chat", "chat_type": "say", "message": "keep this sentence verbatim"},
    ]
    summary = summarize_events(events)

    assert summary["say"][0]["message"] == "keep this sentence verbatim"
    quest = summary["notable_events"][0]
    assert quest["quest_id"] == 783 and len(quest["details"]) <= 160
    assert "objectives" not in quest
    dialog = summary["notable_events"][1]
    assert dialog["dialog_kind"] == "gossip" and dialog["quest_ids"] == [783]
    assert "texts" not in dialog
    assert len(json.dumps(summary)) < 2_000


def test_context_dialog_keeps_options_and_quests_without_large_texts():
    compact = compact_dialog(
        {
            "kind": "gossip",
            "guid": 42,
            "texts": ["x" * 10_000],
            "options": [{"id": 0, "message": "m" * 1_000, "coded": False}],
            "quests": [{"quest_id": 783, "title": "A Threat Within", "level": 1}],
        }
    )
    assert compact["kind"] == "gossip" and "texts" not in compact
    assert len(compact["options"][0]["message"]) <= 160
    assert compact["quests"] == [{"quest_id": 783, "title": "A Threat Within", "level": 1}]


def test_system_prompt_is_generated_from_the_actual_policy_surface():
    prompt = system_prompt()
    for method in METHODS:
        assert f"g.{method}(" in prompt or f"g.{method}" in prompt
    assert "- sync g.journal(kinds=None, since=None, until=None)" in prompt
    assert "- async g.talk_to(guid: 'int') -> 'dict'" in prompt
    assert "(self," not in prompt
    assert "visible_quest_givers" in prompt
    assert "yellow_exclamation" in prompt
    assert "stuck_analysis" in prompt
    assert 'g.me["spellbook"]' in prompt
    assert "No hidden planner selects abilities" in prompt
    assert 'g.attack returns "started" immediately' in prompt
    assert "A policy runs while no model is present" in prompt
    assert "Marshal McBride" not in prompt
    assert "Young Wolf" not in prompt
    assert "Do not use random numbers" in prompt
    assert "POLICY TEMPLATES" in prompt and "g.quest_targets" in prompt


def test_model_receives_optional_minimap_alongside_structured_discovery(tmp_path):
    import base64
    import io

    from PIL import Image

    async def scenario():
        client = offline_client()
        client.objects.get(1).fields[F.PLAYER_EXPLORED_ZONES_1] = 1 << 3
        backend = ScriptedBackend([{"action": "finish"}])
        backend.map_image = True
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        try:
            await AgentRunner(client, backend, memory, goal="Explore").run(max_model_calls=1)
        finally:
            memory.close()
        text, image = backend.requests[0][1]["content"]
        context = json.JSONDecoder().raw_decode(text["text"])[0]
        assert context["client_state"]["spatial"]["explored_area_flags"] == [3]
        prefix, payload = image["image_url"]["url"].split(",", 1)
        assert prefix == "data:image/png;base64"
        with Image.open(io.BytesIO(base64.b64decode(payload))) as minimap:
            assert minimap.size == (384, 384)
            assert minimap.getpixel((192, 192)) == (241, 250, 255)

    asyncio.run(scenario())


def test_model_context_compacts_world_data_and_refreshes_accepted_quest_objectives(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.name = "Kalore"
        me.fields.update(
            {
                QUEST_LOG_START: 783,
                QUEST_LOG_START + 1: 0,
                QUEST_LOG_START + 2: 0,
            }
        )
        willem = WorldObject(
            2,
            "creature",
            fields={
                F.OBJECT_ENTRY: 823,
                F.UNIT_LEVEL: 18,
                F.UNIT_HEALTH: 100,
                F.UNIT_MAXHEALTH: 100,
                F.UNIT_POWER1: 50,
                F.UNIT_NPC_FLAGS: 2,
            },
            position=Position(5, 0, 0),
            name="Deputy Willem",
        )
        client.objects.objects[2] = willem
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Complete a quest",
        )
        queried = []

        async def quest_info(quest):
            queried.append(quest)
            return {
                "result": "read",
                "quest_id": quest,
                "title": "A Threat Within",
                "objective_text": "Speak with Marshal McBride.",
                "details": "Speak with my superior, Marshal McBride, in the abbey.",
                "end_text": "",
                "objectives": [{"creature_id": 0, "required_item_id": 0}],
                "objective_texts": ["", "", "", ""],
            }

        runner.api.quest_info = quest_info
        state = await runner._client_state()
        assert queried == [783]
        assert state["quests"][783]["objective_text"] == "Speak with Marshal McBride."
        assert "abbey" in state["quests"][783]["details"]
        assert state["quest_targets"][783]["speak_with"] == ["Marshal McBride"]
        assert state["visible_quest_givers"][0]["name"] == "Deputy Willem"
        nearby = state["nearby"][0]
        assert nearby["health"] == 100 and nearby["npc_flags"] == 2
        assert "mana" not in nearby and "faction_template" not in nearby
        memory.close()

    asyncio.run(scenario())


def test_context_recomputes_completion_after_quest_info_fetch(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 7
        me.fields[QUEST_LOG_START + 1] = 10

        async def quest_info(quest_id):
            assert quest_id == 7
            info = {
                "quest_id": 7,
                "quest_method": 2,
                "title": "Kobold Camp Cleanup",
                "objective_text": "Kill 10 Kobold Vermin, then return to Marshal McBride.",
                "objectives": [
                    {
                        "creature_id": 6,
                        "kill_count": 10,
                        "required_item_id": 0,
                        "required_item_count": 0,
                    }
                ],
                "objective_texts": ["", "", "", ""],
            }
            client.quests[7] = info
            return {"result": "read", **info}

        client.quest_info = quest_info
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend([{"action": "finish", "summary": "stopped"}])
        runner = AgentRunner(client, backend, memory, goal="Quest")

        await runner.run(max_model_calls=1)

        _system, user = backend.requests[0]
        context = json.loads(user["content"])
        assert context["active_quests"][0]["complete"] is True
        assert context["active_quests"][0]["speak_with"] == ["Marshal McBride"]
        assert context["client_state"]["quest_log"]["7"]["complete"] is True
        memory.close()

    asyncio.run(scenario())


def test_model_context_queries_visible_quest_givers_and_exposes_markers(tmp_path):
    async def scenario():
        client = offline_client()
        client.conn = object()
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            fields={F.UNIT_NPC_FLAGS: 2},
            position=Position(5, 0, 0),
            name="Deputy Willem",
        )
        client.objects.objects[3] = WorldObject(
            3,
            "gameobject",
            fields={GAMEOBJECT_TYPE_ID: 2},
            position=Position(6, 0, 0),
            name="Quest Poster",
        )
        client.objects.objects[4] = WorldObject(
            4,
            "creature",
            fields={F.UNIT_NPC_FLAGS: 0},
            position=Position(7, 0, 0),
            name="Wolf",
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Find quests")
        queried = []
        statuses = {
            "Deputy Willem": ("available", "yellow_exclamation"),
            "Quest Poster": ("reward2", "yellow_question_mark"),
        }

        async def quest_status(observation):
            queried.append(observation["name"])
            status, marker = statuses[observation["name"]]
            return {"result": "read", "status": status, "marker": marker}

        runner.api.quest_status = quest_status
        state = await runner._client_state()

        assert set(queried) == {"Deputy Willem", "Quest Poster"}
        givers = {unit["name"]: unit for unit in state["visible_quest_givers"]}
        assert givers["Deputy Willem"]["quest_marker"] == "yellow_exclamation"
        assert givers["Quest Poster"]["quest_status"] == "reward2"
        nearby = {unit["name"]: unit for unit in state["nearby"]}
        assert nearby["Deputy Willem"]["quest_marker"] == "yellow_exclamation"
        assert nearby["Quest Poster"]["quest_marker"] == "yellow_question_mark"
        assert "Wolf" not in givers
        memory.close()

    asyncio.run(scenario())


def test_model_context_does_not_query_quest_givers_when_client_is_offline(tmp_path):
    async def scenario():
        client = offline_client()
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            fields={F.UNIT_NPC_FLAGS: 2},
            position=Position(5, 0, 0),
            name="Deputy Willem",
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Find quests")
        calls = []

        async def quest_status(observation):
            calls.append(observation)
            return {"result": "read", "status": "available", "marker": "yellow_exclamation"}

        runner.api.quest_status = quest_status
        state = await runner._client_state()

        assert calls == []
        assert state["visible_quest_givers"][0]["name"] == "Deputy Willem"
        assert "quest_marker" not in state["visible_quest_givers"][0]
        memory.close()

    asyncio.run(scenario())


def test_model_context_reuses_cached_quest_text_and_omits_unrelated_quests(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 783
        client.quests[783] = {
            "quest_id": 783,
            "quest_method": 2,
            "title": "A Threat Within",
            "objective_text": "Speak with Marshal McBride.",
            "details": "Speak with Marshal McBride inside the abbey.",
            "end_text": "",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
            "objective_texts": ["", "", "", ""],
            "rewards": [{"item": 1, "item_count": 1}],
        }
        client.quests[999] = {"quest_id": 999, "title": "Old irrelevant quest"}
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        queried = []

        async def quest_info(quest_id):
            queried.append(quest_id)
            raise AssertionError("cached full quest text should be reused")

        runner.api.quest_info = quest_info
        state = await runner._client_state()

        assert queried == [] and set(state["quests"]) == {783}
        assert state["quests"][783]["objective_text"] == "Speak with Marshal McBride."
        assert state["quests"][783]["details"].endswith("inside the abbey.")
        assert "rewards" not in state["quests"][783]
        assert state["quest_targets"][783]["speak_with"] == ["Marshal McBride"]
        memory.close()

    asyncio.run(scenario())


def test_model_context_recovers_initial_position_from_the_clients_own_journal(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 1
        client.position = Position(10391.0, 826.0, 1318.0)
        journal_path = tmp_path / "journal.jsonl"
        journal = Journal(journal_path)
        journal.record(
            "entered_world",
            character="Kalore",
            map=1,
            position={"x": 10311.3, "y": 831.46, "z": 1326.41, "o": 5.48},
        )
        giver_guid = 0xF13000081F00B47D
        journal.record("questgiver_status", guid=giver_guid, status="available")
        journal.record(
            "identified",
            guid=f"0x{giver_guid:016X}",
            type="creature",
            name="Conservator Ilthalaine",
        )
        journal.record(
            "appeared",
            guid=f"0x{giver_guid:016X}",
            type="creature",
            entry=2079,
            position={"x": 10328.9, "y": 826.05, "z": 1326.46, "o": 2.63},
            distance=7.4,
        )
        journal.close()
        client.journal = Journal(journal_path)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Explore")

        context, _, _, _ = await runner._context()
        client.position = Position(10000.0, 800.0, 1300.0)
        await runner._context()

        expected = {"map": 1, "x": 10311.3, "y": 831.46, "z": 1326.41}
        expected_giver = {
            "map": 1,
            "name": "Conservator Ilthalaine",
            "x": 10328.9,
            "y": 826.05,
            "z": 1326.46,
            "available": True,
        }
        assert context["initial_position"] == expected
        assert context["last_quest_giver"] == expected_giver
        assert memory.initial_position == expected
        assert memory.last_quest_giver == expected_giver
        assert "context.initial_position" in system_prompt()
        memory.close()

    asyncio.run(scenario())


def test_model_receives_accepted_quest_observations(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 783
        client.quests[783] = {
            "quest_id": 783,
            "quest_method": 2,
            "title": "A Threat Within",
            "objective_text": "Speak with Marshal McBride.",
            "details": "Speak with Marshal McBride in the abbey.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
            "objective_texts": ["", "", "", ""],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend([{"action": "finish", "summary": "done"}])
        runner = AgentRunner(client, backend, memory, goal="Quest")

        await runner.run(max_model_calls=1)

        context = json.loads(backend.requests[0][1]["content"])
        assert context["active_quests"] == [
            {
                "quest_id": 783,
                "title": "A Threat Within",
                "objective_text": "Speak with Marshal McBride.",
                "objective_lines": [],
                "counts": [0, 0, 0, 0],
                "complete": False,
                "speak_with": ["Marshal McBride"],
                "kill_targets": [],
                "item_targets": [],
            }
        ]
        system = backend.requests[0][0]["content"]
        assert "ACCEPTED QUESTS" in system
        assert "Quest 783 A Threat Within: Speak with Marshal McBride." in system
        memory.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("quest_state", ["none", "available", "active", "completed"])
@pytest.mark.parametrize(("action", "argument"), [("attack", 2), ("cast", 168)])
def test_combat_policy_execution_is_independent_of_quest_state(
    tmp_path, quest_state, action, argument
):
    async def scenario():
        client = offline_client()
        if quest_state == "available":
            client.objects.objects[3] = WorldObject(
                3,
                "creature",
                fields={F.UNIT_NPC_FLAGS: 2},
                position=Position(5, 0, 0),
                name="Nearby giver",
            )
            client.questgiver_statuses[3] = "available"
        if quest_state in ("active", "completed"):
            fields = client.objects.get(1).fields
            fields[QUEST_LOG_START] = 783
            fields[QUEST_LOG_START + 1] = (1 << 24) if quest_state == "completed" else 0
            client.quests[783] = {
                "quest_id": 783,
                "quest_method": 2,
                "title": "A Threat Within",
                "objective_text": "Speak with Marshal McBride.",
                "objectives": [],
            }
        calls = []

        async def game_action(value):
            calls.append(value)
            return {"result": "started" if action == "attack" else "launched"}

        setattr(client, action, game_action)
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Respond to an incoming attack",
                    "policy": f"async def policy(g):\n    return await g.{action}({argument})\n",
                }
            ]
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        try:
            result = await AgentRunner(client, backend, memory, goal="Stay alive").run(
                max_model_calls=1
            )
            assert result.policy_runs == 1
            assert calls == [argument]
        finally:
            memory.close()

    asyncio.run(scenario())


def test_finish_is_rejected_before_the_stated_goal_level(tmp_path):
    async def scenario():
        client = offline_client()
        client.objects.get(1).fields[F.UNIT_LEVEL] = 3
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {"action": "finish", "summary": "I am done"},
                {"action": "finish", "summary": "Still done"},
            ]
        )
        runner = AgentRunner(
            client, backend, memory, goal="Reach level 20 and complete the Deadmines."
        )

        result = await runner.run(max_model_calls=2)

        assert result.reason == "max_model_calls"
        rejected = client.journal.query(["finish_rejected"])
        assert len(rejected) == 2
        assert rejected[0]["observed_level"] == 3 and rejected[0]["required_level"] == 20
        assert "finish rejected: the goal requires level 20" in memory.last_model_error
        second_system = backend.requests[1][0]["content"]
        assert "finish rejected: the goal requires level 20" in second_system
        memory.close()

    asyncio.run(scenario())


def test_transient_missing_world_does_not_end_the_agent_loop(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([{"action": "finish", "summary": "done"}]),
            memory,
            goal="Explore",
            limits=AgentLimits(inference_retry_initial=0.001, inference_retry_max=0.001),
        )
        original_context = runner._context
        calls = 0

        async def flaky_context():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("the client has no character in the world")
            return await original_context()

        runner._context = flaky_context

        result = await runner.run(max_model_calls=1)

        assert result.reason == "model_finished"
        assert calls == 2
        waiting = client.journal.query(["agent_waiting_for_world"])
        assert len(waiting) == 1
        assert "no character in the world" in waiting[0]["error"]
        memory.close()

    asyncio.run(scenario())


def test_no_visible_quest_giver_suggests_the_remembered_starting_position(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 1
        client.position = Position(10391.0, 826.0, 1318.0)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.remember_initial_position({"map": 1, "x": 10311.3, "y": 831.46, "z": 1326.41})
        backend = ScriptedBackend([{"action": "finish", "summary": "stopped"}])
        runner = AgentRunner(client, backend, memory, goal="Explore")

        await runner.run(max_model_calls=1)

        system = backend.requests[0][0]["content"]
        assert "NO QUEST GIVER VISIBLE" in system
        assert "If seeking a quest, the observed starting position is at " in system
        assert "(10311.3, 831.46, 1326.41)" in system
        memory.close()

    asyncio.run(scenario())


def test_no_visible_quest_giver_prefers_the_last_observed_giver(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 1
        client.position = Position(10391.0, 826.0, 1318.0)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.remember_initial_position({"map": 1, "x": 10311.3, "y": 831.46, "z": 1326.41})
        memory.remember_quest_giver(
            {
                "map": 1,
                "name": "Conservator Ilthalaine",
                "x": 10328.9,
                "y": 826.05,
                "z": 1326.46,
                "available": True,
            }
        )
        backend = ScriptedBackend([{"action": "finish", "summary": "stopped"}])
        runner = AgentRunner(client, backend, memory, goal="Explore")

        await runner.run(max_model_calls=1)

        system = backend.requests[0][0]["content"]
        assert "Conservator Ilthalaine" in system
        assert "(10328.9, 826.05, 1326.46)" in system
        memory.close()

    asyncio.run(scenario())


def test_visible_available_quest_giver_is_called_out_to_the_model(tmp_path):
    async def scenario():
        client = offline_client()
        client.conn = object()
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            fields={F.UNIT_NPC_FLAGS: 2},
            position=Position(5, 0, 0),
            name="Deputy Willem",
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend([{"action": "finish", "summary": "stopped"}])
        runner = AgentRunner(client, backend, memory, goal="Find quests")

        async def quest_status(observation):
            return {"result": "read", "status": "available", "marker": "yellow_exclamation"}

        runner.api.quest_status = quest_status
        await runner.run(max_model_calls=1)

        system = backend.requests[0][0]["content"]
        assert "AVAILABLE QUEST GIVER:" in system
        assert "Deputy Willem is visible with yellow_exclamation" in system
        assert "may offer a quest" in system
        memory.close()

    asyncio.run(scenario())


def test_stale_visibility_at_a_remembered_giver_triggers_one_relog(tmp_path):
    async def scenario():
        client = offline_client()
        client.conn = object()
        client.map_id = 1
        client.position = Position(10328.9, 826.05, 1326.38)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.remember_quest_giver(
            {
                "map": 1,
                "name": "Conservator Ilthalaine",
                "x": 10328.9,
                "y": 826.05,
                "z": 1326.46,
                "available": True,
            }
        )
        for _ in range(2):
            memory.record_episode(
                summary={},
                report={
                    "reason": "finished",
                    "progress": {"changed": False, "changes": [], "moved_yards": 0.0},
                },
                policy_fingerprint="wait",
            )
        calls = []

        async def reconnect():
            calls.append(1)

        client.reconnect = reconnect
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Explore")

        assert await runner._refresh_visibility_if_needed() is True
        assert await runner._refresh_visibility_if_needed() is False
        assert calls == [1]
        assert client.journal.query(["visibility_refresh"])
        memory.close()

    asyncio.run(scenario())


def test_model_context_bounds_old_episode_and_memory_payloads(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.record_episode(
            summary={
                "event_count": 500,
                "counts": {"quest_info": 500},
                "say": [{"message": "old"}],
                "notable_events": [
                    {"kind": "quest_info", "details": "x" * 10_000} for _ in range(40)
                ],
            },
            report={
                "reason": "finished",
                "error": "E" * 2_000,
                "result": "y" * 10_000,
                "logs": ["z" * 10_000],
                "progress": {"changed": False, "changes": [], "moved_yards": 0.0},
            },
            policy_fingerprint="old",
            intent="i" * 2_000,
        )
        for index in range(20):
            memory.add_memories([MemoryUpdate("semantic", f"lesson {index} " + "m" * 2_000)])
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")

        context, _, _, _ = await runner._context()
        encoded = json.dumps(context)

        assert len(encoded) < 20_000
        assert "x" * 1_000 not in encoded
        assert "summary" not in context["recent_episodes"][0]
        assert len(context["memories"]) == runner.limits.memory_context
        assert all(len(item["text"]) <= runner.limits.memory_chars for item in context["memories"])
        episode = context["recent_episodes"][0]
        assert len(episode["intent"]) <= 200
        assert len(episode["report"]["result"]) <= 500
        assert len(episode["report"]["error"]) <= 800
        assert episode["observation"]["event_count"] == 500
        memory.close()

    asyncio.run(scenario())


def test_model_context_waits_for_the_client_object_to_return_after_a_map_change(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.objects.pop(1)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Continue after entering the instance",
        )

        task = asyncio.create_task(runner._client_state())
        await asyncio.sleep(0.05)
        assert not task.done()
        client.objects.objects[1] = me
        state = await asyncio.wait_for(task, 1)
        assert state["me"]["guid"] == "0x0000000000000001"
        memory.close()

    asyncio.run(scenario())


def test_runner_exposes_goal_strategy_and_final_policy_report_for_observation(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Travel to the tower",
                    "plan": ["Walk north", "Report arrival"],
                    "expectation": "The client reaches the tower",
                    "policy": "async def policy(g):\n    return {'result': 'arrived'}\n",
                },
                {"action": "finish", "summary": "Observed the tower"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Inspect the tower",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )

        result = await runner.run(max_model_calls=2)

        assert result.reason == "model_finished"
        activity = client.agent_status
        assert activity["goal"] == "Inspect the tower"
        assert activity["phase"] == "finished"
        assert activity["turn"] == 1
        assert activity["strategy"] == {
            "intent": "Travel to the tower",
            "plan": ["Walk north", "Report arrival"],
            "expectation": "The client reaches the tower",
        }
        assert activity["decision"] == {
            "action": "finish",
            "intent": "",
            "summary": "Observed the tower",
            "skill": "",
        }
        assert activity["last_report"]["reason"] == "finished"
        assert activity["last_report"]["result"] == '{"result":"arrived"}'
        memory.close()

    asyncio.run(scenario())


def test_runner_periodically_reflects_with_expanded_history_and_retains_memories(tmp_path):
    async def scenario():
        client = offline_client()
        client.journal.record("chat", chat_type="say", message="still stuck near the field")
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        for index in range(18):
            progressed = index >= 12
            memory.record_episode(
                summary={"event_count": index + 1, "counts": {"chat": index}},
                report={
                    "reason": "finished",
                    "result": {"result": "arrived" if progressed else "no_path"},
                    "progress": {
                        "changed": progressed,
                        "changes": ["position"] if progressed else [],
                        "moved_yards": 10.0 if progressed else 0.0,
                    },
                },
                policy=f"async def policy(g):\n    return {index}\n",
                policy_fingerprint=f"fingerprint-{index:02d}",
                intent=f"Old intent {index}",
            )
        memory.add_memories(
            [MemoryUpdate("semantic", f"recent lesson {index}") for index in range(18)]
        )
        memory.add_long_term_memories(
            [MemoryUpdate("semantic", "Earlier durable lesson")]
        )
        now = [1000.0]
        backend = ClockedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "First action",
                    "policy": "async def policy(g):\n    return {'result':'ok'}\n",
                },
                {
                    "action": "query_journal",
                    "kinds": ["chat"],
                    "limit": 10,
                    "reason": "check what was said while looping",
                },
                {
                    "action": "save_reflection",
                    "summary": "Stop repeating the field route and try the east road.",
                    "diagnosis": "The repeated route stays inside the already-visited field.",
                    "next_test": "Move to an unvisited map waypoint and re-check sightings.",
                    "memory_updates": [
                        {"kind": "semantic", "text": "The north road loops back"}
                    ],
                    "strategy": {
                        "intent": "Take the east road",
                        "plan": ["Leave the field", "Follow the east road"],
                        "expectation": "A new quest giver appears",
                    },
                },
                {"action": "finish", "summary": "done"},
            ],
            now,
            step=301.0,
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete a quest",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
                episode_context=2,
                memory_context=2,
                long_term_memory_context=1,
                long_term_reasoning_interval=300.0,
                long_term_reasoning_max_turns=3,
                long_term_reasoning_episodes=12,
                long_term_reasoning_memories=6,
                long_term_reasoning_long_term_memories=4,
                long_term_reasoning_journal_lookback=120.0,
            ),
            clock=lambda: now[0],
        )

        result = await runner.run(max_model_calls=4)

        assert result.reason == "model_finished"
        assert result.model_calls == 3
        assert result.policy_runs == 1 and result.reflections == 1
        reflection_request = backend.requests[1]
        assert "long-term reasoning" in reflection_request[0]["content"]
        assert "next_test" in reflection_request[0]["content"]
        reflection_context = json.loads(reflection_request[1]["content"])
        assert reflection_context["mode"] == "long_term_reasoning"
        assert "current_state" in reflection_context and "client_state" not in reflection_context
        assert "situation" in reflection_context
        assert "active_quests" not in reflection_context
        assert "strategy" not in reflection_context
        assert "previous_reflections" not in reflection_context
        assert len(reflection_context["episode_history"]) == 12
        assert len(reflection_context["memories"]) == 6
        assert len(reflection_context["long_term_memories"]) == 1
        assert reflection_context["history_summary"]["episode_count"] == 12
        assert reflection_context["history_summary"]["episodes_without_progress"] == 6
        assert reflection_context["history_summary"]["episodes_with_progress"] == 6
        assert {"zone_map", "world_map", "minimap"} <= set(reflection_context["map_view"])
        assert "recent_waypoints" not in reflection_context["map_view"]["minimap"]
        assert "last_attempt" in reflection_context["situation"]
        assert "observed_feedback" in reflection_context
        assert memory.journal_cursor < reflection_context["observations"]["until"]

        tool_result = json.loads(backend.requests[2][-1]["content"])
        assert "still stuck near the field" in json.dumps(tool_result)
        assert memory.recent_reflections()[0]["summary"] == (
            "Stop repeating the field route and try the east road."
        )
        assert memory.recent_reflections()[0]["diagnosis"] == (
            "The repeated route stays inside the already-visited field."
        )
        assert memory.recent_reflections()[0]["next_test"] == (
            "Move to an unvisited map waypoint and re-check sightings."
        )
        assert memory.recent_reflections()[0]["model_turns"] == 2
        assert memory.recent_reflections()[0]["strategy_updated"] is True
        assert memory.recent_reflections()[0]["duration_seconds"] >= 0.0
        assert memory.recent_reflections()[0]["context_stats"]["context_chars"] > 0
        assert memory.recent_reflections()[0]["context_stats"]["section_chars"][
            "situation"
        ] > 0
        assert memory.strategy == {
            "intent": "Take the east road",
            "plan": ["Leave the field", "Follow the east road"],
            "expectation": "A new quest giver appears",
        }
        assert "The north road loops back" in {
            item["text"] for item in memory.long_term_memories()
        }
        reflected = client.journal.query(["long_term_reasoning"])
        assert len(reflected) == 1
        assert reflected[0]["diagnosis"] == (
            "The repeated route stays inside the already-visited field."
        )
        assert reflected[0]["next_test"] == (
            "Move to an unvisited map waypoint and re-check sightings."
        )
        next_context = json.loads(backend.requests[3][1]["content"])
        assert next_context["strategy"]["intent"] == "Take the east road"
        assert next_context["long_term_memories"][0]["text"] == "The north road loops back"
        assert "map_view" in next_context
        assert next_context["last_reflection"]["turns_ago"] == 0
        assert next_context["last_reflection"]["next_test"] == (
            "Move to an unvisited map waypoint and re-check sightings."
        )
        assert "last_reflection" in backend.requests[3][0]["content"]
        assert "already-visited field" in backend.requests[3][0]["content"]
        system = backend.requests[3][0]["content"]
        feedback = json.loads(
            system.split("CURRENT HOST FEEDBACK (highest priority for this decision):\n", 1)[
                1
            ].split("\nCorrect the reported error", 1)[0]
        )
        assert feedback["reflection_followup"]["next_test"] == (
            "Move to an unvisited map waypoint and re-check sightings."
        )
        assert client.agent_status["reasoning"][-1]["next_test"] == (
            "Move to an unvisited map waypoint and re-check sightings."
        )
        memory.close()

    asyncio.run(scenario())


def test_runner_attaches_minimap_zone_and_world_images_to_reflection(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr(
            "wowswarm.agent.controller.minimap_url",
            lambda _state, data_dir=None: "data:image/png;base64,bWluaQ==",
        )
        monkeypatch.setattr(
            "wowswarm.agent.controller.zone_map_url",
            lambda _state, route=None, data_dir=None: "data:image/png;base64,em9uZQ==",
        )
        monkeypatch.setattr(
            "wowswarm.agent.controller.world_map_url",
            lambda _state, route=None, data_dir=None: "data:image/png;base64,d29ybGQ=",
        )
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        now = [0.0]
        backend = ClockedBackend(
            [
                {
                    "action": "run_policy",
                    "policy": "async def policy(g):\n    return 'ok'\n",
                },
                {"action": "save_reflection", "summary": "Try a new area"},
                {"action": "finish", "summary": "done"},
            ],
            now,
            step=301.0,
        )
        backend.map_image = True
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete a quest",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
                long_term_reasoning_interval=300.0,
            ),
            clock=lambda: now[0],
        )

        result = await runner.run(max_model_calls=3)

        assert result.reason == "model_finished" and result.reflections == 1
        content = backend.requests[1][1]["content"]
        assert isinstance(content, list) and len(content) == 4
        text = content[0]["text"]
        assert "minimap" in text and "zone_map" in text and "world_map" in text
        assert [part["image_url"]["url"] for part in content[1:]] == [
            "data:image/png;base64,bWluaQ==",
            "data:image/png;base64,em9uZQ==",
            "data:image/png;base64,d29ybGQ=",
        ]
        context = json.JSONDecoder().raw_decode(text)[0]
        assert context["map_view"]["zone_map"] is not None
        memory.close()

    asyncio.run(scenario())


def test_rejected_long_term_reasoning_is_logged_and_play_continues(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        now = [0.0]
        backend = ClockedBackend(
            [
                {
                    "action": "run_policy",
                    "policy": "async def policy(g):\n    return 'ok'\n",
                },
                {"action": "finish", "summary": "reflection cannot finish play"},
                {"action": "finish", "summary": "done"},
            ],
            now,
            step=301.0,
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete a quest",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
                long_term_reasoning_interval=300.0,
            ),
            clock=lambda: now[0],
        )

        result = await runner.run(max_model_calls=3)

        assert result.reason == "model_finished"
        assert result.model_calls == 3 and result.policy_runs == 1
        assert result.reflections == 0 and memory.recent_reflections() == []
        rejected = client.journal.query(["long_term_reasoning_rejected"])
        assert len(rejected) == 1 and "save_reflection" in rejected[0]["reason"]
        memory.close()

    asyncio.run(scenario())


def test_quest_target_summary_reads_delivery_and_kill_objectives():
    delivery = {
        "objective_text": "Speak with Marshal McBride.",
        "objective_texts": ["", "", "", ""],
        "objectives": [
            {"creature_id": 0, "kill_count": 0, "required_item_id": 0, "required_item_count": 0}
        ],
    }
    hunt = {
        "objective_text": "Kill 10 Kobold Vermin, then return to Marshal McBride.",
        "objective_texts": ["Kobold Vermin slain: 0/10", "", "", ""],
        "objectives": [
            {"creature_id": 6, "kill_count": 10, "required_item_id": 0, "required_item_count": 0}
        ],
    }
    assert quest_target_summary(delivery)["speak_with"] == ["Marshal McBride"]
    assert quest_target_summary(delivery)["kill_creature_ids"] == []
    assert quest_target_summary(hunt)["speak_with"] == ["Marshal McBride"]
    assert quest_target_summary(hunt)["kill_creature_ids"] == [6]
    assert quest_target_summary(hunt)["kill_targets"] == [{"creature_id": 6, "count": 10}]
    assert quest_target_summary(hunt)["objective_lines"] == ["Kobold Vermin slain: 0/10"]
    delivery_quest = {"objective_text": "Deliver the stack of letters to Talin Keeneye."}
    assert quest_target_summary(delivery_quest)["speak_with"] == ["Talin Keeneye"]


def test_stuck_analysis_detects_repeated_failures_and_resets_after_progress():
    def episode(fingerprint, changed, intent="Repeat the same action"):
        return {
            "intent": intent,
            "policy_fingerprint": fingerprint,
            "report": {
                "reason": "finished",
                "progress": {"changed": changed, "changes": ["position"] if changed else []},
            },
        }

    no_progress = episode("same", False)
    analysis = analyze_stuck_episodes(
        [no_progress, no_progress], no_progress_runs=4, repeated_policy_runs=3
    )
    assert not analysis["stuck"] and analysis["policy_repetitions"] == 2

    analysis = analyze_stuck_episodes(
        [no_progress, no_progress, no_progress],
        no_progress_runs=4,
        repeated_policy_runs=3,
    )
    assert analysis["stuck"] and analysis["repeated_policy"]
    assert analysis["policy_repetitions"] == 3 and analysis["suggestions"]

    varied = [episode(f"different-{index}", False) for index in range(4)]
    analysis = analyze_stuck_episodes(varied, no_progress_runs=4, repeated_policy_runs=3)
    assert analysis["stuck"] and analysis["consecutive_no_progress"] == 4
    assert not analysis["repeated_policy"]

    progressed = episode("same", True)
    analysis = analyze_stuck_episodes(
        [no_progress, no_progress, progressed], no_progress_runs=4, repeated_policy_runs=3
    )
    assert not analysis["stuck"]
    assert analysis["consecutive_no_progress"] == 0 and not analysis["repeated_policy"]

    movement = {
        "intent": "Keep moving",
        "policy_fingerprint": "move-only",
        "report": {
            "reason": "finished",
            "progress": {"changed": True, "changes": ["position"]},
        },
    }
    assert not analyze_stuck_episodes([movement] * 3)["stuck"]
    active_analysis = analyze_stuck_episodes([movement] * 3, active_objective=True)
    assert active_analysis["stuck"] and active_analysis["repeated_policy"]
    movement["report"]["result"] = {"result": "searched_waypoint"}
    search = analyze_stuck_episodes([movement] * 3, active_objective=True, objective_stall_runs=3)
    assert not search["stuck"] and search["objective_stalled"]
    assert any("moved the search forward" in line for line in search["suggestions"])

    xp_only = {
        "intent": "Kill without looting",
        "policy_fingerprint": "kill-only",
        "report": {
            "reason": "finished",
            "progress": {"changed": True, "changes": ["position", "xp"]},
        },
    }
    stalled = analyze_stuck_episodes(
        [xp_only] * 3,
        no_progress_runs=4,
        repeated_policy_runs=3,
        objective_stall_runs=3,
        active_objective=True,
    )
    assert not stalled["stuck"]
    assert stalled["objective_stalled"] and stalled["objective_no_progress"] == 3
    assert any("quest log or inventory" in line for line in stalled["suggestions"])


def test_policy_fingerprint_ignores_comments_and_whitespace():
    first = AgentDecision(
        action="run_policy",
        intent="Accept the quest",
        policy="async def policy(g):\n    return 1\n",
    )
    second = AgentDecision(
        action="run_policy",
        intent="Accept the quest",
        policy="async def policy(g):\n    # same code\n    return 1\n",
    )
    renamed_intent = AgentDecision(
        action="run_policy",
        intent="Try the quest a different way",
        policy=first.policy,
    )
    reused_skill = AgentDecision(action="run_skill", skill_name="same_code", params={})
    assert policy_fingerprint(first, first.policy) == policy_fingerprint(second, second.policy)
    assert policy_fingerprint(first, first.policy) == policy_fingerprint(
        renamed_intent, renamed_intent.policy
    )
    assert policy_fingerprint(first, first.policy) == policy_fingerprint(reused_skill, first.policy)


def test_progress_detection_tracks_map_movement_quests_xp_and_inventory(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        me = client.objects.get(1)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Progress")

        before = runner._progress_snapshot()
        client.position = Position(10, 0, 0)
        me.fields[QUEST_LOG_START] = 783
        me.fields[F.PLAYER_XP] = 25
        client.objects.objects[9] = WorldObject(
            9, "item", fields={F.OBJECT_ENTRY: 123, F.ITEM_STACK_COUNT: 2}
        )
        after = runner._progress_snapshot()
        delta = runner._progress_delta(before, after)
        assert delta["changed"] is True
        assert delta["changes"] == ["position", "quest_log", "xp", "inventory"]
        assert delta["moved_yards"] == 10.0 and delta["oscillation"] is False
        assert delta["end_map"] == 0 and delta["end_position"] == [10.0, 0.0, 0.0]

        before_map = after
        client.map_id = 12
        map_delta = runner._progress_delta(before_map, runner._progress_snapshot())
        assert map_delta["changed"] is True and map_delta["changes"] == ["map"]
        assert map_delta["moved_yards"] == 0.0

        before_small = runner._progress_snapshot()
        client.position = Position(10.5, 0, 0)
        small_delta = runner._progress_delta(before_small, runner._progress_snapshot())
        assert small_delta["changed"] is False and small_delta["changes"] == []
        assert small_delta["moved_yards"] == 0.5
        memory.close()

    asyncio.run(scenario())


def test_progress_detection_counts_client_server_messages_before_update_fields(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Complete a quest")

        before = runner._progress_snapshot()
        client.journal.record("quest_rewarded", quest_id=783, experience_reward=50)
        delta = runner._progress_delta(before, runner._progress_snapshot())
        assert delta["changed"] is True and delta["changes"] == ["quest_log", "xp"]
        assert delta["moved_yards"] == 0.0

        before_noise = runner._progress_snapshot()
        client.journal.record("policy_log", message="trying again")
        noise_delta = runner._progress_delta(before_noise, runner._progress_snapshot())
        assert noise_delta["changed"] is False
        memory.close()

    asyncio.run(scenario())


def test_returning_to_a_recent_position_is_oscillation_not_progress(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Explore")
        for end_position in ([1.0, 0.0, 0.0], [24.0, 0.0, 0.0]):
            memory.record_episode(
                summary={},
                report={
                    "reason": "finished",
                    "progress": {
                        "changed": True,
                        "changes": ["position"],
                        "moved_yards": 23.16,
                        "oscillation": False,
                        "end_map": 0,
                        "end_position": end_position,
                    },
                },
                policy_fingerprint="same",
            )

        client.position = Position(24, 0, 0)
        before = runner._progress_snapshot()
        client.position = Position(1, 0, 0)
        oscillation = runner._progress_delta(before, runner._progress_snapshot())
        assert oscillation["changed"] is False and oscillation["oscillation"] is True
        assert "position" not in oscillation["changes"]

        before_new = runner._progress_snapshot()
        client.position = Position(60, 0, 0)
        new_area = runner._progress_delta(before_new, runner._progress_snapshot())
        assert new_area["changed"] is True and new_area["oscillation"] is False
        assert new_area["changes"] == ["position"]
        memory.close()

    asyncio.run(scenario())


def test_late_kill_xp_event_prevents_false_stuck_on_the_previous_episode(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 783
        client.quests[783] = {
            "quest_id": 783,
            "quest_method": 2,
            "title": "A Threat Within",
            "objective_text": "Speak with Marshal McBride.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
            "objective_texts": ["", "", "", ""],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        for _ in range(3):
            memory.record_episode(
                summary={},
                report={
                    "reason": "finished",
                    "progress": {"changed": True, "changes": ["position"]},
                },
                policy_fingerprint="use",
            )
        client.journal.record("xp_gained", total_exp=50)
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")

        context, _, _, _ = await runner._context()

        assert context["stuck_analysis"]["stuck"] is False
        latest = memory.recent_episodes()[-1]
        assert latest["report"]["progress"]["changes"] == ["position", "xp"]
        memory.close()

    asyncio.run(scenario())


def test_dead_agent_gets_death_recovery_priority_even_with_active_quests(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[F.UNIT_HEALTH] = 0
        me.fields[F.UNIT_MAXHEALTH] = 51
        me.fields[QUEST_LOG_START] = 783
        client.quests[783] = {
            "quest_id": 783,
            "quest_method": 2,
            "title": "A Threat Within",
            "objective_text": "Speak with Marshal McBride.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
            "objective_texts": ["", "", "", ""],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Recover from death",
                    "policy": "async def policy(g):\n    return {'result': 'recovering'}\n",
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")

        result = await runner.run(max_model_calls=2)

        assert result.policy_runs == 1
        assert not client.journal.query(["policy_quest_priority_rejected"])
        context = json.loads(backend.requests[0][1]["content"])
        assert context["client_state"]["me"]["dead"] is True
        system = backend.requests[0][0]["content"]
        assert "YOU ARE DEAD" in system and "g.release_spirit()" in system
        assert "timeout 120" in system and "g.spirit_heal(healer)" in system
        assert "corpse.get('distance_yards', 999) > 150" in system
        assert "ACTIVE QUEST PRIORITY" not in system
        memory.close()

    asyncio.run(scenario())


def test_revival_counts_as_progress(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[F.UNIT_HEALTH] = 0
        me.fields[F.UNIT_MAXHEALTH] = 51
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Explore")

        before = runner._progress_snapshot()
        me.fields[F.UNIT_HEALTH] = 20
        delta = runner._progress_delta(before, runner._progress_snapshot())

        assert delta["changed"] is True and delta["changes"] == ["revived"]
        memory.close()

    asyncio.run(scenario())


def test_runner_feeds_repeated_no_progress_analysis_into_the_next_model_call(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        policy = "async def policy(g):\n    return {'result': 'accepted'}\n"
        repeated = {
            "action": "run_policy",
            "intent": "Accept quest 783 from Deputy Willem",
            "policy": policy,
        }
        backend = ScriptedBackend([repeated, repeated, repeated, {"action": "finish"}])
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")

        result = await runner.run(max_model_calls=4)

        assert result.reason == "model_finished"
        episodes = memory.recent_episodes()
        assert len(episodes) == 3
        assert all(
            episode["report"]["progress"]["changed"] is False
            and episode["report"]["progress"]["changes"] == []
            and episode["report"]["progress"]["moved_yards"] == 0.0
            for episode in episodes
        )
        assert len({episode["policy_fingerprint"] for episode in episodes}) == 1
        context = json.loads(backend.requests[3][1]["content"])
        stuck = context["stuck_analysis"]
        assert "CURRENT HOST FEEDBACK" in backend.requests[3][0]["content"]
        assert stuck["stuck"] and stuck["repeated_policy"]
        assert stuck["policy_repetitions"] == 3
        assert stuck["last_intent"] == "Accept quest 783 from Deputy Willem"
        assert any("repeated without observed progress" in line for line in stuck["suggestions"])
        memory.close()

    asyncio.run(scenario())


def test_runner_reports_repeated_no_progress_without_blocking_execution(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        repeated = {
            "action": "run_policy",
            "intent": "Talk to Deputy Willem",
            "policy": "async def policy(g):\n    return 'already accepted'\n",
        }
        changed = {
            "action": "run_policy",
            "intent": "Find Marshal McBride for quest 783",
            "policy": "async def policy(g):\n    return 'find Marshal McBride'\n",
        }
        backend = ScriptedBackend(
            [repeated, repeated, repeated, repeated, changed, {"action": "finish"}]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")

        result = await runner.run(max_model_calls=6)

        assert result.reason == "model_finished" and result.policy_runs == 5
        assert len(memory.recent_episodes()) == 5
        context = json.loads(backend.requests[4][1]["content"])
        assert context["stuck_analysis"]["policy_repetitions"] == 4
        assert context["previous_model_error"] is None
        assert memory.recent_episodes()[-1]["intent"] == "Find Marshal McBride for quest 783"
        memory.close()

    asyncio.run(scenario())


def test_runner_reports_objective_stall_without_blocking_execution(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 7
        me.fields[QUEST_LOG_START + 1] = 0
        client.quests[7] = {
            "quest_id": 7,
            "quest_method": 2,
            "title": "Kobold Camp Cleanup",
            "objective_text": "Kill 10 Kobold Vermin.",
            "objectives": [
                {
                    "creature_id": 6,
                    "kill_count": 10,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
            "objective_texts": ["", "", "", ""],
        }
        policy = "async def policy(g):\n    return await g.attack(999)\n"
        decision = parse_decision(
            json.dumps({"action": "run_policy", "intent": "Keep attacking", "policy": policy})
        )
        fingerprint = policy_fingerprint(decision, policy)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        for _ in range(6):
            memory.record_episode(
                summary={},
                report={
                    "reason": "finished",
                    "progress": {"changed": True, "changes": ["position", "xp"]},
                },
                policy_fingerprint=fingerprint,
            )
        backend = ScriptedBackend(
            [
                {"action": "run_policy", "intent": "Keep attacking", "policy": policy},
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")

        result = await runner.run(max_model_calls=2)

        assert result.policy_runs == 1
        context = json.loads(backend.requests[0][1]["content"])
        assert context["stuck_analysis"]["objective_stalled"] is True
        assert result.last_report["failed_actions"][0]["reason"] == "not_visible"
        memory.close()

    asyncio.run(scenario())


def test_stalled_skill_stays_available_with_outcome_feedback(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_skill(
            SkillDraft(
                name="stuck_skill",
                description="A skill that returns without changing the world",
                parameters=(),
                source="async def policy(g):\n    return 'nothing'\n",
            )
        )
        reuse = {
            "action": "run_skill",
            "name": "stuck_skill",
            "params": {},
            "intent": "Talk to the nearby quest giver",
        }
        backend = ScriptedBackend([reuse, reuse, reuse, reuse, {"action": "finish"}])
        runner = AgentRunner(client, backend, memory, goal="Quest")

        result = await runner.run(max_model_calls=5)

        assert result.policy_runs == 4
        context = json.loads(backend.requests[4][1]["content"])
        assert context["stuck_analysis"]["stuck"] is True
        assert "stuck_skill" in {item["name"] for item in context["skills"]}
        memory.close()

    asyncio.run(scenario())


def test_legacy_saved_skill_with_mismatched_signature_is_rejected(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_skill(
            SkillDraft(
                name="complete_speak_with",
                description="Speak with a named target",
                parameters=("npc_name",),
                source="async def policy(g, npc_name):\n    return npc_name\n",
            )
        )
        memory.close()
        connection = sqlite3.connect(memory.path)
        connection.execute(
            "UPDATE skills SET source=? WHERE name=?",
            ("async def policy(g):\n    return g.me\n", "complete_speak_with"),
        )
        connection.commit()
        connection.close()

        reopened = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_skill",
                    "name": "complete_speak_with",
                    "params": {"npc_name": "Marshal McBride"},
                    "intent": "Speak with Marshal McBride",
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, reopened, goal="Quest")

        result = await runner.run(max_model_calls=2)

        assert result.policy_runs == 0
        rejected = client.journal.query(["skill_rejected"])
        assert "signature" in rejected[0]["reason"]
        skill = reopened.get_skill("complete_speak_with")
        assert skill["failures"] == 1 and skill["last_reason"] == "invalid_source"
        reopened.close()

    asyncio.run(scenario())


def test_invalid_model_reply_advances_the_cursor_and_stays_compact(tmp_path):
    async def scenario():
        client = offline_client()
        client.journal.record("chat", chat_type="say", message="old observation")
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                ModelReply("Here is general advice instead of JSON. " + "x" * 5_000),
                {"action": "finish"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")

        result = await runner.run(max_model_calls=2)

        assert result.reason == "model_finished"
        assert memory.journal_cursor > 0
        rejected = client.journal.query(["model_reply_rejected"])
        assert len(rejected) == 1 and len(rejected[0]["reason"]) <= 240
        assert "old observation" not in backend.requests[1][1]["content"]
        context = json.loads(backend.requests[1][1]["content"])
        assert len(context["previous_model_error"]) <= 600
        memory.close()

    asyncio.run(scenario())


def test_output_limit_reply_is_rejected_before_parsing(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                ModelReply('{"action":"run_policy","policy":"broken', finish_reason="length"),
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")

        result = await runner.run(max_model_calls=2)

        assert result.reason == "model_finished"
        rejected = client.journal.query(["model_reply_rejected"])
        assert len(rejected) == 1
        assert "output token limit" in rejected[0]["reason"]
        memory.close()

    asyncio.run(scenario())


def test_model_queries_journal_then_runs_sandboxed_policy_and_remembers(tmp_path):
    async def scenario():
        client = offline_client()
        client.journal.record("chat", chat_type="say", message="hello exact")
        client.journal.record("chat", chat_type="party", message="must stay private")
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "query_journal",
                    "kinds": ["chat"],
                    "limit": 10,
                    "reason": "hear what was said",
                },
                {
                    "action": "run_policy",
                    "intent": "Read what the client heard",
                    "plan": ["Inspect /say", "Report back"],
                    "expectation": "Only the nearby /say is returned",
                    "policy": (
                        "async def policy(g):\n"
                        "    return [e['message'] for e in g.journal(['chat'])]\n"
                    ),
                    "timeout": 30,
                    "memory_updates": [{"kind": "social", "text": "Someone nearby said hello"}],
                },
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Find out what nearby players want",
            limits=AgentLimits(inference_retry_initial=0.01, inference_retry_max=0.02),
        )
        result = await runner.run(max_model_calls=1)
        assert result.reason == "max_model_calls" and result.policy_runs == 1
        assert result.last_report["reason"] == "finished"
        assert result.last_report["result"] == ["hello exact"]
        query_turn = json.dumps(backend.requests[1])
        assert "journal_query" in query_turn and "hello exact" in query_turn
        assert "must stay private" not in query_turn
        assert memory.strategy["plan"] == ["Inspect /say", "Report back"]
        assert memory.recent_memories()[0]["text"] == "Someone nearby said hello"
        assert memory.recent_episodes()[0]["report"]["result"] == ["hello exact"]
        memory.close()

    asyncio.run(scenario())


def test_cancelling_the_controller_stops_the_running_game_action(tmp_path):
    async def scenario():
        client = offline_client()
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def move_to(*args, **kwargs):
            entered.set()
            try:
                await asyncio.sleep(30)
            finally:
                stopped.set()

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        try:
            runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Explore")
            decision = AgentDecision(action="run_skill", skill_name="travel")
            source = "async def policy(g):\n    return await g.move_to(1, 2, 3)\n"
            task = asyncio.create_task(runner._run_policy(decision, source=source))
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert client.agent_status["phase"] == "running_policy"
            assert client.agent_status["policy_preview"] == {"source": source, "truncated": False}
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            assert stopped.is_set()
            assert client.agent_status["phase"] == "thinking"
            assert client.agent_status["policy_preview"]["source"] == source
        finally:
            memory.close()

    asyncio.run(scenario())


def test_say_interrupts_a_long_policy_but_other_chat_does_not(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Wait",
                    "plan": ["Wait safely"],
                    "policy": (
                        "async def policy(g):\n    g.log('waiting')\n    await g.sleep(30)\n"
                    ),
                }
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Observe")
        task = asyncio.create_task(runner.run(max_model_calls=1))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        client.journal.record("chat", chat_type="party", message="not a policy channel")
        await asyncio.sleep(0.1)
        assert not task.done()
        client.journal.record("chat", chat_type="say", message="Come talk")
        result = await asyncio.wait_for(task, 10)
        assert result.last_report["reason"] == "interrupted"
        assert result.last_report["detail"] == "a /say was heard nearby"
        memory.close()

    asyncio.run(scenario())


def test_inference_outage_pauses_without_losing_memory_then_resumes(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                InferenceUnavailable("local GPU is restarting"),
                {
                    "action": "run_policy",
                    "intent": "Inspect the goal",
                    "plan": ["Resume safely"],
                    "policy": "async def policy(g):\n    return g.me['name']\n",
                },
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Keep this goal",
            limits=AgentLimits(inference_retry_initial=0.01, inference_retry_max=0.02),
        )
        result = await runner.run(max_model_calls=1)
        assert result.policy_runs == 1 and len(backend.requests) == 2
        pause_events = client.journal.query(["agent_paused", "agent_resumed"])
        assert [event["kind"] for event in pause_events] == ["agent_paused", "agent_resumed"]
        assert memory.goal == "Keep this goal" and memory.strategy["plan"] == ["Resume safely"]
        memory.close()

    asyncio.run(scenario())


def test_game_server_outage_reconnects_without_losing_the_goal_or_plan(tmp_path):
    async def scenario():
        client = offline_client()
        client.closed.set()
        attempts = []

        async def reconnect():
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise ClientError("server is still down")
            client.journal.record("reconnected", character="Kalore")
            client.closed.clear()

        client.reconnect = reconnect
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Continue the interrupted goal",
                    "plan": ["Resume after the game returns"],
                    "policy": "async def policy(g):\n    return g.me['name']\n",
                }
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Keep this goal through the outage",
            limits=AgentLimits(
                reconnect_retry_initial=0.01,
                reconnect_retry_max=0.02,
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )
        result = await runner.run(max_model_calls=1)
        assert attempts == [1, 2]
        assert result.policy_runs == 1
        assert result.last_report["result"] == "Kalore"
        assert memory.goal == "Keep this goal through the outage"
        assert memory.strategy["plan"] == ["Resume after the game returns"]
        events = client.journal.query(["agent_paused", "agent_reconnect_failed", "agent_resumed"])
        assert [event["kind"] for event in events] == [
            "agent_paused",
            "agent_reconnect_failed",
            "agent_resumed",
        ]
        assert events[0]["source"] == "game" and events[-1]["source"] == "game"
        memory.close()

    asyncio.run(scenario())


def test_disconnect_interrupts_a_running_policy_then_reconnects_before_continuing(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        attempts = []

        async def reconnect():
            attempts.append(1)
            client.journal.record("reconnected", character="Kalore")
            client.closed.clear()

        client.reconnect = reconnect
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Keep observing",
                    "plan": ["Wait until something happens"],
                    "policy": (
                        "async def policy(g):\n    g.log('waiting')\n    await g.sleep(30)\n"
                    ),
                },
                {"action": "finish", "summary": "The connection returned"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Survive a disconnect")
        task = asyncio.create_task(runner.run(max_model_calls=2))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        client.journal.record("disconnected", reason="test outage")
        client.closed.set()

        result = await asyncio.wait_for(task, 10)
        assert result.reason == "model_finished"
        assert result.policy_runs == 1 and attempts == [1]
        episode = memory.recent_episodes()[0]
        assert episode["report"]["reason"] == "interrupted"
        assert episode["report"]["detail"] == "the game server disconnected"
        assert client.journal.query(["reconnected"])
        memory.close()

    asyncio.run(scenario())


def test_incoming_melee_only_wakes_a_policy_that_is_not_already_fighting(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Fight until the current target is gone",
                    "policy": (
                        "async def policy(g):\n    g.log('fighting')\n    await g.sleep(30)\n"
                    ),
                },
                {"action": "finish", "summary": "The target is gone"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Defeat a creature",
            limits=AgentLimits(wake_on_low_health=False, attack_wake_cooldown=0.0),
        )
        client.attacking = 99
        task = asyncio.create_task(runner.run(max_model_calls=2))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        hit = {
            "kind": "melee",
            "attacker": "0x0000000000000063",
            "target": "0x0000000000000001",
        }
        client.journal.record(**hit)
        await asyncio.sleep(0.05)
        assert not task.done()

        client.attacking = None
        client.journal.record(**hit)
        result = await asyncio.wait_for(task, 5)
        assert result.reason == "model_finished"
        interrupted = memory.recent_episodes()[0]["report"]
        assert interrupted["reason"] == "interrupted"
        assert interrupted["detail"] == "this character was attacked"
        memory.close()

    asyncio.run(scenario())


def test_repeated_combat_events_wait_for_the_attention_cooldown(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Advance until attacked",
                    "policy": (
                        "async def policy(g):\n    g.log('advancing')\n    await g.sleep(30)\n"
                    ),
                },
                {
                    "action": "run_policy",
                    "intent": "Respond to combat",
                    "policy": (
                        "async def policy(g):\n    g.log('responding')\n    await g.sleep(30)\n"
                    ),
                },
                {"action": "finish", "summary": "Combat was handled"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Handle one combat encounter",
            limits=AgentLimits(
                wake_on_low_health=False,
                attack_wake_cooldown=0.5,
            ),
        )
        task = asyncio.create_task(runner.run(max_model_calls=3))
        assert await client.wait_until(lambda: len(client.journal.query(["policy_log"])) == 1)
        hit = {
            "kind": "melee",
            "attacker": "0x0000000000000063",
            "target": "0x0000000000000001",
        }
        client.journal.record(**hit)
        assert await client.wait_until(lambda: len(client.journal.query(["policy_log"])) == 2)

        client.journal.record(**hit)
        await asyncio.sleep(0.01)
        assert not task.done()
        await asyncio.sleep(0.51)
        client.journal.record(**hit)

        result = await asyncio.wait_for(task, 5)
        assert result.reason == "model_finished"
        assert [episode["report"]["reason"] for episode in memory.recent_episodes()[-2:]] == [
            "interrupted",
            "interrupted",
        ]
        memory.close()

    asyncio.run(scenario())


def test_a_visible_party_member_being_attacked_wakes_the_policy(tmp_path):
    async def scenario():
        client = offline_client()
        client.objects.objects[2] = WorldObject(
            2, "player", name="Ragokara", position=Position(5, 0, 0)
        )
        client._group = {
            "group_type": "party",
            "leader": 1,
            "members": [
                {"guid": 1, "name": "Kalore", "online": True, "flags": 0},
                {"guid": 2, "name": "Ragokara", "online": True, "flags": 0},
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Travel with the party",
                    "policy": (
                        "async def policy(g):\n    g.log('travelling')\n    await g.sleep(30)\n"
                    ),
                },
                {"action": "finish", "summary": "The party returned to safety"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Travel with the party",
            limits=AgentLimits(wake_on_low_health=False),
        )
        task = asyncio.create_task(runner.run(max_model_calls=2))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        client.journal.record(
            "melee",
            attacker="0x0000000000000063",
            target="0x0000000000000002",
        )
        result = await asyncio.wait_for(task, 5)

        assert result.reason == "model_finished"
        interrupted = memory.recent_episodes()[0]["report"]
        assert interrupted["reason"] == "interrupted"
        assert interrupted["detail"] == "a nearby party member was attacked"
        memory.close()

    asyncio.run(scenario())


def test_host_can_stop_after_an_observed_goal_without_asking_the_model_again(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Record completion evidence",
                    "policy": "async def policy(g):\n    g.log('observed')\n    return True\n",
                }
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Finish a task")
        result = await runner.run(
            max_model_calls=2,
            stop_when=lambda: bool(client.journal.query(["policy_log"])),
        )
        assert result.reason == "stop_condition"
        assert result.policy_runs == 1 and result.model_calls == 1
        assert len(backend.requests) == 1
        memory.close()

    asyncio.run(scenario())


def test_successful_parameterized_policy_is_saved_and_reused_after_restart(tmp_path):
    async def scenario():
        client = offline_client()

        async def say(message):
            client.journal.record("said", message=message)

        client.say = say
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        source = (
            "async def policy(g, word, count):\n"
            "    for _ in range(count):\n"
            "        g.log(word)\n"
            "        await g.say(word)\n"
            "    return {'word': word, 'count': count}\n"
        )
        first_backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Demonstrate a reusable logging policy",
                    "policy": source,
                    "params": {"word": "first", "count": 1},
                    "save_skill": {
                        "name": "log_words",
                        "description": "Log a word a requested number of times",
                        "parameters": ["word", "count"],
                    },
                }
            ]
        )
        first = AgentRunner(client, first_backend, memory, goal="Build a skill")
        first_result = await first.run(max_model_calls=1)
        assert first_result.last_report["reason"] == "finished"
        saved = memory.get_skill("log_words")
        assert saved["parameters"] == ["word", "count"] and saved["successes"] == 1
        memory.close()

        reopened = AgentMemory(tmp_path, agent_id="Kalore")
        second_backend = ScriptedBackend(
            [
                {
                    "action": "run_skill",
                    "name": "log_words",
                    "params": {"word": "again", "count": 2},
                    "intent": "Reuse the saved skill with new parameters",
                }
            ]
        )
        second = AgentRunner(client, second_backend, reopened, goal="Build a skill")
        second_result = await second.run(max_model_calls=1)
        assert second_result.last_report["result"] == {"word": "again", "count": 2}
        assert second_result.last_report["logs"] == ["again", "again"]
        assert second_result.last_report["progress"]["changes"] == ["communication"]
        stats = reopened.get_skill("log_words")
        assert stats["successes"] == 2 and stats["failures"] == 0
        event = client.journal.query(["skill_used"])[-1]
        assert event["name"] == "log_words" and event["success"] is True
        reopened.close()

    asyncio.run(scenario())


def test_clean_no_progress_does_not_save_or_credit_a_skill(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        source = "async def policy(g):\n    return {'result': 'target_not_observed'}\n"
        memory.save_skill(SkillDraft("find_target", "Find a target", (), source))
        backend = ScriptedBackend(
            [
                {"action": "run_skill", "name": "find_target"},
                {
                    "action": "run_policy",
                    "policy": source,
                    "save_skill": {
                        "name": "find_another_target",
                        "description": "Find another target",
                        "parameters": [],
                    },
                },
            ]
        )
        try:
            result = await AgentRunner(client, backend, memory, goal="Find a target").run(
                max_model_calls=2
            )
            assert result.last_report["reason"] == "finished"
            assert result.last_report["progress"]["changed"] is False
            known = memory.get_skill("find_target")
            assert known["successes"] == 0 and known["last_reason"] == "no_observed_progress"
            assert memory.get_skill("find_another_target") is None
            assert client.journal.query(["skill_used"])[0]["success"] is False
        finally:
            memory.close()

    asyncio.run(scenario())


def test_agent_inspects_and_revises_a_failed_unsaved_policy_after_restart(tmp_path):
    async def scenario():
        client = offline_client()

        async def say(message):
            client.journal.record("said", message=message)

        client.say = say
        goal = "Send a message"
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        baseline = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "policy": (
                        "async def policy(g, message):\n    return await g.say_message(message)\n"
                    ),
                    "params": {"message": "first"},
                    "timeout": 60,
                }
            ]
        )
        prior = await AgentRunner(client, baseline, memory, goal=goal).run(max_model_calls=1)
        assert prior.last_report["reason"] == "error"
        assert memory.list_skills() == []
        memory.close()

        memory = AgentMemory(tmp_path, agent_id="Kalore")
        revision = ScriptedBackend(
            [
                {"action": "inspect_policy"},
                {
                    "action": "revise_policy",
                    "turn": 1,
                    "edits": [{"old": "g.say_message", "new": "g.say"}],
                    "save_skill": {
                        "name": "speak_locally",
                        "description": "Say a message to nearby players",
                        "parameters": ["message"],
                    },
                },
                {"action": "run_skill", "name": "speak_locally", "params": {"message": "second"}},
            ]
        )
        try:
            await AgentRunner(client, revision, memory, goal=goal).run(max_model_calls=2)
            tool = json.loads(revision.requests[1][-1]["content"])["policy_inspection"]
            assert tool["turn"] == 1 and "g.say_message" in tool["source"]
            assert tool["execution"]["timeout"] == 60
            assert tool["report"]["reason"] == "error"
            episodes = memory.recent_episodes()
            assert episodes[1]["report"]["execution"]["revises_turn"] == 1
            assert episodes[1]["report"]["execution"]["params"] == {"message": "first"}
            assert episodes[1]["report"]["execution"]["saved_skill"] == "speak_locally"
            assert episodes[1]["report"]["progress"]["changes"] == ["communication"]
            next_context = json.loads(revision.requests[2][-1]["content"])
            assert next_context["last_policy"]["saved_skill"] == "speak_locally"
            assert next_context["last_policy_report"]["execution"]["saved_skill"] == "speak_locally"
            assert [event["message"] for event in client.journal.query(["said"])] == [
                "first",
                "second",
            ]
            assert memory.get_skill("speak_locally")["successes"] == 2
        finally:
            memory.close()

    asyncio.run(scenario())


def test_failed_policy_is_not_saved_and_invalid_skill_params_are_not_run(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "policy": "async def policy(g):\n    raise RuntimeError('no')\n",
                    "save_skill": {
                        "name": "must_not_exist",
                        "description": "A failed policy must not create this",
                        "parameters": [],
                    },
                }
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Try a skill")
        result = await runner.run(max_model_calls=1)
        assert result.last_report["reason"] == "error"
        assert memory.get_skill("must_not_exist") is None
        assert client.journal.query(["skill_save_skipped"])[-1]["name"] == "must_not_exist"

        memory.save_skill(
            SkillDraft(
                "needs_word",
                "Requires one parameter",
                ("word",),
                "async def policy(g, word):\n    return word\n",
            )
        )
        memory.close()
        reopened = AgentMemory(tmp_path, agent_id="Kalore")
        bad_backend = ScriptedBackend(
            [
                {"action": "run_skill", "name": "needs_word", "params": {}},
                {"action": "finish", "summary": "stopped"},
            ]
        )
        second = AgentRunner(client, bad_backend, reopened, goal="Try a skill")
        result = await second.run(max_model_calls=2)
        assert result.reason == "model_finished" and result.policy_runs == 0
        assert "parameters are ['word']" in reopened.last_model_error
        assert client.journal.query(["skill_rejected"])
        assert reopened.get_skill("needs_word")["failures"] == 0
        reopened.close()

    asyncio.run(scenario())


def test_model_can_inspect_its_own_skill_source_before_updating_it(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_skill(
            SkillDraft(
                "find_npc",
                "Find one NPC",
                ("npc_name",),
                "async def policy(g, npc_name):\n    return npc_name\n",
            )
        )
        backend = ScriptedBackend(
            [
                {"action": "inspect_skill", "name": "find_npc"},
                {"action": "finish", "summary": "inspected"},
            ]
        )
        result = await AgentRunner(client, backend, memory, goal="Maintain skills").run(
            max_model_calls=1
        )
        assert result.reason == "model_finished"
        tool_turn = json.dumps(backend.requests[1])
        assert "skill_inspection" in tool_turn and "async def policy(g, npc_name)" in tool_turn
        memory.close()

    asyncio.run(scenario())

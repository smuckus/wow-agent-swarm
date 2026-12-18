import asyncio
import copy
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from wowswarm.agent.backend import InferenceUnavailable, ModelReply
from wowswarm.agent.controller import (
    MAX_FULL_QUEST_LOG_CHARS,
    AgentDecision,
    AgentLimits,
    AgentRunner,
    DecisionError,
    LongTermReflection,
    _blocked_explore_heading_policy_conflict,
    _compact_prompt_context,
    _dangerous_route_without_combat_handling,
    _death_hazard_clusters,
    _death_zone_policy_conflict,
    _event_progress_changes,
    _false_hostility_policy_conflict,
    _false_turn_in_claim_conflict,
    _full_quest_log_entries,
    _inferred_objective_labels,
    _inventory_cleanup_satisfied_conflict,
    _inventory_full_unhandled_conflict,
    _item_world_target_conflict,
    _nearest_target_sighting,
    _next_test_is_repeat,
    _objective_target_conflict,
    _observed_route_hint,
    _point_in_death_area,
    _policy_async_contract_conflict,
    _policy_expects_combat,
    _policy_has_combat_handling,
    _policy_moves_through_attacks,
    _policy_replan_reason,
    _policy_succeeded,
    _quest_direction_hints,
    _quest_observed_creature_matches,
    _recent_blocked_explore_headings,
    _recent_death_observations,
    _recent_explore_headings,
    _recent_route_points,
    _reflection_rejection_options,
    _reflection_repeat_repair,
    _repair_funding_unhandled_conflict,
    _spell_cast_conflict,
    _stalled_dialog_continuation_conflict,
    _summarize_creature_sightings,
    _talk_to_name_policy_conflict,
    _unknown_policy_api_conflict,
    active_quest_summaries,
    analyze_stuck_episodes,
    compact_dialog,
    diagnose_policy_report,
    long_term_reasoning_prompt,
    parse_decision,
    parse_long_term_reflection,
    parse_work_plan,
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


def test_decision_parser_repairs_nested_single_expression_policy_reply():
    decision = parse_decision(
        json.dumps(
            {
                "policy": {
                    "intent": "Gather Gold Dust",
                    "action": "g.explore('south', 120, stop_on_discovery=True)",
                }
            }
        )
    )
    assert decision.action == "run_policy"
    assert decision.intent == "Gather Gold Dust"
    compile(decision.policy, "<repaired-policy>", "exec")
    assert "return await (g.explore('south', 120, stop_on_discovery=True))" in decision.policy

    with pytest.raises(DecisionError, match="do not return a nested policy object"):
        parse_decision(json.dumps({"policy": {"action": "x = 1; y = 2"}}))


def test_decision_parser_wraps_bare_policy_expressions():
    move = parse_decision(
        json.dumps(
            {
                "action": "run_policy",
                "intent": "Move to the target",
                "policy": "g.move_to(-6321.9, 323.0, 378.1)",
            }
        )
    )
    assert move.policy == (
        "async def policy(g):\n"
        "    return await g.move_to(-6321.9, 323.0, 378.1)\n"
    )
    compile(move.policy, "<repaired-policy>", "exec")

    sync = parse_decision(
        json.dumps(
            {
                "action": "run_policy",
                "intent": "Inspect nearby units",
                "policy": "g.nearby()",
            }
        )
    )
    assert sync.policy == "async def policy(g):\n    return g.nearby()\n"

    multiple = parse_decision(
        json.dumps(
            {
                "action": "run_policy",
                "intent": "Attack target",
                "policy": (
                    "g.face(target)\n"
                    "g.attack(target)\n"
                    "return {'result': 'started'}"
                ),
            }
        )
    )
    assert multiple.policy == (
        "async def policy(g):\n"
        "    g.face(target)\n"
        "    g.attack(target)\n"
        "    return {'result': 'started'}\n"
    )
    compile(multiple.policy, "<repaired-policy>", "exec")


def test_decision_parser_accepts_source_alias_for_run_policy():
    source = "async def policy(g):\n    return {'result': 'ok'}\n"
    decision = parse_decision(
        json.dumps({"action": "run_policy", "intent": "Test", "source": source})
    )
    assert decision.action == "run_policy"
    assert decision.policy == source

    explicit = parse_decision(
        json.dumps(
            {
                "action": "run_policy",
                "policy": source,
                "source": "ignored",
            }
        )
    )
    assert explicit.policy == source


def test_decision_parser_repairs_an_action_key_wrapper():
    source = "async def policy(g):\n    return {'result': 'ok'}\n"
    wrapped_string = parse_decision(
        json.dumps({"run_policy": source, "intent": "Test"})
    )
    assert wrapped_string.action == "run_policy"
    assert wrapped_string.intent == "Test"
    assert wrapped_string.policy == source

    wrapped_object = parse_decision(
        json.dumps(
            {
                "run_policy": {
                    "intent": "Test nested",
                    "source": source,
                }
            }
        )
    )
    assert wrapped_object.action == "run_policy"
    assert wrapped_object.intent == "Test nested"
    assert wrapped_object.policy == source


def test_decision_parser_repairs_command_and_bare_policy_shapes():
    source = "async def policy(g):\n    return {'result': 'ok'}\n"
    command = parse_decision(
        json.dumps({"command": "run_policy", "intent": "Do work", "policy": source})
    )
    assert command.action == "run_policy"
    assert command.intent == "Do work"
    assert command.policy == source

    bare = parse_decision(json.dumps({"policy": source}))
    assert bare.action == "run_policy"
    assert bare.intent == "Run policy"
    assert bare.policy == source

    finished = parse_decision(json.dumps({"command": "finish", "summary": "done"}))
    assert finished.action == "finish" and finished.summary == "done"

    with pytest.raises(DecisionError, match="top-level action must be"):
        parse_decision(json.dumps({"command": "unknown_action"}))


def test_decision_parser_repairs_top_level_move_to_and_rejects_schema_confusions():
    move = parse_decision(
        json.dumps(
            {
                "action": "move_to",
                "target": {"x": 12.5, "y": -4, "z": 30},
            }
        )
    )
    assert move.action == "run_policy"
    assert move.policy == (
        "async def policy(g):\n    return await g.move_to(12.5, -4, 30)\n"
    )

    with pytest.raises(DecisionError, match="GameAPI method"):
        parse_decision(
            json.dumps({"action": "move_to", "target": {"entry": 707}})
        )
    with pytest.raises(DecisionError, match="bare skill description"):
        parse_decision(
            json.dumps(
                {
                    "name": "explore_southeast",
                    "description": "Explore southeast",
                    "parameters": [],
                }
            )
        )
    with pytest.raises(DecisionError, match="policy inspection/status object"):
        parse_decision(
            json.dumps(
                {
                    "turn": 488,
                    "intent": "Move to Sten Stoutarm",
                    "source": "async def policy(g): pass",
                }
            )
        )


def test_policy_async_contract_conflict_detects_await_mistakes():
    conflict = _policy_async_contract_conflict(
        "async def policy(g):\n"
        "    g.talk_to(npc)\n"
        "    await g.nearby()\n"
        "    return g.attack(npc)\n"
    )
    assert conflict == {
        "missing_await": ["talk_to", "attack"],
        "unexpected_await": ["nearby"],
    }
    valid = (
        "async def policy(g):\n"
        "    nearby = g.nearby()\n"
        "    await g.talk_to(npc)\n"
        "    return await g.explore('north', 120)\n"
    )
    assert _policy_async_contract_conflict(valid) is None


def test_decision_parser_rejects_natural_language_and_non_async_policy():
    with pytest.raises(DecisionError, match="must contain Python source"):
        parse_decision(
            json.dumps(
                {
                    "action": "run_policy",
                    "policy": "Move to observed coordinates",
                }
            )
        )
    with pytest.raises(DecisionError, match="must be async"):
        parse_decision(
            json.dumps(
                {
                    "action": "run_policy",
                    "policy": "def policy(g):\n    return None",
                }
            )
        )
    with pytest.raises(DecisionError, match="must define `async def policy"):
        parse_decision(
            json.dumps(
                {
                    "action": "run_policy",
                    "policy": "x = 1",
                }
            )
        )


def test_decision_parser_repairs_unterminated_apostrophe_in_policy_string():
    source = (
        "async def policy(g):\n"
        "    target = g.nearest(name='Grik'nir the Cold', radius=150)\n"
        "    return target\n"
    )
    decision = parse_decision(
        json.dumps(
            {
                "action": "run_policy",
                "intent": "Find target",
                "policy": source,
            }
        )
    )
    assert 'name="Grik\'nir the Cold"' in decision.policy
    compile(decision.policy, "<repaired-policy>", "exec")

    valid = 'async def policy(g):\n    return "a" + "b"\n'
    assert parse_decision(
        json.dumps({"action": "run_policy", "policy": valid})
    ).policy == valid
    invalid_skill = parse_decision(
        '{"action":"run_policy","policy":"async def policy(g): pass",'
        '"save_skill":{"name":"Bad Name","description":"x","parameters":[]}}'
    )
    assert invalid_skill.action == "run_policy"
    assert invalid_skill.save_skill is None and invalid_skill.save_skill_error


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


def test_work_plan_parser_merges_partial_updates_and_validates_fields():
    plan = parse_work_plan(
        {
            "phase": "travel",
            "objective": "Reach Goldshire and start questing",
            "done_when": "Marshal Dughan is observed",
            "steps": [
                {"text": "Follow the southern road", "done_when": "Goldshire discovered"},
                "Find Marshal Dughan",
            ],
            "current_step": 0,
            "fallback": "Return to the last quest giver",
        }
    )
    assert plan["phase"] == "travel" and plan["current_step"] == 0
    assert [step["status"] for step in plan["steps"]] == ["pending", "pending"]

    updated = parse_work_plan(
        {
            "phase": "quest",
            "current_step": 1,
            "steps": [
                {
                    "text": "Follow the southern road",
                    "done_when": "Goldshire discovered",
                    "status": "done",
                },
                {
                    "text": "Find Marshal Dughan",
                    "done_when": "Marshal Dughan observed",
                    "status": "active",
                },
                "Accept an available quest",
            ],
        },
        existing=plan,
    )
    assert updated["phase"] == "quest" and updated["current_step"] == 1
    assert updated["objective"] == plan["objective"]
    assert updated["steps"][0]["status"] == "done"
    assert updated["steps"][1]["status"] == "active"
    assert updated["steps"][2] == {
        "text": "Accept an available quest",
        "done_when": "",
        "status": "pending",
    }
    assert parse_work_plan({}, existing=plan) is None

    decision = parse_decision(
        json.dumps(
            {
                "action": "run_policy",
                "policy": "async def policy(g):\n    return 1\n",
                "work_plan": {"current_step": 2},
            }
        ),
        existing_work_plan=updated,
    )
    assert decision.work_plan["current_step"] == 2
    assert decision.work_plan["phase"] == "quest"

    reflection = parse_long_term_reflection(
        json.dumps(
            {
                "action": "save_reflection",
                "summary": "The road is clear.",
                "work_plan": {"phase": "grind", "current_step": 0},
            }
        ),
        existing_work_plan=updated,
    )
    assert isinstance(reflection, LongTermReflection)
    assert reflection.work_plan["phase"] == "grind"
    assert reflection.work_plan["steps"] == updated["steps"]

    for invalid in (
        {"phase": "swim"},
        {"current_step": -1},
        {"steps": "not a list"},
        {"steps": [{}]},
        {"steps": [{"text": "x", "status": "weird"}]},
        {"steps": ["x"] * 9},
        {"objective": 7},
        {"unknown": True},
    ):
        with pytest.raises(DecisionError):
            parse_work_plan(invalid, existing=plan)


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
    assert any("friendly" in note for note in notes)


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
    not_killed = diagnose_policy_report(
        {
            "result": {"result": "failed", "reason": "target_not_killed"},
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
    combat_timeout = diagnose_policy_report(
        {
            "reason": "timeout",
            "result": None,
            "progress": {"changed": True, "changes": ["combat"]},
        }
    )

    assert any("target was still alive" in note for note in alive)
    assert any("No lootable corpse" in note for note in no_corpse)
    assert any("offensive spell" in note for note in not_killed)
    assert any("reply['quests']" in note for note in quest)
    assert any("does not accept" in note for note in dialog)
    assert any("observed a quest dialog" in note for note in observed)
    assert any("no new offer" in note for note in no_new)
    assert any("not currently in g.quest_log" in note for note in not_in_log)
    assert any("hit its time limit" in note for note in timed_out)
    assert any(
        "during combat" in note and "timeout=120" in note for note in combat_timeout
    )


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

    already = {
        "result": {"result": "failed", "reason": "already_in_log"},
        "failed_actions": [
            {"action": "accept_quest", "reason": "already_in_log", "args": [3521]}
        ],
        "progress": {"changed": False, "changes": []},
    }
    already_notes = diagnose_policy_report(already, active_quest_ids={3521})
    assert any("already active in g.quest_log" in note for note in already_notes)
    assert "already in g.quest_log" in _policy_replan_reason(already)


def test_policy_diagnosis_surfaces_runtime_errors_and_wrong_turn_in_npc():
    runtime = diagnose_policy_report(
        {
            "reason": "error",
            "error": (
                "Traceback (most recent call last):\n"
                '  File "<policy>", line 2, in policy\n'
                "NameError: name 'context' is not defined\n"
            ),
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("g.decision_brief" in note and "no context variable" in note for note in runtime)

    inventory_shape = diagnose_policy_report(
        {
            "reason": "error",
            "error": (
                "Traceback (most recent call last):\n"
                '  File "<policy>", line 3, in policy\n'
                "KeyError: 'required_by_active_quest'\n"
            ),
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any(
        "g.inventory entries contain guid" in note
        and "g.inventory_details['items']" in note
        for note in inventory_shape
    )

    dict_access = diagnose_policy_report(
        {
            "reason": "error",
            "error": (
                "AttributeError: 'dict' object has no attribute "
                "'suggested_target_waypoint'\n"
            ),
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any(
        "is a dict, not an object" in note and ".get('suggested_target_waypoint')" in note
        for note in dict_access
    )

    wrong_npc = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "timeout"},
            "progress": {"changed": False, "changes": []},
            "failed_actions": [
                {
                    "action": "choose_reward",
                    "reason": "timeout",
                    "args": [
                        {"name": "Melithar Staghelm", "guid": "0x1234"},
                        457,
                        0,
                    ],
                }
            ],
        },
        active_quests=[
            {
                "quest_id": 457,
                "title": "The Balance of Nature",
                "speak_with": ["Conservator Ilthalaine"],
                "complete": True,
            }
        ],
    )
    assert any(
        "Melithar Staghelm" in note and "Conservator Ilthalaine" in note
        for note in wrong_npc
    )

    bad_cast = diagnose_policy_report(
        {
            "reason": "timeout",
            "progress": {"changed": True, "changes": ["combat"]},
            "failed_actions": [
                {
                    "action": "cast",
                    "reason": "equipped_item_class_mainhand",
                    "args": [2098],
                }
            ],
        }
    )
    assert any(
        "cast was rejected" in note and "g.me['spellbook']" in note for note in bad_cast
    )
    no_power = diagnose_policy_report(
        {
            "reason": "finished",
            "progress": {"changed": True, "changes": ["combat"]},
            "failed_actions": [
                {"action": "cast", "reason": "no_power", "args": [78]}
            ],
        }
    )
    assert any(
        "power_type" in note and "g.me['rage']" in note and "power_cost" in note
        for note in no_power
    )
    wrong_target = diagnose_policy_report(
        {
            "reason": "finished",
            "progress": {"changed": True, "changes": ["combat"]},
            "failed_actions": [
                {"action": "cast", "reason": "bad_targets", "args": [635]}
            ],
        }
    )
    assert any(
        "cast was rejected" in note and "friendly target" in note for note in wrong_target
    )
    assert any("g.cast(spell_id, target)" in note for note in wrong_target)
    missing_attack = diagnose_policy_report(
        {
            "reason": "error",
            "progress": {"changed": True, "changes": ["position"]},
            "failed_actions": [
                {
                    "action": "attack",
                    "reason": "invalid_arguments",
                    "detail": "missing a required argument: 'guid'",
                }
            ],
        }
    )
    assert any(
        "g.attack requires the observed target" in note and "g.attack(target)" in note
        for note in missing_attack
    )
    incompatible_equipment = diagnose_policy_report(
        {
            "reason": "finished",
            "progress": {"changed": True, "changes": ["combat"]},
            "failed_actions": [
                {
                    "action": "cast",
                    "reason": "equipped_item_class_mainhand",
                    "args": [78],
                }
            ],
        }
    )
    assert any(
        "currently equipped item is not accepted" in note
        and "g.repair_item" in note
        and "durability" in note
        for note in incompatible_equipment
    )

    no_item = diagnose_policy_report(
        {
            "result": {"result": "killed_no_loot", "target": "Young Thistle Boar"},
            "progress": {"changed": True, "changes": ["combat"]},
        },
        active_quests=[
            {
                "quest_id": 459,
                "objective_progress": [
                    {"kind": "item", "label": "Fel Moss", "complete": False}
                ],
            }
        ],
    )
    assert any("produced none of the required quest item" in note for note in no_item)

    move_only = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "arrived"},
            "progress": {"changed": True, "changes": ["position"]},
            "execution": {"saved_skill": "collect_fel_moss"},
            "failed_actions": [],
        },
        active_quests=[
            {
                "quest_id": 459,
                "objective_progress": [
                    {"kind": "item", "label": "Fel Moss", "complete": False}
                ],
            }
        ],
    )
    assert any("saved collection skill is not proven" in note for note in move_only)

    empty_return = diagnose_policy_report(
        {
            "reason": "finished",
            "result": None,
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("finished without returning a result" in note for note in empty_return)


def test_policy_diagnosis_explains_import_apostrophe_and_partial_move_failures():
    missing_import = diagnose_policy_report(
        {
            "reason": "error",
            "error": "NameError: name 'random' is not defined\n",
            "progress": {"changed": False, "changes": []},
        }
    )
    quoted_name = diagnose_policy_report(
        {
            "reason": "error",
            "error": "policy rejected:\nline 5: syntax error: unterminated string literal\n",
            "progress": {"changed": False, "changes": []},
        }
    )
    partial = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {
                "result": "partial",
                "planned_path_yards": 130.1,
                "remaining_yards": 10.1,
            },
            "progress": {"changed": True, "changes": ["position"]},
        }
    )
    list_index = diagnose_policy_report(
        {
            "reason": "error",
            "error": (
                "Traceback (most recent call last):\n"
                '  File "<policy>", line 4, in policy\n'
                "TypeError: list indices must be integers or slices, not str\n"
            ),
            "progress": {"changed": True, "changes": ["position"]},
        }
    )
    dict_zero = diagnose_policy_report(
        {
            "reason": "error",
            "error": "KeyError: 0\n",
            "progress": {"changed": False, "changes": []},
        }
    )
    list_target = diagnose_policy_report(
        {
            "reason": "error",
            "error": (
                "Traceback (most recent call last):\n"
                '  File "<policy>", line 6, in policy\n'
                "GameError: TypeError: unhashable type: 'list'\n"
            ),
            "progress": {"changed": True, "changes": ["position"]},
        }
    )

    assert any("import random" in note for note in missing_import)
    assert any("double quotes" in note and "apostrophe" in note for note in quoted_name)
    assert any("continue g.move_to" in note for note in partial)
    assert any("g.nearest" in note and "returns a list" in note for note in list_index)
    assert any("indexed a dict with [0]" in note for note in dict_zero)
    assert any("target = matches[0]" in note for note in list_target)


def test_policy_diagnosis_handles_active_quest_list_and_cast_timeout_fight_exit():
    dialog = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {
                "result": "observed",
                "dialog_kind": "quest_list",
                "quests": [{"quest_id": 54}, {"quest_id": 62}],
            },
            "progress": {"changed": False, "changes": []},
        },
        active_quest_ids={54},
        active_quests=[
            {
                "quest_id": 54,
                "title": "Report to Goldshire",
                "objective_text": (
                    "Take Marshal McBride's Documents to Marshal Dughan in Goldshire."
                ),
                "speak_with": ["Marshal Dughan"],
                "speak_with_role": "objective",
                "complete": False,
            }
        ],
    )
    fight = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "no_lootable_corpse_observed"},
            "progress": {"changed": True, "changes": ["combat"]},
            "failed_actions": [{"action": "cast", "reason": "timeout", "spell": 522}],
        }
    )

    assert any(
        "active quest(s) [54]" in note
        and "g.complete_quest" in note
        and "[62]" in note
        for note in dialog
    )
    assert any("cast timed out" in note and "autoattacking" in note for note in fight)
    assert any("must not end the fight loop" in note for note in fight)


def test_policy_replan_reason_detects_explicit_requests_and_stalled_timeouts():
    assert (
        _policy_replan_reason(
            {
                "reason": "finished",
                "result": {"result": "needs_replan", "reason": "inventory full"},
                "progress": {"changed": False},
            }
        )
        == "inventory full"
    )
    assert (
        _policy_replan_reason(
            {
                "reason": "finished",
                "result": {"status": "replan", "reason": "target was a friendly NPC"},
                "progress": {"changed": False},
            }
        )
        == "target was a friendly NPC"
    )
    assert (
        _policy_replan_reason(
            {
                "reason": "finished",
                "result": {"result": "ok"},
                "progress": {"changed": True},
            }
        )
        is None
    )
    assert (
        _policy_replan_reason({"reason": "timeout", "progress": {"changed": False}})
        == "policy timeout without observed progress"
    )
    assert _policy_replan_reason({"reason": "timeout", "progress": {"changed": True}}) is None
    oscillation = _policy_replan_reason(
        {
            "reason": "finished",
            "result": {"result": "arrived"},
            "progress": {"changed": False, "oscillation": True},
        }
    )
    assert oscillation is not None
    assert "recently visited location" in oscillation
    assert (
        _policy_replan_reason(
            {
                "reason": "finished",
                "result": {"result": "arrived"},
                "progress": {"changed": True, "oscillation": True},
            }
        )
        is None
    )
    no_path = _policy_replan_reason(
        {
            "reason": "finished",
            "result": {"result": "no_path"},
            "failed_actions": [
                {
                    "action": "explore",
                    "reason": "no reachable walkable point along that heading",
                }
            ],
            "progress": {"changed": False},
        }
    )
    assert no_path is not None and "no reachable path" in no_path
    no_route = _policy_replan_reason(
        {
            "reason": "finished",
            "result": None,
            "failed_actions": [
                {
                    "action": "move_to",
                    "result": "no_path",
                    "reason": "no route",
                }
            ],
            "progress": {"changed": False},
        }
    )
    assert no_route is not None and "no reachable path" in no_route
    assert (
        _policy_replan_reason(
            {
                "reason": "finished",
                "result": {"result": "quest_already_accepted"},
                "progress": {"changed": False},
            }
        )
        == "policy ended with quest_already_accepted and no observed progress"
    )
    assert (
        _policy_replan_reason(
            {
                "reason": "finished",
                "result": {"result": "not_in_log"},
                "progress": {"changed": False},
            }
        )
        == "policy ended with not_in_log and no observed progress"
    )
    assert (
        _policy_replan_reason(
            {
                "reason": "finished",
                "result": {
                    "result": "opened",
                    "kind": "gossip",
                    "quests": [{"quest_id": 179}],
                },
                "progress": {"changed": False},
            },
            quest_log={179: {"counts": [0]}},
        )
        == "dialog only offered quests already in g.quest_log"
    )


def test_next_test_repeat_detection_catches_extended_paraphrase():
    previous = "Move to a safer location away from the hostile cluster."
    repeated = (
        "Move to a safer location away from the hostile cluster and search for a "
        "different target to grind XP and gear."
    )
    assert _next_test_is_repeat(previous, repeated) is True
    assert _next_test_is_repeat(
        previous,
        "Move north 60 yards toward the visible quest giver and re-check nearby targets.",
    ) is False


def test_reflection_rejection_options_use_client_observed_state():
    options = _reflection_rejection_options(
        {
            "decision_brief": {
                "preferred_heading": "south",
                "safe_explore_heading": "northwest",
                "suggested_search_waypoint": {
                    "name": "Mine",
                    "x": 10.0,
                    "y": 20.0,
                    "z": 30.0,
                },
                "observed_creature_matches": [{"name": "Grell"}],
            },
            "last_quest_giver": {
                "name": "Sten Stoutarm",
                "x": -6214.85,
                "y": 328.18,
                "z": 383.67,
                "available": True,
            },
        }
    )
    assert any("g.explore('south'" in option for option in options)
    assert any("g.explore('northwest'" in option for option in options)
    assert any(
        "Sten Stoutarm" in option
        and "g.move_to(-6214.85, 328.18, 383.67)" in option
        for option in options
    )
    assert any("g.move_to(10, 20, 30)" in option and "Mine" in option for option in options)
    assert any("Grell" in option for option in options)

    at_giver = _reflection_rejection_options(
        {
            "current_state": {
                "me": {"position": {"x": -6214.85, "y": 328.18, "z": 383.49}},
                "quest_log": {"170": {}},
                "current_quest_offers": [3107],
                "dialog": {
                    "kind": "gossip",
                    "quests": [{"quest_id": 3107, "title": "Consecrated Rune"}],
                },
            },
            "last_quest_giver": {
                "name": "Sten Stoutarm",
                "x": -6214.85,
                "y": 328.18,
                "z": 383.67,
                "available": True,
            },
        }
    )
    assert any(
        "accept fresh quest offer(s) [3107]" in option and "Sten Stoutarm" in option
        for option in at_giver
    )
    assert not any("g.move_to(-6214.85" in option for option in at_giver)

    no_open_dialog = _reflection_rejection_options(
        {
            "current_state": {
                "me": {"position": {"x": -6214.85, "y": 328.18, "z": 383.49}},
                "quest_log": {"170": {}},
            },
            "last_quest_giver": {
                "name": "Sten Stoutarm",
                "x": -6214.85,
                "y": 328.18,
                "z": 383.67,
                "available": True,
            },
        }
    )
    assert any(
        "talk to the nearby last observed quest giver 'Sten Stoutarm' without moving"
        in option
        for option in no_open_dialog
    )
    assert not any("g.move_to(-6214.85" in option for option in no_open_dialog)


def test_reflection_repeat_repair_rewrites_satisfied_giver_move():
    previous = "Move to the last observed quest giver 'Sten Stoutarm' and talk to them."
    context = {
        "current_state": {
            "me": {"position": {"x": -6214.85, "y": 328.18, "z": 383.49}},
            "quest_log": {"170": {}},
        },
        "last_quest_giver": {
            "name": "Sten Stoutarm",
            "x": -6214.85,
            "y": 328.18,
            "z": 383.67,
            "available": True,
        },
    }
    repaired = _reflection_repeat_repair(context, previous, previous)
    assert repaired is not None
    assert repaired.startswith(
        "Talk to the nearby last observed quest giver 'Sten Stoutarm' without moving"
    )

    away = copy.deepcopy(context)
    away["current_state"]["me"]["position"] = {"x": 0, "y": 0, "z": 0}
    assert _reflection_repeat_repair(away, previous, previous) is None

    offered = copy.deepcopy(context)
    offered["current_state"]["current_quest_offers"] = [3107]
    assert _reflection_repeat_repair(offered, previous, previous) == (
        "Accept fresh quest offer(s) [3107] from the open dialog, then verify g.quest_log."
    )


def test_diagnose_policy_report_handles_no_route_move_failure():
    notes = diagnose_policy_report(
        {
            "reason": "finished",
            "failed_actions": [
                {
                    "action": "move_to",
                    "result": "no_path",
                    "reason": "no route",
                }
            ],
            "progress": {"changed": False},
        }
    )
    assert any("rejected the destination as unreachable" in note for note in notes)


def test_diagnose_policy_report_explains_dialog_offer_keys():
    notes = diagnose_policy_report(
        {
            "reason": "error",
            "error": "KeyError: 'available_quests'",
            "failed_actions": [],
            "progress": {"changed": False},
        }
    )
    assert any(
        "g.dialog has no 'available_quests'" in note
        and "g.accept_quest(npc, quest_id)" in note
        for note in notes
    )


def test_recent_creature_sightings_group_types_and_keep_less_common_mobs():
    sightings = [
        {
            "name": "Coldridge Mountaineer",
            "entry": 853,
            "type": "creature",
            "npc_flags": 0,
            "faction_template": 57,
            "yards": 5.0 + index,
            "bearing": "north",
            "position": {"x": index, "y": 0, "z": 0},
        }
        for index in range(12)
    ] + [
        {
            "name": "Ragged Young Wolf",
            "entry": 705,
            "type": "creature",
            "npc_flags": 0,
            "faction_template": 32,
            "level": 4,
            "yards": 70.0,
            "bearing": "west",
            "position": {"x": -70, "y": 0, "z": 0},
        },
        {
            "name": "Vendor",
            "entry": 78,
            "type": "creature",
            "npc_flags": 4,
            "is_vendor": True,
            "faction_template": 12,
            "yards": 30.0,
            "bearing": "east",
            "position": {"x": 30, "y": 0, "z": 0},
        },
        {
            "name": "Kharanos",
            "entry": 1572,
            "type": "gameobject",
            "yards": 1.0,
        },
    ]

    summary = _summarize_creature_sightings(sightings)
    assert [item["name"] for item in summary] == [
        "Coldridge Mountaineer",
        "Vendor",
        "Ragged Young Wolf",
    ]
    assert summary[0]["count"] == 12 and summary[0]["yards"] == 5.0
    assert summary[1]["is_vendor"] is True
    assert summary[2]["npc_flags"] == 0 and summary[2]["faction_template"] == 32
    assert summary[2]["level"] == 4


def test_situation_surfaces_remembered_vendors_for_selling():
    situation = summarize_situation(
        {"me": {"map": 1}, "spatial": {"recent_creature_sightings": []}},
        [],
        {},
        {"map": 1, "zone_map": {}},
        [],
        all_creature_sightings=[
            {
                "name": "Known Vendor",
                "entry": 78,
                "type": "creature",
                "is_vendor": True,
                "can_repair": True,
                "npc_flags": 16388,
                "yards": 85.0,
                "bearing": "west",
                "position": {"x": -85, "y": 0, "z": 0},
            }
        ],
    )
    assert situation["visible_vendors"] == []
    assert situation["known_vendors"] == [
        {
            "name": "Known Vendor",
            "entry": 78,
            "yards": 85.0,
            "bearing": "west",
            "position": {"x": -85, "y": 0, "z": 0},
        }
    ]
    assert situation["known_repairers"] == [
        {
            "name": "Known Vendor",
            "entry": 78,
            "yards": 85.0,
            "bearing": "west",
            "position": {"x": -85, "y": 0, "z": 0},
        }
    ]


def test_quest_text_matches_client_observed_creatures_without_suggesting_quest_npcs():
    quest = {
        "quest_id": 218,
        "complete": False,
        "objective_text": (
            "Grelin Whitebeard wants you to kill Grik'nir the Cold, and retrieve his journal."
        ),
        "speak_with": ["Grelin Whitebeard"],
        "item_targets": [{"item_id": 2004, "count": 1}],
    }
    sightings = [
        {
            "name": "Grelin Whitebeard",
            "entry": 786,
            "type": "creature",
            "level": 5,
            "yards": 20,
            "bearing": "south",
        },
        {
            "name": "Frostmane Troll Whelp",
            "entry": 706,
            "type": "creature",
            "level": 4,
            "yards": 220,
            "bearing": "southwest",
        },
        {
            "name": "Grik'nir the Cold",
            "entry": 808,
            "type": "creature",
            "level": 5,
            "yards": 260,
            "bearing": "southwest",
        },
        {
            "name": "Rabbit",
            "entry": 721,
            "type": "creature",
            "level": 1,
            "yards": 5,
            "bearing": "north",
        },
    ]

    matches = _quest_observed_creature_matches(
        quest,
        "My journal! They took it away to the cave. You've had some luck with the trolls.",
        sightings,
    )

    assert [match["name"] for match in matches] == ["Grik'nir the Cold", "Frostmane Troll Whelp"]
    assert matches[0]["level"] == 5
    assert "grik" in matches[0]["matched_quest_terms"]
    assert matches[0]["direct_target_match"] is True
    assert matches[1]["direct_target_match"] is False


def test_delivery_quest_targets_its_speak_with_npc_not_a_name_inside_the_item_label(tmp_path):
    client_state = {
        "me": {"map": 0, "level": 4},
        "nearby": [],
        "spatial": {"recent_creature_sightings": []},
        "quest_log": {"54": {"counts": [0, 0, 0, 0], "complete": False}},
        "quest_targets": {
            "54": {
                "objective_text": (
                    "Take Marshal McBride's Documents to Marshal Dughan in Goldshire."
                ),
                "speak_with": ["Marshal Dughan"],
                "speak_with_role": "objective",
                "kill_targets": [],
                "item_targets": [{"item_id": 745, "count": 1}],
            }
        },
        "quests": {
            "54": {
                "title": "Report to Goldshire",
                "objective_text": (
                    "Take Marshal McBride's Documents to Marshal Dughan in Goldshire."
                ),
                "details": "Goldshire lies along the southern road, past the border gates.",
                "objective_progress": [
                    {
                        "kind": "item",
                        "item_id": 745,
                        "label": "Marshal McBride's Documents",
                        "current": 0,
                        "required": 1,
                        "remaining": 1,
                        "complete": False,
                    }
                ],
            }
        },
    }
    active = active_quest_summaries(client_state)
    sightings = [
        {
            "name": "Marshal McBride",
            "entry": 197,
            "type": "creature",
            "level": 10,
            "yards": 30,
            "bearing": "north",
            "position": {"x": -8900.0, "y": -160.0, "z": 82.0},
        },
        {
            "name": "Marshal Dughan",
            "entry": 240,
            "type": "creature",
            "level": 12,
            "yards": 200,
            "bearing": "south",
            "position": {"x": -9465.5, "y": 74.0, "z": 56.6},
        },
    ]
    situation = summarize_situation(
        client_state,
        active,
        {},
        {"map": 0, "zone_map": {}},
        [],
        all_creature_sightings=sightings,
    )
    memory = AgentMemory(tmp_path, agent_id="Evelyn")
    runner = AgentRunner(offline_client(), ScriptedBackend([]), memory, goal="Deliver the mail")
    try:
        assert active[0]["speak_with"] == ["Marshal Dughan"]
        assert situation["active_quests"][0]["observed_creature_matches"] == []
        brief = runner._live_decision_brief(active, situation)
        assert "Marshal Dughan (quest 54)" in brief["policy_instruction"]
        assert "Marshal McBride" not in brief["policy_instruction"]
        assert any(
            "Marshal Dughan" in line and "possessive item label" in line
            for line in brief["required_next"]
        )
    finally:
        memory.close()


def test_live_decision_brief_turns_an_open_active_quest_list_into_complete_quest(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Evelyn")
    runner = AgentRunner(offline_client(), ScriptedBackend([]), memory, goal="Deliver")
    active_quests = [
        {
            "quest_id": 54,
            "title": "Report to Goldshire",
            "complete": False,
            "objective_text": (
                "Take Marshal McBride's Documents to Marshal Dughan in Goldshire."
            ),
            "kill_targets": [],
            "item_targets": [{"item_id": 745, "count": 1}],
            "objective_progress": [],
            "speak_with": ["Marshal Dughan"],
            "speak_with_role": "objective",
            "direction_hints": [],
        }
    ]
    situation = {
        "active_quests": [{"quest_id": 54, "observed_creature_matches": []}],
        "visible_quest_givers": [],
        "health": {"current": 60, "max": 60},
    }
    dialog = {
        "kind": "quest_list",
        "guid": 123,
        "quests": [
            {"quest_id": 54, "title": "Report to Goldshire"},
            {"quest_id": 62, "title": "The Fargodeep Mine"},
        ],
    }
    try:
        brief = runner._live_decision_brief(active_quests, situation, dialog=dialog)
        assert brief["open_quest_dialog"]["active_quest_ids"] == [54]
        assert brief["open_quest_dialog"]["fresh_offer_ids"] == [62]
        assert "g.complete_quest" in brief["policy_instruction"]
        assert "[62]" in brief["policy_instruction"]
        assert "Do not call talk_to again" in brief["policy_instruction"]
        required_first = brief["required_next"][0]
        assert "active quest(s) [54]" in required_first and "g.complete_quest" in required_first
    finally:
        memory.close()


def test_live_decision_brief_turns_an_open_quest_details_into_accept_quest(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Evelyn")
    runner = AgentRunner(offline_client(), ScriptedBackend([]), memory, goal="Quest")
    situation = {
        "active_quests": [],
        "visible_quest_givers": [],
        "health": {"current": 60, "max": 60},
    }
    dialog = {
        "kind": "quest_details",
        "guid": 123,
        "quest_id": 62,
        "title": "The Fargodeep Mine",
    }
    try:
        brief = runner._live_decision_brief([], situation, dialog=dialog)
        assert brief["open_quest_dialog"]["kind"] == "quest_details"
        assert brief["open_quest_dialog"]["fresh_offer_ids"] == [62]
        assert "g.accept_quest(npc, 62)" in brief["policy_instruction"]
        assert "Do not call talk_to again" in brief["policy_instruction"]
        assert "fresh quest(s) [62]" in brief["required_next"][0]
    finally:
        memory.close()


def test_live_decision_brief_flags_active_attackers_before_returning(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Daria")
    runner = AgentRunner(offline_client(), ScriptedBackend([]), memory, goal="Travel")
    situation = {
        "active_quests": [],
        "visible_quest_givers": [],
        "health": {"current": 46, "max": 96},
        "attackers": [
            {
                "guid": "0xF1300002C20003CF",
                "name": "Frostmane Troll Whelp",
                "distance": 2.0,
                "health": 100,
            }
        ],
    }
    try:
        brief = runner._live_decision_brief([], situation)
        assert brief["attackers"][0]["name"] == "Frostmane Troll Whelp"
        assert "Active attackers: Frostmane Troll Whelp" in brief["policy_instruction"]
        assert "g.me['attackers']" in brief["policy_instruction"]
        assert "currently under attack" in brief["required_next"][0]
    finally:
        memory.close()


def test_context_and_brief_surface_discoverable_vendors(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            name="Vendor",
            position=Position(3, 0, 0),
            fields={
                F.UNIT_NPC_FLAGS: 4,
                F.UNIT_HEALTH: 100,
                F.UNIT_MAXHEALTH: 100,
            },
        )
        client.objects.objects[3] = WorldObject(
            3,
            "creature",
            name="Giver",
            position=Position(4, 0, 0),
            fields={
                F.UNIT_NPC_FLAGS: 2,
                F.UNIT_HEALTH: 100,
                F.UNIT_MAXHEALTH: 100,
            },
        )
        client.questgiver_statuses[3] = "available"
        client.journal.record("entered_world", map=0, position={"x": 0, "y": 0, "z": 0})
        client.journal.record(
            "appeared",
            guid="0xF130000000000100",
            type="creature",
            entry=78,
            name="Previously Seen Vendor",
            npc_flags=4,
            position={"x": -80, "y": 0, "z": 0},
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert context["client_state"]["visible_vendors"][0]["name"] == "Vendor"
            assert context["situation"]["visible_vendors"][0]["name"] == "Vendor"
            assert context["situation"]["known_vendors"][0]["name"] == (
                "Previously Seen Vendor"
            )
            assert [unit["name"] for unit in runner.api.visible_vendors] == ["Vendor"]
            assert [unit["name"] for unit in runner.api.sightings(is_vendor=True)] == [
                "Previously Seen Vendor"
            ]
            assert [unit["name"] for unit in runner.api.visible_quest_givers] == ["Giver"]
            brief = runner._live_decision_brief(
                context["active_quests"], context["situation"]
            )
            assert brief["visible_vendors"][0]["name"] == "Vendor"
            assert brief["known_vendors"][0]["name"] == "Previously Seen Vendor"
            prompt = system_prompt()
            assert "g.sell_item(" in prompt
            assert "total across all stacks" in prompt
            assert "is_vendor=True" in prompt
            assert "g.sightings(is_vendor=True)" in prompt
        finally:
            memory.close()

    asyncio.run(scenario())


def test_context_and_brief_surface_broken_gear_and_discoverable_repairers(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            name="Smith",
            position=Position(3, 0, 0),
            fields={
                F.UNIT_NPC_FLAGS: 16388,
                F.UNIT_HEALTH: 100,
                F.UNIT_MAXHEALTH: 100,
            },
        )
        player = client.objects.objects[1]
        weapon_guid = 0x4000000000000010
        field = int(F.PLAYER_FIELD_INV_HEAD) + 15 * 2
        player.fields[field] = weapon_guid & 0xFFFFFFFF
        player.fields[field + 1] = weapon_guid >> 32
        client.objects.objects[weapon_guid] = WorldObject(
            weapon_guid,
            "item",
            {
                F.OBJECT_ENTRY: 25,
                F.ITEM_DURABILITY: 0,
                F.ITEM_MAXDURABILITY: 20,
            },
        )
        client._item_info[25] = {
            "name": "Worn Shortsword",
            "quality": "normal",
            "category": "Weapon",
            "subtype": "Sword",
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert context["client_state"]["visible_repairers"][0]["name"] == "Smith"
            assert context["situation"]["visible_repairers"][0]["name"] == "Smith"
            assert context["situation"]["broken_equipment"][0]["name"] == (
                "Worn Shortsword"
            )
            brief = runner._live_decision_brief(
                context["active_quests"], context["situation"]
            )
            assert brief["visible_repairers"][0]["name"] == "Smith"
            assert brief["broken_equipment"][0]["entry"] == 25
            assert brief["repairer_waypoint"]["name"] == "Smith"
            assert brief["repairer_waypoint"]["position"]["x"] == 3
            assert "Broken equipped gear observed" in brief["policy_instruction"]
            assert "g.repair_item" in brief["policy_instruction"]
            assert "Smith at (3, 0, 0)" in brief["policy_instruction"]

            remembered = copy.deepcopy(context["situation"])
            remembered["visible_repairers"] = []
            remembered["known_repairers"] = [
                {
                    "name": "Old Smith",
                    "entry": 78,
                    "yards": 180.0,
                    "bearing": "west",
                    "position": {"x": -180, "y": 0, "z": 0},
                }
            ]
            remembered_brief = runner._live_decision_brief([], remembered)
            assert remembered_brief["known_repairers"][0]["name"] == "Old Smith"
            assert remembered_brief["repairer_waypoint"]["name"] == "Old Smith"
            assert remembered_brief["repairer_waypoint"]["position"] == {
                "x": -180,
                "y": 0,
                "z": 0,
            }
            assert remembered_brief["repairer_waypoint"]["requires_continued_movement"] is True
            assert "Old Smith at (-180, 0, 0)" in remembered_brief["policy_instruction"]
            assert (
                "g.decision_brief['repairer_waypoint']['position']"
                in remembered_brief["policy_instruction"]
            )
            assert "result == 'partial'" in remembered_brief["policy_instruction"]
            prompt = system_prompt()
            assert "g.repair_item(" in prompt
            assert "g.repair_items(" in prompt
            assert "can_repair=True" in prompt
            assert "max_durability" in prompt
            assert "do not combine it with npc_flags=2" in prompt
        finally:
            memory.close()

    asyncio.run(scenario())


def test_context_compaction_keeps_one_remembered_repairer_for_broken_gear():
    repairers = [
        {
            "name": "Near Smith",
            "entry": 78,
            "yards": 40.0,
            "bearing": "north",
            "position": {"x": 40, "y": 0, "z": 0},
        },
        {
            "name": "Far Smith",
            "entry": 78,
            "yards": 90.0,
            "bearing": "west",
            "position": {"x": -90, "y": 0, "z": 0},
        },
    ]
    context = {
        "situation": {
            "broken_equipment": [{"slot": 15, "entry": 25, "name": "Worn Shortsword"}],
            "known_repairers": copy.deepcopy(repairers),
        },
        "decision_brief": {
            "broken_equipment": [{"slot": 15, "entry": 25, "name": "Worn Shortsword"}],
            "known_repairers": copy.deepcopy(repairers),
        },
        "filler": "x" * 5000,
    }

    compacted, steps = _compact_prompt_context(context, 1000)

    assert "duplicate_state_prune" in steps
    if "situation" in compacted:
        assert [
            item["name"] for item in compacted["situation"].get("known_repairers", [])
        ] == ["Near Smith"]
    assert [item["name"] for item in compacted["decision_brief"]["known_repairers"]] == [
        "Near Smith"
    ]
    assert compacted["decision_brief"]["broken_equipment"][0]["entry"] == 25


def test_situation_surfaces_quest_text_creature_matches_beyond_the_nearest_sighting_limit():
    client_state = {
        "me": {"map": 1, "level": 3},
        "nearby": [],
        "spatial": {
            "recent_creature_sightings": [
                {
                    "name": "Rabbit",
                    "entry": 721,
                    "type": "creature",
                    "level": 1,
                    "yards": 5,
                    "bearing": "north",
                }
            ]
        },
        "quest_log": {"459": {"counts": [0, 0, 0, 0], "complete": False}},
        "quest_targets": {
            "459": {
                "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
                "speak_with": ["Tarindrella"],
                "kill_targets": [],
                "item_targets": [{"item_id": 3297, "count": 8}],
            }
        },
        "quests": {
            "459": {
                "title": "The Woodland Protector",
                "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
                "details": (
                    "Only the corruption of wicked Fel Moss could cause this. The grells and "
                    "grellkin have infested the area."
                ),
            }
        },
    }
    active = active_quest_summaries(client_state)
    all_creatures = [
        {
            "name": "Grell",
            "entry": 1988,
            "type": "creature",
            "level": 2,
            "yards": 160,
            "bearing": "east",
            "count": 7,
        },
        {
            "name": "Grellkin",
            "entry": 1989,
            "type": "creature",
            "level": 3,
            "yards": 180,
            "bearing": "east",
            "count": 4,
        },
    ]

    situation = summarize_situation(
        client_state,
        active,
        {},
        {"map": 1, "zone_map": {}},
        [],
        all_creature_sightings=all_creatures,
    )

    matches = situation["active_quests"][0]["observed_creature_matches"]
    assert [match["name"] for match in matches] == ["Grell", "Grellkin"]
    assert matches[0]["level"] == 2 and matches[0]["matched_quest_terms"] == ["grells"]


def test_item_world_target_conflict_rejects_item_queries_but_allows_creature_queries():
    active = [
        {
            "quest_id": 459,
            "complete": False,
            "objective_progress": [
                {
                    "kind": "item",
                    "label": "Fel Moss",
                    "item_id": 3297,
                    "complete": False,
                }
            ],
        }
    ]

    by_name = _item_world_target_conflict(
        "async def policy(g):\n    return g.nearest(name='Fel Moss')\n",
        {},
        active,
    )
    by_item_id = _item_world_target_conflict(
        "async def policy(g):\n    return g.sightings(item_id=3297)\n",
        {},
        active,
    )
    creature = _item_world_target_conflict(
        "async def policy(g):\n    return g.nearest(name='Grell', alive=True)\n",
        {},
        active,
    )

    assert by_name and by_name["label"] == "Fel Moss"
    assert by_name["query"] == "g.nearest(name=...)"
    assert by_item_id and by_item_id["item_id"] == 3297
    assert creature is None


def test_spell_cast_conflict_rejects_passive_and_placeholder_spells(monkeypatch):
    catalog = {
        522: {"name": "SPELLDEFENSE (DND)", "description": "", "passive": True},
        585: {"name": "Smite", "description": "Smite an enemy for damage.", "passive": False},
        836: {"name": "LOGINEFFECT", "description": "", "passive": False},
        1752: {
            "name": "Sinister Strike",
            "description": "An instant strike that causes damage.",
            "passive": False,
        },
    }

    def fake_describe(spell_ids):
        return [
            {"id": spell_id, **catalog[spell_id]}
            for spell_id in spell_ids
            if spell_id in catalog
        ]

    monkeypatch.setattr("wowswarm.agent.controller.describe_spells", fake_describe)
    learned = {522, 585, 836, 1752}
    passive = _spell_cast_conflict(
        "async def policy(g, target):\n    await g.cast(522, target)\n",
        {},
        learned,
    )
    placeholder = _spell_cast_conflict(
        "async def policy(g, target):\n    spell_id = 836\n    await g.cast(spell_id, target)\n",
        {},
        learned,
    )
    usable = _spell_cast_conflict(
        "async def policy(g, target):\n    await g.cast(585, target)\n",
        {},
        learned,
    )
    unlearned = _spell_cast_conflict(
        "async def policy(g, target):\n    await g.cast(12345, target)\n",
        {},
        learned,
    )
    named = _spell_cast_conflict(
        "async def policy(g, target):\n    await g.cast('Holy Light', target)\n",
        {},
        learned,
    )
    observed_name = _spell_cast_conflict(
        "async def policy(g, target):\n    await g.cast('Sinister Strike', target)\n",
        {},
        learned,
    )

    assert passive["spell_id"] == 522 and passive["reason"] == "passive_spell"
    assert placeholder["spell_id"] == 836
    assert placeholder["reason"] == "no_effect_description"
    assert usable is None
    assert unlearned["reason"] == "not_in_spellbook"
    assert named["reason"] == "not_spell_id" and named["name"] == "Holy Light"
    assert observed_name is None


def test_prompt_context_budget_compacts_redundant_history_before_live_state():
    sightings = [
        {
            "name": f"Creature {index}",
            "entry": 700 + index,
            "type": "creature",
            "position": {"x": index, "y": 0, "z": 0},
            "yards": index,
            "bearing": "north",
        }
        for index in range(20)
    ]
    context = {
        "goal": "Reach Kharanos",
        "decision_brief": {"required_next": ["Keep moving north"]},
        "active_quests": [{"quest_id": 170, "title": "A New Threat"}],
        "quest_log_entries": [
            {
                "quest_id": 170,
                "title": "A New Threat",
                "objective_text": "Kill 6 Rockjaw Troggs.",
                "details": "D" * 1200,
            }
        ],
        "recent_episodes": [
            {"turn": index, "intent": "Explore", "report": {"result": "finished"}}
            for index in range(5)
        ],
        "observations": {
            "summary": {
                "notable_events": [{"kind": "appeared", "index": index} for index in range(12)]
            }
        },
        "memories": [{"text": f"memory {index}"} for index in range(8)],
        "long_term_memories": [{"text": f"lesson {index}"} for index in range(10)],
        "skills": [{"name": f"skill_{index}"} for index in range(8)],
        "situation": {
            "active_quests": [
                {"quest_id": 170, "objective_text": "Kill Troggs", "details": "x" * 500}
            ],
            "recent_creature_sightings": sightings,
        },
        "client_state": {
            "me": {"position": {"x": 0, "y": 0, "z": 0}, "health": 90},
            "nearby": sightings,
            "quests": {
                170: {
                    "title": "A New Threat",
                    "details": "D" * 1200,
                    "reward_items": [{"id": 1}],
                }
            },
            "spatial": {
                "recent_creature_sightings": sightings,
                "recent_waypoints": sightings,
                "quest_sightings": {170: sightings},
            },
            "inventory_details": {"items": [{"entry": i} for i in range(80)]},
        },
        "map_view": {
            "zone_map": {
                "visited_points": sightings,
                "discovered_subzones": sightings,
                "subzones": sightings,
                "quest_sightings": sightings,
            },
            "world_map": {
                "visited_points": sightings,
                "discovered_zone_locations": sightings,
                "quest_sightings": sightings,
            },
        },
    }
    from wowswarm.agent.controller import _compact_prompt_context, _prompt_context_char_budget

    budget = _prompt_context_char_budget(
        model_input_tokens=30_000,
        base_system_chars=40_000,
        dynamic_system_chars=2_000,
    )
    assert 20_000 < budget < 50_000
    compacted, steps = _compact_prompt_context(context, max_chars=12_000)
    assert steps
    assert len(json.dumps(compacted, ensure_ascii=False)) <= 12_000
    assert compacted["decision_brief"]["required_next"] == ["Keep moving north"]
    assert compacted["client_state"]["me"]["health"] == 90
    assert compacted["quest_log_entries"][0]["quest_id"] == 170
    assert len(compacted["client_state"]["nearby"]) <= 8
    assert len(compacted["recent_episodes"]) <= 3


def test_agent_limits_read_model_input_budget_from_env():
    assert AgentLimits.from_env({}).model_input_tokens == 28_000
    configured = AgentLimits.from_env({"WOWSWARM_MODEL_INPUT_TOKENS": "24000"})
    assert configured.model_input_tokens == 24_000
    with pytest.raises(ValueError):
        AgentLimits.from_env({"WOWSWARM_MODEL_INPUT_TOKENS": "100"})


def test_model_exchange_journals_prompt_compaction_without_event_key_collision(tmp_path):
    async def scenario():
        client = offline_client()
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Check a bounded prompt",
                    "policy": 'async def policy(g):\n    return {"result": "checked"}\n',
                }
            ]
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Stay alive",
            limits=AgentLimits(model_input_tokens=12_000),
        )
        try:
            await runner.run(max_model_calls=1)
            events = client.journal.query(["model_context_compacted"])
            assert events
            assert events[-1]["mode"] == "decision"
            assert events[-1]["trimmed"]
            assert events[-1]["max_chars"] > 0
        finally:
            memory.close()

    asyncio.run(scenario())


def test_stalled_dialog_conflict_requires_completing_or_accepting_observed_offers():
    report = {
        "reason": "finished",
        "result": {
            "result": "observed",
            "dialog_kind": "quest_list",
            "quests": [54, 62],
        },
    }
    active = [{"quest_id": 54, "title": "Report to Goldshire"}]
    talk_only = _stalled_dialog_continuation_conflict(
        "async def policy(g, npc):\n    return await g.talk_to(npc)\n",
        active,
        report,
    )
    complete = _stalled_dialog_continuation_conflict(
        "async def policy(g, npc):\n    return await g.complete_quest(npc, 54)\n",
        active,
        report,
    )
    fresh_only = _stalled_dialog_continuation_conflict(
        "async def policy(g, npc):\n    return await g.talk_to(npc)\n",
        [],
        {
            "reason": "finished",
            "result": {"result": "observed", "dialog_kind": "quest_list", "quests": [62]},
        },
    )
    gossip_fresh = _stalled_dialog_continuation_conflict(
        "async def policy(g, npc):\n    return await g.talk_to(npc)\n",
        [],
        {
            "reason": "finished",
            "result": {
                "result": "observed",
                "dialog_kind": "gossip",
                "quests": [3107],
            },
        },
    )
    accept = _stalled_dialog_continuation_conflict(
        "async def policy(g, npc):\n    return await g.accept_quest(npc, 62)\n",
        [],
        {
            "reason": "finished",
            "result": {"result": "observed", "dialog_kind": "quest_list", "quests": [62]},
        },
    )

    assert talk_only["active_quest_ids"] == [54]
    assert talk_only["fresh_offer_ids"] == [62]
    assert complete is None
    assert fresh_only["fresh_offer_ids"] == [62]
    assert gossip_fresh["fresh_offer_ids"] == [3107]
    assert accept is None


def test_live_decision_brief_handles_fresh_gossip_quest_offer(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Brenna")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        brief = runner._live_decision_brief(
            [],
            {"health": {"current": 80, "max": 80}},
            dialog={
                "kind": "gossip",
                "guid": 123,
                "quests": [{"quest_id": 3107, "title": "Consecrated Rune"}],
            },
        )
        assert brief["open_quest_dialog"] == {
            "kind": "gossip",
            "guid": 123,
            "active_quest_ids": [],
            "fresh_offer_ids": [3107],
        }
        assert "g.accept_quest(npc, 3107)" in brief["policy_instruction"]
    finally:
        memory.close()


def test_policy_diagnosis_redirects_empty_dialog_and_visibility_only_returns():
    dialog = diagnose_policy_report(
        {
            "result": {"result": "opened", "kind": "gossip", "quests": []},
            "progress": {"changed": False, "changes": []},
        },
        active_quest_ids={783},
        active_quests=[
            {
                "quest_id": 783,
                "title": "A Threat Within",
                "objective_text": "Speak with Marshal McBride.",
                "counts": [0, 0, 0, 0],
                "complete": False,
            }
        ],
    )
    assert any("offered no new quest" in note for note in dialog)
    assert any("Speak with Marshal McBride" in note for note in dialog)
    assert not any("call accept_quest in the same policy" in note for note in dialog)

    unseen = diagnose_policy_report(
        {
            "result": {"result": "no_wolves_observed"},
            "progress": {"changed": False, "changes": []},
        },
        active_quest_ids={179},
    )
    assert any("target was not currently visible" in note for note in unseen)

    no_destination = diagnose_policy_report(
        {
            "result": {"result": "no_search_destination"},
            "progress": {"changed": False, "changes": []},
        },
        active_quest_ids={179},
    )
    assert any("target was not currently visible" in note for note in no_destination)

    friendly = diagnose_policy_report(
        {
            "result": {"result": "failed", "reason": "no_lootable_corpse_observed"},
            "progress": {"changed": False, "changes": []},
            "failed_actions": [
                {
                    "action": "attack",
                    "args": [{"name": "Coldridge Mountaineer", "type": "creature"}],
                    "reason": "server_rejected",
                }
            ],
        },
        active_quest_ids={179},
    )
    assert any("on Coldridge Mountaineer" in note and "friendly" in note for note in friendly)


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
        "spatial": {
            "recent_creature_sightings": [
                {
                    "name": "Ragged Young Wolf",
                    "entry": 705,
                    "type": "creature",
                    "yards": 98.0,
                    "bearing": "west",
                    "position": {"x": -6303.0, "y": 262.0, "z": 382.0},
                }
            ]
        },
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
    assert situation["recent_creature_sightings"][0]["name"] == "Ragged Young Wolf"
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
                ].split("\nUse the observations", 1)[0]
        )
        assert feedback["active_quest_ids_in_log"] == [7]
        assert "already accepted" in feedback["quest_state_note"]
        assert context["active_quests"][0]["objective_text"] == (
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
    assert "Do not invent coordinates or random destinations" in prompt
    assert 'g.quest_targets.get(quest_id, {}).get("direction_hints")' in prompt
    assert "POLICY TEMPLATES" in prompt and "g.quest_targets" in prompt
    assert "g.inventory_details" in prompt and "g.work_plan" in prompt
    assert "ROBUST POLICY EXECUTION" in prompt and "needs_replan" in prompt
    assert "neither 0 nor nonzero proves" in prompt
    assert "never infer that a unit is friendly" in prompt
    assert "or hostile from npc_flags" in prompt
    assert 'if moved["result"] == "partial":' in prompt
    assert "g.time_remaining > 10" in prompt
    assert "One call is one\nchunk, not a complete search" in prompt
    assert "Use double quotes around text containing an apostrophe" in prompt
    assert "Allowed modules must be imported explicitly" in prompt
    assert "self_cast" not in prompt
    assert "pass g.me" in prompt
    assert "await g.cast(spell_id, current)" in prompt
    reflection_prompt = long_term_reasoning_prompt(max_turns=3)
    assert "work_plan" in reflection_prompt and "inventory_details" in reflection_prompt
    assert "up to 3 model calls" in reflection_prompt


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
        assert "initial_position" in system_prompt()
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
                    "direction_hints": [],
                "counts": [0, 0, 0, 0],
                "complete": False,
                "speak_with": ["Marshal McBride"],
                    "speak_with_role": "objective",
                "kill_targets": [],
                "item_targets": [],
                "objective_progress": [],
            }
        ]
        system = backend.requests[0][0]["content"]
        assert "ACCEPTED QUESTS" in system
        assert "Quest 783 A Threat Within: Speak with Marshal McBride." in system
        memory.close()

    asyncio.run(scenario())


def test_model_receives_full_quest_log_entries_with_rewards_and_progress(tmp_path):
    async def scenario():
        client = offline_client()
        client._creature_names[2031] = "Young Nightsaber"
        client._creature_names[1984] = "Young Thistle Boar"
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 456
        me.fields[QUEST_LOG_START + 1] = 4 | (4 << 6)
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[456] = {
            "quest_id": 456,
            "quest_method": 2,
            "quest_level": 2,
            "zone_or_sort": 188,
            "title": "The Balance of Nature",
            "objective_text": "Kill 7 Young Nightsabers and 4 Young Thistle Boars.",
            "details": "The spring rains were particularly heavy. Thin the populations.",
            "end_text": "Nature's balance is restored.",
            "money_reward": 35,
            "max_level_money_reward": 90,
            "reward_spell": 0,
            "next_quest_in_chain": 0,
            "rewards": [{"item": 0, "item_count": 0}],
            "choice_rewards": [
                {"item": 5394, "item_count": 1},
                {"item": 11187, "item_count": 1},
            ],
            "objectives": [
                {
                    "creature_id": 2031,
                    "kill_count": 7,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
                {
                    "creature_id": 1984,
                    "kill_count": 4,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
            ],
            "objective_texts": ["", "", "", ""],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend([{"action": "finish", "summary": "done"}])
        runner = AgentRunner(client, backend, memory, goal="Quest")

        await runner.run(max_model_calls=1)

        context = json.loads(backend.requests[0][1]["content"])
        assert "quest_log_entries" not in context["client_state"]
        assert len(context["quest_log_entries"]) == 1
        entry = context["quest_log_entries"][0]
        assert entry["quest_id"] == 456 and entry["title"] == "The Balance of Nature"
        assert entry["quest_level"] == 2
        assert entry["details"].startswith("The spring rains")
        assert entry["end_text"] == "Nature's balance is restored."
        assert entry["objectives"][0]["remaining"] == 3
        assert entry["objectives"][1]["complete"] is True
        assert entry["rewards"] == {
            "money_copper": 35,
            "max_level_money_copper": 90,
            "choice_items": [
                {"item_id": 5394, "count": 1},
                {"item_id": 11187, "count": 1},
            ],
        }
        assert len(json.dumps(context["quest_log_entries"], separators=(",", ":"))) < (
            MAX_FULL_QUEST_LOG_CHARS
        )
        memory.close()

    asyncio.run(scenario())


def test_full_quest_log_entries_stay_within_the_context_budget():
    from types import SimpleNamespace

    client = SimpleNamespace(
        _creature_names={},
        _item_info={},
        objects=SimpleNamespace(objects={}),
    )
    quest_log = {
        quest_id: {"counts": [0, 0, 0, 0], "complete": False}
        for quest_id in range(1, 7)
    }
    full_quests = {
        quest_id: {
            "quest_id": quest_id,
            "title": f"Quest {quest_id}",
            "quest_level": quest_id,
            "objective_text": "Kill 10 targets. " * 40,
            "details": "Quest details. " * 100,
            "objectives": [
                {
                    "creature_id": 1000 + quest_id,
                    "kill_count": 10,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
            "rewards": [{"item": 100 + quest_id, "item_count": 1}],
            "choice_rewards": [{"item": 200 + quest_id, "item_count": 1}],
            "money_reward": 25,
        }
        for quest_id in range(1, 7)
    }

    entries = _full_quest_log_entries(quest_log, full_quests, client)

    assert 1 <= len(entries) <= 4
    assert len(json.dumps(entries, separators=(",", ":"))) <= MAX_FULL_QUEST_LOG_CHARS


def test_objective_target_conflict_flags_only_the_finished_creature_id():
    active_quests = [
        {
            "quest_id": 456,
            "objective_progress": [
                {
                    "kind": "kill",
                    "label": "Young Nightsaber",
                    "creature_id": 2031,
                    "current": 5,
                    "required": 7,
                    "remaining": 2,
                    "complete": False,
                },
                {
                    "kind": "kill",
                    "label": "Young Thistle Boar",
                    "creature_id": 1984,
                    "current": 4,
                    "required": 4,
                    "remaining": 0,
                    "complete": True,
                },
            ],
        }
    ]
    both = _objective_target_conflict(
        "async def policy(g):\n"
        "    return g.nearest(entry=[2031, 1984], alive=True, radius=150)\n",
        {},
        active_quests,
    )
    assert both["completed"][0]["creature_id"] == 1984
    assert [item["creature_id"] for item in both["remaining"]] == [2031]

    only_remaining = _objective_target_conflict(
        "async def policy(g):\n"
        "    return g.nearest(entry=[2031], alive=True, radius=150)\n",
        {},
        active_quests,
    )
    assert only_remaining is None

    variable_targets = _objective_target_conflict(
        "async def policy(g):\n"
        "    ids = [2031, 1984]\n"
        "    return g.nearest(entry=ids, alive=True, radius=150)\n",
        {},
        active_quests,
    )
    assert variable_targets["completed"][0]["creature_id"] == 1984

    parameter_targets = _objective_target_conflict(
        "async def policy(g, creature_ids):\n"
        "    return g.nearest(entry=creature_ids, alive=True, radius=150)\n",
        {"creature_ids": [2031, 1984]},
        active_quests,
    )
    assert parameter_targets["completed"][0]["creature_id"] == 1984

    by_name = _objective_target_conflict(
        'async def policy(g):\n    return g.nearest(name="Young Thistle Boar", alive=True)\n',
        {},
        active_quests,
    )
    assert by_name["completed"][0]["creature_id"] == 1984


def test_runner_rejects_a_policy_targeting_a_completed_objective_before_execution(tmp_path):
    async def scenario():
        client = offline_client()
        client._creature_names[2031] = "Young Nightsaber"
        client._creature_names[1984] = "Young Thistle Boar"
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 456
        me.fields[QUEST_LOG_START + 1] = 5 | (4 << 6)
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[456] = {
            "quest_id": 456,
            "quest_method": 2,
            "title": "The Balance of Nature",
            "objective_text": "Kill 7 Young Nightsabers and 4 Young Thistle Boars.",
            "objectives": [
                {
                    "creature_id": 2031,
                    "kill_count": 7,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
                {
                    "creature_id": 1984,
                    "kill_count": 4,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Hunt",
                    "policy": (
                        "async def policy(g):\n"
                        "    return g.nearest(entry=[2031, 1984], alive=True, radius=150)\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete the quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished" and result.policy_runs == 0
            rejected = client.journal.query(["objective_target_rejected"])[-1]
            assert rejected["completed_creature_id"] == 1984
            assert rejected["remaining_creature_ids"] == [2031]
            system = backend.requests[1][0]["content"]
            assert "OBJECTIVE TARGET FILTER" in system
            assert "Policy rejected before execution" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_rejects_an_inventory_item_queried_as_a_world_target(tmp_path):
    async def scenario():
        client = offline_client()
        client._item_info[3297] = {"name": "Fel Moss"}
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 459
        me.fields[QUEST_LOG_START + 1] = 4
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[459] = {
            "quest_id": 459,
            "quest_method": 2,
            "title": "The Woodland Protector",
            "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
            "details": "The grells and grellkin have infested the area.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 3297,
                    "required_item_count": 8,
                }
            ],
            "objective_texts": [""],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Search for Fel Moss",
                    "policy": (
                        "async def policy(g):\n"
                        "    return g.nearest(name='Fel Moss', radius=150)\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Collect the quest item")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished" and result.policy_runs == 0
            rejected = client.journal.query(["item_target_rejected"])[-1]
            assert rejected["item_id"] == 3297 and rejected["label"] == "Fel Moss"
            system = backend.requests[1][0]["content"]
            assert "inventory item required" in system
            assert "query that creature by name or entry" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_unknown_policy_api_conflict_flags_only_nonexistent_game_attributes():
    gather = _unknown_policy_api_conflict(
        "async def policy(g):\n"
        "    return await g.gather('Fel Moss')\n"
    )
    face_target = _unknown_policy_api_conflict(
        "async def policy(g, target):\n"
        "    return await g.face_target(target)\n"
    )
    visible_givers = _unknown_policy_api_conflict(
        "async def policy(g):\n"
        "    return g.visible_quest_givers\n"
    )
    interact_with = _unknown_policy_api_conflict(
        "async def policy(g, npc):\n"
        "    return g.interact_with(npc)\n"
    )
    valid = _unknown_policy_api_conflict(
        "async def policy(g, target):\n"
        "    me = g.me\n"
        "    log = g.quest_log.get(1)\n"
        "    available = g.quest_targets\n"
        "    if g.time_remaining < 10:\n"
        "        return me\n"
        "    await g.move_to(me['position']['x'], me['position']['y'], me['position']['z'])\n"
        "    await g.face(target)\n"
        "    await g.attack(target)\n"
        "    await g.cast(1, target)\n"
        "    opened = await g.loot(target)\n"
        "    await g.loot_item(opened['items'][0]['slot'])\n"
        "    return g.nearby(name='Fel Moss')\n"
    )

    assert gather == "gather"
    assert face_target == "face_target"
    assert visible_givers is None
    assert interact_with == "interact_with"
    assert valid is None


def test_runner_rejects_a_hallucinated_policy_method_before_execution(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Gather Fel Moss",
                    "policy": (
                        "async def policy(g):\n"
                        "    return await g.gather('Fel Moss')\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Collect Fel Moss")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished" and result.policy_runs == 0
            rejected = client.journal.query(["unknown_api_rejected"])[-1]
            assert rejected["method"] == "g.gather"
            system = backend.requests[1][0]["content"]
            assert "g.gather does not exist" in system
            assert "g.move_to" in system
            assert "g.loot_item" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_supports_visible_quest_giver_snapshot(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            name="Giver",
            position=Position(3, 0, 0),
            fields={
                F.UNIT_NPC_FLAGS: 2,
                F.UNIT_HEALTH: 100,
                F.UNIT_MAXHEALTH: 100,
            },
        )
        client.questgiver_statuses[2] = "available"
        memory = AgentMemory(tmp_path, agent_id="Daria")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Find a quest giver",
                    "policy": (
                        "async def policy(g):\n"
                        "    return g.visible_quest_givers\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished" and result.policy_runs == 1
            assert not client.journal.query(["unknown_api_rejected"])
            episode = memory.recent_episodes(1)[-1]
            assert episode["report"]["result"][0]["name"] == "Giver"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_false_turn_in_claim_requires_complete_or_reward_action():
    active = [{"quest_id": 459, "complete": True}]
    talk_only = (
        "async def policy(g):\n"
        "    npc = g.nearest(name='Tarindrella', radius=150)\n"
        "    if npc:\n"
        "        await g.talk_to(npc)\n"
        "    return {'result': 'quest_turned_in'}\n"
    )
    assert _false_turn_in_claim_conflict(talk_only, active) == "quest_turned_in"

    complete = (
        "async def policy(g):\n"
        "    npc = g.nearest(name='Tarindrella', radius=150)\n"
        "    if npc:\n"
        "        await g.complete_quest(npc, 459)\n"
        "    return {'result': 'quest_turned_in'}\n"
    )
    assert _false_turn_in_claim_conflict(complete, active) is None
    assert _false_turn_in_claim_conflict(talk_only, [{"quest_id": 459, "complete": False}]) is None


def test_inventory_full_policy_must_free_a_slot_before_choose_reward():
    report = {
        "reason": "finished",
        "result": {"result": "failed", "reason": "inventory_full"},
        "failed_actions": [
            {"action": "choose_reward", "reason": "inventory_full"}
        ],
    }
    retry = (
        "async def policy(g):\n"
        "    return await g.choose_reward(npc, 459, 0)\n"
    )
    assert _inventory_full_unhandled_conflict(retry, report) == (
        "choose_reward_without_slot_cleanup"
    )
    cleanup_then_retry = (
        "async def policy(g):\n"
        "    await g.destroy_item('0x4000000000000010', count=1)\n"
        "    return await g.choose_reward(npc, 459, 0)\n"
    )
    assert _inventory_full_unhandled_conflict(cleanup_then_retry, report) is None
    sell_then_retry = (
        "async def policy(g):\n"
        "    await g.sell_item('0x4000000000000010', count=1)\n"
        "    return await g.choose_reward(npc, 459, 0)\n"
    )
    assert _inventory_full_unhandled_conflict(sell_then_retry, report) is None


def test_live_decision_brief_frontloads_inventory_cleanup_after_full_error(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Cedric")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    last_report = {
        "reason": "finished",
        "result": {"result": "failed", "reason": "inventory_full"},
        "failed_actions": [
            {"action": "choose_reward", "reason": "inventory_full"}
        ],
        "progress": {"changed": True, "changes": ["position"]},
    }
    try:
        brief = runner._live_decision_brief(
            [
                {
                    "quest_id": 459,
                    "title": "The Woodland Protector",
                    "complete": True,
                    "objective_progress": [],
                    "speak_with": ["Tarindrella"],
                }
            ],
            {"active_quests": [], "health": {"current": 72, "max": 72}},
            last_report=last_report,
        )
        assert brief["inventory_full"] is True
        assert "inventory_full" in brief["policy_instruction"]
        assert "g.destroy_item" in brief["policy_instruction"]
        assert "partial stack reduction does not free a slot" in brief["policy_instruction"]
        assert "omitting count" in brief["policy_instruction"]
        assert any("inventory_full" in line for line in brief["required_next"])
    finally:
        memory.close()


def test_satisfied_inventory_cleanup_plan_is_retired_from_live_bag_space(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Cedric")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Finish the quest chain",
                "steps": [
                    {
                        "text": "Turn in the quest",
                        "done_when": "reward observed",
                        "status": "done",
                    },
                    {
                        "text": "Free up inventory space by destroying a low-value item",
                        "done_when": "g.inventory_details['bags']['free_slots'] > 0",
                        "status": "active",
                    },
                ],
                "current_step": 1,
            }
        )
        memory.save_strategy(
            intent="Free up inventory space by destroying an item",
            plan=["use saved skill"],
            expectation="Inventory space is freed",
            cursor=0.0,
        )
        still_full = runner._reconcile_satisfied_inventory_plan(
            {
                "inventory_details": {
                    "bags": {"used_slots": 16, "total_slots": 16, "free_slots": 0}
                }
            }
        )
        assert still_full == {}
        assert memory.work_plan is not None
        assert memory.strategy["intent"].startswith("Free up inventory")

        review = runner._reconcile_satisfied_inventory_plan(
            {
                "inventory_details": {
                    "bags": {"used_slots": 10, "total_slots": 16, "free_slots": 6}
                }
            }
        )
        assert review["inventory_cleanup_satisfied"] is True
        assert review["inventory_free_slots"] == 6
        assert review["work_plan_cleared"] is True
        assert review["strategy_cleared"] is True
        assert memory.work_plan is None
        assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
        event = client.journal.query(["plan_step_satisfied"])[-1]
        assert event["free_slots"] == 6 and event["work_plan_cleared"] is True

        brief = runner._live_decision_brief(
            [],
            {"health": {"current": 80, "max": 80}},
            stale_review=review,
        )
        assert brief["inventory_cleanup_satisfied"] == {
            "free_slots": 6,
            "total_slots": 16,
            "step": "Free up inventory space by destroying a low-value item",
        }
        assert any("Bag space is already available" in line for line in brief["required_next"])
    finally:
        memory.close()


def test_satisfied_inventory_cleanup_matches_free_up_a_bag_slot_phrasing(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Daria")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        objective = "Free up a bag slot by destroying a low-value, non-quest item."
        memory.save_work_plan(
            {
                "phase": "gear",
                "objective": objective,
                "steps": [
                    {
                        "text": "Identify a low-value, non-quest item in the inventory.",
                        "done_when": "A low-value, non-quest item is identified.",
                        "status": "done",
                    },
                    {
                        "text": "Destroy the identified low-value, non-quest item.",
                        "done_when": "The item is destroyed, and a bag slot is freed.",
                        "status": "pending",
                    },
                ],
                "current_step": 1,
            }
        )
        memory.save_strategy(
            intent=objective,
            plan=["Destroy a low-value, non-quest item."],
            expectation="A bag slot is freed.",
            cursor=0.0,
        )

        review = runner._reconcile_satisfied_inventory_plan(
            {
                "inventory_details": {
                    "bags": {"used_slots": 13, "total_slots": 16, "free_slots": 3}
                }
            }
        )

        assert review["inventory_cleanup_satisfied"] is True
        assert review["inventory_free_slots"] == 3
        assert review["work_plan_cleared"] is True
        assert review["strategy_cleared"] is True
        assert memory.work_plan is None
        assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
    finally:
        memory.close()


def test_repair_retry_without_income_is_rejected_until_selling_first():
    report = {
        "failed_actions": [
            {
                "action": "repair_items",
                "result": "failed",
                "reason": "no_repair_update",
                "remaining_count": 4,
                "money": 7,
            }
        ]
    }
    retry = (
        "async def policy(g):\n"
        "    repairer = g.nearby(can_repair=True)[0]\n"
        "    return await g.repair_items(vendor=repairer['guid'])\n"
    )
    conflict = _repair_funding_unhandled_conflict(retry, report, 7)
    assert conflict == {
        "previous_money": 7,
        "current_money": 7,
        "remaining_count": 4,
    }
    destroy_first = (
        "async def policy(g):\n"
        "    await g.destroy_item('0x1')\n"
        "    return await g.repair_items()\n"
    )
    assert _repair_funding_unhandled_conflict(destroy_first, report, 7) is not None
    sell_first = (
        "async def policy(g):\n"
        "    await g.sell_item('0x1', vendor=2)\n"
        "    return await g.repair_items()\n"
    )
    assert _repair_funding_unhandled_conflict(sell_first, report, 7) is None
    assert _repair_funding_unhandled_conflict(retry, report, 20) is None
    explore_only = (
        "async def policy(g):\n"
        "    return await g.explore('north')\n"
    )
    assert _repair_funding_unhandled_conflict(explore_only, report, 7) is None
    sell_after_repair = (
        "async def policy(g):\n"
        "    await g.repair_items()\n"
        "    return await g.sell_item('0x1', vendor=2)\n"
    )
    assert _repair_funding_unhandled_conflict(sell_after_repair, report, 7) is not None
    intervening_error = {
        "reason": "error",
        "result": None,
        "failed_actions": [],
    }
    assert _repair_funding_unhandled_conflict(
        retry, intervening_error, 7, recent_reports=[report]
    ) == conflict
    succeeded_after = {
        "reason": "finished",
        "result": {"result": "repaired", "money_spent": 8},
        "failed_actions": [],
    }
    assert (
        _repair_funding_unhandled_conflict(
            retry,
            intervening_error,
            7,
            recent_reports=[report, succeeded_after],
        )
        is None
    )


def test_satisfied_inventory_objective_clears_remaining_cleanup_steps(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Daria")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        memory.save_work_plan(
            {
                "phase": "gear",
                "objective": "Free up inventory slots",
                "done_when": "Inventory has at least one free slot",
                "steps": [
                    {
                        "text": "Identify a low-value, non-quest item in the inventory",
                        "done_when": "A low-value, non-quest item is identified",
                        "status": "pending",
                    },
                    {
                        "text": "Destroy or sell the identified item",
                        "done_when": "The item is destroyed or sold",
                        "status": "pending",
                    },
                ],
                "current_step": 0,
            }
        )
        review = runner._reconcile_satisfied_inventory_plan(
            {
                "inventory_details": {
                    "bags": {"used_slots": 15, "total_slots": 16, "free_slots": 1}
                }
            }
        )
        assert review["inventory_cleanup_satisfied"] is True
        assert review["work_plan_cleared"] is True
        assert memory.work_plan is None
    finally:
        memory.close()


def test_inventory_cleanup_satisfied_rejects_destroy_item_but_allows_selling(tmp_path):
    brief = {
        "inventory_cleanup_satisfied": {"free_slots": 2, "total_slots": 16},
        "inventory_full": False,
    }
    destroy = "async def policy(g):\n    await g.destroy_item('0x1')\n"
    sell = "async def policy(g):\n    await g.sell_item('0x1')\n"
    assert _inventory_cleanup_satisfied_conflict(destroy, brief) == "destroy_item"
    assert _inventory_cleanup_satisfied_conflict(sell, brief) is None
    assert (
        _inventory_cleanup_satisfied_conflict(
            destroy, {**brief, "inventory_full": True}
        )
        is None
    )
    assert _inventory_cleanup_satisfied_conflict(destroy, {}) is None

    async def scenario():
        client = offline_client()
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Destroy an item anyway",
                    "policy": destroy,
                },
                {"action": "finish", "summary": "Stopped the cleanup loop"},
            ]
        )
        memory = AgentMemory(tmp_path / "runner", agent_id="Daria")
        memory.save_strategy(
            intent="Free up inventory space by destroying an item",
            plan=["destroy an item"],
            expectation="Bag space is free",
            cursor=0.0,
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished" and result.policy_runs == 0
            assert not client.journal.query(["action_sent"])
            rejected = client.journal.query(["inventory_cleanup_policy_rejected"])
            assert rejected and rejected[0]["action"] == "destroy_item"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_dangerous_route_requires_explicit_attack_handling():
    brief = {"attack_awareness_required": True}
    plain = (
        "async def policy(g):\n"
        "    return await g.explore('south', 120, stop_on_discovery=True)\n"
    )
    fight_through = (
        "async def policy(g):\n"
        "    attacker = g.nearest(recent_attacker=True, alive=True)\n"
        "    if attacker:\n"
        "        await g.face(attacker)\n"
        "        await g.attack(attacker)\n"
        "        return {'result': 'fought'}\n"
        "    return await g.explore('south', 120, stop_on_discovery=True)\n"
    )
    me_branch = (
        "async def policy(g):\n"
        "    if g.me['attackers']:\n"
        "        return {'result': 'attacked'}\n"
        "    return await g.explore('south', 120)\n"
    )
    assert _dangerous_route_without_combat_handling(plain, brief) is True
    assert _dangerous_route_without_combat_handling(fight_through, brief) is False
    assert _dangerous_route_without_combat_handling(me_branch, brief) is False
    assert _dangerous_route_without_combat_handling(plain, {}) is False


def test_recent_attackers_require_attack_handling_before_exploration(tmp_path):
    async def scenario():
        client = offline_client()
        client.journal.record(
            "melee",
            attacker="0xF130000000000002",
            attacker_name="Defias Thug",
            target="0x0000000000000001",
            damage=4,
        )
        plain = (
            "async def policy(g):\n"
            "    return await g.explore('south', 120, stop_on_discovery=True)\n"
        )
        backend = ScriptedBackend(
            [
                {"action": "run_policy", "intent": "Explore south", "policy": plain},
                {"action": "finish", "summary": "Stopped unsafe route"},
            ]
        )
        memory = AgentMemory(tmp_path / "runner", agent_id="Evelyn")
        runner = AgentRunner(client, backend, memory, goal="Reach Goldshire")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            rejected = client.journal.query(["dangerous_route_policy_rejected"])
            assert rejected and rejected[-1]["reason"] == "missing_attack_handling"
            second_system = backend.requests[1][0]["content"]
            assert "g.me['attackers']" in second_system
            assert "recent_attacker=True" in second_system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_context_clears_satisfied_inventory_cleanup_plan(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Cedric")
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Reach the next quest giver",
                "steps": [
                    {
                        "text": "Free up inventory space for quest rewards",
                        "done_when": "g.inventory_details['bags']['free_slots'] > 0",
                        "status": "active",
                    }
                ],
                "current_step": 0,
            }
        )
        memory.save_strategy(
            intent="Free up inventory space before continuing",
            plan=["destroy junk"],
            expectation="A bag slot is available",
            cursor=0.0,
        )
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert memory.work_plan is None
            assert memory.strategy["intent"] == ""
            assert context["stale_state_review"]["inventory_cleanup_satisfied"] is True
            assert context["stale_state_review"]["inventory_free_slots"] == 16
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_rejects_unverified_turn_in_claim_before_execution(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 459
        me.fields[QUEST_LOG_START + 1] = 1 << 24
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[459] = {
            "quest_id": 459,
            "quest_method": 2,
            "title": "The Woodland Protector",
            "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
            "objectives": [],
        }
        memory = AgentMemory(tmp_path, agent_id="Cedric")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Turn in quest 459",
                    "policy": (
                        "async def policy(g):\n"
                        "    npc = g.nearest(name='Tarindrella', radius=150)\n"
                        "    if npc:\n"
                        "        await g.talk_to(npc)\n"
                        "    return {'result': 'quest_turned_in'}\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            rejected = client.journal.query(["turn_in_claim_rejected"])
            assert rejected[-1]["result"] == "quest_turned_in"
            system = backend.requests[1][0]["content"]
            assert "g.complete_quest" in system
            assert "g.talk_to only opens dialog" in system
        finally:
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


def test_runner_exposes_partial_objective_progress_and_remaining_targets(tmp_path):
    async def scenario():
        client = offline_client()
        client._creature_names[2031] = "Young Nightsaber"
        client._creature_names[1984] = "Young Thistle Boar"
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 456
        me.fields[QUEST_LOG_START + 1] = 4 | (4 << 6)
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[456] = {
            "quest_id": 456,
            "quest_method": 2,
            "title": "The Balance of Nature",
            "objective_text": "Kill 7 Young Nightsabers and 4 Young Thistle Boars.",
            "objectives": [
                {
                    "creature_id": 2031,
                    "kill_count": 7,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
                {
                    "creature_id": 1984,
                    "kill_count": 4,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Hunt the remaining targets",
                    "policy": "async def policy(g):\n    return {'result': 'ok'}\n",
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete the quest",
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
        progress = context["active_quests"][0]["objective_progress"]
        assert progress[0]["label"] == "Young Nightsaber"
        assert progress[0]["remaining"] == 3 and progress[0]["complete"] is False
        assert progress[1]["label"] == "Young Thistle Boar"
        assert progress[1]["remaining"] == 0 and progress[1]["complete"] is True
        brief = context["decision_brief"]
        assert brief["remaining_objective_targets"] == [
            {
                "quest_id": 456,
                "label": "Young Nightsaber",
                "kind": "kill",
                "creature_id": 2031,
                "item_id": 0,
                "current": 4,
                "required": 7,
                "remaining": 3,
            }
        ]
        assert brief["completed_objective_targets"][0]["creature_id"] == 1984
        assert "exclude completed creature_id" in brief["partial_objective_note"]
        memory.close()

    asyncio.run(scenario())


def test_runner_surfaces_quest_text_direction_hints_for_travel(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 233
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[233] = {
            "quest_id": 233,
            "quest_method": 2,
            "title": "Coldridge Valley Mail Delivery",
            "objective_text": "Deliver the stack of letters to Talin Keeneye.",
            "details": (
                "You can find Talin Keeneye to the west down the road. "
                "He is camped next to the frozen lake."
            ),
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 2187,
                    "required_item_count": 1,
                }
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Find Talin Keeneye",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'target_not_observed'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Deliver the mail")
        try:
            await runner.run(max_model_calls=2)
            context = json.loads(backend.requests[1][1]["content"])
            assert context["quest_log_entries"][0]["direction_hints"] == ["west"]
            brief = context["decision_brief"]
            assert brief["direction_hints"][0]["directions"] == ["west"]
            assert brief["preferred_heading"] == "west"
            assert any("g.explore('west'" in line for line in brief["required_next"])
            assert brief["direction_hints"][0]["directions"] == ["west"]
            assert brief["preferred_heading"] == "west"
            assert any("g.explore('west'" in line for line in brief["required_next"])
        finally:
            memory.close()

    asyncio.run(scenario())


def test_policy_can_read_the_current_decision_brief_snapshot(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 233
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[233] = {
            "quest_id": 233,
            "quest_method": 2,
            "title": "Coldridge Valley Mail Delivery",
            "objective_text": "Deliver the stack of letters to Talin Keeneye.",
            "details": "Talin Keeneye is west down the road.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 2187,
                    "required_item_count": 1,
                }
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Read the live brief from inside the policy",
                    "policy": (
                        "async def policy(g):\n"
                        "    brief = g.decision_brief\n"
                        "    return {'result': 'observed', "
                        "'heading': brief.get('preferred_heading'), "
                        "'next': brief.get('required_next', [])}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Deliver the mail")
        try:
            await runner.run(max_model_calls=2)
            report = memory.recent_episodes(1)[0]["report"]
            assert report["reason"] == "finished"
            assert report["result"]["heading"] == "west"
            assert any("g.explore('west'" in line for line in report["result"]["next"])
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_elevates_completed_quests_for_turn_in(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 179
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[179] = {
            "quest_id": 179,
            "quest_method": 2,
            "title": "Dwarven Outfitters",
            "objective_text": (
                "Sten Stoutarm would like 8 pieces of Tough Wolf Meat. "
                "Return to Sten Stoutarm."
            ),
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 750,
                    "required_item_count": 8,
                }
            ],
            "objective_texts": ["Tough Wolf Meat: 8/8"],
        }
        client.objects.objects[2] = WorldObject(
            2,
            "item",
            fields={F.OBJECT_ENTRY: 750, F.ITEM_STACK_COUNT: 8},
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Finish hunting",
                    "policy": "async def policy(g):\n    return {'result': 'ok'}\n",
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
        system = backend.requests[1][0]["content"]
        context = json.loads(backend.requests[1][1]["content"])
        brief = context["decision_brief"]
        assert brief["completed_quests"][0]["quest_id"] == 179
        assert brief["completed_quests"][0]["speak_with"] == ["Sten Stoutarm"]
        assert any("complete_quest" in line for line in brief["required_next"])
        assert "COMPLETED QUEST PRIORITY" in system
        memory.close()

    asyncio.run(scenario())


def test_runner_reassesses_after_a_quest_reward_instead_of_rerunning_the_skill(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Turn in Dwarven Outfitters",
                "steps": [{"text": "Turn in the quest", "status": "pending"}],
                "current_step": 0,
            }
        )
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Turn in the completed quest",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'rewarded', 'quest_id': 179, "
                        "'experience_reward': 80}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Find the next quest",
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
        assert "quest_just_rewarded" in system
        assert "do not rerun the previous turn-in policy" in system
        assert context["last_policy"]["intent"] == "[quest rewarded; previous turn-in completed]"
        assert context["last_policy"]["source_omitted"] == (
            "previous policy completed a quest; reassess before acting"
        )
        assert memory.work_plan is None
        assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
        reset = client.journal.query(["plan_reset_after_turn_in"])[-1]
        assert reset["reason"] == "quest_rewarded"
        memory.close()

    asyncio.run(scenario())


def test_runner_advances_a_multi_step_plan_after_a_quest_reward(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Finish the starter chain and move on",
                "steps": [
                    {"text": "Turn in Dwarven Outfitters", "status": "pending"},
                    {"text": "Travel to Kharanos", "status": "pending"},
                ],
                "current_step": 0,
            }
        )
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Turn in the completed quest",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'rewarded', 'quest_id': 179}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Reach Kharanos")
        try:
            await runner.run(max_model_calls=2)
            plan = memory.work_plan
            assert plan["steps"][0]["status"] == "done"
            assert plan["steps"][1]["status"] == "pending"
            assert plan["current_step"] == 1
            updated = client.journal.query(["work_plan_updated"])[-1]
            assert updated["source"] == "host" and updated["current_step"] == 1
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_closes_a_completed_turn_in_sequence(tmp_path):
    async def scenario():
        client = offline_client()
        client.quests[179] = {
            "quest_id": 179,
            "title": "Dwarven Outfitters",
            "objective_text": "Return to Sten Stoutarm.",
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Turn in Dwarven Outfitters",
                "steps": [
                    {"text": "Move to Sten Stoutarm", "status": "pending"},
                    {"text": "Complete the quest", "status": "pending"},
                    {"text": "Choose the reward", "status": "pending"},
                ],
                "current_step": 0,
            }
        )
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Turn in the completed quest",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'rewarded', 'quest_id': 179}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Find the next quest")
        try:
            await runner.run(max_model_calls=2)
            assert memory.work_plan is None
            reset = client.journal.query(["plan_reset_after_turn_in"])[-1]
            assert reset["reason"] == "quest_rewarded"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_closes_quest_acceptance_steps_and_preserves_the_next_objective(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 183
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[183] = {
            "quest_id": 183,
            "quest_method": 2,
            "title": "The Boar Hunter",
            "objective_text": "Talin Keeneye would like you to kill 12 Small Crag Boars.",
            "objectives": [
                {
                    "creature_id": 708,
                    "kill_count": 12,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Accept and complete The Boar Hunter",
                "steps": [
                    {"text": "Move to Talin Keeneye", "status": "done"},
                    {"text": "Talk to Talin Keeneye", "status": "pending"},
                    {"text": "Accept a new quest", "status": "pending"},
                    {"text": "Kill 12 Small Crag Boars", "status": "pending"},
                ],
                "current_step": 1,
            }
        )
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Accept The Boar Hunter",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'accepted', 'quest_id': 183}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete the quest")
        try:
            await runner.run(max_model_calls=2)
            plan = memory.work_plan
            assert [step["status"] for step in plan["steps"]] == [
                "done",
                "done",
                "done",
                "pending",
            ]
            assert plan["current_step"] == 3
            assert client.journal.query(["plan_reset_after_accept"])[-1]["quest_id"] == 183
        finally:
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
        memory.save_work_plan(
            {
                "phase": "travel",
                "objective": "Find a new quest area",
                "done_when": "a new quest giver is observed",
                "steps": [
                    {
                        "text": "Explore the road",
                        "done_when": "a new landmark or subzone appears",
                        "status": "active",
                    }
                ],
                "current_step": 0,
            }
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
                    "work_plan": {
                        "phase": "travel",
                        "objective": "Follow the east road to a new quest area",
                        "fallback": "Return to the last sighted landmark",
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
        assert reflection_context["work_plan"]["objective"] == "Find a new quest area"
        assert "inventory_details" in reflection_context["current_state"]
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
        assert memory.recent_reflections()[0]["context_stats"]["work_plan_updated"] is True
        assert memory.recent_reflections()[0]["context_stats"]["section_chars"][
            "situation"
        ] > 0
        assert memory.work_plan["phase"] == "travel"
        assert memory.work_plan["objective"] == "Follow the east road to a new quest area"
        assert memory.work_plan["steps"][0]["text"] == "Explore the road"
        assert memory.work_plan["fallback"] == "Return to the last sighted landmark"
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
                ].split("\nUse the observations", 1)[0]
        )
        assert feedback["reflection_followup"]["next_test"] == (
            "Move to an unvisited map waypoint and re-check sightings."
        )
        assert client.agent_status["reasoning"][-1]["next_test"] == (
            "Move to an unvisited map waypoint and re-check sightings."
        )
        memory.close()

    asyncio.run(scenario())


def test_runner_persists_work_plan_and_runs_tactical_replan_after_unexpected_state(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Hunt pelts",
                    "plan": ["Fight wolves", "Loot pelts"],
                    "expectation": "Pelts accumulate",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'needs_replan', 'reason': 'inventory full', "
                        "'observed': {'free_slots': 0}}\n"
                    ),
                    "timeout": 30,
                    "work_plan": {
                        "phase": "grind",
                        "objective": "Collect eight pelts",
                        "done_when": "eight pelts in inventory",
                        "steps": [
                            {
                                "text": "Hunt and loot pelts",
                                "done_when": "eight pelts",
                                "status": "active",
                            },
                            {
                                "text": "Return to quest giver",
                                "done_when": "quest rewarded",
                                "status": "pending",
                            },
                        ],
                        "current_step": 0,
                        "fallback": "Free inventory space before hunting again",
                    },
                },
                {
                    "action": "run_policy",
                    "intent": "Free bag space and continue",
                    "plan": ["Find a vendor", "Sell junk"],
                    "expectation": "Bag space becomes available",
                    "policy": (
                        "async def policy(g):\n"
                        "    plan = g.work_plan\n"
                        "    return {'result': 'replanned', 'plan_phase': plan['phase'], "
                        "'current_step': plan['current_step']}\n"
                    ),
                    "timeout": 30,
                    "work_plan": {
                        "phase": "reassess",
                        "objective": "Free bag space and continue pelts",
                        "done_when": "free bag slots observed",
                        "current_step": 0,
                    },
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Collect pelts",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )

        result = await runner.run(max_model_calls=3)

        assert result.reason == "model_finished" and result.policy_runs == 2
        second_system = backend.requests[1][0]["content"]
        assert "PLAN REPAIR MODE" in second_system and "inventory full" in second_system
        replan_context = json.loads(backend.requests[1][1]["content"])
        assert replan_context["replan_request"]["reason"] == "inventory full"
        assert replan_context["work_plan"]["phase"] == "grind"
        assert len(replan_context["recent_episodes"]) <= 2

        plan = memory.work_plan
        assert plan["phase"] == "reassess"
        assert plan["objective"] == "Free bag space and continue pelts"
        assert plan["steps"][0]["text"] == "Hunt and loot pelts"
        assert plan["fallback"] == "Free inventory space before hunting again"
        assert plan["updated_turn"] == 2
        last_result = memory.recent_episodes()[-1]["report"]["result"]
        assert last_result == {"result": "replanned", "plan_phase": "reassess", "current_step": 0}

        events = client.journal.query(
            ["work_plan_updated", "replan_requested", "replan_handled"]
        )
        assert [event["kind"] for event in events].count("replan_requested") == 1
        assert [event["kind"] for event in events].count("replan_handled") == 1
        assert [event["kind"] for event in events].count("work_plan_updated") == 2
        memory.close()

    asyncio.run(scenario())


def test_two_consecutive_no_progress_policies_trigger_tactical_replan(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        stalled = "async def policy(g):\n    return {'result': 'target_not_observed'}\n"
        backend = ScriptedBackend(
            [
                {"action": "run_policy", "intent": "Search once", "policy": stalled},
                {"action": "run_policy", "intent": "Search again", "policy": stalled},
                {
                    "action": "run_policy",
                    "intent": "Try a different approach",
                    "policy": "async def policy(g):\n    return {'result': 'tested'}\n",
                },
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Find a target",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )
        try:
            await runner.run(max_model_calls=3)
            third_system = backend.requests[2][0]["content"]
            assert "PLAN REPAIR MODE" in third_system
            assert "two consecutive policies made no observed progress" in third_system
            third_context = json.loads(backend.requests[2][1]["content"])
            assert third_context["replan_request"]["reason"] == (
                "two consecutive policies made no observed progress"
            )
            events = client.journal.query(["replan_requested", "replan_handled"])
            assert [event["kind"] for event in events].count("replan_requested") == 1
            assert [event["kind"] for event in events].count("replan_handled") == 1
        finally:
            memory.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("progress_changed", [False, True])
def test_long_term_reasoning_retries_an_unchanged_next_test(tmp_path, progress_changed):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.remember_quest_giver(
            {
                "map": 0,
                "name": "Marshal McBride",
                "x": 1.0,
                "y": 2.0,
                "z": 3.0,
                "available": True,
            }
        )
        previous_next_test = (
            "Move to a new area within Coldridge Valley to search for Tough Wolf creatures."
        )
        memory.record_reflection(
            summary="The character has not found the required creature.",
            next_test=previous_next_test,
            strategy={
                "intent": "Search Coldridge Valley for wolves",
                "plan": ["Move to a new area"],
                "expectation": "A Tough Wolf creature appears",
            },
        )
        memory.save_strategy(
            intent="Search for Tough Wolf creatures",
            plan=["Check nearby creatures"],
            expectation="A creature appears",
            cursor=10.0,
        )
        memory.record_episode(
            summary={"event_count": 5, "counts": {"action_sent": 1}},
            report={
                "reason": "finished",
                "result": {"result": "no_search_destination"},
                "progress": {
                    "changed": progress_changed,
                    "changes": ["xp"] if progress_changed else [],
                },
            },
            policy="async def policy(g):\n    return {'result': 'no_search_destination'}\n",
            intent="Search for Tough Wolf creatures",
        )
        now = [1000.0]
        backend = ScriptedBackend(
            [
                {
                    "action": "save_reflection",
                    "summary": "Still unable to find wolves.",
                    "diagnosis": "The policy returned no search destination.",
                    "next_test": previous_next_test,
                },
                {
                    "action": "save_reflection",
                    "summary": "Still unable to find wolves.",
                    "diagnosis": "The previous test was not implemented and did not move.",
                    "next_test": (
                        "Move north 60 yards from the current position with "
                        "g.move_heading('north', 60), then re-check nearby creatures."
                    ),
                    "strategy": {
                        "intent": "Search north from the current position",
                        "plan": ["Move north 60 yards and observe"],
                        "expectation": "A wolf or new landmark appears",
                    },
                    "work_plan": {
                        "phase": "grind",
                        "objective": "Find Tough Wolf Meat sources",
                        "done_when": "a wolf or Tough Wolf Meat is observed",
                        "current_step": 0,
                    },
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Collect Tough Wolf Meat",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
                long_term_reasoning_interval=300.0,
                long_term_reasoning_max_turns=3,
            ),
            clock=lambda: now[0],
        )
        now[0] = 1400.0

        result = await runner.run(max_model_calls=2)

        assert result.reason == "model_finished" and result.reflections == 1
        first_context = json.loads(backend.requests[0][1]["content"])
        previous = first_context["previous_attempt"]
        assert previous["next_test"] == previous_next_test
        assert previous["episodes_since"] == 1
        assert previous["progress_since"] is progress_changed
        assert previous["intents_since"] == ["Search for Tough Wolf creatures"]
        assert previous["results_since"] == ["no_search_destination"]

        retry_request = backend.requests[1]
        assert any(
            "reflection_rejected" in str(message.get("content", ""))
            for message in retry_request
        )
        retry_text = "\n".join(str(message.get("content", "")) for message in retry_request)
        assert "Marshal McBride" in retry_text
        assert "concrete_options" in retry_text
        saved = memory.recent_reflections()[-1]
        assert saved["next_test"].startswith("Move north 60 yards")
        assert saved["model_turns"] == 2
        assert memory.work_plan["phase"] == "grind"
        retries = client.journal.query(["long_term_reasoning_retry"])
        assert len(retries) == 1 and retries[0]["reason"] == "repeated_next_test"
        assert retries[0]["proposed_next_test"] == previous_next_test
        memory.close()

    asyncio.run(scenario())


def test_long_term_reasoning_repairs_repeated_move_when_already_at_giver(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.position = Position(-6214.85, 328.18, 383.49)
        memory = AgentMemory(tmp_path, agent_id="Brenna")
        previous = "Move to the last observed quest giver 'Sten Stoutarm' and talk to them."
        memory.remember_quest_giver(
            {
                "map": 0,
                "name": "Sten Stoutarm",
                "x": -6214.85,
                "y": 328.18,
                "z": 383.67,
                "available": True,
            }
        )
        memory.record_reflection(
            summary="Still looking for a safe quest giver.",
            next_test=previous,
            strategy={
                "intent": "Reach Sten Stoutarm",
                "plan": [previous],
                "expectation": "Talk to the quest giver",
            },
        )
        memory.save_strategy(
            intent="Reach Sten Stoutarm",
            plan=[previous],
            expectation="Talk to the quest giver",
            cursor=10.0,
        )
        memory.record_episode(
            summary={"event_count": 1, "counts": {"action_sent": 1}},
            report={
                "reason": "finished",
                "result": {"result": "arrived"},
                "progress": {"changed": False, "changes": []},
            },
            policy="async def policy(g):\n    return {'result': 'arrived'}\n",
            intent="Reach Sten Stoutarm",
        )
        now = [1000.0]
        backend = ScriptedBackend(
            [
                {
                    "action": "save_reflection",
                    "summary": "Still looking for a safe quest giver.",
                    "diagnosis": "The previous move reached the giver.",
                    "next_test": previous,
                    "strategy": {
                        "intent": "Reach Sten Stoutarm",
                        "plan": [previous],
                        "expectation": "Talk to the quest giver",
                    },
                    "work_plan": {
                        "phase": "reassess",
                        "objective": "Reach and talk to Sten Stoutarm",
                        "done_when": "Sten Stoutarm is reached and talked to",
                        "steps": [
                            {
                                "text": previous,
                                "done_when": "Sten Stoutarm is reached and talked to",
                                "status": "pending",
                            }
                        ],
                        "current_step": 0,
                    },
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Quest",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
                long_term_reasoning_interval=300.0,
                long_term_reasoning_max_turns=3,
            ),
            clock=lambda: now[0],
        )
        now[0] = 1400.0
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished" and result.reflections == 1
            saved = memory.recent_reflections()[-1]
            assert saved["next_test"].startswith(
                "Talk to the nearby last observed quest giver 'Sten Stoutarm' without moving"
            )
            assert saved["model_turns"] == 1
            assert memory.work_plan["steps"][0]["text"].startswith(
                "Talk to the nearby last observed quest giver 'Sten Stoutarm' without moving"
            )
            assert "dialog" in memory.work_plan["steps"][0]["done_when"]
            repaired = client.journal.query(["reflection_next_test_repaired"])[-1]
            assert repaired["original"] == previous
            assert not client.journal.query(["long_term_reasoning_retry"])
        finally:
            memory.close()

    asyncio.run(scenario())


def test_long_term_reasoning_waits_for_new_evidence_after_a_reflection(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.record_reflection(
        summary="Waiting for another observation.",
        next_test="Move north 60 yards and observe.",
        strategy={"intent": "Search north", "plan": [], "expectation": "landmark"},
    )
    client = offline_client()
    now = [1000.0]
    runner = AgentRunner(
        client,
        ScriptedBackend([]),
        memory,
        goal="Explore",
        limits=AgentLimits(long_term_reasoning_interval=300.0),
        clock=lambda: now[0],
    )
    now[0] = 1400.0
    assert runner._long_term_reasoning_due() is False
    memory.save_strategy(
        intent="Search north", plan=[], expectation="landmark", cursor=10.0
    )
    memory.record_episode(
        summary={"event_count": 1},
        report={"reason": "finished", "progress": {"changed": False, "changes": []}},
    )
    assert runner._long_term_reasoning_due() is True
    memory.close()


def test_long_term_reasoning_initial_schedule_staggers_swarm_agents(tmp_path):
    due = []
    for index in range(5):
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id=f"Agent{index}")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Quest",
            limits=AgentLimits(long_term_reasoning_interval=300.0),
            clock=lambda: 1000.0,
            long_term_phase=index / 5,
        )
        due.append(round(runner._next_long_term_reasoning_at, 1))
        memory.close()
    assert due == [1030.0, 1078.0, 1126.0, 1174.0, 1222.0]


def test_long_term_reasoning_waits_until_attack_and_health_are_safe(tmp_path):
    client = offline_client()
    me = client.objects.get(1)
    me.fields[F.UNIT_HEALTH] = 50
    me.fields[F.UNIT_MAXHEALTH] = 100
    me.fields[F.UNIT_LEVEL] = 4
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    runner._next_long_term_reasoning_at = 0.0
    assert runner._long_term_reasoning_due() is False
    me.fields[F.UNIT_HEALTH] = 80
    client.attacking = 99
    assert runner._long_term_reasoning_due() is False
    client.attacking = None
    assert runner._long_term_reasoning_due() is True
    client.objects.objects[2] = WorldObject(
        2,
        "creature",
        position=Position(10, 0, 0),
        fields={
            F.UNIT_HEALTH: 100,
            F.UNIT_MAXHEALTH: 100,
            F.UNIT_NPC_FLAGS: 0,
            F.UNIT_FACTIONTEMPLATE: 189,
            F.UNIT_LEVEL: 5,
        },
    )
    assert runner._long_term_reasoning_due() is False
    client.objects.objects[2].fields[F.UNIT_LEVEL] = 55
    assert runner._long_term_reasoning_due() is True
    del client.objects.objects[2]
    assert runner._long_term_reasoning_due() is True
    memory.close()


def test_long_term_reasoning_death_loop_overrides_nearby_creature_wait(tmp_path):
    client = offline_client()
    client.map_id = 0
    me = client.objects.get(1)
    me.fields[F.UNIT_HEALTH] = 100
    me.fields[F.UNIT_MAXHEALTH] = 100
    me.fields[F.UNIT_LEVEL] = 4
    client.objects.objects[2] = WorldObject(
        2,
        "creature",
        position=Position(10, 0, 0),
        fields={
            F.UNIT_HEALTH: 100,
            F.UNIT_MAXHEALTH: 100,
            F.UNIT_NPC_FLAGS: 0,
            F.UNIT_FACTIONTEMPLATE: 189,
            F.UNIT_LEVEL: 5,
        },
    )
    now = time.time()
    for offset in (0, 100):
        recorded = now - 300 + offset
        client.journal.record("spirit_released", t=recorded)
        client.journal.record(
            "corpse_query",
            t=recorded + 1,
            result="found",
            map=0,
            x=50.0,
            y=50.0,
            z=10.0,
        )
        client.journal.record("resurrected", t=recorded + 2)
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    runner._next_long_term_reasoning_at = 0.0
    try:
        assert runner._long_term_reasoning_due() is True
    finally:
        memory.close()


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
    assert quest_target_summary(delivery)["speak_with_role"] == "objective"
    assert quest_target_summary(delivery)["kill_creature_ids"] == []
    assert quest_target_summary(hunt)["speak_with"] == ["Marshal McBride"]
    assert quest_target_summary(hunt)["speak_with_role"] == "turn_in"
    assert quest_target_summary(hunt)["kill_creature_ids"] == [6]
    assert quest_target_summary(hunt)["kill_targets"] == [{"creature_id": 6, "count": 10}]
    assert quest_target_summary(hunt)["objective_lines"] == ["Kobold Vermin slain: 0/10"]
    delivery_quest = {"objective_text": "Deliver the stack of letters to Talin Keeneye."}
    assert quest_target_summary(delivery_quest)["speak_with"] == ["Talin Keeneye"]
    inside_abbey = {
        "objective_text": (
            "Read the Glyphic Letter and speak to Khelden Bremen inside Northshire Abbey."
        )
    }
    assert quest_target_summary(inside_abbey)["speak_with"] == ["Khelden Bremen"]
    report_to_goldshire = {
        "objective_text": "Take Marshal McBride's Documents to Marshal Dughan in Goldshire."
    }
    assert quest_target_summary(report_to_goldshire)["speak_with"] == ["Marshal Dughan"]
    needs_you = {
        "objective_text": (
            "Conservator Ilthalaine needs you to kill 7 Mangy Nightsabers and "
            "7 Thistle Boars."
        )
    }
    assert quest_target_summary(needs_you)["speak_with"] == ["Conservator Ilthalaine"]
    quoted_name = {
        "objective_text": (
            'Bring 10 Gold Dust to Remy "Two Times" in Goldshire. '
            "Gold Dust is gathered from Kobolds in Elwynn Forest."
        )
    }
    assert quest_target_summary(quoted_name)["speak_with"] == ['Remy "Two Times"']
    assert quest_target_summary(quoted_name)["speak_with_role"] == "turn_in"
    seek_npc = {
        "objective_text": "Seek out the dryad known as Tarindrella.",
    }
    assert quest_target_summary(seek_npc)["speak_with"] == ["Tarindrella"]
    assert quest_target_summary(seek_npc)["speak_with_role"] == "objective"
    locate_npc = {
        "objective_text": "Locate Grelin Whitebeard in Coldridge Valley.",
    }
    assert quest_target_summary(locate_npc)["speak_with"] == ["Grelin Whitebeard"]
    assert _quest_direction_hints({"details": "The trolls are in the southern cave."}) == [
        "south"
    ]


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


def test_stuck_analysis_flags_death_loops_from_recent_observations_and_episodes():
    recovered = {
        "intent": "Recover from death",
        "report": {
            "reason": "finished",
            "progress": {"changed": True, "changes": ["position", "revived"]},
        },
    }
    deaths = [
        {
            "turn": 10,
            "map": 0,
            "position": [-6508.8, 300.8, 370.4],
            "intent": "Reach the quest target in the cave",
        },
        {
            "turn": 12,
            "map": 0,
            "position": [-6524.1, 469.3, 388.7],
            "intent": "Reach the quest target in the cave",
        },
    ]

    analysis = analyze_stuck_episodes(
        [recovered, recovered],
        active_objective=True,
        death_events=deaths,
        death_loop_runs=2,
    )

    assert analysis["stuck"] is True and analysis["death_loop"] is True
    assert analysis["recent_death_count"] == 2
    assert analysis["recent_deaths"][0]["position"] == [-6508.8, 300.8, 370.4]
    assert any("died 2 times" in line for line in analysis["suggestions"])
    assert any("work_plan" in line for line in analysis["suggestions"])

    interrupted_death = {
        "turn": 14,
        "intent": "Try the same route",
        "report": {
            "reason": "interrupted",
            "detail": "this character died",
            "progress": {
                "changed": True,
                "changes": ["position"],
                "end_map": 0,
                "end_position": [-6508.8, 300.8, 370.4],
            },
        },
    }
    episode_analysis = analyze_stuck_episodes(
        [interrupted_death, recovered, interrupted_death, recovered],
        active_objective=True,
        death_loop_runs=2,
    )
    assert episode_analysis["death_loop"] is True
    assert episode_analysis["recent_deaths"][-1]["intent"] == "Try the same route"

    assert "died" in _policy_replan_reason(interrupted_death["report"])


def test_recent_death_observations_pair_spirit_releases_with_corpse_positions():
    events = [
        {"t": 100.0, "kind": "spirit_released"},
        {
            "t": 101.0,
            "kind": "corpse_query",
            "result": "found",
            "map": 0,
            "x": -6508.8,
            "y": 300.8,
            "z": 370.4,
        },
        {
            "t": 102.0,
            "kind": "corpse_query",
            "result": "found",
            "map": 0,
            "x": -6508.8,
            "y": 300.8,
            "z": 370.4,
        },
        {"t": 110.0, "kind": "resurrected"},
        {
            "t": 150.0,
            "kind": "corpse_query",
            "result": "found",
            "map": 0,
            "x": -6240.3,
            "y": 331.0,
            "z": 382.8,
        },
        {"t": 160.0, "kind": "resurrected"},
        {"t": 200.0, "kind": "spirit_released"},
        {"t": 210.0, "kind": "resurrected"},
    ]
    episodes = [
        {"created": 90.0, "turn": 3, "intent": "Approach the observation"},
        {"created": 140.0, "turn": 4, "intent": "Return to the same route"},
        {"created": 190.0, "turn": 5, "intent": "Try a third time"},
    ]

    observations = _recent_death_observations(events, episodes)

    assert len(observations) == 3
    assert observations[0]["position"] == [-6508.8, 300.8, 370.4]
    assert observations[0]["intent"] == "Approach the observation"
    assert observations[1]["position"] == [-6240.3, 331.0, 382.8]
    assert observations[1]["intent"] == "Return to the same route"
    assert observations[2]["position"] is None
    assert observations[2]["intent"] == "Try a third time"


def test_runner_restores_recent_death_history_from_journal_file(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = Journal(path)
    now = time.time()
    for index, x in enumerate((-6508.8, -6524.1)):
        recorded = now - 300 + index * 100
        journal.record("spirit_released", t=recorded)
        journal.record(
            "corpse_query",
            t=recorded + 1,
            result="found",
            map=0,
            x=x,
            y=300.8,
            z=370.4,
        )
    journal.close()

    client = HeadlessClient(ServerSettings(), "test", "test", journal_path=path)
    client.guid = 1
    client.character = SimpleNamespace(name="Daria")
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player", name="Daria")
    memory = AgentMemory(tmp_path, agent_id="Daria")
    try:
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Complete a quest")
        events = runner._death_journal_events_since(now - 1000)
        observations = _recent_death_observations(
            events, memory.recent_episodes(12)
        )
        assert [item["position"] for item in observations] == [
            [-6508.8, 300.8, 370.4],
            [-6524.1, 300.8, 370.4],
        ]
    finally:
        memory.close()
        client.journal.close()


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

        before_death = runner._progress_snapshot()
        me.fields[F.UNIT_HEALTH] = 0
        death_delta = runner._progress_delta(before_death, runner._progress_snapshot())
        assert death_delta["changed"] is False
        assert death_delta["died"] is True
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
        backend = ScriptedBackend([])
        runner = AgentRunner(client, backend, memory, goal="Quest")

        result = await runner.run(max_model_calls=1)

        assert result.policy_runs == 1
        assert not backend.requests
        assert not client.journal.query(["policy_quest_priority_rejected"])
        assert client.journal.query(["death_recovery_override"])
        assert (
            client.journal.query(["death_recovery_override"])[-1]["reason"]
            == "character was already dead before model inference"
        )
        episode = memory.recent_episodes(1)[-1]
        assert "g.release_spirit()" in episode["policy"]
        assert "g.spirit_heal(healer)" in episode["policy"]
        memory.close()

    asyncio.run(scenario())


def test_death_recovery_stops_at_spirit_healer_before_reassessment(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    source = runner._death_recovery_policy(
        {
            "last_quest_giver": {
                "available": True,
                "map": 0,
                "x": -6371.13,
                "y": 571.82,
                "z": 385.74,
            },
            "initial_position": {"map": 0, "x": -6240.32, "y": 331.03, "z": 382.76},
        },
        {"map": 0},
    )
    try:
        compile(source, "<death-policy>", "exec")
        assert "g.time_remaining < 12" in source
        assert "g.nearest(name='Spirit Healer', radius=250)" in source
        assert "for _ in range(25):" in source
        healer_block = source.split("    if healer is not None and corpse_far:", 1)[1].split(
            "    if corpse.get('result') == 'found'", 1
        )[0]
        assert "g.spirit_heal(healer)" in healer_block
        assert "return healed" in healer_block
        assert "g.move_to(-6240.32, 331.03, 382.76)" not in healer_block
        assert "g.move_to(-6240.32, 331.03, 382.76)" in source
        assert "-6371.13" not in source
        assert "return moved or {'result': 'time_budget_low'" in source
    finally:
        memory.close()


def test_death_recovery_prefers_spirit_healer_after_repeated_deaths(tmp_path):
    client = offline_client()
    client.map_id = 0
    now = time.time()
    for offset in (0, 100):
        client.journal.record("spirit_released", t=now - 300 + offset)
        client.journal.record(
            "corpse_query",
            t=now - 299 + offset,
            result="found",
            map=0,
            x=100.0,
            y=50.0,
            z=10.0,
        )
    memory = AgentMemory(tmp_path, agent_id="Evelyn")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        source = runner._death_recovery_policy(
            {"initial_position": {"map": 0, "x": 1.0, "y": 2.0, "z": 3.0}},
            {"map": 0},
        )
        compile(source, "<death-policy>", "exec")
        assert "prefer_healer = True" in source
        assert (
            "corpse_far = (\n        prefer_healer\n        or corpse.get('result') != 'found'"
            in source
        )
    finally:
        memory.close()


def test_character_dying_during_inference_overrides_stale_policy(tmp_path):
    class DyingBackend(ScriptedBackend):
        def __init__(self, responses, client):
            super().__init__(responses)
            self.client = client

        async def complete(self, messages):
            reply = await super().complete(messages)
            self.client.objects.get(1).fields[F.UNIT_HEALTH] = 0
            return reply

    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[F.UNIT_HEALTH] = 20
        me.fields[F.UNIT_MAXHEALTH] = 51
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = DyingBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Keep attacking",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'still_fighting'}\n"
                    ),
                }
            ],
            client,
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=1)
            assert result.policy_runs == 1
            assert client.journal.query(["character_died_during_inference"])
            override = client.journal.query(["death_recovery_override"])[-1]
            assert override["reason"] == "character died during inference"
            episode = memory.recent_episodes(1)[-1]
            assert "g.release_spirit()" in episode["policy"]
            assert "still_fighting" not in episode["policy"]
            assert "character died" in runner._pending_replan
        finally:
            memory.close()

    asyncio.run(scenario())


def test_death_loop_overrides_saved_corpse_recovery_skill(tmp_path):
    class DyingBackend(ScriptedBackend):
        def __init__(self, responses, client):
            super().__init__(responses)
            self.client = client

        async def complete(self, messages):
            reply = await super().complete(messages)
            self.client.objects.get(1).fields[F.UNIT_HEALTH] = 0
            return reply

    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[F.UNIT_HEALTH] = 20
        me.fields[F.UNIT_MAXHEALTH] = 51
        now = time.time()
        for offset in (0, 100):
            client.journal.record("spirit_released", t=now - 300 + offset)
            client.journal.record(
                "corpse_query",
                t=now - 299 + offset,
                result="found",
                map=0,
                x=100.0,
                y=50.0,
                z=10.0,
            )
        memory = AgentMemory(tmp_path, agent_id="Evelyn")
        memory.save_skill(
            SkillDraft(
                "recover_from_death",
                "Reclaim the corpse",
                (),
                "async def policy(g):\n"
                "    if g.me['dead']:\n"
                "        await g.release_spirit()\n"
                "        await g.corpse_query()\n"
                "        await g.reclaim_corpse()\n"
                "        return {'result': 'resurrected'}\n"
                "    return {'result': 'alive'}\n",
            )
        )
        backend = DyingBackend(
            [
                {
                    "action": "run_skill",
                    "name": "recover_from_death",
                    "intent": "Recover from death",
                    "expectation": "Alive again",
                }
            ],
            client,
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=1)
            assert result.policy_runs == 1
            episode = memory.recent_episodes(1)[-1]
            assert "prefer_healer = True" in episode["policy"]
            assert "g.spirit_heal(healer)" in episode["policy"]
            override = client.journal.query(["death_recovery_override"])[-1]
            assert override["reason"] == "character died during inference"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_character_death_cancels_slow_inference_and_recovers_immediately(tmp_path):
    class SlowBackend:
        def __init__(self):
            self.started = asyncio.Event()
            self.requests = []

        async def complete(self, messages):
            self.requests.append(messages)
            self.started.set()
            await asyncio.Future()

    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[F.UNIT_HEALTH] = 20
        me.fields[F.UNIT_MAXHEALTH] = 51
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = SlowBackend()
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            task = asyncio.create_task(runner.run(max_model_calls=1))
            await asyncio.wait_for(backend.started.wait(), 2)
            me.fields[F.UNIT_HEALTH] = 0
            client.journal.record(
                "unit_changed",
                guid="0x0000000000000001",
                health=0,
                max_health=51,
            )
            result = await asyncio.wait_for(task, 2)
            assert result.policy_runs == 1
            assert client.journal.query(["character_died_during_inference"])
            override = client.journal.query(["death_recovery_override"])[-1]
            assert override["reason"] == "character died during inference"
            assert override["action"] == "cancelled_model_call"
            episode = memory.recent_episodes(1)[-1]
            assert "g.release_spirit()" in episode["policy"]
        finally:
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


def test_runner_feeds_death_loop_analysis_and_replan_into_model_call(tmp_path):
    async def scenario():
        client = offline_client()
        now = time.time()
        client.journal.record("spirit_released", t=now - 300)
        client.journal.record(
            "corpse_query",
            t=now - 299,
            result="found",
            map=0,
            x=-6508.8,
            y=300.8,
            z=370.4,
        )
        client.journal.record("spirit_released", t=now - 120)
        client.journal.record(
            "corpse_query",
            t=now - 119,
            result="found",
            map=0,
            x=-6524.1,
            y=469.3,
            z=388.7,
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend([{"action": "finish", "summary": "stopped"}])
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")
        try:
            result = await runner.run(max_model_calls=1)
            assert result.reason == "model_finished"
            context = json.loads(backend.requests[0][1]["content"])
            stuck = context["stuck_analysis"]
            assert stuck["stuck"] is True and stuck["death_loop"] is True
            assert stuck["recent_death_count"] == 2
            assert stuck["recent_deaths"][-1]["position"] == [-6524.1, 469.3, 388.7]
            assert "died 2 times recently" in context["replan_request"]["reason"]
            system = backend.requests[0][0]["content"]
            assert '"death_loop": true' in system
            assert "CURRENT HOST FEEDBACK" in system
            assert "do not repeat the same route" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_blocks_movement_into_a_recent_death_zone(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        now = time.time()
        for offset in (0, 100):
            recorded = now - 400 + offset
            client.journal.record("spirit_released", t=recorded)
            client.journal.record(
                "corpse_query",
                t=recorded + 1,
                result="found",
                map=0,
                x=100.0,
                y=50.0,
                z=10.0,
            )
        calls = []

        async def move_to(*args, **kwargs):
            calls.append((args, kwargs))
            return {"result": "arrived"}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Return to the target",
                    "policy": (
                        "async def policy(g, x):\n"
                        "    return await g.move_to(x, 50, 10)\n"
                    ),
                    "params": {"x": 100},
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 1
            assert calls == []
            assert client.position.rounded()["x"] == 0.0
            failure = client.journal.query(["action_failed"])[-1]
            assert failure["reason"] == "recent_death_zone"
            system = backend.requests[1][0]["content"]
            assert (
                "Movement was blocked because the destination is inside a recent death area"
                in system
            )
            assert "Do not resend the same destination" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_death_hazard_clusters_cover_spread_out_repeated_deaths():
    events = [
        {"map": 0, "position": [-6490.0, 350.0, 376.4]},
        {"map": 0, "position": [-6472.1, 363.1, 377.3]},
        {"map": 0, "position": [-6435.5, 458.1, 385.7]},
    ]
    clusters = _death_hazard_clusters(
        events, map_id=0, base_radius_yards=35.0
    )
    assert len(clusters) == 1
    assert clusters[0]["death_count"] == 3
    assert clusters[0]["radius_yards"] > 100.0
    assert _point_in_death_area(
        {"x": -6508.8, "y": 300.8, "z": 370.5},
        clusters,
        radius_yards=35.0,
    )


def test_active_quest_priority_keeps_quest_search_plan_during_death_loop(tmp_path):
    client = offline_client()
    client.map_id = 0
    now = time.time()
    for offset in (0, 100):
        client.journal.record("spirit_released", t=now - 300 + offset)
        client.journal.record(
            "corpse_query",
            t=now - 299 + offset,
            result="found",
            map=0,
            x=100.0,
            y=50.0,
            z=10.0,
        )
        client.journal.record("resurrected", t=now - 298 + offset)
    memory = AgentMemory(tmp_path / "death-loop", agent_id="Brenna")
    plan = {
        "phase": "quest",
        "objective": "Look for a visible yellow_exclamation quest giver and accept a new quest",
        "current_step": 0,
        "steps": [{"text": "Find a safer quest giver", "done_when": "accepted"}],
    }
    memory.save_work_plan(plan)
    memory.save_strategy(
        intent="Look for a visible yellow_exclamation quest giver",
        plan=["Find a safer quest giver"],
        expectation="Accept a new quest",
        cursor=0.0,
    )
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        assert runner._reconcile_active_quest_priority([{"quest_id": 218}]) is False
        assert memory.work_plan is not None
        assert "yellow_exclamation" in memory.work_plan["objective"]
        assert memory.strategy["intent"] == "Look for a visible yellow_exclamation quest giver"
        assert not client.journal.query(["plan_reset_active_quest_priority"])
    finally:
        memory.close()


def test_accepted_quest_plan_is_retired_and_returns_to_live_quest_objectives(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Cedric")
    memory.save_work_plan(
        {
            "phase": "quest",
            "objective": "Accept quest 3521: Iverron's Antidote from Dirania Silvershine",
            "steps": [
                {"text": "Refresh with g.nearest(name='Dirania Silvershine')", "status": "done"},
                {"text": "Use g.accept_quest(npc, 3521)", "status": "pending"},
            ],
            "current_step": 1,
        }
    )
    memory.save_strategy(
        intent="Accept quest 3521 from Dirania Silvershine",
        plan=["Use g.accept_quest(npc, 3521)"],
        expectation="Quest 3521 is accepted",
        cursor=0.0,
    )
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        review = runner._reconcile_accepted_quest_plan(
            [
                {
                    "quest_id": 3521,
                    "title": "Iverron's Antidote",
                    "objective_text": "Collect 7 Hyacinth Mushrooms.",
                    "complete": False,
                    "objective_progress": [],
                }
            ]
        )
        assert review["accepted_quest_plan_satisfied"] is True
        assert review["already_accepted_quest_ids"] == [3521]
        assert review["work_plan_cleared"] is True
        assert review["strategy_cleared"] is True
        assert memory.work_plan is None
        assert memory.strategy["intent"] == ""
        events = client.journal.query(["plan_step_satisfied"])
        assert events[-1]["source"] == "quest_log"
        assert events[-1]["completed_quest_ids"] == [3521]
    finally:
        memory.close()


def test_accepted_quest_plan_advances_to_remaining_step(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Cedric")
    memory.save_work_plan(
        {
            "phase": "quest",
            "objective": "Accept quest 3521 and collect its reagents",
            "steps": [
                {"text": "Use g.accept_quest(npc, 3521)", "status": "pending"},
                {"text": "Collect observed Hyacinth Mushrooms", "status": "pending"},
            ],
            "current_step": 0,
        }
    )
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        review = runner._reconcile_accepted_quest_plan(
            [{"quest_id": 3521, "title": "Iverron's Antidote", "complete": False}]
        )
        assert review["accepted_quest_plan_satisfied"] is True
        assert memory.work_plan["current_step"] == 1
        assert memory.work_plan["steps"][0]["status"] == "done"
        assert memory.work_plan["steps"][1]["status"] == "pending"
        assert "Advance active quest(s)" in memory.work_plan["objective"]
    finally:
        memory.close()


def test_completed_quest_npc_guidance_is_retired_for_active_item_quest(tmp_path):
    async def scenario():
        client = HeadlessClient(
            ServerSettings(), "test", "test", journal_path=tmp_path / "journal.jsonl"
        )
        client.guid = 1
        client.map_id = 1
        client.character = SimpleNamespace(name="Cedric")
        client.position = Position(10311.3, 831.46, 1326.41)
        me = WorldObject(
            1,
            "player",
            name="Cedric",
            fields={F.PLAYER_EXPLORED_ZONES_1: 0, QUEST_LOG_START: 3521},
        )
        client.objects.objects[1] = me
        client.quests[3521] = {
            "quest_id": 3521,
            "quest_method": 2,
            "title": "Iverron's Antidote",
            "objective_text": (
                "Collect 7 Hyacinth Mushrooms, 4 Moonpetal Lilies, and 1 Webwood Ichor "
                "for Dirania Silveshine in Shadowglen."
            ),
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 10639,
                    "required_item_count": 7,
                }
            ],
        }
        client.journal.record(
            "quest_info",
            quest_id=4495,
            title="A Good Friend",
            objective_text="Find Iverron by the cave to the north.",
            objectives=[],
        )
        client.journal.record("quest_accepted", quest_id=4495)
        client.journal.record("quest_rewarded", quest_id=4495)
        client.journal.record(
            "quest_info",
            quest_id=3519,
            title="A Friend in Need",
            objective_text="Speak to Dirania Silvershine in Shadowglen.",
            objectives=[],
        )
        client.journal.record("quest_accepted", quest_id=3519)
        client.journal.record("quest_rewarded", quest_id=3519)
        client.journal.record("quest_accepted", quest_id=3521)

        memory = AgentMemory(tmp_path / "memory", agent_id="Cedric")
        memory.save_work_plan(
            {
                "phase": "recovery",
                "objective": "Move to a safer location and search for a visible quest giver",
                "steps": [
                    {"text": "Search for Dirania Silvershine", "status": "active"},
                    {"text": "Search for Iverron", "status": "pending"},
                ],
                "current_step": 0,
            }
        )
        memory.save_strategy(
            intent="Search for Iverron",
            plan=["Search for Dirania Silvershine"],
            expectation="Find the old quest NPC",
            cursor=0.0,
        )
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert memory.work_plan is None
            assert memory.strategy["intent"] == ""
            review = context["stale_state_review"]
            assert review["work_plan_cleared"] is True
            assert review["strategy_cleared"] is True
            assert set(review["completed_npc_names_omitted"]) == {
                "Dirania Silvershine",
                "Iverron",
            }
            assert client.journal.query(["plan_reset_completed_npc_guidance"])

            memory.save_work_plan(
                {
                    "phase": "quest",
                    "objective": "Complete Iverron's Antidote by collecting the listed items",
                    "steps": [
                        {"text": "Collect Hyacinth Mushrooms", "status": "active"}
                    ],
                    "current_step": 0,
                }
            )
            assert runner._reconcile_completed_npc_guidance(
                [
                    {
                        "quest_id": 3521,
                        "title": "Iverron's Antidote",
                        "objective_text": client.quests[3521]["objective_text"],
                        "complete": False,
                        "objective_progress": [],
                    }
                ],
                turn=2,
            ) == {}
            assert memory.work_plan is not None
        finally:
            memory.close()

    asyncio.run(scenario())


def test_recovery_plan_is_cleared_for_a_healthy_safe_active_quest(tmp_path):
    client = offline_client()
    client.map_id = 0
    me = client.objects.get(1)
    me.fields[F.UNIT_HEALTH] = 96
    me.fields[F.UNIT_MAXHEALTH] = 96
    memory = AgentMemory(tmp_path, agent_id="Daria")
    recovery_plan = {
        "phase": "recovery",
        "objective": "Avoid the recent death area and find a safer target.",
        "current_step": 0,
        "steps": [{"text": "Look for a safer quest giver", "done_when": "safe"}],
    }
    memory.save_work_plan(recovery_plan)
    memory.save_strategy(
        intent="Avoid the recent death area and find a safer target.",
        plan=["Look for a safer quest giver"],
        expectation="Find a safe target",
        cursor=0.0,
    )
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        safe_quest = [
            {
                "quest_id": 170,
                "complete": False,
                "objective_progress": [
                    {"kind": "kill", "creature_id": 707, "complete": False}
                ],
            }
        ]
        assert runner._reconcile_recovery_plan(safe_quest) is True
        assert memory.work_plan is None
        assert memory.strategy["intent"] == ""
        assert client.journal.query(["recovery_plan_cleared_for_quest"])

        memory.save_work_plan(recovery_plan)
        item_only_quest = [
            {
                "quest_id": 218,
                "complete": False,
                "objective_progress": [
                    {"kind": "item", "creature_id": 0, "complete": False}
                ],
            }
        ]
        assert runner._reconcile_recovery_plan(item_only_quest) is False
        assert memory.work_plan is not None

        runner._complete_current_work_step(5, quest_id=170, accepted=True)
        assert memory.work_plan is None
        assert client.journal.query(["plan_cleared_after_accept"])
    finally:
        memory.close()


def test_recovery_plan_advances_safe_location_step_when_healthy_outside_hazards(tmp_path):
    client = offline_client()
    client.map_id = 0
    client.position = Position(0, 0, 0)
    me = client.objects.get(1)
    me.fields[F.UNIT_HEALTH] = 96
    me.fields[F.UNIT_MAXHEALTH] = 96
    now = time.time()
    client.journal.record("spirit_released", t=now - 300)
    client.journal.record(
        "corpse_query",
        t=now - 299,
        result="found",
        map=0,
        x=500.0,
        y=500.0,
        z=0.0,
    )
    client.journal.record("resurrected", t=now - 298)
    memory = AgentMemory(tmp_path, agent_id="Aldric")
    plan = {
        "phase": "recovery",
        "objective": "Move away from the hostile cluster and find a new target.",
        "current_step": 0,
        "steps": [
            {
                "text": "Move to a safer location away from the hostile cluster.",
                "done_when": "The character is in a safer location.",
                "status": "pending",
            },
            {
                "text": "Search for a different target to grind XP and gear.",
                "done_when": "A new target is observed.",
                "status": "pending",
            },
        ],
    }
    memory.save_work_plan(plan)
    memory.save_strategy(
        intent="Move to a safer location away from the hostile cluster.",
        plan=["Move to a safer location"],
        expectation="The character finds a new target",
        cursor=0.0,
    )
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        assert runner._reconcile_recovery_plan([]) is True
        assert memory.work_plan["current_step"] == 1
        assert memory.work_plan["steps"][0]["status"] == "done"
        assert memory.strategy["intent"] == ""
        event = client.journal.query(["recovery_step_satisfied"])[-1]
        assert event["next_step"] == 1 and event["plan_cleared"] is False

        memory.save_work_plan(plan)
        client.position = Position(500.0, 500.0, 0.0)
        assert runner._reconcile_recovery_plan([]) is False
        assert memory.work_plan["current_step"] == 0
    finally:
        memory.close()


def test_runner_rejects_cave_target_inside_spread_out_death_cluster(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.position = Position(-6240.32, 331.03, 382.76)
        now = time.time()
        for offset, point in (
            (0, (-6490.0, 350.0, 376.4)),
            (100, (-6472.1, 363.1, 377.3)),
            (200, (-6435.5, 458.1, 385.7)),
        ):
            recorded = now - 600 + offset
            client.journal.record("spirit_released", t=recorded)
            client.journal.record(
                "corpse_query",
                t=recorded + 1,
                result="found",
                map=0,
                x=point[0],
                y=point[1],
                z=point[2],
            )
            client.journal.record("resurrected", t=recorded + 2)
        memory = AgentMemory(tmp_path, agent_id="Brenna")
        policy = (
            "async def policy(g):\n"
            "    target = {'x': -6508.8, 'y': 300.8, 'z': 370.5}\n"
            "    moved = await g.move_to(target['x'], target['y'], target['z'])\n"
            "    if moved['result'] == 'arrived':\n"
            "        enemy = g.nearest(alive=True)\n"
            "        if enemy:\n"
            "            await g.attack(enemy)\n"
            "    return moved\n"
        )
        backend = ScriptedBackend(
            [
                {"action": "run_policy", "intent": "Return to cave", "policy": policy},
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            rejected = client.journal.query(["death_zone_policy_rejected"])
            assert len(rejected) == 1
            assert rejected[0]["death_count"] == 3
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_rejects_a_literal_death_zone_target_before_execution(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        now = time.time()
        for offset in (0, 100):
            recorded = now - 300 + offset
            client.journal.record("spirit_released", t=recorded)
            client.journal.record(
                "corpse_query",
                t=recorded + 1,
                result="found",
                map=0,
                x=100.0,
                y=50.0,
                z=10.0,
            )
            client.journal.record("resurrected", t=recorded + 2)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Return to the target",
                    "policy": (
                        "async def policy(g):\n"
                        "    target = {'x': 100, 'y': 50, 'z': 10}\n"
                        "    return await g.move_to(target['x'], target['y'], target['z'])\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            rejected = client.journal.query(["death_zone_policy_rejected"])[-1]
            assert rejected["destination"] == [100.0, 50.0, 10.0]
            assert rejected["recent_death_position"] == [100.0, 50.0, 10.0]
            assert "Policy rejected before execution" in memory.last_model_error
            system = backend.requests[1][0]["content"]
            assert "recent deaths" in system
            assert "different route, target, or preparation" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_death_zone_policy_conflict_resolves_literal_destinations():
    hazards = [{"map": 0, "position": [-6508.8, 300.8, 370.4]}]
    dictionary_target = (
        "async def policy(g):\n"
        "    target = {'x': -6508.8, 'y': 300.8, 'z': 370.4}\n"
        "    return await g.move_to(target['x'], target['y'], target['z'])\n"
    )
    conflict = _death_zone_policy_conflict(
        dictionary_target,
        hazards,
        map_id=0,
        current_position=(-6240.0, 331.0, 382.0),
        radius_yards=35.0,
    )
    assert conflict is not None
    assert conflict["destination"] == [-6508.8, 300.8, 370.4]
    assert conflict["distance_yards"] == 0.0

    safe_tuple = (
        "async def policy(g):\n"
        "    safe = (-6240.0, 331.0, 382.0)\n"
        "    return await g.move_to(safe[0], safe[1], safe[2])\n"
    )
    assert (
        _death_zone_policy_conflict(
            safe_tuple,
            hazards,
            map_id=0,
            current_position=(-6300.0, 350.0, 380.0),
            radius_yards=35.0,
        )
        is None
    )

    dynamic = (
        "async def policy(g):\n"
        '    target = g.nearest(name="Grik\'nir the Cold")\n'
        "    return await g.move_to(target['position']['x'], target['position']['y'], "
        "target['position']['z'])\n"
    )
    assert (
        _death_zone_policy_conflict(
            dynamic,
            hazards,
            map_id=0,
            current_position=(-6240.0, 331.0, 382.0),
            radius_yards=35.0,
        )
        is None
    )
    assert (
        _death_zone_policy_conflict(
            dictionary_target,
            hazards,
            map_id=0,
            current_position=(-6508.8, 300.8, 370.4),
            radius_yards=35.0,
        )
        is None
    )


def test_death_zone_policy_conflict_skips_dead_only_recovery_branch():
    hazards = [
        {
            "map": 0,
            "position": [10267.9, 943.0, 1341.6],
            "radius_yards": 35.0,
            "death_count": 2,
        }
    ]
    dead_only = (
        "async def policy(g):\n"
        "    if g.me['dead']:\n"
        "        await g.move_to(10263.3, 943.2, 1343.1)\n"
        "        return {'result': 'recovered'}\n"
        "    return await g.explore('east', 120)\n"
    )
    assert _death_zone_policy_conflict(
        dead_only,
        hazards,
        map_id=0,
        current_position=(-6240.0, 331.0, 382.0),
        radius_yards=35.0,
    ) is None

    alive_branch = (
        "async def policy(g):\n"
        "    if not g.me['dead']:\n"
        "        await g.move_to(10263.3, 943.2, 1343.1)\n"
        "    return {'result': 'done'}\n"
    )
    conflict = _death_zone_policy_conflict(
        alive_branch,
        hazards,
        map_id=0,
        current_position=(-6240.0, 331.0, 382.0),
        radius_yards=35.0,
    )
    assert conflict is not None and conflict["death_count"] == 2


def test_runner_rejects_revising_a_route_blocked_by_a_death_loop(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        now = time.time()
        for offset in (0, 100):
            recorded = now - 300 + offset
            client.journal.record("spirit_released", t=recorded)
            client.journal.record(
                "corpse_query",
                t=recorded + 1,
                result="found",
                map=0,
                x=100.0,
                y=50.0,
                z=10.0,
            )
            client.journal.record("resurrected", t=recorded + 2)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        previous_policy = (
            "async def policy(g):\n"
            "    return await g.move_to(100, 50, 10)\n"
        )
        turn = memory.save_strategy(
            intent="Approach the cave",
            plan=[],
            expectation="",
            cursor=0.0,
        )
        memory.record_episode(
            summary={},
            report={
                "reason": "finished",
                "result": {"result": "failed", "reason": "recent_death_zone"},
                "failed_actions": [
                    {"action": "move_to", "reason": "recent_death_zone"}
                ],
                "progress": {"changed": False, "changes": []},
            },
            policy=previous_policy,
            policy_fingerprint="previous",
            intent="Approach the cave",
        )
        backend = ScriptedBackend(
            [
                {
                    "action": "revise_policy",
                    "turn": turn,
                    "edits": [
                        {
                            "old": "g.move_to(100, 50, 10)",
                            "new": "g.move_to(100, 50, 10)  # retry",
                        }
                    ],
                    "intent": "Revise the cave approach",
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished" and result.policy_runs == 0
            rejected = client.journal.query(["revision_rejected"])[-1]
            assert rejected["reason"] == "death_route_replan_required"
            assert "Do not edit and resend that route" in memory.last_model_error
            context = json.loads(backend.requests[0][1]["content"])
            assert "fresh run_policy" in context["replan_request"]["instruction"]
            assert context["stuck_analysis"]["death_loop"] is True
            second_system = backend.requests[1][0]["content"]
            assert "revise_policy rejected" in second_system
            assert "fresh run_policy" in second_system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_decision_brief_surfaces_alternative_quest_givers_during_death_replan(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active = [
        {
            "quest_id": 218,
            "title": "The Stolen Journal",
            "complete": False,
            "objective_progress": [],
            "direction_hints": [],
        }
    ]
    situation = {
        "visible_quest_givers": [
            {
                "name": "Yori Crackhelm",
                "distance": 12.0,
                "quest_marker": "yellow_exclamation",
                "quest_status": "available",
            }
        ],
        "health": {"current": 96, "max": 96},
        "attackers": [],
    }
    try:
        blocked = runner._live_decision_brief(
            active,
            situation,
            replan_reason=(
                "movement into a recent death area was blocked; choose a different route"
            ),
        )
        normal = runner._live_decision_brief(active, situation)

        assert blocked["available_quest_givers"][0]["name"] == "Yori Crackhelm"
        assert any("safer objective" in line for line in blocked["required_next"])
        assert "available_quest_givers" not in normal
    finally:
        memory.close()


def test_death_hazard_guard_allows_moving_out_of_the_danger_radius(tmp_path):
    client = offline_client()
    client.map_id = 0
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    runner._active_death_hazards = [{"map": 0, "position": [100.0, 50.0, 10.0]}]
    try:
        client.position = Position(0, 0, 0)
        assert runner._movement_goal_guard(100, 50, 10)["reason"] == "recent_death_zone"
        client.position = Position(100, 50, 10)
        assert runner._movement_goal_guard(150, 50, 10) is None
    finally:
        memory.close()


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


def test_revision_mismatch_feedback_directs_a_fresh_policy(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "revise_policy",
                    "turn": 99,
                    "edits": [{"old": "dialog only offered quests", "new": "updated"}],
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")

        result = await runner.run(max_model_calls=2)

        assert result.reason == "model_finished"
        feedback = backend.requests[1][0]["content"]
        assert "policy_revision_failure" in feedback
        assert "fresh run_policy" in feedback
        assert "Do not repeat that edit" in feedback
        assert "Correct the reported error explicitly" not in feedback
        memory.close()

    asyncio.run(scenario())


def test_noop_revision_feedback_hides_stale_source_and_requests_a_fresh_policy(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.record_episode(
            summary={"event_count": 1, "counts": {}},
            report={
                "reason": "error",
                "error": "TypeError: list indices must be integers or slices, not str",
                "result": None,
                "progress": {"changed": False, "changes": []},
            },
            policy="async def policy(g):\n    return g.nearby(name='Rabbit')\n",
            policy_fingerprint="noop-revision",
            intent="Inspect nearby",
        )
        previous_turn = memory.recent_episodes(1)[-1]["turn"]
        backend = ScriptedBackend(
            [
                {
                    "action": "revise_policy",
                    "turn": previous_turn,
                    "edits": [
                        {
                            "old": "return g.nearby(name='Rabbit')",
                            "new": "return g.nearby(name='Rabbit')",
                        }
                    ],
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Inspect")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished"
            rejected = client.journal.query(["model_reply_rejected"])[-1]
            assert "made no change" in rejected["reason"]
            system = backend.requests[1][0]["content"]
            feedback = json.loads(
                system.split("CURRENT HOST FEEDBACK (highest priority for this decision):\n", 1)[1]
                .split("\nThe previous reply was rejected", 1)[0]
            )
            assert "fresh run_policy" in feedback["policy_revision_failure"]
            context = json.loads(backend.requests[1][1]["content"])
            assert "source" not in context["last_policy"]
            assert "previous revise_policy failed" in context["last_policy"]["source_omitted"]
        finally:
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


def test_productive_movement_policy_is_replayed_within_the_policy_budget(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.position = Position(0, 0, 0)
        moves = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None):
            client.position = Position(x, y, z)
            moves.append(round(x, 1))
            return {"result": "partial", "position": client.position.rounded()}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Travel",
            limits=AgentLimits(
                policy_continuation_runs=3,
                policy_continuation_min_seconds=1.0,
            ),
        )
        source = (
            "async def policy(g):\n"
            "    p = g.me['position']\n"
            "    return await g.move_to(p['x'] + 10, p['y'], p['z'])\n"
        )
        decision = AgentDecision(
            action="run_policy", intent="Travel", policy=source, timeout=30.0
        )
        try:
            report = await runner._run_policy(decision)
            assert report["continuations"] == 3
            assert moves == [10.0, 20.0, 30.0, 40.0]
            assert client.position.x == 40.0
        finally:
            memory.close()

    asyncio.run(scenario())


def test_completed_arrived_policy_is_not_replayed(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.position = Position(0, 0, 0)
        moves = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None):
            client.position = Position(x, y, z)
            moves.append(round(x, 1))
            return {"result": "arrived", "position": client.position.rounded()}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Explore",
            limits=AgentLimits(policy_continuation_runs=3),
        )
        source = (
            "async def policy(g):\n"
            "    p = g.me['position']\n"
            "    return await g.move_to(p['x'] + 10, p['y'], p['z'])\n"
        )
        decision = AgentDecision(
            action="run_policy", intent="Explore", policy=source, timeout=30.0
        )
        try:
            report = await runner._run_policy(decision)
            assert report["continuations"] == 0
            assert moves == [10.0]
            assert client.position.x == 10.0
        finally:
            memory.close()

    asyncio.run(scenario())


def test_explored_policy_is_replayed_until_the_continuation_budget(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.position = Position(0, 0, 0)
        moves = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None):
            client.position = Position(x, y, z)
            moves.append(round(x, 1))
            return {"result": "arrived", "position": client.position.rounded()}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Explore",
            limits=AgentLimits(policy_continuation_runs=2),
        )
        source = (
            "async def policy(g):\n"
            "    p = g.me['position']\n"
            "    await g.move_to(p['x'] + 10, p['y'], p['z'])\n"
            "    return {'result': 'explored'}\n"
        )
        decision = AgentDecision(
            action="run_policy", intent="Explore", policy=source, timeout=30.0
        )
        try:
            report = await runner._run_policy(decision)
            assert report["continuations"] == 2
            assert moves == [10.0, 20.0, 30.0]
        finally:
            memory.close()

    asyncio.run(scenario())


def test_policy_combat_intent_is_detected_from_actions_and_observation_checks():
    assert _policy_expects_combat("async def policy(g):\n    return 1\n") is False
    assert (
        _policy_expects_combat(
            "async def policy(g):\n    return await g.move_to(1, 2, 3)\n"
        )
        is False
    )
    assert (
        _policy_expects_combat(
            "async def policy(g):\n    return await g.move_to(1, 2, 3, stop_on_attack=True)\n"
        )
        is True
    )
    assert (
        _policy_expects_combat(
            "async def policy(g):\n    return await g.attack(2)\n"
        )
        is True
    )
    assert (
        _policy_expects_combat(
            "async def policy(g):\n    return await g.cast(585, 2)\n"
        )
        is True
    )
    assert (
        _policy_expects_combat(
            "async def policy(g):\n    return g.me['attackers']\n"
        )
        is True
    )
    plain_attack = (
        "async def policy(g):\n"
        "    await g.attack(2)\n"
        "    return {'result': 'started'}\n"
    )
    handled_attack = (
        "async def policy(g):\n"
        "    await g.move_to(1, 2, 3, stop_on_attack=True)\n"
        "    if g.me['attackers']:\n"
        "        await g.attack(2)\n"
        "    return {'result': 'handled'}\n"
    )
    assert _policy_has_combat_handling(plain_attack) is False
    assert _policy_has_combat_handling(handled_attack) is True
    attacking_state_only = (
        "async def policy(g):\n"
        "    if g.me['attacking'] is None:\n"
        "        await g.attack(2)\n"
        "    return 0\n"
    )
    assert _policy_expects_combat(attacking_state_only) is True
    assert _policy_has_combat_handling(attacking_state_only) is False


def test_policy_movement_through_attacks_detection_respects_stop_on_attack():
    assert (
        _policy_moves_through_attacks(
            "async def policy(g):\n    return await g.explore('north', 60)\n"
        )
        is True
    )
    assert (
        _policy_moves_through_attacks(
            "async def policy(g):\n    return await g.move_to(1, 2, 3)\n"
        )
        is True
    )
    assert (
        _policy_moves_through_attacks(
            "async def policy(g):\n    return await g.move_to(1, 2, 3, stop_on_attack=True)\n"
        )
        is False
    )
    assert (
        _policy_moves_through_attacks(
            "async def policy(g):\n    return await g.explore('north', 60, stop_on_attack=True)\n"
        )
        is False
    )
    assert (
        _policy_moves_through_attacks(
            "async def policy(g):\n    await g.sleep(1)\n"
        )
        is False
    )


def test_unexpected_attack_interrupts_noncombat_policy_but_not_combat_policy(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Explore")
        travel_source = (
            "async def policy(g):\n"
            "    await g.sleep(5)\n"
            "    return {'result': 'finished'}\n"
        )
        travel = AgentDecision(
            action="run_policy",
            intent="Travel",
            policy=travel_source,
            timeout=5.0,
        )
        combat_source = (
            "async def policy(g):\n"
            "    if False:\n"
            "        await g.attack(2)\n"
            "    await g.sleep(0.2)\n"
            "    return {'result': 'combat_ready'}\n"
        )
        combat = AgentDecision(
            action="run_policy",
            intent="Fight",
            policy=combat_source,
            timeout=5.0,
        )
        try:
            travel_task = asyncio.create_task(
                runner._run_policy(travel, source=travel_source)
            )
            await asyncio.sleep(0.05)
            client.journal.record(
                "melee",
                attacker="0x0000000000000002",
                target="0x0000000000000001",
                damage=5,
            )
            travel_report = await asyncio.wait_for(travel_task, 2)
            assert travel_report["reason"] == "interrupted"
            assert "unexpected attack" in travel_report["detail"]
            interrupted = client.journal.query(["unexpected_attack_interrupted"])
            assert len(interrupted) == 1
            assert interrupted[0]["attacker"] == "0x0000000000000002"
            assert "unexpected attack" in _policy_replan_reason(travel_report)
            assert any(
                "previous non-combat policy was interrupted" in note
                for note in diagnose_policy_report(travel_report)
            )

            combat_task = asyncio.create_task(
                runner._run_policy(combat, source=combat_source)
            )
            await asyncio.sleep(0.05)
            client.journal.record(
                "melee",
                attacker="0x0000000000000002",
                target="0x0000000000000001",
                damage=5,
            )
            combat_report = await asyncio.wait_for(combat_task, 2)
            assert combat_report["reason"] == "finished"
            assert combat_report["result"] == {"result": "combat_ready"}
            assert len(client.journal.query(["unexpected_attack_interrupted"])) == 1
        finally:
            memory.close()

    asyncio.run(scenario())


def test_unexpected_attack_does_not_interrupt_default_movement_policy(tmp_path):
    async def scenario():
        client = offline_client()
        calls = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None):
            calls.append((x, y, z, stop_on_attack))
            await asyncio.sleep(0.2)
            return {"result": "arrived"}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Explore")
        source = "async def policy(g):\n    return await g.move_to(1, 2, 3)\n"
        decision = AgentDecision(
            action="run_policy",
            intent="Move through a dangerous road",
            policy=source,
            timeout=5.0,
        )
        try:
            task = asyncio.create_task(runner._run_policy(decision, source=source))
            await asyncio.sleep(0.05)
            client.journal.record(
                "melee",
                attacker="0x0000000000000002",
                target="0x0000000000000001",
                damage=5,
            )
            report = await asyncio.wait_for(task, 2)
            assert report["reason"] == "finished"
            assert calls == [(1.0, 2.0, 3.0, False)]
            assert not client.journal.query(["unexpected_attack_interrupted"])
        finally:
            memory.close()

    asyncio.run(scenario())


def test_combat_handled_policy_can_enter_recorded_death_zone(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        now = time.time()
        for offset in (0, 100):
            recorded = now - 300 + offset
            client.journal.record("spirit_released", t=recorded)
            client.journal.record(
                "corpse_query",
                t=recorded + 1,
                result="found",
                map=0,
                x=100.0,
                y=50.0,
                z=10.0,
            )
            client.journal.record("resurrected", t=recorded + 2)
        calls = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None):
            calls.append((x, y, z, stop_on_attack))
            client.position = Position(x, y, z)
            return {"result": "arrived", "position": client.position.rounded()}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        policy = (
            "async def policy(g):\n"
            "    target = {'x': 100, 'y': 50, 'z': 10}\n"
            "    moved = await g.move_to(target['x'], target['y'], target['z'], "
            "stop_on_attack=True)\n"
            "    if moved['result'] == 'interrupted':\n"
            "        enemy = g.nearest(alive=True)\n"
            "        if enemy:\n"
            "            await g.attack(enemy)\n"
            "    return moved\n"
        )
        backend = ScriptedBackend(
            [
                {"action": "run_policy", "intent": "Fight through", "policy": policy},
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 1
            assert calls == [(100.0, 50.0, 10.0, True)]
            assert not client.journal.query(["death_zone_policy_rejected"])
            assert not client.journal.query(["action_failed"])
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_blocks_attack_policy_without_incoming_attacker_handling(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        now = time.time()
        for offset in (0, 100):
            recorded = now - 300 + offset
            client.journal.record("spirit_released", t=recorded)
            client.journal.record(
                "corpse_query",
                t=recorded + 1,
                result="found",
                map=0,
                x=100.0,
                y=50.0,
                z=10.0,
            )
            client.journal.record("resurrected", t=recorded + 2)
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        policy = (
            "async def policy(g):\n"
            "    target = {'x': 100, 'y': 50, 'z': 10}\n"
            "    moved = await g.move_to(target['x'], target['y'], target['z'])\n"
            "    if moved['result'] == 'arrived':\n"
            "        enemy = g.nearest(alive=True)\n"
            "        if enemy and g.me['attacking'] is None:\n"
            "            await g.attack(enemy)\n"
            "    return moved\n"
        )
        backend = ScriptedBackend(
            [
                {"action": "run_policy", "intent": "Fight to cave", "policy": policy},
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            assert client.journal.query(["death_zone_policy_rejected"])
        finally:
            memory.close()

    asyncio.run(scenario())


def test_policy_with_nonrepeatable_action_is_not_replayed(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.position = Position(0, 0, 0)
        moves = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None):
            client.position = Position(x, y, z)
            moves.append(round(x, 1))
            return {"result": "partial", "position": client.position.rounded()}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Travel",
            limits=AgentLimits(policy_continuation_runs=3),
        )
        source = (
            "async def policy(g):\n"
            "    if False:\n"
            "        await g.talk_to(2)\n"
            "    p = g.me['position']\n"
            "    return await g.move_to(p['x'] + 10, p['y'], p['z'])\n"
        )
        decision = AgentDecision(
            action="run_policy", intent="Travel", policy=source, timeout=30.0
        )
        try:
            report = await runner._run_policy(decision)
            assert report["continuations"] == 0
            assert moves == [10.0]
        finally:
            memory.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "action", ["sell_item", "destroy_item", "repair_item", "repair_items"]
)
def test_inventory_mutating_action_is_not_replayed(tmp_path, action):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.position = Position(0, 0, 0)
        moves = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None):
            client.position = Position(x, y, z)
            moves.append(round(x, 1))
            return {"result": "partial", "position": client.position.rounded()}

        client.move_to = move_to
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(
            client,
            ScriptedBackend([]),
            memory,
            goal="Travel",
            limits=AgentLimits(policy_continuation_runs=3),
        )
        source = (
            "async def policy(g):\n"
            f"    if False:\n        await g.{action}('0x4000000000000010')\n"
            "    p = g.me['position']\n"
            "    return await g.move_to(p['x'] + 10, p['y'], p['z'])\n"
        )
        decision = AgentDecision(
            action="run_policy", intent="Travel", policy=source, timeout=30.0
        )
        try:
            report = await runner._run_policy(decision)
            assert report["continuations"] == 0
            assert moves == [10.0]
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
                        "async def policy(g):\n"
                        "    if False:\n"
                        "        await g.attack(2)\n"
                        "    g.log('fighting')\n"
                        "    await g.sleep(30)\n"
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
            limits=AgentLimits(
                wake_on_attack=True,
                wake_on_low_health=False,
                attack_wake_cooldown=0.0,
            ),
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


def test_incoming_melee_does_not_interrupt_a_combat_aware_move_in_progress(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Move through hostile ground",
                    "policy": (
                        "async def policy(g):\n"
                        "    if False:\n"
                        "        await g.attack(2)\n"
                        "    g.log('moving')\n"
                        "    await g.sleep(0.2)\n"
                        "    return {'result': 'arrived'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Travel",
            limits=AgentLimits(wake_on_low_health=False),
        )
        await client._moving.acquire()
        task = asyncio.create_task(runner.run(max_model_calls=2))
        try:
            assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
            client.journal.record(
                "melee",
                attacker="0x0000000000000063",
                target="0x0000000000000001",
            )
            await asyncio.sleep(0.05)
            assert not task.done()
        finally:
            client._moving.release()
        result = await asyncio.wait_for(task, 5)
        assert result.reason == "model_finished"
        episode = memory.recent_episodes(1)[-1]
        assert episode["report"]["reason"] == "finished"
        assert episode["report"]["result"] == {"result": "arrived"}
        memory.close()

    asyncio.run(scenario())


def test_incoming_melee_does_not_interrupt_combat_aware_policy_after_movement(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Explore",
                    "policy": (
                        "async def policy(g):\n"
                        "    if False:\n"
                        "        await g.attack(2)\n"
                        "    g.log('moving')\n"
                        "    await g.sleep(0.2)\n"
                        "    return {'result': 'arrived'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Travel",
            limits=AgentLimits(wake_on_low_health=False),
        )
        task = asyncio.create_task(runner.run(max_model_calls=2))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        client.journal.record("move_finished", position=client.position.rounded())
        client.journal.record(
            "melee",
            attacker="0x0000000000000063",
            target="0x0000000000000001",
        )
        await asyncio.sleep(0.05)
        assert not task.done()
        result = await asyncio.wait_for(task, 5)
        assert result.reason == "model_finished"
        episode = memory.recent_episodes(1)[-1]
        assert episode["report"]["reason"] == "finished"
        memory.close()

    asyncio.run(scenario())


def test_low_health_wakes_idle_policy_but_not_autoattack_loop(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Fight until the target dies",
                    "policy": (
                        "async def policy(g):\n"
                        "    g.log('fighting')\n"
                        "    await g.sleep(0.2)\n"
                        "    return {'result': 'finished'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        client.attacking = 99
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Combat",
            limits=AgentLimits(wake_on_low_health=True),
        )
        task = asyncio.create_task(runner.run(max_model_calls=2))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        client.journal.record(
            "unit_changed",
            guid="0x0000000000000001",
            health=10,
            max_health=100,
        )
        await asyncio.sleep(0.05)
        assert not task.done()
        result = await asyncio.wait_for(task, 5)
        assert result.reason == "model_finished"
        assert memory.recent_episodes(1)[-1]["report"]["reason"] == "finished"

        idle_backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Wait",
                    "policy": (
                        "async def policy(g):\n"
                        "    g.log('waiting')\n"
                        "    await g.sleep(30)\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        client.attacking = None
        runner = AgentRunner(
            client,
            idle_backend,
            memory,
            goal="Recover",
            limits=AgentLimits(wake_on_low_health=True),
        )
        task = asyncio.create_task(runner.run(max_model_calls=2))
        assert await client.wait_until(
            lambda: len(client.journal.query(["policy_log"])) >= 2
        )
        client.journal.record(
            "unit_changed",
            guid="0x0000000000000001",
            health=10,
            max_health=100,
        )
        result = await asyncio.wait_for(task, 5)
        assert result.reason == "model_finished"
        episode = memory.recent_episodes(1)[-1]["report"]
        assert episode["reason"] == "interrupted"
        assert episode["detail"] == "this character's health fell below the attention threshold"
        memory.close()

    asyncio.run(scenario())


def test_default_runner_interrupts_noncombat_policy_for_attack_but_not_low_health(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Keep acting",
                    "policy": (
                        "async def policy(g):\n"
                        "    g.log('acting')\n"
                        "    await g.sleep(0.2)\n"
                        "    return {'result': 'finished'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Act")
        task = asyncio.create_task(runner.run(max_model_calls=2))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        client.journal.record(
            "unit_changed",
            guid="0x0000000000000001",
            health=10,
            max_health=100,
        )
        await asyncio.sleep(0.05)
        assert not task.done()
        client.journal.record(
            "melee",
            attacker="0x0000000000000063",
            target="0x0000000000000001",
        )
        result = await asyncio.wait_for(task, 5)
        assert result.reason == "model_finished"
        episode = memory.recent_episodes(1)[-1]
        assert episode["report"]["reason"] == "interrupted"
        assert "unexpected attack" in episode["report"]["detail"]
        memory.close()

    asyncio.run(scenario())


def test_default_runner_still_wakes_when_the_character_dies(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Wait",
                    "policy": (
                        "async def policy(g):\n"
                        "    g.log('waiting')\n"
                        "    await g.sleep(30)\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Wait")
        task = asyncio.create_task(runner.run(max_model_calls=1))
        assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
        client.objects.get(1).fields[F.UNIT_HEALTH] = 0
        client.journal.record(
            "unit_changed",
            guid="0x0000000000000001",
            health=0,
            max_health=100,
        )
        result = await asyncio.wait_for(task, 5)
        assert result.reason == "max_model_calls"
        episode = memory.recent_episodes(1)[-1]["report"]
        assert episode["reason"] == "interrupted"
        assert episode["detail"] == "this character died"
        memory.close()

    asyncio.run(scenario())


def test_death_recovery_policy_is_not_interrupted_by_zero_health_events(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[F.UNIT_HEALTH] = 0
        me.fields[F.PLAYER_FLAGS] = 0x10
        assert client.dead is True
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Recover")
        source = (
            "async def policy(g):\n"
            "    await g.sleep(0.2)\n"
            "    return {'result': 'recovered'}\n"
        )
        decision = AgentDecision(
            action="run_policy",
            intent="Recover from death",
            policy=source,
            timeout=5.0,
        )
        try:
            task = asyncio.create_task(runner._run_policy(decision, source=source))
            await asyncio.sleep(0.05)
            client.journal.record(
                "unit_changed",
                guid="0x0000000000000001",
                health=0,
                max_health=100,
            )
            result = await asyncio.wait_for(task, 5)
            assert result["reason"] == "finished"
            assert result["result"] == {"result": "recovered"}
        finally:
            memory.close()

    asyncio.run(scenario())


def test_second_death_transition_interrupts_an_active_recovery_policy(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[F.UNIT_HEALTH] = 0
        me.fields[F.PLAYER_FLAGS] = 0x10
        assert client.dead is True
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Recover")
        source = (
            "async def policy(g):\n"
            "    await g.sleep(0.4)\n"
            "    return {'result': 'recovered'}\n"
        )
        decision = AgentDecision(
            action="run_policy",
            intent="Recover from death",
            policy=source,
            timeout=5.0,
        )
        try:
            task = asyncio.create_task(runner._run_policy(decision, source=source))
            await asyncio.sleep(0.05)
            me.fields[F.UNIT_HEALTH] = 20
            me.fields[F.PLAYER_FLAGS] = 0
            client.journal.record(
                "unit_changed",
                guid="0x0000000000000001",
                health=20,
                max_health=100,
            )
            await asyncio.sleep(0.05)
            me.fields[F.UNIT_HEALTH] = 0
            client.journal.record(
                "unit_changed",
                guid="0x0000000000000001",
                health=0,
                max_health=100,
            )
            result = await asyncio.wait_for(task, 5)
            assert result["reason"] == "interrupted"
            assert result["detail"] == "this character died"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_recent_combat_action_prevents_an_incoming_attack_from_interrupting_casting(tmp_path):
    import time

    async def scenario():
        client = offline_client()
        client.attacking = None
        client._last_combat_action_at = time.monotonic()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Cast until the fight ends",
                    "policy": (
                        "async def policy(g):\n"
                        "    if False:\n"
                        "        await g.cast(1, 2)\n"
                        "    g.log('casting')\n"
                        "    await g.sleep(0.2)\n"
                        "    return {'result': 'finished'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Combat",
            limits=AgentLimits(wake_on_attack=True, wake_on_low_health=False),
        )
        try:
            task = asyncio.create_task(runner.run(max_model_calls=2))
            assert await client.wait_until(lambda: client.journal.query(["policy_log"]))
            client.journal.record(
                "attack_started",
                attacker="0xF130000000000099",
                target="0x0000000000000001",
            )
            await asyncio.sleep(0.05)
            assert not task.done()
            result = await asyncio.wait_for(task, 5)
            assert result.reason == "model_finished"
            assert memory.recent_episodes(1)[-1]["report"]["reason"] == "finished"
        finally:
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
                        "async def policy(g):\n"
                        "    if False:\n"
                        "        await g.attack(2)\n"
                        "    g.log('advancing')\n"
                        "    await g.sleep(30)\n"
                    ),
                },
                {
                    "action": "run_policy",
                    "intent": "Respond to combat",
                    "policy": (
                        "async def policy(g):\n"
                        "    if False:\n"
                        "        await g.attack(2)\n"
                        "    g.log('responding')\n"
                        "    await g.sleep(30)\n"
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
                wake_on_attack=True,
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
            limits=AgentLimits(wake_on_attack=True, wake_on_low_health=False),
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


def test_invalid_save_skill_is_skipped_without_blocking_policy(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Run despite invalid optional skill metadata",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'checked'}\n"
                    ),
                    "save_skill": {
                        "name": "check_target",
                        "description": "Check a target",
                        "parameters": ["target"],
                    },
                }
            ]
        )
        try:
            result = await AgentRunner(client, backend, memory, goal="Check").run(
                max_model_calls=1
            )
            assert result.last_report["result"] == {"result": "checked"}
            assert memory.list_skills() == []
            assert "save_skill" in (memory.last_model_error or "")
            event = client.journal.query(["skill_save_skipped"])[-1]
            assert "policy(g)" in event["reason"]
        finally:
            memory.close()

    asyncio.run(scenario())


def test_no_progress_policy_does_not_persist_claimed_memory_updates(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Turn in the delivery quest",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'target_not_observed'}\n"
                    ),
                    "memory_updates": [
                        {
                            "kind": "semantic",
                            "text": "Turned in the delivery quest to Talin Keeneye",
                        }
                    ],
                }
            ]
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Deliver the mail",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )
        try:
            result = await runner.run(max_model_calls=1)
            assert memory.recent_memories() == []
            assert result.last_report["execution"]["memory_updates_skipped"] == 1
            skipped = client.journal.query(["memory_updates_skipped"])[-1]
            assert skipped["reason"] == "no_observed_progress"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_completed_quest_rejects_reusing_the_previous_grind_skill(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 179
        me.fields[QUEST_LOG_START + 1] = 0
        client.quests[179] = {
            "quest_id": 179,
            "quest_method": 2,
            "title": "Dwarven Outfitters",
            "objective_text": "Return to Sten Stoutarm.",
            "objective_texts": ["Tough Wolf Meat: 8/8"],
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 750,
                    "required_item_count": 8,
                }
            ],
        }
        client.objects.objects[2] = WorldObject(
            2,
            "item",
            fields={F.OBJECT_ENTRY: 750, F.ITEM_STACK_COUNT: 8},
        )
        source = "async def policy(g):\n    return {'result': 'loot_checked'}\n"
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_skill(SkillDraft("grind_wolves", "Grind wolves", (), source))
        memory.record_episode(
            summary={},
            report={
                "reason": "finished",
                "result": {"result": "loot_checked"},
                "progress": {"changed": True},
                "execution": {"skill": "grind_wolves"},
            },
            policy=source,
            intent="Grind wolves",
        )
        backend = ScriptedBackend(
            [
                {"action": "run_skill", "name": "grind_wolves", "params": {}},
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete the quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished"
            rejected = client.journal.query(["skill_rejected"])[-1]
            assert rejected["reason"] == "completed_quest_turn_in_required"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_rewarded_quest_rejects_immediately_rerunning_the_stale_skill(tmp_path):
    async def scenario():
        client = offline_client()
        source = "async def policy(g):\n    return {'result': 'loot_checked'}\n"
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_skill(SkillDraft("grind_wolves", "Grind wolves", (), source))
        memory.record_episode(
            summary={},
            report={
                "reason": "finished",
                "result": {"result": "rewarded", "quest_id": 179},
                "progress": {"changed": True},
                "execution": {"skill": "grind_wolves"},
            },
            policy=source,
            intent="Turn in the quest",
        )
        backend = ScriptedBackend(
            [
                {"action": "run_skill", "name": "grind_wolves", "params": {}},
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Find the next quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished"
            rejected = client.journal.query(["skill_rejected"])[-1]
            assert rejected["reason"] == "stale_skill_after_reward"
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_explains_not_in_log_turn_in_and_available_giver_next_step(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.record_episode(
            summary={},
            report={
                "reason": "finished",
                "result": {"result": "failed", "reason": "not_in_log"},
                "progress": {"changed": False, "changes": []},
                "failed_actions": [
                    {"action": "complete_quest", "reason": "not_in_log", "args": [1, 179]}
                ],
            },
            intent="Repeat a completed quest turn-in",
        )
        backend = ScriptedBackend([{"action": "finish", "summary": "stopped"}])
        runner = AgentRunner(client, backend, memory, goal="Find the next quest")
        try:
            result = await runner.run(max_model_calls=1)
            assert result.reason == "model_finished"
            system = backend.requests[0][0]["content"]
            assert "TURN-IN ALREADY FINISHED" in system
            assert "Do not call complete_quest" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_clears_stale_turn_in_plan_on_not_in_log_result(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Turn in Kobold Camp Cleanup",
                "steps": [{"text": "Turn in quest 7", "status": "pending"}],
                "current_step": 0,
            }
        )
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Turn in quest 7",
                    "policy": (
                        "async def policy(g):\n"
                        "    return {'result': 'not_in_log', 'kind': 'none'}\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Find the next quest")
        try:
            await runner.run(max_model_calls=2)
            assert memory.work_plan is None
            assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
            reset = client.journal.query(["plan_reset_after_turn_in"])[-1]
            assert reset["reason"] == "stale_turn_in"
            assert "TURN-IN ALREADY FINISHED" in backend.requests[1][0]["content"]
            assert "PLAN REPAIR MODE" in backend.requests[1][0]["content"]
        finally:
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
                        "async def policy(g, message):\n"
                        "    return await g.say(undefined_variable)\n"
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
                    "edits": [{"old": "undefined_variable", "new": "message"}],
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
            assert tool["turn"] == 1 and "undefined_variable" in tool["source"]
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


def test_policy_succeeded_rejects_failed_search_even_after_movement():
    assert _policy_succeeded(
        {
            "reason": "finished",
            "result": {"result": "target_not_observed"},
            "progress": {"changed": True, "changes": ["position"], "moved_yards": 24.0},
        }
    ) is False
    assert _policy_succeeded(
        {
            "reason": "finished",
            "result": {"result": "loot_checked"},
            "progress": {"changed": True, "changes": ["position", "inventory"]},
        }
    ) is True


def test_inferred_objective_labels_distinguish_completed_and_active_creatures():
    old = _inferred_objective_labels(
        {
            "objective_text": (
                "Kill 7 Young Nightsabers and 4 Young Thistle Boars and return to "
                "Conservator Ilthalaine."
            ),
            "objectives": [
                {"creature_id": 2031, "kill_count": 7},
                {"creature_id": 1984, "kill_count": 4},
            ],
        }
    )
    new = _inferred_objective_labels(
        {
            "objective_text": (
                "Conservator Ilthalaine needs you to kill 7 Mangy Nightsabers and "
                "7 Thistle Boars."
            ),
            "objectives": [
                {"creature_id": 2032, "kill_count": 7},
                {"creature_id": 1985, "kill_count": 7},
            ],
        }
    )
    assert old == {0: "Young Nightsabers", 1: "Young Thistle Boars"}
    assert new == {0: "Mangy Nightsabers", 1: "Thistle Boars"}
    item = _inferred_objective_labels(
        {
            "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 3297,
                    "required_item_count": 8,
                }
            ],
        }
    )
    assert item == {0: "Fel Moss"}


def test_live_decision_brief_offers_observed_route_anchor_after_stalled_search(
    tmp_path,
):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active_quests = [
        {
            "quest_id": 21,
            "title": "Skirmish at Echo Ridge",
            "complete": False,
            "objective_text": "Kill 12 Kobold Laborers, then return to Marshal McBride.",
            "objective_progress": [
                {
                    "kind": "kill",
                    "creature_id": 80,
                    "label": "Kobold Laborers",
                    "current": 0,
                    "required": 12,
                    "remaining": 12,
                    "complete": False,
                }
            ],
            "speak_with": [],
            "direction_hints": [],
        }
    ]
    situation = {
        "active_quests": [
            {"quest_id": 21, "visible_matches": [], "prior_sightings": []}
        ],
        "recent_route_waypoints": [
            {
                "yards": 34.3,
                "bearing": "northwest",
                "position": {"x": -8876.3, "y": -142.1, "z": 80.2},
            },
            {
                "yards": 87.9,
                "bearing": "northeast",
                "position": {"x": -8826.7, "y": -206.8, "z": 83.8},
            },
        ],
        "recent_explore_headings": [{"heading": "south", "count": 3}],
        "visible_quest_givers": [],
        "health": {"current": 20, "max": 100},
    }
    try:
        assert _observed_route_hint(situation)["yards"] == 87.9
        brief = runner._live_decision_brief(
            active_quests,
            situation,
            last_report={
                "result": {"result": "needs_replan", "reason": "target_not_observed"},
                "progress": {"changed": False, "moved_yards": 0.0},
            },
        )
        assert brief["must_move"] is True
        assert brief["low_health"] == {"current": 20, "max": 100}
        assert any("Health is low (20/100)" in line for line in brief["required_next"])
        assert any(
            "Observed route anchor: 87.9 yards northeast" in line
            for line in brief["required_next"]
        )
        assert any(
            "repeated south (x3)" in line and "prefer a different heading" in line
            for line in brief["required_next"]
        )
        situation["recent_explore_headings"] = [{"heading": "south", "count": 1}]
        fresh_brief = runner._live_decision_brief(
            active_quests,
            situation,
            last_report={
                "result": {"result": "needs_replan", "reason": "target_not_observed"},
                "progress": {"changed": False, "moved_yards": 0.0},
            },
        )
        assert not any(
            "repeated south" in line for line in fresh_brief["required_next"]
        )
    finally:
        memory.close()


def test_recent_explore_headings_counts_explicit_policy_directions():
    west_policy = (
        "async def policy(g):\n"
        "    heading = 'west'\n"
        "    await g.explore(heading, 60)\n"
    )
    episodes = [
        {"policy": west_policy},
        {"policy": west_policy},
        {"intent": "Explore south", "policy": "async def policy(g): pass\n"},
        {
            "policy": (
                "async def policy(g):\n"
                "    await g.explore('northeast', 60, stop_on_discovery=False)\n"
            )
        },
    ]
    assert _recent_explore_headings(episodes) == [
        {"heading": "west", "count": 2},
        {"heading": "northeast", "count": 1},
        {"heading": "south", "count": 1},
    ]


def test_live_decision_brief_returns_to_a_prior_target_sighting(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active_quests = [
        {
            "quest_id": 457,
            "title": "The Balance of Nature",
            "complete": False,
            "objective_text": "Kill 7 Mangy Nightsabers and 7 Thistle Boars.",
            "kill_targets": [{"creature_id": 2032}, {"creature_id": 1985}],
            "objective_progress": [
                {
                    "kind": "kill",
                    "creature_id": 1985,
                    "label": "Thistle Boars",
                    "current": 1,
                    "required": 7,
                    "remaining": 6,
                    "complete": False,
                }
            ],
            "speak_with": [],
            "direction_hints": [],
        }
    ]
    situation = {
        "active_quests": [
            {
                "quest_id": 457,
                "visible_matches": [],
                "prior_sightings": [
                    {
                        "name": "Thistle Boar",
                        "entry": 1985,
                        "yards": 40.0,
                        "bearing": "south",
                        "position": {"x": 10657.5, "y": 789.2, "z": 1315.7},
                    }
                ],
            }
        ],
        "visible_quest_givers": [],
        "health": {"current": 60, "max": 60},
    }
    try:
        target_sighting = _nearest_target_sighting(active_quests, situation["active_quests"])
        assert target_sighting["entry"] == 1985
        assert target_sighting["x"] == 10657.5
        brief = runner._live_decision_brief(active_quests, situation)
        assert brief["suggested_target_waypoint"]["entry"] == 1985
        assert "g.move_to(10657.5, 789.2, 1315.7)" in brief["policy_instruction"]
        assert any(
            "Prior observed target sighting" in line and "Thistle Boar" in line
            for line in brief["required_next"]
        )
    finally:
        memory.close()


def test_live_decision_brief_surfaces_item_source_matches_and_rejects_item_queries(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Collect the quest item")
    active_quests = [
        {
            "quest_id": 459,
            "title": "The Woodland Protector",
            "complete": False,
            "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
            "kill_targets": [],
            "item_targets": [{"item_id": 3297, "count": 8}],
            "objective_progress": [
                {
                    "kind": "item",
                    "item_id": 3297,
                    "label": "Fel Moss",
                    "current": 0,
                    "required": 8,
                    "remaining": 8,
                    "complete": False,
                }
            ],
            "speak_with": ["Tarindrella"],
            "direction_hints": [],
        }
    ]
    situation = {
        "active_quests": [
            {
                "quest_id": 459,
                "observed_creature_matches": [
                    {
                        "name": "Grell",
                        "entry": 1988,
                        "level": 2,
                        "yards": 45.0,
                        "bearing": "east",
                        "position": {"x": 10421.3, "y": 975.0, "z": 1322.7},
                        "direct_target_match": False,
                    },
                    {
                        "name": "Grellkin",
                        "entry": 1989,
                        "level": 3,
                        "yards": 80.0,
                        "bearing": "east",
                    },
                ],
            }
        ],
        "visible_quest_givers": [],
        "health": {"current": 70, "max": 70},
    }
    try:
        brief = runner._live_decision_brief(active_quests, situation)
        assert brief["observed_creature_matches"][0]["name"] == "Grell"
        assert "g.move_to(10421.3, 975.0, 1322.7)" in brief["policy_instruction"]
        assert "Grell" in brief["policy_instruction"]
        assert brief["active_quests"][0]["observed_creature_matches"][0]["entry"] == 1988
        assert brief["suggested_search_waypoint"]["name"] == "Grell"
        assert brief["suggested_search_waypoint"]["x"] == 10421.3
        assert any(
            "inventory item, not a creature" in line
            and "Observed creatures matching quest-text words" in line
            and "Grell" in line
            for line in brief["required_next"]
        )
    finally:
        memory.close()


def test_live_decision_brief_uses_observed_creature_matches_as_waypoints(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active_quests = [
        {
            "quest_id": 218,
            "title": "The Stolen Journal",
            "complete": False,
            "objective_text": (
                "Grelin Whitebeard wants you to kill Grik'nir the Cold, and retrieve his journal."
            ),
            "kill_targets": [],
            "item_targets": [{"item_id": 2004, "count": 1}],
            "objective_progress": [
                {
                    "kind": "item",
                    "item_id": 2004,
                    "label": "Grelin's Journal",
                    "current": 0,
                    "required": 1,
                    "remaining": 1,
                    "complete": False,
                }
            ],
            "speak_with": ["Grelin Whitebeard"],
            "direction_hints": [],
        }
    ]
    situation = {
        "active_quests": [
            {
                "quest_id": 218,
                "observed_creature_matches": [
                    {
                        "name": "Grik'nir the Cold",
                        "entry": 808,
                        "level": 5,
                        "yards": 220.0,
                        "bearing": "southeast",
                        "position": {"x": -6508.8, "y": 300.8, "z": 370.5},
                        "direct_target_match": True,
                        "matched_quest_terms": ["grik", "cold"],
                    }
                ],
            }
        ],
        "visible_quest_givers": [],
        "health": {"current": 70, "max": 70},
    }
    try:
        brief = runner._live_decision_brief(active_quests, situation)
        target = brief["suggested_target_waypoint"]
        assert target["name"] == "Grik'nir the Cold" and target["direct_target_match"] is True
        assert target["x"] == -6508.8 and target["y"] == 300.8
        assert "g.move_to(-6508.8, 300.8, 370.5)" in brief["policy_instruction"]
        assert any(
            "Prior observed target sighting" in line and "Grik'nir the Cold" in line
            for line in brief["required_next"]
        )
    finally:
        memory.close()


def test_policy_replan_and_diagnosis_detect_death_blocked_explore():
    report = {
        "reason": "finished",
        "result": {
            "result": "failed",
            "requested_heading": "south",
            "heading": "south",
            "reason": "recent_death_zone",
        },
        "failed_actions": [
            {
                "action": "explore",
                "args": ["south", 120],
                "requested_heading": "south",
                "heading": "south",
                "reason": "recent_death_zone",
            }
        ],
        "progress": {"changed": False, "changes": [], "moved_yards": 0.0},
    }
    assert "recent death area" in _policy_replan_reason(report)
    notes = diagnose_policy_report(report)
    assert any("g.explore was blocked along 'south'" in note for note in notes)
    assert any("Do not repeat that heading" in note for note in notes)


def test_policy_diagnosis_explains_inventory_full_reward_failure():
    notes = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "inventory_full"},
            "failed_actions": [
                {"action": "choose_reward", "result": "failed", "reason": "inventory_full"}
            ],
            "progress": {"changed": True, "changes": ["position"]},
        }
    )
    assert any(
        "every bag slot is full" in note and "g.destroy_item" in note for note in notes
    )
    entry_confusion = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "item_not_in_bag"},
            "failed_actions": [
                {"action": "destroy_item", "result": "failed", "reason": "item_not_in_bag"}
            ],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("never pass the numeric item entry" in note for note in entry_confusion)

    objective_shape = diagnose_policy_report(
        {
            "reason": "error",
            "error": "Traceback (most recent call last):\nKeyError: 'required_item_id'",
            "failed_actions": [],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("required_by_active_quest" in note for note in objective_shape)

    awaited_sync = diagnose_policy_report(
        {
            "reason": "error",
            "error": (
                "Traceback (most recent call last):\n"
                "TypeError: object NoneType can't be used in 'await' expression"
            ),
            "failed_actions": [],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("Do not await g.nearby" in note for note in awaited_sync)

    bad_talk = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "invalid_arguments"},
            "failed_actions": [
                {"action": "talk_to", "reason": "invalid_arguments"}
            ],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("not `talk_to(npc=...)`" in note for note in bad_talk)

    vendor_missing = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "vendor_not_visible"},
            "failed_actions": [
                {"action": "sell_item", "result": "failed", "reason": "vendor_not_visible"}
            ],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any(
        "No vendor was within reach" in note and "g.destroy_item" in note
        for note in vendor_missing
    )
    invalid_count = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "invalid_count"},
            "failed_actions": [
                {"action": "sell_item", "result": "failed", "reason": "invalid_count"}
            ],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any(
        "aggregates multiple stacks" in note and "omit count" in note
        for note in invalid_count
    )
    unconfirmed = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "no_inventory_update"},
            "failed_actions": [
                {
                    "action": "sell_item",
                    "result": "failed",
                    "reason": "no_inventory_update",
                }
            ],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("Re-read g.inventory" in note for note in unconfirmed)
    assert "no vendor was reachable" in _policy_replan_reason(
        {
            "reason": "finished",
            "failed_actions": [
                {"action": "sell_item", "reason": "vendor_not_visible"}
            ],
        }
    )
    repair_missing = diagnose_policy_report(
        {
            "reason": "finished",
            "result": {"result": "failed", "reason": "repairer_not_visible"},
            "failed_actions": [
                {
                    "action": "repair_items",
                    "result": "failed",
                    "reason": "repairer_not_visible",
                }
            ],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any(
        "No repair-capable NPC was within reach" in note
        and "can_repair=True" in note
        for note in repair_missing
    )
    repair_unfunded = diagnose_policy_report(
        {
            "reason": "finished",
            "failed_actions": [
                {
                    "action": "repair_items",
                    "result": "failed",
                    "reason": "no_repair_update",
                }
            ],
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any(
        "destroying an item earns no coin" in note
        and "g.sell_item" in note
        and "inventory_details['items']" in note
        for note in repair_unfunded
    )
    assert "no repair was observed" in _policy_replan_reason(
        {
            "reason": "finished",
            "failed_actions": [
                {"action": "repair_items", "reason": "no_repair_update"}
            ],
        }
    )


def test_runner_guides_visible_quest_giver_interaction_after_noop(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            name="Balir Frosthammer",
            position=Position(3, 0, 0),
            fields={
                F.UNIT_NPC_FLAGS: 2,
                F.UNIT_HEALTH: 100,
                F.UNIT_MAXHEALTH: 100,
            },
        )
        client.questgiver_statuses[2] = "available"
        memory = AgentMemory(tmp_path, agent_id="Daria")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Find a quest giver",
                    "policy": "async def policy(g):\n    return None\n",
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished"
            context = json.loads(backend.requests[1][1]["content"])
            assert any(
                "Moving to a quest giver does not accept a quest" in line
                for line in context["decision_brief"]["diagnosis"]
            )
            assert any(
                "g.accept_quest(npc, quest_id)" in line
                for line in context["decision_brief"]["required_next"]
            )
        finally:
            memory.close()

    asyncio.run(scenario())


def test_recent_attacker_observations_use_only_observed_attacks_on_self(tmp_path):
    client = offline_client()
    client.guid = 1
    attacker = WorldObject(2, "creature", name="Frostmane Troll Whelp")
    client.objects.objects[2] = attacker
    client.journal.record(
        "melee", attacker="0x0000000000000002", target="0x0000000000000001", damage=3
    )
    client.journal.record(
        "melee", attacker="0x0000000000000002", target="0x0000000000000009", damage=2
    )
    client.journal.record(
        "unexpected_attack_interrupted",
        attacker="0x0000000000000002",
        attacker_name="Frostmane Troll Whelp",
    )
    memory = AgentMemory(tmp_path, agent_id="Brenna")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Travel")
    try:
        recent = runner._recent_attacker_observations()
        assert recent == [
            {
                "guid": "0x0000000000000002",
                "attacks": 2,
                "name": "Frostmane Troll Whelp",
                "last_kind": "unexpected_attack_interrupted",
                "last_damage": 3,
                "last_seen_seconds_ago": recent[0]["last_seen_seconds_ago"],
            }
        ]
        assert recent[0]["last_seen_seconds_ago"] >= 0
    finally:
        memory.close()


def test_false_hostility_policy_conflict_requires_npc_flags_and_observed_threat():
    policy = (
        "async def policy(g):\n"
        "    units = g.nearby(alive=True, npc_flags=0)\n"
        "    if units:\n"
        "        return {'result': 'needs_replan', 'reason': 'nearby hostile creatures'}\n"
    )
    assert _false_hostility_policy_conflict(policy) == "nearby hostile creatures"
    identifier_policy = (
        "async def policy(g):\n"
        "    hostile_creatures = g.nearby(npc_flags=0, alive=True)\n"
        "    if hostile_creatures:\n"
        "        return\n"
    )
    assert _false_hostility_policy_conflict(identifier_policy) == "hostile_creatures"
    generic_policy = (
        "async def policy(g):\n"
        "    hostile_creatures = g.nearby(alive=True)\n"
        "    if hostile_creatures:\n"
        "        return\n"
    )
    assert _false_hostility_policy_conflict(generic_policy) == "hostile_creatures"
    concrete_target = (
        "async def policy(g):\n"
        "    hostile_creatures = g.nearby(entry=[80], alive=True)\n"
        "    if hostile_creatures:\n"
        "        return\n"
    )
    assert _false_hostility_policy_conflict(concrete_target) is None
    assert (
        _false_hostility_policy_conflict(policy, active_attackers=True) is None
    )
    assert (
        _false_hostility_policy_conflict(policy, recent_attackers=True) is None
    )
    observed_threat = (
        "async def policy(g):\n"
        "    attackers = g.nearby(alive=True, recent_attacker=True)\n"
        "    if attackers:\n"
        "        return {'result': 'fight', 'reason': 'observed enemy attacker'}\n"
    )
    assert _false_hostility_policy_conflict(observed_threat) is None


def test_live_decision_brief_reassesses_false_hostility_stop(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Daria")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active_quests = [
        {
            "quest_id": 218,
            "title": "The Stolen Journal",
            "complete": False,
            "objective_text": "Kill Grik'nir the Cold and retrieve the journal.",
            "objective_progress": [],
            "direction_hints": [],
        }
    ]
    situation = {
        "active_quests": [{"quest_id": 218, "observed_creature_matches": []}],
        "visible_quest_givers": [],
        "health": {"current": 96, "max": 96},
        "attackers": [],
        "recent_attackers": [],
    }
    report = {
        "reason": "finished",
        "result": {"result": "needs_replan", "reason": "nearby hostile creatures"},
        "progress": {"changed": False, "changes": [], "moved_yards": 0.0},
    }
    try:
        brief = runner._live_decision_brief(active_quests, situation, last_report=report)
        assert "npc_flags" in brief["hostility_reassessment"]
        assert "never a hostility test" in brief["policy_instruction"]
        assert any(
            "instead of returning needs_replan" in line
            for line in brief["required_next"]
        )
        plan_brief = runner._live_decision_brief(
            active_quests,
            situation,
            work_plan_focus={"objective": "Avoid the hostile cluster"},
        )
        assert "No active attacker is observed" in plan_brief["hostility_reassessment"]

        situation["recent_attackers"] = [
            {
                "guid": "0x2",
                "name": "Frostmane Troll Whelp",
                "attacks": 4,
                "last_seen_seconds_ago": 42.0,
            }
        ]
        with_history = runner._live_decision_brief(
            active_quests, situation, last_report=report
        )
        assert with_history["recent_attackers"][0]["name"] == "Frostmane Troll Whelp"
        assert "Frostmane Troll Whelp (42s ago)" in with_history["policy_instruction"]
    finally:
        memory.close()


def test_runner_replaces_false_hostility_replan_with_observed_feedback(tmp_path):
    async def scenario():
        client = offline_client()
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            name="Coldridge Mountaineer",
            position=Position(5, 0, 0),
            fields={
                F.UNIT_HEALTH: 100,
                F.UNIT_MAXHEALTH: 100,
                F.UNIT_LEVEL: 55,
                F.UNIT_FACTIONTEMPLATE: 57,
            },
        )
        memory = AgentMemory(tmp_path, agent_id="Daria")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Find a safer target",
                    "policy": (
                        "async def policy(g):\n"
                        "    creatures = g.nearby(name='Coldridge Mountaineer', alive=True)\n"
                        "    if creatures:\n"
                        "        return {'result': 'needs_replan', "
                        "'reason': 'nearby hostile creatures'}\n"
                        "    return {'result': 'no_creatures'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished"
            feedback = client.journal.query(["hostility_reassessment_feedback"])
            assert len(feedback) == 1
            assert feedback[0]["previous_reason"] == "nearby hostile creatures"
            assert "does not prove hostility" in memory.last_model_error
            second_context = json.loads(backend.requests[1][1]["content"])
            replan = second_context["replan_request"]["reason"]
            assert "No active attacker was observed" in replan
            assert "npc_flags=0 does not prove hostility" in replan
            assert "nearby hostile creatures" not in replan
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_rejects_npc_flags_as_hostility_test_without_observed_attacker(tmp_path):
    async def scenario():
        client = offline_client()
        client.objects.objects[2] = WorldObject(
            2,
            "creature",
            name="Coldridge Mountaineer",
            position=Position(5, 0, 0),
            fields={F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        )
        memory = AgentMemory(tmp_path, agent_id="Daria")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Find a safer target",
                    "policy": (
                        "async def policy(g):\n"
                        "    units = g.nearby(alive=True, npc_flags=0)\n"
                        "    if units:\n"
                        "        return {'result': 'needs_replan', "
                        "'reason': 'nearby hostile creatures'}\n"
                        "    return {'result': 'moved'}\n"
                    ),
                },
                {"action": "finish", "summary": "done"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.reason == "model_finished"
            assert result.policy_runs == 0
            rejected = client.journal.query(["false_hostility_policy_rejected"])
            assert len(rejected) == 1
            assert rejected[0]["reason"] == "nearby hostile creatures"
            assert "does not prove hostility" in memory.last_model_error
            second_system = backend.requests[1][0]["content"]
            assert "does not prove hostility" in second_system
            assert "recent_attacker" in second_system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_model_exchange_replans_stale_hostile_premise_only_without_observed_attacks(
    tmp_path,
):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path / "one", agent_id="Evelyn")
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Avoid the hostile cluster and explore the mine",
                "current_step": 0,
                "steps": [{"text": "Leave the hostile cluster", "done_when": "safe"}],
            }
        )
        backend = ScriptedBackend([{"action": "finish", "summary": "done"}])
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            await runner.run(max_model_calls=1)
            context = json.loads(backend.requests[0][1]["content"])
            replan_reason = context["replan_request"]["reason"]
            assert "plan text mentions hostiles" in replan_reason
            assert "no active attacker or recent attack" in replan_reason
            assert "No active attacker is observed" in context["decision_brief"][
                "hostility_reassessment"
            ]
        finally:
            memory.close()

        attacked_client = offline_client()
        attacked_client.journal.record(
            "melee",
            attacker="0x0000000000000002",
            target="0x0000000000000001",
            damage=3,
        )
        attacked_memory = AgentMemory(tmp_path / "two", agent_id="Evelyn")
        attacked_memory.save_work_plan(
            {
                "phase": "quest",
                "objective": "Avoid the hostile cluster and explore the mine",
                "current_step": 0,
                "steps": [{"text": "Leave the hostile cluster", "done_when": "safe"}],
            }
        )
        attacked_backend = ScriptedBackend([{"action": "finish", "summary": "done"}])
        attacked_runner = AgentRunner(
            attacked_client, attacked_backend, attacked_memory, goal="Quest"
        )
        try:
            await attacked_runner.run(max_model_calls=1)
            attacked_context = json.loads(attacked_backend.requests[0][1]["content"])
            assert "replan_request" not in attacked_context
            assert attacked_context["situation"]["recent_attackers"]
        finally:
            attacked_memory.close()

    asyncio.run(scenario())


def test_live_decision_brief_excludes_targets_inside_recent_death_area(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Daria")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active_quests = [
        {
            "quest_id": 218,
            "title": "The Stolen Journal",
            "complete": False,
            "objective_text": (
                "Grelin Whitebeard wants you to kill Grik'nir the Cold, and retrieve his journal."
            ),
            "kill_targets": [],
            "item_targets": [{"item_id": 2004, "count": 1}],
            "objective_progress": [
                {
                    "kind": "item",
                    "item_id": 2004,
                    "label": "Grelin's Journal",
                    "current": 0,
                    "required": 1,
                    "remaining": 1,
                    "complete": False,
                }
            ],
            "speak_with": ["Grelin Whitebeard"],
            "speak_with_role": "turn_in",
            "direction_hints": [],
        }
    ]
    cave = {
        "name": "Grik'nir the Cold",
        "entry": 808,
        "level": 5,
        "yards": 280.0,
        "bearing": "south",
        "position": {"x": -6508.8, "y": 300.8, "z": 370.5},
        "direct_target_match": True,
    }
    safe = {
        "name": "Grik'nir the Cold",
        "entry": 808,
        "level": 5,
        "yards": 40.0,
        "bearing": "east",
        "position": {"x": -6200.0, "y": 331.0, "z": 382.0},
        "direct_target_match": True,
    }
    situation = {
        "active_quests": [
            {"quest_id": 218, "observed_creature_matches": [cave, safe]}
        ],
        "visible_quest_givers": [],
        "health": {"current": 96, "max": 96},
    }
    try:
        brief = runner._live_decision_brief(
            active_quests,
            situation,
            avoid_positions=[[-6508.8, 300.8, 370.5]],
        )
        assert brief["suggested_target_waypoint"]["x"] == -6200.0
        assert "g.move_to(-6508.8, 300.8, 370.5)" not in brief["policy_instruction"]
        assert "-6508.8" not in json.dumps(brief)
        assert brief["unsafe_recent_death_targets"][0]["name"] == "Grik'nir the Cold"
        assert any(
            "inside a recorded recent death area" in line
            for line in brief["required_next"]
        )

        only_unsafe = {
            "active_quests": [
                {"quest_id": 218, "observed_creature_matches": [cave]}
            ],
            "visible_quest_givers": [],
            "health": {"current": 96, "max": 96},
        }
        blocked = runner._live_decision_brief(
            active_quests,
            only_unsafe,
            avoid_positions=[[-6508.8, 300.8, 370.5]],
        )
        assert "suggested_target_waypoint" not in blocked
        assert "suggested_search_waypoint" not in blocked
        assert "-6508.8" not in json.dumps(blocked)
        assert "inside a recorded recent death area" in blocked["policy_instruction"]
    finally:
        memory.close()


def test_live_decision_brief_suppresses_heading_that_hit_recent_death_zone(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Evelyn")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active_quests = [
        {
            "quest_id": 62,
            "title": "The Fargodeep Mine",
            "complete": False,
            "objective_text": (
                "Explore the Fargodeep Mine, then return to Marshal Dughan in Goldshire."
            ),
            "kill_targets": [],
            "item_targets": [{"item_id": 0, "count": 1}],
            "objective_progress": [
                {
                    "kind": "item",
                    "item_id": 0,
                    "label": "Explore the Fargodeep Mine",
                    "current": 0,
                    "required": 1,
                    "remaining": 1,
                    "complete": False,
                }
            ],
            "speak_with": ["Marshal Dughan"],
            "speak_with_role": "turn_in",
            "direction_hints": ["south"],
        }
    ]
    situation = {
        "active_quests": [{"quest_id": 62, "observed_creature_matches": []}],
        "visible_quest_givers": [],
        "health": {"current": 97, "max": 97},
    }
    report = {
        "reason": "finished",
        "result": {
            "result": "failed",
            "requested_heading": "south",
            "heading": "south",
            "reason": "recent_death_zone",
        },
        "failed_actions": [
            {
                "action": "explore",
                "args": ["south", 120],
                "requested_heading": "south",
                "heading": "south",
                "reason": "recent_death_zone",
            }
        ],
        "progress": {"changed": False, "changes": [], "moved_yards": 0.0},
    }
    try:
        fresh = runner._live_decision_brief(active_quests, situation)
        assert fresh["preferred_heading"] == "south"

        blocked = runner._live_decision_brief(
            active_quests, situation, last_report=report
        )
        assert "preferred_heading" not in blocked
        assert blocked["unsafe_preferred_heading"] == "south"
        assert blocked["blocked_explore_headings"] == ["south"]
        assert blocked["safe_explore_heading"] not in ("south",)
        assert blocked["safe_explore_heading"] in blocked["safe_explore_headings"]
        assert "g.explore('south'" not in blocked.get("policy_instruction", "")
        assert any(
            "The previous exploration along 'south' was blocked" in line
            and "Do not call g.explore on that heading again" in line
            for line in blocked["required_next"]
        )
    finally:
        memory.close()


def test_blocked_explore_headings_persist_across_adjacent_episodes(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Evelyn")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    episodes = [
        {
            "report": {
                "result": {
                    "result": "failed",
                    "requested_heading": "south",
                    "reason": "recent_death_zone",
                }
            }
        },
        {
            "report": {
                "failed_actions": [
                    {
                        "action": "explore",
                        "requested_heading": "east",
                        "reason": "recent_death_zone",
                    }
                ]
            }
        },
        {
            "report": {
                "result": {
                    "result": "no_path",
                    "requested_heading": "north",
                    "reason": "no reachable walkable point along that heading",
                }
            }
        },
    ]
    assert _recent_blocked_explore_headings(None, episodes) == [
        "north",
        "east",
        "south",
    ]
    situation = {
        "active_quests": [{"quest_id": 62, "observed_creature_matches": []}],
        "visible_quest_givers": [],
        "health": {"current": 97, "max": 97},
        "blocked_explore_headings": ["north", "east", "south"],
        "recent_explore_headings": [
            {"heading": "north", "count": 2},
            {"heading": "south", "count": 4},
            {"heading": "east", "count": 2},
        ],
    }
    try:
        brief = runner._live_decision_brief(
            [
                {
                    "quest_id": 62,
                    "title": "The Fargodeep Mine",
                    "complete": False,
                    "direction_hints": ["south"],
                }
            ],
            situation,
        )
        assert brief["blocked_explore_headings"] == ["north", "east", "south"]
        assert brief["safe_explore_heading"] not in ("north", "east", "south")
        assert not set(brief["safe_explore_headings"]) & {"north", "east", "south"}
        assert "safe_explore_heading" in brief["required_next"][0]
        assert "unreachable terrain" in brief["required_next"][0]
    finally:
        memory.close()


def test_blocked_explore_heading_policy_conflict_rejects_hardcoded_fallback():
    blocked = ["east", "south"]
    fallback = (
        "async def policy(g):\n"
        "    brief = g.decision_brief or {}\n"
        "    direction = brief.get('preferred_heading') or 'east'\n"
        "    return await g.explore(direction, 120)\n"
    )
    assert _blocked_explore_heading_policy_conflict(fallback, blocked) == {
        "action": "explore",
        "headings": ["east"],
    }
    adaptive = (
        "async def policy(g):\n"
        "    brief = g.decision_brief or {}\n"
        "    direction = brief.get('safe_explore_heading') or 'north'\n"
        "    return await g.explore(direction, 120)\n"
    )
    assert _blocked_explore_heading_policy_conflict(adaptive, blocked) is None
    skill = (
        "async def policy(g, heading):\n"
        "    return await g.explore(heading, 120)\n"
    )
    assert _blocked_explore_heading_policy_conflict(
        skill, blocked, params={"heading": "south"}
    ) == {"action": "explore", "headings": ["south"]}


def test_talk_to_name_policy_conflict_requires_observed_target():
    direct = "async def policy(g):\n    return await g.talk_to('Deputy Willem')\n"
    assert _talk_to_name_policy_conflict(direct) == {
        "action": "talk_to",
        "name": "Deputy Willem",
    }
    assigned = (
        "async def policy(g):\n"
        "    target_name = 'Sten Stoutarm'\n"
        "    return await g.talk_to(target_name)\n"
    )
    assert _talk_to_name_policy_conflict(assigned) == {
        "action": "talk_to",
        "name": "Sten Stoutarm",
    }
    skill = (
        "async def policy(g, target):\n"
        "    return await g.talk_to(target)\n"
    )
    assert _talk_to_name_policy_conflict(
        skill, params={"target": "Marshal McBride"}
    ) == {"action": "talk_to", "name": "Marshal McBride"}
    resolved = (
        "async def policy(g):\n"
        "    npc = g.nearest(name='Deputy Willem', radius=150)\n"
        "    if npc is not None:\n"
        "        return await g.talk_to(npc)\n"
    )
    assert _talk_to_name_policy_conflict(resolved) is None
    notes = diagnose_policy_report(
        {
            "reason": "error",
            "failed_actions": [{"action": "talk_to", "reason": "error"}],
            "progress": {"changed": False},
        }
    )
    assert any("name string was passed" in note for note in notes)


def test_runner_rejects_talk_to_name_before_execution(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Aldric")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Talk to Deputy Willem",
                    "policy": (
                        "async def policy(g):\n"
                        "    return await g.talk_to('Deputy Willem')\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            rejected = client.journal.query(["talk_to_name_rejected"])[-1]
            assert rejected["name"] == "Deputy Willem"
            assert "g.nearest(name='Deputy Willem'" in (memory.last_model_error or "")
            system = backend.requests[1][0]["content"]
            assert "RESPONSE FORMAT CORRECTION" in system
            assert "bare skill description" in system
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_rejects_missing_await_before_execution(tmp_path):
    async def scenario():
        client = offline_client()
        memory = AgentMemory(tmp_path, agent_id="Brenna")
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Talk to nearby giver",
                    "policy": (
                        "async def policy(g):\n"
                        "    npc = g.nearest(entry=658)\n"
                        "    g.talk_to(npc)\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            rejected = client.journal.query(["policy_await_rejected"])[-1]
            assert rejected["missing_await"] == ["talk_to"]
            assert rejected["unexpected_await"] == []
            assert "called without await" in (memory.last_model_error or "")
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_rejects_hardcoded_death_blocked_explore_heading(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        memory = AgentMemory(tmp_path, agent_id="Evelyn")
        memory.record_episode(
            summary={"event_count": 1, "counts": {"action_failed": 1}},
            report={
                "reason": "finished",
                "result": {
                    "result": "failed",
                    "requested_heading": "east",
                    "reason": "recent_death_zone",
                },
                "failed_actions": [
                    {
                        "action": "explore",
                        "requested_heading": "east",
                        "reason": "recent_death_zone",
                    }
                ],
                "progress": {"changed": False, "changes": []},
            },
            policy="async def policy(g):\n    return await g.explore('east', 120)\n",
            intent="Explore east",
        )
        backend = ScriptedBackend(
            [
                {
                    "action": "run_policy",
                    "intent": "Try east again",
                    "policy": (
                        "async def policy(g):\n"
                        "    brief = g.decision_brief or {}\n"
                        "    direction = brief.get('preferred_heading') or 'east'\n"
                        "    return await g.explore(direction, 120)\n"
                    ),
                },
                {"action": "finish", "summary": "stopped"},
            ]
        )
        runner = AgentRunner(client, backend, memory, goal="Complete a quest")
        try:
            result = await runner.run(max_model_calls=2)
            assert result.policy_runs == 0
            rejected = client.journal.query(
                ["blocked_explore_heading_policy_rejected"]
            )[-1]
            assert rejected["headings"] == ["east"]
            assert "blocked heading" in (memory.last_model_error or "")
        finally:
            memory.close()

    asyncio.run(scenario())


def test_model_context_removes_targets_inside_recent_death_areas(tmp_path):
    async def scenario():
        client = HeadlessClient(
            ServerSettings(), "test", "test", journal_path=tmp_path / "journal.jsonl"
        )
        client.guid = 1
        client.map_id = 0
        client.character = SimpleNamespace(name="Daria")
        client.position = Position(-6240.32, 331.03, 382.76)
        me = WorldObject(
            1,
            "player",
            name="Daria",
            fields={F.PLAYER_EXPLORED_ZONES_1: 0, QUEST_LOG_START: 218},
        )
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.objects.objects[1] = me
        client.quests[218] = {
            "quest_id": 218,
            "quest_method": 2,
            "title": "The Stolen Journal",
            "objective_text": (
                "Grelin Whitebeard wants you to kill Grik'nir the Cold, and retrieve his journal."
            ),
            "details": "My journal! They took it away to the cave.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 2004,
                    "required_item_count": 1,
                }
            ],
        }
        client.journal.record(
            "entered_world",
            character="Daria",
            map=0,
            position={"x": -6240.32, "y": 331.03, "z": 382.76},
        )
        client.journal.record(
            "appeared",
            guid="0xF1300003280005DE",
            type="creature",
            entry=808,
            name="Grik'nir the Cold",
            level=5,
            position={"x": -6508.8, "y": 300.8, "z": 370.5},
            t=time.time() - 500,
        )
        now = time.time()
        for offset, point in (
            (0, (-6508.8, 300.8, 370.5)),
            (100, (-6500.0, 305.0, 370.5)),
        ):
            client.journal.record("spirit_released", t=now - 300 + offset)
            client.journal.record(
                "corpse_query",
                t=now - 299 + offset,
                result="found",
                map=0,
                x=point[0],
                y=point[1],
                z=point[2],
            )
        memory = AgentMemory(tmp_path, agent_id="Daria")
        backend = ScriptedBackend([{"action": "finish", "summary": "done"}])
        runner = AgentRunner(client, backend, memory, goal="Quest")
        try:
            await runner.run(max_model_calls=1)
            context = json.loads(backend.requests[0][1]["content"])
            assert context["stuck_analysis"]["death_loop"] is True
            situation_quest = context["situation"]["active_quests"][0]
            assert situation_quest["observed_creature_matches"] == []
            brief = context["decision_brief"]
            assert "suggested_target_waypoint" not in brief
            assert "suggested_search_waypoint" not in brief
            assert brief["unsafe_recent_death_targets"][0]["name"] == "Grik'nir the Cold"
            assert "-6508.8" not in json.dumps(brief)
        finally:
            memory.close()

    asyncio.run(scenario())


def test_observed_quest_creature_match_supersedes_stale_heading_search_memory(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.save_strategy(
        intent="Explore southwest from the current position to search for Grik'nir the Cold.",
        plan=["Explore southwest"],
        expectation="Find the target",
        cursor=0.0,
    )
    memory.save_work_plan(
        {
            "phase": "quest",
            "objective": "Find Grik'nir the Cold",
            "current_step": 0,
            "fallback": "explore along a different heading",
            "steps": [
                {
                    "text": "Explore southwest from the current position",
                    "done_when": "discovered a new area",
                    "status": "active",
                }
            ],
        }
    )
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Find the target")
    situation = {
        "active_quests": [
            {
                "quest_id": 218,
                "title": "The Stolen Journal",
                "observed_creature_matches": [
                    {
                        "name": "Grik'nir the Cold",
                        "entry": 808,
                        "level": 5,
                        "yards": 220,
                        "bearing": "southeast",
                    }
                ],
            }
        ]
    }
    stale_review = {}
    recent_episodes = [
        {
            "intent": "Explore southwest from the current position to search for Grik'nir.",
            "policy": "async def policy(g):\n    return await g.explore('southwest', 120)\n",
        }
    ]
    stuck = {
        "last_intent": "Explore southwest from the current position to search for Grik'nir."
    }
    reflection = {
        "summary": "Explore southwest to find the target.",
        "diagnosis": "The target is not visible.",
        "next_test": "Explore southwest.",
    }
    memories = [
        {"text": "Explored west from the current position to search for Grik'nir."},
        {"text": "Observed Grik'nir the Cold in a cave."},
    ]
    last_policy = {
        "intent": "Explore southwest from the current position to search for Grik'nir.",
        "source": "async def policy(g):\n    return await g.explore('southwest', 120)\n",
    }
    try:
        matches = runner._apply_observed_quest_match_override(
            situation,
            stale_review=stale_review,
            recent_episodes=recent_episodes,
            stuck=stuck,
            reflection_context=reflection,
            memories=memories,
            last_policy=last_policy,
        )
        assert matches[0]["name"] == "Grik'nir the Cold"
        assert memory.work_plan is None and memory.strategy["intent"] == ""
        assert stale_review["work_plan_cleared"] and stale_review["strategy_cleared"]
        assert recent_episodes[0]["superseded_by_observed_match"]
        assert "source" not in last_policy and "superseded" in last_policy["source_omitted"]
        assert stuck["superseded_by_observed_match"]
        assert reflection["superseded_by_observed_match"]
        assert "g.sightings" in reflection["next_test"]
        assert [item["text"] for item in memories] == [
            "Observed Grik'nir the Cold in a cave."
        ]
        reset = client.journal.query(["observed_quest_match_plan_reset"])[-1]
        assert reset["sources"] == ["work_plan", "strategy"]
        assert reset["observed_matches"] == ["Grik'nir the Cold"]
    finally:
        memory.close()


def test_live_decision_brief_prioritizes_visible_target_combat(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    active_quests = [
        {
            "quest_id": 457,
            "title": "The Balance of Nature",
            "complete": False,
            "objective_text": "Kill 7 Mangy Nightsabers and 7 Thistle Boars.",
            "kill_targets": [{"creature_id": 1985}],
            "objective_progress": [
                {
                    "kind": "kill",
                    "creature_id": 1985,
                    "label": "Thistle Boars",
                    "current": 1,
                    "required": 7,
                    "remaining": 6,
                    "complete": False,
                }
            ],
            "speak_with": [],
            "direction_hints": ["south"],
        }
    ]
    situation = {
        "active_quests": [
            {
                "quest_id": 457,
                "visible_matches": [
                    {"name": "Thistle Boar", "entry": 1985, "distance": 20.0}
                ],
                "prior_sightings": [
                    {
                        "name": "Thistle Boar",
                        "entry": 1985,
                        "yards": 40.0,
                        "bearing": "south",
                        "position": {"x": 10657.5, "y": 789.2, "z": 1315.7},
                    }
                ],
            }
        ],
        "visible_quest_givers": [],
        "health": {"current": 60, "max": 60},
    }
    try:
        assert _nearest_target_sighting(active_quests, situation["active_quests"]) is None
        brief = runner._live_decision_brief(active_quests, situation)
        assert brief["visible_targets_present"] is True
        assert "suggested_target_waypoint" not in brief
        assert "preferred_heading" not in brief
        assert "g.attack" in brief["policy_instruction"]
        assert any(
            "Visible target match(es)" in line for line in brief["required_next"]
        )
    finally:
        memory.close()


def test_policy_diagnosis_flags_found_but_unattacked_live_target():
    notes = diagnose_policy_report(
        {
            "result": {
                "result": "target_found",
                "target": {"name": "Thistle Boar", "alive": True, "health": 100},
            },
            "progress": {"changed": False, "changes": []},
        }
    )
    assert any("without attacking it" in note for note in notes)
    named = diagnose_policy_report(
        {
            "result": {"result": "target_found", "target": "Thistle Boar"},
            "progress": {"changed": True, "changes": ["position"]},
        }
    )
    assert any("without attacking it" in note for note in named)
    assert _policy_replan_reason(
        {
            "result": {"result": "target_found", "target": "Thistle Boar"},
            "progress": {"changed": True, "changes": ["position"]},
        }
    ) == "target observed but not engaged"


def test_target_sighting_distinguishes_quest_objectives_from_later_turn_ins():
    item_quest = {
        "quest_id": 47,
        "complete": False,
        "objective_text": 'Bring 10 Gold Dust to Remy "Two Times" in Goldshire.',
        "speak_with": ['Remy "Two Times"'],
        "item_targets": [{"item_id": 773, "count": 10}],
        "kill_targets": [],
    }
    seek_quest = {
        "quest_id": 458,
        "complete": False,
        "objective_text": "Seek out the dryad known as Tarindrella.",
        "speak_with": ["Tarindrella"],
        "item_targets": [],
        "kill_targets": [],
    }
    completed_quest = {
        "quest_id": 457,
        "complete": True,
        "objective_text": "Return to Conservator Ilthalaine.",
        "speak_with": ["Conservator Ilthalaine"],
        "item_targets": [],
        "kill_targets": [],
    }
    assert _nearest_target_sighting(
        [item_quest],
        [
            {
                "quest_id": 47,
                "visible_matches": [],
                "prior_sightings": [
                    {
                        "name": 'Remy "Two Times"',
                        "entry": 1000,
                        "yards": 20.0,
                        "bearing": "north",
                        "position": {"x": 20.0, "y": 0.0, "z": 0.0},
                    }
                ],
            }
        ],
    ) is None
    seek_sighting = _nearest_target_sighting(
        [seek_quest],
        [
            {
                "quest_id": 458,
                "visible_matches": [],
                "prior_sightings": [
                    {
                        "name": "Tarindrella",
                        "entry": 1992,
                        "yards": 25.0,
                        "bearing": "north",
                        "position": {"x": 25.0, "y": 0.0, "z": 0.0},
                    }
                ],
            }
        ],
    )
    assert seek_sighting["purpose"] == "interact"
    assert seek_sighting["position"] == {"x": 25.0, "y": 0.0, "z": 0.0}
    turn_in = _nearest_target_sighting(
        [completed_quest],
        [
            {
                "quest_id": 457,
                "visible_matches": [],
                "prior_sightings": [
                    {
                        "name": "Conservator Ilthalaine",
                        "entry": 2079,
                        "yards": 15.0,
                        "bearing": "west",
                        "position": {"x": 0.0, "y": 15.0, "z": 0.0},
                    }
                ],
            }
        ],
    )
    assert turn_in["purpose"] == "turn_in"


def test_related_area_sightings_anchor_active_quest_to_prior_landmark(tmp_path):
    async def scenario():
        client = HeadlessClient(
            ServerSettings(), "test", "test", journal_path=tmp_path / "journal.jsonl"
        )
        client.guid = 1
        client.map_id = 0
        client.character = SimpleNamespace(name="Evelyn")
        client.position = Position(-8902.59, -162.61, 81.94)
        me = WorldObject(
            1,
            "player",
            name="Evelyn",
            fields={F.PLAYER_EXPLORED_ZONES_1: 0, QUEST_LOG_START: 21},
        )
        client.objects.objects[1] = me
        client.journal.record(
            "entered_world",
            character="Evelyn",
            map=0,
            position={"x": -8902.59, "y": -162.61, "z": 81.94},
        )
        client.journal.record(
            "quest_info",
            quest_id=15,
            title="Investigate Echo Ridge",
            objective_text="Kill 10 Kobold Workers.",
            details="Go to the Echo Ridge Mine and remove the kobold workers.",
            objectives=[
                {
                    "creature_id": 257,
                    "kill_count": 10,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
        )
        client.journal.record("quest_accepted", quest_id=15)
        client.journal.record("quest_rewarded", quest_id=15)
        client.journal.record(
            "appeared",
            guid="0x1234",
            type="creature",
            entry=257,
            name="Kobold Worker",
            position={"x": -8817.2, "y": -226.93, "z": 83.18},
        )
        client.quests[21] = {
            "quest_id": 21,
            "quest_method": 2,
            "title": "Skirmish at Echo Ridge",
            "objective_text": "Kill 12 Kobold Laborers, then return to Marshal McBride.",
            "details": "Return to the Echo Ridge Mine and clear the mine of kobolds.",
            "objectives": [
                {
                    "creature_id": 80,
                    "kill_count": 12,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Evelyn")
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert isinstance(context["observations"]["summary"]["counts"], dict)
            summary = context["situation"]["active_quests"][0]
            anchors = summary["related_area_sightings"]
            assert anchors[0]["name"] == "Kobold Worker"
            assert anchors[0]["entry"] == 257
            assert anchors[0]["prior_quest_id"] == 15
            assert "echo ridge mine" in anchors[0]["shared_landmarks"]
            brief = runner._live_decision_brief(
                context["active_quests"],
                context["situation"],
                stale_review=context.get("stale_state_review"),
            )
            assert brief["suggested_search_waypoint"]["name"] == "Kobold Worker"
            assert brief["suggested_search_waypoint"]["x"] == -8817.2
            assert "g.move_to(-8817.2, -226.9, 83.2)" in brief["policy_instruction"]
            assert "g.nearest(entry=[80])" in brief["policy_instruction"]
            assert any(
                "Prior client sightings at the same landmark" in line
                and "Kobold Worker" in line
                for line in brief["required_next"]
            )
        finally:
            memory.close()

    asyncio.run(scenario())


def test_stale_completed_target_names_do_not_leak_into_an_unrelated_quest(tmp_path):
    async def scenario():
        client = HeadlessClient(
            ServerSettings(), "test", "test", journal_path=tmp_path / "journal.jsonl"
        )
        client.guid = 1
        client.map_id = 0
        client.character = SimpleNamespace(name="Aldric")
        client.position = Position(-9496.32, 72.83, 56.41)
        me = WorldObject(
            1,
            "player",
            name="Aldric",
            fields={F.PLAYER_EXPLORED_ZONES_1: 0, QUEST_LOG_START: 47},
        )
        client.objects.objects[1] = me
        client.journal.record(
            "quest_info",
            quest_id=15,
            title="Investigate Echo Ridge",
            objective_text="Kill 10 Kobold Workers.",
            details="Go to the Echo Ridge Mine and remove the kobold workers.",
            objectives=[
                {
                    "creature_id": 257,
                    "kill_count": 10,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
        )
        client.journal.record("quest_accepted", quest_id=15)
        client.journal.record("quest_rewarded", quest_id=15)
        client.journal.record(
            "appeared",
            guid="0x1234",
            type="creature",
            entry=257,
            name="Kobold Worker",
            position={"x": -8817.2, "y": -226.93, "z": 83.18},
        )
        client.quests[47] = {
            "quest_id": 47,
            "quest_method": 2,
            "title": "Gold Dust Exchange",
            "objective_text": (
                'Bring 10 Gold Dust to Remy "Two Times" in Goldshire.  Gold Dust is '
                "gathered from Kobolds in Elwynn Forest."
            ),
            "details": (
                "You can find kobolds in the Fargodeep Mine to the south, and around the "
                "Jasperlode Mine to the northeast."
            ),
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 773,
                    "required_item_count": 10,
                }
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Aldric")
        memory.save_strategy(
            intent='Engage the visible Kobold Worker for "Gold Dust Exchange".',
            plan=["Find a Kobold Worker"],
            expectation="A Kobold Worker appears",
            cursor=0.0,
        )
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            serialized = json.dumps(context)
            assert "Kobold Worker" not in serialized
            situation_quest = context["situation"]["active_quests"][0]
            assert not situation_quest.get("related_area_sightings")
            review = context["stale_state_review"]
            assert review["strategy_cleared"] is True
            assert "completed_quest_targets" not in review
            assert review["completed_quest_ids_omitted"] == [15]
            reset = client.journal.query(["plan_reset_stale_quest_targets"])[-1]
            assert "stale_targets" not in reset
            assert reset["stale_target_count"] >= 1
        finally:
            memory.close()

    asyncio.run(scenario())


def test_wrong_turn_in_npc_guidance_is_removed_after_a_rejected_reward(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 457
        me.fields[QUEST_LOG_START + 1] = 1 << 24
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[457] = {
            "quest_id": 457,
            "quest_method": 2,
            "title": "The Balance of Nature",
            "objective_text": (
                "Conservator Ilthalaine needs you to kill 7 Mangy Nightsabers and "
                "7 Thistle Boars."
            ),
            "objectives": [
                {"creature_id": 2032, "kill_count": 7},
                {"creature_id": 1985, "kill_count": 7},
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_strategy(
            intent="Turn in the quest to Dirania Silvershine",
            plan=["Move to Dirania Silvershine"],
            expectation="Choose the reward",
            cursor=0.0,
        )
        memory.save_work_plan(
            {
                "phase": "turn_in",
                "objective": "Turn in the quest to Dirania Silvershine",
                "steps": [{"text": "Move to Dirania Silvershine", "status": "active"}],
                "current_step": 0,
            }
        )
        memory.record_episode(
            summary={"event_count": 0, "counts": {}},
            report={
                "reason": "finished",
                "result": {"result": "failed", "reason": "timeout"},
                "progress": {"changed": False, "changes": []},
                "failed_actions": [
                    {
                        "action": "choose_reward",
                        "reason": "timeout",
                        "args": [{"name": "Dirania Silvershine", "guid": "0x1234"}, 457, 0],
                    }
                ],
            },
            policy="async def policy(g):\n    return {'result': 'failed'}\n",
            policy_fingerprint="wrong-npc",
            intent="Turn in to Dirania Silvershine",
        )
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert memory.work_plan is None
            assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
            assert context["active_quests"][0]["speak_with"] == ["Conservator Ilthalaine"]
            assert context["turn_in_guidance_reset"]["correct_turn_in_npcs"] == [
                "Conservator Ilthalaine"
            ]
            assert "Dirania Silvershine" not in json.dumps(context)
            assert context["recent_episodes"][-1]["intent"] == (
                "[wrong turn-in NPC guidance omitted]"
            )
        finally:
            memory.close()

    asyncio.run(scenario())


def test_active_quest_supersedes_a_generic_quest_giver_search_plan(tmp_path):
    async def scenario():
        client = offline_client()
        client.map_id = 0
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 458
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[458] = {
            "quest_id": 458,
            "quest_method": 2,
            "title": "The Woodland Protector",
            "objective_text": "Seek out the dryad known as Tarindrella.",
            "objectives": [],
        }
        client.journal.record(
            "entered_world", map=0, position={"x": 0, "y": 0, "z": 0}
        )
        client.journal.record(
            "appeared",
            guid="0x1234",
            type="creature",
            entry=9999,
            name="Tarindrella",
            position={"x": 25, "y": 0, "z": 0},
        )
        client.journal.record(
            "identified", guid="0x1234", type="creature", name="Tarindrella"
        )
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.save_strategy(
            intent="Find a yellow_exclamation quest giver",
            plan=["Explore and look for yellow_exclamation"],
            expectation="A new quest giver appears",
            cursor=0.0,
        )
        memory.save_work_plan(
            {
                "phase": "travel",
                "objective": "Find a yellow_exclamation quest giver",
                "steps": [{"text": "Search for yellow_exclamation", "status": "active"}],
                "current_step": 0,
            }
        )
        memory.record_episode(
            summary={"event_count": 0, "counts": {}},
            report={
                "reason": "finished",
                "result": {"result": "searched_waypoint"},
                "progress": {"changed": True, "changes": ["position"]},
                "failed_actions": [],
            },
            policy="async def policy(g):\n    return {'result': 'searched_waypoint'}\n",
            policy_fingerprint="old-giver-search",
            intent="Explore and find a yellow_exclamation quest giver",
        )
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert memory.work_plan is None
            assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
            assert context["active_quest_plan_reset"]["active_quest_ids"] == [458]
            assert context["active_quests"][0]["speak_with"] == ["Tarindrella"]
            assert context["recent_episodes"][-1]["intent"] == "[superseded by active quest]"
            brief = runner._live_decision_brief(
                context["active_quests"], context["situation"]
            )
            assert brief["suggested_target_waypoint"]["name"] == "Tarindrella"
            assert brief["suggested_target_waypoint"]["purpose"] == "interact"
            assert "g.move_to(25.0, 0.0, 0.0)" in brief["policy_instruction"]
            assert "g.talk_to" in brief["policy_instruction"]
            assert "Do not attack a friendly quest NPC" in brief["policy_instruction"]
        finally:
            memory.close()

    asyncio.run(scenario())


def test_missing_waypoint_plan_is_cleared_when_only_an_explore_heading_remains(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.save_strategy(
        intent="Move to the nearest prior sighting of Kobolds",
        plan=["Move to the previously observed location and search"],
        expectation="Kobolds appear",
        cursor=0.0,
    )
    memory.save_work_plan(
        {
            "phase": "quest",
            "objective": "Move to the nearest prior sighting of Kobolds and re-check",
            "steps": [{"text": "Move to the prior sighting", "status": "active"}],
            "current_step": 0,
        }
    )
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    context = {
        "recent_episodes": [
            {
                "turn": 1,
                "intent": "Move to the nearest prior sighting of Kobolds",
                "report": {},
            }
        ],
        "last_policy": {
            "turn": 1,
            "intent": "Move to the nearest prior sighting of Kobolds",
            "source": "async def policy(g):\n    return None\n",
        },
        "stuck_analysis": {"last_intent": "Move to the nearest prior sighting of Kobolds"},
        "last_reflection": {"turn": 1, "summary": "Move to the nearest prior sighting"},
    }
    try:
        changed = runner._reconcile_missing_waypoint_guidance(
            context, {"preferred_heading": "south"}
        )
        assert changed is True
        assert memory.work_plan is None
        assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
        assert context["waypoint_guidance_reset"]["preferred_heading"] == "south"
        assert "source" not in context["last_policy"]
        assert context["recent_episodes"][0]["intent"] == "[superseded by current observations]"
        assert context["last_reflection"]["stale_for_active_quest"] is True
    finally:
        memory.close()


def test_open_reward_dialog_overrides_route_guidance_in_the_brief(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    dialog = {
        "kind": "offer_reward",
        "guid": 123456,
        "quest_id": 458,
        "title": "The Woodland Protector",
    }
    try:
        brief = runner._live_decision_brief(
            [
                {
                    "quest_id": 458,
                    "title": "The Woodland Protector",
                    "complete": False,
                    "objective_text": "Seek out the dryad known as Tarindrella.",
                    "speak_with": ["Tarindrella"],
                    "direction_hints": ["southwest"],
                }
            ],
            {"active_quests": [], "health": {"current": 100, "max": 100}},
            dialog=dialog,
        )
        assert brief["open_dialog"]["quest_id"] == 458
        assert "g.choose_reward(123456, 458, 0)" in brief["policy_instruction"]
        assert "Do not call talk_to again" in brief["policy_instruction"]
        assert any("Do not call talk_to again" in line for line in brief["required_next"])
    finally:
        memory.close()


def test_item_quest_brief_keeps_the_turn_in_npc_separate_from_the_objective(tmp_path):
    client = offline_client()
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
    try:
        brief = runner._live_decision_brief(
            [
                {
                    "quest_id": 459,
                    "title": "The Woodland Protector",
                    "complete": False,
                    "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
                    "speak_with": ["Tarindrella"],
                    "speak_with_role": "turn_in",
                    "kill_targets": [],
                    "item_targets": [{"item_id": 3297, "count": 8}],
                    "objective_progress": [
                        {
                            "kind": "item",
                            "item_id": 3297,
                            "label": "Fel Moss",
                            "current": 0,
                            "required": 8,
                            "remaining": 8,
                            "complete": False,
                        }
                    ],
                }
            ],
            {"active_quests": [], "health": {"current": 100, "max": 100}},
        )
        lines = " ".join(brief["required_next"])
        assert "Fel Moss" in lines
        assert "no creature entry" in lines
        assert "Tarindrella is the turn-in NPC" in lines
        assert "suggested_target_waypoint" not in brief
    finally:
        memory.close()


def test_premature_turn_in_guidance_is_removed_and_not_treated_as_combat(tmp_path):
    async def scenario():
        client = offline_client()
        me = client.objects.get(1)
        me.fields[QUEST_LOG_START] = 459
        me.fields[QUEST_LOG_START + 1] = 0
        me.fields[QUEST_LOG_START + 2] = 0
        client.quests[459] = {
            "quest_id": 459,
            "quest_method": 2,
            "title": "The Woodland Protector",
            "objective_text": "Collect 8 Fel Moss and bring them to Tarindrella.",
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 3297,
                    "required_item_count": 8,
                }
            ],
        }
        memory = AgentMemory(tmp_path, agent_id="Kalore")
        memory.record_episode(
            summary={"event_count": 0, "counts": {}},
            report={
                "reason": "finished",
                "result": {"result": "target_observed", "position": {"x": 1, "y": 2, "z": 3}},
                "progress": {"changed": True, "changes": ["position"]},
                "failed_actions": [],
            },
            policy=(
                "async def policy(g):\n"
                "    return g.sightings(name='Tarindrella')\n"
            ),
            policy_fingerprint="premature-turn-in",
            intent="Move to Tarindrella",
        )
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert context["active_quests"][0]["speak_with_role"] == "turn_in"
            assert "source" not in context["last_policy"]
            brief = runner._live_decision_brief(
                context["active_quests"],
                context["situation"],
                last_report=context["last_policy_report"],
            )
            assert not any("Engage it now" in line for line in brief["required_next"])
        finally:
            memory.close()

    asyncio.run(scenario())


def test_runner_reconciles_stale_completed_quest_guidance(tmp_path):
    async def scenario():
        client = HeadlessClient(
            ServerSettings(), "test", "test", journal_path=tmp_path / "journal.jsonl"
        )
        client.guid = 1
        client.map_id = 1
        client.character = SimpleNamespace(name="Cedric")
        client.position = Position(10287.1, 837.64, 1333.47)
        me = WorldObject(
            1, "player", name="Cedric", fields={F.PLAYER_EXPLORED_ZONES_1: 0}
        )
        client.objects.objects[1] = me
        me.fields[QUEST_LOG_START] = 457
        client.quests[457] = {
            "quest_id": 457,
            "quest_method": 2,
            "title": "The Balance of Nature",
            "objective_text": (
                "Conservator Ilthalaine needs you to kill 7 Mangy Nightsabers and "
                "7 Thistle Boars."
            ),
            "objectives": [
                {
                    "creature_id": 2032,
                    "kill_count": 7,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
                {
                    "creature_id": 1985,
                    "kill_count": 7,
                    "required_item_id": 0,
                    "required_item_count": 0,
                },
            ],
        }
        completed = {
            "quest_id": 456,
            "title": "The Balance of Nature",
            "objective_text": (
                "Kill 7 Young Nightsabers and 4 Young Thistle Boars and return to "
                "Conservator Ilthalaine."
            ),
            "objectives": [
                {"creature_id": 2031, "kill_count": 7},
                {"creature_id": 1984, "kill_count": 4},
            ],
        }
        client.journal.record("quest_info", **completed)
        client.journal.record("quest_accepted", quest_id=456)
        client.journal.record("quest_rewarded", quest_id=456)
        client.journal.record("quest_accepted", quest_id=457)
        client.journal.record("appeared", type="creature", entry=2031, name="Young Nightsaber")
        client.journal.record(
            "appeared", type="creature", entry=1984, name="Young Thistle Boar"
        )
        client._creature_names = {
            2031: "Young Nightsaber",
            1984: "Young Thistle Boar",
        }

        memory = AgentMemory(tmp_path, agent_id="Cedric")
        memory.save_strategy(
            intent="Find and kill Young Nightsabers and Young Thistle Boars",
            plan=["Move to where Young Nightsabers and Young Thistle Boars are"],
            expectation="The old targets appear",
            cursor=client.journal.events[-1]["t"] + 0.001,
        )
        memory.save_work_plan(
            {
                "phase": "quest",
                "objective": (
                    "Complete The Balance of Nature quest by killing 7 Mangy Nightsabers "
                    "and 7 Thistle Boars"
                ),
                "done_when": "g.quest_log[457]['complete'] is True",
                "steps": [
                    {
                        "text": "Move to where Young Nightsabers and Young Thistle Boars are",
                        "done_when": "arrived",
                        "status": "active",
                    }
                ],
                "current_step": 0,
            }
        )
        memory.add_memories(
            [MemoryUpdate("semantic", "Killed Young Nightsabers and Young Thistle Boars")]
        )
        memory.add_memories(
            [
                MemoryUpdate(
                    "semantic", "Turned in The Balance of Nature to Conservator Ilthalaine"
                )
            ]
        )
        memory.save_skill(
            SkillDraft(
                "old_young_route",
                "Move to where Young Nightsabers and Young Thistle Boars are",
                (),
                "async def policy(g):\n    return {'result': 'observed'}\n",
            )
        )
        memory.save_skill(
            SkillDraft(
                "observe_state",
                "Observe current state",
                (),
                "async def policy(g):\n    return {'result': 'observed'}\n",
            )
        )
        for _ in range(3):
            memory.record_episode(
                summary={"event_count": 0, "counts": {}},
                report={
                    "reason": "finished",
                    "result": {"result": "target_not_observed"},
                    "progress": {"changed": False, "changes": [], "moved_yards": 0.0},
                    "execution": {"skill": None},
                    "failed_actions": [],
                },
                policy=(
                    "async def policy(g):\n"
                    "    # Young Nightsabers and Young Thistle Boars\n"
                    "    return {'result': 'target_not_observed'}\n"
                ),
                policy_fingerprint="old-stale-policy",
                intent="Kill Young Nightsabers and Young Thistle Boars",
            )
        memory.record_reflection(
            summary="Cedric is stuck killing Young Nightsabers and Young Thistle Boars",
            diagnosis="Young Nightsabers and Young Thistle Boars were not found",
            next_test="Move to where Young Nightsabers and Young Thistle Boars are",
            strategy={
                "intent": "Find and kill Young Nightsabers and Young Thistle Boars",
                "plan": ["Move to them"],
                "expectation": "The old targets appear",
            },
        )
        runner = AgentRunner(client, ScriptedBackend([]), memory, goal="Quest")
        try:
            context, _, _, _ = await runner._context()
            assert memory.work_plan is None
            assert memory.strategy == {"intent": "", "plan": [], "expectation": ""}
            resets = client.journal.query(["plan_reset_stale_quest_targets"])
            assert {event["source"] for event in resets} == {"work_plan", "strategy"}
            assert [item["text"] for item in context["memories"]] == [
                "Turned in The Balance of Nature to Conservator Ilthalaine"
            ]
            assert [skill["name"] for skill in context["skills"]] == ["observe_state"]
            progress = context["active_quests"][0]["objective_progress"]
            assert [(item["creature_id"], item["label"]) for item in progress] == [
                (2032, "Mangy Nightsabers"),
                (1985, "Thistle Boars"),
            ]
            review = context["stale_state_review"]
            assert review["work_plan_cleared"] is True
            assert review["strategy_cleared"] is True
            assert review["omitted_stale_memories"] == 1
            assert review["stale_skills"] == ["old_young_route"]
            assert review["completed_quest_ids_omitted"] == [456]
            assert "Young Nightsaber" not in json.dumps(context)
            assert review["active_quests"][0]["quest_id"] == 457
            assert context["last_reflection"]["stale_for_active_quest"] is True
            assert "Young" not in context["last_reflection"]["summary"]
            assert context["recent_episodes"][-1]["intent"] == (
                "[completed-quest target intent omitted]"
            )
            assert context["stuck_analysis"]["last_intent"] == (
                "[completed-quest target intent omitted]"
            )
            assert "source" not in context["last_policy"]
            assert context["last_policy"].get("source_omitted")

            long_term, _, _, stats, _, _ = await runner._long_term_context()
            brief = long_term["decision_brief"]
            assert brief["active_quests"][0]["quest_id"] == 457
            assert [target["creature_id"] for target in brief["remaining_objective_targets"]] == [
                2032,
                1985,
            ]
            assert any("g.explore" in line for line in brief["required_next"])
            assert any(
                "Older completed-quest guidance was removed" in line
                for line in brief["required_next"]
            )
            assert long_term["stale_state_review"]["stale_skills"] == ["old_young_route"]
            assert long_term["previous_attempt"]["stale_for_active_quest"] is True
            assert long_term["previous_attempt"]["next_test"] == (
                "[previous next_test referenced completed quest targets]"
            )
            assert long_term["episode_history"][-1]["intent"] == (
                "[completed-quest target intent omitted]"
            )
            assert long_term["episode_history"][-1]["policy_omitted"] is True
            assert stats["section_chars"]["decision_brief"] > 0
        finally:
            memory.close()

    asyncio.run(scenario())

import asyncio
import json
from types import SimpleNamespace

import pytest

from wowswarm.agent.backend import InferenceUnavailable, ModelReply
from wowswarm.agent.controller import (
    AgentLimits,
    AgentRunner,
    DecisionError,
    parse_decision,
    summarize_events,
    system_prompt,
)
from wowswarm.agent.memory import AgentMemory
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.objects import Position, WorldObject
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


def test_system_prompt_is_generated_from_the_actual_policy_surface():
    prompt = system_prompt()
    for method in METHODS:
        assert f"g.{method}(" in prompt or f"g.{method}" in prompt
    assert "- sync g.journal(kinds=None, since=None, until=None)" in prompt
    assert "- async g.talk_to(guid: 'int') -> 'dict'" in prompt
    assert "(self," not in prompt
    assert "visible_quest_givers" in prompt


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

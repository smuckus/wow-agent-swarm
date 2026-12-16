"""Tier 1: the M3 agent loop drives the real client and sandboxed policies."""

import asyncio
import contextlib
import json

import pytest

from wowswarm.agent import AgentLimits, AgentMemory, AgentRunner, InferenceSettings, ModelReply
from wowswarm.client.telemetry import report_loop
from wowswarm.dashboard.server import Dashboard
from wowswarm.evaluation import EvaluationConfig, evaluate_starting_quest

pytestmark = pytest.mark.server


class ScriptedBackend:
    """Replace only the LLM here; everything below the model is the real agent."""

    def __init__(self, decision):
        self.decision = decision
        self.calls = 0

    async def complete(self, messages):
        self.calls += 1
        return ModelReply(json.dumps(self.decision))


class EvaluationBackend:
    async def complete(self, messages):
        if "single word ready" in messages[-1]["content"]:
            return ModelReply("ready")
        return ModelReply(
            json.dumps(
                {
                    "action": "run_policy",
                    "intent": "Complete a short delivery quest in Northshire",
                    "policy": DELIVERY_QUEST,
                    "timeout": 120,
                }
            )
        )


DELIVERY_QUEST = """
async def policy(g):
    willem = g.nearest(name="Deputy Willem", radius=150)
    if willem is None:
        return {"result": "waiting", "target": "Deputy Willem"}
    p = willem["position"]
    moved = await g.move_to(p["x"], p["y"], p["z"])
    if moved["result"] != "arrived":
        return moved
    willem_guid = int(willem["guid"], 16)
    await g.talk_to(willem_guid)
    accepted = await g.accept_quest(willem_guid, 783)
    if accepted["result"] != "accepted":
        return accepted

    mcbride = g.nearest(name="Marshal McBride", radius=150)
    if mcbride is None:
        return {"result": "waiting", "target": "Marshal McBride"}
    p = mcbride["position"]
    moved = await g.move_to(p["x"], p["y"], p["z"])
    if moved["result"] != "arrived":
        return moved
    mcbride_guid = int(mcbride["guid"], 16)
    offer = await g.complete_quest(mcbride_guid, 783)
    if offer.get("kind") == "request_items":
        offer = await g.request_reward(mcbride_guid, 783)
    if offer.get("kind") != "offer_reward":
        return offer
    return await g.choose_reward(mcbride_guid, 783, 0)
"""


def test_agent_loop_runs_a_policy_and_completes_a_starting_quest(world, tmp_path, gm, eventually):
    async def scenario(new_client):
        client = await new_client()
        memory = AgentMemory(tmp_path, agent_id=client.character.name)
        backend = ScriptedBackend(
            {
                "action": "run_policy",
                "intent": "Complete a short delivery quest in Northshire",
                "plan": [
                    "Ask Deputy Willem for work",
                    "Bring his report to Marshal McBride",
                    "Choose the quest reward",
                ],
                "expectation": "Quest 783 disappears and the server records its reward",
                "policy": DELIVERY_QUEST,
                "timeout": 120,
                "memory_updates": [
                    {
                        "kind": "semantic",
                        "text": (
                            "Deputy Willem gives the Northshire delivery quest to Marshal McBride"
                        ),
                    }
                ],
            }
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Complete a quest in your starting zone",
            # Other parallel server tests may be speaking at the shared starting
            # point. Built-in wake-ups have dedicated unit coverage; this scenario
            # verifies the policy/controller path without that cross-test noise.
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )
        result = await runner.run(max_model_calls=1)
        assert result.reason == "max_model_calls" and result.policy_runs == 1
        assert result.last_report["reason"] == "finished", result.last_report
        assert result.last_report["result"]["result"] == "rewarded"
        progress = result.last_report["progress"]
        assert progress["changed"] is True
        assert {"position", "xp"} <= set(progress["changes"])
        reward = result.last_report["result"]["experience_reward"]
        assert reward > 0

        # The model's completion claim is not the result: the database proves it.
        rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.rewarded, c.xp FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest = 783",
            client.character.name,
            check=lambda rows: bool(rows) and rows[0]["rewarded"] == 1 and rows[0]["xp"] >= reward,
            before=lambda: gm.execute("saveall"),
        )
        assert rows[0]["rewarded"] == 1
        assert "Deputy Willem" in memory.recent_memories()[0]["text"]
        episode = memory.recent_episodes()[0]
        assert episode["report"]["reason"] == "finished"
        assert episode["report"]["progress"] == progress
        assert episode["policy_fingerprint"] and episode["intent"]
        assert not client.journal.query(["unparsed", "client_error"])
        memory.close()

    world(scenario, timeout=180)


def test_evaluation_records_server_verified_success_and_removes_its_account(
    settings, tmp_path, query
):
    before = {
        row["username"]
        for row in query("realmd", "SELECT username FROM account WHERE username LIKE %s", "EV%")
    }

    report = asyncio.run(
        evaluate_starting_quest(
            settings,
            InferenceSettings(),
            EvaluationConfig(trials=1, max_model_calls=2, data_dir=tmp_path),
            backend=EvaluationBackend(),
        )
    )

    assert report["summary"]["success_rate"] == 1.0
    trial = report["trials"][0]
    assert trial["success"] is True
    assert trial["quest_rewarded"] is True and trial["experience"] > 0
    assert trial["account_removed"] is True
    assert not trial["anticheat_findings"]
    after = {
        row["username"]
        for row in query("realmd", "SELECT username FROM account WHERE username LIKE %s", "EV%")
    }
    assert after == before


def test_runner_activity_reaches_the_dashboard_from_a_real_client(world, tmp_path):
    async def scenario(new_client):
        client = await new_client()
        memory = AgentMemory(tmp_path, agent_id=client.character.name)
        backend = ScriptedBackend(
            {
                "action": "run_policy",
                "intent": "Report the local surroundings",
                "plan": ["Speak to nearby players", "Return the map"],
                "expectation": "The dashboard receives the policy result",
                "policy": (
                    "async def policy(g):\n"
                    "    await g.say('checking the area')\n"
                    "    return {'result': 'observed', 'map': g.me['map']}\n"
                ),
            }
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Inspect the starting area",
            limits=AgentLimits(
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )
        app = Dashboard()
        server = await asyncio.start_server(app.handle, "127.0.0.1", 0, limit=8192)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        reporting = asyncio.create_task(report_loop(client, url))
        try:
            result = await runner.run(max_model_calls=1)
            assert result.reason == "max_model_calls"
            async with asyncio.timeout(3):
                while True:
                    detail = app.store.read(str(client.guid))
                    if detail and detail.get("agent", {}).get("phase") == "stopped":
                        break
                    await asyncio.sleep(0.05)
            activity = detail["agent"]
            assert activity["goal"] == "Inspect the starting area"
            assert activity["phase"] == "stopped"
            assert activity["strategy"]["intent"] == "Report the local surroundings"
            assert activity["last_report"]["result"] == '{"result":"observed","map":0}'
            assert activity["messages"][-1]["text"] == "checking the area"
        finally:
            reporting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reporting
            server.close()
            await server.wait_closed()
            memory.close()

    world(scenario, timeout=120)


def test_agent_reconnects_after_the_game_connection_drops(world, tmp_path):
    async def scenario(new_client):
        client = await new_client(class_="warrior")
        memory = AgentMemory(tmp_path, agent_id=client.character.name)
        backend = ScriptedBackend(
            {
                "action": "run_policy",
                "intent": "Continue after the server connection returns",
                "plan": ["Reconnect", "Verify the fresh client observation"],
                "policy": (
                    "async def policy(g):\n    return {'guid': g.me['guid'], 'map': g.me['map']}\n"
                ),
                "memory_updates": [
                    {
                        "kind": "procedural",
                        "text": "A lost connection can be resumed without losing the goal",
                    }
                ],
            }
        )
        runner = AgentRunner(
            client,
            backend,
            memory,
            goal="Resume this goal after a disconnect",
            limits=AgentLimits(
                reconnect_retry_initial=0.2,
                reconnect_retry_max=1.0,
                wake_on_say=False,
                wake_on_mail=False,
                wake_on_party_invite=False,
                wake_on_attack=False,
                wake_on_low_health=False,
            ),
        )

        # Drop the transport while the server remains available. This exercises
        # the same relogin path as an outage recovery without disrupting other tests.
        assert client.conn is not None
        await client.conn.close()
        client.closed.set()

        result = await runner.run(max_model_calls=1)
        assert result.reason == "max_model_calls", result
        assert result.policy_runs == 1
        assert result.last_report["reason"] == "finished", result.last_report
        assert result.last_report["result"] == {
            "guid": f"0x{client.guid:016X}",
            "map": 0,
        }
        assert len(client.journal.query(["connected"])) >= 2
        assert client.journal.query(["reconnected"])
        resumed = client.journal.query(["agent_paused", "agent_resumed"])
        assert [event["source"] for event in resumed] == ["game", "game"]
        assert memory.recent_memories()[-1]["kind"] == "procedural"
        assert memory.strategy["plan"] == [
            "Reconnect",
            "Verify the fresh client observation",
        ]
        assert not client.journal.query(["unparsed", "client_error"])
        memory.close()

    world(scenario, timeout=120)

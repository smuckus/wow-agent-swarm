"""Tier 1 M4: two agents coordinate through a client-visible channel and a saved skill."""

import asyncio
import json
import secrets

import pytest

from wowswarm.agent import AgentMemory, AgentRunner, ModelReply

pytestmark = pytest.mark.server


class ScriptedBackend:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def complete(self, messages):
        self.requests.append(json.loads(json.dumps(messages)))
        response = self.responses.pop(0)
        return response if isinstance(response, ModelReply) else ModelReply(json.dumps(response))


class WaitForTokenBackend:
    def __init__(self, token):
        self.token = token
        self.calls = 0
        self.requests = []

    async def complete(self, messages):
        self.calls += 1
        self.requests.append(json.loads(json.dumps(messages)))
        if self.calls == 1:
            return ModelReply(
                json.dumps(
                    {
                        "action": "run_policy",
                        "intent": "Wait for another player to speak",
                        "plan": ["Listen for a nearby /say wake-up"],
                        "expectation": "A nearby player's exact message arrives in the journal",
                        "policy": (
                            "async def policy(g):\n    g.log('waiting')\n    await g.sleep(30)\n"
                        ),
                    }
                )
            )
        context = json.dumps(messages[-1])
        assert self.token in context, "the next model call did not receive the heard /say"
        return ModelReply(
            json.dumps(
                {
                    "action": "finish",
                    "summary": f"Heard {self.token} through the client journal",
                }
            )
        )


def test_saved_skill_sends_say_and_wakes_another_agent(world, tmp_path, query, eventually):
    token = "m4-" + secrets.token_hex(8)
    spawn = query(
        "mangos",
        "SELECT g.position_x AS x, g.position_y AS y, g.position_z AS z "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE t.type = 19 AND g.map = 0 ORDER BY "
        "POW(g.position_x + 8949, 2) + POW(g.position_y + 132, 2) LIMIT 1",
    )[0]

    def at_quiet_spawn(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET position_x = %s, position_y = %s, position_z = %s "
            "WHERE name = %s",
            spawn["x"] + 1.5,
            spawn["y"],
            spawn["z"],
            name,
        )

    async def scenario(new_client):
        speaker = await new_client(before_login=at_quiet_spawn)
        listener = await new_client(before_login=at_quiet_spawn)
        for viewer, other in ((speaker, listener), (listener, speaker)):
            assert await viewer.wait_until(
                lambda viewer=viewer, other=other: other.guid in viewer.objects.objects, 20
            )

        speaker_id = speaker.character.name
        listener_id = listener.character.name
        speaker_memory = AgentMemory(tmp_path, agent_id=speaker_id)
        source = (
            "async def policy(g, message):\n"
            "    if message is not None:\n"
            "        await g.say(message)\n"
            "    return {'message': message}\n"
        )
        saving = AgentRunner(
            speaker,
            ScriptedBackend(
                [
                    {
                        "action": "run_policy",
                        "intent": "Create a reusable nearby speech skill",
                        "policy": source,
                        "params": {"message": None},
                        "save_skill": {
                            "name": "say_message",
                            "description": "Say one message when a value is supplied",
                            "parameters": ["message"],
                        },
                    }
                ]
            ),
            speaker_memory,
            goal="Coordinate with another player",
        )
        saved = await saving.run(max_model_calls=1)
        assert saved.last_report["reason"] == "finished"
        assert speaker_memory.get_skill("say_message")["successes"] == 1
        speaker_memory.close()

        listener_memory = AgentMemory(tmp_path, agent_id=listener_id)
        listener_backend = WaitForTokenBackend(token)
        listening = AgentRunner(
            listener,
            listener_backend,
            listener_memory,
            goal="Coordinate with another player",
        )
        listen_task = asyncio.create_task(listening.run(max_model_calls=2))
        assert await listener.wait_until(lambda: listener.journal.query(["policy_log"]))

        speaker_memory = AgentMemory(tmp_path, agent_id=speaker_id)
        using = AgentRunner(
            speaker,
            ScriptedBackend(
                [
                    {
                        "action": "run_skill",
                        "name": "say_message",
                        "params": {"message": token},
                        "intent": "Use the saved skill to wake the other player",
                        "plan": ["Say the shared token"],
                    }
                ]
            ),
            speaker_memory,
            goal="Coordinate with another player",
        )
        spoken = await using.run(max_model_calls=1)
        assert spoken.last_report["result"] == {"message": token}
        assert speaker.journal.query(["skill_used"])[-1]["success"] is True
        assert speaker_memory.get_skill("say_message")["successes"] == 2

        heard = await asyncio.wait_for(listen_task, 30)
        assert heard.reason == "model_finished"
        assert heard.policy_runs == 1  # the waiting policy was interrupted by /say
        assert listener.journal.query(["chat"])[-1]["message"] == token
        assert listener_backend.calls == 2
        assert listener_memory.last_model_error is None

        for client in (speaker, listener):
            assert not client.journal.query(["unparsed", "client_error"])
        speaker_memory.close()
        listener_memory.close()

    world(scenario, timeout=90)

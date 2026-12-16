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


class ReadMailBackend:
    def __init__(self, subject, token):
        self.subject = subject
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
                        "intent": "Wait for mail from the other agent",
                        "plan": ["Sleep until the server reports new mail"],
                        "expectation": "mail_arrived interrupts the waiting policy",
                        "policy": (
                            "async def policy(g):\n"
                            "    g.log('waiting for mail')\n"
                            "    await g.sleep(30)\n"
                        ),
                    }
                )
            )
        if self.calls == 2:
            context = json.loads(messages[-1]["content"])
            assert context["observations"]["summary"]["counts"].get("mail_arrived")
            return ModelReply(
                json.dumps(
                    {
                        "action": "run_policy",
                        "intent": "Open the visible mailbox and read the expected letter",
                        "plan": ["Open mailbox", "Read matching subject", "Return its body"],
                        "policy": (
                            "async def policy(g, subject):\n"
                            "    box = g.nearest(\n"
                            "        type='gameobject', gameobject_type=19, radius=10\n"
                            "    )\n"
                            "    if box is None:\n"
                            "        return {'result': 'failed', 'reason': 'no_mailbox'}\n"
                            "    inbox = await g.mailbox(box)\n"
                            "    if inbox.get('result') != 'opened':\n"
                            "        return inbox\n"
                            "    for letter in inbox.get('mails', []):\n"
                            "        if letter.get('subject') == subject:\n"
                            "            return await g.read_mail(letter['id'])\n"
                            "    return {'result': 'failed', 'reason': 'mail_not_found'}\n"
                        ),
                        "params": {"subject": self.subject},
                    }
                )
            )
        context = json.loads(messages[-1]["content"])
        report = context["last_policy_report"]
        assert report["result"]["body"] == self.token
        return ModelReply(
            json.dumps(
                {
                    "action": "finish",
                    "summary": f"Read the token {self.token} from the in-game letter",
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


def test_agent_mail_wakes_and_informs_an_agent_with_a_different_goal(
    world, tmp_path, query, gm, eventually
):
    token = "mail-" + secrets.token_hex(8)
    subject = "M4 coordination " + secrets.token_hex(4)
    spawn = query(
        "mangos",
        "SELECT g.position_x AS x, g.position_y AS y, g.position_z AS z "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE t.type = 19 AND g.map = 0 ORDER BY "
        "POW(g.position_x + 8949, 2) + POW(g.position_y + 132, 2) LIMIT 1",
    )[0]

    def prepare(money):
        def at_mailbox(name):
            eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
            query(
                "characters",
                "UPDATE characters SET money = %s, position_x = %s, "
                "position_y = %s, position_z = %s WHERE name = %s",
                money,
                spawn["x"] + 1.5,
                spawn["y"],
                spawn["z"],
                name,
            )

        return at_mailbox

    async def scenario(new_client):
        sender = await new_client(before_login=prepare(30))
        recipient = await new_client(before_login=prepare(0))
        sender_memory = AgentMemory(tmp_path, agent_id=sender.character.name)
        recipient_memory = AgentMemory(tmp_path, agent_id=recipient.character.name)
        recipient_backend = ReadMailBackend(subject, token)
        recipient_runner = AgentRunner(
            recipient,
            recipient_backend,
            recipient_memory,
            goal=f"Read {sender.character.name}'s letter about the meeting token",
        )
        recipient_task = asyncio.create_task(recipient_runner.run(max_model_calls=3))
        assert await recipient.wait_until(lambda: recipient.journal.query(["policy_log"]))

        sender_policy = (
            "async def policy(g, recipient_name, subject, body):\n"
            "    box = g.nearest(type='gameobject', gameobject_type=19, radius=10)\n"
            "    if box is None:\n"
            "        return {'result': 'failed', 'reason': 'no_mailbox'}\n"
            "    return await g.send_mail(box, recipient_name, subject, body)\n"
        )
        sender_runner = AgentRunner(
            sender,
            ScriptedBackend(
                [
                    {
                        "action": "run_policy",
                        "intent": "Send the meeting token to the other agent by mail",
                        "plan": ["Use the visible mailbox", "Address the other agent by name"],
                        "policy": sender_policy,
                        "params": {
                            "recipient_name": recipient.character.name,
                            "subject": subject,
                            "body": token,
                        },
                    }
                ]
            ),
            sender_memory,
            goal=f"Tell {recipient.character.name} the meeting token by in-game mail",
        )
        sent = await sender_runner.run(max_model_calls=1)
        assert sent.last_report["result"] == {"result": "sent"}

        received = await asyncio.wait_for(recipient_task, 60)
        assert received.reason == "model_finished" and received.policy_runs == 2
        assert received.last_report["result"]["body"] == token
        turns = recipient.journal.query(["agent_turn"])
        assert [event["policy_reason"] for event in turns] == ["interrupted", "finished"]
        assert recipient.journal.query(["mail_arrived"])
        assert recipient.journal.query(["mail_read"])[-1]["body"] == token
        assert recipient_backend.calls == 3

        rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT m.subject, m.money, m.cod, m.has_items, t.text, "
            "sender.name AS sender_name, receiver.name AS receiver_name "
            "FROM mail m JOIN item_text t ON t.id=m.item_text_id "
            "JOIN characters sender ON sender.guid=m.sender_guid "
            "JOIN characters receiver ON receiver.guid=m.receiver_guid "
            "WHERE m.sender_guid=%s AND m.receiver_guid=%s AND m.subject=%s",
            sender.guid,
            recipient.guid,
            subject,
            check=lambda rows: bool(rows),
            before=lambda: gm.execute("saveall"),
        )
        assert rows[0] == {
            "subject": subject,
            "money": 0,
            "cod": 0,
            "has_items": 0,
            "text": token,
            "sender_name": sender.character.name,
            "receiver_name": recipient.character.name,
        }
        # R28: the only artificial money was the exact postage consumed by this send.
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT money FROM characters WHERE guid=%s",
            sender.guid,
            check=lambda rows: rows == [{"money": 0}],
            before=lambda: gm.execute("saveall"),
        )
        assert query(
            "characters", "SELECT money FROM characters WHERE guid=%s", recipient.guid
        ) == [{"money": 0}]
        for client in (sender, recipient):
            assert not client.journal.query(["unparsed", "client_error"])
        sender_memory.close()
        recipient_memory.close()

    world(scenario, timeout=90)

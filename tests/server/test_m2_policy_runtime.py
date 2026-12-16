"""Tier 1: hand-written policies run in the sandboxed policy runtime (M2, R26, R27).

The policies are plain source text, as an agent would write them; they reach the
client only through the runtime's process boundary."""

import asyncio
import math
import secrets

import pytest

from wowswarm.policy import GameAPI, run_policy, start_policy

pytestmark = pytest.mark.server

MOVE_AND_SAY = """
async def policy(g, message):
    p = g.me["position"]
    moved = await g.move_to(p["x"] + 4, p["y"], p["z"])
    g.log(moved["result"])
    await g.say(message)
    return g.me["position"]
"""

ACCEPT_QUEST = """
async def policy(g, npc_name, quest):
    npc = g.nearest(name=npc_name, radius=100)
    if npc is None:
        raise RuntimeError(npc_name + " is not in sight")
    p = npc["position"]
    moved = await g.move_to(p["x"], p["y"], p["z"])
    if moved["result"] != "arrived":
        return moved
    guid = int(npc["guid"], 16)
    await g.talk_to(guid)
    return await g.accept_quest(guid, quest)
"""

WALK_TO_WILLEM = """
async def policy(g):
    npc = g.nearest(name="Deputy Willem", radius=100)
    p = npc["position"]
    g.log("walking")
    return await g.move_to(p["x"], p["y"], p["z"])
"""


def test_policy_moves_and_says_and_another_client_sees_it(world):
    token = secrets.token_hex(8)

    async def scenario(new_client):
        client = await new_client()
        observer = await new_client()
        report = await run_policy(GameAPI(client), MOVE_AND_SAY, params={"message": token})
        assert report.reason == "finished", report
        assert report.logs == ["arrived"] and not report.failed_actions
        assert report.result["x"] == pytest.approx(client.position.x, abs=0.1)
        assert await observer.wait_until(
            lambda: any(e["message"] == token for e in observer.journal.query(["chat"]))
        )

    world(scenario)


def test_policy_accepts_a_quest_and_server_saves_it(world, gm, eventually):
    async def scenario(new_client):
        client = await new_client()
        g = GameAPI(client)
        assert await client.wait_until(lambda: g.nearest(name="Deputy Willem", radius=100))
        report = await run_policy(
            g, ACCEPT_QUEST, params={"npc_name": "Deputy Willem", "quest": 783}, timeout=90
        )
        assert report.reason == "finished", report
        assert report.result["result"] == "accepted"
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.quest FROM character_queststatus qs JOIN characters c ON c.guid=qs.guid "
            "WHERE c.name=%s AND qs.quest=783",
            client.character.name,
            before=lambda: gm.execute("saveall"),
        )

    world(scenario)


def test_failed_actions_carry_the_servers_reason(world):
    async def scenario(new_client):
        client = await new_client(class_="mage")
        # Fireball cannot be cast on a friendly target; the server says why.
        source = "async def policy(g):\n    return await g.cast(133, int(g.me['guid'], 16))\n"
        report = await run_policy(GameAPI(client), source)
        assert report.reason == "finished", report
        assert report.failed_actions == [
            {"action": "cast", "args": [133, client.guid], **report.result}
        ]
        assert report.result["reason"] == "bad_targets"

    world(scenario)


def test_interrupting_a_policy_stops_the_character_where_it_is(world):
    async def scenario(new_client):
        client = await new_client()
        observer = await new_client()
        g = GameAPI(client)
        assert await client.wait_until(lambda: g.nearest(name="Deputy Willem", radius=100))
        start = client.position.rounded()
        policy = await start_policy(g, WALK_TO_WILLEM)
        assert await client.wait_until(lambda: client.journal.query(["move_started"]))
        await asyncio.sleep(1.5)
        policy.interrupt("test")
        report = await policy.wait()
        assert report.reason == "interrupted" and report.logs == ["walking"]
        assert client.journal.query(["move_cancelled"])
        stopped = client.position.rounded()
        assert math.dist((start["x"], start["y"]), (stopped["x"], stopped["y"])) > 3
        await asyncio.sleep(2)  # a running unit would keep moving for other clients

        def seen_where_it_stopped():
            unit = next(
                (o for o in observer.nearby(100) if o.get("name") == client.character.name),
                None,
            )
            p = unit and unit["position"]
            return p and math.dist((p["x"], p["y"]), (stopped["x"], stopped["y"])) < 1.0

        assert await observer.wait_until(seen_where_it_stopped)

    world(scenario)

import secrets

import pytest

from wowswarm.policy import GameAPI

pytestmark = pytest.mark.server


def test_policy_movement_and_say_are_seen_by_another_client(world):
    token = secrets.token_hex(8)

    async def scenario(new_client):
        client = await new_client()
        observer = await new_client()
        g = GameAPI(client)
        p = g.me["position"]
        result = await g.move_to(p["x"] + 4, p["y"], p["z"])
        assert result["result"] == "arrived"
        await g.say(token)
        assert await observer.wait_until(
            lambda: any(e["message"] == token for e in observer.journal.query(["chat"]))
        )
        assert await observer.wait_until(
            lambda: any(
                o.get("name") == client.character.name
                and abs(o["position"]["x"] - g.me["position"]["x"]) < 0.5
                for o in observer.nearby(30)
            )
        )

    world(scenario)


def test_policy_accepts_a_quest_and_server_saves_it(world, gm, eventually):
    import asyncio

    async def scenario(new_client):
        client = await new_client()
        g = GameAPI(client)
        assert await client.wait_until(lambda: g.nearest(name="Deputy Willem", radius=100))
        npc = g.nearest(name="Deputy Willem", radius=100)
        p = npc["position"]
        assert (await g.move_to(p["x"], p["y"], p["z"]))["result"] == "arrived"
        guid = int(npc["guid"], 16)
        assert (await g.talk_to(guid))["result"] == "opened"
        assert 783 in g.quests
        assert (await g.accept_quest(guid, 783))["result"] == "accepted"
        assert 783 in g.quest_log
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.quest FROM character_queststatus qs JOIN characters c ON c.guid=qs.guid "
            "WHERE c.name=%s AND qs.quest=783",
            client.character.name,
            before=lambda: gm.execute("saveall"),
        )
        assert not g.journal(["client_error", "unparsed"])

    world(scenario)

"""Quest interactions checked against the character database, without GM quest credit."""

import asyncio

import pytest

from wowswarm.client.quests import questgiver_marker
from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


async def approach(client, entry):
    assert await client.wait_until(
        lambda: any(
            o.entry == entry and o.kind == "creature" for o in client.objects.objects.values()
        )
    )
    npc = next(
        o for o in client.objects.objects.values() if o.entry == entry and o.kind == "creature"
    )
    pos = npc.current_position()
    assert (await client.move_to(pos.x, pos.y, pos.z))["result"] == "arrived"
    return npc.guid


async def approach_visible_npc(player: PlayerAPI, name: str) -> int:
    async with asyncio.timeout(10):
        while True:
            nearby = player.snapshot(radius=100)["nearby"]
            npc = next(
                (
                    unit
                    for unit in nearby
                    if unit["type"] == "creature" and unit.get("name") == name
                ),
                None,
            )
            if npc is not None:
                break
            await asyncio.sleep(0.1)
    pos = npc["position"]
    move = await player.move_to(pos["x"], pos["y"], pos["z"])
    assert move["result"] == "arrived", move
    return int(npc["guid"], 16)


async def northshire_delivery(player: PlayerAPI) -> dict:
    """Play A Threat Within using the player API and Northshire scenario knowledge."""
    willem = await approach_visible_npc(player, "Deputy Willem")
    opened = await player.talk_to(willem)
    assert opened["result"] == "opened", opened
    quest = next(
        q["quest_id"]
        for q in player.snapshot()["quests"].values()
        if q["title"] == "A Threat Within"
    )
    details = await player.quest_details(willem, quest)
    assert details["title"] == "A Threat Within", details
    assert details["text"] and details["objectives"], details
    assert (await player.quest_info(quest))["result"] == "read"
    assert (await player.accept_quest(willem, quest))["result"] == "accepted"
    assert quest in player.snapshot()["quest_log"]

    mcbride = await approach_visible_npc(player, "Marshal McBride")
    turn_in = await player.complete_quest(mcbride, quest)
    assert turn_in["result"] == "opened", turn_in
    if turn_in["kind"] == "request_items":
        turn_in = await player.request_reward(mcbride, quest)
    assert turn_in["kind"] == "offer_reward", turn_in
    reward = await player.choose_reward(mcbride, quest)
    assert reward["result"] == "rewarded" and reward["experience_reward"] > 0, reward
    return reward


def test_northshire_delivery_baseline(world, eventually, saveall):
    async def scenario(new_client):
        client = await new_client()
        player = PlayerAPI(client)
        reward = await northshire_delivery(player)
        assert reward["quest_id"] == 783
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.rewarded, c.xp FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest = 783",
            client.character.name,
            check=lambda rows: (
                bool(rows)
                and rows[0]["rewarded"] == 1
                and rows[0]["xp"] == reward["experience_reward"]
            ),
            before=saveall,
        )
        assert 783 not in player.snapshot()["quest_log"]
        events = player.events(("quest_accepted", "quest_rewarded"))
        assert [(event["kind"], event["quest_id"]) for event in events] == [
            ("quest_accepted", 783),
            ("quest_rewarded", 783),
        ]
        assert await player.complete_quest(events[0]["guid"], 783) == {
            "result": "failed",
            "reason": "not_in_log",
        }
        failure = player.events(("action_failed",))[-1]
        assert failure["action"] == "complete_quest" and failure["reason"] == "not_in_log"
        assert not player.events(("unparsed", "client_error"))

    world(scenario)


def test_quest_abandonment_is_saved_by_the_server(world, gm, eventually):
    async def scenario(new_client):
        client = await new_client()
        willem = await approach(client, 823)
        assert (await client.talk_to(willem))["result"] == "opened"
        assert (await client.quest_details(willem, 783))["result"] == "opened"
        assert (await client.accept_quest(willem, 783))["result"] == "accepted"
        assert (await client.accept_quest(willem, 783))["reason"] == "already_in_log"
        assert (await client.abandon_quest(783))["result"] == "abandoned"
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.status FROM character_queststatus qs JOIN characters c ON c.guid = qs.guid "
            "WHERE c.name = %s AND qs.quest = 783",
            client.character.name,
            check=lambda rows: not rows or rows[0]["status"] == 0,
            before=lambda: gm.execute("saveall"),
        )
        assert 783 not in client.quest_log
        assert not client.journal.query(["unparsed", "client_error"])

    world(scenario)


def test_kill_objective_updates_the_log_journal_and_server(world, query, gm, eventually):
    import time

    from wowswarm.client.objects import F

    async def scenario(new_client):
        client = await new_client()
        willem = await approach(client, 823)
        await client.talk_to(willem)
        assert (await client.accept_quest(willem, 783))["result"] == "accepted"
        mcbride = await approach(client, 197)
        await client.complete_quest(mcbride, 783)
        assert (await client.choose_reward(mcbride, 783))["result"] == "rewarded"
        # McBride supplies the next quest when the delivery is rewarded.
        assert await client.wait_until(lambda: 7 in client.quests)
        details = await client.quest_details(mcbride, 7)
        assert details["title"] == "Kobold Camp Cleanup"
        info = await client.quest_info(7)
        assert info["objectives"][0]["creature_id"] == 6
        assert (await client.accept_quest(mcbride, 7))["result"] == "accepted"
        incomplete = await client.complete_quest(mcbride, 7)
        assert incomplete["kind"] == "request_items", incomplete
        assert incomplete["completable"] == "not_completable", incomplete
        spawn = query(
            "mangos",
            "SELECT position_x AS x, position_y AS y, position_z AS z "
            "FROM creature WHERE id = 6 AND map = 0 ORDER BY "
            "POW(position_x - %s, 2) + POW(position_y - %s, 2) LIMIT 1",
            -8720.0,  # separate from the combat scenario while tests run in parallel
            -165.0,
        )[0]
        assert (await client.move_to(**spawn))["result"] == "arrived"
        target = min(
            (
                o
                for o in client.objects.objects.values()
                if o.entry == 6 and o.fields.get(F.UNIT_HEALTH, 0) > 0
            ),
            key=lambda o: client.position.distance_to(o.current_position()),
        )
        pos = target.current_position()
        await client.move_to(pos.x, pos.y, pos.z)
        await client.face(target.guid)
        assert (await client.attack(target.guid))["result"] == "started"
        deadline = time.monotonic() + 60
        while target.fields.get(F.UNIT_HEALTH) != 0 and time.monotonic() < deadline:
            pos = target.current_position()
            if client.position.distance_to(pos) > 4:
                await client.move_to(pos.x, pos.y, pos.z)
            await client.face(target.guid)
            await asyncio.sleep(0.25)
        assert await client.wait_until(lambda: client.quest_log[7]["counts"][0] == 1)
        assert not client.quest_log[7]["complete"]
        credit = client.journal.query(["quest_kill"])
        assert credit and credit[-1]["quest_id"] == 7 and credit[-1]["kill_count"] == 1
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.mob_count1 FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest = 7",
            client.character.name,
            check=lambda rows: bool(rows) and rows[0]["mob_count1"] == 1,
            before=lambda: gm.execute("saveall"),
        )
        assert not client.journal.query(["unparsed", "client_error"])

    world(scenario, timeout=180)


def test_gossip_contains_the_npcs_text_and_visible_options(world):
    async def scenario(new_client):
        client = await new_client(class_="paladin")
        trainer = await approach(client, 925)  # Brother Sammuel inside the abbey
        status = await client.quest_status(trainer)
        assert status["result"] == "read", status
        assert status["marker"] == questgiver_marker(status["status"])
        dialog = await client.talk_to(trainer)
        assert dialog["result"] == "opened" and dialog["kind"] == "gossip", dialog
        assert dialog["options"] and dialog["texts"]
        assert any(text for option in dialog["texts"] for text in option["texts"])
        assert client.journal.query(["npc_text"])
        assert not client.journal.query(["unparsed", "client_error"])

    world(scenario)

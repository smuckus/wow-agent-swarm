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


async def fight_kobold(player: PlayerAPI, target: dict) -> None:
    guid = int(target["guid"], 16)
    pos = target["position"]
    move = await player.move_to(pos["x"], pos["y"], pos["z"])
    assert move["result"] == "arrived", move
    await player.face(guid)
    attack = await player.attack(guid)
    assert attack["result"] == "started", attack

    async with asyncio.timeout(45):
        while True:
            snapshot = player.snapshot()
            assert snapshot["character"]["alive"], snapshot["character"]
            current = next(
                (unit for unit in snapshot["nearby"] if unit["guid"] == target["guid"]), None
            )
            assert current is not None, target
            if not current["alive"]:
                return
            if current["distance"] > 4:
                pos = current["position"]
                move = await player.move_to(pos["x"], pos["y"], pos["z"])
                assert move["result"] == "arrived", move
            await player.face(guid)
            await asyncio.sleep(0.25)


async def kobold_cleanup(player: PlayerAPI) -> dict:
    await northshire_delivery(player)
    mcbride = await approach_visible_npc(player, "Marshal McBride")
    abbey = player.snapshot()["character"]["position"]
    opened = await player.talk_to(mcbride)
    assert opened["result"] == "opened", opened
    quest = next(
        q["quest_id"]
        for q in player.snapshot()["quests"].values()
        if q["title"] == "Kobold Camp Cleanup"
    )
    info = await player.quest_info(quest)
    assert info["result"] == "read", info
    objective = info["objectives"][0]
    assert (await player.accept_quest(mcbride, quest))["result"] == "accepted"
    incomplete = await player.complete_quest(mcbride, quest)
    assert incomplete["kind"] == "request_items", incomplete
    assert incomplete["completable"] == "not_completable", incomplete

    # Search north from the abbey and choose only vermin this character sees.
    scouting_steps = 0
    for expected in range(1, objective["kill_count"] + 1):
        async with asyncio.timeout(30):
            while True:
                character = player.snapshot()["character"]
                assert character["alive"], character
                if character["health"] >= character["max_health"] * 0.8:
                    break
                await asyncio.sleep(0.5)
        while True:
            snapshot = player.snapshot(radius=65)
            target = next(
                (
                    unit
                    for unit in snapshot["nearby"]
                    if unit["type"] == "creature"
                    and unit["entry"] == objective["creature_id"]
                    and unit.get("alive")
                ),
                None,
            )
            if target is not None:
                break
            assert scouting_steps < 8, snapshot["character"]
            pos = snapshot["character"]["position"]
            move = await player.move_to(pos["x"] + 25, pos["y"], pos["z"])
            assert move["result"] in ("arrived", "partial"), move
            scouting_steps += 1
        await fight_kobold(player, target)
        async with asyncio.timeout(5):
            while player.snapshot()["quest_log"][quest]["counts"][0] < expected:
                await asyncio.sleep(0.1)

    move = await player.move_to(abbey["x"], abbey["y"], abbey["z"])
    assert move["result"] == "arrived", move
    mcbride = await approach_visible_npc(player, "Marshal McBride")
    turn_in = await player.complete_quest(mcbride, quest)
    if turn_in.get("kind") == "request_items":
        turn_in = await player.request_reward(mcbride, quest)
    assert turn_in.get("kind") == "offer_reward", turn_in
    reward = await player.choose_reward(mcbride, quest)
    assert reward["result"] == "rewarded" and reward["experience_reward"] > 0, reward
    return reward


def test_northshire_quest_chain_baseline(world, eventually, saveall):
    async def scenario(new_client):
        client = await new_client()
        player = PlayerAPI(client)
        reward = await kobold_cleanup(player)
        assert reward["quest_id"] == 7
        assert [
            e["kill_count"] for e in player.events(("quest_kill",)) if e["quest_id"] == 7
        ] == list(range(1, 11))
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.quest, qs.rewarded, qs.mob_count1 FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest IN (783, 7)",
            client.character.name,
            check=lambda rows: (
                {row["quest"] for row in rows} == {783, 7}
                and all(row["rewarded"] == 1 for row in rows)
                and any(row["quest"] == 7 and row["mob_count1"] == 10 for row in rows)
            ),
            before=saveall,
        )
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=480)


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

"""Quest interactions checked against the character database, without GM quest credit."""

import asyncio

import pytest

from wowswarm.client.quests import questgiver_marker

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


def test_delivery_quest_is_discovered_accepted_and_rewarded(world, gm, eventually):
    async def scenario(new_client):
        client = await new_client()
        willem = await approach(client, 823)  # Deputy Willem, a few steps from the start
        opened = await client.talk_to(willem)
        assert opened["result"] == "opened", opened
        assert 783 in client.quests, client.dialog
        details = await client.quest_details(willem, 783)
        assert details["title"] == "A Threat Within"
        assert details["text"] and details["objectives"]
        info = await client.quest_info(783)
        assert info["result"] == "read", info
        assert (await client.accept_quest(willem, 783))["result"] == "accepted"
        assert 783 in client.quest_log
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.quest FROM character_queststatus qs JOIN characters c ON c.guid = qs.guid "
            "WHERE c.name = %s AND qs.quest = 783",
            client.character.name,
            before=lambda: gm.execute("saveall"),
        )
        mcbride = await approach(client, 197)
        turn_in = await client.complete_quest(mcbride, 783)
        assert turn_in["result"] == "opened", turn_in
        if turn_in["kind"] == "request_items":
            turn_in = await client.request_reward(mcbride, 783)
        assert turn_in["kind"] == "offer_reward", turn_in
        reward = await client.choose_reward(mcbride, 783)
        assert reward["result"] == "rewarded" and reward["experience_reward"] > 0, reward
        assert await client.wait_until(lambda: 783 not in client.quest_log)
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
            before=lambda: gm.execute("saveall"),
        )
        assert client.journal.query(["quest_accepted", "quest_rewarded"])
        assert not client.journal.query(["unparsed", "client_error"])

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

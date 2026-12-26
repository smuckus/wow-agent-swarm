"""Quest interactions checked against the character database, without GM quest credit."""

import asyncio
import math

import pytest

from wowswarm.client.quests import questgiver_marker
from wowswarm.evaluation.quest_skills import EXPLORATION_GROUND_SEARCH, HEADINGS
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


async def scout_turn_in(player, name):
    async with asyncio.timeout(30):
        while True:
            snapshot = player.snapshot(radius=100)
            if any(unit.get("name") == name for unit in snapshot["nearby"]):
                return
            dot = next((d for d in snapshot["minimap_turn_ins"] if d.get("name") == name), None)
            if not dot or not dot["bearing"]:
                await asyncio.sleep(0.1)
                continue
            pos = snapshot["character"]["position"]
            heading = math.radians(HEADINGS[dot["bearing"]])
            distance = min(20, max(10, dot["approx_yards"]))
            point = await player.project_walkable(
                pos["x"] + distance * math.cos(heading),
                pos["y"] + distance * math.sin(heading),
                pos["z"],
                search=EXPLORATION_GROUND_SEARCH,
            )
            assert point is not None, dot
            result = await player.move_to(*point)
            assert result["result"] == "arrived", result
            await asyncio.sleep(0.3)


async def northshire_delivery(player: PlayerAPI) -> dict:
    """Play A Threat Within using the player API and Northshire scenario knowledge."""
    willem = await approach_visible_npc(player, "Deputy Willem")
    opened = await player.talk_to("Deputy Wilem")
    assert opened["result"] == "opened", opened
    quest = next(
        q["quest_id"]
        for q in player.snapshot()["quests"].values()
        if q["title"] == "A Threat Within"
    )
    details = await player.quest_details(str(willem), "A Threat Withn")
    assert details["title"] == "A Threat Within", details
    assert details["text"] and details["objectives"], details
    assert (await player.quest_info(quest))["result"] == "read"
    assert (await player.accept_quest(willem, str(quest)))["result"] == "accepted"
    assert quest in player.snapshot()["quest_log"]

    # Scout by the minimap tooltip until the recipient can be seen inside the abbey.
    await scout_turn_in(player, "Marshal McBride")
    mcbride = await approach_visible_npc(player, "Marshal McBride")
    turn_in = await player.complete_quest(mcbride, quest)
    assert turn_in["result"] == "opened", turn_in
    assert turn_in["kind"] == "offer_reward", turn_in
    reward = await player.choose_reward(f"0x{mcbride:016x}", str(quest), "0")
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


async def fight_sarkoth(player: PlayerAPI, target: dict) -> int:
    guid = int(target["guid"], 16)
    pos = target["position"]
    move = await player.move_to(pos["x"], pos["y"], pos["z"])
    assert move["result"] == "arrived", move
    await player.face(guid)
    attack = await player.attack(guid)
    assert attack["result"] == "started", attack

    # Rank 1 Sinister Strike is a starting rogue ability that costs 45 energy.
    sinister_strike = 1752
    loop = asyncio.get_running_loop()
    next_cast = loop.time()
    async with asyncio.timeout(45):
        while True:
            snapshot = player.snapshot()
            assert snapshot["character"]["alive"], snapshot["character"]
            current = next(
                (unit for unit in snapshot["nearby"] if unit["guid"] == target["guid"]), None
            )
            assert current is not None, target
            if not current["alive"]:
                hits = player.events(("spell_damage",))
                assert any(
                    hit["spell"] == sinister_strike
                    and hit["attacker"] == snapshot["character"]["guid"]
                    and hit["target"] == target["guid"]
                    and hit["damage"] > 0
                    for hit in hits
                ), hits
                return guid
            if current["distance"] > 4:
                pos = current["position"]
                move = await player.move_to(pos["x"], pos["y"], pos["z"])
                assert move["result"] == "arrived", move
            await player.face(guid)
            if snapshot["character"]["energy"] >= 45 and loop.time() >= next_cast:
                cast = await player.cast(sinister_strike, guid)
                assert cast["result"] == "launched" or cast.get("reason") == "target_dead", cast
                next_cast = loop.time() + 1.5
            await asyncio.sleep(0.25)


async def sarkoth_bounty(player: PlayerAPI) -> dict:
    questgiver = "Hana'zua"
    hana = await approach_visible_npc(player, questgiver)
    rendezvous = player.snapshot()["character"]["position"]
    opened = await player.talk_to(hana)
    assert opened["result"] == "opened", opened
    quest = next(
        q["quest_id"] for q in player.snapshot()["quests"].values() if q["title"] == "Sarkoth"
    )
    info = await player.quest_info(quest)
    assert info["result"] == "read", info
    required = info["objectives"][0]["required_item_id"]
    assert info["objectives"][0]["required_item_count"] == 1
    accepted = await player.accept_quest(hana, quest)
    assert accepted["result"] == "accepted", accepted
    incomplete = await player.complete_quest(hana, quest)
    assert incomplete.get("completable") == "not_completable", incomplete

    # Hana'zua's dialogue points south to the plateau. Scout from his position.
    steps = 0
    async with asyncio.timeout(80):
        while True:
            snapshot = player.snapshot(radius=100)
            target = next(
                (
                    unit
                    for unit in snapshot["nearby"]
                    if unit.get("name") == "Sarkoth" and unit.get("alive")
                ),
                None,
            )
            if target is not None:
                break
            if steps < 6:
                pos = snapshot["character"]["position"]
                move = await player.move_to(pos["x"] - 20, pos["y"], pos["z"])
                assert move["result"] in ("arrived", "partial"), move
                steps += 1
            else:
                # The previous run may have killed Sarkoth recently.
                await asyncio.sleep(0.5)

    corpse = await fight_sarkoth(player, target)
    loot = await player.loot(corpse)
    assert loot["result"] == "opened", loot
    slot = next(item["slot"] for item in loot["items"] if item["item"] == required)
    taken = await player.loot_item(slot)
    assert taken["result"] == "stored", taken
    await player.release_loot()

    move = await player.move_to(rendezvous["x"], rendezvous["y"], rendezvous["z"])
    assert move["result"] == "arrived", move
    hana = await approach_visible_npc(player, questgiver)
    turn_in = await player.complete_quest(hana, quest)
    assert turn_in.get("kind") == "offer_reward", turn_in
    reward = await player.choose_reward(hana, quest)
    assert reward["result"] == "rewarded" and reward["experience_reward"] > 0, reward
    return reward


async def report_to_gornek(player: PlayerAPI) -> dict:
    hana = await approach_visible_npc(player, "Hana'zua")
    menu = await player.talk_to(hana)
    assert menu["result"] == "opened", menu
    offered = (
        [menu["quest_id"]]
        if menu.get("quest_id")
        else [quest["quest_id"] for quest in menu.get("quests", menu.get("quest_items", []))]
    )
    assert 804 in offered, menu
    info = await player.quest_info(804)
    assert info["result"] == "read" and "Gornek" in info["objective_text"], info
    assert (await player.accept_quest(hana, 804))["result"] == "accepted"

    # The scripted baseline knows the approach to the Den. It finds Gornek
    # from local visibility and interacts with the current server GUID.
    moved = await player.move_to(-562.13, -4187.73, 48.15)
    assert moved["result"] == "arrived", moved
    gornek = await approach_visible_npc(player, "Gornek")
    turn_in = await player.complete_quest(gornek, 804)
    assert turn_in["kind"] == "offer_reward", turn_in
    assert len(turn_in["choice_item_rewards"]) > 1
    async with asyncio.timeout(5):
        while True:
            choices = player.snapshot()["dialog"]["choice_item_rewards"]
            if all(row["name"] for row in choices):
                break
            await asyncio.sleep(0.1)
    chosen = choices[0]
    reward = await player.choose_reward(gornek, 804, chosen["name"])
    assert reward["result"] == "rewarded", reward
    async with asyncio.timeout(5):
        while not any(row["entry"] == chosen["item"] for row in player.snapshot()["inventory"]):
            await asyncio.sleep(0.1)
    return reward


def test_sarkoth_single_kill_baseline(world, db, eventually, saveall):
    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        # Start beside the quest giver. Only level and starting position are preset.
        with db("characters").cursor() as cursor:
            cursor.execute(
                "UPDATE characters SET level = 6, position_x = %s, "
                "position_y = %s, position_z = %s "
                "WHERE name = %s",
                (-398.0, -4114.0, 50.29, name),
            )

    async def scenario(new_client):
        client = await new_client(race="orc", class_="rogue", before_login=prepare)
        player = PlayerAPI(client)
        assert not ({790, 804} & player.snapshot()["quest_log"].keys())
        reward = await sarkoth_bounty(player)
        assert reward["quest_id"] == 790
        report = await report_to_gornek(player)
        assert report["result"] == "rewarded" and report["quest_id"] == 804, report
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.quest, qs.rewarded, c.xp FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest IN (790, 804)",
            client.character.name,
            check=lambda rows: (
                {row["quest"] for row in rows if row["rewarded"]} == {790, 804}
                and all(
                    row["xp"] >= reward["experience_reward"] + report["experience_reward"]
                    for row in rows
                )
            ),
            before=saveall,
        )
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=210)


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

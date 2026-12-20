"""Exercises quest objectives that use items, world objects and exploration triggers."""

import asyncio
import math
import time

import pytest

from wowswarm.client.objects import F
from wowswarm.client.quests import observed_quest_counts, quest_objectives_satisfied
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

TEST_WARRIOR_GEAR = (
    (0, 4080),  # Blackforge Cowl
    (1, 9243),  # Shriveled Heart
    (2, 9430),  # Spaulders of a Lost Age
    (4, 7963),  # Steel Breastplate
    (5, 4000),  # Overlinked Chain Belt
    (6, 10330),  # Scarlet Leggings
    (7, 19509),  # Dusty Mail Boots
    (8, 8198),  # Turtle Scale Bracers
    (9, 8347),  # Dragonscale Gauntlets
    (10, 7552),  # Falcon's Hook
    (11, 11973),  # Hematite Link
    (12, 1713),  # Ankh of Life
    (13, 2802),  # Blazing Emblem
    (14, 16336),  # Sergeant Major's Cape
    (15, 19552),  # Legionnaire's Sword
    (16, 9935),  # Embossed Plate Shield
)
TEST_WARRIOR_SPELLS = (2687, 26179, 11549, 11572, 11565, 20660)
TEST_MAGE_GEAR = (
    (0, 22498),  # Frostfire Circlet
    (1, 12023),  # Tellurium Necklace
    (2, 22499),  # Frostfire Shoulderpads
    (4, 22756),  # Sylvan Vest
    (5, 22502),  # Frostfire Belt
    (6, 22497),  # Frostfire Leggings
    (7, 22500),  # Frostfire Sandals
    (8, 22503),  # Frostfire Bindings
    (9, 22501),  # Frostfire Gloves
    (10, 7552),  # Falcon's Hook
    (11, 11973),  # Hematite Link
    (12, 1713),  # Ankh of Life
    (13, 2802),  # Blazing Emblem
    (14, 16336),  # Sergeant Major's Cape
    (15, 19356),  # Staff of the Shadow Flame
)
TEST_MAGE_SPELLS = (10202, 1449)  # Arcane Explosion ranks 5 and 1


def position(unit: dict) -> tuple[float, float, float]:
    pos = unit["position"]
    return pos["x"], pos["y"], pos["z"]


def inventory_count(player: PlayerAPI, entry: int) -> int:
    return sum(
        int(item.get("count") or 0)
        for item in player.snapshot()["inventory"]
        if int(item.get("entry") or 0) == entry
    )


async def inventory_item(player: PlayerAPI, entry: int, timeout: float = 15.0) -> dict:
    async with asyncio.timeout(timeout):
        while True:
            item = next(
                (
                    row
                    for row in player.snapshot()["inventory"]
                    if int(row.get("entry") or 0) == entry
                ),
                None,
            )
            if item is not None:
                return item
            await asyncio.sleep(0.2)


async def visible_unit(
    player: PlayerAPI,
    *,
    entry: int | None = None,
    name: str | None = None,
    kind: str | None = "creature",
    alive: bool | None = True,
    radius: float = 100.0,
    timeout: float = 30.0,
) -> dict:
    async with asyncio.timeout(timeout):
        while True:
            for unit in player.snapshot(radius=radius)["nearby"]:
                if kind is not None and unit.get("type") != kind:
                    continue
                if entry is not None and int(unit.get("entry") or 0) != entry:
                    continue
                if name is not None and unit.get("name") != name:
                    continue
                if alive is not None and unit.get("alive") is not alive:
                    continue
                return unit
            await asyncio.sleep(0.2)


async def accept_quest_by_title(player: PlayerAPI, npc: int, title: str) -> int:
    opened = await player.talk_to(npc)
    assert opened["result"] == "opened", opened
    async with asyncio.timeout(10):
        while True:
            quest = next(
                (
                    row["quest_id"]
                    for row in player.snapshot()["quests"].values()
                    if row.get("title") == title
                ),
                None,
            )
            if quest is not None:
                break
            await asyncio.sleep(0.1)
    details = await player.quest_details(npc, quest)
    assert details["title"] == title and details["objectives"], details
    accepted = await player.accept_quest(npc, quest)
    assert accepted["result"] == "accepted", accepted
    assert quest in player.snapshot()["quest_log"]
    return quest


async def finish_quest(player: PlayerAPI, npc: int, quest: int) -> dict:
    turn_in = await player.complete_quest(npc, quest)
    if turn_in.get("kind") == "request_items":
        turn_in = await player.request_reward(npc, quest)
    assert turn_in.get("kind") == "offer_reward", turn_in
    reward = await player.choose_reward(npc, quest)
    assert reward["result"] == "rewarded" and reward["quest_id"] == quest, reward
    return reward


def seed_character(
    name: str,
    *,
    eventually,
    db,
    level: int,
    map_id: int,
    start: tuple[float, float, float],
    rewarded: tuple[int, ...] = (),
) -> int:
    character = eventually(
        "characters",
        "SELECT guid FROM characters WHERE name = %s",
        name,
    )[0]
    guid = int(character["guid"])
    connection = db("characters")
    connection.begin()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE characters SET level = %s, health = 65535, power1 = 65535, "
                "map = %s, position_x = %s, position_y = %s, position_z = %s, "
                "orientation = 0 WHERE guid = %s",
                (
                    level,
                    map_id,
                    start[0],
                    start[1],
                    start[2],
                    guid,
                ),
            )
            cursor.executemany(
                "INSERT INTO character_queststatus "
                "(guid, quest, status, rewarded, reward_choice) "
                "VALUES (%s, %s, 1, 1, 0) "
                "ON DUPLICATE KEY UPDATE status = 1, rewarded = 1, reward_choice = 0",
                [(guid, quest) for quest in rewarded],
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return guid


def attach_item(*, name, guid, gm, db, eventually, entry, slot=None):
    before = []
    gm.execute(f'send items {name} "Quest objective test item" "Temporary item" {entry}')
    rows = eventually(
        "characters",
        "SELECT mail_id, item_guid, item_id FROM mail_items WHERE receiver_guid = %s",
        guid,
        check=lambda current: (
            len(current) > len(before) and any(row["item_id"] == entry for row in current)
        ),
    )
    mail = next(
        row
        for row in rows
        if row["item_id"] == entry
        and row["item_guid"] not in {item["item_guid"] for item in before}
    )
    connection = db("characters")
    connection.begin()
    try:
        with connection.cursor() as cursor:
            if slot is None:
                cursor.execute(
                    "SELECT slot FROM character_inventory "
                    "WHERE guid = %s AND bag = 0 AND slot BETWEEN 23 AND 38",
                    (guid,),
                )
                occupied = {int(row["slot"]) for row in cursor.fetchall()}
                slot = next(
                    (candidate for candidate in range(23, 39) if candidate not in occupied), None
                )
                if slot is None:
                    raise AssertionError("backpack has no free slot for temporary test gear")
            cursor.execute(
                "UPDATE item_instance SET owner_guid = %s WHERE guid = %s",
                (guid, mail["item_guid"]),
            )
            cursor.execute(
                "INSERT INTO character_inventory (guid, slot, item_guid, item_id) "
                "VALUES (%s, %s, %s, %s)",
                (guid, slot, mail["item_guid"], entry),
            )
            cursor.execute(
                "DELETE FROM mail_items WHERE receiver_guid = %s AND mail_id = %s",
                (guid, mail["mail_id"]),
            )
            cursor.execute(
                "DELETE FROM mail WHERE id = %s AND receiver_guid = %s",
                (mail["mail_id"], guid),
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def prepare_kit(*, guid, name, gm, db, eventually, gear, spells, skills=()):
    connection = db("characters")
    connection.begin()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM character_inventory "
                "WHERE guid = %s AND bag = 0 AND slot BETWEEN 0 AND 18",
                (guid,),
            )
            cursor.executemany(
                "INSERT INTO character_spell (guid, spell) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE spell = VALUES(spell)",
                [(guid, spell) for spell in spells],
            )
            if skills:
                cursor.executemany(
                    "INSERT INTO character_skills (guid, skill, value, max) "
                    "VALUES (%s, %s, 200, 200) "
                    "ON DUPLICATE KEY UPDATE value = 200, max = 200",
                    [(guid, skill) for skill in skills],
                )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    for slot, entry in gear:
        attach_item(
            name=name,
            guid=guid,
            gm=gm,
            db=db,
            eventually=eventually,
            entry=entry,
            slot=slot,
        )


def prepare_warrior_kit(*, guid, name, gm, db, eventually):
    prepare_kit(
        guid=guid,
        name=name,
        gm=gm,
        db=db,
        eventually=eventually,
        gear=TEST_WARRIOR_GEAR,
        spells=TEST_WARRIOR_SPELLS,
        skills=(43, 95),
    )


def prepare_mage_kit(*, guid, name, gm, db, eventually):
    prepare_kit(
        guid=guid,
        name=name,
        gm=gm,
        db=db,
        eventually=eventually,
        gear=TEST_MAGE_GEAR,
        spells=TEST_MAGE_SPELLS,
        skills=(136, 95),
    )


async def reconnect_at(
    new_client,
    previous,
    *,
    name: str,
    account: str,
    password: str,
    race: str,
    class_: str,
    map_id: int,
    destination: tuple[float, float, float],
    query,
    eventually,
):
    await previous.close()
    await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT online FROM characters WHERE name = %s",
        name,
        check=lambda rows: len(rows) == 1 and rows[0]["online"] == 0,
        timeout=15,
    )

    def move(chosen):
        row = eventually(
            "characters",
            "SELECT guid FROM characters WHERE name = %s",
            chosen,
        )[0]
        query(
            "characters",
            "UPDATE characters SET map = %s, position_x = %s, position_y = %s, "
            "position_z = %s, orientation = 0 WHERE guid = %s",
            map_id,
            destination[0],
            destination[1],
            destination[2],
            row["guid"],
        )

    return await new_client(
        name,
        account=account,
        password=password,
        reconnect=True,
        watch_client=True,
        race=race,
        class_=class_,
        before_login=move,
    )


async def fight_creature(
    player: PlayerAPI, client, guid: int, *, timeout: float = 60.0, abilities: bool = False
) -> None:
    attacking = False
    opened = False
    charged = False
    next_ability = 0.0
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(timeout):
        while True:
            snapshot = player.snapshot()
            character = snapshot["character"]
            assert character is not None and character["alive"]
            target = client.objects.get(guid)
            assert target is not None
            if int(target.fields.get(F.UNIT_HEALTH, 0)) == 0:
                return
            current = next(
                (unit for unit in snapshot["nearby"] if int(unit["guid"], 16) == guid),
                None,
            )
            assert current is not None
            if not current["alive"]:
                return
            if current["distance"] > 4.0:
                if (
                    abilities
                    and not charged
                    and not character["in_combat"]
                    and 8.0 <= current["distance"] <= 25.0
                ):
                    charge = await player.cast(26179, guid)
                    charged = True
                    if charge["result"] == "launched":
                        await asyncio.sleep(0.3)
                        continue
                moved = await player.move_to(*position(current))
                assert moved["result"] in ("arrived", "partial", "interrupted"), moved
            await player.face(guid)
            if abilities and not opened:
                await player.cast(2687)
                opened = True
                await asyncio.sleep(0.2)
                if player.snapshot()["character"]["rage"] >= 10:
                    await player.cast(11549)
            if not attacking:
                attack = await player.attack(guid)
                assert attack["result"] == "started", attack
                attacking = True
            if abilities and loop.time() >= next_ability and character["rage"] >= 15:
                spell = 20660 if current["health"] <= current["max_health"] * 0.2 else 11565
                await player.cast(spell, guid)
                next_ability = loop.time() + 1.5
            await asyncio.sleep(0.2)


async def clear_attackers(player: PlayerAPI, client, *, cycles: int = 8) -> None:
    for _ in range(cycles):
        attackers = [
            attacker
            for attacker in client.recent_attacker_guids(window_seconds=30.0)
            if (target := client.objects.get(attacker)) is not None
            and int(target.fields.get(F.UNIT_HEALTH, 0)) > 0
        ]
        if not attackers:
            break
        for attacker in attackers:
            await fight_creature(player, client, attacker, timeout=30, abilities=True)
    assert await client.wait_until(
        lambda: player.snapshot()["character"]["in_combat"] is False,
        timeout=15,
    )


async def cast_arcane_explosion(player: PlayerAPI) -> dict:
    async with asyncio.timeout(5):
        while True:
            mana = player.snapshot()["character"]["mana"]
            spell = 10202 if mana >= 400 else 1449
            result = await player.cast(spell)
            if result.get("reason") in {"no_power", "out_of_mana"} and spell == 10202:
                result = await player.cast(1449)
            if result.get("reason") == "not_ready":
                await asyncio.sleep(0.2)
                continue
            assert result["result"] == "launched", result
            return result


async def clear_mobs_with_mage(player: PlayerAPI, client, *, cycles: int = 20) -> None:
    for _ in range(cycles):
        snapshot = player.snapshot(radius=20)
        attackers = client.recent_attacker_guids(window_seconds=10.0)
        live_attackers = [
            attacker
            for attacker in attackers
            if (target := client.objects.get(attacker)) is not None
            and int(target.fields.get(F.UNIT_HEALTH, 0)) > 0
        ]
        if not live_attackers and not snapshot["character"]["in_combat"]:
            break
        await cast_arcane_explosion(player)
        await asyncio.sleep(0.4)
    assert await client.wait_until(
        lambda: player.snapshot()["character"]["in_combat"] is False,
        timeout=15,
    )


async def saved_quest(query, eventually, saveall, guid: int, quest: int) -> list[dict]:
    return await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT status, rewarded, c.xp FROM character_queststatus qs "
        "JOIN characters c ON c.guid = qs.guid "
        "WHERE qs.guid = %s AND qs.quest = %s",
        guid,
        quest,
        check=lambda rows: len(rows) == 1 and rows[0]["rewarded"] == 1,
        before=saveall,
    )


def test_use_quest_item_near_live_enemy(world, settings, query, eventually, db, saveall):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    giver = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z "
        "FROM creature WHERE map = 0 AND id = 1268 LIMIT 1",
    )[0]
    giver_floor = navigator.nearest(
        0, (giver["x"] + 2.0, giver["y"], giver["z"]), search=(8.0, 20.0, 8.0)
    )
    trogg = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z "
        "FROM creature WHERE map = 0 AND id = 6213 ORDER BY position_x DESC LIMIT 1",
    )[0]
    trogg_approach = navigator.nearest(
        0, (trogg["x"] + 12.0, trogg["y"], trogg["z"]), search=(10.0, 20.0, 10.0)
    )
    assert giver_floor is not None and trogg_approach is not None

    def prepare(name):
        seed_character(
            name,
            eventually=eventually,
            db=db,
            level=25,
            map_id=0,
            start=giver_floor,
            rewarded=(2927,),
        )

    async def scenario(new_client):
        race, class_ = "gnome", "warrior"
        client = await new_client(race=race, class_=class_, before_login=prepare)
        player = PlayerAPI(client)
        ozzie = await visible_unit(player, entry=1268, radius=20)
        quest = await accept_quest_by_title(player, int(ozzie["guid"], 16), "Gnogaine")
        assert quest == 2926
        empty = await inventory_item(player, 9283)
        empty_guid = int(empty["guid"], 16)
        character_name = client.character.name
        account, password = client.account, client.password
        character_guid = int(player.snapshot()["character"]["guid"], 16)

        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=0,
            destination=trogg_approach,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        await inventory_item(player, 9283)
        trogg_unit = await visible_unit(player, entry=6213, radius=40, timeout=30)
        if trogg_unit["distance"] > 15.0:
            approach = await player.move_to(*position(trogg_unit))
            assert approach["result"] in ("arrived", "partial"), approach
        trogg_unit = min(
            (
                unit
                for unit in player.snapshot(radius=60)["nearby"]
                if unit.get("entry") == 6213 and unit.get("alive")
            ),
            key=lambda unit: unit["distance"],
        )
        assert trogg_unit["health"] > 0
        assert trogg_unit["distance"] <= 20.0, trogg_unit
        used = await player.use_item(empty_guid)
        assert used["result"] in ("started", "launched"), used
        assert used["spell"] == 11513
        assert await client.wait_until(
            lambda: inventory_count(player, 9283) == 0 and inventory_count(player, 9284) == 1,
            timeout=10,
        )
        saved_items = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT ii.item_id FROM character_inventory ci "
            "JOIN item_instance ii ON ii.guid = ci.item_guid "
            "WHERE ci.guid = %s AND ii.item_id IN (9283, 9284)",
            character_guid,
            check=lambda rows: sorted(row["item_id"] for row in rows) == [9284],
            before=saveall,
        )
        assert saved_items == [{"item_id": 9284}]

        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=0,
            destination=giver_floor,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        assert inventory_count(player, 9284) == 1
        ozzie = await visible_unit(player, entry=1268, radius=20)
        reward = await finish_quest(player, int(ozzie["guid"], 16), quest)
        assert reward["experience_reward"] > 0
        saved = await saved_quest(query, eventually, saveall, character_guid, quest)
        assert saved[0]["xp"] >= reward["experience_reward"]
        assert inventory_count(player, 9284) == 0
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=180.0)


def test_use_targeted_quest_item_on_live_creature(world, settings, query, eventually, db, saveall):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    giver = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z "
        "FROM creature WHERE map = 1 AND id = 3065 LIMIT 1",
    )[0]
    spawns = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z FROM creature "
        "WHERE map = 1 AND id = 2956 "
        "ORDER BY POW(position_x + 2100, 2) + POW(position_y + 178, 2) LIMIT 2",
    )
    giver_floor = navigator.nearest(
        1, (giver["x"] + 2.0, giver["y"], giver["z"]), search=(8.0, 20.0, 8.0)
    )
    hunting_ground = navigator.nearest(
        1,
        (
            sum(spawn["x"] for spawn in spawns) / len(spawns),
            sum(spawn["y"] for spawn in spawns) / len(spawns),
            sum(spawn["z"] for spawn in spawns) / len(spawns),
        ),
        search=(12.0, 25.0, 12.0),
    )
    assert giver_floor is not None and hunting_ground is not None

    def prepare(name):
        seed_character(
            name,
            eventually=eventually,
            db=db,
            level=10,
            map_id=1,
            start=giver_floor,
        )

    async def scenario(new_client):
        race, class_ = "tauren", "hunter"
        client = await new_client(race=race, class_=class_, before_login=prepare)
        player = PlayerAPI(client)
        yaw = await visible_unit(player, entry=3065, radius=20)
        quest = await accept_quest_by_title(player, int(yaw["guid"], 16), "Taming the Beast")
        assert quest == 6061
        rod = await inventory_item(player, 15914)
        assert rod["count"] == 1
        character_name = client.character.name
        account, password = client.account, client.password
        character_guid = int(player.snapshot()["character"]["guid"], 16)

        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=1,
            destination=hunting_ground,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        rod = await inventory_item(player, 15914)
        target = await visible_unit(player, entry=2956, radius=150, timeout=30)
        assert target["alive"] and target["health"] > 0
        approached = await player.move_to(*position(target))
        assert approached["result"] in ("arrived", "partial"), approached
        target = min(
            (
                unit
                for unit in player.snapshot(radius=60)["nearby"]
                if unit.get("entry") == 2956 and unit.get("alive")
            ),
            key=lambda unit: unit["distance"],
        )
        assert target["distance"] <= 25.0, target
        used = await player.use_item(int(rod["guid"], 16), int(target["guid"], 16))
        assert used["result"] in ("started", "launched"), used
        assert used["spell"] == 19688 and used["target"] == target["guid"]
        assert await client.wait_until(
            lambda: (
                player.snapshot()["quest_log"].get(quest, {}).get("complete") is True
                and any(event["quest_id"] == quest for event in player.events(("quest_complete",)))
            ),
            timeout=30,
        )

        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=1,
            destination=giver_floor,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        assert inventory_count(player, 15914) == 1
        yaw = await visible_unit(player, entry=3065, radius=20)
        reward = await finish_quest(player, int(yaw["guid"], 16), quest)
        saved = await saved_quest(query, eventually, saveall, character_guid, quest)
        assert saved[0]["xp"] >= reward["experience_reward"]
        assert inventory_count(player, 15914) == 0
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=180.0)


def test_use_quest_item_on_corpse(world, settings, query, eventually, db, gm, saveall):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    giver = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z "
        "FROM creature WHERE map = 1 AND id = 7317 LIMIT 1",
    )[0]
    target = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z "
        "FROM creature WHERE map = 1 AND id = 7318 LIMIT 1",
    )[0]
    giver_floor = navigator.nearest(
        1, (giver["x"] + 2.0, giver["y"], giver["z"]), search=(8.0, 20.0, 8.0)
    )
    target_floor = navigator.nearest(
        1, (target["x"], target["y"], target["z"]), search=(10.0, 20.0, 10.0)
    )
    target_approach = navigator.nearest(
        1,
        (
            target["x"] + 15.0 * math.cos(math.radians(240.0)),
            target["y"] + 15.0 * math.sin(math.radians(240.0)),
            target["z"],
        ),
        search=(6.0, 15.0, 6.0),
    )
    assert giver_floor is not None and target_floor is not None and target_approach is not None

    def prepare(name):
        guid = seed_character(
            name,
            eventually=eventually,
            db=db,
            level=40,
            map_id=1,
            start=giver_floor,
            rewarded=(2541,),
        )
        # R28: temporary combat gear belongs only to this disposable character
        # and is deleted with the temporary account during teardown.
        prepare_warrior_kit(
            guid=guid,
            name=name,
            gm=gm,
            db=db,
            eventually=eventually,
        )

    async def scenario(new_client):
        race, class_ = "night_elf", "warrior"
        client = await new_client(race=race, class_=class_, before_login=prepare)
        player = PlayerAPI(client)
        equipped_entries = {
            item["entry"] for item in player.snapshot()["equipment"] if item is not None
        }
        assert {entry for _, entry in TEST_WARRIOR_GEAR} <= equipped_entries
        oben = await visible_unit(player, entry=7317, radius=20)
        quest = await accept_quest_by_title(player, int(oben["guid"], 16), "Druid of the Claw")
        assert quest == 2561
        charm = await inventory_item(player, 8149)
        charm_guid = int(charm["guid"], 16)
        character_guid = int(player.snapshot()["character"]["guid"], 16)
        character_name = client.character.name
        account, password = client.account, client.password

        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=1,
            destination=target_approach,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        charm = await inventory_item(player, 8149)
        charm_guid = int(charm["guid"], 16)

        arrived = await player.move_to(*target_floor)
        assert arrived["result"] in ("arrived", "partial"), arrived
        rageclaw = await visible_unit(player, entry=7318, radius=100, timeout=90)
        guid = int(rageclaw["guid"], 16)
        moved = await player.move_to(*position(rageclaw))
        assert moved["result"] in ("arrived", "partial"), moved
        await fight_creature(player, client, guid, timeout=90, abilities=True)
        await player.stop_attack()
        for _ in range(5):
            attackers = [
                attacker
                for attacker in client.recent_attacker_guids(window_seconds=15.0)
                if (target := client.objects.get(attacker)) is not None
                and int(target.fields.get(F.UNIT_HEALTH, 0)) > 0
            ]
            if not attackers:
                break
            for attacker in attackers:
                await fight_creature(player, client, attacker, timeout=30, abilities=True)
        assert await client.wait_until(
            lambda: player.snapshot()["character"]["in_combat"] is False,
            timeout=15,
        )
        corpse = player.snapshot(radius=40)["nearby"]
        corpse = next(unit for unit in corpse if unit["guid"] == rageclaw["guid"])
        assert corpse["alive"] is False
        used = await player.use_item(charm_guid, guid)
        assert used["result"] in ("started", "launched"), used
        assert used["spell"] == 10617 and used["target"] == rageclaw["guid"]
        assert await client.wait_until(
            lambda: (
                inventory_count(player, 8149) == 0
                and any(event["quest_id"] == 2561 for event in player.events(("quest_complete",)))
            ),
            timeout=10,
        )

        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=1,
            destination=giver_floor,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        oben = await visible_unit(player, entry=7317, radius=30)
        reward = await finish_quest(player, int(oben["guid"], 16), quest)
        saved = await saved_quest(query, eventually, saveall, character_guid, quest)
        assert saved[0]["xp"] >= reward["experience_reward"]
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=240.0)


def test_loot_quest_game_objects_and_turn_in_items(
    world, settings, query, eventually, db, gm, saveall
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    giver = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z "
        "FROM creature WHERE map = 0 AND id = 9296 LIMIT 1",
    )[0]
    giver_floor = navigator.nearest(
        0, (giver["x"] + 2.0, giver["y"], giver["z"]), search=(8.0, 20.0, 8.0)
    )
    center = query(
        "mangos",
        "SELECT AVG(position_x) AS x, AVG(position_y) AS y, AVG(position_z) AS z "
        "FROM gameobject WHERE map = 0 AND id = 161557",
    )[0]
    vineyard = navigator.nearest(
        0, (center["x"], center["y"], center["z"]), search=(15.0, 30.0, 15.0)
    )
    assert giver_floor is not None and vineyard is not None

    def prepare(name):
        guid = seed_character(
            name,
            eventually=eventually,
            db=db,
            level=60,
            map_id=0,
            start=giver_floor,
            rewarded=(3903,),
        )
        # R28: temporary caster gear belongs only to this disposable character
        # and is deleted with the temporary account during teardown.
        prepare_mage_kit(
            guid=guid,
            name=name,
            gm=gm,
            db=db,
            eventually=eventually,
        )

    async def scenario(new_client):
        race, class_ = "human", "mage"
        client = await new_client(race=race, class_=class_, before_login=prepare)
        player = PlayerAPI(client)
        equipped_entries = {
            item["entry"] for item in player.snapshot()["equipment"] if item is not None
        }
        assert {entry for _, entry in TEST_MAGE_GEAR} <= equipped_entries
        assert 10202 in client.spells
        milly = await visible_unit(player, entry=9296, radius=20)
        quest = await accept_quest_by_title(player, int(milly["guid"], 16), "Milly's Harvest")
        assert quest == 3904

        async def move_clearing(destination):
            while True:
                moved = await player.move_to(*destination)
                if moved["result"] != "interrupted":
                    assert moved["result"] in ("arrived", "partial"), moved
                    break
                await clear_mobs_with_mage(player, client)
            await clear_mobs_with_mage(player, client)

        await move_clearing(vineyard)

        attempted: set[int] = set()
        looted = 0
        deadline = time.monotonic() + 90
        while looted < 8 and time.monotonic() < deadline:
            nodes = [
                unit
                for unit in player.snapshot(radius=100)["nearby"]
                if unit.get("type") == "gameobject"
                and unit.get("entry") == 161557
                and unit.get("name") == "Milly's Harvest"
                and int(unit["guid"], 16) not in attempted
            ]
            nodes.sort(key=lambda unit: unit["distance"])
            assert nodes, "no visible Milly's Harvest crate remained nearby"
            node = nodes[0]
            node_guid = int(node["guid"], 16)
            node_position = node["position"]
            current = player.snapshot()["character"]["position"]
            dx = current["x"] - node_position["x"]
            dy = current["y"] - node_position["y"]
            separation = math.hypot(dx, dy)
            approach = (
                (node_position["x"], node_position["y"], node_position["z"])
                if separation <= 3.0
                else (
                    node_position["x"] + 2.5 * dx / separation,
                    node_position["y"] + 2.5 * dy / separation,
                    node_position["z"],
                )
            )
            await move_clearing(approach)
            for _ in range(6):
                await clear_mobs_with_mage(player, client)
                opened = await player.loot(node_guid)
                if opened["result"] == "opened":
                    break
                if opened.get("reason") == "interrupted":
                    await clear_mobs_with_mage(player, client)
                    await asyncio.sleep(0.5)
                    continue
                break
            attempted.add(node_guid)
            assert opened["result"] == "opened", opened
            slot = next(item["slot"] for item in opened["items"] if item["item"] == 11119)
            taken = await player.loot_item(slot)
            assert taken["result"] == "stored", taken
            await player.release_loot()
            looted += 1
        assert looted == 8
        assert inventory_count(player, 11119) == 8
        info = player.snapshot()["quests"][quest]
        assert (
            observed_quest_counts(
                player.snapshot()["quest_log"][quest], info, player.snapshot()["inventory"]
            )[0]
            == 8
        )
        assert quest_objectives_satisfied(
            player.snapshot()["quest_log"][quest], info, player.snapshot()["inventory"]
        )
        assert player.events(("quest_item",))

        character_name = client.character.name
        account, password = client.account, client.password
        character_guid = int(player.snapshot()["character"]["guid"], 16)
        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=0,
            destination=giver_floor,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        milly = await visible_unit(player, entry=9296, radius=30)
        reward = await finish_quest(player, int(milly["guid"], 16), quest)
        saved = await saved_quest(query, eventually, saveall, character_guid, quest)
        assert saved[0]["xp"] >= reward["experience_reward"]
        assert inventory_count(player, 11119) == 0
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=240.0)


def test_explore_quest_completes_at_area_trigger(
    world, settings, query, eventually, db, gm, saveall
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    giver = query(
        "mangos",
        "SELECT position_x AS x, position_y AS y, position_z AS z "
        "FROM creature WHERE map = 0 AND id = 240 LIMIT 1",
    )[0]
    giver_floor = navigator.nearest(
        0, (giver["x"] + 2.0, giver["y"], giver["z"]), search=(8.0, 20.0, 8.0)
    )
    interior = query(
        "mangos",
        "SELECT AVG(position_x) AS x, AVG(position_y) AS y, AVG(position_z) AS z "
        "FROM creature WHERE map = 0 AND id = 40 AND position_z < 10",
    )[0]
    mine_interior = navigator.nearest(
        0,
        (interior["x"], interior["y"], interior["z"]),
        search=(12.0, 30.0, 12.0),
    )
    assert giver_floor is not None and mine_interior is not None

    def prepare(name):
        guid = seed_character(
            name,
            eventually=eventually,
            db=db,
            level=60,
            map_id=0,
            start=giver_floor,
        )
        prepare_mage_kit(
            guid=guid,
            name=name,
            gm=gm,
            db=db,
            eventually=eventually,
        )

    async def scenario(new_client):
        race, class_ = "human", "mage"
        client = await new_client(race=race, class_=class_, before_login=prepare)
        player = PlayerAPI(client)
        equipped_entries = {
            item["entry"] for item in player.snapshot()["equipment"] if item is not None
        }
        assert {entry for _, entry in TEST_MAGE_GEAR} <= equipped_entries
        assert 10202 in client.spells
        dughan = await visible_unit(player, entry=240, radius=20)
        quest = await accept_quest_by_title(player, int(dughan["guid"], 16), "The Fargodeep Mine")
        assert quest == 62
        info = await player.quest_info(quest)
        assert "Explore the Fargodeep Mine" in info["objective_text"]
        assert not info.get("point_map_id")
        quest_position = info.get("position") or {}
        assert not quest_position.get("x") and not quest_position.get("y")
        assert not player.snapshot()["quest_log"][quest]["complete"]

        character_name = client.character.name
        account, password = client.account, client.password
        character_guid = int(player.snapshot()["character"]["guid"], 16)
        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=0,
            destination=mine_interior,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)

        def completed():
            return player.snapshot()["quest_log"].get(quest, {}).get("complete") is True and any(
                event["quest_id"] == quest for event in player.events(("quest_complete",))
            )

        async def move_clearing(destination):
            while True:
                moved = await player.move_to(*destination)
                if moved["result"] != "interrupted":
                    assert moved["result"] in {"arrived", "partial"}, moved
                    break
                await clear_mobs_with_mage(player, client)
            await clear_mobs_with_mage(player, client)

        assert not completed()
        location = player.snapshot()["character"]["location"]
        assert location is not None and location["subzone"] == "Fargodeep Mine", location
        position = player.snapshot()["character"]["position"]
        center = (position["x"], position["y"], position["z"])

        if not completed():
            for radius in (30.0, 45.0):
                for degrees in (135, 180, 225, 270, 315, 0, 45, 90):
                    angle = math.radians(degrees)
                    candidate = await navigator.anearest(
                        0,
                        (
                            center[0] + radius * math.cos(angle),
                            center[1] + radius * math.sin(angle),
                            center[2],
                        ),
                        search=(8.0, 15.0, 8.0),
                    )
                    if candidate is None:
                        continue
                    moved = await player.move_to(*candidate)
                    if moved["result"] == "no_path":
                        continue
                    assert moved["result"] in {
                        "arrived",
                        "partial",
                        "interrupted",
                    }, moved
                    await clear_mobs_with_mage(player, client)
                    if completed():
                        break
                if completed():
                    break
        assert await client.wait_until(
            completed,
            timeout=20,
        )

        client = await reconnect_at(
            new_client,
            client,
            name=character_name,
            account=account,
            password=password,
            race=race,
            class_=class_,
            map_id=0,
            destination=giver_floor,
            query=query,
            eventually=eventually,
        )
        player = PlayerAPI(client)
        dughan = await visible_unit(player, entry=240, radius=20)
        reward = await finish_quest(player, int(dughan["guid"], 16), quest)
        saved = await saved_quest(query, eventually, saveall, character_guid, quest)
        assert saved[0]["xp"] >= reward["experience_reward"]
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=240.0)

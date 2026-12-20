"""The Stolen Journal with a trained and equipped level-5 dwarf paladin."""

import asyncio
import time

import pytest

from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

QUEST = 218
JOURNAL = 2004
DEVOTION_AURA = 465
HOLY_LIGHT = 635
BLESSING_OF_MIGHT = 19740
SEAL_OF_RIGHTEOUSNESS = 21084
JUDGEMENT = 20271

# Choose the mail gloves, leather pants, and two-handed mace from the reward
# menus for the three combat quests Brenna had already turned in.
QUEST_REWARDS = ((6, 61), (9, 2547), (15, 5761))
# Grundel Harkin in Anvilmar sells these level-1 pieces for 206 copper total.
ANVILMAR_ARMOR = ((4, 2379), (5, 2380), (7, 2383), (8, 2384))
GEAR = QUEST_REWARDS + ANVILMAR_ARMOR
PRIOR_QUESTS = ((179, 2), (233, 0), (183, 1), (234, 0), (182, 3))
# The trail outside the cave and the first bend inside, from Brenna's route.
CAVE_APPROACH = (-6502.13, 411.47, 385.66)
CAVE_BEND = (-6478.08, 336.43, 374.67)
IN_COMBAT = 0x00080000
GRELIN = (-6363.0, 567.09, 385.85)


def prepare_paladin(name, gm, db, eventually):
    character = eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)[0]
    guid = character["guid"]
    # The server allocates the item GUIDs. Move the attachments into equipment
    # while the disposable character is offline, then remove the setup mail.
    for _, entry in GEAR:
        gm.execute(f'send items {name} "Test equipment" "Coldridge gear" {entry}')
    attachments = eventually(
        "characters",
        "SELECT item_guid, item_id, mail_id FROM mail_items WHERE receiver_guid = %s",
        guid,
        check=lambda rows: {row["item_id"] for row in rows} == {entry for _, entry in GEAR},
        timeout=30.0,
    )
    items = {row["item_id"]: row["item_guid"] for row in attachments}
    connection = db("characters")
    connection.begin()
    try:
        with connection.cursor() as cursor:
            # Login clamps the saved health and mana to the real maxima.
            cursor.execute(
                "UPDATE characters SET level = 5, health = 65535, power1 = 65535, "
                "position_x = %s, position_y = %s, position_z = %s WHERE guid = %s",
                (*CAVE_APPROACH, guid),
            )
            cursor.executemany(
                "INSERT INTO character_spell (guid, spell) VALUES (%s, %s)",
                [
                    (guid, spell)
                    for spell in (
                        DEVOTION_AURA,
                        BLESSING_OF_MIGHT,
                        JUDGEMENT,
                        SEAL_OF_RIGHTEOUSNESS,
                    )
                ],
            )
            # A paladin who has done the prerequisite combat quests has had
            # time to practice defense and the starting two-handed mace skill.
            cursor.executemany(
                "INSERT INTO character_skills (guid, skill, value, max) VALUES (%s, %s, 25, 25) "
                "ON DUPLICATE KEY UPDATE value = 25, max = 25",
                [(guid, 160), (guid, 95)],
            )
            cursor.executemany(
                "INSERT INTO character_queststatus (guid, quest, status, rewarded, reward_choice) "
                "VALUES (%s, %s, 1, 1, %s)",
                [(guid, quest, choice) for quest, choice in PRIOR_QUESTS],
            )
            cursor.execute(
                "INSERT INTO character_queststatus (guid, quest, status) VALUES (%s, %s, 3)",
                (guid, QUEST),
            )
            for bag_slot, (slot, entry) in enumerate(GEAR, start=31):
                cursor.execute(
                    "UPDATE character_inventory SET slot = %s "
                    "WHERE guid = %s AND bag = 0 AND slot = %s",
                    (bag_slot, guid, slot),
                )
                cursor.execute(
                    "UPDATE item_instance SET owner_guid = %s WHERE guid = %s",
                    (guid, items[entry]),
                )
                cursor.execute(
                    "INSERT INTO character_inventory (guid, slot, item_guid, item_id) "
                    "VALUES (%s, %s, %s, %s)",
                    (guid, slot, items[entry], entry),
                )
            cursor.execute("DELETE FROM mail_items WHERE receiver_guid = %s", (guid,))
            cursor.executemany(
                "DELETE FROM mail WHERE id = %s AND receiver_guid = %s",
                [(mail_id, guid) for mail_id in {row["mail_id"] for row in attachments}],
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


async def visible_creature(player: PlayerAPI, name: str) -> dict:
    async with asyncio.timeout(75):
        while True:
            nearby = player.snapshot(radius=100)["nearby"]
            for unit in nearby:
                if unit.get("name") == name and unit.get("alive"):
                    return unit
            await asyncio.sleep(0.25)


def coordinates(unit: dict) -> tuple[float, float, float]:
    pos = unit["position"]
    return pos["x"], pos["y"], pos["z"]


def engaged_enemy(player: PlayerAPI, snapshot: dict) -> dict | None:
    own = snapshot["character"]["guid"]
    attackers = set()
    for event in player.events(
        ("attack_started", "attack_stopped", "melee", "spell_damage"), since=time.time() - 8
    ):
        if event["target"] == own:
            if event["kind"] == "attack_stopped":
                attackers.discard(event["attacker"])
            else:
                attackers.add(event["attacker"])
    return next(
        (unit for unit in snapshot["nearby"] if unit["guid"] in attackers and unit.get("alive")),
        None,
    )


async def fight_enemy(player: PlayerAPI, enemy: dict) -> int:
    guid = int(enemy["guid"], 16)
    own = int(player.snapshot()["character"]["guid"], 16)
    if player.snapshot()["character"]["mana"] >= 55:
        await player.cast(SEAL_OF_RIGHTEOUSNESS)

    client = player._client
    judged = False
    async with asyncio.timeout(180):
        while True:
            snapshot = player.snapshot()
            character = snapshot["character"]
            assert character["alive"], character
            target = next(
                (unit for unit in snapshot["nearby"] if unit["guid"] == enemy["guid"]), None
            )
            assert target is not None, enemy
            if not target["alive"]:
                return guid
            if character["health"] < character["max_health"] * 0.47 and character["mana"] >= 35:
                await player.cast(HOLY_LIGHT, own)
            elif target["distance"] > 2.5:
                move = await player.move_to(*coordinates(target), max_yards=6)
                if move["result"] not in ("arrived", "partial", "interrupted"):
                    await asyncio.sleep(0.25)
                    continue
            else:
                await player.face(guid)
                if client.attacking != guid:
                    result = await player.attack(guid)
                    if result["result"] == "target_died":
                        return guid
                    if result["result"] != "started":
                        await asyncio.sleep(0.25)
                        continue
                if not judged and target["health"] <= 24:
                    await player.cast(JUDGEMENT, guid)
                    judged = True
            await asyncio.sleep(0.25)


async def clear_path(
    player: PlayerAPI, destination: tuple[float, float, float], *, stop_after: int | None = None
) -> list[int]:
    defeated = []
    async with asyncio.timeout(240):
        while True:
            snapshot = player.snapshot()
            character = snapshot["character"]
            assert character["alive"], character
            if enemy := engaged_enemy(player, snapshot):
                defeated.append(await fight_enemy(player, enemy))
                if defeated[-1] == stop_after:
                    return defeated
                continue
            if character["flags"] & IN_COMBAT:
                if character["health"] < character["max_health"] * 0.55 and character["mana"] >= 35:
                    await player.cast(HOLY_LIGHT, int(character["guid"], 16))
                await asyncio.sleep(0.25)
                continue
            if character["health"] < character["max_health"] * 0.85:
                if character["mana"] >= 85:
                    await player.cast(HOLY_LIGHT, int(character["guid"], 16))
                await asyncio.sleep(0.5)
                continue
            if character["mana"] < 105:
                await asyncio.sleep(0.5)
                continue

            # Short moves stop the script from running through several packs.
            move = await player.move_to(*destination, max_yards=10)
            if move["result"] == "arrived":
                return defeated
            if move["result"] != "interrupted":
                assert move.get("stopped") == "step_limit", move


async def recover_journal(player: PlayerAPI) -> dict:
    info = await player.quest_info(QUEST)
    assert info.get("title") == "The Stolen Journal", info
    objective = info["objectives"][0]
    assert objective["required_item_id"] == JOURNAL and objective["required_item_count"] == 1
    own = int(player.snapshot()["character"]["guid"], 16)
    for spell, target in ((DEVOTION_AURA, None), (BLESSING_OF_MIGHT, own)):
        result = await player.cast(spell, target)
        assert result["result"] == "launched", result
        await asyncio.sleep(1.5)

    inbound = await clear_path(player, CAVE_BEND)
    boss = await visible_creature(player, "Grik'nir the Cold")
    corpse = int(boss["guid"], 16)
    inbound += await clear_path(player, coordinates(boss), stop_after=corpse)
    assert any(defeated != corpse for defeated in inbound), "The approach did not exercise combat"
    if corpse not in inbound:
        corpse = await fight_enemy(player, boss)
    loot = await player.loot(corpse)
    assert loot["result"] == "opened", loot
    slot = next(item["slot"] for item in loot["items"] if item["item"] == JOURNAL)
    taken = await player.loot_item(slot)
    assert taken["result"] == "stored", taken
    await player.release_loot()

    outbound = await clear_path(player, CAVE_APPROACH)
    assert outbound, "The escape did not exercise combat"
    await clear_path(player, GRELIN)
    grelin = await visible_creature(player, "Grelin Whitebeard")
    guid = int(grelin["guid"], 16)
    turn_in = await player.complete_quest(guid, QUEST)
    assert turn_in.get("kind") == "offer_reward", turn_in
    reward = await player.choose_reward(guid, QUEST)
    assert reward["result"] == "rewarded", reward
    return reward


def test_equipped_paladin_completes_the_stolen_journal(world, db, gm, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(
            race="dwarf",
            class_="paladin",
            gender="female",
            before_login=lambda name: prepare_paladin(name, gm, db, eventually),
        )
        player = PlayerAPI(client)
        assert client.character.gender.name.lower() == "female"
        assert player.snapshot()["character"]["level"] == 5
        assert QUEST in player.snapshot()["quest_log"]
        assert {
            DEVOTION_AURA,
            HOLY_LIGHT,
            BLESSING_OF_MIGHT,
            SEAL_OF_RIGHTEOUSNESS,
            JUDGEMENT,
        }.issubset(player.events(("spellbook",))[-1]["spells"])
        for slot, entry in GEAR:
            assert client.inventory_view["equipment"][slot]["entry"] == entry
        reward = await recover_journal(player)
        assert reward["quest_id"] == QUEST and reward["experience_reward"] > 0
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.rewarded, c.xp FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest = %s",
            client.character.name,
            QUEST,
            check=lambda rows: (
                bool(rows)
                and rows[0]["rewarded"] == 1
                and rows[0]["xp"] >= reward["experience_reward"]
            ),
            before=saveall,
        )
        assert player.snapshot()["character"]["alive"]
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=480)

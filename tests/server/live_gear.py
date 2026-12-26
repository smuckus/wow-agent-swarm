"""Temporary combat gear for disposable live-server fixture characters."""

import asyncio
from types import SimpleNamespace

from wowswarm.evaluation.quest_skills import QuestSkills, active_attackers

MAGE_GEAR = (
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
MAGE_ARCANE_EXPLOSION = 10202  # Rank 6
MAGE_SPELLS = (MAGE_ARCANE_EXPLOSION, 1449)  # Arcane Explosion ranks 6 and 1


def prepare_kit(*, guid, name, gm, db, eventually, gear, spells, skills, skill_rank=200):
    """Install temporary gear and abilities on an offline disposable character."""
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
                "ON DUPLICATE KEY UPDATE active = 1, disabled = 0",
                [(guid, spell) for spell in spells],
            )
            cursor.executemany(
                "INSERT INTO character_skills (guid, skill, value, max) "
                "VALUES (%s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE value = VALUES(value), max = VALUES(max)",
                [(guid, skill, skill_rank, skill_rank) for skill in skills],
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise

    deliver_kit(guid=guid, name=name, gm=gm, db=db, eventually=eventually, gear=gear)


def deliver_kit(*, guid, name, gm, db, eventually, gear):
    """Deliver only to an offline disposable fixture with free destination slots."""
    for _slot, entry in gear:
        gm.execute(f'send items {name} "Profession combat kit" "Temporary gear" {entry}')
    wanted = {entry for _slot, entry in gear}
    rows = eventually(
        "characters",
        "SELECT mail_id, item_guid, item_id FROM mail_items WHERE receiver_guid = %s",
        guid,
        check=lambda current: wanted <= {int(row["item_id"]) for row in current},
        timeout=30.0,
    )
    available = {int(row["item_id"]): row for row in rows if int(row["item_id"]) in wanted}
    connection = db("characters")
    connection.begin()
    try:
        with connection.cursor() as cursor:
            for slot, entry in gear:
                mail = available[entry]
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


def prepare_mage_kit(*, guid, name, gm, db, eventually):
    prepare_kit(
        guid=guid,
        name=name,
        gm=gm,
        db=db,
        eventually=eventually,
        gear=MAGE_GEAR,
        spells=MAGE_SPELLS,
        skills=(136, 95),
    )


async def cast_arcane_explosion(player):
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


async def clear_mobs_with_mage(player, client, *, cycles: int = 20) -> None:
    """Clear nearby attackers with Arcane Explosion for tests that are not about combat."""
    if 1449 not in client.spells:
        await defend_with_known_spells(player)
        return
    for _ in range(cycles):
        character = player.snapshot(radius=20)["character"]
        if not character["in_combat"]:
            break
        await cast_arcane_explosion(player)
        await asyncio.sleep(0.4)
    assert await client.wait_until(
        lambda: not player.snapshot()["character"]["in_combat"],
        timeout=15,
    )


async def defend_with_known_spells(player) -> None:
    """Use the ordinary spellbook for the profession fixture without a mage kit."""
    skills = QuestSkills({})

    async def act(name, *args, **kwargs):
        return await getattr(player, name)(*args, **kwargs)

    async with asyncio.timeout(60):
        while True:
            snapshot = player.snapshot(radius=75)
            character = snapshot["character"]
            assert character["alive"], character
            if not character["in_combat"]:
                return
            attackers = active_attackers(snapshot)
            if not attackers:
                await asyncio.sleep(0.2)
                continue
            target = min(attackers, key=lambda unit: unit["distance"])
            result = await skills.fight(
                SimpleNamespace(
                    inputs={"target": target["guid"]},
                    snapshot=player.snapshot,
                    action=act,
                )
            )
            if result.status == "needs_replan":
                if result.reason == "interrupted":
                    await asyncio.sleep(0.25)
                    continue
                assert not player.snapshot()["character"]["in_combat"], result

"""Live coverage for every primary and secondary 1.12.1 profession."""

import asyncio
import contextlib
import math
import time

import pytest

from wowswarm.client.objects import F
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

SKINNING_TRAINER_SPELL = 8615
LEATHERWORKING_TRAINER_SPELL = 2155
SKINNING_SKILL = 393
LEATHERWORKING_SKILL = 165
SKINNING_KNIFE = 7005
MANGEY_WOLF_ENTRY = 525
LIGHT_LEATHER = 2318
RUINED_LEATHER_SCRAPS = 2934
LIGHT_LEATHER_RECIPE = 2881
LIGHT_ARMOR_KIT = 2152
TAILORING_TRAINER_SPELL = 3911
ENCHANTING_TRAINER_SPELL = 7414
TAILORING_SKILL = 197
ENCHANTING_SKILL = 333
LINEN_CLOTH = 2589
BOLT_OF_LINEN_CLOTH = 2963
BOLT_OF_LINEN_CLOTH_OUTPUT = 2996
GREEN_ROBE = 2572
COPPER_ROD = 6217
RUNED_COPPER_ROD_RECIPE = 7421
RUNED_COPPER_ROD = 6218
STRANGE_DUST = 10940
LESSER_MAGIC_ESSENCE = 10938
MINING_TRAINER_SPELL = 2581
MINING_SKILL = 186
MINING_PICK = 2901
COPPER_ORE = 2770
SMELT_COPPER = 2657
COPPER_BAR = 2840
FIND_MINERALS = 2580
BLACKSMITHING_TRAINER_SPELL = 2020
BLACKSMITHING_SKILL = 164
ROUGH_STONE = 2835
ROUGH_SHARPENING_STONE_RECIPE = 2660
ROUGH_SHARPENING_STONE = 2862
ENGINEERING_TRAINER_SPELL = 4039
ENGINEERING_SKILL = 202
ROUGH_BLASTING_POWDER_RECIPE = 3918
ROUGH_BLASTING_POWDER = 4357
FIRST_AID_TRAINER_SPELL = 3279
FIRST_AID_SKILL = 129
LINEN_BANDAGE_RECIPE = 3275
LINEN_BANDAGE = 1251
COOKING_TRAINER_SPELL = 2551
COOKING_SKILL = 185
STRINGY_WOLF_MEAT = 2672
CHARRED_WOLF_MEAT_RECIPE = 2538
CHARRED_WOLF_MEAT = 2679
FISHING_TRAINER_SPELL = 7733
FISHING_SKILL = 356
FISHING_POLE = 6256
THORNS_SPELL = 9910
UNIT_FLAG_IN_COMBAT = 0x00080000


def distance(left: dict, right: dict) -> float:
    return math.dist(
        (left["x"], left["y"], left.get("z", 0.0)),
        (right["x"], right["y"], right.get("z", 0.0)),
    )


def npc_position(query, name: str, map_id: int = 0) -> dict:
    rows = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = %s AND c.map = %s LIMIT 1",
        name,
        map_id,
    )
    if not rows:
        pytest.skip(f"missing NPC {name!r} on map {map_id}")
    return rows[0]


def trainer_price(query, trainer_name: str, spell_id: int) -> int:
    rows = query(
        "mangos",
        "SELECT nt.spellcost AS price FROM npc_trainer nt "
        "JOIN creature_template ct ON ct.entry = nt.entry "
        "WHERE ct.name = %s AND nt.spell = %s LIMIT 1",
        trainer_name,
        spell_id,
    )
    if not rows:
        pytest.skip(f"missing trainer offer {spell_id} for {trainer_name}")
    return int(rows[0]["price"])


def attach_items(
    name: str,
    guid: int,
    items: list[tuple[int, int]],
    *,
    query,
    db,
    gm,
    eventually,
) -> None:
    """Move GM-delivered items to an offline disposable test character."""
    before = {
        row["item_guid"]
        for row in query(
            "characters",
            "SELECT item_guid FROM mail_items WHERE receiver_guid = %s",
            guid,
        )
    }
    # VMaNGOS permits one item stack per GM mail.
    for entry, count in items:
        gm.execute(
            f'send items {name} "Profession test items" "Temporary test items" {entry}:{count}'
        )
    rows = eventually(
        "characters",
        "SELECT mail_id, item_guid, item_id FROM mail_items WHERE receiver_guid = %s",
        guid,
        check=lambda current: (
            len([r for r in current if r["item_guid"] not in before]) == len(items)
        ),
    )
    new_rows = [row for row in rows if row["item_guid"] not in before]
    remaining = list(items)
    assignments = []
    for row in new_rows:
        match = next(
            (
                index
                for index, (entry, _count) in enumerate(remaining)
                if entry == int(row["item_id"])
            ),
            None,
        )
        if match is None:
            raise AssertionError(f"unexpected granted item {row}")
        entry, count = remaining.pop(match)
        assignments.append((row, entry, count))
    assert not remaining, remaining

    used_slots = {
        int(row["slot"])
        for row in query(
            "characters",
            "SELECT slot FROM character_inventory WHERE guid = %s",
            guid,
        )
    }
    free_slots = [slot for slot in range(23, 39) if slot not in used_slots]
    assert len(free_slots) >= len(assignments)
    connection = db("characters")
    connection.begin()
    try:
        with connection.cursor() as cursor:
            mail_ids = set()
            for slot, (row, entry, _count) in zip(free_slots, assignments, strict=False):
                cursor.execute(
                    "UPDATE item_instance SET owner_guid = %s WHERE guid = %s",
                    (guid, row["item_guid"]),
                )
                cursor.execute(
                    "INSERT INTO character_inventory (guid, slot, item_guid, item_id) "
                    "VALUES (%s, %s, %s, %s)",
                    (guid, slot, row["item_guid"], entry),
                )
                mail_ids.add(int(row["mail_id"]))
            for mail_id in mail_ids:
                cursor.execute(
                    "DELETE FROM mail_items WHERE receiver_guid = %s AND mail_id = %s",
                    (guid, mail_id),
                )
                cursor.execute(
                    "DELETE FROM mail WHERE id = %s AND receiver_guid = %s",
                    (mail_id, guid),
                )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def trainer_setup(
    *,
    query,
    db,
    gm,
    eventually,
    settings,
    trainer_name: str,
    trainer_spell: int,
    items: list[tuple[int, int]] | None = None,
) -> dict:
    trainer = npc_position(query, trainer_name)
    cost = trainer_price(query, trainer_name, trainer_spell)
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    start = navigator.nearest(0, (trainer["x"] + 1.5, trainer["y"], trainer["z"]), search=(5, 5, 5))
    assert start is not None, f"no walkable space near {trainer_name}"

    def prepare(name: str) -> None:
        character = eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)[0]
        guid = int(character["guid"])
        query(
            "characters",
            "UPDATE characters SET level = 60, money = %s, health = 65535, "
            "power1 = 65535, map = 0, position_x = %s, position_y = %s, position_z = %s "
            "WHERE guid = %s",
            cost,
            start[0],
            start[1],
            start[2],
            guid,
        )
        if items:
            attach_items(
                name,
                guid,
                items,
                query=query,
                db=db,
                gm=gm,
                eventually=eventually,
            )

    return {"trainer": trainer, "cost": cost, "start": start, "prepare": prepare}


async def wait_object(
    player: PlayerAPI, name: str, *, kind: str, radius: float = 15.0, timeout: float = 15.0
) -> dict:
    async with asyncio.timeout(timeout):
        while True:
            match = next(
                (
                    item
                    for item in player.snapshot(radius=radius)["nearby"]
                    if item.get("type") == kind and item.get("name") == name
                ),
                None,
            )
            if match is not None:
                return match
            await asyncio.sleep(0.05)


async def wait_skill(player: PlayerAPI, skill_id: int, value: int) -> dict:
    async with asyncio.timeout(10):
        while True:
            skill = next(
                (row for row in player.professions() if row["id"] == skill_id),
                None,
            )
            if skill is not None and skill["value"] >= value:
                return skill
            await asyncio.sleep(0.05)


async def train(
    player: PlayerAPI,
    trainer_name: str,
    trainer_spell: int,
    skill_id: int,
    *,
    expected_cost: int,
) -> dict:
    trainer = await wait_object(player, trainer_name, kind="creature", radius=10)
    screen = await player.list_trainer(int(trainer["guid"], 16))
    assert screen["result"] == "opened", screen
    offer = next(row for row in screen["offers"] if row["offer"] == trainer_spell)
    assert offer["state"] == "available" and offer["price"] == expected_cost, offer
    result = await player.train_spell(int(trainer["guid"], 16), trainer_spell)
    assert result["result"] == "trained", result
    return await wait_skill(player, skill_id, 1)


async def assert_saved_inventory(
    *,
    eventually,
    saveall,
    guid: int,
    expected: dict[int, int],
    tracked: list[int] | None = None,
    timeout: float = 10.0,
) -> None:
    entries = sorted(set(expected) | set(tracked or ()))
    assert entries
    placeholders = ", ".join(["%s"] * len(entries))
    sql = (
        "SELECT ii.item_id, SUM(ii.count) AS count FROM character_inventory ci "
        "JOIN item_instance ii ON ii.guid = ci.item_guid "
        f"WHERE ci.guid = %s AND ii.item_id IN ({placeholders}) "
        "GROUP BY ii.item_id ORDER BY ii.item_id"
    )
    wanted = {entry: count for entry, count in expected.items() if count}
    rows = await asyncio.to_thread(
        eventually,
        "characters",
        sql,
        guid,
        *entries,
        check=lambda current: {int(row["item_id"]): int(row["count"]) for row in current} == wanted,
        timeout=timeout,
        before=saveall,
    )
    assert {int(row["item_id"]): int(row["count"]) for row in rows} == wanted


def in_combat(player: PlayerAPI) -> bool:
    character = player.snapshot()["character"]
    return bool(int(character.get("flags") or 0) & UNIT_FLAG_IN_COMBAT)


async def wait_out_of_combat(client, player: PlayerAPI, timeout: float = 15.0) -> None:
    assert await client.wait_until(lambda: not in_combat(player), timeout=timeout)


async def kill_visible_attacker(client, player: PlayerAPI, guid: int) -> bool:
    for _ in range(5):
        target = client.objects.get(guid)
        if target is None or target.fields.get(F.UNIT_HEALTH, 0) == 0:
            return True
        position = target.current_position()
        if position is not None:
            character = player.snapshot()["character"]
            current = character["position"]
            if (
                math.dist(
                    (current["x"], current["y"], current["z"]),
                    (position.x, position.y, position.z),
                )
                > 3.5
            ):
                moved = await player.move_to(position.x + 1.0, position.y, position.z)
                if moved["result"] not in {"arrived", "partial"}:
                    await asyncio.sleep(0.5)
                    continue
        await player.face(guid)
        started = await player.attack(guid)
        if started["result"] == "target_died":
            return True
        if started["result"] != "started":
            await asyncio.sleep(0.5)
            continue
        if await client.wait_until(
            lambda: (
                (obj := client.objects.get(guid)) is None or obj.fields.get(F.UNIT_HEALTH, 0) == 0
            ),
            timeout=25.0,
        ):
            return True
        await client.stop_attack()
    target = client.objects.get(guid)
    return target is None or target.fields.get(F.UNIT_HEALTH, 0) == 0


async def clear_combat(client, player: PlayerAPI) -> None:
    for guid in sorted(client.recent_attacker_guids(window_seconds=30)):
        target = client.objects.get(guid)
        if target is not None and target.fields.get(F.UNIT_HEALTH, 0) > 0:
            await kill_visible_attacker(client, player, guid)
    if in_combat(player):
        await wait_out_of_combat(client, player)


async def loot_gathered_node(
    client, player: PlayerAPI, node: int, gathered: dict, item_entry: int
) -> tuple[int, dict | None]:
    matching = [item for item in gathered["items"] if item.get("item") == item_entry]
    looted = sum(int(item["count"]) for item in matching)
    if not looted:
        await player.release_loot()
        return 0, gathered

    def item_count() -> int:
        return sum(
            int(item["count"])
            for item in player.snapshot()["inventory"]
            if item["entry"] == item_entry
        )

    before = item_count()
    expected = before + looted

    async def take_items(items: list[dict]) -> dict | None:
        for item in items:
            stored = await player.loot_item(item["slot"])
            if stored["result"] == "stored":
                continue
            if stored.get("reason") == "server_released":
                await asyncio.sleep(0.25)
                return stored
            raise AssertionError(stored)
        return None

    failure = await take_items(list(gathered["items"]))
    for _attempt in range(3):
        if failure is None:
            break
        if await client.wait_until(lambda expected=expected: item_count() >= expected, timeout=1):
            failure = None
            break
        await player.release_loot()
        reopened = await player.gather(node)
        if reopened["result"] != "opened":
            if reopened.get("reason") == "try_again":
                await asyncio.sleep(0.5)
                continue
            failure = reopened
            break
        extra = sum(
            int(item["count"]) for item in reopened["items"] if item.get("item") == item_entry
        )
        expected += extra
        failure = await take_items(list(reopened["items"]))
    await player.release_loot()
    if failure is not None or not await client.wait_until(
        lambda expected=expected: item_count() >= expected, timeout=5.0
    ):
        return 0, failure or gathered
    return expected - before, None


@contextlib.asynccontextmanager
async def sample_character(player: PlayerAPI, *, expected_map: int):
    stop = asyncio.Event()
    failure: BaseException | None = None
    samples: list[dict] = []

    def capture() -> dict:
        snapshot = player.snapshot(radius=10)
        character = snapshot["character"]
        assert character is not None and character["alive"], character
        assert character["health"] > 0 and character["map_id"] == expected_map, character
        inventory: dict[int, int] = {}
        for item in snapshot["inventory"]:
            entry = int(item["entry"])
            inventory[entry] = inventory.get(entry, 0) + int(item["count"])
        return {
            "health": character["health"],
            "map": character["map_id"],
            "money": character["money"],
            "position": character["position"],
            "in_combat": bool(int(character.get("flags") or 0) & 0x80000),
            "professions": len(snapshot["professions"]),
            "profession_values": {
                int(row["id"]): int(row["value"]) for row in snapshot["professions"]
            },
            "inventory": sum(inventory.values()),
            "inventory_entries": inventory,
            "tracked_resources": snapshot["tracked_resources"],
            "tracked_nodes": snapshot["tracked_nodes"],
        }

    async def monitor() -> None:
        nonlocal failure
        while not stop.is_set():
            try:
                samples.append(capture())
            except BaseException as exc:
                failure = exc
                stop.set()
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=0.25)

    task = asyncio.create_task(monitor())
    try:
        yield samples
    finally:
        stop.set()
        await task
    if failure is not None:
        raise failure
    samples.append(capture())
    assert samples and all(sample["health"] > 0 for sample in samples)
    assert {sample["map"] for sample in samples} == {expected_map}


@pytest.fixture
def skinning_leatherworking_setup(query, db, gm, eventually, settings):
    skin_trainer = npc_position(query, "Helene Peltskinner")
    leather_trainer = npc_position(query, "Adele Fielder")
    assert distance(skin_trainer, leather_trainer) < 10.0
    midpoint = {axis: (skin_trainer[axis] + leather_trainer[axis]) / 2 for axis in ("x", "y", "z")}
    costs = (
        trainer_price(query, "Helene Peltskinner", SKINNING_TRAINER_SPELL),
        trainer_price(query, "Adele Fielder", LEATHERWORKING_TRAINER_SPELL),
    )
    wolf_rows = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = 'Mangy Wolf' AND c.map = 0 LIMIT 40",
    )
    if not wolf_rows:
        pytest.skip("missing Mangy Wolf spawns")
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    floor = navigator.nearest(0, (midpoint["x"], midpoint["y"], midpoint["z"]), search=(8, 8, 8))
    assert floor is not None
    start = {"x": floor[0], "y": floor[1], "z": floor[2]}

    def prepare(name: str) -> None:
        character = eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)[0]
        guid = int(character["guid"])
        query(
            "characters",
            "UPDATE characters SET level = 60, money = %s, health = 65535, "
            "power1 = 65535, map = 0, position_x = %s, position_y = %s, position_z = %s "
            "WHERE guid = %s",
            sum(costs),
            start["x"],
            start["y"],
            start["z"],
            guid,
        )
        attach_items(
            name,
            guid,
            [(SKINNING_KNIFE, 1)],
            query=query,
            db=db,
            gm=gm,
            eventually=eventually,
        )

    return {
        "prepare": prepare,
        "costs": costs,
        "wolves": wolf_rows,
    }


def test_skinning_and_leatherworking_from_live_beast_corpses(
    world, query, eventually, saveall, skinning_leatherworking_setup
):
    costs = skinning_leatherworking_setup["costs"]
    wolf_candidates = list(skinning_leatherworking_setup["wolves"])

    async def scenario(new_client):
        client = await new_client(
            class_="warrior", before_login=skinning_leatherworking_setup["prepare"]
        )
        player = PlayerAPI(client)

        async with sample_character(player, expected_map=0) as samples:
            assert player.snapshot()["character"]["money"] == sum(costs)
            skinning = await train(
                player,
                "Helene Peltskinner",
                SKINNING_TRAINER_SPELL,
                SKINNING_SKILL,
                expected_cost=costs[0],
            )
            leatherworking = await train(
                player,
                "Adele Fielder",
                LEATHERWORKING_TRAINER_SPELL,
                LEATHERWORKING_SKILL,
                expected_cost=costs[1],
            )
            assert skinning["value"] == 1 and leatherworking["value"] == 1
            assert player.snapshot()["character"]["money"] == 0
            assert SKINNING_KNIFE in {item["entry"] for item in player.snapshot()["inventory"]}

            skinned = 0
            skinned_items: dict[int, int] = {}
            tried_wolves: set[int] = set()
            tried_points: set[tuple[float, float]] = set()
            while skinned < 3:
                nearby_wolves = [
                    row
                    for row in player.snapshot(radius=100)["nearby"]
                    if row.get("type") == "creature"
                    and row.get("entry") == MANGEY_WOLF_ENTRY
                    and row.get("alive")
                    and int(row["guid"], 16) not in tried_wolves
                ]
                if not nearby_wolves:
                    character = player.snapshot()["character"]
                    remaining = [
                        candidate
                        for candidate in wolf_candidates
                        if (round(candidate["x"], 1), round(candidate["y"], 1)) not in tried_points
                    ]
                    if not remaining:
                        pytest.fail("no live Mangy Wolf remained in the candidate spawns")
                    candidate = min(
                        remaining,
                        key=lambda point: math.hypot(
                            point["x"] - character["position"]["x"],
                            point["y"] - character["position"]["y"],
                        ),
                    )
                    tried_points.add((round(candidate["x"], 1), round(candidate["y"], 1)))
                    moved = await player.move_to(candidate["x"], candidate["y"], candidate["z"])
                    assert moved["result"] == "arrived", moved
                    continue
                wolf = nearby_wolves[0]
                wolf_guid = int(wolf["guid"], 16)
                target = client.objects.get(wolf_guid)
                assert target is not None and target.is_unit
                position = target.current_position()
                assert position is not None
                moved = await player.move_to(position.x, position.y, position.z)
                assert moved["result"] == "arrived", moved
                await player.face(wolf_guid)
                await client.target(wolf_guid)
                started = await player.attack(wolf_guid)
                assert started["result"] in {"started", "target_died"}, started
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    target = client.objects.get(wolf_guid)
                    if target is None or target.fields.get(F.UNIT_HEALTH, 0) == 0:
                        break
                    position = target.current_position()
                    if (
                        position is not None
                        and distance(
                            player.snapshot()["character"]["position"],
                            {"x": position.x, "y": position.y, "z": position.z},
                        )
                        > 3.5
                    ):
                        moved = await player.move_to(position.x, position.y, position.z)
                        assert moved["result"] == "arrived", moved
                    await player.face(wolf_guid)
                    if client.attacking != wolf_guid:
                        started = await player.attack(wolf_guid)
                        assert started["result"] in {"started", "target_died"}, started
                    await asyncio.sleep(0.2)
                else:
                    pytest.fail("Mangy Wolf did not die")
                if client.attacking == wolf_guid:
                    await client.stop_attack()

                corpse_loot = await player.loot(wolf_guid)
                assert corpse_loot["result"] == "opened", corpse_loot
                if corpse_loot.get("gold"):
                    assert (await player.loot_money())["result"] == "collected"
                for item in list(corpse_loot.get("items") or []):
                    taken = await player.loot_item(item["slot"])
                    assert taken["result"] == "stored", taken
                assert (await player.release_loot())["result"] == "closed"

                opened = None
                for _attempt in range(6):
                    opened = await player.skin(wolf_guid)
                    if opened["result"] == "opened":
                        break
                    assert opened.get("reason") == "try_again", opened
                    await asyncio.sleep(0.3)
                assert opened is not None and opened["result"] == "opened", opened
                assert opened["skill"] == "Skinning" and opened["items"], opened
                for item in list(opened["items"]):
                    entry = int(item["item"])
                    skinned_items[entry] = skinned_items.get(entry, 0) + int(item["count"])
                    taken = await player.loot_item(item["slot"])
                    assert taken["result"] == "stored", taken
                assert (await player.release_loot())["result"] == "closed"
                tried_wolves.add(wolf_guid)
                skinned += 1

            leather = skinned_items.get(LIGHT_LEATHER, 0)
            scraps = skinned_items.get(RUINED_LEATHER_SCRAPS, 0)
            assert leather + scraps >= 3, skinned_items
            if leather == 0:
                converted = await player.craft(LIGHT_LEATHER_RECIPE)
                assert converted["result"] == "crafted", converted
            kit = await player.craft(LIGHT_ARMOR_KIT)
            assert kit["result"] == "crafted", kit
            assert kit["outputs"][0]["item"] == 2304
            assert kit["skill_up"] is True
            assert kit["skill"]["after"] > kit["skill"]["before"]

            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT c.money, s.skill, s.value FROM characters c "
                "JOIN character_skills s ON s.guid = c.guid "
                "WHERE c.guid = %s AND s.skill IN (%s, %s)",
                client.guid,
                SKINNING_SKILL,
                LEATHERWORKING_SKILL,
                check=lambda rows: (
                    {row["skill"] for row in rows} == {SKINNING_SKILL, LEATHERWORKING_SKILL}
                ),
                before=saveall,
            )
            kit_rows = query(
                "characters",
                "SELECT ii.item_id, SUM(ii.count) AS count FROM character_inventory ci "
                "JOIN item_instance ii ON ii.guid = ci.item_guid "
                "WHERE ci.guid = %s AND ii.item_id = %s GROUP BY ii.item_id",
                client.guid,
                2304,
            )
            assert kit_rows == [{"item_id": 2304, "count": 1}]

        assert len(samples) >= 10
        assert any(sample["professions"] >= 2 for sample in samples)
        assert any(sample["inventory"] > 0 for sample in samples)
        return skinned_items

    summary = world(scenario, timeout=480.0)
    assert LIGHT_LEATHER in summary or RUINED_LEATHER_SCRAPS in summary


@pytest.fixture
def tailoring_enchanting_setup(query, db, gm, eventually, settings):
    tailor = npc_position(query, "Lawrence Schneider")
    enchanter = npc_position(query, "Betty Quin")
    costs = (
        trainer_price(query, "Lawrence Schneider", TAILORING_TRAINER_SPELL),
        trainer_price(query, "Betty Quin", ENCHANTING_TRAINER_SPELL),
    )
    start = {"x": tailor["x"] + 1.5, "y": tailor["y"], "z": tailor["z"]}
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    destination = navigator.nearest(
        0, (enchanter["x"] + 1.5, enchanter["y"], enchanter["z"]), search=(5, 5, 5)
    )
    assert destination is not None

    def prepare(name: str) -> None:
        character = eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)[0]
        guid = int(character["guid"])
        query(
            "characters",
            "UPDATE characters SET level = 60, money = %s, health = 65535, "
            "power1 = 65535, map = 0, position_x = %s, position_y = %s, position_z = %s "
            "WHERE guid = %s",
            sum(costs),
            start["x"],
            start["y"],
            start["z"],
            guid,
        )
        attach_items(
            name,
            guid,
            [
                (LINEN_CLOTH, 2),
                (GREEN_ROBE, 1),
                (COPPER_ROD, 1),
                (STRANGE_DUST, 1),
                (LESSER_MAGIC_ESSENCE, 1),
            ],
            query=query,
            db=db,
            gm=gm,
            eventually=eventually,
        )

    return {"prepare": prepare, "costs": costs, "enchanter": destination}


def test_tailoring_and_enchanting_craft_disenchant_and_rod(
    world, query, eventually, saveall, tailoring_enchanting_setup
):
    costs = tailoring_enchanting_setup["costs"]
    enchanter = tailoring_enchanting_setup["enchanter"]

    async def scenario(new_client):
        client = await new_client(
            class_="warrior", before_login=tailoring_enchanting_setup["prepare"]
        )
        player = PlayerAPI(client)

        def item_guid(entry: int) -> int:
            item = next(
                item for item in player.snapshot()["inventory"] if int(item["entry"]) == entry
            )
            return int(item["guid"], 16)

        def adjust_inventory(inventory: dict[int, int], entry: int, delta: int) -> None:
            inventory[entry] = inventory.get(entry, 0) + delta

        async with sample_character(player, expected_map=0) as samples:
            await train(
                player,
                "Lawrence Schneider",
                TAILORING_TRAINER_SPELL,
                TAILORING_SKILL,
                expected_cost=costs[0],
            )
            moved = await player.move_to(enchanter[0], enchanter[1], enchanter[2])
            assert moved["result"] == "arrived", moved
            await train(
                player,
                "Betty Quin",
                ENCHANTING_TRAINER_SPELL,
                ENCHANTING_SKILL,
                expected_cost=costs[1],
            )
            assert player.snapshot()["character"]["money"] == 0
            assert BOLT_OF_LINEN_CLOTH in client.spells
            assert RUNED_COPPER_ROD_RECIPE in client.spells
            assert await client.wait_until(
                lambda: client.spells.issuperset({BOLT_OF_LINEN_CLOTH, RUNED_COPPER_ROD_RECIPE}),
                timeout=5.0,
            )
            expected_inventory: dict[int, int] = {}
            for item in player.snapshot()["inventory"]:
                entry = int(item["entry"])
                expected_inventory[entry] = expected_inventory.get(entry, 0) + int(item["count"])

            bolt = await player.craft(BOLT_OF_LINEN_CLOTH)
            assert bolt["result"] == "crafted", bolt
            assert bolt["outputs"][0]["item"] == BOLT_OF_LINEN_CLOTH_OUTPUT
            assert bolt["skill_up"] is True
            adjust_inventory(expected_inventory, LINEN_CLOTH, -2)
            adjust_inventory(expected_inventory, BOLT_OF_LINEN_CLOTH_OUTPUT, 1)

            robe = item_guid(GREEN_ROBE)
            disenchant = await player.disenchant(robe)
            assert disenchant["result"] == "opened", disenchant
            assert disenchant["skill"] == "Enchanting"
            assert disenchant["items"], disenchant
            for item in list(disenchant["items"]):
                adjust_inventory(expected_inventory, int(item["item"]), int(item["count"]))
                taken = await player.loot_item(item["slot"])
                assert taken["result"] == "stored", taken
            adjust_inventory(expected_inventory, GREEN_ROBE, -1)
            assert (await player.release_loot())["result"] == "closed"
            assert await client.wait_until(
                lambda: all(
                    int(item["guid"], 16) != robe for item in player.snapshot()["inventory"]
                ),
                timeout=5.0,
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT ci.item_guid FROM character_inventory ci "
                "WHERE ci.guid = %s AND ci.item_guid = %s",
                client.guid,
                robe,
                check=lambda rows: rows == [],
                before=saveall,
            )

            rod = await player.craft(RUNED_COPPER_ROD_RECIPE)
            assert rod["result"] == "crafted", rod
            assert rod["outputs"][0]["item"] == RUNED_COPPER_ROD
            assert rod["skill_up"] is True
            adjust_inventory(expected_inventory, COPPER_ROD, -1)
            adjust_inventory(expected_inventory, STRANGE_DUST, -1)
            adjust_inventory(expected_inventory, LESSER_MAGIC_ESSENCE, -1)
            adjust_inventory(expected_inventory, RUNED_COPPER_ROD, 1)

            assert all(count >= 0 for count in expected_inventory.values()), expected_inventory
            await assert_saved_inventory(
                eventually=eventually,
                saveall=saveall,
                guid=client.guid,
                expected=expected_inventory,
                tracked=list(expected_inventory),
            )
            skill_rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT skill, value, max FROM character_skills "
                "WHERE guid = %s AND skill IN (%s, %s) ORDER BY skill",
                client.guid,
                TAILORING_SKILL,
                ENCHANTING_SKILL,
                check=lambda current: (
                    current
                    == [
                        {"skill": TAILORING_SKILL, "value": 2, "max": 75},
                        {"skill": ENCHANTING_SKILL, "value": 3, "max": 75},
                    ]
                ),
                before=saveall,
            )
            assert skill_rows == [
                {"skill": TAILORING_SKILL, "value": 2, "max": 75},
                {"skill": ENCHANTING_SKILL, "value": 3, "max": 75},
            ]

        assert len(samples) >= 20
        assert any(sample["professions"] == 2 for sample in samples)
        assert all(sample["health"] > 0 for sample in samples)

    world(scenario, timeout=180.0)


@pytest.fixture
def fishing_setup(query, db, gm, eventually, settings):
    return trainer_setup(
        query=query,
        db=db,
        gm=gm,
        eventually=eventually,
        settings=settings,
        trainer_name="Lee Brown",
        trainer_spell=FISHING_TRAINER_SPELL,
        items=[(FISHING_POLE, 1)],
    )


def test_fishing_equips_a_pole_and_catches_a_fish(world, eventually, saveall, fishing_setup):
    cost = fishing_setup["cost"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=fishing_setup["prepare"])
        player = PlayerAPI(client)

        async with sample_character(player, expected_map=0) as samples:
            skill = await train(
                player,
                "Lee Brown",
                FISHING_TRAINER_SPELL,
                FISHING_SKILL,
                expected_cost=cost,
            )
            assert skill["value"] == 1
            assert player.snapshot()["character"]["money"] == 0
            assert await client.wait_until(lambda: 7620 in client.spells, timeout=5.0)

            pole = next(
                item for item in player.snapshot()["inventory"] if item["entry"] == FISHING_POLE
            )
            equipped = await player.equip_item(int(pole["guid"], 16))
            assert equipped["result"] == "equipped", equipped
            assert equipped["slot_name"] == "main_hand"

            # Lee Brown faces the Goldshire pond; this heading puts the bobber
            # over open water where the server can generate a catch.
            turned = await player.turn(4.43314)
            assert turned["result"] == "turned", turned
            await asyncio.sleep(0.25)

            attempts = []
            caught = None
            for _attempt in range(5):
                result = await player.fish(timeout=45.0)
                attempts.append(result)
                if result["result"] == "opened":
                    caught = result
                    break
                assert result.get("reason") in {"fish_escaped", "fish_not_hooked"}, result
                await asyncio.sleep(0.5)
            assert caught is not None, attempts
            assert caught["skill"] == "Fishing" and caught["items"], caught

            caught_counts: dict[int, int] = {}
            for item in caught["items"]:
                entry = int(item["item"])
                caught_counts[entry] = caught_counts.get(entry, 0) + int(item["count"])
                taken = await player.loot_item(item["slot"])
                assert taken["result"] == "stored", taken
            assert (await player.release_loot())["result"] == "closed"
            after_skill = await wait_skill(player, FISHING_SKILL, 2)
            assert after_skill["value"] > skill["value"]

            expected = {FISHING_POLE: 1, **caught_counts}
            await assert_saved_inventory(
                eventually=eventually,
                saveall=saveall,
                guid=client.guid,
                expected=expected,
            )
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT skill, value, max FROM character_skills WHERE guid = %s AND skill = %s",
                client.guid,
                FISHING_SKILL,
                check=lambda current: (
                    current == [{"skill": FISHING_SKILL, "value": after_skill["value"], "max": 75}]
                ),
                before=saveall,
            )
            assert rows == [{"skill": FISHING_SKILL, "value": after_skill["value"], "max": 75}]

        assert len(samples) >= 10
        assert samples[0]["money"] == cost and samples[0]["professions"] == 0
        assert samples[-1]["money"] == 0
        assert samples[-1]["profession_values"][FISHING_SKILL] >= 2
        assert all(sample["health"] > 0 for sample in samples)
        assert any(sample["position"]["o"] == round(4.43314, 3) for sample in samples)

    world(scenario, timeout=300.0)


@pytest.fixture
def blacksmithing_setup(query, db, gm, eventually, settings):
    return trainer_setup(
        query=query,
        db=db,
        gm=gm,
        eventually=eventually,
        settings=settings,
        trainer_name="Dane Lindgren",
        trainer_spell=BLACKSMITHING_TRAINER_SPELL,
        items=[(ROUGH_STONE, 1)],
    )


def test_blacksmithing_crafts_a_rough_sharpening_stone(
    world, eventually, saveall, blacksmithing_setup
):
    cost = blacksmithing_setup["cost"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=blacksmithing_setup["prepare"])
        player = PlayerAPI(client)

        async with sample_character(player, expected_map=0) as samples:
            skill = await train(
                player,
                "Dane Lindgren",
                BLACKSMITHING_TRAINER_SPELL,
                BLACKSMITHING_SKILL,
                expected_cost=cost,
            )
            assert skill["value"] == 1
            assert player.snapshot()["character"]["money"] == 0
            assert await client.wait_until(
                lambda: ROUGH_SHARPENING_STONE_RECIPE in client.spells, timeout=5.0
            )
            recipe = player.recipe(ROUGH_SHARPENING_STONE_RECIPE)
            assert recipe is not None and recipe["can_craft"] is True, recipe

            crafted = await player.craft(ROUGH_SHARPENING_STONE_RECIPE)
            assert crafted["result"] == "crafted", crafted
            assert crafted["outputs"][0]["item"] == ROUGH_SHARPENING_STONE
            assert crafted["skill_up"] is True

            await assert_saved_inventory(
                eventually=eventually,
                saveall=saveall,
                guid=client.guid,
                expected={ROUGH_STONE: 0, ROUGH_SHARPENING_STONE: 1},
            )
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT skill, value, max FROM character_skills WHERE guid = %s AND skill = %s",
                client.guid,
                BLACKSMITHING_SKILL,
                check=lambda current: (
                    current == [{"skill": BLACKSMITHING_SKILL, "value": 2, "max": 75}]
                ),
                before=saveall,
            )
            assert rows == [{"skill": BLACKSMITHING_SKILL, "value": 2, "max": 75}]

        assert len(samples) >= 4
        assert samples[0]["money"] == cost and samples[0]["professions"] == 0
        assert samples[-1]["money"] == 0
        assert samples[-1]["profession_values"][BLACKSMITHING_SKILL] >= 2
        assert samples[-1]["inventory_entries"].get(ROUGH_SHARPENING_STONE) == 1
        assert ROUGH_STONE not in samples[-1]["inventory_entries"]
        assert all(sample["health"] > 0 for sample in samples)

    world(scenario, timeout=120.0)


@pytest.fixture
def engineering_setup(query, db, gm, eventually, settings):
    return trainer_setup(
        query=query,
        db=db,
        gm=gm,
        eventually=eventually,
        settings=settings,
        trainer_name="Sprite Jumpsprocket",
        trainer_spell=ENGINEERING_TRAINER_SPELL,
        items=[(ROUGH_STONE, 1)],
    )


def test_engineering_makes_rough_blasting_powder(world, eventually, saveall, engineering_setup):
    cost = engineering_setup["cost"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=engineering_setup["prepare"])
        player = PlayerAPI(client)

        async with sample_character(player, expected_map=0) as samples:
            skill = await train(
                player,
                "Sprite Jumpsprocket",
                ENGINEERING_TRAINER_SPELL,
                ENGINEERING_SKILL,
                expected_cost=cost,
            )
            assert skill["value"] == 1
            assert player.snapshot()["character"]["money"] == 0
            assert await client.wait_until(
                lambda: ROUGH_BLASTING_POWDER_RECIPE in client.spells, timeout=5.0
            )
            recipe = player.recipe(ROUGH_BLASTING_POWDER_RECIPE)
            assert recipe is not None and recipe["can_craft"] is True, recipe

            crafted = await player.craft(ROUGH_BLASTING_POWDER_RECIPE)
            assert crafted["result"] == "crafted", crafted
            assert crafted["outputs"][0]["item"] == ROUGH_BLASTING_POWDER
            assert crafted["skill_up"] is True

            await assert_saved_inventory(
                eventually=eventually,
                saveall=saveall,
                guid=client.guid,
                expected={ROUGH_STONE: 0, ROUGH_BLASTING_POWDER: 1},
            )
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT skill, value, max FROM character_skills WHERE guid = %s AND skill = %s",
                client.guid,
                ENGINEERING_SKILL,
                check=lambda current: (
                    current == [{"skill": ENGINEERING_SKILL, "value": 2, "max": 75}]
                ),
                before=saveall,
            )
            assert rows == [{"skill": ENGINEERING_SKILL, "value": 2, "max": 75}]

        assert len(samples) >= 4
        assert samples[0]["money"] == cost and samples[0]["professions"] == 0
        assert samples[-1]["money"] == 0
        assert samples[-1]["profession_values"][ENGINEERING_SKILL] >= 2
        assert samples[-1]["inventory_entries"].get(ROUGH_BLASTING_POWDER) == 1
        assert ROUGH_STONE not in samples[-1]["inventory_entries"]
        assert all(sample["health"] > 0 for sample in samples)

    world(scenario, timeout=120.0)


@pytest.fixture
def first_aid_setup(query, db, gm, eventually, settings):
    return trainer_setup(
        query=query,
        db=db,
        gm=gm,
        eventually=eventually,
        settings=settings,
        trainer_name="Shaina Fuller",
        trainer_spell=FIRST_AID_TRAINER_SPELL,
        items=[(LINEN_CLOTH, 1)],
    )


def test_first_aid_makes_a_linen_bandage(world, eventually, saveall, first_aid_setup):
    cost = first_aid_setup["cost"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=first_aid_setup["prepare"])
        player = PlayerAPI(client)

        async with sample_character(player, expected_map=0) as samples:
            skill = await train(
                player,
                "Shaina Fuller",
                FIRST_AID_TRAINER_SPELL,
                FIRST_AID_SKILL,
                expected_cost=cost,
            )
            assert skill["value"] == 1
            assert player.snapshot()["character"]["money"] == 0
            assert await client.wait_until(
                lambda: LINEN_BANDAGE_RECIPE in client.spells, timeout=5.0
            )

            crafted = await player.craft(LINEN_BANDAGE_RECIPE)
            assert crafted["result"] == "crafted", crafted
            assert crafted["outputs"][0]["item"] == LINEN_BANDAGE
            assert crafted["skill_up"] is True

            await assert_saved_inventory(
                eventually=eventually,
                saveall=saveall,
                guid=client.guid,
                expected={LINEN_CLOTH: 0, LINEN_BANDAGE: 1},
            )
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT skill, value, max FROM character_skills WHERE guid = %s AND skill = %s",
                client.guid,
                FIRST_AID_SKILL,
                check=lambda current: (
                    current == [{"skill": FIRST_AID_SKILL, "value": 2, "max": 75}]
                ),
                before=saveall,
            )
            assert rows == [{"skill": FIRST_AID_SKILL, "value": 2, "max": 75}]

        assert len(samples) >= 4
        assert samples[0]["money"] == cost and samples[0]["professions"] == 0
        assert samples[-1]["money"] == 0
        assert samples[-1]["profession_values"][FIRST_AID_SKILL] >= 2
        assert samples[-1]["inventory_entries"].get(LINEN_BANDAGE) == 1
        assert LINEN_CLOTH not in samples[-1]["inventory_entries"]
        assert all(sample["health"] > 0 for sample in samples)

    world(scenario, timeout=120.0)


@pytest.fixture
def cooking_setup(query, db, gm, eventually, settings):
    setup = trainer_setup(
        query=query,
        db=db,
        gm=gm,
        eventually=eventually,
        settings=settings,
        trainer_name="Stephen Ryback",
        trainer_spell=COOKING_TRAINER_SPELL,
        items=[(STRINGY_WOLF_MEAT, 1)],
    )
    trainer = setup["trainer"]
    campfires = query(
        "mangos",
        "SELECT g.guid, g.position_x AS x, g.position_y AS y, g.position_z AS z "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE g.map = 0 AND t.name = 'Campfire' "
        "AND g.position_x BETWEEN %s AND %s AND g.position_y BETWEEN %s AND %s",
        trainer["x"] - 25,
        trainer["x"] + 25,
        trainer["y"] - 25,
        trainer["y"] + 25,
    )
    assert campfires, "missing campfire near the Stormwind cooking trainer"
    campfire = min(campfires, key=lambda row: distance(row, trainer))
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    spot = navigator.nearest(
        0, (campfire["x"] + 1.5, campfire["y"], campfire["z"]), search=(5, 5, 5)
    )
    assert spot is not None
    setup["campfire"] = campfire
    setup["campfire_spot"] = spot
    return setup


def test_cooking_makes_charred_wolf_meat_at_a_campfire(world, eventually, saveall, cooking_setup):
    cost = cooking_setup["cost"]
    campfire = cooking_setup["campfire"]
    spot = cooking_setup["campfire_spot"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=cooking_setup["prepare"])
        player = PlayerAPI(client)

        async with sample_character(player, expected_map=0) as samples:
            skill = await train(
                player,
                "Stephen Ryback",
                COOKING_TRAINER_SPELL,
                COOKING_SKILL,
                expected_cost=cost,
            )
            assert skill["value"] == 1
            assert player.snapshot()["character"]["money"] == 0
            moved = await player.move_to(*spot)
            assert moved["result"] == "arrived", moved
            fire = await wait_object(player, "Campfire", kind="gameobject", radius=10)
            assert distance(fire["position"], campfire) < 3.0
            assert await client.wait_until(
                lambda: CHARRED_WOLF_MEAT_RECIPE in client.spells, timeout=5.0
            )

            crafted = await player.craft(CHARRED_WOLF_MEAT_RECIPE)
            assert crafted["result"] == "crafted", crafted
            assert crafted["outputs"][0]["item"] == CHARRED_WOLF_MEAT
            assert crafted["skill_up"] is True

            await assert_saved_inventory(
                eventually=eventually,
                saveall=saveall,
                guid=client.guid,
                expected={STRINGY_WOLF_MEAT: 0, CHARRED_WOLF_MEAT: 1},
            )
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT skill, value, max FROM character_skills WHERE guid = %s AND skill = %s",
                client.guid,
                COOKING_SKILL,
                check=lambda current: current == [{"skill": COOKING_SKILL, "value": 2, "max": 75}],
                before=saveall,
            )
            assert rows == [{"skill": COOKING_SKILL, "value": 2, "max": 75}]

        assert len(samples) >= 4
        assert samples[0]["money"] == cost and samples[0]["professions"] == 0
        assert samples[-1]["money"] == 0
        assert samples[-1]["profession_values"][COOKING_SKILL] >= 2
        assert samples[-1]["inventory_entries"].get(CHARRED_WOLF_MEAT) == 1
        assert STRINGY_WOLF_MEAT not in samples[-1]["inventory_entries"]
        assert any(distance(sample["position"], campfire) < 4.0 for sample in samples)
        assert all(sample["health"] > 0 for sample in samples)

    world(scenario, timeout=180.0)


@pytest.fixture
def mining_setup(query, db, gm, eventually, settings):
    setup = trainer_setup(
        query=query,
        db=db,
        gm=gm,
        eventually=eventually,
        settings=settings,
        trainer_name="Matt Johnson",
        trainer_spell=MINING_TRAINER_SPELL,
        items=[(MINING_PICK, 1)],
    )
    trainer = setup["trainer"]
    copper = query(
        "mangos",
        "SELECT g.guid, g.position_x AS x, g.position_y AS y, g.position_z AS z "
        "FROM pool_gameobject pg "
        "JOIN pool_template pt ON pt.entry = pg.pool_entry "
        "JOIN gameobject g ON g.guid = pg.guid "
        "WHERE g.map = 0 AND pt.description = %s",
        "Copper Veins - Duskwood (Master Pool)",
    )
    assert copper, "missing Duskwood copper vein pool"
    forges = query(
        "mangos",
        "SELECT g.guid, g.position_x AS x, g.position_y AS y, g.position_z AS z "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE g.map = 0 AND t.name = 'Forge'",
    )
    assert forges, "missing Sentinel Hill forge"
    forge = min(forges, key=lambda row: distance(row, trainer))
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    forge_spot = navigator.nearest(0, (forge["x"] + 1.5, forge["y"], forge["z"]), search=(5, 5, 5))
    assert forge_spot is not None

    def prepare_caster(name: str) -> None:
        character = eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)[0]
        guid = int(character["guid"])
        start = setup["start"]
        query(
            "characters",
            "UPDATE characters SET level = 60, money = 0, health = 65535, "
            "power1 = 65535, map = 0, position_x = %s, position_y = %s, position_z = %s "
            "WHERE guid = %s",
            start[0] + 2.0,
            start[1],
            start[2],
            guid,
        )
        query(
            "characters",
            "INSERT INTO character_spell (guid, spell) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE active = 1, disabled = 0",
            guid,
            THORNS_SPELL,
        )

    setup.update(
        copper=copper,
        forge=forge,
        forge_spot=forge_spot,
        prepare_caster=prepare_caster,
    )
    return setup


def test_mining_tracks_gathers_smelts_and_verifies_find_minerals(
    world, eventually, saveall, mining_setup
):
    cost = mining_setup["cost"]
    forge = mining_setup["forge"]
    copper = list(mining_setup["copper"])

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=mining_setup["prepare"])
        player = PlayerAPI(client)
        caster_client = await new_client(
            name="Thornbuddy",
            race="night_elf",
            class_="druid",
            before_login=mining_setup["prepare_caster"],
        )
        caster = PlayerAPI(caster_client)
        assert await caster_client.wait_until(
            lambda: caster_client.objects.get(client.guid) is not None,
            timeout=10.0,
        )
        thorns = await caster.cast(THORNS_SPELL, client.guid)
        assert thorns["result"] in {"started", "launched"}, thorns
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT spell FROM character_aura WHERE guid = %s AND spell = %s",
            client.guid,
            THORNS_SPELL,
            check=lambda rows: len(rows) == 1,
            before=saveall,
        )

        async with sample_character(player, expected_map=0) as samples:
            skill = await train(
                player,
                "Matt Johnson",
                MINING_TRAINER_SPELL,
                MINING_SKILL,
                expected_cost=cost,
            )
            assert skill["value"] == 1
            assert player.snapshot()["character"]["money"] == 0
            assert MINING_PICK in {int(item["entry"]) for item in player.snapshot()["inventory"]}
            assert await client.wait_until(
                lambda: {FIND_MINERALS, SMELT_COPPER}.issubset(client.spells), timeout=5.0
            )
            assert player.snapshot()["tracked_resources"] == {
                "mask": 0,
                "herbs": False,
                "minerals": False,
            }
            tracking = await player.track(MINING_SKILL)
            assert tracking == {
                "result": "tracking",
                "skill_id": MINING_SKILL,
                "skill": "Mining",
                "spell": FIND_MINERALS,
                "tracked_resources": {"mask": 4, "herbs": False, "minerals": True},
            }
            assert player.snapshot()["tracked_resources"] == {
                "mask": 4,
                "herbs": False,
                "minerals": True,
            }
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT spell FROM character_aura WHERE guid = %s AND spell = %s",
                client.guid,
                FIND_MINERALS,
                check=lambda rows: len(rows) == 1,
                before=saveall,
            )

            tried_points: set[tuple[float, float]] = set()
            tried_nodes: set[str] = set()
            gather_failures: list = []
            ore_count = 0
            mined_taps = 0
            tap_history: list[str] = []
            while mined_taps < 2:
                observed = [
                    item
                    for item in player.tracked_nodes(100)
                    if item.get("name") == "Copper Vein"
                    and item.get("tracked_resource") == "minerals"
                    and item.get("guid") not in tried_nodes
                ]
                if not observed:
                    character = player.snapshot()["character"]
                    position = character["position"]
                    remaining = [
                        point
                        for point in copper
                        if (round(point["x"], 1), round(point["y"], 1)) not in tried_points
                    ]
                    if not remaining:
                        pytest.fail(f"no active Duskwood copper vein found: {gather_failures}")
                    candidate = min(
                        remaining,
                        key=lambda point: math.hypot(
                            point["x"] - position["x"], point["y"] - position["y"]
                        ),
                    )
                    tried_points.add((round(candidate["x"], 1), round(candidate["y"], 1)))
                    moved = await player.move_to(
                        candidate["x"] + 1.5, candidate["y"], candidate["z"]
                    )
                    if moved["result"] not in {"arrived", "partial"}:
                        gather_failures.append((candidate, moved))
                    await asyncio.sleep(0.75)
                    continue

                observed.sort(key=lambda item: item.get("distance", math.inf))
                for candidate in observed:
                    node_name = candidate["guid"]
                    node_position = candidate["position"]
                    tried_nodes.add(node_name)
                    node = int(node_name, 16)
                    moved = await player.move_to(
                        node_position["x"] + 1.5,
                        node_position["y"],
                        node_position["z"],
                    )
                    if moved["result"] not in {"arrived", "partial"}:
                        gather_failures.append((candidate, moved))
                        continue
                    await asyncio.sleep(0.75)
                    # A mineral vein has multiple successful opens before it
                    # depletes. Keep tapping the same node until the server
                    # removes it, requiring at least two taps on one vein.
                    for tap in range(5):
                        if tap > 0:
                            await asyncio.sleep(0.75)
                            if node_name not in {item["guid"] for item in player.tracked_nodes(15)}:
                                break
                        gathered = None
                        for _attempt in range(10):
                            if in_combat(player):
                                await clear_combat(client, player)
                            gathered = await player.gather(node)
                            if gathered["result"] == "opened":
                                break
                            reason = gathered.get("reason")
                            if reason == "try_again":
                                await asyncio.sleep(0.4)
                                continue
                            if reason in {
                                "affecting_combat",
                                "interrupted",
                                "interrupted_combat",
                            }:
                                await clear_combat(client, player)
                                moved = await player.move_to(
                                    node_position["x"] + 1.5,
                                    node_position["y"],
                                    node_position["z"],
                                )
                                if moved["result"] not in {"arrived", "partial"}:
                                    break
                                await asyncio.sleep(0.5)
                                continue
                            if reason == "node_out_of_range":
                                moved = await player.move_to(
                                    node_position["x"] + 1.5,
                                    node_position["y"],
                                    node_position["z"],
                                )
                                if moved["result"] in {"arrived", "partial"}:
                                    await asyncio.sleep(0.5)
                                    continue
                            break
                        if gathered is None or gathered["result"] != "opened":
                            if tap == 0:
                                gather_failures.append((candidate, gathered))
                            break
                        current = player.snapshot()["character"]["position"]
                        heading = (
                            math.atan2(
                                node_position["y"] - current["y"],
                                node_position["x"] - current["x"],
                            )
                            % math.tau
                        )
                        facing_error = abs((heading - current["o"] + math.pi) % math.tau - math.pi)
                        assert facing_error < 0.15, (heading, current, facing_error)
                        tapped_ore, loot_error = await loot_gathered_node(
                            client, player, node, gathered, COPPER_ORE
                        )
                        if not tapped_ore:
                            gather_failures.append((candidate, loot_error))
                            break
                        ore_count += tapped_ore
                        mined_taps += 1
                        tap_history.append(node_name)
                    if mined_taps >= 2:
                        break

            gathering_skill = next(row for row in player.professions() if row["id"] == MINING_SKILL)
            assert gathering_skill["value"] > skill["value"]
            assert mined_taps >= 2 and len(tap_history) == mined_taps
            assert max(tap_history.count(guid) for guid in set(tap_history)) >= 2

            for _attempt in range(5):
                if in_combat(player):
                    await clear_combat(client, player)
                moved = await player.move_to(*mining_setup["forge_spot"])
                if moved["result"] == "arrived":
                    break
                if moved.get("result") != "interrupted":
                    await clear_combat(client, player)
            else:
                pytest.fail(f"could not return to Sentinel Hill forge: {moved}")
            furnace = await wait_object(player, "Forge", kind="gameobject", radius=10)
            assert distance(furnace["position"], forge) < 3.0
            recipe = player.recipe(SMELT_COPPER)
            assert recipe is not None and recipe["can_craft"] is True, recipe
            smelted = await player.craft(SMELT_COPPER)
            assert smelted["result"] == "crafted", smelted
            assert smelted["outputs"][0]["item"] == COPPER_BAR
            assert smelted["skill_up"] is True
            final_skill = smelted["skill"]["after"]
            remaining_ore = ore_count - 1

            await assert_saved_inventory(
                eventually=eventually,
                saveall=saveall,
                guid=client.guid,
                expected={MINING_PICK: 1, COPPER_ORE: remaining_ore, COPPER_BAR: 1},
            )
            rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT skill, value, max FROM character_skills WHERE guid = %s AND skill = %s",
                client.guid,
                MINING_SKILL,
                check=lambda current: (
                    current == [{"skill": MINING_SKILL, "value": final_skill, "max": 75}]
                ),
                before=saveall,
            )
            assert rows == [{"skill": MINING_SKILL, "value": final_skill, "max": 75}]
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT spell FROM character_aura WHERE guid = %s AND spell IN (%s, %s) "
                "ORDER BY spell",
                client.guid,
                THORNS_SPELL,
                FIND_MINERALS,
                check=lambda current: (
                    {row["spell"] for row in current} == {THORNS_SPELL, FIND_MINERALS}
                ),
                before=saveall,
            )

        assert len(samples) >= 20
        assert samples[0]["money"] == cost and samples[0]["professions"] == 0
        assert samples[-1]["money"] == 0
        assert samples[-1]["profession_values"][MINING_SKILL] >= 3
        assert samples[-1]["inventory_entries"].get(MINING_PICK) == 1
        assert samples[-1]["inventory_entries"].get(COPPER_BAR) == 1
        assert samples[-1]["inventory_entries"].get(COPPER_ORE, 0) == ore_count - 1
        assert any(sample["tracked_resources"]["minerals"] for sample in samples)
        assert samples[-1]["tracked_resources"]["minerals"] is True
        assert any(sample["tracked_nodes"] for sample in samples)
        assert all(sample["health"] > 0 for sample in samples)

    world(scenario, timeout=600.0)

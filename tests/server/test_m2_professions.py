"""Learn professions, gather herbs and craft a potion through the player API."""

import asyncio
import math
import os
import time

import pytest

from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

HERBALISM_SKILL = 182
ALCHEMY_SKILL = 171
HERB_GATHERING = 2366
ALCHEMY = 2259
MINOR_HEALING_POTION = 2330
SILVERLEAF = 765
PEACEBLOOM = 2447
EMPTY_VIAL = 3371
MINOR_HEALING_POTION_ITEM = 118
INTERRUPT_REASONS = {"interrupted", "interrupted_combat"}
UNIT_FLAG_IN_COMBAT = 0x00080000
ELWYNN_HOSTILE_FACTIONS = frozenset({17, 22, 25, 32, 38, 189})
HERB_SEARCH_RADIUS = 110.0
HERB_COVER_RADIUS = 80.0
THORNS_SPELL = 9910  # Rank 6, the highest 1.12.1 Druid Thorns rank.

TRAINERS = (
    ("Herbalist Pomeroy", "Apprentice Herbalist", HERBALISM_SKILL),
    ("Alchemist Mallory", "Apprentice Alchemist", ALCHEMY_SKILL),
)


def distance(a: dict, b: dict) -> float:
    return math.dist(
        (a["x"], a["y"], a.get("z", 0.0)),
        (b["x"], b["y"], b.get("z", 0.0)),
    )


@pytest.fixture
def profession_setup(query, eventually, settings):
    trainers = {}
    for name, _offer_name, _skill in TRAINERS:
        rows = query(
            "mangos",
            "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
            "FROM creature c JOIN creature_template t ON t.entry = c.id "
            "WHERE t.name = %s AND c.map = 0 LIMIT 1",
            name,
        )
        if not rows:
            pytest.skip(f"missing profession trainer {name!r}")
        trainers[name] = rows[0]

    midpoint = {
        axis: sum(row[axis] for row in trainers.values()) / len(trainers)
        for axis in ("x", "y", "z")
    }
    for name, row in trainers.items():
        assert distance(midpoint, row) < 5.0, (name, midpoint, row)

    vendor_rows = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = 'Tharynn Bouden' AND c.map = 0 LIMIT 1",
    )
    if not vendor_rows:
        pytest.skip("missing Empty Vial vendor Tharynn Bouden")
    vendor = vendor_rows[0]

    training_costs = []
    for _name, _offer_name, skill_id in TRAINERS:
        # Read the exact server price for the profession spell; the live client
        # still observes the offer before spending any coin.
        trainer_name = next(
            name for name, _offer, listed_skill in TRAINERS if listed_skill == skill_id
        )
        profession_spell = 2372 if skill_id == HERBALISM_SKILL else 2275
        rows = query(
            "mangos",
            "SELECT nt.spellcost AS price FROM npc_trainer nt "
            "JOIN creature_template ct ON ct.entry = nt.entry "
            "WHERE ct.name = %s AND nt.spell = %s LIMIT 1",
            trainer_name,
            profession_spell,
        )
        if not rows:
            pytest.skip(f"missing trainer price for {trainer_name!r}")
        training_costs.append(int(rows[0]["price"]))

    vial_rows = query(
        "mangos",
        "SELECT buy_price AS price FROM item_template WHERE entry = %s LIMIT 1",
        EMPTY_VIAL,
    )
    if not vial_rows:
        pytest.skip("Empty Vial item is missing")
    vial_price = int(vial_rows[0]["price"])
    funds = sum(training_costs) + vial_price
    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")

    herb_rows = query(
        "mangos",
        "SELECT g.guid, g.position_x AS x, g.position_y AS y, g.position_z AS z, t.name "
        "FROM pool_gameobject pg "
        "JOIN pool_template pt ON pt.entry = pg.pool_entry "
        "JOIN gameobject g ON g.guid = pg.guid "
        "JOIN gameobject_template t ON t.entry = g.id "
        "WHERE g.map = 0 AND t.type = 3 AND t.name IN ('Silverleaf', 'Peacebloom') "
        "AND pt.description LIKE %s",
        "%Elwynn Forest%",
    )
    if {row["name"] for row in herb_rows} != {"Silverleaf", "Peacebloom"}:
        pytest.skip("missing Elwynn herb spawn data")

    # The server activates a pooled subset of Elwynn herb spawn points. Keep
    # every point and walk them in nearest-first order at runtime; inactive
    # pooled spawns are not visible and are skipped immediately.
    herb_candidates = {}
    for name in ("Silverleaf", "Peacebloom"):
        points = [
            {"x": row["x"] + 1.5, "y": row["y"], "z": row["z"]}
            for row in herb_rows
            if row["name"] == name
        ]
        if not points:
            pytest.skip(f"missing {name} spawn points")
        herb_candidates[name] = points

    try:
        path = nav.path(
            0,
            (midpoint["x"], midpoint["y"], midpoint["z"]),
            (vendor["x"] + 1.5, vendor["y"], vendor["z"]),
        )
    except NavigationError as exc:
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(f"navigation service required: {exc}")
        pytest.skip(f"no navigation service: {exc}")
    if not path.found:
        reason = f"navigation service cannot reach the Empty Vial vendor: {path.reason}"
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(reason)
        pytest.skip(reason)

    def prepare(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        rows = query("characters", "SELECT guid FROM characters WHERE name = %s", name)
        if not rows:
            raise AssertionError(f"character {name!r} was not created")
        # Fund only the exact trainer fees and Empty Vial purchase. Every copper
        # is consumed by a normal game sink on this disposable character.
        query(
            "characters",
            "UPDATE characters SET level = 60, money = %s, health = 65535, "
            "power1 = 65535, map = 0, position_x = %s, position_y = %s, position_z = %s "
            "WHERE name = %s",
            funds,
            midpoint["x"],
            midpoint["y"],
            midpoint["z"],
            name,
        )

    def prepare_caster(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        rows = query("characters", "SELECT guid FROM characters WHERE name = %s", name)
        if not rows:
            raise AssertionError(f"caster {name!r} was not created")
        guid = int(rows[0]["guid"])
        query(
            "characters",
            "UPDATE characters SET level = 60, money = 0, health = 65535, "
            "power1 = 65535, map = 0, position_x = %s, position_y = %s, position_z = %s "
            "WHERE guid = %s",
            midpoint["x"] + 2.0,
            midpoint["y"],
            midpoint["z"],
            guid,
        )
        query(
            "characters",
            "INSERT INTO character_spell (guid, spell) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE active = 1, disabled = 0",
            guid,
            THORNS_SPELL,
        )

    return {
        "prepare": prepare,
        "prepare_caster": prepare_caster,
        "vendor": vendor,
        "trainers": trainers,
        "herb_candidates": herb_candidates,
        "funds": funds,
        "training_costs": training_costs,
        "vial_price": vial_price,
    }


async def wait_object(
    player: PlayerAPI,
    name: str,
    *,
    kind: str,
    radius: float = 15.0,
    timeout: float = 15.0,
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
            row = next(
                (skill for skill in player.professions() if skill["id"] == skill_id),
                None,
            )
            if row is not None and row["value"] >= value:
                return row
            await asyncio.sleep(0.05)


async def try_gather_herb(
    client,
    player: PlayerAPI,
    name: str,
    item_entry: int,
    observed_nodes: list[dict],
    *,
    provoke_interrupt: bool = False,
) -> tuple[dict | None, list]:
    failures = []
    own_guid = f"0x{client.guid:016X}"

    def character() -> dict:
        snapshot = player.snapshot()
        assert snapshot["character"] is not None
        return snapshot["character"]

    def in_combat() -> bool:
        return bool(int(character().get("flags") or 0) & UNIT_FLAG_IN_COMBAT)

    def nearby_unit(guid: int) -> dict | None:
        return next(
            (
                item
                for item in player.snapshot(radius=60)["nearby"]
                if item.get("type") in {"creature", "player"} and int(item["guid"], 16) == guid
            ),
            None,
        )

    def alive_attacker(guid: int) -> bool:
        unit = nearby_unit(guid)
        return unit is not None and unit.get("alive", True)

    async def fight(guid: int) -> bool:
        for _ in range(4):
            unit = nearby_unit(guid)
            if unit is None or not unit.get("alive", True):
                return True
            position = unit.get("position")
            if position is not None and float(unit.get("distance") or 0.0) > 3.0:
                moved = await player.move_to(position["x"] + 1.0, position["y"], position["z"])
                if moved["result"] not in {"arrived", "partial"}:
                    await asyncio.sleep(0.5)
                    continue
            if (await player.face(guid)).get("result") == "failed":
                await asyncio.sleep(0.5)
                continue
            started = await player.attack(guid)
            if started.get("result") == "target_died":
                return True
            if started.get("result") != "started":
                await asyncio.sleep(0.5)
                continue
            if await client.wait_until(lambda guid=guid: not alive_attacker(guid), timeout=25.0):
                return True
            await client.stop_attack()
        return not alive_attacker(guid)

    async def wait_out_of_combat() -> None:
        await client.wait_until(lambda: not in_combat(), timeout=15.0)

    async def clear_attackers() -> list[str]:
        cleared = []
        for guid in sorted(client.recent_attacker_guids(window_seconds=30)):
            if not alive_attacker(guid):
                continue
            if await fight(guid):
                cleared.append(f"0x{guid:016X}")
        if in_combat():
            await wait_out_of_combat()
        return cleared

    async def maybe_provoke_interrupt(
        node: int, node_position: dict
    ) -> tuple[dict | None, list[str], int]:
        gather_spot = (node_position["x"] + 1.5, node_position["y"], node_position["z"])

        async def return_to_node() -> bool:
            for _ in range(3):
                moved = await player.move_to(*gather_spot)
                if moved["result"] in {"arrived", "partial"}:
                    return True
                if moved.get("result") != "interrupted":
                    return False
            return False

        hostiles = [
            item
            for item in player.snapshot(radius=45)["nearby"]
            if item.get("type") == "creature"
            and item.get("alive", True)
            and int(item.get("faction_template") or 0) in ELWYNN_HOSTILE_FACTIONS
        ]
        if not hostiles:
            return None, [], 0
        hostiles.sort(key=lambda item: item.get("distance", math.inf))
        hostile = hostiles[0]
        guid = int(hostile["guid"], 16)
        hostile_guid = f"0x{guid:016X}"
        position = hostile.get("position")
        moved_to_hostile = False
        if position is not None and float(hostile.get("distance") or 0.0) > 4.0:
            moved = await player.move_to(position["x"] + 1.0, position["y"], position["z"])
            if moved["result"] not in {"arrived", "partial"}:
                return None, [], 0
            moved_to_hostile = True

        since = time.time() - 1.0

        def engaged() -> bool:
            return any(
                event.get("attacker") == hostile_guid and event.get("target") == own_guid
                for event in player.events(("attack_started", "melee", "spell_damage"), since=since)
            )

        attacked = False
        if not await client.wait_until(engaged, timeout=5.0):
            if (await player.face(guid)).get("result") == "failed":
                if moved_to_hostile:
                    await return_to_node()
                return None, [], 0
            started = await player.attack(guid)
            if started.get("result") not in {"started", "target_died"}:
                if moved_to_hostile:
                    await return_to_node()
                return None, [], 0
            attacked = True
            if not await client.wait_until(engaged, timeout=8.0):
                await client.stop_attack()
                if moved_to_hostile:
                    await return_to_node()
                return None, [], 0
        if attacked:
            await client.stop_attack()
        if moved_to_hostile and not await return_to_node():
            if alive_attacker(guid):
                await fight(guid)
            await wait_out_of_combat()
            return None, [], 0

        # The hostile is following us back to the node. A hit during the
        # five-second gather cast interrupts it, exercising the recovery path.
        for _ in range(3):
            gathered = await player.gather(node)
            if gathered.get("reason") in INTERRUPT_REASONS:
                return None, await clear_attackers(), 1
            if gathered["result"] == "opened":
                return gathered, [], 0
            if gathered.get("reason") == "try_again":
                continue
            if gathered.get("reason") == "node_out_of_range" and await return_to_node():
                continue
            break
        if alive_attacker(guid):
            await fight(guid)
        await wait_out_of_combat()
        return None, [], 0

    for observed in observed_nodes:
        position = observed.get("position")
        if position is None:
            failures.append((observed, "no position"))
            continue
        moved = await player.move_to(position["x"] + 1.5, position["y"], position["z"])
        if moved["result"] != "arrived":
            failures.append((observed, moved))
            continue
        skill = next(row for row in player.professions() if row["id"] == HERBALISM_SKILL)
        gathered = None
        cleared_attackers = []
        interruptions = 0
        # Let the server process MSG_MOVE_STOP before beginning the gathering cast.
        await asyncio.sleep(1.5)
        node = int(observed["guid"], 16)
        if provoke_interrupt:
            opened, cleared, count = await maybe_provoke_interrupt(node, position)
            interruptions += count
            cleared_attackers.extend(cleared)
            if opened is not None:
                gathered = opened
        if gathered is None:
            for _attempt in range(4):
                gathered = await player.gather(node)
                if gathered["result"] == "opened":
                    break
                reason = gathered.get("reason")
                if reason == "affecting_combat":
                    await wait_out_of_combat()
                    continue
                if reason == "try_again":
                    await asyncio.sleep(0.5)
                    continue
                if reason not in INTERRUPT_REASONS:
                    break
                interruptions += 1
                # A hostile hit interrupted the cast. Fight the visible attacker,
                # then return to the same node and try again.
                cleared_attackers.extend(await clear_attackers())
                await asyncio.sleep(1.5)
        if gathered is None or gathered["result"] != "opened":
            if gathered is not None and gathered.get("reason") in {
                "profession_missing",
                "skill_too_low",
            }:
                pytest.fail(f"cannot gather {name}: {gathered}")
            failures.append((observed, gathered))
            continue
        matching = [item for item in gathered["items"] if item.get("item") == item_entry]
        if not matching:
            await player.release_loot()
            failures.append((observed, gathered))
            continue
        looted = sum(item["count"] for item in matching)
        assert looted > 0
        before = sum(
            item["count"] for item in player.snapshot()["inventory"] if item["entry"] == item_entry
        )
        for item in gathered["items"]:
            stored = await player.loot_item(item["slot"])
            assert stored["result"] == "stored", stored
        closed = await player.release_loot()
        assert closed["result"] == "closed", closed
        assert await client.wait_until(
            lambda before=before, looted=looted: (
                sum(
                    item["count"]
                    for item in player.snapshot()["inventory"]
                    if item["entry"] == item_entry
                )
                == before + looted
            ),
            timeout=5.0,
        )
        after_skill = await wait_skill(player, HERBALISM_SKILL, skill["value"] + 1)
        if in_combat():
            cleared_attackers.extend(await clear_attackers())
        return (
            {
                "node": observed["name"],
                "item": item_entry,
                "loot_count": looted,
                "skill_before": skill["value"],
                "skill_after": after_skill["value"],
                "gathered": gathered,
                "interruptions": interruptions,
                "cleared_attackers": cleared_attackers,
            },
            failures,
        )
    return None, failures


def test_professions_learn_gather_and_craft_with_server_verified_state(
    world, eventually, saveall, profession_setup
):
    vendor = profession_setup["vendor"]
    funds = profession_setup["funds"]
    training_costs = profession_setup["training_costs"]
    vial_price = profession_setup["vial_price"]
    assert funds == sum(training_costs) + vial_price

    async def scenario(new_client):
        client = await new_client(before_login=profession_setup["prepare"])
        player = PlayerAPI(client)

        # The gatherer is a warrior, so a disposable level-60 Druid supplies
        # the highest-rank Thorns buff through the normal spell protocol.
        caster_client = await new_client(
            name="Thornbuddy",
            race="night_elf",
            class_="druid",
            before_login=profession_setup["prepare_caster"],
        )
        caster = PlayerAPI(caster_client)
        assert await caster_client.wait_until(
            lambda: caster_client.objects.get(client.guid) is not None,
            timeout=10.0,
        )
        thorns = await caster.cast(THORNS_SPELL, client.guid)
        assert thorns["result"] in {"started", "launched"}, thorns
        assert thorns["spell"] == THORNS_SPELL
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT caster_guid, spell, duration FROM character_aura "
            "WHERE guid = %s AND spell = %s",
            client.guid,
            THORNS_SPELL,
            check=lambda rows: (
                len(rows) == 1
                and int(rows[0]["caster_guid"]) == caster_client.guid
                and int(rows[0]["duration"]) > 0
            ),
            before=saveall,
        )

        def inventory_counts() -> dict[int, int]:
            counts: dict[int, int] = {}
            for item in player.snapshot()["inventory"]:
                counts[item["entry"]] = counts.get(item["entry"], 0) + item["count"]
            return counts

        assert player.snapshot()["character"]["money"] == funds
        assert player.professions() == []

        for (trainer_name, offer_name, skill_id), expected_cost in zip(
            TRAINERS, training_costs, strict=True
        ):
            trainer = await wait_object(player, trainer_name, kind="creature", radius=10)
            trainer_guid = int(trainer["guid"], 16)
            screen = await player.list_trainer(trainer_guid)
            assert screen["result"] == "opened", screen
            offer = next(row for row in screen["offers"] if row["name"] == offer_name)
            assert offer["state"] == "available", offer
            assert offer["price"] == expected_cost, offer
            trained = await player.train_spell(trainer_guid, offer["offer"])
            assert trained["result"] == "trained", trained
            await wait_skill(player, skill_id, 1)

        assert await client.wait_until(
            lambda: {HERB_GATHERING, ALCHEMY, MINOR_HEALING_POTION}.issubset(client.spells),
            timeout=5.0,
        )
        professions = {row["id"]: row for row in player.professions()}
        assert (professions[HERBALISM_SKILL]["value"], professions[HERBALISM_SKILL]["max"]) == (
            1,
            75,
        )
        assert (professions[ALCHEMY_SKILL]["value"], professions[ALCHEMY_SKILL]["max"]) == (1, 75)
        assert player.snapshot()["character"]["money"] == vial_price

        moved = await player.move_to(vendor["x"] + 1.5, vendor["y"], vendor["z"])
        assert moved["result"] == "arrived", moved
        vendor_npc = await wait_object(player, "Tharynn Bouden", kind="creature", radius=10)
        vendor_guid = int(vendor_npc["guid"], 16)
        stock = await player.list_vendor_stock(vendor_guid)
        assert stock["result"] == "opened", stock
        vial = next(row for row in stock["items"] if row["entry"] == EMPTY_VIAL)
        assert (vial["name"], vial["price"]) == ("Empty Vial", vial_price), vial
        vial_bundle = int(vial["bundle_size"])
        assert vial_bundle >= 1
        bought = await player.buy_item(vendor_guid, EMPTY_VIAL, 1)
        assert bought["result"] == "bought" and bought["count"] == vial_bundle, bought
        assert await client.wait_until(
            lambda: (
                player.snapshot()["character"]["money"] == 0
                and sum(
                    item["count"]
                    for item in player.snapshot()["inventory"]
                    if item["entry"] == EMPTY_VIAL
                )
                == vial_bundle
            )
        )

        needed = {"Silverleaf": SILVERLEAF, "Peacebloom": PEACEBLOOM}
        gathered = {}
        gather_failures = []
        interruption_tried = False
        for name, item_entry in needed.items():
            remaining = list(profession_setup["herb_candidates"][name])
            tried_points: set[tuple[float, float]] = set()
            scanned_centers: list[dict] = []
            tried_nodes: set[str] = set()
            while True:
                observed_nodes = [
                    item
                    for item in player.snapshot(radius=HERB_SEARCH_RADIUS)["nearby"]
                    if item.get("type") == "gameobject"
                    and item.get("gameobject_type") == 3
                    and item.get("name") == name
                    and item.get("guid") not in tried_nodes
                ]
                if not observed_nodes:
                    character = player.snapshot()["character"]
                    assert character is not None and character.get("position") is not None
                    position = character["position"]
                    untried = [
                        point
                        for point in remaining
                        if (round(point["x"], 1), round(point["y"], 1)) not in tried_points
                        and all(
                            math.hypot(point["x"] - center["x"], point["y"] - center["y"])
                            > HERB_COVER_RADIUS
                            for center in scanned_centers
                        )
                    ]
                    if not untried:
                        break
                    candidate = min(
                        untried,
                        key=lambda point: math.hypot(
                            point["x"] - position["x"], point["y"] - position["y"]
                        ),
                    )
                    tried_points.add((round(candidate["x"], 1), round(candidate["y"], 1)))
                    moved = await player.move_to(candidate["x"], candidate["y"], candidate["z"])
                    if moved["result"] != "arrived":
                        gather_failures.append((name, candidate, moved))
                        continue
                    scanned_centers.append(candidate)
                    await asyncio.sleep(1.0)
                    observed_nodes = [
                        item
                        for item in player.snapshot(radius=HERB_SEARCH_RADIUS)["nearby"]
                        if item.get("type") == "gameobject"
                        and item.get("gameobject_type") == 3
                        and item.get("name") == name
                        and item.get("guid") not in tried_nodes
                    ]
                    if not observed_nodes:
                        gather_failures.append((name, candidate, "inactive or out of visibility"))
                        continue
                observed_nodes.sort(key=lambda item: item.get("distance", math.inf))
                for node in observed_nodes:
                    tried_nodes.add(node["guid"])
                result, failures = await try_gather_herb(
                    client,
                    player,
                    name,
                    item_entry,
                    observed_nodes,
                    provoke_interrupt=not interruption_tried,
                )
                gather_failures.extend(failures)
                if result is not None:
                    gathered[name] = result
                    if result.get("interruptions"):
                        interruption_tried = True
                    break
        missing = sorted(set(needed) - set(gathered))
        if missing:
            pytest.fail(f"could not discover and gather {missing}: {gather_failures}")
        silver = gathered["Silverleaf"]
        peace = gathered["Peacebloom"]
        assert silver["loot_count"] >= 1 and peace["loot_count"] >= 1
        assert sorted(
            [
                (silver["skill_before"], silver["skill_after"]),
                (peace["skill_before"], peace["skill_after"]),
            ]
        ) == [(1, 2), (2, 3)]

        recipe = player.recipe(MINOR_HEALING_POTION)
        assert recipe is not None
        assert recipe["name"] == "Minor Healing Potion"
        assert recipe["skill"] == "Alchemy" and recipe["difficulty"] == "orange"
        assert {(item["item"], item["count"]) for item in recipe["reagents"]} == {
            (PEACEBLOOM, 1),
            (SILVERLEAF, 1),
            (EMPTY_VIAL, 1),
        }
        assert recipe["can_craft"] is True, recipe
        crafted = await player.craft(MINOR_HEALING_POTION)
        assert crafted["result"] == "crafted", crafted
        assert crafted["name"] == "Minor Healing Potion"
        assert crafted["skill_up"] is True and crafted["skill"]["after"] == 2, crafted
        crafts = [crafted]
        while all(
            inventory_counts().get(item, 0) >= 1 for item in (PEACEBLOOM, SILVERLEAF, EMPTY_VIAL)
        ):
            more = await player.craft(MINOR_HEALING_POTION)
            assert more["result"] == "crafted", more
            crafts.append(more)
        expected_inventory = {
            SILVERLEAF: silver["loot_count"] - len(crafts),
            PEACEBLOOM: peace["loot_count"] - len(crafts),
            EMPTY_VIAL: vial_bundle - len(crafts),
            MINOR_HEALING_POTION_ITEM: len(crafts),
        }
        assert all(count >= 0 for count in expected_inventory.values()), expected_inventory
        assert await client.wait_until(
            lambda expected=expected_inventory: all(
                inventory_counts().get(item, 0) == count for item, count in expected.items()
            ),
            timeout=5.0,
        )
        repeated = await player.craft(MINOR_HEALING_POTION)
        assert repeated["result"] == "failed"
        assert repeated["reason"] == "missing_reagents"
        alchemy_value = crafts[-1]["skill"]["after"]
        assert {
            entry: inventory_counts().get(entry, 0) for entry in expected_inventory
        } == expected_inventory

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT money FROM characters WHERE guid = %s",
            client.guid,
            check=lambda rows: rows == [{"money": 0}],
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT skill, value, max FROM character_skills "
            "WHERE guid = %s AND skill IN (%s, %s) ORDER BY skill",
            client.guid,
            ALCHEMY_SKILL,
            HERBALISM_SKILL,
            check=lambda rows: (
                rows
                == [
                    {"skill": ALCHEMY_SKILL, "value": alchemy_value, "max": 75},
                    {"skill": HERBALISM_SKILL, "value": 3, "max": 75},
                ]
            ),
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT spell, active, disabled FROM character_spell "
            "WHERE guid = %s AND spell IN (%s, %s) ORDER BY spell",
            client.guid,
            HERB_GATHERING,
            ALCHEMY,
            check=lambda rows: (
                {row["spell"]: (row["active"], row["disabled"]) for row in rows}
                == {
                    HERB_GATHERING: (1, 0),
                    ALCHEMY: (1, 0),
                }
            ),
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT ii.item_id, SUM(ii.count) AS count FROM character_inventory ci "
            "JOIN item_instance ii ON ii.guid = ci.item_guid "
            "WHERE ci.guid = %s AND ii.item_id IN (%s, %s, %s, %s) "
            "GROUP BY ii.item_id ORDER BY ii.item_id",
            client.guid,
            MINOR_HEALING_POTION_ITEM,
            SILVERLEAF,
            PEACEBLOOM,
            EMPTY_VIAL,
            check=lambda rows, expected_inventory=expected_inventory: (
                rows
                == [
                    {"item_id": item, "count": count}
                    for item, count in sorted(expected_inventory.items())
                    if count
                ]
            ),
            before=saveall,
        )

        kinds = [event["kind"] for event in player.events()]
        assert kinds.count("spell_trained") == 2
        assert kinds.count("gather_opened") == 2
        assert kinds.count("crafted") == len(crafts)
        assert "professions" in kinds
        assert "unparsed" not in kinds and "client_error" not in kinds
        return {
            "funds": funds,
            "gathered": [silver, peace],
            "crafted": crafted,
            "crafts": crafts,
            "interruptions": silver["interruptions"] + peace["interruptions"],
            "cleared_attackers": silver["cleared_attackers"] + peace["cleared_attackers"],
        }

    summary = world(scenario, timeout=1200.0)
    assert summary["funds"] == sum(training_costs) + vial_price
    assert [row["item"] for row in summary["gathered"]] == [SILVERLEAF, PEACEBLOOM]
    assert summary["crafted"]["skill_up"] is True
    assert len(summary["crafts"]) >= 1
    if summary["interruptions"]:
        assert summary["cleared_attackers"]

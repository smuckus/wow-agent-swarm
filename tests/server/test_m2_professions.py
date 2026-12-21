"""Learn professions, gather herbs and craft a potion through the player API."""

import asyncio
import contextlib
import math
import os
import time

import pytest
from live_gear import MAGE_ARCANE_EXPLOSION, clear_mobs_with_mage, prepare_mage_kit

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
STARTER_FIREBALL = 133
UNIT_FLAG_IN_COMBAT = 0x00080000
ELWYNN_HOSTILE_FACTIONS = frozenset({17, 22, 25, 32, 38, 189})
HERB_SEARCH_RADIUS = 110.0
HERB_COVER_RADIUS = 95.0
THORNS_SPELL = 9910  # Rank 6, the highest 1.12.1 Druid Thorns rank.
FIND_HERBS = 2383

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
def profession_setup(query, db, gm, eventually, settings):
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

    def prepare(name: str, *, scored=False) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        rows = query("characters", "SELECT guid FROM characters WHERE name = %s", name)
        if not rows:
            raise AssertionError(f"character {name!r} was not created")
        # Fund only the exact trainer fees and Empty Vial purchase. Every copper
        # is consumed by a normal game sink on this disposable character.
        # The realm clamps saved health to the character's actual maximum at login.
        resources = "health = 65535, " if scored else "health = 65535, power1 = 65535, "
        query(
            "characters",
            f"UPDATE characters SET level = 60, money = %s, {resources}"
            "map = 0, position_x = %s, position_y = %s, position_z = %s "
            "WHERE name = %s",
            funds,
            midpoint["x"],
            midpoint["y"],
            midpoint["z"],
            name,
        )
        if scored:
            guid = int(rows[0]["guid"])
            query(
                "characters",
                "INSERT INTO character_spell (guid, spell, active, disabled) "
                "VALUES (%s, %s, 0, 1), (%s, %s, 1, 0) "
                "ON DUPLICATE KEY UPDATE active = VALUES(active), disabled = VALUES(disabled)",
                guid,
                STARTER_FIREBALL,
                guid,
                MAGE_ARCANE_EXPLOSION,
            )
        else:
            prepare_mage_kit(
                guid=int(rows[0]["guid"]),
                name=name,
                gm=gm,
                db=db,
                eventually=eventually,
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


def read_character_sample(player: PlayerAPI, expected_map: int) -> dict:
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
        "in_combat": bool(int(character.get("flags") or 0) & UNIT_FLAG_IN_COMBAT),
        "professions": len(snapshot["professions"]),
        "profession_values": {int(row["id"]): int(row["value"]) for row in snapshot["professions"]},
        "inventory": sum(inventory.values()),
        "inventory_entries": inventory,
        "tracked_resources": snapshot["tracked_resources"],
        "tracked_nodes": snapshot["tracked_nodes"],
    }


def player_in_combat(player: PlayerAPI) -> bool:
    character = player.snapshot()["character"]
    return bool(int(character.get("flags") or 0) & UNIT_FLAG_IN_COMBAT)


async def move_to_gather_spot(
    client,
    player: PlayerAPI,
    spot: tuple[float, float, float],
    *,
    max_yards: float | None = None,
):
    moved = None
    for _attempt in range(5):
        if player_in_combat(player):
            await clear_mobs_with_mage(player, client)
        moved = await player.move_to(*spot, max_yards=max_yards)
        if moved["result"] == "arrived":
            return moved
        if moved.get("result") != "interrupted":
            return moved
        if player_in_combat(player):
            await clear_mobs_with_mage(player, client)
        await asyncio.sleep(0.5)
    assert moved is not None
    return moved


@contextlib.asynccontextmanager
async def sample_character(player: PlayerAPI, *, expected_map: int):
    stop = asyncio.Event()
    failure: BaseException | None = None
    samples: list[dict] = []

    async def monitor() -> None:
        nonlocal failure
        while not stop.is_set():
            try:
                samples.append(read_character_sample(player, expected_map))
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
    samples.append(read_character_sample(player, expected_map))
    assert samples and all(sample["health"] > 0 for sample in samples)
    assert {sample["map"] for sample in samples} == {expected_map}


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

    async def wait_out_of_combat() -> None:
        await client.wait_until(lambda: not in_combat(), timeout=15.0)

    async def clear_attackers() -> list[str]:
        attackers = [
            guid
            for guid in sorted(client.recent_attacker_guids(window_seconds=30))
            if alive_attacker(guid)
        ]
        await clear_mobs_with_mage(player, client)
        return [f"0x{guid:016X}" for guid in attackers if not alive_attacker(guid)]

    async def move_to_spot(spot: tuple[float, float, float]) -> dict:
        moved = await move_to_gather_spot(client, player, spot)
        if moved["result"] not in {"arrived", "partial"} and in_combat():
            await clear_attackers()
            moved = await move_to_gather_spot(client, player, spot)
        return moved

    async def maybe_provoke_interrupt(
        node: int, node_position: dict
    ) -> tuple[dict | None, list[str], int]:
        gather_spot = (node_position["x"] + 1.5, node_position["y"], node_position["z"])

        async def return_to_node() -> bool:
            for _ in range(3):
                moved = await move_to_spot(gather_spot)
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
                await clear_mobs_with_mage(player, client)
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
            await clear_mobs_with_mage(player, client)
        await wait_out_of_combat()
        return None, [], 0

    for observed in observed_nodes:
        position = observed.get("position")
        if position is None:
            failures.append((observed, "no position"))
            continue
        moved = await move_to_spot((position["x"] + 1.5, position["y"], position["z"]))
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
        current_character = player.snapshot()["character"]
        character_position = current_character["position"]
        heading = (
            math.atan2(
                position["y"] - character_position["y"],
                position["x"] - character_position["x"],
            )
            % math.tau
        )
        facing_error = abs((heading - character_position["o"] + math.pi) % math.tau - math.pi)
        assert facing_error < 0.15, (heading, character_position, facing_error)
        matching = [item for item in gathered["items"] if item.get("item") == item_entry]
        if not matching:
            await player.release_loot()
            failures.append((observed, gathered))
            continue
        looted = sum(item["count"] for item in matching)
        assert looted > 0

        def item_count(entry: int = item_entry) -> int:
            return sum(
                item["count"] for item in player.snapshot()["inventory"] if item["entry"] == entry
            )

        before = item_count()
        expected = before + looted

        async def loot_items(items: list[dict]) -> dict | None:
            for item in items:
                stored = await player.loot_item(item["slot"])
                if stored["result"] == "stored":
                    continue
                if stored.get("reason") == "server_released":
                    # The server can auto-release an open loot window before the
                    # autostore request arrives. The item may already be stored,
                    # or the node can be opened again while it remains in world.
                    await asyncio.sleep(0.25)
                    return stored
                raise AssertionError(stored)
            return None

        loot_failure = await loot_items(list(gathered["items"]))
        for _attempt in range(3):
            if loot_failure is None:
                break
            if await client.wait_until(
                lambda expected=expected: item_count() >= expected, timeout=1.0
            ):
                loot_failure = None
                break
            await player.release_loot()
            reopened = await player.gather(node)
            if reopened["result"] != "opened":
                if reopened.get("reason") == "try_again":
                    await asyncio.sleep(0.5)
                    continue
                loot_failure = reopened
                break
            reopened_matching = [
                item for item in reopened["items"] if item.get("item") == item_entry
            ]
            if reopened_matching:
                expected += sum(item["count"] for item in reopened_matching)
            loot_failure = await loot_items(list(reopened["items"]))
        closed = await player.release_loot()
        assert closed["result"] == "closed", closed
        if loot_failure is not None or not await client.wait_until(
            lambda expected=expected: item_count() >= expected,
            timeout=5.0,
        ):
            failures.append((observed, gathered, loot_failure, item_count(), expected))
            continue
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


async def verify_saved_professions(
    guid, eventually, saveall, expected_inventory, alchemy_value, herbalism_value, *, money=0
):
    await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT money FROM characters WHERE guid = %s",
        guid,
        check=lambda rows: rows == [{"money": money}],
        before=saveall,
    )
    await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT skill, value, max FROM character_skills "
        "WHERE guid = %s AND skill IN (%s, %s) ORDER BY skill",
        guid,
        ALCHEMY_SKILL,
        HERBALISM_SKILL,
        check=lambda rows: (
            rows
            == [
                {"skill": ALCHEMY_SKILL, "value": alchemy_value, "max": 75},
                {"skill": HERBALISM_SKILL, "value": herbalism_value, "max": 75},
            ]
        ),
        before=saveall,
    )
    await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT spell, active, disabled FROM character_spell "
        "WHERE guid = %s AND spell IN (%s, %s) ORDER BY spell",
        guid,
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
        guid,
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


def test_professions_learn_gather_and_craft_with_server_verified_state(
    world, eventually, saveall, profession_setup, *, scored=False
):
    vendor = profession_setup["vendor"]
    funds = profession_setup["funds"]
    training_costs = profession_setup["training_costs"]
    vial_price = profession_setup["vial_price"]
    assert funds == sum(training_costs) + vial_price

    async def scenario(new_client):
        client = await new_client(
            class_="mage",
            before_login=lambda name: profession_setup["prepare"](name, scored=scored),
            gm_speed=None if scored else 100,
        )
        player = PlayerAPI(client)

        if not scored:
            # The gatherer is a warrior, so a disposable level-60 Druid supplies
            # the highest-rank Thorns buff through the normal spell protocol.
            caster_client = await new_client(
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
        monitor_stop = asyncio.Event()
        monitor_failure: list[BaseException] = []
        samples: list[dict] = [read_character_sample(player, 0)]

        async def monitor_character() -> None:
            while not monitor_stop.is_set():
                try:
                    samples.append(read_character_sample(player, 0))
                except BaseException as exc:
                    monitor_failure.append(exc)
                    monitor_stop.set()
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(monitor_stop.wait(), timeout=0.25)

        monitor_task = asyncio.create_task(monitor_character())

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
            lambda: {
                HERB_GATHERING,
                ALCHEMY,
                MINOR_HEALING_POTION,
                FIND_HERBS,
            }.issubset(client.spells),
            timeout=5.0,
        )
        professions = {row["id"]: row for row in player.professions()}
        assert (professions[HERBALISM_SKILL]["value"], professions[HERBALISM_SKILL]["max"]) == (
            1,
            75,
        )
        assert (professions[ALCHEMY_SKILL]["value"], professions[ALCHEMY_SKILL]["max"]) == (1, 75)
        assert player.snapshot()["character"]["money"] == vial_price
        assert player.snapshot()["tracked_resources"] == {
            "mask": 0,
            "herbs": False,
            "minerals": False,
        }
        tracking = await player.track(HERBALISM_SKILL)
        assert tracking == {
            "result": "tracking",
            "skill_id": HERBALISM_SKILL,
            "skill": "Herbalism",
            "spell": FIND_HERBS,
            "tracked_resources": {"mask": 2, "herbs": True, "minerals": False},
        }
        assert player.snapshot()["tracked_resources"] == {
            "mask": 2,
            "herbs": True,
            "minerals": False,
        }
        assert player.snapshot(radius=HERB_SEARCH_RADIUS)["tracked_nodes"] == [] or all(
            node["tracked_resource"] == "herbs"
            for node in player.snapshot(radius=HERB_SEARCH_RADIUS)["tracked_nodes"]
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT spell, duration FROM character_aura WHERE guid = %s AND spell = %s",
            client.guid,
            FIND_HERBS,
            check=lambda rows: len(rows) == 1,
            before=saveall,
        )

        needed = {"Silverleaf": SILVERLEAF, "Peacebloom": PEACEBLOOM}
        gathered = {}
        gather_failures = []
        interruption_tried = False
        vendor_spot = (vendor["x"] + 1.5, vendor["y"], vendor["z"])
        travel_seen: set[str] = set()
        travel_steps = 0

        # Walk toward the vial vendor in pathfinder segments. After each one,
        # use the client's active tracking view to divert to a real herb that
        # enters visibility instead of walking blindly between spawn points.
        while len(gathered) < len(needed):
            tracked = [
                node
                for node in player.tracked_nodes(HERB_SEARCH_RADIUS)
                if node.get("name") in needed
                and node.get("name") not in gathered
                and node.get("guid") not in travel_seen
            ]
            if tracked:
                node = min(tracked, key=lambda item: item.get("distance", math.inf))
                travel_seen.add(node["guid"])
                name = node["name"]
                result, failures = await try_gather_herb(
                    client,
                    player,
                    name,
                    needed[name],
                    [node],
                    provoke_interrupt=False,
                )
                gather_failures.extend(failures)
                if result is not None:
                    gathered[name] = result
                    if result.get("interruptions"):
                        interruption_tried = True
                continue
            moved = await move_to_gather_spot(client, player, vendor_spot, max_yards=45.0)
            if moved["result"] == "arrived":
                break
            assert moved["result"] == "partial", moved
            travel_steps += 1
            if travel_steps > 30:
                pytest.fail(
                    f"tracking could not identify herbs on the vendor route: {gather_failures}"
                )

        current = player.snapshot()["character"]["position"]
        if distance(current, {"x": vendor_spot[0], "y": vendor_spot[1]}) > 2.0:
            moved = await move_to_gather_spot(client, player, vendor_spot)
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

        for name, item_entry in needed.items():
            if name in gathered:
                continue
            remaining = list(profession_setup["herb_candidates"][name])
            tried_points: set[tuple[float, float]] = set()
            scanned_centers: list[dict] = []
            tried_nodes: set[str] = set()
            while True:
                observed_nodes = [
                    item
                    for item in player.tracked_nodes(HERB_SEARCH_RADIUS)
                    if item.get("name") == name
                    and item.get("tracked_resource") == "herbs"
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
                    moved = await move_to_gather_spot(
                        client, player, (candidate["x"], candidate["y"], candidate["z"])
                    )
                    if moved["result"] != "arrived":
                        gather_failures.append((name, candidate, moved))
                        continue
                    scanned_centers.append(candidate)
                    await asyncio.sleep(1.0)
                    observed_nodes = [
                        item
                        for item in player.tracked_nodes(HERB_SEARCH_RADIUS)
                        if item.get("name") == name
                        and item.get("tracked_resource") == "herbs"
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
                    provoke_interrupt=not interruption_tried and "Silverleaf" in gathered,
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
        while not scored and all(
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

        await verify_saved_professions(
            client.guid, eventually, saveall, expected_inventory, alchemy_value, 3
        )
        if not scored:
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT spell FROM character_aura WHERE guid = %s "
                "AND spell IN (%s, %s) ORDER BY spell",
                client.guid,
                THORNS_SPELL,
                FIND_HERBS,
                check=lambda rows: {row["spell"] for row in rows} == {THORNS_SPELL, FIND_HERBS},
                before=saveall,
            )

        monitor_stop.set()
        await monitor_task
        if monitor_failure:
            raise monitor_failure[0]
        samples.append(read_character_sample(player, 0))
        assert len(samples) >= 20, len(samples)
        assert samples[0]["money"] == funds and samples[0]["professions"] == 0
        assert any(sample["professions"] == 2 for sample in samples)
        assert samples[-1]["money"] == 0 and samples[-1]["professions"] == 2
        assert any(sample["tracked_resources"]["herbs"] for sample in samples)
        assert samples[-1]["tracked_resources"]["herbs"] is True
        assert any(sample["tracked_nodes"] for sample in samples)
        assert {funds, 0}.issubset({sample["money"] for sample in samples})
        assert any(sample["inventory"] > 0 for sample in samples)
        assert all(sample["health"] > 0 for sample in samples)

        kinds = [event["kind"] for event in player.events()]
        assert kinds.count("spell_trained") == 2
        assert kinds.count("tracking_activated") == 1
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

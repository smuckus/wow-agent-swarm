"""Pull, fight, use an in-combat potion, retreat, and recover with a quest item."""

import asyncio
import contextlib
import math
import time

import pytest

from wowswarm.client.objects import F
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

KOBOLD_ENTRY = 6
HEALING_POTION = 118
HEALING_POTION_SPELL = 439
QUEST_FOOD_ITEM = 8683
QUEST_FOOD_SPELL = 7737


def distance(a: dict, b: dict) -> float:
    return math.dist((a["x"], a["y"], a.get("z", 0.0)), (b["x"], b["y"], b.get("z", 0.0)))


@pytest.fixture
def attach_fixture_item(query, db, gm, eventually):
    """Put one temporary item in the bags of a disposable offline character."""

    def attach_item(name: str, guid: int, entry: int, slot: int) -> None:
        before = query(
            "characters",
            "SELECT mail_id, item_guid FROM mail_items WHERE receiver_guid = %s",
            guid,
        )
        gm.execute(f'send items {name} "Fixture test item" "Temporary test item" {entry}')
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

    return attach_item


@pytest.fixture
def combat_recovery_setup(query, eventually, settings, attach_fixture_item):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    start_floor = navigator.nearest(0, (-8790.0, -145.0, 84.5), search=(10.0, 10.0, 10.0))
    assert start_floor is not None
    start = {"x": start_floor[0], "y": start_floor[1], "z": start_floor[2]}
    retreat_floor = navigator.nearest(0, (-8940.0, -135.0, 84.5), search=(10.0, 10.0, 10.0))
    assert retreat_floor is not None
    retreat = {"x": retreat_floor[0], "y": retreat_floor[1], "z": retreat_floor[2]}

    def prepare(name: str) -> None:
        character = eventually(
            "characters",
            "SELECT guid FROM characters WHERE name = %s",
            name,
        )[0]
        guid = int(character["guid"])
        attach_fixture_item(name, guid, HEALING_POTION, 37)
        attach_fixture_item(name, guid, QUEST_FOOD_ITEM, 38)
        query(
            "characters",
            "UPDATE characters SET level = 1, money = 0, health = 25, map = 0, "
            "position_x = %s, position_y = %s, position_z = %s, orientation = 0 "
            "WHERE guid = %s",
            start["x"],
            start["y"],
            start["z"],
            guid,
        )

    return {"start": start, "retreat": retreat, "prepare": prepare}


def test_pull_retreat_rest_and_item_use_in_and_out_of_combat(
    world, query, eventually, saveall, combat_recovery_setup, *, scored=False
):
    retreat = combat_recovery_setup["retreat"]
    prepare = combat_recovery_setup["prepare"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=prepare)
        player = PlayerAPI(client)

        async def saved_character() -> dict:
            await asyncio.to_thread(saveall)
            rows = await asyncio.to_thread(
                query,
                "characters",
                "SELECT map, health, money, position_x AS x, "
                "position_y AS y, position_z AS z FROM characters WHERE guid = %s",
                client.guid,
            )
            assert len(rows) == 1
            return rows[0]

        def inventory_count(entry: int) -> int:
            return sum(
                int(item.get("count") or 0)
                for item in player.snapshot()["inventory"]
                if int(item.get("entry") or 0) == entry
            )

        def item_guid(entry: int) -> int:
            item = next(
                item
                for item in player.snapshot()["inventory"]
                if int(item.get("entry") or 0) == entry
            )
            return int(item["guid"], 16)

        async def engage(guid: int, *, timeout: float = 25.0) -> None:
            deadline = time.monotonic() + timeout
            last_result: dict | None = None
            while time.monotonic() < deadline:
                target = client.objects.get(guid)
                assert target is not None and target.is_unit
                assert target.fields.get(F.UNIT_HEALTH, 0) > 0
                position = target.current_position()
                assert position is not None
                character = player.snapshot()["character"]
                assert character is not None and character["alive"]
                goal = {"x": position.x, "y": position.y, "z": position.z}
                if distance(character["position"], goal) > (2.0 if scored else 4.0):
                    moved = await player.move_to(position.x, position.y, position.z)
                    assert moved["result"] == "arrived", moved
                await player.face(guid)
                await player.target(guid)
                cursor = client.journal.sequence
                last_result = await player.attack(guid)
                if last_result["result"] != "started":
                    await asyncio.sleep(0.2)
                    continue
                swing_deadline = min(deadline, time.monotonic() + 4.0)
                while time.monotonic() < swing_deadline:
                    current = player.snapshot()["character"]
                    assert current is not None and current["alive"]
                    if current["in_combat"]:
                        return
                    if scored and any(
                        event.get("reason") == "notinrange"
                        for event in player.events(("action_failed",), after=cursor)
                    ):
                        break
                    if (target := client.objects.get(guid)) is None or target.fields.get(
                        F.UNIT_HEALTH, 0
                    ) == 0:
                        break
                    await asyncio.sleep(0.1)
            pytest.fail(f"character never entered combat after attacking: {last_result!r}")

        initial = player.snapshot()
        character = initial["character"]
        assert character is not None and character["alive"] is True
        assert 20 <= character["health"] < character["max_health"] * 0.8
        assert character["in_combat"] is False
        assert character["map_id"] == 0 and character["money"] == 0
        assert inventory_count(HEALING_POTION) == 1
        assert inventory_count(QUEST_FOOD_ITEM) == 1

        async def find_pair():
            async with asyncio.timeout(30):
                while True:
                    live_mobs = [
                        row
                        for row in player.snapshot(radius=100)["nearby"]
                        if row.get("entry") == KOBOLD_ENTRY and row.get("alive")
                    ]
                    pairs = [
                        (left, right)
                        for index, left in enumerate(live_mobs)
                        for right in live_mobs[index + 1 :]
                        if distance(left["position"], right["position"]) < 25.0
                    ]
                    if pairs:
                        return min(
                            pairs,
                            key=lambda pair: distance(pair[0]["position"], pair[1]["position"]),
                        )
                    await asyncio.sleep(0.25)

        first_mob, second_mob = await find_pair()

        earned_money = 0
        pending_loot = 0
        stop_monitor = asyncio.Event()
        monitor_failure: BaseException | None = None
        samples: list[dict] = []
        server_samples: list[dict] = []

        async def monitor() -> None:
            nonlocal monitor_failure
            last_database = 0.0
            while not stop_monitor.is_set():
                try:
                    snapshot = player.snapshot()
                    current = snapshot["character"]
                    assert current is not None and current["alive"]
                    assert current["health"] > 0 and current["map_id"] == 0
                    now = time.monotonic()
                    samples.append(
                        {
                            "at": now,
                            "health": current["health"],
                            "in_combat": current["in_combat"],
                            "position": current["position"],
                        }
                    )
                    if now - last_database >= 2.0:
                        server = await saved_character()
                        assert server["map"] == 0 and server["health"] > 0
                        assert 0 <= server["money"] <= earned_money + pending_loot
                        server_samples.append(server)
                        last_database = time.monotonic()
                except BaseException as exc:
                    monitor_failure = exc
                    stop_monitor.set()
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop_monitor.wait(), timeout=0.25)

        monitor_task = asyncio.create_task(monitor())
        try:
            first_guid = int(first_mob["guid"], 16)
            own_guid = player.snapshot()["character"]["guid"]
            attacked = asyncio.Event()

            async def react_to_attack(event):
                if event.data.get("target") == own_guid:
                    attacked.set()

            async with player.on_event(react_to_attack, ("attack_started", "melee")):
                await engage(first_guid)
                await asyncio.wait_for(attacked.wait(), timeout=10)
            combat = player.snapshot()["character"]
            assert combat is not None and combat["alive"] and combat["in_combat"]

            in_combat_health = combat["health"]
            potion_use = await player.use_item(item_guid(HEALING_POTION))
            assert potion_use["result"] in {"started", "launched"}, potion_use
            assert potion_use["spell"] == HEALING_POTION_SPELL
            after_potion = player.snapshot()["character"]
            assert after_potion["in_combat"] is True
            assert await client.wait_until(
                lambda: (
                    inventory_count(HEALING_POTION) == 0
                    and player.snapshot()["character"]["health"] > in_combat_health
                ),
                timeout=10,
            )
            healed = player.snapshot()["character"]
            assert healed["alive"] and healed["in_combat"]
            assert healed["health"] > in_combat_health
            potion_rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT ii.count FROM character_inventory ci "
                "JOIN item_instance ii ON ii.guid = ci.item_guid "
                "WHERE ci.guid = %s AND ii.item_id = %s",
                client.guid,
                HEALING_POTION,
                check=lambda rows: rows == [],
                before=saveall,
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT health FROM characters WHERE guid = %s",
                client.guid,
                check=lambda rows: len(rows) == 1 and rows[0]["health"] > in_combat_health,
                before=saveall,
            )
            server = await saved_character()
            assert server["health"] > in_combat_health
            assert potion_rows == []

            if scored:
                async with asyncio.timeout(45):
                    while True:
                        target = client.objects.get(first_guid)
                        assert target is not None
                        if target.fields.get(F.UNIT_HEALTH, 0) == 0:
                            break
                        assert client.recent_attacker_guids(window_seconds=8.0) <= {first_guid}
                        await player.face(first_guid)
                        await asyncio.sleep(0.25)
                assert await client.wait_until(lambda: bool(player.events(("xp_gained",))))
                pos = target.current_position()
                current = player.snapshot()["character"]["position"]
                if distance(current, {"x": pos.x, "y": pos.y}) > 3:
                    moved = await player.move_to(pos.x, pos.y, pos.z)
                    assert moved["result"] == "arrived", moved
                loot = await player.loot(first_guid)
                assert loot["result"] == "opened" and (loot["items"] or loot["gold"]), loot
                for item in loot["items"]:
                    assert (await player.loot_item(item["slot"]))["result"] == "stored"
                if loot["gold"]:
                    pending_loot = loot["gold"]
                    assert (await player.loot_money())["result"] == "collected"
                    earned_money += pending_loot
                    pending_loot = 0
                await player.release_loot()
                first_mob, second_mob = await find_pair()
                first_guid = int(first_mob["guid"], 16)
                await engage(first_guid)

            stopped_attack = await player.stop_attack()
            assert stopped_attack["result"] == "stopped", stopped_attack
            # Pull a second nearby Kobold so the retreat exercises a bad pull.
            second_guid = int(second_mob["guid"], 16)
            await engage(second_guid)
            deadline = time.monotonic() + 15.0
            wanted = {
                first_guid,
                second_guid,
            }
            while time.monotonic() < deadline:
                snapshot = player.snapshot()
                current = snapshot["character"]
                assert current is not None and current["alive"]
                attackers = client.recent_attacker_guids(window_seconds=8.0)
                close_attackers = attackers & wanted
                if (
                    current["in_combat"]
                    and len(close_attackers) >= 2
                    and current["health"] < current["max_health"]
                ):
                    break
                await asyncio.sleep(0.2)
            else:
                pytest.fail(
                    "retreat did not follow a multi-enemy pull: "
                    f"attackers={sorted(close_attackers)}, in_combat={current['in_combat']}, "
                    f"health={current['health']}/{current['max_health']}"
                )

            before_retreat = player.snapshot()["character"]["position"]
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                current = player.snapshot()["character"]
                assert current is not None and current["alive"]
                if not current["in_combat"]:
                    break
                retreat_move = await player.move_to(
                    retreat["x"], retreat["y"], retreat["z"], max_yards=10
                )
                assert retreat_move["result"] in {"partial", "arrived"}, retreat_move
                await asyncio.sleep(0.3)
            else:
                pytest.fail("character did not leave combat after retreating")

            # Let the server process the final MSG_MOVE_STOP before using the
            # recovery item, and confirm the combat exit remains settled.
            await asyncio.sleep(1.5)
            resting = player.snapshot()["character"]
            assert resting["in_combat"] is False
            assert distance(before_retreat, resting["position"]) > 20.0
            assert resting["health"] < resting["max_health"], resting
            rest_health = resting["health"]
            quest_food = await player.use_item(item_guid(QUEST_FOOD_ITEM))
            assert quest_food["result"] in {"started", "launched"}, quest_food
            assert quest_food["spell"] == QUEST_FOOD_SPELL
            assert await client.wait_until(
                lambda: inventory_count(QUEST_FOOD_ITEM) == 0,
                timeout=10,
            )
            assert await client.wait_until(
                lambda: player.snapshot()["character"]["health"] > rest_health,
                timeout=20,
            )
            recovered = player.snapshot()["character"]
            assert recovered["alive"] and recovered["in_combat"] is False
            assert recovered["health"] > rest_health
            assert recovered["money"] == earned_money

            quest_item_rows = await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT ii.count FROM character_inventory ci "
                "JOIN item_instance ii ON ii.guid = ci.item_guid "
                "WHERE ci.guid = %s AND ii.item_id = %s",
                client.guid,
                QUEST_FOOD_ITEM,
                check=lambda rows: rows == [],
                before=saveall,
            )
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT health FROM characters WHERE guid = %s",
                client.guid,
                check=lambda rows: len(rows) == 1 and rows[0]["health"] > rest_health,
                before=saveall,
            )
            server = await saved_character()
            assert server["map"] == 0 and server["health"] > rest_health
            assert distance(initial["character"]["position"], server) > 20.0
            assert quest_item_rows == []
            assert 0 <= server["money"] <= earned_money
        finally:
            stop_monitor.set()
            await monitor_task
        if monitor_failure is not None:
            raise monitor_failure

        if scored:
            await client.close()
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT money, online FROM characters WHERE guid = %s",
                client.guid,
                check=lambda rows: rows == [{"money": earned_money, "online": 0}],
            )

        assert samples and all(sample["health"] > 0 for sample in samples)
        assert len(server_samples) >= 3
        assert all(sample["health"] > 0 and sample["map"] == 0 for sample in server_samples)
        assert any(sample["in_combat"] for sample in samples)
        assert any(not sample["in_combat"] for sample in samples)
        assert min(sample["health"] for sample in samples) < max(
            sample["health"] for sample in samples
        )
        kinds = [event["kind"] for event in player.events()]
        assert "attack_started" in kinds and "attack_stopped" in kinds
        assert "item_use_result" in kinds
        assert not player.events(("unparsed", "client_error"))

        return {
            "potion_use": potion_use,
            "quest_food": quest_food,
            "samples": samples,
            "rest_health": rest_health,
            "recovered_health": recovered["health"],
        }

    summary = world(scenario, timeout=300 if scored else 240.0)
    assert summary["potion_use"]["spell"] == HEALING_POTION_SPELL
    assert summary["quest_food"]["spell"] == QUEST_FOOD_SPELL
    assert summary["recovered_health"] > summary["rest_health"]

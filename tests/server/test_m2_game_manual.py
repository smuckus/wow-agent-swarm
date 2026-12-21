"""Resolve documented mechanics in the manual and verify them on the live server."""

import asyncio
import contextlib
import math
import time

import pytest

from wowswarm.player import PlayerAPI
from wowswarm.reference import load_manual

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

FOOD_ENTRY = 117
HEARTHSTONE_ENTRY = 6948
HEARTHSTONE_SPELL = 8690


def distance(a: dict, b: dict) -> float:
    return math.dist(
        (a["x"], a["y"], a.get("z", 0.0)),
        (b["x"], b["y"], b.get("z", 0.0)),
    )


@pytest.fixture
def at_innkeeper(query, eventually):
    spawn = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = 'Innkeeper Farley' AND c.map = 0 LIMIT 1",
    )[0]

    def prepare(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET position_x = %s, position_y = %s, position_z = %s "
            "WHERE name = %s",
            spawn["x"] + 1.5,
            spawn["y"],
            spawn["z"],
            name,
        )

    return prepare


async def observed_innkeeper(player: PlayerAPI) -> dict:
    async with asyncio.timeout(10):
        while True:
            innkeeper = next(
                (
                    unit
                    for unit in player.snapshot()["nearby"]
                    if unit.get("is_innkeeper") and unit.get("name") == "Innkeeper Farley"
                ),
                None,
            )
            if innkeeper is not None:
                return innkeeper
            await asyncio.sleep(0.05)


def test_manual_rules_match_live_consumable_and_hearthstone_behavior(
    world, query, eventually, saveall, at_innkeeper, *, scored=False
):
    manual = load_manual()
    item_search = manual.search("consumable stack decrement")
    assert item_search["matches"][0]["id"] == "items_inventory_equipment"
    item_rule = manual.get(item_search["matches"][0]["id"])
    assert item_rule["entry"]["mechanics"]["stack_decrements_after_accepted_use"] is True

    hearth_search = manual.search("Hearthstone cast cooldown")
    assert hearth_search["matches"][0]["id"] == "innkeepers_hearthstones"
    hearth_rule = manual.get(hearth_search["matches"][0]["id"])
    hearth_mechanics = hearth_rule["entry"]["mechanics"]
    cast_seconds = hearth_mechanics["hearthstone_cast_seconds"]
    cooldown_seconds = hearth_mechanics["hearthstone_cooldown_minutes"] * 60
    assert cast_seconds == 10 and cooldown_seconds == 3600

    async def scenario(new_client):
        client = await new_client(before_login=at_innkeeper)
        player = PlayerAPI(client)

        innkeeper = await observed_innkeeper(player)
        bound = await player.bind_home(int(innkeeper["guid"], 16))
        assert bound["result"] == "bound", bound
        assert bound["binder"] == innkeeper["guid"]
        home = {key: value for key, value in bound.items() if key != "result"}
        assert player.snapshot()["home"] == home

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, zone, position_x AS x, position_y AS y, position_z AS z "
            "FROM character_homebind WHERE guid = %s",
            client.guid,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["map"] == home["map_id"]
                and distance(rows[0], home["position"]) < 0.1
            ),
            before=saveall,
        )

        samples: list[dict] = []
        database_samples: list[dict] = []
        stop_monitor = asyncio.Event()
        monitor_failure: BaseException | None = None

        async def monitor() -> None:
            nonlocal monitor_failure
            last_database = 0.0
            while not stop_monitor.is_set():
                try:
                    now = time.monotonic()
                    character = player.snapshot()["character"]
                    if character is None:
                        # Teleports briefly clear the object manager before the
                        # destination character update arrives.
                        await asyncio.sleep(0.1)
                        continue
                    assert character is not None and character["alive"], character
                    assert character["health"] > 0 and character["map_id"] == 0, character
                    samples.append(
                        {
                            "at": now,
                            "position": character["position"],
                            "health": character["health"],
                            "money": character["money"],
                        }
                    )
                    if now - last_database >= 2.0:
                        await asyncio.to_thread(saveall)
                        rows = await asyncio.to_thread(
                            query,
                            "characters",
                            "SELECT map, health, money, position_x AS x, "
                            "position_y AS y, position_z AS z FROM characters WHERE guid = %s",
                            client.guid,
                        )
                        assert len(rows) == 1, rows
                        row = rows[0]
                        assert row["map"] == 0 and row["health"] > 0, row
                        assert row["money"] == 0, row
                        database_samples.append(row)
                        last_database = time.monotonic()
                except BaseException as exc:
                    monitor_failure = exc
                    stop_monitor.set()
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop_monitor.wait(), timeout=0.25)

        monitor_task = asyncio.create_task(monitor())
        try:
            moved = await player.move_to(
                home["position"]["x"],
                home["position"]["y"] + 10,
                home["position"]["z"],
            )
            assert moved["result"] == "arrived", moved
            # Let the server process MSG_MOVE_STOP before starting the cast.
            await asyncio.sleep(1.5)
            before_cast = player.snapshot()["character"]["position"]
            assert distance(before_cast, home["position"]) > 8
            assert player.snapshot()["character"]["health"] > 0

            hearthstone = next(
                item
                for item in player.snapshot()["inventory"]
                if item["entry"] == HEARTHSTONE_ENTRY
            )
            teleports_before = len(player.events(("teleported",)))
            used_stone = await player.use_item(int(hearthstone["guid"], 16))
            assert used_stone["result"] in {"started", "launched"}, used_stone
            assert used_stone["spell"] == HEARTHSTONE_SPELL

            async with asyncio.timeout(cast_seconds + 10):
                while len(player.events(("teleported",))) <= teleports_before:
                    await asyncio.sleep(0.1)
            after_cast = client.position.rounded()
            assert distance(after_cast, home["position"]) < 2, (after_cast, home["position"])
            assert distance(after_cast, before_cast) > 8
            assert await client.wait_until(
                lambda: player.snapshot(radius=5)["character"] is not None, timeout=5.0
            )
            assert player.snapshot(radius=5)["character"]["health"] > 0

            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT category, category_expire_time, UNIX_TIMESTAMP() AS now "
                "FROM character_spell_cooldown WHERE guid = %s AND spell = %s",
                client.guid,
                HEARTHSTONE_SPELL,
                check=lambda rows: (
                    len(rows) == 1
                    and rows[0]["category"] == 89
                    and cooldown_seconds - 120
                    <= rows[0]["category_expire_time"] - rows[0]["now"]
                    <= cooldown_seconds + 120
                ),
                before=saveall,
            )

            count_before = None
            if not scored:
                assert await client.wait_until(
                    lambda: any(
                        item["entry"] == FOOD_ENTRY for item in player.snapshot()["inventory"]
                    ),
                    timeout=5.0,
                )
                food = next(
                    item for item in player.snapshot()["inventory"] if item["entry"] == FOOD_ENTRY
                )
                count_before = food["count"]
                used_food = await player.use_item(int(food["guid"], 16))
                assert used_food["result"] in {"started", "launched"}, used_food
                assert await client.wait_until(
                    lambda: (
                        next(
                            item
                            for item in player.snapshot()["inventory"]
                            if item["entry"] == FOOD_ENTRY
                        )["count"]
                        == count_before - 1
                    )
                )
                assert player.events(("item_changed",))[-1]["count"] == count_before - 1
        finally:
            stop_monitor.set()
            await monitor_task
        if monitor_failure is not None:
            raise monitor_failure
        assert len(samples) >= 20, samples
        assert all(sample["health"] > 0 for sample in samples)
        assert any(distance(sample["position"], home["position"]) > 8 for sample in samples)
        assert any(distance(sample["position"], home["position"]) < 2 for sample in samples)
        assert database_samples

        kinds = [event["kind"] for event in player.events()]
        assert "item_use_result" in kinds
        assert kinds.count("teleported") >= 1
        assert "unparsed" not in kinds and "client_error" not in kinds
        return {
            "food_count": None if count_before is None else count_before - 1,
            "cast_seconds": cast_seconds,
            "cooldown_seconds": cooldown_seconds,
        }

    summary = world(scenario, timeout=90.0)
    assert summary == {
        "food_count": None if scored else 3,
        "cast_seconds": 10,
        "cooldown_seconds": 3600,
    }

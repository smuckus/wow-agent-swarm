"""Bind at an innkeeper and travel home with the normal Hearthstone item."""

import asyncio
import math

import pytest

from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server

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

    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET position_x = %s, position_y = %s, "
            "position_z = %s WHERE name = %s",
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


def hearthstone(player: PlayerAPI) -> dict | None:
    return next(
        (item for item in player.snapshot()["inventory"] if item["entry"] == HEARTHSTONE_ENTRY),
        None,
    )


def test_bind_home_and_hearthstone_teleport(world, eventually, saveall, at_innkeeper):
    async def scenario(new_client):
        client = await new_client(before_login=at_innkeeper)
        player = PlayerAPI(client)
        innkeeper = await observed_innkeeper(player)

        bound = await player.bind_home(int(innkeeper["guid"], 16))
        assert bound["result"] == "bound" and bound["binder"] == innkeeper["guid"], bound
        assert bound["map"] == "eastern_kingdoms" and bound["map_id"] == 0
        assert bound["area"] == "goldshire" and bound["area_id"] == 87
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
                and rows[0]["map"] == 0
                and rows[0]["zone"] == 87
                and distance(rows[0], home["position"]) < 0.1
            ),
            before=saveall,
        )

        moved = await player.move_to(
            home["position"]["x"], home["position"]["y"] + 10, home["position"]["z"]
        )
        assert moved["result"] == "arrived", moved
        # Let the server process MSG_MOVE_STOP before starting the Hearthstone cast.
        await asyncio.sleep(1.5)
        before_use = player.snapshot()["character"]["position"]
        assert distance(before_use, home["position"]) > 8

        stone = hearthstone(player)
        assert stone is not None
        stone_guid = int(stone["guid"], 16)
        assert player.item_cooldowns(stone_guid)[HEARTHSTONE_SPELL]["remaining_ms"] == 0
        teleports_before = len(player.events(("teleported",)))
        used = await player.use_item(stone_guid)
        assert used["result"] in ("started", "launched"), used
        assert used["spell"] == HEARTHSTONE_SPELL, used

        async with asyncio.timeout(20):
            while len(player.events(("teleported",))) <= teleports_before:
                await asyncio.sleep(0.1)
        after_use = client.position.rounded()
        assert distance(after_use, home["position"]) < 2, (after_use, home["position"])
        assert distance(after_use, before_use) > 8

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT spell, category, category_expire_time, UNIX_TIMESTAMP() AS now "
            "FROM character_spell_cooldown WHERE guid = %s AND spell = %s",
            client.guid,
            HEARTHSTONE_SPELL,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["category"] == 89
                and rows[0]["category_expire_time"] > rows[0]["now"]
            ),
            before=saveall,
        )

        cooldown = player.item_cooldowns(stone_guid)[HEARTHSTONE_SPELL]
        assert 3_480_000 < cooldown["remaining_ms"] <= 3_600_000, cooldown
        assert cooldown["source"] in ("server", "client_rules")

        await client.reconnect()
        assert await client.wait_until(
            lambda: (
                player.item_cooldowns(stone_guid).get(HEARTHSTONE_SPELL, {}).get("source")
                == "server"
            )
        ), player.item_cooldowns(stone_guid)
        assert [
            event["kind"] for event in player.events(("home_bound", "player_bound", "teleported"))
        ] == ["player_bound", "home_bound", "teleported"]
        assert player.snapshot()["character"] is not None
        # VMaNGOS records a safe movement position during the current world session.
        assert (
            await player.move_to(
                home["position"]["x"],
                home["position"]["y"] + 10,
                home["position"]["z"],
            )
        )["result"] == "arrived"
        await asyncio.sleep(1)
        before = player.snapshot()["event_sequence"]
        cooldown_before = player.item_cooldowns(stone_guid)[HEARTHSTONE_SPELL]["remaining_ms"]
        assert cooldown_before > 0
        unstuck = await player.unstuck()
        assert unstuck["result"] == "teleported", unstuck
        assert player.events(("teleported",), after=before)
        cooldown_after = player.item_cooldowns(stone_guid)[HEARTHSTONE_SPELL]["remaining_ms"]
        assert 0 < cooldown_after <= cooldown_before
        assert not player.events(("unparsed", "client_error"))

    world(scenario)

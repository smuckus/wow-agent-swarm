"""Discover a flight destination from the flight master and fly there."""

import asyncio
import contextlib
import math
import time

import pytest

from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

FLIGHT_COST = 110
STORMWIND_NODE = 2
SENTINEL_HILL_NODE = 4
SENTINEL_HILL = (-10628.9, 1036.7, 34.1)


@pytest.fixture
def at_dungar(query, eventually):
    spawn = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = 'Dungar Longdrink' AND c.map = 0 LIMIT 1",
    )[0]

    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET money = %s, position_x = %s, position_y = %s, "
            "position_z = %s, known_taxi_mask = %s WHERE name = %s",
            FLIGHT_COST,
            spawn["x"] + 1.5,
            spawn["y"],
            spawn["z"],
            f"{1 << (STORMWIND_NODE - 1) | 1 << (SENTINEL_HILL_NODE - 1)} 0 0 0 0 0 0 0 ",
            name,
        )

    return prepare


async def observed_flightmaster(player: PlayerAPI) -> dict:
    async with asyncio.timeout(10):
        while True:
            flightmaster = next(
                (
                    unit
                    for unit in player.snapshot()["nearby"]
                    if unit.get("name") == "Dungar Longdrink" and unit.get("is_flightmaster")
                ),
                None,
            )
            if flightmaster is not None:
                return flightmaster
            await asyncio.sleep(0.05)


def test_flight_master_discovers_and_flies_to_sentinel_hill(
    world, query, eventually, saveall, at_dungar
):
    async def scenario(new_client):
        # R28: exactly the 110-copper fare is funded on this disposable account.
        client = await new_client(before_login=at_dungar)
        player = PlayerAPI(client)
        flightmaster = await observed_flightmaster(player)
        flightmaster_guid = int(flightmaster["guid"], 16)

        screen = await player.flight_map(flightmaster_guid)
        assert screen["result"] == "opened", screen
        assert screen["flightmaster"] == flightmaster["guid"]
        assert screen["current_node"] == STORMWIND_NODE
        assert [node["node"] for node in screen["known_nodes"]] == [
            STORMWIND_NODE,
            SENTINEL_HILL_NODE,
        ]
        assert screen["known_nodes"][1]["name"] == "Sentinel Hill, Westfall"
        destination = next(
            row for row in screen["destinations"] if row["node"] == SENTINEL_HILL_NODE
        )
        assert destination["cost"] == FLIGHT_COST
        assert 60 <= destination["estimated_seconds"] <= 90
        assert player.snapshot()["flight"]["current_node"] == STORMWIND_NODE

        samples: list[dict] = []
        database_samples: list[dict] = []
        start_position = player.snapshot()["character"]["position"]
        stop_monitor = asyncio.Event()
        monitor_failure: BaseException | None = None

        async def monitor() -> None:
            nonlocal monitor_failure
            last_database = 0.0
            while not stop_monitor.is_set():
                try:
                    now = time.monotonic()
                    character = player.snapshot()["character"]
                    assert character is not None and character["alive"], character
                    assert character["health"] > 0 and character["map_id"] == 0, character
                    samples.append(
                        {
                            "at": now,
                            "health": character["health"],
                            "money": character["money"],
                            "position": character["position"],
                        }
                    )
                    if now - last_database >= 2.0:
                        await asyncio.to_thread(saveall)
                        server = await asyncio.to_thread(
                            query,
                            "characters",
                            "SELECT map, health, money, position_x AS x, "
                            "position_y AS y, position_z AS z FROM characters WHERE guid = %s",
                            client.guid,
                        )
                        assert len(server) == 1, server
                        row = server[0]
                        assert row["map"] == 0 and row["health"] > 0, row
                        assert row["money"] in {0, FLIGHT_COST}, row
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
            flight = await player.fly_to(flightmaster_guid, SENTINEL_HILL_NODE)
        finally:
            stop_monitor.set()
            await monitor_task
        if monitor_failure is not None:
            raise monitor_failure
        assert flight["result"] == "arrived", flight
        assert flight["from_node"] == STORMWIND_NODE
        assert flight["to_node"] == SENTINEL_HILL_NODE
        assert flight["cost"] == FLIGHT_COST and flight["money_spent"] == FLIGHT_COST
        assert flight["position"] is not None
        assert (
            math.dist(
                (flight["position"]["x"], flight["position"]["y"], flight["position"]["z"]),
                SENTINEL_HILL,
            )
            < 10
        )
        assert player.snapshot()["character"]["money"] == 0
        assert len(samples) >= 20, samples
        assert all(sample["health"] > 0 for sample in samples)
        assert any(sample["money"] == 0 for sample in samples)
        assert database_samples
        assert any(
            math.dist(
                (row["x"], row["y"], row["z"]),
                (
                    start_position["x"],
                    start_position["y"],
                    start_position["z"],
                ),
            )
            > 100.0
            for row in database_samples
        )

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, position_x, position_y, position_z, money FROM characters WHERE guid = %s",
            client.guid,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["map"] == 0
                and rows[0]["money"] == 0
                and math.dist(
                    (rows[0]["position_x"], rows[0]["position_y"], rows[0]["position_z"]),
                    SENTINEL_HILL,
                )
                < 10
            ),
            before=saveall,
        )
        assert [
            event["kind"]
            for event in player.events(("flight_map", "flight_started", "flight_arrived"))
        ] == ["flight_map", "flight_started", "flight_arrived"]
        assert player.events(("teleported",))
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=150.0)

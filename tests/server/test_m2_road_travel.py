"""Longrun road-following baseline across an adjacent-zone boundary."""

import asyncio
import itertools
import math
import os
import statistics
from pathlib import Path

import pytest

from wowswarm.dashboard.areas import AreaLookup
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI
from wowswarm.roads import RoadBook

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

CHARACTERS = 5
GOLDSHIRE_START = (-9472.7, 6.2)
TARGET_ZONE = "Westfall"


def distance_to_polyline(points, x: float, y: float) -> float:
    best = math.inf
    for (ax, ay), (bx, by) in itertools.pairwise(points):
        dx, dy = bx - ax, by - ay
        length_sq = dx * dx + dy * dy
        if length_sq <= 1e-12:
            distance = math.hypot(x - ax, y - ay)
        else:
            t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / length_sq))
            distance = math.hypot(x - (ax + t * dx), y - (ay + t * dy))
        best = min(best, distance)
    return best


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return ordered[index]


async def wait_innkeeper(player: PlayerAPI, name: str, *, radius: float) -> dict:
    async with asyncio.timeout(15):
        while True:
            unit = next(
                (
                    item
                    for item in player.snapshot(radius=radius)["nearby"]
                    if item.get("is_innkeeper") and item.get("name") == name
                ),
                None,
            )
            if unit is not None:
                return unit
            await asyncio.sleep(0.1)


@pytest.fixture
def road_setup(query, eventually, settings):
    rows = query(
        "mangos",
        "SELECT t.name, AVG(c.position_x) AS x, AVG(c.position_y) AS y, "
        "AVG(c.position_z) AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND t.name IN ('Innkeeper Farley', 'Innkeeper Heather') "
        "GROUP BY t.name",
    )
    innkeepers = {row["name"]: row for row in rows}
    if set(innkeepers) != {"Innkeeper Farley", "Innkeeper Heather"}:
        pytest.skip(f"expected Goldshire and Sentinel Hill innkeepers, got {innkeepers}")

    book = RoadBook(settings.data_dir)
    if book.map(0) is None:
        pytest.skip("prebaked road data is missing; run scripts/server roads")

    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    try:
        start_z = nav.height(0, (*GOLDSHIRE_START, 500.0), search=1000.0)
    except NavigationError as exc:
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(f"navigation service required: {exc}")
        pytest.skip(f"no navigation service: {exc}")
    if start_z is None:
        reason = "navigation service has no ground under the Goldshire road start"
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(reason)
        pytest.skip(reason)

    start = (*GOLDSHIRE_START, float(start_z))
    farley = innkeepers["Innkeeper Farley"]
    heather = innkeepers["Innkeeper Heather"]
    assert math.dist(start[:2], (farley["x"], farley["y"])) < 20.0

    route = book.route(0, start[0], start[1], heather["x"], heather["y"])
    assert route["found"] is True, route
    assert route["distance"] > 1500.0

    def prepare(name: str) -> None:
        eventually(
            "characters",
            "SELECT guid FROM characters WHERE name = %s",
            name,
        )
        rows = query("characters", "SELECT guid FROM characters WHERE name = %s", name)
        if not rows:
            raise AssertionError(f"character {name!r} was not created")
        # Keep the disposable characters alive against low-level mobs without
        # changing any global server or economy settings.
        query(
            "characters",
            "UPDATE characters SET level = 30, health = 65535, power1 = 65535, "
            "position_x = %s, position_y = %s, position_z = %s WHERE name = %s",
            *start,
            name,
        )

    lookup = (
        AreaLookup(Path(settings.data_dir) / "mangosd/extracted-data")
        if settings.data_dir
        else None
    )
    return {
        "book": book,
        "route": route,
        "start": start,
        "farley": farley,
        "heather": heather,
        "prepare": prepare,
        "lookup": lookup,
    }


def test_five_characters_follow_the_road_between_adjacent_zone_innkeepers(
    world, eventually, saveall, road_setup
):
    start = road_setup["start"]
    heather = road_setup["heather"]
    route = road_setup["route"]
    lookup = road_setup["lookup"]
    if lookup is not None:
        start_zone = lookup.locate(0, {"x": start[0], "y": start[1]})
        target_zone = lookup.locate(0, {"x": heather["x"], "y": heather["y"]})
        assert start_zone and start_zone["zone_id"] == 12  # Elwynn Forest
        assert target_zone and target_zone["zone_id"] == 40  # Westfall

    async def travel(client) -> dict:
        player = PlayerAPI(client)
        start_innkeeper = await wait_innkeeper(player, "Innkeeper Farley", radius=30)
        samples: list[tuple[float, float, float, str | None]] = []
        stop = False

        async def sample_loop() -> None:
            while not stop:
                position = client.position
                if position is not None:
                    roads = client.nearby_roads(60)
                    road_distance = roads.get("distance")
                    zone = None
                    if lookup is not None:
                        location = lookup.locate(0, {"x": position.x, "y": position.y})
                        zone = location["zone"] if location else None
                    samples.append(
                        (
                            position.x,
                            position.y,
                            math.inf if road_distance is None else float(road_distance),
                            zone,
                        )
                    )
                await asyncio.sleep(0.5)

        sampler = asyncio.create_task(sample_loop())
        try:
            result = await player.travel_road_to(heather["x"], heather["y"], heather["z"])
        finally:
            stop = True
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        end_innkeeper = await wait_innkeeper(player, "Innkeeper Heather", radius=10)
        return {
            "client": client,
            "start_innkeeper": start_innkeeper,
            "end_innkeeper": end_innkeeper,
            "result": result,
            "samples": samples,
            "final": client.position,
        }

    async def scenario(new_client):
        clients = [await new_client(before_login=road_setup["prepare"]) for _ in range(CHARACTERS)]
        outcomes = await asyncio.gather(*(travel(client) for client in clients))
        names = [outcome["client"].character.name for outcome in outcomes]

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT name, map, position_x AS x, position_y AS y, position_z AS z "
            f"FROM characters WHERE name IN ({', '.join(['%s'] * len(names))})",
            *names,
            check=lambda rows: (
                len(rows) == len(names)
                and all(
                    row["map"] == 0
                    and math.dist(
                        (row["x"], row["y"], row["z"]),
                        (heather["x"], heather["y"], heather["z"]),
                    )
                    < 5.0
                    for row in rows
                )
            ),
            before=saveall,
        )
        return outcomes

    outcomes = world(scenario, timeout=600.0)

    for outcome in outcomes:
        assert outcome["start_innkeeper"]["name"] == "Innkeeper Farley"
        assert outcome["end_innkeeper"]["name"] == "Innkeeper Heather"
        result = outcome["result"]
        assert result["result"] == "arrived", result
        assert result["road_distance"] > 1500.0, result
        assert result["distance_to_goal"] <= 5.0, result
        final = outcome["final"]
        assert final is not None
        assert (
            math.dist(
                (final.x, final.y, final.z),
                (heather["x"], heather["y"], heather["z"]),
            )
            < 5.0
        )

        samples = outcome["samples"]
        mid = [
            item
            for item in samples
            if math.dist(item[:2], start[:2]) > 80.0
            and math.dist(item[:2], (heather["x"], heather["y"])) > 80.0
        ]
        assert len(mid) >= 100, (
            f"{outcome['client'].character.name} sampled only {len(mid)} mid-route points"
        )
        planned_distances = [
            distance_to_polyline(route["points"], item[0], item[1]) for item in mid
        ]
        nearest_road = [item[2] for item in mid]
        assert statistics.median(planned_distances) <= 8.0
        assert percentile(planned_distances, 0.90) <= 20.0
        assert statistics.median(nearest_road) <= 8.0
        assert percentile(nearest_road, 0.90) <= 15.0
        if lookup is not None:
            observed_zones = {item[3] for item in samples if item[3]}
            assert "Elwynn Forest" in observed_zones
            assert TARGET_ZONE in observed_zones

        kinds = [event["kind"] for event in outcome["client"].journal.query()]
        assert "road_started" in kinds and "road_finished" in kinds
        assert "move_failed" not in kinds

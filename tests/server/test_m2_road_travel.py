"""Longrun road-following baseline across five adjacent-zone boundaries."""

import asyncio
import itertools
import math
import os
import statistics
from dataclasses import dataclass
from pathlib import Path

import pytest

from wowswarm.client.objects import F
from wowswarm.dashboard.areas import AreaLookup
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI
from wowswarm.roads import RoadBook

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@dataclass(frozen=True)
class RoadRoute:
    start_name: str
    end_name: str
    start_zone: str
    end_zone: str
    map_id: int
    race: str


ROUTES = (
    RoadRoute(
        "Innkeeper Farley",
        "Innkeeper Heather",
        "Elwynn Forest",
        "Westfall",
        0,
        "human",
    ),
    RoadRoute(
        "Innkeeper Renee",
        "Innkeeper Bates",
        "Tirisfal Glades",
        "Silverpine Forest",
        0,
        "undead",
    ),
    RoadRoute(
        "Innkeeper Kauth",
        "Innkeeper Byula",
        "Mulgore",
        "The Barrens",
        1,
        "tauren",
    ),
    RoadRoute(
        "Innkeeper Boorand Plainswind",
        "Innkeeper Grosk",
        "The Barrens",
        "Durotar",
        1,
        "orc",
    ),
    RoadRoute(
        "Innkeeper Shaussiy",
        "Innkeeper Kimlya",
        "Darkshore",
        "Ashenvale",
        1,
        "night_elf",
    ),
)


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


DIAGNOSTIC_EVENTS = (
    "move_interrupted",
    "move_failed",
    "action_failed",
    "road_failed",
    "client_error",
    "unparsed",
)


async def wait_innkeeper(player: PlayerAPI, name: str, *, radius: float, label: str = "") -> dict:
    try:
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
    except TimeoutError as exc:
        snapshot = player.snapshot(radius=max(radius, 30.0))
        nearby = [
            (item.get("name"), round(float(item.get("distance", 0.0)), 1))
            for item in snapshot["nearby"][:12]
        ]
        errors = player.events(DIAGNOSTIC_EVENTS)[-8:]
        raise AssertionError(
            f"{label}: did not see {name} within {radius} yards at "
            f"{snapshot['character']['position']}; nearby={nearby}; errors={errors}"
        ) from exc


@pytest.fixture
def road_setup(query, eventually, settings):
    names = sorted({name for route in ROUTES for name in (route.start_name, route.end_name)})
    placeholders = ", ".join(["%s"] * len(names))
    rows = query(
        "mangos",
        "SELECT t.name, c.map, AVG(c.position_x) AS x, AVG(c.position_y) AS y, "
        "AVG(c.position_z) AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        f"WHERE t.name IN ({placeholders}) "
        "GROUP BY t.name, c.map",
        *names,
    )
    innkeepers = {(row["name"], row["map"]): row for row in rows}
    missing = [
        f"{route.map_id}:{name}"
        for route in ROUTES
        for name in (route.start_name, route.end_name)
        if (name, route.map_id) not in innkeepers
    ]
    if missing:
        pytest.skip(f"missing expected innkeepers: {missing}")

    book = RoadBook(settings.data_dir)
    for map_id in {route.map_id for route in ROUTES}:
        if book.map(map_id) is None:
            pytest.skip(f"prebaked road data for map {map_id} is missing; run scripts/server roads")

    lookup = (
        AreaLookup(Path(settings.data_dir) / "mangosd/extracted-data")
        if settings.data_dir
        else None
    )
    prepared = []
    for spec in ROUTES:
        start = innkeepers[(spec.start_name, spec.map_id)]
        end = innkeepers[(spec.end_name, spec.map_id)]
        if lookup is not None:
            start_location = lookup.locate(spec.map_id, {"x": start["x"], "y": start["y"]})
            end_location = lookup.locate(spec.map_id, {"x": end["x"], "y": end["y"]})
            assert start_location and start_location["zone"] == spec.start_zone, start_location
            assert end_location and end_location["zone"] == spec.end_zone, end_location

        road_route = book.route(spec.map_id, start["x"], start["y"], end["x"], end["y"])
        assert road_route["found"] is True, (spec, road_route)
        assert road_route["distance"] > 500.0, (spec, road_route)
        assert road_route["start_distance"] > 5.0, (spec, road_route)
        assert road_route["goal_distance"] > 5.0, (spec, road_route)

        def make_prepare(map_id: int, start_row: dict):
            def prepare(name: str) -> None:
                eventually(
                    "characters",
                    "SELECT guid FROM characters WHERE name = %s",
                    name,
                )
                rows = query(
                    "characters",
                    "SELECT guid FROM characters WHERE name = %s",
                    name,
                )
                if not rows:
                    raise AssertionError(f"character {name!r} was not created")
                # Keep disposable characters alive against low-level mobs without
                # changing any global server or economy settings (R28).
                query(
                    "characters",
                    "UPDATE characters SET level = 30, health = 65535, power1 = 65535, "
                    "map = %s, position_x = %s, position_y = %s, position_z = %s "
                    "WHERE name = %s",
                    map_id,
                    start_row["x"],
                    start_row["y"],
                    start_row["z"],
                    name,
                )

            return prepare

        prepared.append(
            {
                "spec": spec,
                "start": start,
                "end": end,
                "route": road_route,
                "prepare": make_prepare(spec.map_id, start),
            }
        )

    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    probe = prepared[0]
    try:
        nav.height(
            probe["spec"].map_id,
            (probe["start"]["x"], probe["start"]["y"], probe["start"]["z"]),
            search=200.0,
        )
    except NavigationError as exc:
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(f"navigation service required: {exc}")
        pytest.skip(f"no navigation service: {exc}")

    return {"routes": prepared, "lookup": lookup}


def test_five_characters_follow_roads_between_distinct_adjacent_zone_innkeepers(
    world, eventually, saveall, road_setup
):
    lookup = road_setup["lookup"]

    async def prepare_client(new_client, item: dict):
        spec = item["spec"]
        return await new_client(
            race=spec.race,
            class_="warrior",
            before_login=item["prepare"],
            gm_speed=4,
        )

    async def travel(client, item: dict) -> dict:
        player = PlayerAPI(client)
        spec = item["spec"]
        start = item["start"]
        end = item["end"]
        route = item["route"]
        map_id = spec.map_id

        route_label = f"{spec.start_name} -> {spec.end_name}"
        start_innkeeper = await wait_innkeeper(
            player, spec.start_name, radius=30, label=route_label
        )
        initial_roads = client.nearby_roads(300)
        assert initial_roads["available"] is True, initial_roads
        assert initial_roads["on_road"] is False, initial_roads
        assert initial_roads["distance"] > 5.0, initial_roads

        def observe(
            road_distance: float | None = None,
        ) -> tuple[float, float, float, str | None, int]:
            position = client.position
            assert position is not None
            if road_distance is None:
                roads = client.nearby_roads(60)
                road_distance = roads.get("distance")
            zone = None
            if lookup is not None:
                location = lookup.locate(map_id, {"x": position.x, "y": position.y})
                zone = location["zone"] if location else None
            health = int(client.me.fields.get(F.UNIT_HEALTH, 0)) if client.me is not None else 0
            return (
                position.x,
                position.y,
                math.inf if road_distance is None else float(road_distance),
                zone,
                health,
            )

        samples = [observe()]
        stop = False
        sample_interval = min(0.5, 5.0 / max(client.run_speed, 7.0))

        async def sample_loop() -> None:
            while not stop:
                await asyncio.sleep(sample_interval)
                if not stop:
                    samples.append(observe())

        sampler = asyncio.create_task(sample_loop())
        try:
            result = await player.travel_road_to(end["x"], end["y"], end["z"])
        finally:
            stop = True
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        assert result["result"] == "arrived", (
            route_label,
            result,
            player.snapshot(radius=30)["character"],
            player.events(DIAGNOSTIC_EVENTS)[-8:],
        )
        end_innkeeper = await wait_innkeeper(player, spec.end_name, radius=15, label=route_label)
        final_roads = client.nearby_roads(300)
        assert final_roads["available"] is True, final_roads
        road_connections = client.travel_graph(mode="road")["connections"]
        final_sample = observe(final_roads["distance"])
        if math.dist(samples[-1][:2], final_sample[:2]) > 0.05:
            samples.append(final_sample)
        else:
            samples[-1] = final_sample
        return {
            "client": client,
            "spec": spec,
            "start": start,
            "end": end,
            "route": route,
            "start_innkeeper": start_innkeeper,
            "end_innkeeper": end_innkeeper,
            "result": result,
            "samples": samples,
            "final": client.position,
            "road_connections": road_connections,
        }

    async def scenario(new_client):
        clients = []
        for item in road_setup["routes"]:
            client = await prepare_client(new_client, item)
            clients.append((client, item))
        outcomes = await asyncio.gather(*(travel(client, item) for client, item in clients))
        by_name = {outcome["client"].character.name: outcome for outcome in outcomes}

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT name, map, position_x AS x, position_y AS y, position_z AS z "
            f"FROM characters WHERE name IN ({', '.join(['%s'] * len(by_name))})",
            *by_name,
            check=lambda rows: (
                len(rows) == len(by_name)
                and all(
                    row["map"] == by_name[row["name"]]["spec"].map_id
                    and math.dist(
                        (row["x"], row["y"], row["z"]),
                        (
                            by_name[row["name"]]["end"]["x"],
                            by_name[row["name"]]["end"]["y"],
                            by_name[row["name"]]["end"]["z"],
                        ),
                    )
                    < 5.0
                    for row in rows
                )
            ),
            before=saveall,
        )
        return outcomes

    outcomes = world(scenario, timeout=1000.0)

    starts = {outcome["spec"].start_name for outcome in outcomes}
    ends = {outcome["spec"].end_name for outcome in outcomes}
    assert len(starts) == len(ROUTES)
    assert len(ends) == len(ROUTES)
    assert starts.isdisjoint(ends)

    for outcome in outcomes:
        spec = outcome["spec"]
        route = outcome["route"]
        assert outcome["start_innkeeper"]["name"] == spec.start_name
        assert outcome["end_innkeeper"]["name"] == spec.end_name
        result = outcome["result"]
        assert result["result"] == "arrived", result
        assert result["road_distance"] == pytest.approx(route["distance"], abs=0.11), result
        assert result["start_distance"] > 5.0, result
        assert result["goal_distance"] > 5.0, result
        assert result["distance_to_goal"] <= 5.0, result
        assert result["entry"] == route["points"][0], result
        assert result["exit"] == route["points"][-1], result

        final = outcome["final"]
        assert final is not None
        end = outcome["end"]
        assert math.dist((final.x, final.y, final.z), (end["x"], end["y"], end["z"])) < 5.0

        samples = outcome["samples"]
        assert all(sample[4] > 0 for sample in samples), (
            spec.start_name,
            [sample for sample in samples if sample[4] <= 0][:3],
        )
        planned_distances = [
            distance_to_polyline(route["points"], item[0], item[1]) for item in samples
        ]
        on_route = [index for index, distance in enumerate(planned_distances) if distance <= 8.0]
        assert on_route, f"{spec.start_name} never reached its road"
        entry_index, exit_index = on_route[0], on_route[-1]
        assert entry_index > 0, f"{spec.start_name} did not start off-road"
        assert exit_index < len(samples) - 1, f"{spec.end_name} did not require an off-road exit"
        assert any(distance > 8.0 for distance in planned_distances[:entry_index])
        assert any(distance > 8.0 for distance in planned_distances[exit_index + 1 :])

        core = samples[entry_index : exit_index + 1]
        core_planned = planned_distances[entry_index : exit_index + 1]
        assert len(core) >= max(40, int(route["distance"] / 20.0)), (
            f"{spec.start_name} sampled only {len(core)} on-road points"
        )
        nearest_road = [item[2] for item in core if math.isfinite(item[2])]
        assert len(nearest_road) >= int(len(core) * 0.95), (
            f"{spec.start_name} repeatedly left road visibility while following the route"
        )
        assert statistics.median(core_planned) <= 8.0
        assert percentile(core_planned, 0.90) <= 20.0
        assert statistics.median(nearest_road) <= 8.0
        assert percentile(nearest_road, 0.90) <= 15.0

        if lookup is not None:
            observed_zones = {item[3] for item in samples if item[3]}
            assert observed_zones == {spec.start_zone, spec.end_zone}

        kinds = [event["kind"] for event in outcome["client"].journal.query()]
        assert "road_started" in kinds and "road_finished" in kinds
        assert "move_failed" not in kinds
        road_connections = outcome["road_connections"]
        visible = [row for row in road_connections if "road_visibility" in row["sources"]]
        traversed = [row for row in road_connections if "road_following" in row["sources"]]
        assert visible, f"{spec.start_name} recorded no visible road segments"
        assert all(row["directionality"] == "bidirectional" for row in visible)
        assert all(row["known_endpoints"]["source"] == "position" for row in visible)
        assert len(traversed) == 1, traversed
        assert traversed[0]["status"] == "verified"
        assert traversed[0]["confidence"] == 1.0
        assert traversed[0]["schedules"]["length_yards"] == pytest.approx(
            route["distance"], abs=0.11
        )
        assert traversed[0]["outcomes"][-1]["result"] == "arrived"


async def follow_until_settlement(player: PlayerAPI) -> tuple[dict, int]:
    """Follow the current heading, taking the straightest unused local branch."""
    crossed_junctions = 0
    seen_segments: set[int] = set()
    segment = None
    heading = None
    travelled = 0.0
    for _ in range(40):
        outcome = await player.follow_road(heading, max_yards=150, segment=segment)
        assert outcome["result"] in {"arrived", "partial"}, outcome
        travelled += outcome["road_distance"]
        seen_segments.update(outcome["segments"])
        snapshot = player.snapshot(radius=90)
        assert snapshot["character"]["alive"]
        if inn := next(
            (unit for unit in snapshot["nearby"] if unit.get("is_innkeeper") and unit.get("name")),
            None,
        ):
            p = inn["position"]
            result = await player.move_to(p["x"], p["y"], p["z"])
            assert result["result"] == "arrived", result
            return inn, crossed_junctions

        if outcome["stopped"] == "junction":
            junction = next(
                row
                for row in snapshot["roads"]["junctions"]
                if row["id"] == outcome["junction"]["id"]
            )
            incoming = next(
                row for row in junction["bearings"] if row["segment"] == outcome["segments"][-1]
            )
            forward = incoming["bearing"] + math.pi
            choices = [row for row in junction["bearings"] if row["segment"] not in seen_segments]
            assert choices, (travelled, outcome)
            branch = min(
                choices,
                key=lambda row: abs(math.remainder(row["bearing"] - forward, math.tau)),
            )
            heading, segment = branch["bearing"], branch["segment"]
            crossed_junctions += 1
        else:
            assert outcome["stopped"] == "max_yards", (travelled, outcome)
            heading, segment = snapshot["character"]["position"]["o"], outcome["segments"][-1]
    pytest.fail(f"no settlement observed after {travelled:.0f} yards")


@pytest.fixture
def unknown_road_start(settings, eventually, query):
    # Start on a road in Westfall looking along it. The policy receives a
    # player client only. Its destination is whichever innkeeper becomes visible.
    x, y, facing = -9826.80, 887.68, 5.2032
    z = Navigator(settings.navigation_url).height(0, (x, y, 80.0), search=100.0)
    assert z is not None

    def prepare(name, *, scored=False):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        resources = "" if scored else "health = 65535, "
        query(
            "characters",
            f"UPDATE characters SET level = 24, {resources}position_x = %s, "
            "position_y = %s, position_z = %s, orientation = %s WHERE name = %s",
            x,
            y,
            z,
            facing,
            name,
        )

    return prepare


def test_follow_an_unknown_road_to_a_settlement(
    world, unknown_road_start, eventually, saveall, *, scored=False
):
    async def scenario(new_client):
        client = await new_client(
            class_="warrior",
            before_login=lambda name: unknown_road_start(name, scored=scored),
            gm_speed=None if scored else 4,
        )
        player = PlayerAPI(client)
        assert player.nearby_roads()["available"]
        assert not player.travel_places(name="Goldshire")
        assert not any(unit.get("is_innkeeper") for unit in player.snapshot()["nearby"])
        # The queued subscriber stays live for the whole scripted traversal.
        learned = []

        async def record_clue(event):
            learned.append(event)

        async with player.on_event(
            record_clue, ("travel_connection_learned", "travel_connection_verified")
        ):
            inn, junctions = await follow_until_settlement(player)
            assert junctions >= 1
            assert inn["name"] == "Innkeeper Farley"
            assert any(
                event.data["connection"]["mode"] in ("road", "overland") for event in learned
            )
            p = inn["position"]
            await asyncio.to_thread(
                eventually,
                "characters",
                "SELECT zone, position_x AS x, position_y AS y FROM characters WHERE guid = %s",
                client.guid,
                check=lambda rows: (
                    len(rows) == 1
                    and rows[0]["zone"] == 12
                    and math.hypot(rows[0]["x"] - p["x"], rows[0]["y"] - p["y"]) <= 5
                ),
                before=saveall,
            )
        assert not player.events(("unparsed", "client_error"))

    world(scenario, timeout=1200 if scored else 360)

"""Live road regressions across all six starting zones and their nearby settlements."""

import math
from dataclasses import dataclass
from pathlib import Path

import pytest

from wowswarm.dashboard.areas import AreaLookup
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.roads import RoadBook

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@dataclass(frozen=True)
class Site:
    place: str
    anchor: str
    zone: str
    map_id: int
    race: str


SITES = (
    Site("northshire", "Marshal McBride", "Elwynn Forest", 0, "human"),
    Site("goldshire", "Innkeeper Farley", "Elwynn Forest", 0, "human"),
    Site("eastvale", "Guard Thomas", "Elwynn Forest", 0, "human"),
    Site("coldridge", "Sten Stoutarm", "Dun Morogh", 0, "dwarf"),
    Site("kharanos", "Innkeeper Belm", "Dun Morogh", 0, "gnome"),
    Site("amberstill", "Veron Amberstill", "Dun Morogh", 0, "dwarf"),
    Site("shadowglen", "Conservator Ilthalaine", "Teldrassil", 1, "night_elf"),
    Site("dolanaar", "Innkeeper Keldamyr", "Teldrassil", 1, "night_elf"),
    Site("lake-alameth", "Denalan", "Teldrassil", 1, "night_elf"),
    Site("valley-of-trials", "Gornek", "Durotar", 1, "orc"),
    Site("razor-hill", "Innkeeper Grosk", "Durotar", 1, "orc"),
    Site("senjin", "Master Gadrin", "Durotar", 1, "troll"),
    Site("deathknell", "Undertaker Mordo", "Tirisfal Glades", 0, "undead"),
    Site("brill", "Innkeeper Renee", "Tirisfal Glades", 0, "undead"),
    Site("bulwark", "Deathguard Linnea", "Tirisfal Glades", 0, "undead"),
    Site("red-cloud-mesa", "Grull Hawkwind", "Mulgore", 1, "tauren"),
    Site("bloodhoof", "Innkeeper Kauth", "Mulgore", 1, "tauren"),
    Site("mulgore-narrows", "Morin Cloudstalker", "Mulgore", 1, "tauren"),
)
LEG = 18
MODES = (
    "bounded-follow",
    "continue-same-heading",
    "intentional-reverse",
    "road-to-coordinate",
    "resume-bounded-travel",
    "join-road-from-offroad",
)
LOOP_STARTS = (
    (-9019.2, -34.13, 87.98),
    (-9043.2, -86.67, 88.41),
)


@dataclass(frozen=True)
class LocalRoute:
    start: tuple[float, float, float]
    halfway: tuple[float, float]
    end: tuple[float, float, float]
    offroad: tuple[float, float, float]
    heading: float


@pytest.fixture(scope="session")
def road_assets(settings):
    assert settings.data_dir and settings.navigation_url
    return (
        RoadBook(settings.data_dir),
        Navigator(settings.navigation_url),
        AreaLookup(Path(settings.data_dir) / "mangosd/extracted-data"),
    )


@pytest.fixture
def local_route(site, road_assets, query):
    """Choose a fixed local corridor from the source graph and independently check its mesh."""
    book, nav, areas = road_assets
    rows = query(
        "mangos",
        "SELECT DISTINCT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE t.name = %s AND c.map = %s ORDER BY x, y, z",
        site.anchor,
        site.map_id,
    )
    assert rows, site
    anchor = rows[0]
    raw = book.map(site.map_id)
    assert raw is not None
    for road in raw.nearest_segments(anchor["x"], anchor["y"], 325)[:45]:
        segment = road["segment"]
        # Interior points avoid treating the direction on an adjacent road as this road's bearing.
        for a, b in zip(segment.points, segment.points[1:], strict=False):
            if math.dist(a, b) < 5:
                continue
            x, y = ((v + w) / 2 for v, w in zip(a, b, strict=True))
            if math.dist((x, y), (anchor["x"], anchor["y"])) > 325:
                continue
            area = areas.locate(site.map_id, {"x": x, "y": y})
            if not area or area["zone"] != site.zone:
                continue
            start = nav.nearest(site.map_id, (x, y, anchor["z"]), search=(3, 3, 55))
            if start is None or math.dist(start[:2], (x, y)) > 2:
                continue
            forward = math.atan2(b[1] - a[1], b[0] - a[0])
            for heading in (forward, forward + math.pi):
                hop = raw.trace(*start[:2], heading, max_yards=LEG, stop_at_junction=False)
                full = raw.trace(*start[:2], heading, max_yards=2 * LEG, stop_at_junction=False)
                if not all(
                    trace.get("found") and trace["stopped"] == "max_yards" for trace in (hop, full)
                ):
                    continue
                halfway = tuple(hop["points"][-1])
                end = nav.nearest(site.map_id, (*full["points"][-1], start[2]), search=(3, 3, 15))
                if end is None or math.dist(end[:2], full["points"][-1]) > 2:
                    continue
                if math.dist(start[:2], end[:2]) < 31 or math.dist(start[:2], halfway) < 15:
                    continue
                path = nav.path(site.map_id, start, end)
                if path.status != "complete" or path.length > 45:
                    continue
                for side in (1, -1):
                    candidate = (
                        x - side * 9 * math.sin(heading),
                        y + side * 9 * math.cos(heading),
                        start[2],
                    )
                    offroad = nav.nearest(site.map_id, candidate, search=(2, 2, 8))
                    if offroad is None:
                        continue
                    nearby = raw.nearby(*offroad[:2], 15)
                    if (
                        nearby["distance"] is not None
                        and nearby["distance"] >= 5
                        and nav.path(site.map_id, offroad, start).status == "complete"
                    ):
                        return LocalRoute(start, halfway, end, offroad, heading)
    pytest.fail(f"missing a distinct walkable reference corridor near {site.place}: {anchor}")


def prepare_position(query, eventually, map_id, xyz):
    def prepare(name):
        # Disposable characters only. Level avoids unrelated low-level aggro on the route.
        rows = eventually(
            "characters",
            "SELECT guid, online FROM characters WHERE name = %s",
            name,
            timeout=15,
        )
        assert len(rows) == 1 and rows[0]["online"] == 0, rows
        query(
            "characters",
            "UPDATE characters SET level = 40, health = 65535, power1 = 65535, "
            "map = %s, position_x = %s, position_y = %s, position_z = %s WHERE guid = %s",
            map_id,
            *xyz,
            rows[0]["guid"],
        )

    return prepare


async def confirm_saved_position(client, eventually):
    position = (client.position.x, client.position.y, client.position.z)
    guid, map_id = client.guid, client.map_id
    await client.close()
    eventually(
        "characters",
        "SELECT map, online, position_x AS x, position_y AS y, position_z AS z "
        "FROM characters WHERE guid = %s",
        guid,
        check=lambda rows: (
            bool(rows)
            and rows[0]["online"] == 0
            and rows[0]["map"] == map_id
            and math.dist(tuple(rows[0][axis] for axis in ("x", "y", "z")), position) < 3
        ),
        timeout=20,
    )


class LoginTimeout(Exception):
    """The route fixture timed out before entering the world."""


async def enter_route(new_client, **kwargs):
    try:
        return await new_client(**kwargs)
    except TimeoutError as error:
        raise LoginTimeout from error


def run_route(world, scenario, *, timeout):
    # A fresh account and client retry a transient world login once. The world
    # fixture closes the previous connection before trying again.
    try:
        world(scenario, timeout=timeout)
    except LoginTimeout:
        world(scenario, timeout=timeout)


def actual_xy(client):
    return client.position.x, client.position.y


@pytest.mark.parametrize("site", SITES, ids=lambda site: site.place)
@pytest.mark.parametrize("mode", MODES)
def test_starter_zone_road_travel(world, query, eventually, site, local_route, mode):
    route = local_route

    async def scenario(new_client):
        initial = route.offroad if mode == "join-road-from-offroad" else route.start
        client = await enter_route(
            new_client,
            race=site.race,
            class_="warrior",
            before_login=prepare_position(query, eventually, site.map_id, initial),
        )
        player = PlayerAPI(client)
        assert math.dist(actual_xy(client), initial[:2]) < 2
        assert player.snapshot()["character"]["location"]["zone"] == site.zone

        async def follow(heading):
            result = await player.follow_road(heading, max_yards=LEG, stop_at_junction=False)
            assert result["result"] == "partial" and result["stopped"] == "max_yards", result
            assert result["requested_road_distance"] == LEG
            assert LEG - 2 <= result["road_distance"] <= LEG + 0.1, result

        if mode in {"bounded-follow", "continue-same-heading", "intentional-reverse"}:
            await follow(route.heading)
            assert math.dist(actual_xy(client), route.halfway) < 5
            if mode == "continue-same-heading":
                await follow(route.heading)
                assert math.dist(actual_xy(client), route.end[:2]) < 6
            elif mode == "intentional-reverse":
                await follow(route.heading + math.pi)
                assert math.dist(actual_xy(client), route.start[:2]) < 6
        else:
            if mode == "resume-bounded-travel":
                first = await player.travel_road_to(*route.end, max_yards=LEG)
                assert first["result"] == "partial" and first["stopped"] == "max_yards", first
                assert math.dist(actual_xy(client), route.start[:2]) > 10
                assert math.dist(actual_xy(client), route.end[:2]) > 8
            if mode == "join-road-from-offroad":
                assert not player.nearby_roads()["on_road"]
            result = await player.travel_road_to(*route.end)
            assert result["result"] == "arrived", result
            assert math.dist(actual_xy(client), route.end[:2]) < 5
        await confirm_saved_position(client, eventually)

    run_route(world, scenario, timeout=100)


@pytest.mark.parametrize("origin", LOOP_STARTS, ids=("north-approach", "south-approach"))
def test_goldshire_road_loop_does_not_retrace(world, query, eventually, origin):
    async def scenario(new_client):
        client = await enter_route(
            new_client,
            race="human",
            class_="warrior",
            before_login=prepare_position(query, eventually, 0, origin),
        )
        player = PlayerAPI(client)
        positions = [actual_xy(client)]
        blocked = False
        for _ in range(6):
            start = actual_xy(client)
            receipt = await player.follow_road(math.pi, max_yards=100, stop_at_junction=False)
            reached = actual_xy(client)
            assert receipt.get("road_distance", 0) <= receipt.get("planned_road_distance", 100)
            if receipt.get("stopped") == "road_blocked":
                blocked = True
                assert receipt["result"] == "no_path"
                retry = await player.follow_road(math.pi, max_yards=100, stop_at_junction=False)
                assert retry["stopped"] == "road_blocked" and retry["road_distance"] == 0, retry
                assert actual_xy(client) == reached
                break
            assert receipt.get("road_distance", 0) > 0 and math.dist(reached, start) > 4, receipt
            assert all(math.dist(reached, prior) > 4 for prior in positions), positions
            positions.append(reached)
        assert blocked or positions[0][0] - positions[-1][0] > 125, positions
        await confirm_saved_position(client, eventually)

    run_route(world, scenario, timeout=120)


def test_closed_road_loop_is_reported_before_movement(world, query, eventually):
    origin = (-9842.45, 1029.69, 32.68)

    async def scenario(new_client):
        client = await enter_route(
            new_client,
            race="human",
            class_="warrior",
            before_login=prepare_position(query, eventually, 0, origin),
        )
        player = PlayerAPI(client)
        start = actual_xy(client)
        receipt = await player.follow_road(1.5351, max_yards=150, segment=4203)
        assert receipt["stopped"] == "loop" and receipt["result"] == "no_path", receipt
        assert receipt["road_distance"] == 0 and receipt["planned_road_distance"] > 50
        assert actual_xy(client) == start
        assert not player.events(("move_started",))
        await confirm_saved_position(client, eventually)

    run_route(world, scenario, timeout=100)

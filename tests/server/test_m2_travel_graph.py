"""Discover and verify travel knowledge from several live in-world sources."""

import asyncio
import contextlib
import math
import os
import time
from pathlib import Path

import pytest

from wowswarm.client.travel_graph import TRAVEL_MODES
from wowswarm.dashboard.areas import AreaLookup
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI
from wowswarm.roads import RoadBook

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

START_INNKEEPER = "Innkeeper Allison"
GUARD_NAME = "Stormwind City Guard"
FLIGHTMASTER = "Dungar Longdrink"
SIGN_NAME = "Westfall"
STORMWIND_NODE = 2
SENTINEL_HILL_NODE = 4
FLIGHT_COST = 110
TOTAL_FLIGHT_COST = FLIGHT_COST * 2
WESTFALL_AREA_ID = 40
SENTINEL_HILL = {"x": -10628.9, "y": 1036.7, "z": 34.1}


def distance(a: dict, b: dict) -> float:
    return math.dist((a["x"], a["y"], a.get("z", 0.0)), (b["x"], b["y"], b.get("z", 0.0)))


def point_dict(point: tuple[float, float, float]) -> dict:
    return {"x": point[0], "y": point[1], "z": point[2]}


@pytest.fixture
def travel_graph_setup(query, settings, eventually):
    innkeepers = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND t.name = %s LIMIT 1",
        START_INNKEEPER,
    )
    if not innkeepers:
        pytest.skip(f"missing {START_INNKEEPER}")
    start_innkeeper = innkeepers[0]

    signs = query(
        "mangos",
        "SELECT g.guid, g.id AS entry, g.position_x AS x, g.position_y AS y, "
        "g.position_z AS z, g.map FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE g.map = 0 AND t.type = 5 AND t.name = %s "
        "AND POW(g.position_x + 9500, 2) + POW(g.position_y - 68, 2) < 10000 "
        "ORDER BY POW(g.position_x + 9500, 2) + POW(g.position_y - 68, 2) LIMIT 1",
        SIGN_NAME,
    )
    if not signs:
        pytest.skip(f"missing road sign for {SIGN_NAME}")
    sign = signs[0]

    guards = query(
        "mangos",
        "SELECT c.guid, t.gossip_menu_id, c.position_x AS x, c.position_y AS y, "
        "c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND t.name = %s AND t.gossip_menu_id = 435 "
        "AND c.movement_type = 0 AND c.position_z BETWEEN 90 AND 110 "
        "AND c.position_x BETWEEN -8950 AND -8800 AND c.position_y BETWEEN 450 AND 700 "
        "ORDER BY POW(c.position_x + 8854, 2) + POW(c.position_y - 541, 2) LIMIT 1",
        GUARD_NAME,
    )
    if not guards:
        pytest.skip(f"missing {GUARD_NAME} in Stormwind")
    guard = guards[0]

    points = query(
        "mangos",
        "SELECT p.x, p.y, p.flags, p.icon, p.data, p.icon_name "
        "FROM points_of_interest p JOIN gossip_menu_option o ON o.action_poi_id = p.entry "
        "WHERE o.menu_id = %s AND o.option_text = %s LIMIT 1",
        guard["gossip_menu_id"],
        "Deeprun Tram",
    )
    if not points:
        pytest.skip("missing Deeprun Tram gossip POI")
    tram_poi = points[0]

    flightmasters = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND t.name = %s LIMIT 1",
        FLIGHTMASTER,
    )
    if not flightmasters:
        pytest.skip(f"missing {FLIGHTMASTER}")
    flightmaster = flightmasters[0]

    westfall_flightmasters = query(
        "mangos",
        "SELECT DISTINCT c.guid, t.name, c.position_x AS x, c.position_y AS y, "
        "c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND t.npc_flags & 8 != 0 "
        "AND c.position_x BETWEEN -11000 AND -10200 AND c.position_y BETWEEN 700 AND 1400 LIMIT 1",
    )
    if not westfall_flightmasters:
        pytest.skip("missing Westfall flight master")
    westfall_flightmaster = westfall_flightmasters[0]

    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")

    def navigation_call(label: str, call):
        try:
            return call()
        except NavigationError as exc:
            reason = f"navigation service required for {label}: {exc}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)

    def floor_near(point: dict, label: str) -> dict:
        floor = navigation_call(
            label,
            lambda: nav.nearest(
                0,
                (point["x"], point["y"], point["z"] + 1.5),
                search=(8.0, 8.0, 8.0),
            ),
        )
        if floor is None:
            reason = f"navigation service could not find the floor by {label}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        return point_dict(floor)

    start_floor = floor_near(start_innkeeper, START_INNKEEPER)
    guard_floor = floor_near(guard, GUARD_NAME)
    flightmaster_floor = floor_near(flightmaster, FLIGHTMASTER)
    westfall_flightmaster_floor = floor_near(westfall_flightmaster, westfall_flightmaster["name"])
    sign_floor = floor_near(sign, f"{SIGN_NAME} signpost")
    sign_approach = navigation_call(
        "Westfall sign approach",
        lambda: nav.nearest(0, (-9200.0, 80.0, 80.0), search=(10.0, 10.0, 40.0)),
    )
    if sign_approach is None:
        pytest.skip("missing floor near Westfall sign approach")
    sign_approach_floor = point_dict(sign_approach)
    start_spot = {
        "x": start_floor["x"] + 1.5,
        "y": start_floor["y"],
        "z": start_floor["z"],
    }

    def path(start: dict, end: dict, label: str):
        route = navigation_call(
            label, lambda: nav.path(0, tuple(start.values()), tuple(end.values()))
        )
        if not route.found:
            reason = f"navigation cannot reach {label}: {route.reason}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        return route

    if not settings.data_dir:
        pytest.skip("missing game data for Westfall boundary")
    areas = AreaLookup(Path(settings.data_dir) / "mangosd" / "extracted-data")
    roads = RoadBook(settings.data_dir)
    road_to_westfall = roads.route(0, -9460.0, 16.0, SENTINEL_HILL["x"], SENTINEL_HILL["y"])
    if not road_to_westfall.get("found"):
        pytest.skip("missing road route into Westfall")
    boundary_xy = None
    for point in road_to_westfall["points"]:
        location = areas.locate(0, {"x": point[0], "y": point[1]})
        if location and location.get("zone_id") == WESTFALL_AREA_ID:
            boundary_xy = point
            break
    if boundary_xy is None:
        pytest.skip("road route never enters Westfall")
    boundary_path = navigation_call(
        "Westfall exploration boundary",
        lambda: nav.path(0, (-9460.0, 16.0, 57.0), (boundary_xy[0], boundary_xy[1], 30.0)),
    )
    if not boundary_path.found:
        pytest.skip("navigation cannot reach Westfall boundary")
    westfall_boundary = point_dict(boundary_path.points[-1])

    to_guard = path(start_spot, guard_floor, "Innkeeper Allison to Stormwind guard")
    to_flightmaster = path(guard_floor, flightmaster_floor, "Stormwind guard to Dungar")
    to_sign = path(sign_approach_floor, sign_floor, f"approach to {SIGN_NAME} signpost")
    assert to_guard.length > 100.0
    assert to_flightmaster.length > 50.0
    assert to_sign.length > 50.0

    def prepare(name: str, *, start: dict, money: int) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        # R28: only the taxi character is funded, for the two exact fares it consumes.
        query(
            "characters",
            "UPDATE characters SET level = 60, money = %s, map = 0, position_x = %s, "
            "position_y = %s, position_z = %s, orientation = 0 "
            "WHERE name = %s",
            money,
            start["x"],
            start["y"],
            start["z"],
            name,
        )

    return {
        "start_innkeeper": start_innkeeper,
        "guard": guard,
        "guard_guid": int(guard["guid"]),
        "sign": sign,
        "guard_floor": guard_floor,
        "flightmaster_floor": flightmaster_floor,
        "westfall_flightmaster_floor": westfall_flightmaster_floor,
        "westfall_flightmaster_guid": int(westfall_flightmaster["guid"]),
        "sign_floor": sign_floor,
        "sign_approach_floor": sign_approach_floor,
        "tram_poi": tram_poi,
        "westfall_boundary": westfall_boundary,
        "start_spot": start_spot,
        "prepare": prepare,
    }


def taxi_mask_has_node(mask: str, node: int) -> bool:
    words = [int(word) for word in str(mask or "").split() if word]
    index = node - 1
    return index // 32 < len(words) and bool(words[index // 32] & (1 << (index % 32)))


def test_discovered_travel_unknown_name_road_and_actual_taxi_scenarios(
    world, query, saveall, tmp_path, travel_graph_setup
):
    start_spot = travel_graph_setup["start_spot"]
    guard_floor = travel_graph_setup["guard_floor"]
    flightmaster_floor = travel_graph_setup["flightmaster_floor"]
    guard_guid = travel_graph_setup["guard_guid"]
    westfall_flightmaster_floor = travel_graph_setup["westfall_flightmaster_floor"]
    westfall_flightmaster_guid = travel_graph_setup["westfall_flightmaster_guid"]
    sign_floor = travel_graph_setup["sign_floor"]
    sign_approach_floor = travel_graph_setup["sign_approach_floor"]
    tram_poi = travel_graph_setup["tram_poi"]
    westfall_boundary = travel_graph_setup["westfall_boundary"]
    prepare = travel_graph_setup["prepare"]
    road_path = tmp_path / "road-travel.json"
    taxi_path = tmp_path / "taxi-travel.json"

    async def scenario(new_client):
        shared = {
            "active": {},
            "names": {},
            "initial_money": {},
            "modes": {},
            "missing": {},
            "client_samples": [],
            "server_samples": [],
            "monitor_failure": None,
        }
        stopped = asyncio.Event()

        async def wait_for_object(
            player: PlayerAPI,
            name: str | None = None,
            *,
            guid: int | None = None,
            flightmaster: bool = False,
            timeout: float = 20.0,
        ) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snapshot = player.snapshot()
                character = snapshot["character"]
                assert character is not None and character["alive"] and character["health"] > 0
                for row in snapshot["nearby"]:
                    if guid is not None:
                        if not row.get("guid"):
                            continue
                        row_guid = int(row["guid"], 16)
                        if row_guid & 0xFFFFFF != guid & 0xFFFFFF:
                            continue
                    if name is not None and row.get("name") != name:
                        continue
                    if flightmaster and not row.get("is_flightmaster"):
                        continue
                    return row
                await asyncio.sleep(0.1)
            pytest.fail(f"object {name or guid} was not visible within {timeout}s")

        async def wait_for_graph(player: PlayerAPI, predicate, label: str, timeout=30.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                graph = player.travel_graph()
                if predicate(graph):
                    return graph
                await asyncio.sleep(0.1)
            pytest.fail(f"travel graph did not show {label} within {timeout}s")

        async def wait_for_saved(client, position: dict, label: str, tolerance=5.0) -> dict:
            deadline = time.monotonic() + 15.0
            server = None
            while time.monotonic() < deadline:
                await asyncio.to_thread(saveall)
                rows = await asyncio.to_thread(
                    query,
                    "characters",
                    "SELECT map, health, money, known_taxi_mask, position_x AS x, "
                    "position_y AS y, position_z AS z FROM characters WHERE guid = %s",
                    client.guid,
                )
                assert len(rows) == 1
                server = rows[0]
                if (
                    server["map"] == 0
                    and server["health"] > 0
                    and distance(server, position) <= tolerance
                ):
                    return server
                await asyncio.sleep(0.2)
            pytest.fail(f"server never matched {label}: {server!r} vs {position!r}")

        async def bind_home(player: PlayerAPI) -> dict:
            innkeeper = await wait_for_object(player, START_INNKEEPER)
            bound = await player.bind_home(int(innkeeper["guid"], 16))
            assert bound["result"] == "bound", bound
            return bound

        async def use_hearthstone(player: PlayerAPI, client) -> None:
            stone = next(
                (item for item in player.snapshot()["inventory"] if item["entry"] == 6948),
                None,
            )
            assert stone is not None
            before = len(player.events(("teleported",)))
            shared["modes"][client.guid] = "teleport"
            try:
                used = await player.use_item(int(stone["guid"], 16))
                assert used["result"] in {"started", "launched"}, used
                async with asyncio.timeout(20):
                    while len(player.events(("teleported",))) <= before:
                        await asyncio.sleep(0.1)
                async with asyncio.timeout(10):
                    while True:
                        current = player.snapshot()["character"]
                        if current is not None and current["alive"]:
                            break
                        await asyncio.sleep(0.1)
            finally:
                shared["modes"].pop(client.guid, None)

        async def monitor() -> None:
            last_database = 0.0
            try:
                while not stopped.is_set():
                    for guid, player in list(shared["active"].items()):
                        snapshot = player.snapshot()
                        current = snapshot["character"]
                        if current is None:
                            shared["missing"][guid] = shared["missing"].get(guid, 0) + 1
                            assert shared["missing"][guid] <= 5, (
                                guid,
                                "character remained absent after object resync",
                            )
                            await asyncio.sleep(0.1)
                            continue
                        shared["missing"][guid] = 0
                        assert current["alive"]
                        assert current["health"] > 0 and current["map_id"] == 0
                        assert 0 <= current["money"] <= shared["initial_money"][guid]
                        graph = snapshot["travel"]
                        assert graph["summary"]["connections"] == len(graph["connections"])
                        for connection in graph["connections"]:
                            assert connection["evidence"] and connection["sources"]
                            assert 0.0 <= connection["confidence"] <= 1.0
                            assert connection["mode"] in TRAVEL_MODES
                        taxi = player.taxi_knowledge()
                        assert taxi["known_node_ids"] == sorted(taxi["known_node_ids"])
                        shared["client_samples"].append(
                            {
                                "at": time.monotonic(),
                                "name": current.get("name") or shared["names"][guid],
                                "guid": guid,
                                "position": current["position"],
                                "health": current["health"],
                                "money": current["money"],
                                "known_taxi": taxi["known_node_ids"],
                                "connections": graph["summary"]["connections"],
                                "mode": shared["modes"].get(guid, "ground"),
                            }
                        )
                    now = time.monotonic()
                    if now - last_database >= 2.0:
                        await asyncio.to_thread(saveall)
                        for guid, player in list(shared["active"].items()):
                            rows = await asyncio.to_thread(
                                query,
                                "characters",
                                "SELECT map, health, money, position_x AS x, position_y AS y, "
                                "position_z AS z FROM characters WHERE guid = %s",
                                guid,
                            )
                            assert len(rows) == 1
                            server = rows[0]
                            assert server["map"] == 0 and server["health"] > 0
                            assert 0 <= server["money"] <= shared["initial_money"][guid]
                            snapshot = player.snapshot()["character"]
                            assert snapshot is not None
                            if shared["modes"].get(guid, "ground") not in {"flight", "teleport"}:
                                # A forced GM-speed character can legitimately move
                                # while saveall and the follow-up query are in flight.
                                tolerance = max(60.0, player._client.run_speed * 0.5)
                                assert distance(server, snapshot["position"]) < tolerance
                            shared["server_samples"].append(
                                {"at": time.monotonic(), "guid": guid, **server}
                            )
                        last_database = time.monotonic()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stopped.wait(), timeout=0.25)
            except BaseException as exc:
                shared["monitor_failure"] = exc
                stopped.set()

        road = await new_client(
            class_="warrior",
            before_login=lambda name: prepare(name, start=start_spot, money=0),
            travel_knowledge_path=road_path,
            gm_speed=100,
        )
        road_player = PlayerAPI(road)
        name_only = await new_client(
            class_="warrior",
            before_login=lambda name: prepare(name, start=sign_approach_floor, money=0),
            gm_speed=100,
        )
        name_player = PlayerAPI(name_only)
        taxi = await new_client(
            class_="warrior",
            before_login=lambda name: prepare(name, start=start_spot, money=TOTAL_FLIGHT_COST),
            travel_knowledge_path=taxi_path,
            gm_speed=100,
        )
        taxi_player = PlayerAPI(taxi)
        for client, player in (
            (road, road_player),
            (name_only, name_player),
            (taxi, taxi_player),
        ):
            character = player.snapshot()["character"]
            assert character is not None and character["alive"] and character["health"] > 0
            shared["active"][client.guid] = player
            shared["names"][client.guid] = client.character.name
            shared["initial_money"][client.guid] = character["money"]

        monitor_task = asyncio.create_task(monitor())
        try:
            await asyncio.gather(bind_home(road_player), bind_home(taxi_player))
            initial_masks = {
                client.guid: query(
                    "characters",
                    "SELECT known_taxi_mask FROM characters WHERE guid = %s",
                    client.guid,
                )[0]["known_taxi_mask"]
                for client in (road, name_only, taxi)
            }
            assert not taxi_mask_has_node(initial_masks[road.guid], SENTINEL_HILL_NODE)
            assert not taxi_mask_has_node(initial_masks[taxi.guid], SENTINEL_HILL_NODE)

            # Case 1: no sign, place, or transport clue has taught these characters Westfall.
            for player in (road_player, name_player, taxi_player):
                unknown = player.plan_travel("Westfall")
                assert unknown["result"] == "unknown_destination", unknown
                assert not any(
                    place.get("name") == "Westfall" for place in player.travel_graph()["places"]
                )

            async def watched_road_character() -> None:
                moved = await road_player.move_to(
                    guard_floor["x"], guard_floor["y"], guard_floor["z"]
                )
                assert moved["result"] == "arrived", moved
                guard_object = None
                for _ in range(6):
                    guard_object = await wait_for_object(road_player, guid=guard_guid)
                    if float(guard_object.get("distance") or math.inf) <= 4.0:
                        break
                    guard_position = guard_object["position"]
                    approached = await road_player.move_to(
                        guard_position["x"], guard_position["y"], guard_position["z"]
                    )
                    assert approached["result"] in {"arrived", "partial"}, approached
                    await wait_for_saved(
                        road,
                        road_player.snapshot()["character"]["position"],
                        "patrolling guard interaction position",
                        tolerance=2.0,
                    )
                assert guard_object is not None
                assert float(guard_object["distance"]) <= 5.0, guard_object
                opened = await road_player.talk_to(int(guard_object["guid"], 16))
                assert opened["result"] == "opened", opened
                tram_option = next(
                    option
                    for option in opened.get("options", [])
                    if "tram" in str(option.get("message") or "").casefold()
                )
                selected = await road_player.choose_dialog_option(
                    int(guard_object["guid"], 16), int(tram_option["id"])
                )
                assert selected["result"] == "opened", selected
                clue = road_player.travel_connection(
                    f"tram:npc:{int(guard_object['guid'], 16)}:service"
                )
                assert clue is not None
                assert clue["destination"]["known"] == "full"
                assert clue["destination"]["position"] == {
                    "x": round(float(tram_poi["x"]), 2),
                    "y": round(float(tram_poi["y"]), 2),
                    "z": 0.0,
                }
                assert {"npc_gossip_option", "npc_gossip_poi"} <= set(clue["sources"])
                assert clue["status"] == "observed"
                assert any(
                    event["kind"] == "gossip_poi"
                    and event["selected_option"] == int(tram_option["id"])
                    for event in road_player.events(("gossip_poi",))
                )
                moved = await road_player.move_to(
                    westfall_boundary["x"],
                    westfall_boundary["y"],
                    westfall_boundary["z"],
                )
                assert moved["result"] == "arrived", moved

            async def move_name_only_character() -> None:
                moved = await name_player.move_to(
                    sign_floor["x"] + 2.0,
                    sign_floor["y"],
                    sign_floor["z"],
                )
                assert moved["result"] == "arrived", moved
                await wait_for_graph(
                    name_player,
                    lambda graph: any(
                        evidence.get("source") == "world_sign"
                        and evidence.get("details", {}).get("name") == SIGN_NAME
                        for connection in graph["connections"]
                        for evidence in connection["evidence"]
                    ),
                    f"{SIGN_NAME} signpost",
                )

            await asyncio.gather(
                watched_road_character(),
                move_name_only_character(),
                taxi_player.move_to(
                    westfall_boundary["x"],
                    westfall_boundary["y"],
                    westfall_boundary["z"],
                ),
            )

            def has_westfall_area(graph: dict) -> bool:
                return any(
                    place.get("id") == f"area:0:{WESTFALL_AREA_ID}"
                    and place.get("name") == "Westfall"
                    and place.get("verified") is True
                    for place in graph["places"]
                )

            road_graph = await wait_for_graph(road_player, has_westfall_area, "visited Westfall")
            taxi_graph = await wait_for_graph(taxi_player, has_westfall_area, "visited Westfall")
            for graph in (road_graph, taxi_graph):
                assert graph["summary"]["by_mode"]["overland"] >= 1
                overland = [row for row in graph["connections"] if row["mode"] == "overland"]
                assert any(
                    row["destination"]["name"] == "Westfall" and row["status"] == "verified"
                    for row in overland
                )
                assert any(
                    connection["destination"]["known"] == "full"
                    and connection["destination"]["name"] == "Westfall"
                    for connection in graph["connections"]
                )

            sign_graph = name_player.travel_graph()
            assert not has_westfall_area(sign_graph)
            sign_clue = next(
                connection
                for connection in sign_graph["connections"]
                if (connection.get("destination") or {}).get("name") == SIGN_NAME
                and (connection.get("destination") or {}).get("known") == "name"
            )
            partial_plan = name_player.plan_travel("Westfall")
            assert partial_plan["result"] == "needs_location", partial_plan
            assert partial_plan["clues"][0]["id"] == sign_clue["id"]
            before_refusal = name_player.snapshot()["character"]["position"]
            refused = await name_player.travel_to("Westfall")
            assert refused["result"] == "needs_location"
            after_refusal = name_player.snapshot()["character"]["position"]
            assert distance(before_refusal, after_refusal) < 0.1
            await wait_for_saved(name_only, after_refusal, "name-only character refusal")
            assert not taxi_mask_has_node(initial_masks[taxi.guid], SENTINEL_HILL_NODE)

            async def road_case() -> None:
                await use_hearthstone(road_player, road)
                home = road_player.snapshot()["character"]["position"]
                assert distance(home, start_spot) < 5.0
                await wait_for_saved(road, home, "road character Hearthstone return")
                personal = road_player.travel_graph(mode="personal_teleport")["connections"]
                assert len(personal) == 1 and personal[-1]["status"] == "verified"
                assert SENTINEL_HILL_NODE not in road_player.taxi_knowledge()["known_node_ids"]
                plan = road_player.plan_travel("Westfall")
                assert plan["result"] == "routes", plan
                assert plan["routes"][0]["mode"] == "road", plan
                assert any(step["mode"] == "road" for step in plan["routes"][0]["steps"])
                assert not any(step["mode"] == "flight" for step in plan["routes"][0]["steps"])
                shared["modes"][road.guid] = "road"
                try:
                    result = await road_player.travel_to("Westfall")
                finally:
                    shared["modes"].pop(road.guid, None)
                assert result["result"] == "arrived", result
                assert result["mode"] == "road", result
                arrived = road_player.snapshot()["character"]
                assert (
                    arrived is not None and distance(arrived["position"], westfall_boundary) < 10.0
                )
                saved = await wait_for_saved(road, arrived["position"], "road arrival in Westfall")
                assert saved["money"] == 0

            async def taxi_case() -> None:
                moved = await taxi_player.move_to(
                    westfall_flightmaster_floor["x"],
                    westfall_flightmaster_floor["y"],
                    westfall_flightmaster_floor["z"],
                )
                assert moved["result"] == "arrived", moved
                await wait_for_saved(taxi, westfall_flightmaster_floor, "Westfall flight master")
                westfall_fm = await wait_for_object(
                    taxi_player, guid=westfall_flightmaster_guid, flightmaster=True
                )
                first_map = await taxi_player.flight_map(int(westfall_fm["guid"], 16))
                assert first_map["result"] == "opened", first_map
                assert first_map["current_node"] == SENTINEL_HILL_NODE
                assert SENTINEL_HILL_NODE in taxi_player.taxi_knowledge()["known_node_ids"]
                assert STORMWIND_NODE in taxi_player.taxi_knowledge()["known_node_ids"]
                assert any(row["node"] == STORMWIND_NODE for row in first_map["destinations"])
                assert taxi_player.travel_connection("flight:4->2")["status"] == "observed"

                back_plan = taxi_player.plan_travel("Stormwind", policy="fastest")
                assert back_plan["result"] == "routes", back_plan
                assert back_plan["routes"][0]["mode"] == "flight", back_plan
                shared["modes"][taxi.guid] = "flight"
                try:
                    back = await taxi_player.travel_to("Stormwind")
                finally:
                    shared["modes"].pop(taxi.guid, None)
                assert back["result"] == "arrived", back
                assert back["mode"] == "flight"
                assert back["cost"] == FLIGHT_COST
                after_one = taxi_player.snapshot()["character"]
                assert after_one is not None and after_one["money"] == FLIGHT_COST
                assert taxi_player.travel_connection("flight:4->2")["status"] == "verified"
                await wait_for_saved(
                    taxi, after_one["position"], "flight back to Stormwind", tolerance=6.0
                )
                await use_hearthstone(taxi_player, taxi)
                at_home = taxi_player.snapshot()["character"]
                assert at_home is not None and distance(at_home["position"], start_spot) < 5.0
                await wait_for_saved(taxi, at_home["position"], "taxi Hearthstone return")
                walked = await taxi_player.move_to(
                    flightmaster_floor["x"],
                    flightmaster_floor["y"],
                    flightmaster_floor["z"],
                )
                assert walked["result"] == "arrived", walked
                await wait_for_saved(taxi, flightmaster_floor, "Dungar after Hearthstone")
                dungar = await wait_for_object(taxi_player, FLIGHTMASTER, flightmaster=True)
                second_map = await taxi_player.flight_map(int(dungar["guid"], 16))
                assert second_map["result"] == "opened", second_map
                assert second_map["current_node"] == STORMWIND_NODE
                assert any(row["node"] == SENTINEL_HILL_NODE for row in second_map["destinations"])
                assert taxi_player.travel_connection("flight:2->4")["status"] == "observed"
                westfall_plan = taxi_player.plan_travel("Westfall", policy="fastest")
                assert westfall_plan["result"] == "routes", westfall_plan
                assert westfall_plan["routes"][0]["mode"] == "flight", westfall_plan
                assert westfall_plan["routes"][0]["steps"][0]["mode"] == "flight"

                shared["modes"][taxi.guid] = "flight"
                try:
                    arrived_flight = await taxi_player.travel_to("Westfall")
                finally:
                    shared["modes"].pop(taxi.guid, None)
                assert arrived_flight["result"] == "arrived", arrived_flight
                assert arrived_flight["mode"] == "flight"
                assert arrived_flight["cost"] == FLIGHT_COST
                final = taxi_player.snapshot()["character"]
                assert final is not None and final["money"] == 0
                assert distance(final["position"], SENTINEL_HILL) < 10.0
                assert taxi_player.travel_connection("flight:2->4")["status"] == "verified"
                final_server = await wait_for_saved(
                    taxi,
                    final["position"],
                    "flight arrival at Sentinel Hill",
                    tolerance=6.0,
                )
                assert final_server["money"] == 0

            await asyncio.gather(road_case(), taxi_case())

            final_road = road_player.travel_graph()
            final_name = name_player.travel_graph()
            final_taxi = taxi_player.travel_graph()
            assert final_road["summary"]["by_mode"]["road"] >= 1
            assert final_road["summary"]["by_mode"]["overland"] >= 1
            assert final_road["summary"]["by_mode"]["personal_teleport"] == 1
            assert final_taxi["summary"]["verified_by_mode"]["flight"] == 2
            assert SENTINEL_HILL_NODE in taxi_player.taxi_knowledge()["known_node_ids"]
            assert SENTINEL_HILL_NODE not in road_player.taxi_knowledge()["known_node_ids"]
            assert not any(place.get("name") == "Westfall" for place in final_name["places"])
            assert not any(
                connection["mode"] == "overland"
                and (connection.get("destination") or {}).get("name") == "Westfall"
                for connection in final_name["connections"]
            )
            assert all(client.journal.query(["gossip_poi"]) for client in (road,))
            for client in (road, name_only, taxi):
                assert not client.journal.query(["unparsed", "client_error"])

            restored = await new_client(travel_knowledge_path=taxi_path, gm_speed=100)
            restored_player = PlayerAPI(restored)
            restored_graph = restored_player.travel_graph()
            assert SENTINEL_HILL_NODE in restored_player.taxi_knowledge()["known_node_ids"]
            assert restored_player.travel_connection("flight:2->4")["status"] == "verified"
            assert restored_graph["summary"]["verified_by_mode"]["flight"] == 2
        finally:
            stopped.set()
            await monitor_task
        if shared["monitor_failure"] is not None:
            raise shared["monitor_failure"]

        unsorted = [tuple(sample["known_taxi"]) for sample in shared["client_samples"]]
        assert all(codes == tuple(sorted(codes)) for codes in unsorted)
        assert all(sample["health"] > 0 for sample in shared["client_samples"])
        assert all(sample["health"] > 0 for sample in shared["server_samples"])
        road_samples = [
            sample for sample in shared["client_samples"] if sample["guid"] == road.guid
        ]
        taxi_samples = [
            sample for sample in shared["client_samples"] if sample["guid"] == taxi.guid
        ]
        assert any(
            distance(sample["position"], westfall_boundary) < 10.0 for sample in road_samples
        )
        assert any(distance(sample["position"], start_spot) < 6.0 for sample in road_samples)
        assert any(
            distance(sample["position"], westfall_boundary) < 10.0 for sample in taxi_samples
        )
        assert any(
            distance(sample["position"], westfall_flightmaster_floor) < 15.0
            for sample in taxi_samples
        )
        assert any(distance(sample["position"], SENTINEL_HILL) < 15.0 for sample in taxi_samples)
        assert any(sample["money"] == 0 for sample in taxi_samples)
        assert any(sample["money"] == FLIGHT_COST for sample in taxi_samples)
        for client in (road, name_only, taxi):
            client_server = [
                sample for sample in shared["server_samples"] if sample["guid"] == client.guid
            ]
            assert client_server and client_server[-1]["money"] == 0

        assert road_path.is_file() and taxi_path.is_file()
        return {
            "road_character": road.character.name,
            "name_only_character": name_only.character.name,
            "taxi_character": taxi.character.name,
            "client_samples": shared["client_samples"],
            "server_samples": shared["server_samples"],
        }

    summary = world(scenario, timeout=1000.0)
    assert summary["road_character"]
    assert summary["name_only_character"]
    assert summary["taxi_character"]


@pytest.mark.parametrize(
    "map_id,standing,expected",
    [
        (
            0,
            (-9490.08, 70.98, 56.0),
            {"Westfall": "W", "Eastvale Logging Camp": "E", "Northshire Abbey": "N"},
        ),
        (1, (-603.33, -4697.8, 37.0), {"Sen'jin Village": "S", "Razor Hill": "NE", "The Den": "W"}),
    ],
)
def test_read_junction(world, query, eventually, map_id, standing, expected):
    from wowswarm.client.road_signs import road_signs

    def prepare(name):
        guid = eventually(
            "characters", "SELECT guid FROM characters WHERE name=%s AND online=0", name
        )[0]["guid"]
        query(
            "characters",
            "UPDATE characters SET map=%s,position_x=%s,position_y=%s,position_z=%s "
            "WHERE guid=%s AND online=0",
            map_id,
            *standing,
            guid,
        )

    async def scenario(new_client):
        player = PlayerAPI(await new_client(before_login=prepare))
        await asyncio.sleep(4)
        signs = road_signs(player.snapshot(radius=None), 20)
        observed = {s["destination"]: s["arrow"] for s in signs}
        assert expected.items() <= observed.items(), observed

    world(scenario)

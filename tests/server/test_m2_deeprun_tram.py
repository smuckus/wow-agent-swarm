"""Ride the Deeprun Tram from Ironforge's innkeeper to Stormwind's innkeeper."""

import asyncio
import contextlib
import math
import os
import time

import pytest

from wowswarm.client.objects import F, Position
from wowswarm.client.portals import load_area_trigger_catalog
from wowswarm.client.transports import load_elevator_schedule
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

TRAM_ENTRY = 176081
TRAM_MAP = 369
IF_ENTRANCE_TRIGGER = 2175
TRAM_SW_EXIT_TRIGGER = 2171
START_INNKEEPER = "Innkeeper Firebrew"
DESTINATION_INNKEEPER = "Innkeeper Allison"
DECK_LOCAL_Z = -11.2


def distance(a: dict, b: dict) -> float:
    return math.dist(
        (a["x"], a["y"], a.get("z", 0.0)),
        (b["x"], b["y"], b.get("z", 0.0)),
    )


def point_dict(point: tuple[float, float, float]) -> dict:
    return {"x": point[0], "y": point[1], "z": point[2]}


@pytest.fixture
def tram_setup(query, settings, eventually):
    spawns = query(
        "mangos",
        "SELECT id, map, position_x AS x, position_y AS y, position_z AS z, "
        "orientation, rotation0, rotation1, rotation2, rotation3 "
        "FROM gameobject WHERE id = %s AND map = %s LIMIT 1",
        TRAM_ENTRY,
        TRAM_MAP,
    )
    if not spawns:
        pytest.skip(f"missing Deeprun Tram car {TRAM_ENTRY}")
    spawn = spawns[0]
    schedule = load_elevator_schedule(
        TRAM_ENTRY,
        TRAM_MAP,
        (spawn["x"], spawn["y"], spawn["z"]),
        spawn["orientation"],
        (
            spawn["rotation0"],
            spawn["rotation1"],
            spawn["rotation2"],
            spawn["rotation3"],
        ),
        settings.data_dir,
    )
    if schedule is None:
        pytest.skip("TransportAnimation.dbc is unavailable for tram routing")
    assert schedule.period_ms == 143_333
    assert len(schedule.stops) >= 2
    far_stop = max(schedule.stops, key=lambda stop: stop.y)
    origin_stop = min(schedule.stops, key=lambda stop: stop.y)
    assert origin_stop.y == pytest.approx(spawn["y"], abs=0.1)
    assert far_stop.y > 2400.0

    trigger_templates = {
        row["id"]: row
        for row in query(
            "mangos",
            "SELECT id, build, name, map_id, x, y, z, radius FROM areatrigger_template "
            "WHERE id IN (%s, %s) AND build <= 5875 ORDER BY build DESC",
            IF_ENTRANCE_TRIGGER,
            TRAM_SW_EXIT_TRIGGER,
        )
    }
    if set(trigger_templates) != {IF_ENTRANCE_TRIGGER, TRAM_SW_EXIT_TRIGGER}:
        pytest.skip("missing Deeprun Tram entrance or exit area triggers")
    teleports = {
        row["id"]: row
        for row in query(
            "mangos",
            "SELECT id, target_map, target_position_x AS x, target_position_y AS y, "
            "target_position_z AS z, target_orientation AS o FROM areatrigger_teleport "
            "WHERE id IN (%s, %s)",
            IF_ENTRANCE_TRIGGER,
            TRAM_SW_EXIT_TRIGGER,
        )
    }
    if set(teleports) != {IF_ENTRANCE_TRIGGER, TRAM_SW_EXIT_TRIGGER}:
        pytest.skip("missing Deeprun Tram area-trigger teleports")
    client_triggers = load_area_trigger_catalog(settings.data_dir)
    if IF_ENTRANCE_TRIGGER not in client_triggers or TRAM_SW_EXIT_TRIGGER not in client_triggers:
        pytest.skip("AreaTrigger.dbc is unavailable")
    assert trigger_templates[IF_ENTRANCE_TRIGGER]["map_id"] == 0
    assert teleports[IF_ENTRANCE_TRIGGER]["target_map"] == TRAM_MAP
    assert trigger_templates[TRAM_SW_EXIT_TRIGGER]["map_id"] == TRAM_MAP
    assert teleports[TRAM_SW_EXIT_TRIGGER]["target_map"] == 0

    def innkeeper(name: str) -> dict:
        rows = query(
            "mangos",
            "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
            "FROM creature c JOIN creature_template t ON t.entry = c.id "
            "WHERE t.name = %s AND c.map = 0 LIMIT 1",
            name,
        )
        if not rows:
            pytest.skip(f"missing innkeeper {name!r} on map 0")
        return rows[0]

    start_innkeeper = innkeeper(START_INNKEEPER)
    destination_innkeeper = innkeeper(DESTINATION_INNKEEPER)
    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")

    def navigation_call(label: str, call):
        try:
            return call()
        except NavigationError as exc:
            reason = f"navigation service required for {label}: {exc}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)

    def floor_near(map_id: int, point: dict, label: str, search=(5.0, 5.0, 5.0)) -> dict:
        floor = navigation_call(
            label,
            lambda: nav.nearest(map_id, (point["x"], point["y"], point["z"] + 1.5), search),
        )
        if floor is None:
            reason = f"navigation service could not find the floor by {label}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        return point_dict(floor)

    def path(map_id: int, start: dict, end: dict, label: str, *, step: float = 2.0):
        route = navigation_call(
            label,
            lambda: nav.path(
                map_id,
                (start["x"], start["y"], start["z"]),
                (end["x"], end["y"], end["z"]),
                step=step,
            ),
        )
        if not route.found:
            reason = f"navigation cannot reach {label}: {route.reason}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        return route

    start_floor = floor_near(0, start_innkeeper, START_INNKEEPER)
    destination_floor = floor_near(0, destination_innkeeper, DESTINATION_INNKEEPER)
    start_spot = {"x": start_floor["x"] + 1.5, "y": start_floor["y"], "z": start_floor["z"]}
    destination_spot = {
        "x": destination_floor["x"] + 1.5,
        "y": destination_floor["y"],
        "z": destination_floor["z"],
    }
    if_entrance = trigger_templates[IF_ENTRANCE_TRIGGER]
    tram_entry = teleports[IF_ENTRANCE_TRIGGER]
    sw_exit_target = teleports[TRAM_SW_EXIT_TRIGGER]
    south_platform = floor_near(
        TRAM_MAP,
        {"x": 12.0, "y": origin_stop.y, "z": -4.0},
        "Ironforge tram platform",
        search=(4.0, 4.0, 4.0),
    )
    north_platform = floor_near(
        TRAM_MAP,
        {"x": 12.0, "y": far_stop.y, "z": -4.0},
        "Stormwind tram platform",
        search=(4.0, 4.0, 4.0),
    )
    north_exit = floor_near(
        TRAM_MAP,
        trigger_templates[TRAM_SW_EXIT_TRIGGER],
        "Stormwind tram exit",
        search=(10.0, 10.0, 10.0),
    )

    ironforge_route = path(0, start_spot, if_entrance, "Ironforge innkeeper to tram")
    south_route = path(TRAM_MAP, tram_entry, south_platform, "tram entrance to platform", step=1.0)
    north_route = path(TRAM_MAP, north_platform, north_exit, "tram platform to exit", step=1.0)
    stormwind_route = path(0, sw_exit_target, destination_spot, "Stormwind tram exit to innkeeper")
    assert ironforge_route.length > 400.0
    assert south_route.length > 30.0
    assert north_route.length > 30.0
    assert stormwind_route.length > 500.0
    assert distance(point_dict(south_route.points[-1]), south_platform) < 1.0
    assert distance(point_dict(north_route.points[-1]), north_exit) < 3.0

    def prepare(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET level = 60, map = 0, position_x = %s, "
            "position_y = %s, position_z = %s, orientation = 0 WHERE name = %s",
            start_spot["x"],
            start_spot["y"],
            start_spot["z"],
            name,
        )

    return {
        "schedule": schedule,
        "origin_stop": origin_stop,
        "far_stop": far_stop,
        "start_innkeeper": start_innkeeper,
        "destination_innkeeper": destination_innkeeper,
        "start_spot": start_spot,
        "destination_spot": destination_spot,
        "if_entrance": if_entrance,
        "tram_entry": tram_entry,
        "sw_exit_target": sw_exit_target,
        "south_platform": south_platform,
        "north_platform": north_platform,
        "north_exit": north_exit,
        "prepare": prepare,
    }


def test_ironforge_to_stormwind_innkeepers_by_deeprun_tram(
    world, query, eventually, saveall, tram_setup
):
    schedule = tram_setup["schedule"]
    origin_stop = tram_setup["origin_stop"]
    far_stop = tram_setup["far_stop"]
    start_innkeeper = tram_setup["start_innkeeper"]
    destination_innkeeper = tram_setup["destination_innkeeper"]
    start_spot = tram_setup["start_spot"]
    destination_spot = tram_setup["destination_spot"]
    if_entrance = tram_setup["if_entrance"]
    tram_entry = tram_setup["tram_entry"]
    sw_exit_target = tram_setup["sw_exit_target"]
    south_platform = tram_setup["south_platform"]
    north_platform = tram_setup["north_platform"]
    north_exit = tram_setup["north_exit"]
    prepare = tram_setup["prepare"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=prepare, gm_speed=100)
        player = PlayerAPI(client)
        before_learning = player.plan_travel("Stormwind City")
        assert before_learning["result"] != "routes" or not any(
            step["mode"] == "tram" for route in before_learning["routes"] for step in route["steps"]
        )

        async def saved_character(*, expected_map: int | None = None, timeout: float = 2.0) -> dict:
            deadline = time.monotonic() + timeout
            while True:
                await asyncio.to_thread(saveall)
                rows = await asyncio.to_thread(
                    query,
                    "characters",
                    "SELECT map, position_x AS x, position_y AS y, position_z AS z "
                    "FROM characters WHERE guid = %s",
                    client.guid,
                )
                assert len(rows) == 1
                if expected_map is None or rows[0]["map"] == expected_map:
                    return rows[0]
                if time.monotonic() >= deadline:
                    return rows[0]
                await asyncio.sleep(0.1)

        async def wait_for_saved_position(
            expected_map: int,
            position: dict,
            label: str,
            *,
            tolerance: float = 2.0,
            timeout: float = 10.0,
        ) -> dict:
            deadline = time.monotonic() + timeout
            server = None
            while time.monotonic() < deadline:
                server = await saved_character(expected_map=expected_map)
                if server["map"] == expected_map and distance(server, position) <= tolerance:
                    return server
                await asyncio.sleep(0.25)
            pytest.fail(f"server never matched {label}: {server!r} vs {position!r}")

        async def follow(
            coro, *, expected_map: int, destination_map: int | None = None, label: str
        ):
            samples: list[dict] = []
            stop = asyncio.Event()
            failure: BaseException | None = None
            allowed_maps = {expected_map}
            if destination_map is not None:
                allowed_maps.add(destination_map)

            async def monitor() -> None:
                nonlocal failure
                last_database = 0.0
                while not stop.is_set():
                    try:
                        snapshot = player.snapshot()
                        character = snapshot["character"]
                        assert character is not None and character["alive"], label
                        assert character["health"] > 0, label
                        assert character["map_id"] in allowed_maps, (label, character)
                        row = {
                            "at": time.monotonic(),
                            "map": character["map_id"],
                            "client": character["position"],
                        }
                        if character["map_id"] == expected_map and row["at"] - last_database >= 2.0:
                            server = await saved_character(expected_map=expected_map)
                            assert server["map"] == expected_map, (label, server)
                            gap = distance(server, character["position"])
                            assert gap < 20.0, (label, gap, server, character["position"])
                            row["server"] = server
                            last_database = time.monotonic()
                        samples.append(row)
                    except BaseException as exc:
                        failure = exc
                        stop.set()
                        return
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=0.5)

            task = asyncio.create_task(monitor())
            try:
                result = await coro
            finally:
                stop.set()
                await task
            if failure is not None:
                raise failure
            if destination_map is not None:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    character = player.snapshot()["character"]
                    if character is not None and character["map_id"] == destination_map:
                        break
                    await asyncio.sleep(0.05)
            final = player.snapshot()["character"]
            expected_final_map = destination_map if destination_map is not None else expected_map
            assert final is not None and final["alive"] and final["map_id"] == expected_final_map
            samples.append(
                {
                    "at": time.monotonic(),
                    "map": final["map_id"],
                    "client": final["position"],
                }
            )
            return result, samples

        async def wait_for_object(
            name: str, *, innkeeper: bool = False, timeout: float = 15.0
        ) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snapshot = player.snapshot()
                character = snapshot["character"]
                assert character is not None and character["alive"] and character["health"] > 0
                unit = next(
                    (
                        row
                        for row in snapshot["nearby"]
                        if row.get("type") == "creature" and row.get("name") == name
                    ),
                    None,
                )
                if unit is not None:
                    if innkeeper:
                        assert unit.get("is_innkeeper") is True, unit
                    return unit
                await asyncio.sleep(0.1)
            pytest.fail(f"{name} was not visible within {timeout}s")

        async def wait_for_event(
            kind: str, label: str, *, timeout: float = 10.0, predicate=None
        ) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                for event in reversed(player.events((kind,))):
                    if predicate is None or predicate(event):
                        return event
                await asyncio.sleep(0.05)
            pytest.fail(f"timed out waiting for {label}")

        async def wait_for_ride(predicate, label: str, timeout: float, guid: str):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                me = client.me
                assert me is not None and F.UNIT_HEALTH in me.fields, label
                snapshot = player.snapshot()
                character = snapshot["character"]
                ride = snapshot["transport"]
                assert character is not None and character["alive"], label
                assert character["health"] > 0 and character["map_id"] == TRAM_MAP
                assert ride is not None and ride["transport"] == guid, (label, snapshot)
                assert ride["entry"] == TRAM_ENTRY
                assert ride["map_id"] == TRAM_MAP
                assert ride["period_ms"] == schedule.period_ms
                gap = distance(character["position"], ride["position"])
                assert gap < 2.0, (label, gap, character["position"], ride["position"])
                if predicate(ride, snapshot):
                    return ride, snapshot
                await asyncio.sleep(0.25)
            pytest.fail(f"timed out waiting for {label}")

        initial = player.snapshot()
        character = initial["character"]
        assert character is not None and character["alive"] is True
        assert character["health"] > 0 and character["map_id"] == 0
        assert distance(character["position"], start_innkeeper) < 6.0
        initial_server = await saved_character()
        assert initial_server["map"] == 0
        assert distance(initial_server, character["position"]) < 5.0

        start_npc = await wait_for_object(START_INNKEEPER, innkeeper=True)
        start_guid = int(start_npc["guid"], 16)
        start_bound = await player.bind_home(start_guid)
        assert start_bound["result"] == "bound", start_bound
        assert start_bound["binder"] == start_npc["guid"]
        assert start_bound["map_id"] == 0
        home_rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, zone, position_x AS x, position_y AS y, position_z AS z "
            "FROM character_homebind WHERE guid = %s",
            client.guid,
            check=lambda rows: (
                len(rows) == 1 and rows[0]["map"] == 0 and distance(rows[0], start_innkeeper) < 15.0
            ),
            before=saveall,
        )
        assert len(home_rows) == 1 and home_rows[0]["map"] == 0
        assert distance(home_rows[0], start_innkeeper) < 15.0
        start_zone = home_rows[0]["zone"]

        before_ironforge_walk = player.snapshot()["character"]
        assert before_ironforge_walk is not None and before_ironforge_walk["alive"]
        assert distance(before_ironforge_walk["position"], if_entrance) > 400.0
        moved, walk_samples = await follow(
            player.move_to(if_entrance["x"], if_entrance["y"], if_entrance["z"]),
            expected_map=0,
            destination_map=TRAM_MAP,
            label="walk from Ironforge innkeeper to tram entrance",
        )
        assert moved["result"] in {"arrived", "partial", "interrupted"}, moved
        assert (
            max(
                distance(sample["client"], before_ironforge_walk["position"])
                for sample in walk_samples
            )
            > 400.0
        )
        entered_event = player.events(("portal_traversed",))[-1]
        entered = {
            "result": "traversed",
            "trigger": entered_event["trigger"],
            "from_map": entered_event["from_map"],
            "to_map": entered_event["to_map"],
            "position": entered_event["position"],
        }
        assert entered["result"] == "traversed", entered
        assert entered["trigger"] == IF_ENTRANCE_TRIGGER
        assert entered["from_map"] == 0 and entered["to_map"] == TRAM_MAP
        assert entered["position"] is not None
        assert distance(entered["position"], tram_entry) < 3.0
        await asyncio.sleep(0.5)
        in_tram_map = player.snapshot()["character"]
        assert in_tram_map is not None and in_tram_map["alive"]
        assert in_tram_map["health"] > 0 and in_tram_map["map_id"] == TRAM_MAP
        await wait_for_saved_position(TRAM_MAP, tram_entry, "Deeprun Tram entrance")

        moved, tram_walk_samples = await follow(
            player.move_to(south_platform["x"], south_platform["y"], south_platform["z"]),
            expected_map=TRAM_MAP,
            label="walk from tram entrance to Ironforge platform",
        )
        assert moved["result"] == "arrived", moved
        on_platform = player.snapshot()["character"]
        assert on_platform is not None and on_platform["alive"] and on_platform["health"] > 0
        assert on_platform["map_id"] == TRAM_MAP
        assert distance(on_platform["position"], south_platform) < 2.0
        assert (
            max(distance(sample["client"], in_tram_map["position"]) for sample in tram_walk_samples)
            > 30.0
        )
        await wait_for_saved_position(TRAM_MAP, on_platform["position"], "Ironforge platform")

        shared = {"guid": None}
        ride_stop = asyncio.Event()
        monitor_failure: BaseException | None = None
        client_samples: list[dict] = []
        server_samples: list[dict] = []

        async def monitor_trajectory() -> None:
            nonlocal monitor_failure
            while not ride_stop.is_set():
                try:
                    snapshot = player.snapshot()
                    character = snapshot["character"]
                    ride = snapshot["transport"]
                    assert character is not None and character["alive"]
                    assert character["health"] > 0 and character["map_id"] == TRAM_MAP
                    row = {
                        "at": time.monotonic(),
                        "client": character["position"],
                        "riding": ride is not None,
                    }
                    if ride is not None:
                        if shared["guid"] is not None:
                            assert ride["transport"] == shared["guid"]
                        assert ride["entry"] == TRAM_ENTRY and ride["map_id"] == TRAM_MAP
                        gap = distance(character["position"], ride["position"])
                        assert gap < 2.0, (gap, character["position"], ride["position"])
                        row["transport"] = ride["transport_position"]
                        row["stopped"] = ride["stopped"]
                    else:
                        assert distance(character["position"], south_platform) < 8.0
                        row["transport"] = None
                    client_samples.append(row)
                except BaseException as exc:
                    monitor_failure = exc
                    ride_stop.set()
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ride_stop.wait(), timeout=0.25)

        async def monitor_database() -> None:
            nonlocal monitor_failure
            last_database = 0.0
            while not ride_stop.is_set():
                try:
                    now = time.monotonic()
                    if now - last_database < 2.0:
                        await asyncio.sleep(0.1)
                        continue
                    assert client.map_id == TRAM_MAP
                    started = time.monotonic()
                    server = await saved_character(expected_map=TRAM_MAP)
                    assert server["map"] == TRAM_MAP
                    route = [sample for sample in client_samples if sample["at"] >= started - 10.0]
                    if route:
                        gap = min(distance(server, sample["client"]) for sample in route)
                        assert gap < 35.0, (gap, server, route[-3:])
                    server_samples.append({"at": time.monotonic(), **server})
                    last_database = time.monotonic()
                except BaseException as exc:
                    monitor_failure = exc
                    ride_stop.set()
                    return
                await asyncio.sleep(0.1)

        trajectory_task = asyncio.create_task(monitor_trajectory())
        database_task = asyncio.create_task(monitor_database())
        live_arrivals = None
        try:
            target = None
            deadline = time.monotonic() + 190.0
            while time.monotonic() < deadline:
                snapshot = player.snapshot()
                character = snapshot["character"]
                assert character is not None and character["alive"]
                assert character["health"] > 0 and character["map_id"] == TRAM_MAP
                assert distance(character["position"], south_platform) < 3.0
                trams = await player.transports()
                row = next((item for item in trams if item["entry"] == TRAM_ENTRY), None)
                if row is not None:
                    assert row["period_ms"] == schedule.period_ms
                    assert row["next_stop"] is not None
                    if (
                        row["stopped"]
                        and row["next_stop"]["docked"]
                        and row["next_stop"]["remaining_ms"] > 8000
                        and row["transport_position"]["y"] < 30.0
                    ):
                        target = row
                        break
                await asyncio.sleep(0.5)
            assert target is not None, "Deeprun Tram did not stop at Ironforge within 190s"

            target_guid = target["transport"]
            shared["guid"] = target_guid
            guid = int(target_guid, 16)
            deck_point = await player.transport_point(guid, 0.0, 0.0, DECK_LOCAL_Z)
            assert deck_point is not None and deck_point["stopped"] is True
            deck_world = deck_point["position"]
            assert distance(deck_world, south_platform) < 8.0
            stepped_on = await player.move_to(
                deck_world["x"],
                deck_world["y"],
                deck_world["z"],
                pathfind=False,
            )
            assert stepped_on["result"] == "arrived", stepped_on
            on_deck = player.snapshot()["character"]
            assert on_deck is not None and on_deck["alive"] and on_deck["map_id"] == TRAM_MAP
            assert distance(on_deck["position"], deck_world) < 2.0
            await wait_for_saved_position(TRAM_MAP, on_deck["position"], "tram deck", tolerance=3.0)

            boarded = await player.board_transport(guid)
            assert boarded["result"] == "boarded", boarded
            assert boarded["transport"] == target_guid and boarded["entry"] == TRAM_ENTRY
            assert boarded["period_ms"] == schedule.period_ms
            local = boarded["local_position"]
            assert math.hypot(local["x"], local["y"]) < 2.0
            assert local["z"] == pytest.approx(DECK_LOCAL_Z, abs=0.5)
            await asyncio.sleep(0.5)
            after_board = player.snapshot()
            assert after_board["character"]["alive"] is True
            assert after_board["character"]["health"] > 0
            assert after_board["character"]["map_id"] == TRAM_MAP
            assert after_board["transport"] is not None
            assert after_board["transport"]["transport"] == target_guid
            assert after_board["transport"]["stopped"] is True
            await wait_for_saved_position(
                TRAM_MAP, after_board["character"]["position"], "boarding the tram"
            )
            assert player.events(("transport_boarded",))[-1]["transport"] == target_guid

            live_arrivals = player.observe_events(("transport_stopped",))
            ride, _snapshot = await wait_for_ride(
                lambda ride, _snapshot: not ride["stopped"],
                "Ironforge tram departure",
                schedule.period_ms / 1000.0,
                target_guid,
            )
            assert ride["transport_position"]["y"] < 30.0
            departed = await wait_for_event(
                "transport_departed",
                "tram departure event",
                predicate=lambda event: (
                    event["entry"] == TRAM_ENTRY and event["map_id"] == TRAM_MAP
                ),
            )
            assert departed["node_index"] == origin_stop.node_index

            midpoint, midpoint_snapshot = await wait_for_ride(
                lambda ride, _snapshot: (
                    ride["transport_position"]["y"] > 1200.0
                    and ride["transport_position"]["z"] < -90.0
                ),
                "mid-tunnel tram motion",
                50.0,
                target_guid,
            )
            assert midpoint_snapshot["character"]["alive"] is True
            assert midpoint_snapshot["character"]["health"] > 0
            assert distance(midpoint_snapshot["character"]["position"], midpoint["position"]) < 2.0
            assert midpoint["transport_position"]["z"] < -90.0

            arrival, arrival_snapshot = await wait_for_ride(
                lambda ride, _snapshot: (
                    ride["stopped"] and ride["transport_position"]["y"] > 2400.0
                ),
                "Stormwind tram arrival",
                90.0,
                target_guid,
            )
            assert arrival["transport_position"] == pytest.approx(
                {"x": round(far_stop.x, 2), "y": round(far_stop.y, 2), "z": round(far_stop.z, 2)}
            )
            expected_deck_arrival = {
                "x": far_stop.x,
                "y": far_stop.y,
                "z": far_stop.z + DECK_LOCAL_Z,
            }
            assert distance(arrival_snapshot["character"]["position"], expected_deck_arrival) < 2.0
            assert distance(arrival["position"], expected_deck_arrival) < 2.0
            async with asyncio.timeout(10):
                async for event in live_arrivals:
                    if event.data["entry"] == TRAM_ENTRY and event.data["map_id"] == TRAM_MAP:
                        assert event.data["node_index"] == far_stop.node_index
                        break
        finally:
            if live_arrivals is not None:
                live_arrivals.close()
            ride_stop.set()
            await asyncio.gather(trajectory_task, database_task, return_exceptions=True)
        if monitor_failure is not None:
            raise monitor_failure

        arrival_server = await wait_for_saved_position(
            TRAM_MAP,
            arrival_snapshot["character"]["position"],
            "Stormwind tram arrival",
            tolerance=5.0,
        )
        server_samples.append({"at": time.monotonic(), **arrival_server})

        riding = [sample for sample in client_samples if sample["riding"]]
        assert riding and any(sample["stopped"] is False for sample in riding)
        assert (
            max(sample["client"]["y"] for sample in riding)
            - min(sample["client"]["y"] for sample in riding)
            > 2000.0
        )
        assert min(sample["client"]["z"] for sample in riding) < -100.0
        assert max(sample["client"]["y"] for sample in riding) > 2400.0
        assert server_samples, "no server database samples were collected during the tram run"
        assert (
            max(sample["y"] for sample in server_samples)
            - min(sample["y"] for sample in server_samples)
            > 2000.0
        ), server_samples
        assert min(sample["z"] for sample in server_samples) < -90.0, server_samples
        assert max(sample["y"] for sample in server_samples) > 2400.0, server_samples

        before_leave = player.snapshot()
        assert before_leave["character"]["alive"] is True
        left = await player.leave_transport()
        assert left["result"] == "left", left
        assert left["transport"] == target_guid and left["entry"] == TRAM_ENTRY
        assert left["map_id"] == TRAM_MAP
        assert distance(left["position"], before_leave["character"]["position"]) < 2.0
        await asyncio.sleep(0.5)
        on_station = player.snapshot()
        assert on_station["transport"] is None
        assert on_station["character"]["alive"] is True
        assert on_station["character"]["health"] > 0
        assert on_station["character"]["map_id"] == TRAM_MAP
        assert distance(on_station["character"]["position"], left["position"]) < 2.0
        await wait_for_saved_position(TRAM_MAP, left["position"], "leaving the tram")

        moved = await player.move_to(
            north_platform["x"],
            north_platform["y"],
            north_platform["z"],
            pathfind=False,
        )
        assert moved["result"] == "arrived", moved
        await wait_for_saved_position(TRAM_MAP, north_platform, "Stormwind platform")

        moved, exit_walk_samples = await follow(
            player.move_to(north_exit["x"], north_exit["y"], north_exit["z"]),
            expected_map=TRAM_MAP,
            destination_map=0,
            label="walk from tram platform to Stormwind exit",
        )
        assert moved["result"] in {"arrived", "partial", "interrupted"}, moved
        assert (
            max(distance(sample["client"], north_platform) for sample in exit_walk_samples) > 30.0
        )
        exited_event = player.events(("portal_traversed",))[-1]
        exited = {
            "result": "traversed",
            "trigger": exited_event["trigger"],
            "from_map": exited_event["from_map"],
            "to_map": exited_event["to_map"],
            "position": exited_event["position"],
        }
        assert exited["result"] == "traversed", exited
        assert exited["trigger"] == TRAM_SW_EXIT_TRIGGER
        assert exited["from_map"] == TRAM_MAP and exited["to_map"] == 0
        assert exited["position"] is not None
        assert distance(exited["position"], sw_exit_target) < 3.0
        await asyncio.sleep(0.5)
        back_in_world = player.snapshot()["character"]
        assert back_in_world is not None and back_in_world["alive"]
        assert back_in_world["health"] > 0 and back_in_world["map_id"] == 0
        await wait_for_saved_position(0, sw_exit_target, "Stormwind tram exit")

        before_stormwind_walk = player.snapshot()["character"]
        assert before_stormwind_walk is not None and before_stormwind_walk["alive"]
        assert distance(before_stormwind_walk["position"], destination_spot) > 500.0
        moved, stormwind_walk_samples = await follow(
            player.move_to(destination_spot["x"], destination_spot["y"], destination_spot["z"]),
            expected_map=0,
            label="walk from Stormwind tram exit to innkeeper",
        )
        assert moved["result"] == "arrived", moved
        at_destination = player.snapshot()["character"]
        assert at_destination is not None and at_destination["alive"]
        assert at_destination["health"] > 0 and at_destination["map_id"] == 0
        assert distance(at_destination["position"], destination_innkeeper) < 5.0
        assert (
            max(
                distance(sample["client"], before_stormwind_walk["position"])
                for sample in stormwind_walk_samples
            )
            > 500.0
        )
        await wait_for_saved_position(0, at_destination["position"], "Stormwind innkeeper")

        destination_npc = await wait_for_object(DESTINATION_INNKEEPER, innkeeper=True)
        destination_guid = int(destination_npc["guid"], 16)
        destination_bound = await player.bind_home(destination_guid)
        assert destination_bound["result"] == "bound", destination_bound
        assert destination_bound["binder"] == destination_npc["guid"]
        assert destination_bound["map_id"] == 0
        assert destination_bound["area_id"] != start_bound["area_id"]
        destination_home_rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, zone, position_x AS x, position_y AS y, position_z AS z "
            "FROM character_homebind WHERE guid = %s",
            client.guid,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["map"] == 0
                and rows[0]["zone"] != start_zone
                and distance(rows[0], destination_innkeeper) < 15.0
            ),
            before=saveall,
        )
        assert len(destination_home_rows) == 1 and destination_home_rows[0]["map"] == 0
        assert destination_home_rows[0]["zone"] != start_zone
        assert distance(destination_home_rows[0], destination_innkeeper) < 15.0

        final = player.snapshot()
        assert final["character"]["alive"] is True
        assert final["character"]["health"] > 0 and final["character"]["map_id"] == 0
        assert final["transport"] is None
        assert final["home"]["binder"] == destination_npc["guid"]
        assert distance(final["character"]["position"], destination_innkeeper) < 5.0
        await wait_for_saved_position(0, final["character"]["position"], "final innkeeper position")

        observed = player.events(("transport_observed",))
        assert any(event["entry"] == TRAM_ENTRY for event in observed)
        assert all(event["source"] == "gameobject_update" for event in observed)
        assert len(player.events(("transport_boarded",))) == 1
        assert any(event["entry"] == TRAM_ENTRY for event in player.events(("transport_departed",)))
        assert any(event["entry"] == TRAM_ENTRY for event in player.events(("transport_stopped",)))
        assert len(player.events(("transport_left",))) == 1
        traversed = player.events(("portal_traversed",))
        assert [(event["from_map"], event["to_map"]) for event in traversed] == [
            (0, TRAM_MAP),
            (TRAM_MAP, 0),
        ]
        bound_events = player.events(("player_bound",))
        assert [event["binder"] for event in bound_events] == [
            start_npc["guid"],
            destination_npc["guid"],
        ]
        tram_connections = [
            connection
            for connection in player.travel_graph(mode="tram")["connections"]
            if connection["source"].get("transport_entry") == TRAM_ENTRY
            and connection["status"] == "verified"
        ]
        assert len(tram_connections) == 1, tram_connections
        tram = tram_connections[0]
        assert tram["destination"]["map_id"] == TRAM_MAP
        assert tram["schedules"]["period_ms"] == schedule.period_ms
        assert tram["schedules"]["observed_seconds"] > 50.0
        assert {"transport_observed", "transport_departed", "transport_stopped"} <= {
            evidence["event"] for evidence in tram["evidence"]
        }
        assert tram["confidence"] == 1.0 and tram["directionality"] == "directed"

        destination_name = str(destination_bound["area"]).replace("_", " ").title()
        saved_map, saved_position = client.map_id, client.position
        client.map_id = 0
        client.position = Position(start_spot["x"], start_spot["y"], start_spot["z"])
        try:
            planned = player.plan_travel(destination_name, policy="fastest")
        finally:
            client.map_id = saved_map
            client.position = saved_position
        assert planned["result"] == "routes", planned
        assert planned["routes"][0]["mode"] == "tram", planned
        assert any(step["mode"] == "tram" for step in planned["routes"][0]["steps"])
        assert not player.events(("unparsed", "client_error"))

        return {
            "target": target,
            "boarded": boarded,
            "departed": departed,
            "midpoint": midpoint,
            "arrival": arrival,
            "left": left,
            "entered": entered,
            "exited": exited,
            "period_ms": schedule.period_ms,
            "client_samples": client_samples,
            "server_samples": server_samples,
        }

    summary = world(scenario, timeout=1200.0)
    assert summary["boarded"]["entry"] == TRAM_ENTRY
    assert summary["departed"]["entry"] == TRAM_ENTRY
    assert summary["midpoint"]["transport_position"]["y"] > 1200.0
    assert summary["midpoint"]["transport_position"]["z"] < -90.0
    assert summary["arrival"]["stopped"] is True
    assert summary["entered"]["to_map"] == TRAM_MAP
    assert summary["exited"]["to_map"] == 0

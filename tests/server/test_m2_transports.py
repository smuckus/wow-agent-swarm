"""Live scheduled transport coverage for ships and zeppelins."""

import asyncio
import contextlib
import math
import os
import time

import pytest

from wowswarm.client.objects import F, Position
from wowswarm.client.transports import load_transport_schedule
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

TRANSPORT_ENTRY = 176310
TRANSPORT_NAME = "Serenity's Shore"
MENETHIL_MAP = 0
AUBERDINE_MAP = 1
START_INNKEEPER = "Innkeeper Helbrek"
DESTINATION_INNKEEPER = "Innkeeper Shaussiy"
ZEPPELIN_ENTRY = 164871
ZEPPELIN_NAME = "Zeppelin - Orgrimmar to Undercity"
ORGRIMMAR_MAP = 1
UNDERCITY_MAP = 0


def distance(a: dict, b: dict) -> float:
    return math.dist(
        (a["x"], a["y"], a.get("z", 0.0)),
        (b["x"], b["y"], b.get("z", 0.0)),
    )


@pytest.fixture
def transport_setup(query, settings, eventually):
    templates = query(
        "mangos",
        "SELECT entry, name, type, data0 AS path_id, data1 AS speed, data2 AS accel "
        "FROM gameobject_template WHERE entry = %s AND type = 15 LIMIT 1",
        TRANSPORT_ENTRY,
    )
    if not templates:
        pytest.skip(f"missing transport template {TRANSPORT_ENTRY}")
    template = templates[0]
    periods = query(
        "mangos",
        "SELECT period FROM transports WHERE entry = %s AND build <= 5875 "
        "ORDER BY build DESC LIMIT 1",
        TRANSPORT_ENTRY,
    )
    if not periods:
        pytest.skip(f"missing server transport period for {TRANSPORT_ENTRY}")
    server_period = int(periods[0]["period"])
    schedule = load_transport_schedule(
        TRANSPORT_ENTRY,
        int(template["path_id"]),
        float(template["speed"]),
        float(template["accel"]),
        settings.data_dir,
    )
    if schedule is None:
        pytest.skip("TaxiPathNode.dbc is unavailable for transport routing")
    assert schedule.period_ms == server_period
    assert template["name"] == TRANSPORT_NAME

    menethil_stop = next(stop for stop in schedule.stops if stop.map_id == MENETHIL_MAP)
    auberdine_stop = next(stop for stop in schedule.stops if stop.map_id == AUBERDINE_MAP)

    def innkeeper(name: str, map_id: int) -> dict:
        rows = query(
            "mangos",
            "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
            "FROM creature c JOIN creature_template t ON t.entry = c.id "
            "WHERE t.name = %s AND c.map = %s LIMIT 1",
            name,
            map_id,
        )
        if not rows:
            pytest.skip(f"missing innkeeper {name!r} on map {map_id}")
        return rows[0]

    start_innkeeper = innkeeper(START_INNKEEPER, MENETHIL_MAP)
    destination_innkeeper = innkeeper(DESTINATION_INNKEEPER, AUBERDINE_MAP)
    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")

    def navigation_call(label: str, call):
        try:
            return call()
        except NavigationError as exc:
            reason = f"navigation service required for {label}: {exc}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)

    def dock(map_id: int, stop, label: str) -> dict:
        point = navigation_call(
            label,
            lambda: nav.nearest(
                map_id,
                (stop.x, stop.y, 6.0),
                search=(20.0, 20.0, 15.0),
            ),
        )
        if point is None:
            reason = f"navigation service could not find {label}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        payload = {"x": point[0], "y": point[1], "z": point[2]}
        assert 5.0 <= distance(payload, {"x": stop.x, "y": stop.y, "z": stop.z}) <= 65.0
        return payload

    def nearby_floor(map_id: int, npc: dict, label: str) -> tuple[float, float, float]:
        floor = navigation_call(
            label,
            lambda: nav.nearest(
                map_id,
                (npc["x"], npc["y"], npc["z"] + 1.5),
                search=(5.0, 5.0, 5.0),
            ),
        )
        if floor is None:
            reason = f"navigation service could not find the floor by {label}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        return floor

    menethil_dock = dock(MENETHIL_MAP, menethil_stop, "Menethil dock")
    auberdine_dock = dock(AUBERDINE_MAP, auberdine_stop, "Auberdine dock")
    start_floor = nearby_floor(MENETHIL_MAP, start_innkeeper, START_INNKEEPER)
    destination_floor = nearby_floor(AUBERDINE_MAP, destination_innkeeper, DESTINATION_INNKEEPER)
    start_spot = (start_floor[0] + 1.5, start_floor[1], start_floor[2])
    destination_spot = (
        destination_floor[0] + 1.5,
        destination_floor[1],
        destination_floor[2],
    )

    menethil_path = navigation_call(
        "Menethil innkeeper to dock",
        lambda: nav.path(MENETHIL_MAP, start_spot, tuple(menethil_dock.values()), step=2.0),
    )
    auberdine_path = navigation_call(
        "Auberdine dock to innkeeper",
        lambda: nav.path(AUBERDINE_MAP, tuple(auberdine_dock.values()), destination_spot, step=2.0),
    )
    assert menethil_path.status == "complete" and menethil_path.length > 200.0
    assert auberdine_path.status == "complete" and auberdine_path.length > 200.0

    def prepare(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET level = 60, map = %s, position_x = %s, "
            "position_y = %s, position_z = %s, orientation = 0 WHERE name = %s",
            MENETHIL_MAP,
            start_spot[0],
            start_spot[1],
            start_spot[2],
            name,
        )

    return {
        "schedule": schedule,
        "period_ms": server_period,
        "menethil_stop": menethil_stop,
        "auberdine_stop": auberdine_stop,
        "start_innkeeper": start_innkeeper,
        "destination_innkeeper": destination_innkeeper,
        "start_spot": start_spot,
        "destination_spot": destination_spot,
        "menethil_dock": menethil_dock,
        "auberdine_dock": auberdine_dock,
        "prepare": prepare,
    }


@pytest.fixture
def zeppelin_setup(query, settings, eventually):
    templates = query(
        "mangos",
        "SELECT entry, name, type, data0 AS path_id, data1 AS speed, data2 AS accel "
        "FROM gameobject_template WHERE entry = %s AND type = 15 LIMIT 1",
        ZEPPELIN_ENTRY,
    )
    if not templates:
        pytest.skip(f"missing zeppelin template {ZEPPELIN_ENTRY}")
    template = templates[0]
    periods = query(
        "mangos",
        "SELECT period FROM transports WHERE entry = %s AND build <= 5875 "
        "ORDER BY build DESC LIMIT 1",
        ZEPPELIN_ENTRY,
    )
    if not periods:
        pytest.skip(f"missing server zeppelin period for {ZEPPELIN_ENTRY}")
    server_period = int(periods[0]["period"])
    schedule = load_transport_schedule(
        ZEPPELIN_ENTRY,
        int(template["path_id"]),
        float(template["speed"]),
        float(template["accel"]),
        settings.data_dir,
    )
    if schedule is None:
        pytest.skip("TaxiPathNode.dbc is unavailable for zeppelin routing")
    assert schedule.period_ms == server_period
    assert template["name"] == ZEPPELIN_NAME

    orgrimmar_stop = next(stop for stop in schedule.stops if stop.map_id == ORGRIMMAR_MAP)
    undercity_stop = next(stop for stop in schedule.stops if stop.map_id == UNDERCITY_MAP)
    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")

    def dock(map_id: int, stop, label: str) -> dict:
        try:
            point = nav.nearest(
                map_id,
                (stop.x, stop.y, stop.z),
                search=(20.0, 20.0, 25.0),
            )
        except NavigationError as exc:
            reason = f"navigation service required for {label}: {exc}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        if point is None:
            reason = f"navigation service could not find {label}"
            if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
                pytest.fail(reason)
            pytest.skip(reason)
        payload = {"x": point[0], "y": point[1], "z": point[2]}
        assert 5.0 <= distance(payload, {"x": stop.x, "y": stop.y, "z": stop.z}) <= 65.0
        return payload

    orgrimmar_dock = dock(ORGRIMMAR_MAP, orgrimmar_stop, "Orgrimmar zeppelin tower")
    undercity_dock = dock(UNDERCITY_MAP, undercity_stop, "Undercity zeppelin tower")

    def prepare(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET level = 60, map = %s, position_x = %s, "
            "position_y = %s, position_z = %s, orientation = 0 WHERE name = %s",
            ORGRIMMAR_MAP,
            orgrimmar_dock["x"],
            orgrimmar_dock["y"],
            orgrimmar_dock["z"],
            name,
        )

    return {
        "schedule": schedule,
        "period_ms": server_period,
        "orgrimmar_stop": orgrimmar_stop,
        "undercity_stop": undercity_stop,
        "orgrimmar_dock": orgrimmar_dock,
        "undercity_dock": undercity_dock,
        "prepare": prepare,
    }


def test_orgrimmar_to_undercity_by_zeppelin(world, query, saveall, zeppelin_setup):
    schedule = zeppelin_setup["schedule"]
    server_period = zeppelin_setup["period_ms"]
    orgrimmar_stop = zeppelin_setup["orgrimmar_stop"]
    undercity_stop = zeppelin_setup["undercity_stop"]
    orgrimmar_dock = zeppelin_setup["orgrimmar_dock"]
    undercity_dock = zeppelin_setup["undercity_dock"]
    prepare = zeppelin_setup["prepare"]

    async def scenario(new_client):
        client = await new_client(race="orc", class_="warrior", before_login=prepare, gm_speed=100)
        player = PlayerAPI(client)
        before_learning = player.plan_travel("Undercity")
        assert before_learning["result"] != "routes" or not any(
            step["mode"] == "zeppelin"
            for route in before_learning["routes"]
            for step in route["steps"]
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
            tolerance: float = 3.0,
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

        async def wait_for_event(
            kind: str, label: str, *, timeout: float = 5.0, predicate=None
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
            missing_health_since: float | None = None
            while time.monotonic() < deadline:
                me = client.me
                if me is None or F.UNIT_HEALTH not in me.fields:
                    now = time.monotonic()
                    if missing_health_since is None:
                        missing_health_since = now
                    elif now - missing_health_since > 5.0:
                        pytest.fail(f"character health was not observed during {label}")
                    await asyncio.sleep(0.05)
                    continue
                missing_health_since = None
                snapshot = player.snapshot()
                character = snapshot["character"]
                ride = snapshot["transport"]
                assert character is not None and character["alive"], label
                assert character["health"] > 0, label
                assert ride is not None and ride["transport"] == guid, (label, snapshot)
                assert ride["entry"] == ZEPPELIN_ENTRY and ride["period_ms"] == server_period
                if ride["map_id"] == character["map_id"]:
                    gap = distance(character["position"], ride["position"])
                    assert gap < 2.0, (label, gap, character["position"], ride["position"])
                else:
                    assert {ride["map_id"], character["map_id"]} == {
                        ORGRIMMAR_MAP,
                        UNDERCITY_MAP,
                    }
                if predicate(ride, snapshot):
                    return ride, snapshot
                await asyncio.sleep(0.25)
            pytest.fail(f"timed out waiting for {label}")

        initial = player.snapshot()
        character = initial["character"]
        assert character is not None and character["alive"] is True
        assert character["health"] > 0 and character["map_id"] == ORGRIMMAR_MAP
        assert distance(character["position"], orgrimmar_dock) < 2.0
        initial_server = await saved_character(expected_map=ORGRIMMAR_MAP)
        assert initial_server["map"] == ORGRIMMAR_MAP
        assert distance(initial_server, character["position"]) < 2.0

        target_guid: str | None = None
        monitor_stop = asyncio.Event()
        monitor_failure: BaseException | None = None
        samples: list[dict] = []
        server_samples: list[dict] = []

        async def monitor() -> None:
            nonlocal monitor_failure
            last_database = 0.0
            while not monitor_stop.is_set():
                try:
                    me = client.me
                    if me is None or F.UNIT_HEALTH not in me.fields:
                        await asyncio.sleep(0.05)
                        continue
                    snapshot = player.snapshot()
                    character = snapshot["character"]
                    ride = snapshot["transport"]
                    assert character is not None and character["alive"]
                    assert character["health"] > 0
                    assert character["map_id"] in {ORGRIMMAR_MAP, UNDERCITY_MAP}
                    sample = {
                        "at": time.monotonic(),
                        "map": character["map_id"],
                        "client": character["position"],
                        "stopped": None if ride is None else ride["stopped"],
                    }
                    if ride is not None:
                        assert ride["entry"] == ZEPPELIN_ENTRY
                        assert ride["period_ms"] == server_period
                        if target_guid is not None:
                            assert ride["transport"] == target_guid
                            sample["transport"] = ride["position"]
                        if ride["map_id"] == character["map_id"]:
                            gap = distance(character["position"], ride["position"])
                            assert gap < 2.0, (gap, character["position"], ride["position"])
                    samples.append(sample)
                    now = time.monotonic()
                    if ride is not None and now - last_database >= 2.0:
                        server = await saved_character(expected_map=character["map_id"])
                        assert server["map"] == character["map_id"], server
                        recent = [
                            row
                            for row in samples[-40:]
                            if row["map"] == server["map"] and row.get("transport") is not None
                        ]
                        if recent:
                            gap = min(distance(server, row["client"]) for row in recent)
                            assert gap < 50.0, (gap, server, recent[-3:])
                            server_samples.append(server)
                        last_database = time.monotonic()
                except BaseException as exc:
                    monitor_failure = exc
                    monitor_stop.set()
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(monitor_stop.wait(), timeout=0.25)

        monitor_task = asyncio.create_task(monitor())
        try:
            target = None
            deadline = time.monotonic() + 420.0
            polls = 0
            while time.monotonic() < deadline:
                transports = await player.transports()
                row = next((item for item in transports if item["entry"] == ZEPPELIN_ENTRY), None)
                if row is not None:
                    assert row["period_ms"] == server_period
                    assert row["name"] == ZEPPELIN_NAME
                    if row["map_id"] == ORGRIMMAR_MAP and row["stopped"]:
                        stop = row["next_stop"]
                        remaining = (
                            stop["depart_ms"] - row["phase_ms"]
                            if stop is not None and stop["docked"]
                            else 0.0
                        )
                        if remaining > 8_000:
                            target = row
                            break
                if polls % 10 == 0:
                    server = await saved_character(expected_map=ORGRIMMAR_MAP)
                    assert server["map"] == ORGRIMMAR_MAP
                    assert distance(server, orgrimmar_dock) < 5.0
                polls += 1
                await asyncio.sleep(1.0)
            assert target is not None, "zeppelin did not dock at Orgrimmar within 420s"
            assert (
                distance(
                    target["transport_position"],
                    {
                        "x": orgrimmar_stop.x,
                        "y": orgrimmar_stop.y,
                        "z": orgrimmar_stop.z,
                    },
                )
                < 2.0
            )

            target_guid = target["transport"]
            guid = int(target_guid, 16)
            deck_point = await player.transport_point(guid, 3.0, -5.0, -17.9)
            assert deck_point is not None and deck_point["stopped"] is True
            deck_world = deck_point["position"]
            stepped_on_deck = await player.move_to(
                deck_world["x"],
                deck_world["y"],
                deck_world["z"],
                pathfind=False,
            )
            assert stepped_on_deck["result"] == "arrived", stepped_on_deck
            on_deck = player.snapshot()
            assert on_deck["character"]["alive"] is True
            assert on_deck["character"]["map_id"] == ORGRIMMAR_MAP
            assert distance(on_deck["character"]["position"], deck_world) < 2.0
            await wait_for_saved_position(
                ORGRIMMAR_MAP, deck_world, "walking onto the zeppelin deck", tolerance=3.0
            )
            pre_board = on_deck
            boarded = await player.board_transport(guid)
            assert boarded["result"] == "boarded", boarded
            assert boarded["transport"] == target_guid
            assert boarded["entry"] == ZEPPELIN_ENTRY
            assert boarded["name"] == ZEPPELIN_NAME
            assert boarded["period_ms"] == server_period
            assert distance(boarded["position"], pre_board["character"]["position"]) < 2.0
            local = boarded["local_position"]
            assert abs(local["x"] - 3.0) < 1.0, local
            assert abs(local["y"] + 5.0) < 1.0, local
            assert abs(local["z"] + 17.9) < 1.0, local
            await asyncio.sleep(0.5)
            after_board = player.snapshot()
            assert after_board["character"]["alive"] is True
            assert after_board["character"]["map_id"] == ORGRIMMAR_MAP
            assert after_board["transport"] is not None
            assert after_board["transport"]["transport"] == target_guid
            assert after_board["transport"]["stopped"] is True
            assert (
                distance(
                    after_board["character"]["position"],
                    pre_board["character"]["position"],
                )
                < 2.0
            )
            await wait_for_saved_position(
                ORGRIMMAR_MAP,
                after_board["character"]["position"],
                "boarding the zeppelin",
            )
            assert player.events(("transport_boarded",))[-1]["transport"] == target_guid

            ride, _snapshot = await wait_for_ride(
                lambda ride, _snapshot: ride["map_id"] == ORGRIMMAR_MAP and not ride["stopped"],
                "Orgrimmar departure",
                120.0,
                target_guid,
            )
            departed = await wait_for_event(
                "transport_departed",
                "Orgrimmar departure event",
                predicate=lambda event: event["map_id"] == ORGRIMMAR_MAP,
            )
            assert departed["node_index"] == orgrimmar_stop.node_index

            ride, snapshot = await wait_for_ride(
                lambda ride, snap: (
                    ride["map_id"] == UNDERCITY_MAP and snap["character"]["map_id"] == UNDERCITY_MAP
                ),
                "map transition to Undercity map",
                200.0,
                target_guid,
            )
            map_changes = player.events(("transport_map_changed",))
            assert [(event["from_map"], event["to_map"]) for event in map_changes] == [
                (ORGRIMMAR_MAP, UNDERCITY_MAP)
            ]
            assert map_changes[-1]["transport"] == target_guid
            teleport_events = player.events(("teleported",))
            assert teleport_events[-1]["map"] == UNDERCITY_MAP
            assert teleport_events[-1]["transport"] == target_guid
            local_at_teleport = teleport_events[-1]["transport_local_position"]
            assert math.hypot(local_at_teleport["x"], local_at_teleport["y"]) < 100.0
            assert distance(teleport_events[-1]["position"], local_at_teleport) > 1000.0

            ride, snapshot = await wait_for_ride(
                lambda ride, snap: (
                    ride["map_id"] == UNDERCITY_MAP
                    and snap["character"]["map_id"] == UNDERCITY_MAP
                    and ride["stopped"]
                ),
                "Undercity zeppelin stop",
                180.0,
                target_guid,
            )
            assert (
                distance(
                    ride["transport_position"],
                    {
                        "x": undercity_stop.x,
                        "y": undercity_stop.y,
                        "z": undercity_stop.z,
                    },
                )
                < 2.0
            )
            assert distance(snapshot["character"]["position"], ride["position"]) < 2.0
            stopped = await wait_for_event(
                "transport_stopped",
                "Undercity stop event",
                predicate=lambda event: event["map_id"] == UNDERCITY_MAP,
            )
            assert stopped["node_index"] == undercity_stop.node_index

            before_leave = player.snapshot()
            left = await player.leave_transport()
            assert left["result"] == "left", left
            assert left["transport"] == target_guid
            assert left["entry"] == ZEPPELIN_ENTRY
            assert left["map_id"] == UNDERCITY_MAP
            assert distance(left["position"], before_leave["character"]["position"]) < 2.0
            assert distance(left["position"], undercity_dock) < 12.0
            off_zeppelin = await player.move_to(
                undercity_dock["x"],
                undercity_dock["y"],
                undercity_dock["z"],
                pathfind=False,
            )
            assert off_zeppelin["result"] == "arrived", off_zeppelin
            await asyncio.sleep(0.5)
            on_tower = player.snapshot()
            assert on_tower["transport"] is None
            assert on_tower["character"]["alive"] is True
            assert on_tower["character"]["map_id"] == UNDERCITY_MAP
            assert distance(on_tower["character"]["position"], undercity_dock) < 2.0
            await wait_for_saved_position(
                UNDERCITY_MAP,
                undercity_dock,
                "leaving the zeppelin",
            )
        finally:
            monitor_stop.set()
            await monitor_task
        if monitor_failure is not None:
            raise monitor_failure

        assert any(sample["stopped"] is False for sample in samples)
        assert any(sample["map"] == ORGRIMMAR_MAP for sample in samples)
        assert any(sample["map"] == UNDERCITY_MAP for sample in samples)
        assert {sample["map"] for sample in server_samples} == {
            ORGRIMMAR_MAP,
            UNDERCITY_MAP,
        }
        assert (
            max(
                distance(row, orgrimmar_dock)
                for row in server_samples
                if row["map"] == ORGRIMMAR_MAP
            )
            > 100.0
        )
        assert (
            max(
                distance(row, undercity_dock)
                for row in server_samples
                if row["map"] == UNDERCITY_MAP
            )
            > 100.0
        )

        observed = player.events(("transport_observed",))
        assert any(event["entry"] == ZEPPELIN_ENTRY for event in observed)
        assert all(event["source"] == "gameobject_update" for event in observed)
        assert len(player.events(("transport_boarded",))) == 1
        assert len(player.events(("transport_left",))) == 1
        assert [(event["from_map"], event["to_map"]) for event in map_changes] == [
            (ORGRIMMAR_MAP, UNDERCITY_MAP)
        ]
        destination_places = [
            place
            for place in player.travel_graph()["places"]
            if place.get("kind") == "area"
            and place.get("map_id") == UNDERCITY_MAP
            and place.get("position") is not None
        ]
        assert destination_places, "arrival did not disclose a destination area"
        destination = min(
            destination_places,
            key=lambda place: distance(place["position"], undercity_dock),
        )
        saved_map, saved_position = client.map_id, client.position
        client.map_id = ORGRIMMAR_MAP
        client.position = Position(orgrimmar_dock["x"], orgrimmar_dock["y"], orgrimmar_dock["z"])
        try:
            planned = player.plan_travel(destination["name"], policy="fastest")
        finally:
            client.map_id = saved_map
            client.position = saved_position
        assert planned["result"] == "routes", planned
        assert planned["routes"][0]["mode"] == "zeppelin", planned
        assert any(step["mode"] == "zeppelin" for step in planned["routes"][0]["steps"])
        assert not player.events(("unparsed", "client_error"))

        return {
            "target": target,
            "boarded": boarded,
            "left": left,
            "map_changes": map_changes,
            "period_ms": server_period,
            "samples": samples,
            "server_samples": server_samples,
        }

    summary = world(scenario, timeout=1200.0)
    assert summary["period_ms"] == schedule.period_ms
    assert summary["boarded"]["result"] == "boarded"
    assert summary["left"]["result"] == "left"
    assert len(summary["samples"]) >= 20
    assert summary["map_changes"]


def test_menethil_to_auberdine_innkeepers_by_ship(
    world, query, eventually, saveall, transport_setup
):
    schedule = transport_setup["schedule"]
    server_period = transport_setup["period_ms"]
    menethil_stop = transport_setup["menethil_stop"]
    auberdine_stop = transport_setup["auberdine_stop"]
    start_innkeeper = transport_setup["start_innkeeper"]
    destination_innkeeper = transport_setup["destination_innkeeper"]
    destination_spot = transport_setup["destination_spot"]
    start_spot = transport_setup["start_spot"]
    menethil_dock = transport_setup["menethil_dock"]
    auberdine_dock = transport_setup["auberdine_dock"]
    prepare = transport_setup["prepare"]

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=prepare, gm_speed=100)
        player = PlayerAPI(client)
        before_learning = player.plan_travel("Auberdine")
        assert before_learning["result"] != "routes" or not any(
            step["mode"] == "boat" for route in before_learning["routes"] for step in route["steps"]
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

        async def follow(coro, *, expected_map: int, label: str):
            samples: list[dict] = []
            stop = asyncio.Event()
            failure: BaseException | None = None

            async def monitor() -> None:
                nonlocal failure
                last_database = 0.0
                while not stop.is_set():
                    try:
                        snapshot = player.snapshot()
                        character = snapshot["character"]
                        assert character is not None and character["alive"], label
                        assert character["health"] > 0, label
                        assert character["map_id"] == expected_map, (label, character)
                        row = {
                            "at": time.monotonic(),
                            "map": expected_map,
                            "client": character["position"],
                        }
                        if row["at"] - last_database >= 2.0:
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
            final = player.snapshot()["character"]
            assert final is not None and final["alive"]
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
                assert character is not None and character["alive"]
                assert character["health"] > 0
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
            kind: str, label: str, *, timeout: float = 5.0, predicate=None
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
            missing_health_since: float | None = None
            while time.monotonic() < deadline:
                me = client.me
                if me is None or F.UNIT_HEALTH not in me.fields:
                    now = time.monotonic()
                    if missing_health_since is None:
                        missing_health_since = now
                    elif now - missing_health_since > 5.0:
                        fields = {} if me is None else sorted(me.fields.items())
                        pytest.fail(
                            f"character health was not observed during {label}: "
                            f"map={client.map_id} self_present={me is not None} fields={fields}"
                        )
                    await asyncio.sleep(0.05)
                    continue
                missing_health_since = None
                snapshot = player.snapshot()
                character = snapshot["character"]
                ride = snapshot["transport"]
                assert character is not None and character["alive"], label
                assert character["health"] > 0, label
                assert ride is not None and ride["transport"] == guid, (label, snapshot)
                assert ride["entry"] == TRANSPORT_ENTRY and ride["period_ms"] == server_period
                if ride["map_id"] == character["map_id"]:
                    gap = distance(character["position"], ride["position"])
                    assert gap < 2.0, (label, gap, character["position"], ride["position"])
                else:
                    assert {ride["map_id"], character["map_id"]} == {
                        MENETHIL_MAP,
                        AUBERDINE_MAP,
                    }
                if predicate(ride, snapshot):
                    return ride, snapshot
                await asyncio.sleep(0.25)
            pytest.fail(f"timed out waiting for {label}")

        initial = player.snapshot()
        character = initial["character"]
        assert character is not None and character["alive"] is True
        assert character["health"] > 0 and character["map_id"] == MENETHIL_MAP
        assert distance(character["position"], start_innkeeper) < 5.0
        initial_server = await saved_character()
        assert initial_server["map"] == MENETHIL_MAP
        assert distance(initial_server, character["position"]) < 5.0

        start_npc = await wait_for_object(START_INNKEEPER, innkeeper=True)
        start_guid = int(start_npc["guid"], 16)
        start_bound = await player.bind_home(start_guid)
        assert start_bound["result"] == "bound", start_bound
        assert start_bound["binder"] == start_npc["guid"]
        assert start_bound["map_id"] == MENETHIL_MAP
        home_rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, zone, position_x AS x, position_y AS y, position_z AS z "
            "FROM character_homebind WHERE guid = %s",
            client.guid,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["map"] == MENETHIL_MAP
                and distance(rows[0], start_innkeeper) < 15.0
            ),
            before=saveall,
        )
        assert len(home_rows) == 1 and home_rows[0]["map"] == MENETHIL_MAP
        assert distance(home_rows[0], start_innkeeper) < 15.0
        start_area_id = start_bound["area_id"]
        start_zone = home_rows[0]["zone"]

        before_walk = player.snapshot()["character"]
        assert before_walk is not None and before_walk["alive"]
        assert distance(before_walk["position"], menethil_dock) > 250.0
        moved, walk_samples = await follow(
            player.move_to(
                menethil_dock["x"],
                menethil_dock["y"],
                menethil_dock["z"],
            ),
            expected_map=MENETHIL_MAP,
            label="walk from Menethil innkeeper to dock",
        )
        assert moved["result"] == "arrived", moved
        at_dock = player.snapshot()["character"]
        assert at_dock is not None and at_dock["alive"] and at_dock["health"] > 0
        assert at_dock["map_id"] == MENETHIL_MAP
        assert distance(at_dock["position"], menethil_dock) < 2.0
        assert (
            max(distance(sample["client"], before_walk["position"]) for sample in walk_samples)
            > 250.0
        )
        assert any("server" in sample for sample in walk_samples), walk_samples
        await wait_for_saved_position(MENETHIL_MAP, at_dock["position"], "Menethil dock")

        target = None
        deadline = time.monotonic() + 420.0
        polls = 0
        while time.monotonic() < deadline:
            snapshot = player.snapshot()
            character = snapshot["character"]
            assert character is not None and character["alive"]
            assert character["health"] > 0 and character["map_id"] == MENETHIL_MAP
            assert distance(character["position"], menethil_dock) < 2.0
            transports = await player.transports()
            row = next((item for item in transports if item["entry"] == TRANSPORT_ENTRY), None)
            if row is not None:
                assert row["period_ms"] == server_period
                assert row["name"] == TRANSPORT_NAME
                if row["map_id"] == MENETHIL_MAP and row["stopped"]:
                    stop = row["next_stop"]
                    remaining = (
                        stop["depart_ms"] - row["phase_ms"]
                        if stop is not None and stop["docked"]
                        else 0.0
                    )
                    if remaining > 8_000:
                        target = row
                        break
            if polls % 10 == 0:
                server = await saved_character()
                assert server["map"] == MENETHIL_MAP
                assert distance(server, at_dock["position"]) < 10.0
            polls += 1
            await asyncio.sleep(1.0)
        assert target is not None, "Serenity's Shore did not dock at Menethil within 420s"
        assert target["map_id"] == MENETHIL_MAP
        assert (
            distance(
                target["transport_position"],
                {
                    "x": menethil_stop.x,
                    "y": menethil_stop.y,
                    "z": menethil_stop.z,
                },
            )
            < 2.0
        )

        guid = int(target["transport"], 16)
        pre_board = player.snapshot()
        deck_point = await player.transport_point(guid, -5.0, -8.0, 6.1)
        assert deck_point is not None and deck_point["stopped"] is True
        deck_world = deck_point["position"]
        stepped_on_deck = await player.move_to(
            deck_world["x"],
            deck_world["y"],
            deck_world["z"],
            pathfind=False,
        )
        assert stepped_on_deck["result"] == "arrived", stepped_on_deck
        on_deck = player.snapshot()
        assert on_deck["character"]["alive"] is True
        assert on_deck["character"]["map_id"] == MENETHIL_MAP
        assert distance(on_deck["character"]["position"], deck_world) < 2.0
        await wait_for_saved_position(MENETHIL_MAP, deck_world, "ship deck", tolerance=3.0)
        pre_board = on_deck
        boarded = await player.board_transport(guid)
        assert boarded["result"] == "boarded", boarded
        assert boarded["transport"] == target["transport"]
        assert boarded["entry"] == TRANSPORT_ENTRY
        assert boarded["period_ms"] == server_period
        assert distance(boarded["position"], pre_board["character"]["position"]) < 2.0
        local = boarded["local_position"]
        assert math.hypot(local["x"], local["y"]) < 10.0
        assert abs(local["z"]) < 25.0
        await asyncio.sleep(0.5)
        after_board = player.snapshot()
        assert after_board["character"]["alive"] is True
        assert after_board["character"]["map_id"] == MENETHIL_MAP
        assert after_board["transport"] is not None
        assert after_board["transport"]["transport"] == target["transport"]
        assert after_board["transport"]["stopped"] is True
        assert (
            distance(after_board["character"]["position"], pre_board["character"]["position"]) < 2.0
        )
        await wait_for_saved_position(
            MENETHIL_MAP, after_board["character"]["position"], "boarding"
        )
        assert player.events(("transport_boarded",))[-1]["transport"] == target["transport"]

        ride_stop = asyncio.Event()
        ride_failure: BaseException | None = None
        ride_samples: list[dict] = []
        server_samples: list[dict] = []

        async def monitor_ride() -> None:
            nonlocal ride_failure
            while not ride_stop.is_set():
                try:
                    me = client.me
                    if me is None or F.UNIT_HEALTH not in me.fields:
                        await asyncio.sleep(0.05)
                        continue
                    snapshot = player.snapshot()
                    character = snapshot["character"]
                    ride = snapshot["transport"]
                    assert character is not None and character["alive"]
                    assert character["health"] > 0
                    assert ride is not None and ride["transport"] == target["transport"]
                    assert ride["entry"] == TRANSPORT_ENTRY
                    assert ride["period_ms"] == server_period
                    row = {
                        "at": time.monotonic(),
                        "map": character["map_id"],
                        "stopped": ride["stopped"],
                        "client": character["position"],
                        "transport": ride["transport_position"],
                    }
                    ride_samples.append(row)
                    if ride["map_id"] == character["map_id"]:
                        gap = distance(character["position"], ride["position"])
                        assert gap < 2.0, (gap, character["position"], ride["position"])
                    else:
                        assert {ride["map_id"], character["map_id"]} == {
                            MENETHIL_MAP,
                            AUBERDINE_MAP,
                        }
                except BaseException as exc:
                    ride_failure = exc
                    ride_stop.set()
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ride_stop.wait(), timeout=0.25)

        async def monitor_database() -> None:
            nonlocal ride_failure
            last_database = 0.0
            while not ride_stop.is_set():
                try:
                    now = time.monotonic()
                    if now - last_database < 2.0:
                        await asyncio.sleep(0.1)
                        continue
                    expected_map = client.map_id
                    if expected_map is None or not ride_samples:
                        await asyncio.sleep(0.1)
                        continue
                    started = time.monotonic()
                    server = await saved_character(expected_map=expected_map)
                    route = [
                        sample
                        for sample in ride_samples
                        if sample["map"] == server["map"] and sample["at"] >= started - 10.0
                    ]
                    if not route:
                        last_database = time.monotonic()
                        continue
                    gap = min(distance(server, sample["client"]) for sample in route)
                    assert gap < 35.0, (gap, server, route[-3:])
                    server_samples.append(server)
                    last_database = time.monotonic()
                except BaseException as exc:
                    ride_failure = exc
                    ride_stop.set()
                    return
                await asyncio.sleep(0.1)

        trajectory_task = asyncio.create_task(monitor_ride())
        database_task = asyncio.create_task(monitor_database())
        try:
            ride, _snapshot = await wait_for_ride(
                lambda ride, _snapshot: ride["map_id"] == MENETHIL_MAP and not ride["stopped"],
                "Menethil departure",
                120.0,
                target["transport"],
            )
            departed = await wait_for_event(
                "transport_departed",
                "Menethil departure event",
                predicate=lambda event: event["map_id"] == MENETHIL_MAP,
            )
            assert departed["node_index"] == menethil_stop.node_index

            ride, snapshot = await wait_for_ride(
                lambda ride, snap: (
                    ride["map_id"] == AUBERDINE_MAP and snap["character"]["map_id"] == AUBERDINE_MAP
                ),
                "map transition to Auberdine map",
                150.0,
                target["transport"],
            )
            map_changes = player.events(("transport_map_changed",))
            assert [(event["from_map"], event["to_map"]) for event in map_changes] == [
                (MENETHIL_MAP, AUBERDINE_MAP)
            ]
            assert map_changes[-1]["transport"] == target["transport"]
            teleport_events = player.events(("teleported",))
            assert teleport_events[-1]["map"] == AUBERDINE_MAP
            assert teleport_events[-1]["transport"] == target["transport"]
            local_at_teleport = teleport_events[-1]["transport_local_position"]
            assert math.hypot(local_at_teleport["x"], local_at_teleport["y"]) < 100.0
            world_at_teleport = teleport_events[-1]["position"]
            assert distance(world_at_teleport, local_at_teleport) > 1000.0

            ride, snapshot = await wait_for_ride(
                lambda ride, snap: (
                    ride["map_id"] == AUBERDINE_MAP
                    and snap["character"]["map_id"] == AUBERDINE_MAP
                    and ride["stopped"]
                ),
                "Auberdine stop",
                180.0,
                target["transport"],
            )
            assert (
                distance(
                    ride["transport_position"],
                    {
                        "x": auberdine_stop.x,
                        "y": auberdine_stop.y,
                        "z": auberdine_stop.z,
                    },
                )
                < 2.0
            )
            assert distance(snapshot["character"]["position"], ride["position"]) < 2.0
            stopped = await wait_for_event(
                "transport_stopped",
                "Auberdine stop event",
                predicate=lambda event: event["map_id"] == AUBERDINE_MAP,
            )
            assert stopped["node_index"] == auberdine_stop.node_index
        finally:
            ride_stop.set()
            await asyncio.gather(trajectory_task, database_task, return_exceptions=True)
        if ride_failure is not None:
            raise ride_failure

        server_motion = {
            map_id: [sample for sample in server_samples if sample["map"] == map_id]
            for map_id in (MENETHIL_MAP, AUBERDINE_MAP)
        }
        assert any(not sample["stopped"] for sample in ride_samples)
        assert server_motion[MENETHIL_MAP], server_samples
        assert server_motion[AUBERDINE_MAP], server_samples
        assert max(distance(row, menethil_dock) for row in server_motion[MENETHIL_MAP]) > 300.0
        assert max(distance(row, auberdine_dock) for row in server_motion[AUBERDINE_MAP]) > 300.0

        arrival = player.snapshot()
        assert arrival["character"]["alive"] is True
        assert arrival["character"]["map_id"] == AUBERDINE_MAP
        assert arrival["transport"] is not None
        assert arrival["transport"]["stopped"] is True
        arrival_server = await wait_for_saved_position(
            AUBERDINE_MAP,
            arrival["character"]["position"],
            "Auberdine arrival",
            tolerance=5.0,
        )
        assert distance(arrival_server, auberdine_dock) < 80.0

        deck_exit_point = await player.transport_point(guid, -6.0, 8.0, 6.05)
        assert deck_exit_point is not None and deck_exit_point["stopped"] is True
        deck_exit = deck_exit_point["position"]
        before_leave = player.snapshot()
        left = await player.leave_transport()
        assert left["result"] == "left", left
        assert left["transport"] == target["transport"]
        assert left["entry"] == TRANSPORT_ENTRY
        assert left["map_id"] == AUBERDINE_MAP
        assert distance(left["position"], before_leave["character"]["position"]) < 2.0
        await asyncio.sleep(0.5)
        on_dock = player.snapshot()
        assert on_dock["transport"] is None
        assert on_dock["character"]["alive"] is True
        assert on_dock["character"]["map_id"] == AUBERDINE_MAP
        assert distance(on_dock["character"]["position"], left["position"]) < 2.0
        await wait_for_saved_position(AUBERDINE_MAP, left["position"], "leaving the ship")

        walked_to_side = await player.move_to(
            deck_exit["x"],
            deck_exit["y"],
            deck_exit["z"],
            pathfind=False,
        )
        assert walked_to_side["result"] == "arrived", walked_to_side
        await wait_for_saved_position(AUBERDINE_MAP, deck_exit, "walking across the deck")

        off_ship = await player.move_to(
            auberdine_dock["x"],
            auberdine_dock["y"],
            auberdine_dock["z"],
            pathfind=False,
        )
        assert off_ship["result"] == "arrived", off_ship
        await wait_for_saved_position(AUBERDINE_MAP, auberdine_dock, "Auberdine dock")

        before_destination_walk = player.snapshot()["character"]
        assert before_destination_walk is not None and before_destination_walk["alive"]
        assert (
            distance(
                before_destination_walk["position"],
                {"x": destination_spot[0], "y": destination_spot[1], "z": destination_spot[2]},
            )
            > 250.0
        )
        moved, walk_samples = await follow(
            player.move_to(*destination_spot),
            expected_map=AUBERDINE_MAP,
            label="walk from Auberdine dock to innkeeper",
        )
        assert moved["result"] == "arrived", moved
        at_destination = player.snapshot()["character"]
        assert at_destination is not None and at_destination["alive"]
        assert at_destination["health"] > 0 and at_destination["map_id"] == AUBERDINE_MAP
        assert distance(at_destination["position"], destination_innkeeper) < 5.0
        assert (
            max(
                distance(sample["client"], before_destination_walk["position"])
                for sample in walk_samples
            )
            > 250.0
        )
        await wait_for_saved_position(
            AUBERDINE_MAP, at_destination["position"], "Auberdine innkeeper"
        )

        destination_npc = await wait_for_object(DESTINATION_INNKEEPER, innkeeper=True)
        destination_guid = int(destination_npc["guid"], 16)
        destination_bound = await player.bind_home(destination_guid)
        assert destination_bound["result"] == "bound", destination_bound
        assert destination_bound["binder"] == destination_npc["guid"]
        assert destination_bound["map_id"] == AUBERDINE_MAP
        assert destination_bound["area_id"] != start_area_id
        home_rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, zone, position_x AS x, position_y AS y, position_z AS z "
            "FROM character_homebind WHERE guid = %s",
            client.guid,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["map"] == AUBERDINE_MAP
                and rows[0]["zone"] != start_zone
                and distance(rows[0], destination_innkeeper) < 15.0
            ),
            before=saveall,
        )
        assert len(home_rows) == 1 and home_rows[0]["map"] == AUBERDINE_MAP
        assert home_rows[0]["zone"] != start_zone
        assert distance(home_rows[0], destination_innkeeper) < 15.0

        final = player.snapshot()
        assert final["character"]["alive"] is True
        assert final["character"]["map_id"] == AUBERDINE_MAP
        assert final["transport"] is None
        assert final["home"]["binder"] == destination_npc["guid"]
        assert distance(final["character"]["position"], destination_innkeeper) < 5.0
        await wait_for_saved_position(
            AUBERDINE_MAP, final["character"]["position"], "final innkeeper position"
        )

        observed = player.events(("transport_observed",))
        assert any(event["entry"] == TRANSPORT_ENTRY for event in observed)
        assert all(event["source"] == "gameobject_update" for event in observed)
        assert len(player.events(("transport_boarded",))) == 1
        departures = player.events(("transport_departed",))
        assert len(departures) >= 1 and departures[0]["map_id"] == MENETHIL_MAP
        assert [(event["from_map"], event["to_map"]) for event in map_changes] == [
            (MENETHIL_MAP, AUBERDINE_MAP)
        ]
        assert len(player.events(("transport_left",))) == 1
        bound_events = player.events(("player_bound",))
        assert [event["binder"] for event in bound_events] == [
            start_npc["guid"],
            destination_npc["guid"],
        ]
        boat_connections = [
            connection
            for connection in player.travel_graph(mode="boat")["connections"]
            if connection["source"].get("transport_entry") == TRANSPORT_ENTRY
            and connection["status"] == "verified"
        ]
        assert len(boat_connections) == 1, boat_connections
        boat = boat_connections[0]
        assert boat["destination"]["map_id"] == AUBERDINE_MAP
        assert boat["schedules"]["period_ms"] == server_period
        assert boat["schedules"]["observed_seconds"] > 40.0
        assert {"transport_observed", "transport_departed", "transport_stopped"} <= {
            evidence["event"] for evidence in boat["evidence"]
        }
        assert boat["confidence"] == 1.0 and boat["directionality"] == "directed"

        destination_name = str(destination_bound["area"]).replace("_", " ").title()
        saved_map, saved_position = client.map_id, client.position
        client.map_id = MENETHIL_MAP
        client.position = Position(*start_spot)
        try:
            planned = player.plan_travel(destination_name, policy="fastest")
        finally:
            client.map_id = saved_map
            client.position = saved_position
        assert planned["result"] == "routes", planned
        assert planned["routes"][0]["mode"] == "boat", planned
        assert any(step["mode"] == "boat" for step in planned["routes"][0]["steps"])
        assert not player.events(("unparsed", "client_error"))

        return {
            "target": target,
            "boarded": boarded,
            "left": left,
            "map_changes": map_changes,
            "period_ms": server_period,
            "ride_samples": ride_samples,
        }

    summary = world(scenario, timeout=1200.0)
    assert summary["period_ms"] == schedule.period_ms
    assert summary["boarded"]["result"] == "boarded"
    assert summary["left"]["result"] == "left"
    assert len(summary["ride_samples"]) >= 5

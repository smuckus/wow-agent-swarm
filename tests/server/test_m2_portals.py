"""Discover and traverse the Stockades portal with server-verified state."""

import asyncio
import contextlib
import math
import os
import time

import pytest

from wowswarm.client.portals import load_area_trigger_catalog
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

ENTRANCE_TRIGGER = 101
EXIT_TRIGGER = 503
INSTANCE_MAP = 34
REQUIRED_LEVEL = 15
START_POINT = (-8860.0, 820.0, 95.0)


def distance(a: dict, b: dict) -> float:
    return math.dist(
        (a["x"], a["y"], a.get("z", 0.0)),
        (b["x"], b["y"], b.get("z", 0.0)),
    )


@pytest.fixture
def portal_setup(query, settings, eventually):
    templates = {}
    for trigger_id in (ENTRANCE_TRIGGER, EXIT_TRIGGER):
        rows = query(
            "mangos",
            "SELECT id, build, map_id, x, y, z, radius, box_x, box_y, box_z, box_orientation "
            "FROM areatrigger_template WHERE id = %s AND build <= 5875 "
            "ORDER BY build DESC LIMIT 1",
            trigger_id,
        )
        if not rows:
            pytest.skip(f"missing server area trigger {trigger_id}")
        templates[trigger_id] = rows[0]

    teleports = {
        row["id"]: row
        for row in query(
            "mangos",
            "SELECT id, required_level, target_map, target_position_x AS x, "
            "target_position_y AS y, target_position_z AS z, target_orientation AS o "
            "FROM areatrigger_teleport WHERE id IN (%s, %s)",
            ENTRANCE_TRIGGER,
            EXIT_TRIGGER,
        )
    }
    if set(teleports) != {ENTRANCE_TRIGGER, EXIT_TRIGGER}:
        pytest.skip("missing Stockades area-trigger teleports")
    entrance = templates[ENTRANCE_TRIGGER]
    exit_trigger = templates[EXIT_TRIGGER]
    assert entrance["map_id"] == 0
    assert exit_trigger["map_id"] == INSTANCE_MAP
    assert teleports[ENTRANCE_TRIGGER]["target_map"] == INSTANCE_MAP
    assert teleports[ENTRANCE_TRIGGER]["required_level"] == REQUIRED_LEVEL
    assert teleports[EXIT_TRIGGER]["target_map"] == 0

    client_triggers = load_area_trigger_catalog(settings.data_dir)
    if ENTRANCE_TRIGGER not in client_triggers or EXIT_TRIGGER not in client_triggers:
        pytest.skip("AreaTrigger.dbc is unavailable")
    for server_row, client_trigger in (
        (entrance, client_triggers[ENTRANCE_TRIGGER]),
        (exit_trigger, client_triggers[EXIT_TRIGGER]),
    ):
        assert client_trigger.map_id == server_row["map_id"]
        assert client_trigger.x == pytest.approx(server_row["x"], abs=0.05)
        assert client_trigger.y == pytest.approx(server_row["y"], abs=0.05)
        assert client_trigger.z == pytest.approx(server_row["z"], abs=0.05)
        if server_row["radius"] > 0:
            assert client_trigger.radius == pytest.approx(server_row["radius"], abs=0.05)
        else:
            assert client_trigger.box_x == pytest.approx(server_row["box_x"], abs=0.05)
            assert client_trigger.box_y == pytest.approx(server_row["box_y"], abs=0.05)
            assert client_trigger.box_z == pytest.approx(server_row["box_z"], abs=0.05)
            assert client_trigger.box_orientation == pytest.approx(
                server_row["box_orientation"], abs=0.05
            )

    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    try:
        route = nav.path(
            0,
            START_POINT,
            (entrance["x"], entrance["y"], entrance["z"]),
        )
    except NavigationError as exc:
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(f"navigation service required: {exc}")
        pytest.skip(f"no navigation service: {exc}")
    if not route.found:
        reason = f"navigation cannot reach the Stockades entrance: {route.reason}"
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(reason)
        pytest.skip(reason)

    # Start the qualified character on a Stormwind street far enough away to
    # exercise movement and local discovery before the portal is in range.
    if route.length < 80.0:
        pytest.skip(f"Stockades street route is unexpectedly short: {route.length}")
    start = {"x": route.points[0][0], "y": route.points[0][1], "z": route.points[0][2]}
    assert distance(start, entrance) > 80.0

    instance_start = teleports[ENTRANCE_TRIGGER]
    try:
        inside_route = nav.path(
            INSTANCE_MAP,
            (instance_start["x"], instance_start["y"], instance_start["z"]),
            (exit_trigger["x"], exit_trigger["y"], exit_trigger["z"]),
        )
    except NavigationError as exc:
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(f"navigation service required inside Stockades: {exc}")
        pytest.skip(f"no navigation service: {exc}")
    if not inside_route.found:
        reason = f"navigation cannot reach the Stockades exit: {inside_route.reason}"
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(reason)
        pytest.skip(reason)

    def prepare(name: str, level: int, position: dict) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET level = %s, map = 0, position_x = %s, position_y = %s, "
            "position_z = %s WHERE name = %s",
            level,
            position["x"],
            position["y"],
            position["z"],
            name,
        )

    return {
        "entrance": entrance,
        "exit": exit_trigger,
        "entrance_destination": teleports[ENTRANCE_TRIGGER],
        "exit_destination": teleports[EXIT_TRIGGER],
        "start": start,
        "prepare": prepare,
    }


async def walk_into_trigger(
    player: PlayerAPI, point: dict, *, destination_map: int, attempts: int = 8
) -> dict:
    """Walk into an area trigger and wait for the server's map transition."""
    last = None
    for _ in range(attempts):
        last = await player.move_to(point["x"], point["y"], point["z"])

        def reached_destination_map() -> bool:
            character = player.snapshot()["character"]
            return character is not None and character["map_id"] == destination_map

        if await player._client.wait_until(reached_destination_map, timeout=2.0):
            return {"result": "traversed", "position": last.get("position")}
        if last["result"] in {"arrived", "partial"}:
            return last
        if last["result"] == "interrupted" or last.get("reason") == "rooted":
            await asyncio.sleep(0.5)
            continue
        break
    return last


def test_stockades_portal_requirement_and_round_trip(
    world, query, eventually, saveall, portal_setup, *, scored=False
):
    entrance = portal_setup["entrance"]
    exit_trigger = portal_setup["exit"]
    entrance_destination = portal_setup["entrance_destination"]
    exit_destination = portal_setup["exit_destination"]
    start = portal_setup["start"]
    prepare = portal_setup["prepare"]

    async def scenario(new_client):
        # Qualified character walks the Stormwind street to the Stockades,
        # discovers the entrance locally, enters, walks to the exit and returns.
        # This character is created first so --watch-scenario follows the
        # meaningful traversal rather than the stationary denial check.
        high = await new_client(
            class_="warrior",
            before_login=lambda name: prepare(name, REQUIRED_LEVEL if scored else 20, start),
        )
        high_player = PlayerAPI(high)
        assert high_player.snapshot()["character"]["map_id"] == 0
        assert not any(
            row["trigger"] == ENTRANCE_TRIGGER for row in high.nearby_area_triggers(radius=5)
        )

        samples: list[dict] = []
        database_samples: list[dict] = []

        async def monitored(awaitable):
            stop = asyncio.Event()
            failure: BaseException | None = None
            local_samples: list[dict] = []

            async def monitor() -> None:
                nonlocal failure
                last_database = 0.0
                while not stop.is_set():
                    try:
                        now = time.monotonic()
                        character = high_player.snapshot()["character"]
                        if character is None:
                            await asyncio.sleep(0.1)
                            continue
                        assert character["alive"] and character["health"] > 0, character
                        assert character["map_id"] in {0, INSTANCE_MAP}, character
                        local_samples.append(
                            {
                                "map": character["map_id"],
                                "health": character["health"],
                                "position": character["position"],
                            }
                        )
                        if now - last_database >= 2.0:
                            await asyncio.to_thread(saveall)
                            rows = await asyncio.to_thread(
                                query,
                                "characters",
                                "SELECT map, health FROM characters WHERE guid = %s",
                                high.guid,
                            )
                            assert len(rows) == 1, rows
                            row = rows[0]
                            assert row["map"] in {0, INSTANCE_MAP} and row["health"] > 0, row
                            database_samples.append(row)
                            last_database = time.monotonic()
                    except BaseException as exc:
                        failure = exc
                        stop.set()
                        return
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), timeout=0.25)

            task = asyncio.create_task(monitor())
            try:
                result = await awaitable
            finally:
                stop.set()
                await task
            samples.extend(local_samples)
            if failure is not None:
                raise failure
            return result

        moved = await monitored(
            walk_into_trigger(high_player, entrance, destination_map=INSTANCE_MAP)
        )
        assert moved["result"] == "traversed", moved
        entered_event = high_player.events(("portal_traversed",))[-1]
        assert entered_event["to_map"] == INSTANCE_MAP
        assert entered_event["trigger"] == ENTRANCE_TRIGGER
        entered = {
            "result": "traversed",
            "trigger": entered_event["trigger"],
            "from_map": entered_event["from_map"],
            "to_map": entered_event["to_map"],
            "position": entered_event["position"],
        }
        assert entered["result"] == "traversed", entered
        assert entered["trigger"] == ENTRANCE_TRIGGER
        assert entered["from_map"] == 0 and entered["to_map"] == INSTANCE_MAP
        assert entered["position"] is not None
        assert distance(entered["position"], entrance_destination) < 5.0, entered
        assert high_player.snapshot()["character"]["map_id"] == INSTANCE_MAP
        await asyncio.sleep(0.5)

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, position_x AS x, position_y AS y, position_z AS z "
            "FROM characters WHERE guid = %s",
            high.guid,
            check=lambda rows: (
                len(rows) == 1
                and rows[0]["map"] == INSTANCE_MAP
                and distance(rows[0], entrance_destination) < 5.0
            ),
            before=saveall,
        )

        inside_triggers = high.nearby_area_triggers(radius=10)
        assert any(row["trigger"] == EXIT_TRIGGER for row in inside_triggers), inside_triggers
        moved = await monitored(walk_into_trigger(high_player, exit_trigger, destination_map=0))
        assert moved["result"] == "traversed", moved
        left_event = high_player.events(("portal_traversed",))[-1]
        assert left_event["from_map"] == INSTANCE_MAP and left_event["to_map"] == 0
        assert left_event["trigger"] == EXIT_TRIGGER
        left = {
            "result": "traversed",
            "trigger": left_event["trigger"],
            "from_map": left_event["from_map"],
            "to_map": left_event["to_map"],
            "position": left_event["position"],
        }
        assert left["result"] == "traversed", left
        assert left["trigger"] == EXIT_TRIGGER
        assert left["from_map"] == INSTANCE_MAP and left["to_map"] == 0
        assert left["position"] is not None
        assert distance(left["position"], exit_destination) < 5.0, left
        assert high_player.snapshot()["character"]["map_id"] == 0

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT map, position_x AS x, position_y AS y, position_z AS z "
            "FROM characters WHERE guid = %s",
            high.guid,
            check=lambda rows: (
                len(rows) == 1 and rows[0]["map"] == 0 and distance(rows[0], exit_destination) < 5.0
            ),
            before=saveall,
        )

        events = high_player.events(("area_trigger_used", "portal_traversed", "teleported"))
        assert [event["kind"] for event in events].count("portal_traversed") == 2
        traversed = high_player.events(("portal_traversed",))
        assert [(row["from_map"], row["to_map"]) for row in traversed] == [
            (0, INSTANCE_MAP),
            (INSTANCE_MAP, 0),
        ]
        high_entrance = high_player.travel_connection(f"portal:{ENTRANCE_TRIGGER}")
        high_exit = high_player.travel_connection(f"portal:{EXIT_TRIGGER}")
        assert high_entrance is not None and high_entrance["status"] == "verified"
        assert high_entrance["destination"]["map_id"] == INSTANCE_MAP
        assert high_entrance["destination"]["known"] == "position"
        assert high_exit is not None and high_exit["status"] == "verified"
        assert high_exit["destination"]["map_id"] == 0
        assert high_entrance["outcomes"][-1]["result"] == "traversed"
        assert high_exit["outcomes"][-1]["result"] == "traversed"
        assert not high_player.events(("unparsed", "client_error"))

        if scored:
            return {"entered": entered, "left": left, "portal_events": traversed}

        # Under-level character inside the entrance volume: the server must refuse
        # entry with its requirement message and leave the character on map 0.
        low = await new_client(
            class_="warrior",
            before_login=lambda name: prepare(name, 10, entrance),
        )
        low_player = PlayerAPI(low)
        low_near = low.nearby_area_triggers(radius=5)
        assert any(row["trigger"] == ENTRANCE_TRIGGER and row["inside"] for row in low_near)
        denied = await low.enter_area_trigger(ENTRANCE_TRIGGER)
        assert denied["result"] == "denied", denied
        assert denied["reason"] == "requirement_not_met"
        assert denied["from_map"] == 0
        assert "level 15" in denied["message"].lower()
        assert low_player.snapshot()["character"]["map_id"] == 0
        assert low_player.snapshot()["last_area_trigger_message"]["message"] == denied["message"]
        low_events = low_player.events(("area_trigger_used", "area_trigger_denied"))
        assert [event["kind"] for event in low_events] == [
            "area_trigger_used",
            "area_trigger_denied",
        ]
        assert not low_player.events(("portal_traversed",))
        low_portal = low_player.travel_connection(f"portal:{ENTRANCE_TRIGGER}")
        assert low_portal is not None
        assert low_portal["status"] == "blocked"
        assert low_portal["requirements"]["level"] == REQUIRED_LEVEL
        assert low_portal["known_endpoints"]["destination"] == "missing"
        assert low_portal["outcomes"][-1]["result"] == "denied"
        assert not low_player.events(("unparsed", "client_error"))
        assert len(samples) >= 10, samples
        assert {sample["map"] for sample in samples} == {0, INSTANCE_MAP}
        assert all(sample["health"] > 0 for sample in samples)
        assert all(
            row["map"] in {0, INSTANCE_MAP} and row["health"] > 0 for row in database_samples
        )

        return {
            "denied": denied,
            "entered": entered,
            "left": left,
            "portal_events": traversed,
        }

    summary = world(scenario, timeout=900.0)
    if not scored:
        assert summary["denied"]["from_map"] == 0
    assert summary["entered"]["to_map"] == INSTANCE_MAP
    assert summary["left"]["to_map"] == 0
    assert len(summary["portal_events"]) == 2

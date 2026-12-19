"""Discover and verify travel knowledge from several live in-world sources."""

import asyncio
import contextlib
import math
import os
import time
from pathlib import Path

import pytest

from wowswarm.client.travel_graph import TRAVEL_MODES
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

START_INNKEEPER = "Innkeeper Allison"
GUARD_NAME = "Stormwind City Guard"
FLIGHTMASTER = "Dungar Longdrink"
SIGN_NAME = "Goldshire"
STORMWIND_NODE = 2
SENTINEL_HILL_NODE = 4
FLIGHT_COST = 110
SENTINEL_HILL = {"x": -10628.9, "y": 1036.7, "z": 34.1}
HEARTHSTONE_ENTRY = 6948
HEARTHSTONE_SPELL = 8690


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
        "g.position_z AS z FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE g.map = 0 AND t.type = 5 AND t.name = %s "
        "AND POW(g.position_x + 8880, 2) + POW(g.position_y - 565, 2) < 40000 "
        "ORDER BY POW(g.position_x + 8880, 2) + POW(g.position_y - 565, 2) LIMIT 1",
        SIGN_NAME,
    )
    if not signs:
        pytest.skip(f"missing road sign for {SIGN_NAME}")
    sign = signs[0]

    guards = query(
        "mangos",
        "SELECT c.guid, c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = 0 AND t.name = %s AND t.gossip_menu_id = 435 "
        "AND c.position_z BETWEEN 85 AND 105 "
        "ORDER BY POW(c.position_x - %s, 2) + POW(c.position_y - %s, 2) LIMIT 1",
        GUARD_NAME,
        sign["x"],
        sign["y"],
    )
    if not guards:
        pytest.skip(f"missing {GUARD_NAME} near the {SIGN_NAME} sign")
    guard = guards[0]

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

    to_guard = path(start_spot, guard_floor, "Innkeeper Allison to Stormwind guard")
    to_flightmaster = path(guard_floor, flightmaster_floor, "Stormwind guard to Dungar")
    assert to_guard.length > 100.0
    assert to_flightmaster.length > 200.0

    def prepare(name: str) -> None:
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        # R28: fund only the exact 110-copper fare, consumed by the normal flight sink.
        query(
            "characters",
            "UPDATE characters SET level = 60, money = %s, map = 0, position_x = %s, "
            "position_y = %s, position_z = %s, orientation = 0, known_taxi_mask = %s "
            "WHERE name = %s",
            FLIGHT_COST,
            start_spot["x"],
            start_spot["y"],
            start_spot["z"],
            f"{1 << (STORMWIND_NODE - 1) | 1 << (SENTINEL_HILL_NODE - 1)} 0 0 0 0 0 0 0 ",
            name,
        )

    return {
        "start_innkeeper": start_innkeeper,
        "guard": guard,
        "sign": sign,
        "guard_floor": guard_floor,
        "flightmaster_floor": flightmaster_floor,
        "prepare": prepare,
    }


def test_discovered_travel_graph_from_sign_npc_flight_and_hearthstone(
    world, query, saveall, tmp_path, travel_graph_setup
):
    start_innkeeper = travel_graph_setup["start_innkeeper"]
    guard = travel_graph_setup["guard"]
    sign = travel_graph_setup["sign"]
    guard_floor = travel_graph_setup["guard_floor"]
    flightmaster_floor = travel_graph_setup["flightmaster_floor"]
    prepare = travel_graph_setup["prepare"]
    travel_path = tmp_path / "character-travel.json"

    async def scenario(new_client):
        client = await new_client(
            class_="warrior",
            before_login=prepare,
            travel_knowledge_path=travel_path,
        )
        player = PlayerAPI(client)

        async def wait_for_object(
            name: str | None = None,
            *,
            guid: int | None = None,
            flightmaster: bool = False,
            timeout: float = 15.0,
        ) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                snapshot = player.snapshot()
                character = snapshot["character"]
                assert character is not None and character["alive"] and character["health"] > 0
                for row in snapshot["nearby"]:
                    if guid is not None and (
                        not row.get("guid") or int(row["guid"], 16) & 0xFFFFFF != guid
                    ):
                        continue
                    if name is not None and row.get("name") != name:
                        continue
                    if flightmaster and not row.get("is_flightmaster"):
                        continue
                    return row
                await asyncio.sleep(0.1)
            pytest.fail(f"object {name or guid} was not visible within {timeout}s")

        async def wait_for_saved(expected_map: int, position: dict, label: str, tolerance=3.0):
            deadline = time.monotonic() + 10.0
            server = None
            while time.monotonic() < deadline:
                await asyncio.to_thread(saveall)
                rows = await asyncio.to_thread(
                    query,
                    "characters",
                    "SELECT map, health, money, position_x AS x, position_y AS y, "
                    "position_z AS z FROM characters WHERE guid = %s",
                    client.guid,
                )
                assert len(rows) == 1
                server = rows[0]
                if (
                    server["map"] == expected_map
                    and server["health"] > 0
                    and distance(server, position) <= tolerance
                ):
                    return server
                await asyncio.sleep(0.2)
            pytest.fail(f"server never matched {label}: {server!r} vs {position!r}")

        start_snapshot = player.snapshot()
        character = start_snapshot["character"]
        assert character is not None and character["alive"] is True
        assert character["health"] > 0 and character["map_id"] == 0
        assert character["money"] == FLIGHT_COST
        assert distance(character["position"], start_innkeeper) < 5.0
        initial_graph = start_snapshot["travel"]
        assert all(connection["evidence"] for connection in initial_graph["connections"])
        for mode in ("flight", "boat", "zeppelin", "tram", "portal", "personal_teleport"):
            assert not player.travel_graph(mode=mode)["connections"], mode

        start_npc = await wait_for_object(START_INNKEEPER)
        start_npc_guid = int(start_npc["guid"], 16)
        bound = await player.bind_home(start_npc_guid)
        assert bound["result"] == "bound", bound
        assert bound["binder"] == start_npc["guid"] and bound["map_id"] == 0
        await asyncio.to_thread(saveall)
        home_rows = await asyncio.to_thread(
            query,
            "characters",
            "SELECT map, zone, position_x AS x, position_y AS y, position_z AS z "
            "FROM character_homebind WHERE guid = %s",
            client.guid,
        )
        assert len(home_rows) == 1 and home_rows[0]["map"] == 0
        assert distance(home_rows[0], start_innkeeper) < 15.0
        home_position = bound["position"]

        shared = {"phase": "ground"}
        monitor_stop = asyncio.Event()
        monitor_failure: BaseException | None = None
        client_samples: list[dict] = []
        server_samples: list[dict] = []

        async def monitor() -> None:
            nonlocal monitor_failure
            last_database = 0.0
            while not monitor_stop.is_set():
                try:
                    snapshot = player.snapshot()
                    current = snapshot["character"]
                    assert current is not None and current["alive"]
                    assert current["health"] > 0 and current["map_id"] == 0
                    now = time.monotonic()
                    client_samples.append(
                        {
                            "at": now,
                            "position": current["position"],
                            "health": current["health"],
                            "money": current["money"],
                        }
                    )
                    if now - last_database >= 2.0:
                        started = time.monotonic()
                        await asyncio.to_thread(saveall)
                        rows = await asyncio.to_thread(
                            query,
                            "characters",
                            "SELECT map, health, money, position_x AS x, position_y AS y, "
                            "position_z AS z FROM characters WHERE guid = %s",
                            client.guid,
                        )
                        assert len(rows) == 1
                        server = rows[0]
                        assert server["map"] == 0 and server["health"] > 0
                        if shared["phase"] != "flying":
                            route = [
                                item for item in client_samples if item["at"] >= started - 10.0
                            ]
                            assert route
                            gap = min(distance(server, item["position"]) for item in route)
                            assert gap < 35.0, (gap, server, route[-3:])
                        server_samples.append({"at": time.monotonic(), **server})
                        last_database = time.monotonic()
                except BaseException as exc:
                    monitor_failure = exc
                    monitor_stop.set()
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(monitor_stop.wait(), timeout=0.25)

        monitor_task = asyncio.create_task(monitor())
        try:
            moved = await player.move_to(guard_floor["x"], guard_floor["y"], guard_floor["z"])
            assert moved["result"] == "arrived", moved
            at_guard = player.snapshot()["character"]
            assert at_guard is not None and at_guard["alive"] and at_guard["health"] > 0
            guard_object = await wait_for_object(guid=int(guard["guid"]))
            assert guard_object["name"] == GUARD_NAME

            deadline = time.monotonic() + 10.0
            signed_connection = None
            while time.monotonic() < deadline:
                for connection in player.travel_graph(mode="road")["connections"]:
                    if any(
                        evidence.get("source") == "world_sign"
                        and int(evidence.get("details", {}).get("guid") or "0x0", 16) & 0xFFFFFF
                        == int(sign["guid"])
                        for evidence in connection["evidence"]
                    ):
                        signed_connection = connection
                        break
                if signed_connection is not None:
                    break
                await asyncio.sleep(0.1)
            assert signed_connection is not None, "Goldshire signpost was not journaled"
            assert signed_connection["destination"]["name"] == SIGN_NAME
            assert signed_connection["destination"]["known"] == "name"
            assert signed_connection["confidence"] == 0.6
            assert signed_connection["sources"] == ["world_sign"]
            assert signed_connection["recency"]["observation_count"] == 1

            guard_guid = int(guard_object["guid"], 16)
            opened = await player.talk_to(guard_guid)
            assert opened["result"] == "opened", opened
            tram_option = next(
                option
                for option in opened.get("options", [])
                if "tram" in str(option.get("message") or "").casefold()
            )
            assert tram_option["message"] == "Deeprun Tram"
            selected = await player.select_gossip(guard_guid, int(tram_option["id"]))
            assert selected["result"] == "opened", selected
            tram_id = f"tram:npc:{guard_guid}:service"
            tram_clue = player.travel_connection(tram_id)
            assert tram_clue is not None, "guard dialogue did not produce a tram clue"
            assert tram_clue["destination"]["name"] == "Deeprun Tram"
            assert tram_clue["destination"]["kind"] == "service"
            assert tram_clue["directionality"] == "directed"
            assert tram_clue["confidence"] == 0.7 and tram_clue["status"] == "clue"
            assert tram_clue["sources"] == ["npc_gossip_option", "npc_dialogue"]
            assert "Dwarven District" in tram_clue["direction_hints"]
            assert any(
                evidence["event"] == "dialog"
                and "Dwarven District" in str(evidence["details"].get("text"))
                for evidence in tram_clue["evidence"]
            )
            assert tram_clue["recency"]["observation_count"] == len(tram_clue["evidence"])

            moved = await player.move_to(
                flightmaster_floor["x"],
                flightmaster_floor["y"],
                flightmaster_floor["z"],
            )
            assert moved["result"] == "arrived", moved
            flightmaster_object = await wait_for_object(FLIGHTMASTER, flightmaster=True)
            flightmaster_guid = int(flightmaster_object["guid"], 16)
            screen = await player.flight_map(flightmaster_guid)
            assert screen["result"] == "opened", screen
            destination = next(
                row for row in screen["destinations"] if row["node"] == SENTINEL_HILL_NODE
            )
            assert destination["cost"] == FLIGHT_COST
            flight_id = f"flight:{STORMWIND_NODE}->{SENTINEL_HILL_NODE}"
            flight_observed = player.travel_connection(flight_id)
            assert flight_observed is not None
            assert flight_observed["status"] == "observed"
            assert flight_observed["known_endpoints"] == {
                "source": "full",
                "destination": "full",
            }
            assert flight_observed["directionality"] == "directed"
            assert flight_observed["costs"]["money"] == FLIGHT_COST
            assert (
                flight_observed["schedules"]["estimated_seconds"]
                == destination["estimated_seconds"]
            )
            assert flight_observed["sources"] == ["flight_map"]

            shared["phase"] = "flying"
            try:
                flight = await player.fly_to(flightmaster_guid, SENTINEL_HILL_NODE)
            finally:
                shared["phase"] = "ground"
            assert flight["result"] == "arrived", flight
            assert flight["cost"] == FLIGHT_COST and flight["money_spent"] == FLIGHT_COST
            arrived = player.snapshot()["character"]
            assert arrived is not None and arrived["alive"] and arrived["health"] > 0
            assert arrived["money"] == 0
            assert distance(arrived["position"], SENTINEL_HILL) < 10.0
            await wait_for_saved(0, arrived["position"], "Sentinel Hill arrival")

            flight_verified = player.travel_connection(flight_id)
            assert flight_verified["status"] == "verified"
            assert flight_verified["confidence"] == 1.0
            assert flight_verified["sources"] == ["flight_map", "flight_outcome"]
            assert flight_verified["outcomes"][-1]["result"] == "arrived"
            assert 60.0 <= flight_verified["schedules"]["observed_seconds"] <= 100.0
            assert flight_verified["recency"]["last_verified_at"] is not None

            stone = next(
                (
                    item
                    for item in player.snapshot()["inventory"]
                    if item["entry"] == HEARTHSTONE_ENTRY
                ),
                None,
            )
            assert stone is not None
            teleports_before = len(player.events(("teleported",)))
            used = await player.use_item(int(stone["guid"], 16))
            assert used["result"] in {"started", "launched"}, used
            assert used["spell"] == HEARTHSTONE_SPELL
            async with asyncio.timeout(20):
                while len(player.events(("teleported",))) <= teleports_before:
                    await asyncio.sleep(0.1)
            home = player.snapshot()["home"]
            assert home["map_id"] == 0 and home["area_id"] == bound["area_id"]
            assert distance(home["position"], home_position) < 0.1
            returned = player.snapshot()["character"]
            assert returned is not None and returned["alive"] and returned["health"] > 0
            assert returned["map_id"] == 0 and returned["money"] == 0
            assert distance(returned["position"], home_position) < 2.0
            assert distance(returned["position"], SENTINEL_HILL) > 1000.0
            await wait_for_saved(0, returned["position"], "Hearthstone return")

            personal = player.travel_graph(mode="personal_teleport")["connections"]
            assert len(personal) == 1
            teleport = personal[0]
            assert teleport["status"] == "verified" and teleport["confidence"] == 1.0
            assert teleport["source"]["known"] == "position"
            assert distance(teleport["source"]["position"], SENTINEL_HILL) < 20.0
            assert teleport["destination"]["kind"] == "home"
            assert teleport["destination"]["known"] == "full"
            assert distance(teleport["destination"]["position"], home_position) < 0.1
            assert teleport["directionality"] == "directed"
            assert teleport["requirements"]["home_bound"] is True
            assert teleport["requirements"]["item_entry"] == HEARTHSTONE_ENTRY
            assert teleport["requirements"]["spell"] == HEARTHSTONE_SPELL
            assert 8.0 <= teleport["schedules"]["cast_seconds_observed"] <= 15.0
            assert teleport["sources"] == ["character_teleport"]
            assert teleport["outcomes"][-1]["result"] == "arrived"
        finally:
            monitor_stop.set()
            await monitor_task
        if monitor_failure is not None:
            raise monitor_failure

        assert all(sample["health"] > 0 for sample in client_samples)
        assert (
            max(
                distance(sample["position"], start_snapshot["character"]["position"])
                for sample in client_samples
            )
            > 1500.0
        )
        assert any(distance(sample["position"], SENTINEL_HILL) < 20.0 for sample in client_samples)
        assert any(distance(sample["position"], home_position) < 3.0 for sample in client_samples)
        assert client_samples[-1]["money"] == 0
        assert server_samples and all(sample["health"] > 0 for sample in server_samples)
        assert any(distance(sample, SENTINEL_HILL) < 20.0 for sample in server_samples), (
            server_samples
        )
        assert any(distance(sample, home_position) < 5.0 for sample in server_samples)
        assert server_samples[-1]["money"] == 0

        graph = player.travel_graph()
        assert graph["summary"]["by_mode"]["road"] >= 1
        assert graph["summary"]["by_mode"]["flight"] >= 1
        assert graph["summary"]["by_mode"]["tram"] == 1
        assert graph["summary"]["by_mode"]["personal_teleport"] == 1
        assert graph["summary"]["verified_by_mode"]["flight"] == 1
        assert graph["summary"]["verified_by_mode"]["personal_teleport"] == 1
        for connection in graph["connections"]:
            assert connection["mode"] in TRAVEL_MODES
            assert connection["evidence"] and connection["sources"]
            assert 0.0 <= connection["confidence"] <= 1.0
            assert connection["status"] in {"clue", "observed", "blocked", "verified"}
            assert connection["directionality"] in {"unknown", "directed", "bidirectional"}
            recency = connection["recency"]
            assert recency["first_seen_at"] <= recency["last_seen_at"]
            assert recency["observation_count"] == len(connection["evidence"])
            if recency["last_verified_at"] is not None:
                assert recency["last_verified_at"] <= recency["last_seen_at"]
            assert connection["known_endpoints"]["source"] == connection["source"]["known"]

        journal_kinds = [event["kind"] for event in client.journal.events]
        assert "travel_connection_learned" in journal_kinds
        assert "travel_connection_updated" in journal_kinds
        assert "travel_connection_verified" in journal_kinds
        verified_ids = {
            event["connection"]["id"] for event in player.events(("travel_connection_verified",))
        }
        assert {flight_id, teleport["id"]} <= verified_ids
        assert not player.events(("unparsed", "client_error"))

        saved_path = Path(player.save_travel_knowledge()["path"])
        assert saved_path == travel_path and saved_path.is_file()
        original_ids = {connection["id"] for connection in graph["connections"]}
        original_verified = {
            connection["id"]
            for connection in graph["connections"]
            if connection["status"] == "verified"
        }

        restarted = await new_client(travel_knowledge_path=travel_path)
        restarted_player = PlayerAPI(restarted)
        restarted_character = restarted_player.snapshot()["character"]
        assert restarted_character is not None and restarted_character["alive"]
        restored = restarted_player.travel_graph()
        assert original_ids <= {connection["id"] for connection in restored["connections"]}
        assert original_verified <= {
            connection["id"]
            for connection in restored["connections"]
            if connection["status"] == "verified"
        }
        restored_flight = restarted_player.travel_connection(flight_id)
        assert restored_flight["status"] == "verified"
        assert restored_flight["costs"]["money"] == FLIGHT_COST
        restored_teleport = restarted_player.travel_connection(teleport["id"])
        assert restored_teleport["status"] == "verified"
        assert restored_teleport["requirements"]["spell"] == HEARTHSTONE_SPELL

        return {
            "connections": graph["connections"],
            "summary": graph["summary"],
            "client_samples": client_samples,
            "server_samples": server_samples,
            "flight": flight,
            "teleport": teleport,
            "signed_connection": signed_connection,
            "tram_clue": tram_clue,
        }

    summary = world(scenario, timeout=420.0)
    assert summary["summary"]["by_mode"]["road"] >= 1
    assert summary["summary"]["verified_by_mode"]["flight"] == 1
    assert summary["summary"]["verified_by_mode"]["personal_teleport"] == 1
    assert summary["flight"]["money_spent"] == FLIGHT_COST

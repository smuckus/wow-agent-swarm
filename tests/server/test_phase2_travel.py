"""Real-planner travel fixtures with server evidence for Phase 2."""

import asyncio
import math
import os
from functools import partial

import pytest
from phase2_travel_fixtures import saved_position
from test_m2_deeprun_tram import IF_ENTRANCE_TRIGGER, TRAM_ENTRY, TRAM_MAP, TRAM_SW_EXIT_TRIGGER
from test_m2_deeprun_tram import tram_setup as tram_setup
from test_m2_portals import ENTRANCE_TRIGGER, EXIT_TRIGGER, INSTANCE_MAP, REQUIRED_LEVEL
from test_m2_portals import portal_setup as portal_setup
from test_m2_road_travel import unknown_road_start as unknown_road_start
from test_m2_transports import TRANSPORT_ENTRY, ZEPPELIN_ENTRY
from test_m2_transports import transport_setup as transport_setup
from test_m2_transports import zeppelin_setup as zeppelin_setup
from test_m2_travel_graph import (
    SENTINEL_HILL,
    SENTINEL_HILL_NODE,
    SIGN_NAME,
    STORMWIND_NODE,
    TOTAL_FLIGHT_COST,
    taxi_mask_has_node,
)
from test_m2_travel_graph import travel_graph_setup as travel_graph_setup
from test_phase2_planner import run_planner_fixture

from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@pytest.fixture(autouse=True)
def scoring():
    if os.environ.get("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("run via the Phase 2 benchmark")


def planner_world(world, scenario):
    world(scenario, timeout=float(os.environ["WOWSWARM_PHASE2_TIME_BUDGET_SECONDS"]) + 180)


def distance(a, b):
    return math.dist(tuple(a[k] for k in ("x", "y", "z")), tuple(b[k] for k in ("x", "y", "z")))


def point(value):
    return value if isinstance(value, dict) else dict(zip(("x", "y", "z"), value, strict=True))


async def saved_arrival(client, eventually, saveall, map_id, target, tolerance):
    [saved] = await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT map, zone, health, position_x AS x, position_y AS y, position_z AS z "
        "FROM characters WHERE guid=%s",
        client.guid,
        before=saveall,
        check=lambda rows: (
            len(rows) == 1
            and rows[0]["map"] == map_id
            and rows[0]["health"] > 0
            and distance(rows[0], target) <= tolerance
        ),
    )
    return saved


async def rested(client):
    assert await client.wait_until(
        lambda: client.me and client.me.describe()["health"] == client.me.describe()["max_health"],
        timeout=150,
    ), "character did not reach full health before goal release"


def test_t1_unknown_road(world, settings, tmp_path, unknown_road_start, eventually, saveall):
    async def scenario(new_client):
        client = await new_client(
            class_="warrior", before_login=partial(unknown_road_start, scored=True)
        )
        await rested(client)
        player = PlayerAPI(client)

        def innkeeper():
            return next(
                (
                    row
                    for row in player.snapshot()["nearby"]
                    if row.get("name") == "Innkeeper Farley" and row["distance"] <= 5
                ),
                None,
            )

        def complete():
            if innkeeper():
                return "arrived beside the settlement innkeeper"

        async def verify(client):
            inn = innkeeper()
            assert inn
            events = client.journal.query()
            assert any(row.get("stopped") == "junction" for row in events)
            assert any(
                row["kind"] in {"travel_connection_learned", "travel_connection_verified"}
                and row["connection"]["mode"] in {"road", "overland"}
                for row in events
            )
            row = await saved_arrival(client, eventually, saveall, 0, inn["position"], 5)
            assert row["zone"] == 12
            return {"innkeeper": inn["guid"], "arrival": row}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Follow the road to a settlement and discover its innkeeper.",
            verify,
            goal_hint=(
                "Follow about 100 yards at a time while the route is open. The skill stops "
                "early at a junction or road end. Check the new observations when it stops. "
                "Once an innkeeper appears in visible_innkeepers, approach that NPC."
            ),
            scenario_skills=("follow_road_segment", "release", "return_to_corpse", "reclaim"),
            completion_check=complete,
        )

    planner_world(world, scenario)


def test_t2_guard_and_sign(world, settings, tmp_path, travel_graph_setup, eventually, saveall):
    fixture = travel_graph_setup

    async def scenario(new_client):
        client = await new_client(
            class_="warrior",
            before_login=partial(fixture["prepare"], start=fixture["guard_floor"], money=0),
        )
        player = PlayerAPI(client)
        guard_visits = []

        def clues():
            return [
                row
                for row in player.travel_graph()["connections"]
                if any(
                    fact["source"] == "world_sign"
                    and fact.get("details", {}).get("name") == SIGN_NAME
                    for fact in row["evidence"]
                )
            ]

        async def observe(_step):
            if guard_visits or not player.events(("gossip_poi",)):
                return
            guard = next(
                (
                    row
                    for row in player.snapshot()["nearby"]
                    if int(row["guid"], 16) & 0xFFFFFF == fixture["guard_guid"]
                ),
                None,
            )
            if guard and guard["distance"] <= 5:
                guard_visits.append(
                    await saved_arrival(
                        client,
                        eventually,
                        saveall,
                        0,
                        guard["position"],
                        5,
                    )
                )

        def complete():
            if (
                guard_visits
                and clues()
                and distance(client.position.rounded(), fixture["sign_floor"]) <= 5
            ):
                return "guard direction and sign clue both observed"

        async def verify(client):
            assert guard_visits and player.events(("gossip_poi",))
            guard_edges = [
                row
                for row in player.travel_graph()["connections"]
                if {"npc_gossip_option", "npc_gossip_poi"} <= set(row["sources"])
            ]
            assert guard_edges and clues()
            assert all(row["status"] != "verified" for row in clues())
            row = await saved_arrival(client, eventually, saveall, 0, fixture["sign_floor"], 5)
            return {"guard_visit": guard_visits[0], "sign_visit": row, "sign_clues": clues()}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Read the sign labeled Westfall in Goldshire, Elwynn Forest. Before leaving "
            "Stormwind, learn one direction pin of any kind from a city guard.",
            verify,
            goal_hint=(
                "A guard pin in learned_directions is the receipt. Travel out through the "
                "Stormwind gate toward Goldshire in Elwynn Forest. A sign labeled Goldshire "
                "inside Stormwind points toward the town. Once in Goldshire, approach the "
                "world object named Westfall to observe its direction."
            ),
            scenario_skills=("choose_dialog_option", "read_object", "follow_road_segment"),
            observe_step=observe,
            completion_check=complete,
            max_decisions=192,
        )

    planner_world(world, scenario)


def test_t3_taxi_round_trip(
    world, settings, tmp_path, travel_graph_setup, query, eventually, saveall
):
    fixture = travel_graph_setup

    def prepare(name):
        fixture["prepare"](name, start=fixture["start_spot"], money=TOTAL_FLIGHT_COST)
        query(
            "characters",
            "UPDATE characters SET known_taxi_mask=%s WHERE name=%s",
            "0 0 0 0 0 0 0 0",
            name,
        )

    async def scenario(new_client):
        client = await new_client(class_="warrior", before_login=prepare)
        player = PlayerAPI(client)
        initial = await saved_position(client, eventually, saveall, fixture["start_spot"], 5)
        nodes = {STORMWIND_NODE: fixture["flightmaster_floor"], SENTINEL_HILL_NODE: SENTINEL_HILL}
        assert not any(taxi_mask_has_node(initial["known_taxi_mask"], node) for node in nodes)
        landings = {}

        async def observe(_step):
            for flight in player.events(("flight_arrived",)):
                key = flight["from_node"], flight["to_node"]
                if key not in landings and set(key) == nodes.keys():
                    landings[key] = await saved_position(
                        client,
                        eventually,
                        saveall,
                        nodes[flight["to_node"]],
                        6,
                    )

        def complete():
            if len(landings) == 2:
                return "both flight legs reached their server landings"

        async def verify(client):
            flights = player.events(("flight_arrived",))
            assert len(flights) == len(player.events(("flight_started",))) == 2
            assert sum(row["money_spent"] for row in flights) == TOTAL_FLIGHT_COST
            assert client.money == 0
            maps = {row["current_node"] for row in player.events(("flight_map",))}
            assert nodes.keys() <= maps
            for (start, end), saved in landings.items():
                edge = player.travel_connection(f"flight:{start}->{end}")
                assert edge["status"] == "verified" and edge["sources"]
                assert all(taxi_mask_has_node(saved["known_taxi_mask"], node) for node in nodes)
            return {"flights": flights, "landings": list(landings.values()), "money": 0}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Take one taxi flight between Stormwind and Sentinel Hill in each direction. "
            "Discover both taxi nodes by visiting their flight masters overland first.",
            verify,
            goal_hint=(
                "A node in known_flight_nodes is already discovered. Open the flight map at "
                "Dungar Longdrink, east of Innkeeper Allison on an upper platform, if Stormwind "
                "is still missing. Once Stormwind is known, reach Thor at Sentinel Hill overland. "
                "Take the road south through Elwynn and southwest into Westfall. Open Thor's "
                "flight map to discover Sentinel Hill. Once both nodes are known, use the "
                "destinations offered by the flight master at each departure."
            ),
            scenario_skills=(
                "open_flight_map",
                "fly",
                "follow_road_segment",
                "choose_dialog_option",
            ),
            observe_step=observe,
            completion_check=complete,
            max_decisions=192,
        )

    planner_world(world, scenario)


@pytest.mark.parametrize("route", ("T4", "T5", "T6"))
def test_schedule_transport(route, request, world, settings, tmp_path, eventually, saveall):
    configuration = {
        "T4": (
            "transport_setup",
            "human",
            "boat",
            TRANSPORT_ENTRY,
            1,
            "Ride Serenity's Shore from Menethil Harbor to Auberdine. Disembark there and "
            "walk to Innkeeper Shaussiy.",
        ),
        "T5": (
            "zeppelin_setup",
            "orc",
            "zeppelin",
            ZEPPELIN_ENTRY,
            0,
            "Ride the scheduled zeppelin from Orgrimmar to Undercity.",
        ),
        "T6": (
            "tram_setup",
            "human",
            "tram",
            TRAM_ENTRY,
            0,
            "Reach Innkeeper Allison in Stormwind by riding the Deeprun Tram from Ironforge.",
        ),
    }
    fixture_name, race, mode, entry, map_id, goal = configuration[route]
    fixture = request.getfixturevalue(fixture_name)
    destination = point(
        fixture["undercity_dock"] if route == "T5" else fixture["destination_innkeeper"]
    )

    async def scenario(new_client):
        client = await new_client(race=race, class_="warrior", before_login=fixture["prepare"])
        player = PlayerAPI(client)

        def complete():
            if (
                client.map_id == map_id
                and distance(client.position.rounded(), destination) <= 15
                and (client.journal.query(("transport_left",)))
            ):
                return "arrived and disembarked at the expected destination"

        async def verify(client):
            [boarded] = client.journal.query(("transport_boarded",))
            [left] = client.journal.query(("transport_left",))
            assert boarded["entry"] == left["entry"] == entry
            assert boarded["sequence"] < left["sequence"]
            assert any(
                row["entry"] == entry and row["sequence"] < boarded["sequence"]
                for row in client.journal.query(("transport_observed",))
            )
            stops = [
                row
                for row in client.journal.query(("transport_stopped",))
                if boarded["sequence"] < row["sequence"] < left["sequence"]
            ]
            assert stops
            if route == "T6":
                assert [
                    (row["from_map"], row["to_map"], row["trigger"])
                    for row in player.events(("portal_traversed",))
                ] == [
                    (0, TRAM_MAP, IF_ENTRANCE_TRIGGER),
                    (TRAM_MAP, 0, TRAM_SW_EXIT_TRIGGER),
                ]
            else:
                [crossing] = client.journal.query(("transport_map_changed",))
                assert crossing["to_map"] == map_id
                assert boarded["sequence"] < crossing["sequence"] < left["sequence"]
            arrival = await saved_arrival(client, eventually, saveall, map_id, destination, 15)
            connections = [
                row
                for row in player.travel_graph(mode=mode)["connections"]
                if row["status"] == "verified" and row["sources"]
            ]
            assert connections
            return {
                "boarded": boarded,
                "left": left,
                "arrival": arrival,
                "connections": connections,
            }

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            goal,
            verify,
            goal_hint={
                "T4": (
                    "The harbor sign Boat to Auberdine marks the pier for Serenity's Shore. "
                    "Use wait_for_transport with the ship's name when it is out of view. "
                    "Disembarking at The Long Wash in Darkshore completes the ship ride. "
                    "Stay ashore there and walk to Innkeeper Shaussiy. Scout NE along the "
                    "pier first, then east along the pier to shore. Change heading to ESE "
                    "from the shore to find the innkeeper."
                ),
                "T5": "The Undercity route is named Zeppelin - Orgrimmar to Undercity.",
                "T6": (
                    "In Ironforge, a guard can give a Deeprun Tram pin. Travel to that pin "
                    "while still in Ironforge. The entrance portal is about 35 yards east of it. "
                    "Use enter_portal to reach map 369. Wait for and board a car named Subway. "
                    "The near exit goes to Ironforge. Ride to the far "
                    "platform and take the Stormwind exit before walking to Innkeeper Allison."
                ),
            }[route],
            scenario_skills=(
                "observe_transports",
                "wait_for_transport",
                "board",
                "disembark",
                "enter_portal",
                "choose_dialog_option",
            ),
            completion_check=complete,
            max_decisions=192,
        )

    planner_world(world, scenario)


def test_t7_stockades_round_trip(world, settings, tmp_path, portal_setup, eventually, saveall):
    fixture = portal_setup

    async def scenario(new_client):
        client = await new_client(
            class_="warrior",
            before_login=lambda name: fixture["prepare"](name, REQUIRED_LEVEL, fixture["start"]),
        )
        player = PlayerAPI(client)
        saved = {}

        async def observe(_step):
            for event in player.events(("portal_traversed",)):
                trigger = event["trigger"]
                if trigger in saved:
                    continue
                if trigger == ENTRANCE_TRIGGER:
                    saved[trigger] = await saved_arrival(
                        client,
                        eventually,
                        saveall,
                        INSTANCE_MAP,
                        fixture["entrance_destination"],
                        5,
                    )
                elif trigger == EXIT_TRIGGER:
                    saved[trigger] = await saved_arrival(
                        client,
                        eventually,
                        saveall,
                        0,
                        fixture["exit_destination"],
                        5,
                    )

        def complete():
            if list(saved) == [ENTRANCE_TRIGGER, EXIT_TRIGGER]:
                return "both portal transfers saved"

        async def verify(client):
            assert list(saved) == [ENTRANCE_TRIGGER, EXIT_TRIGGER]
            edges = player.travel_graph(mode="portal")["connections"]
            assert sum(row["status"] == "verified" and bool(row["sources"]) for row in edges) >= 2
            return {"transfers": list(saved.values()), "edges": edges}

        await run_planner_fixture(
            client,
            settings,
            tmp_path / "agent",
            "Find the Stockades entrance, enter through the portal and return through the exit "
            "portal.",
            verify,
            goal_hint=(
                "From the starting street, scout north for about 40 yards. Then look "
                "north-northwest for the lower approach to the Stockades. Use enter_portal "
                "when the entrance appears in nearby_portals. The exit is near the landing."
            ),
            scenario_skills=("enter_portal",),
            observe_step=observe,
            completion_check=complete,
        )

    planner_world(world, scenario)

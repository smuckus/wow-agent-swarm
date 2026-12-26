import asyncio
import math
from types import SimpleNamespace

import pytest

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.road_signs import road_signs, sign_bearing
from wowswarm.client.transports import TransportState
from wowswarm.client.travel_graph import (
    TravelKnowledge,
    parse_travel_clue,
    sign_name_candidate,
    travel_endpoint,
)
from wowswarm.config import ServerSettings
from wowswarm.dashboard.areas import Area
from wowswarm.player import PlayerAPI


def make_client(tmp_path, travel_path=None):
    client = HeadlessClient(
        ServerSettings(data_dir=str(tmp_path)),
        "test",
        "test",
        travel_knowledge_path=travel_path,
    )
    client.guid = 1
    client.map_id = 0
    client.position = Position(-8854.0, 541.0, 97.0)
    return client


def add_npc(client, guid, name, position):
    obj = WorldObject(
        guid,
        "creature",
        {F.OBJECT_ENTRY: 68, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(*position),
        name=name,
    )
    client.objects.objects[guid] = obj
    return obj


def test_travel_graph_records_npc_direction_with_evidence_and_recency(tmp_path):
    client = make_client(tmp_path)
    player = PlayerAPI(client)
    assert player.travel_graph()["connections"] == []

    guard_guid = 0xF130000000004400
    add_npc(client, guard_guid, "Stormwind City Guard", (-8854.0, 541.0, 96.0))
    client.dialog = {
        "kind": "gossip",
        "guid": guard_guid,
        "title_text_id": 933,
        "quests": [],
        "options": [{"id": 2, "item_icon": 0, "coded": False, "message": "Deeprun Tram"}],
    }
    client._travel_on_dialog(client.dialog)

    graph = player.travel_graph(mode="tram")
    assert len(graph["connections"]) == 1
    connection = graph["connections"][0]
    connection_id = f"tram:npc:{guard_guid}:service"
    assert connection["id"] == connection_id
    assert connection["mode"] == "tram"
    assert connection["source"]["kind"] == "npc"
    assert connection["source"]["name"] == "Stormwind City Guard"
    assert connection["destination"]["name"] == "Deeprun Tram"
    assert connection["destination"]["known"] == "name"
    assert connection["known_endpoints"] == {
        "source": "full",
        "destination": "name",
    }
    assert connection["directionality"] == "directed"
    assert connection["confidence"] == 0.65
    assert connection["status"] == "clue"
    assert connection["sources"] == ["npc_gossip_option"]
    assert connection["evidence"][-1]["event"] == "dialog"
    assert connection["evidence"][-1]["details"]["option_id"] == 2
    recency = connection["recency"]
    assert recency["observation_count"] == 1
    assert recency["first_seen_at"] <= recency["last_seen_at"]
    assert recency["last_verified_at"] is None

    npc_text = [
        {
            "probability": 1.0,
            "texts": [
                "You don't have the stomach for the gryphon ride, huh. Well lucky for you, "
                "we have an alternative where you can keep your feet on the ground... more "
                "or less. It's the gnomish mover of people, the Deeprun Tram. Conveniently "
                "located in the back of the Dwarven District.",
                "",
            ],
        }
    ]
    client.npc_texts[3813] = npc_text
    client.dialog = {
        "kind": "gossip",
        "guid": guard_guid,
        "title_text_id": 3813,
        "quests": [],
        "options": [],
    }
    client._travel_on_npc_text(3813, npc_text)

    updated = player.travel_connection(connection_id)
    assert updated is not None
    assert updated["confidence"] == 0.7
    assert updated["sources"] == ["npc_gossip_option", "npc_dialogue"]
    assert updated["direction_hints"] == ["Dwarven District"]
    assert updated["recency"]["observation_count"] == 2
    assert updated["recency"]["last_seen_at"] >= recency["last_seen_at"]
    kinds = [
        event["kind"]
        for event in player.events(("travel_connection_learned", "travel_connection_updated"))
    ]
    assert kinds == ["travel_connection_learned", "travel_connection_updated"]
    assert player.snapshot()["travel"]["summary"]["by_mode"]["tram"] == 1

    parsed = parse_travel_clue(
        "Take the road to Sentinel Hill. It costs 2 silver and requires level 15."
    )
    assert parsed["modes"] == ["road"]
    assert parsed["destination_name"] == "Sentinel Hill"
    assert parsed["cost"] == 200
    assert parsed["requirements"]["level"] == 15
    assert sign_name_candidate("Goldshire")
    assert not sign_name_candidate("Doodad_WoodSign")


def test_flight_connection_is_observed_then_verified_and_failure_is_recorded(tmp_path):
    client = make_client(tmp_path)
    screen = {
        "flightmaster": "0xF130000000000160",
        "current_node": 2,
        "known_nodes": [
            {
                "node": 2,
                "name": "Stormwind, Elwynn",
                "map_id": 0,
                "position": {"x": -8871.0, "y": 489.0, "z": 109.0},
            },
            {
                "node": 4,
                "name": "Sentinel Hill, Westfall",
                "map_id": 0,
                "position": {"x": -10634.0, "y": 1037.0, "z": 34.0},
            },
        ],
        "destinations": [
            {
                "node": 4,
                "name": "Sentinel Hill, Westfall",
                "map_id": 0,
                "position": {"x": -10634.0, "y": 1037.0, "z": 34.0},
                "path": 6,
                "cost": 110,
                "estimated_seconds": 72,
            }
        ],
    }
    client._travel_on_flight_map(screen)
    observed = client.travel_graph(mode="flight")
    assert len(observed["connections"]) == 1
    connection = observed["connections"][0]
    assert connection["id"] == "flight:2->4"
    assert connection["source"]["name"] == "Stormwind, Elwynn"
    assert connection["destination"]["name"] == "Sentinel Hill, Westfall"
    assert connection["known_endpoints"] == {"source": "full", "destination": "full"}
    assert connection["directionality"] == "directed"
    assert connection["costs"]["money"] == 110
    assert connection["schedules"]["estimated_seconds"] == 72
    assert connection["status"] == "observed"
    assert connection["confidence"] == 0.95
    assert any(place["id"] == "flight:node:4" for place in observed["places"])

    client.journal.record("flight_started", from_node=2, to_node=4, cost=110)
    client.journal.record("flight_arrived", from_node=2, to_node=4, cost=110)
    client._travel_on_flight_result(
        {
            "from_node": 2,
            "to_node": 4,
            "flightmaster": screen["flightmaster"],
            "cost": 110,
            "money_spent": 110,
            "position": {"x": -10628.9, "y": 1036.7, "z": 34.1},
        }
    )
    verified = client.travel_connection("flight:2->4")
    assert verified is not None
    assert verified["status"] == "verified" and verified["confidence"] == 1.0
    assert verified["outcomes"][-1]["result"] == "arrived"
    assert verified["recency"]["last_verified_at"] is not None
    assert [event["source"] for event in verified["evidence"]] == [
        "flight_map",
        "flight_outcome",
    ]
    assert any(event["kind"] == "travel_connection_verified" for event in client.journal.events)

    client._travel_on_flight_failed(1, 2, 9, "insufficient_money")
    failed = client.travel_connection("flight:2->9")
    assert failed is not None
    assert failed["status"] == "blocked"
    assert failed["requirements"]["failure_reason"] == "insufficient_money"


def test_portal_clue_denial_and_traversal_share_one_verified_connection(tmp_path):
    client = make_client(tmp_path)
    client._travel_on_nearby_area_triggers(
        [
            {
                "trigger": 101,
                "map_id": 0,
                "position": {"x": -8860.0, "y": 820.0, "z": 95.0},
                "inside": True,
                "shape": "circle",
            }
        ]
    )
    clue = client.travel_connection("portal:101")
    assert clue is not None
    assert clue["mode"] == "portal"
    assert clue["status"] == "clue"
    assert clue["known_endpoints"]["destination"] == "missing"

    client._travel_on_portal_result(
        101,
        result={
            "result": "denied",
            "reason": "requirement_not_met",
            "from_map": 0,
            "from_position": {"x": -8860.0, "y": 820.0, "z": 95.0},
            "message": "You must be at least level 15 to enter the Stockade.",
        },
        denied=True,
    )
    blocked = client.travel_connection("portal:101")
    assert blocked["status"] == "blocked"
    assert blocked["confidence"] == 0.9
    assert blocked["requirements"]["level"] == 15
    assert blocked["outcomes"][-1]["result"] == "denied"

    client._travel_on_portal_result(
        101,
        result={
            "result": "traversed",
            "trigger": 101,
            "from_map": 0,
            "from_position": {"x": -8860.0, "y": 820.0, "z": 95.0},
            "to_map": 34,
            "position": {"x": -8755.0, "y": 846.0, "z": 90.0},
        },
    )
    verified = client.travel_connection("portal:101")
    assert verified["status"] == "verified" and verified["confidence"] == 1.0
    assert verified["destination"]["map_id"] == 34
    assert verified["destination"]["known"] == "position"
    assert [item["result"] for item in verified["outcomes"]] == ["denied", "traversed"]


def test_transport_dock_sighting_builds_directed_verified_connection(tmp_path):
    client = make_client(tmp_path)
    sign = WorldObject(
        0x8000000000001234,
        "gameobject",
        {F.OBJECT_ENTRY: 176364},
        position=Position(8.0, 19.0, 6.0),
    )
    client.objects.objects[sign.guid] = sign
    client.position = Position(10.0, 20.0, 6.0)
    client._travel_on_gameobject_template(
        176364, {"type": 5, "display_id": 22}, "Boat to Auberdine"
    )
    clue = client.travel_graph(mode="boat")["connections"]
    assert len(clue) == 1 and clue[0]["destination"]["name"] == "Auberdine"

    observed = {
        "transport": "0x800000000002B0B6",
        "entry": 176310,
        "name": "Serenity's Shore",
        "transport_type": "ship",
        "map_id": 0,
        "position": {"x": 10.0, "y": 20.0, "z": 6.1},
        "transport_position": {"x": 10.0, "y": 20.0, "z": 0.0},
        "phase_ms": 45000.0,
        "period_ms": 295579,
        "stopped": True,
        "node_index": 7,
    }
    client._travel_on_transport_observed(
        {
            **observed,
            "transport_position": {"x": 1410.0, "y": 20.0, "z": 0.0},
        }
    )
    assert client.travel_connection("boat:176310:0:1410:20") is None
    client._travel_on_transport_observed({**observed, "map_id": 1})
    assert client.travel_connection("boat:176310:1:10:20") is None

    client._travel_on_transport_observed(observed)
    connection_id = "boat:176310:0:10:20"
    dock = client.travel_connection(connection_id)
    assert dock is not None
    assert dock["status"] == "observed"
    assert dock["known_endpoints"]["destination"] == "missing"
    assert dock["schedules"]["period_ms"] == 295579

    class Schedule:
        period_ms = 295579

        @staticmethod
        def next_stop(phase):
            return {
                "node_index": 24,
                "map_id": 1,
                "position": {"x": 6400.04, "y": 830.22, "z": 6.1},
                "arrive_ms": 199645,
                "depart_ms": 259645,
                "wait_ms": 10000,
                "docked": False,
            }

    ride = {"guid": 0x800000000002B0B6, "entry": 176310, "name": "Serenity's Shore"}
    state = TransportState(0, 10.0, 20.0, 0.0, 1.2, False, 59600.0, 7)
    returned_id = client._travel_on_transport_departed(ride, state, Schedule())
    assert returned_id == connection_id
    departed = client.travel_connection(connection_id)
    assert departed["destination"]["map_id"] == 1
    assert departed["destination"]["name"] == "Auberdine"
    assert departed["directionality"] == "directed"
    assert departed["sources"][-1] == "transport_departure"

    arrival = TransportState(1, 6400.04, 830.22, 6.1, 0.4, True, 200000.0, 24)
    client._travel_on_transport_stopped(connection_id, ride, arrival, 48.2)
    verified = client.travel_connection(connection_id)
    assert verified["status"] == "verified" and verified["confidence"] == 1.0
    assert verified["schedules"]["observed_seconds"] == 48.2
    assert verified["outcomes"][-1]["result"] == "arrived"


def test_road_sign_home_resolution_personal_teleport_and_restart_persistence(tmp_path):
    travel_path = tmp_path / "travel.json"
    client = make_client(tmp_path, travel_path)
    sign = WorldObject(
        0x8000000000005678,
        "gameobject",
        {F.OBJECT_ENTRY: 97},
        position=Position(-8882.0, 565.0, 93.0),
    )
    client.objects.objects[sign.guid] = sign
    client.position = Position(-8860.0, 560.0, 94.0)
    client._travel_on_gameobject_template(97, {"type": 5, "display_id": 26}, "Goldshire")
    signed = client.travel_graph(mode="road")["connections"][0]
    assert signed["destination"]["name"] == "Goldshire"
    assert signed["destination"]["known"] == "name"
    assert signed["direction_hints"] == ["W"]

    home = {
        "map_id": 0,
        "area": "goldshire",
        "area_id": 87,
        "position": {"x": -9462.0, "y": 16.0, "z": 57.0},
        "binder": "0xF130000139D2009A",
    }
    client.home = home
    client._travel_on_player_bound(home)
    resolved = client.travel_connection(signed["id"])
    assert resolved["destination"]["known"] == "full"
    assert resolved["destination"]["position"] == {"x": -9462.0, "y": 16.0, "z": 57.0}
    assert "bound_place" in resolved["sources"]

    before = {"x": -9462.0, "y": 26.0, "z": 57.0}
    client._travel_on_item_use(6948, 8690)
    client._travel_on_teleport(0, before, 0, home["position"])
    teleports = client.travel_graph(mode="personal_teleport")["connections"]
    assert len(teleports) == 1
    teleport = teleports[0]
    assert teleport["status"] == "verified" and teleport["confidence"] == 1.0
    assert teleport["source"]["position"] == before
    assert teleport["destination"]["kind"] == "home"
    assert teleport["destination"]["name"] == "Goldshire"
    assert teleport["requirements"]["item_entry"] == 6948
    assert teleport["requirements"]["spell"] == 8690
    assert teleport["requirements"]["home_bound"] is True
    assert teleport["schedules"]["cast_seconds_observed"] >= 0

    client._travel_on_road_visibility(
        {
            "available": True,
            "map": 0,
            "segments": [
                {
                    "id": 42,
                    "length": 100.0,
                    "points": [[-9000.0, 500.0], [-9000.0, 600.0]],
                    "near": [-9000.0, 520.0],
                }
            ],
            "junctions": [
                {
                    "id": 7,
                    "x": -9000.0,
                    "y": 600.0,
                    "degree": 3,
                    "bearings": [{"segment": 42, "bearing": 1.57}],
                }
            ],
        }
    )
    road_segment = client.travel_connection("road:segment:0:42")
    assert road_segment["directionality"] == "bidirectional"
    assert road_segment["confidence"] == 1.0
    assert road_segment["schedules"]["length_yards"] == 100.0
    assert any(place["id"] == "road:junction:0:7" for place in client.travel_graph()["places"])

    assert travel_path.is_file()
    saved = TravelKnowledge.load(travel_path)
    assert set(saved.connections) == {
        connection["id"] for connection in client.travel_graph()["connections"]
    }

    restarted = make_client(tmp_path, travel_path)
    restored = restarted.travel_graph()
    assert restored["summary"]["connections"] >= 3
    restored_teleport = restarted.travel_graph(mode="personal_teleport")["connections"][0]
    assert restored_teleport["status"] == "verified"
    assert restored_teleport["evidence"] == teleport["evidence"]
    assert restored_teleport["recency"] == teleport["recency"]


def test_graph_snapshots_are_detached_and_filters_respect_partial_entries(tmp_path):
    client = make_client(tmp_path, tmp_path / "travel.json")
    guard_guid = 0xF130000000000123
    add_npc(client, guard_guid, "Stormwind City Guard", (-8854.0, 541.0, 96.0))
    client.dialog = {
        "kind": "gossip",
        "guid": guard_guid,
        "title_text_id": 933,
        "quests": [],
        "options": [{"id": 2, "message": "Deeprun Tram"}],
    }
    client._travel_on_dialog(client.dialog)
    snapshot = client.travel_graph()
    snapshot["connections"][0]["destination"]["name"] = "mutated"
    assert client.travel_graph()["connections"][0]["destination"]["name"] == "Deeprun Tram"
    assert client.travel_graph(include_partial=False)["connections"] == []
    saved = client.save_travel_knowledge()
    assert saved["result"] == "saved" and saved["connections"] == 1
    loaded = client.load_travel_knowledge(saved["path"])
    assert loaded["result"] == "loaded"


def test_travel_knowledge_rejects_bad_schema_and_keeps_recency_monotonic(tmp_path):
    with pytest.raises(ValueError):
        TravelKnowledge.from_dict({"version": 999, "connections": []})
    knowledge = TravelKnowledge(path=tmp_path / "memory.json")
    first, event = knowledge.observe_connection(
        "road:test",
        mode="road",
        source_endpoint={"known": "position", "map_id": 0, "position": {"x": 1, "y": 2, "z": 3}},
        destination_endpoint={
            "known": "position",
            "map_id": 0,
            "position": {"x": 4, "y": 5, "z": 6},
        },
        source="test",
        event="first",
        confidence=0.6,
        now=200.0,
    )
    assert event == "travel_connection_learned"
    second, event = knowledge.observe_connection(
        "road:test",
        mode="road",
        source_endpoint=None,
        destination_endpoint=None,
        source="test",
        event="second",
        confidence=0.8,
        verified=True,
        outcome="arrived",
        now=100.0,
    )
    assert event == "travel_connection_verified"
    assert second["recency"]["first_seen_at"] == 100.0
    assert second["recency"]["last_seen_at"] == 200.0
    assert second["recency"]["last_verified_at"] == 100.0
    assert second["status"] == "verified"
    assert math.isclose(second["confidence"], 1.0)


def test_gossip_poi_records_exact_map_pin_and_resolves_selected_connection(tmp_path):
    client = make_client(tmp_path)
    guard_guid = 0xF130000000004400
    add_npc(client, guard_guid, "Stormwind City Guard", (-8854.0, 541.0, 96.0))
    client.dialog = {
        "kind": "gossip",
        "guid": guard_guid,
        "options": [{"id": 2, "message": "Deeprun Tram"}],
    }
    client._travel_on_dialog(client.dialog)
    client._travel_gossip_pending = {
        "guid": guard_guid,
        "option": 2,
        "message": "Deeprun Tram",
    }
    client._on_SMSG_GOSSIP_POI(
        SimpleNamespace(
            flags=99,
            position=SimpleNamespace(x=-8387.53, y=565.012),
            icon=6,
            data=0,
            location_name="The Deeprun Tram",
        )
    )

    clue = client.travel_connection(f"tram:npc:{guard_guid}:service")
    assert clue is not None
    assert clue["destination"]["known"] == "full"
    assert clue["destination"]["position"] == {"x": -8387.53, "y": 565.01, "z": 0.0}
    assert clue["destination"]["coordinate_precision"] == "map_pin_xy"
    assert clue["status"] == "observed"
    assert clue["sources"] == ["npc_gossip_option", "npc_gossip_poi"]
    assert clue["evidence"][-1]["event"] == "gossip_poi"
    assert clue["evidence"][-1]["details"]["location_name"] == "The Deeprun Tram"
    place = next(item for item in client.travel_graph()["places"] if item["kind"] == "poi")
    assert place["name"] == "The Deeprun Tram"
    assert place["position"]["x"] == -8387.53
    assert place["evidence"][-1]["details"]["npc_name"] == "Stormwind City Guard"
    assert client.journal.query(["gossip_poi"])[-1]["position"] == {
        "x": -8387.53,
        "y": 565.01,
    }
    client.travel_knowledge.observe_place(
        "area:0:40",
        kind="area",
        name="Westfall",
        map_id=0,
        position={"x": -9803.24, "y": 843.58, "z": 52.34},
        source="area_discovery",
        event="area_discovered",
        confidence=1.0,
        verified=True,
    )
    planned = client.plan_travel("Westfall")
    assert planned["result"] == "routes"
    assert all(step["mode"] != "tram" for step in planned["routes"][0]["steps"])

    # A coordinate pin is learned even when the selected option is not a travel service.
    client._travel_gossip_pending = {
        "guid": guard_guid,
        "option": 1,
        "message": "Bank of Stormwind",
    }
    client._on_SMSG_GOSSIP_POI(
        SimpleNamespace(
            flags=99,
            position=SimpleNamespace(x=-8885.39, y=640.052),
            icon=6,
            data=0,
            location_name="Stormwind Bank",
        )
    )
    assert any(
        place["name"] == "Stormwind Bank" and place["kind"] == "poi"
        for place in client.travel_graph()["places"]
    )

    async def nearest(map_id, point, *, search):
        assert map_id == 0 and point == (-8885.39, 640.05, 97.0)
        return (-8885.0, 641.0, 100.0)

    async def move_to(x, y, z):
        assert (x, y, z) == (-8885.0, 641.0, 100.0)
        client.position = Position(-8885.0, 642.0, 103.0)
        return {"result": "partial"}

    client.road_book = None
    client.navigator = SimpleNamespace(anearest=nearest)
    client.move_to = move_to
    arrived = asyncio.run(client.travel_to("Stormwind Bank"))
    assert arrived["result"] == "arrived"
    assert arrived["plan"]["routes"][0]["target"]["coordinate_precision"] == "map_pin_xy"


def test_area_discovery_creates_overland_edge_and_resolves_name_only_sign(tmp_path):
    client = make_client(tmp_path)
    elwynn = Area(12, 0, 0, 126, "Elwynn Forest")
    westfall = Area(40, 0, 0, 146, "Westfall")

    class Lookup:
        areas = {12: elwynn, 40: westfall}
        by_flag = {(0, 126): elwynn, (0, 146): westfall}

        @staticmethod
        def flag(_map_id, x, _y):
            return 146 if x < -9700 else 126

        @staticmethod
        def zone_of(area):
            return area

    client.area_lookup = Lookup()
    client.position = Position(-9460.0, 20.0, 57.0)
    client._travel_track_position()
    sign = WorldObject(
        0x8000000000009999,
        "gameobject",
        {F.OBJECT_ENTRY: 94},
        position=Position(-9500.0, 68.0, 56.0),
    )
    client.objects.objects[sign.guid] = sign
    client._travel_on_gameobject_template(94, {"type": 5, "display_id": 1}, "Westfall")
    sign_id = f"road:sign:{sign.guid}:westfall"
    assert client.travel_connection(sign_id)["destination"]["known"] == "name"
    assert client.plan_travel("Westfall")["result"] == "needs_location"

    client.position = Position(-9803.24, 843.58, 52.34)
    client._travel_on_area_discovered(40)
    place = next(item for item in client.travel_graph()["places"] if item["id"] == "area:0:40")
    assert place["name"] == "Westfall"
    assert place["position"] == {"x": -9803.24, "y": 843.58, "z": 52.34}
    assert place["sources"] == ["area_discovery"]
    overland = client.travel_graph(mode="overland")["connections"]
    assert len(overland) == 1
    assert overland[0]["id"] == "overland:0:12->40"
    assert overland[0]["source"]["name"] == "Elwynn Forest"
    assert overland[0]["destination"]["name"] == "Westfall"
    assert overland[0]["status"] == "verified"
    resolved = client.travel_connection(sign_id)
    assert resolved["destination"]["known"] == "full"
    assert resolved["destination"]["position"] == {"x": -9803.24, "y": 843.58, "z": 52.34}


def test_planner_distinguishes_unknown_partial_visited_and_actual_taxi_knowledge(tmp_path):
    client = make_client(tmp_path)
    player = PlayerAPI(client)

    unknown = player.plan_travel("Westfall")
    assert unknown["result"] == "unknown_destination"
    assert asyncio.run(player.travel_to("Westfall"))["result"] == "unknown_destination"
    assert client.position == Position(-8854.0, 541.0, 97.0)

    client.travel_knowledge.observe_connection(
        "road:sign:westfall",
        mode="road",
        source_endpoint={
            "known": "position",
            "map_id": 0,
            "position": {"x": -8854.0, "y": 541.0, "z": 97.0},
        },
        destination_endpoint={"name": "Westfall", "kind": "place", "known": "name"},
        source="world_sign",
        event="identified",
    )
    partial = player.plan_travel("Westfall")
    assert partial["result"] == "needs_location"
    assert partial["clues"][0]["known_endpoints"]["destination"] == "name"

    westfall = client.travel_knowledge.observe_place(
        "area:0:40",
        kind="area",
        name="Westfall",
        map_id=0,
        position={"x": -9803.24, "y": 843.58, "z": 52.34},
        source="area_discovery",
        event="area_discovered",
        area_id=40,
        confidence=1.0,
        verified=True,
    )[0]
    assert westfall["verified"]

    class RoadBook:
        @staticmethod
        def route(*_args):
            return {"found": True, "distance": 1400.0}

        @staticmethod
        def nearby(*_args):
            return {"nearest": None}

    client.road_book = RoadBook()
    visited = player.plan_travel("Westfall")
    assert visited["result"] == "routes"
    assert visited["routes"][0]["mode"] == "road"

    client.road_book = None
    client.navigator = SimpleNamespace()
    overland = player.plan_travel("Westfall")
    assert overland["result"] == "routes"
    assert overland["routes"][0]["mode"] == "overland"

    # Merely knowing the static catalog is insufficient: only the server's known-node
    # mask creates taxi knowledge and a usable flight route.
    stormwind = {
        "node": 2,
        "name": "Stormwind, Elwynn",
        "map_id": 0,
        "position": {"x": -8854.0, "y": 541.0, "z": 97.0},
    }
    client.position = Position(-8854.0, 541.0, 97.0)
    client._travel_on_flight_map(
        {
            "flightmaster": "0xF130000000000160",
            "current_node": 2,
            "known_nodes": [stormwind],
            "destinations": [],
        }
    )
    assert player.taxi_knowledge()["known_node_ids"] == [2]
    assert player.plan_travel("Westfall")["routes"][0]["mode"] == "overland"

    sentinel = {
        "node": 4,
        "name": "Sentinel Hill, Westfall",
        "map_id": 0,
        "position": {"x": -10634.0, "y": 1037.0, "z": 34.0},
    }
    client._travel_on_flight_map(
        {
            "flightmaster": "0xF130000000000160",
            "current_node": 2,
            "known_nodes": [stormwind, sentinel],
            "destinations": [
                {
                    **sentinel,
                    "path": 6,
                    "cost": 110,
                    "estimated_seconds": 72,
                }
            ],
        }
    )
    assert player.taxi_knowledge()["known_node_ids"] == [2, 4]
    with_taxi = player.plan_travel("Westfall", policy="fastest")
    assert with_taxi["result"] == "routes"
    assert with_taxi["routes"][0]["mode"] == "flight"
    assert with_taxi["routes"][0]["steps"][-1]["connection_id"] == "flight:2->4"


def test_taxi_node_knowledge_persists_across_restart(tmp_path):
    path = tmp_path / "travel.json"
    client = make_client(tmp_path, path)
    client._travel_on_flight_map(
        {
            "flightmaster": "0xF130000000000160",
            "current_node": 2,
            "known_nodes": [
                {
                    "node": 2,
                    "name": "Stormwind, Elwynn",
                    "map_id": 0,
                    "position": {"x": -8871.0, "y": 489.0, "z": 109.0},
                }
            ],
            "destinations": [],
        }
    )
    assert path.is_file()
    restarted = make_client(tmp_path, path)
    taxi = restarted.taxi_knowledge()
    assert taxi["known_node_ids"] == [2]
    assert taxi["nodes"][0]["current"] is True
    assert taxi["nodes"][0]["name"] == "Stormwind, Elwynn"


def test_planner_composes_flight_and_deeprun_tram_routes_by_policy(tmp_path):
    client = make_client(tmp_path)
    client.position = Position(-5601.0, -531.0, 400.0)
    client.road_book = None
    client.navigator = SimpleNamespace()
    client.travel_knowledge.observe_place(
        "area:0:87",
        kind="area",
        name="Goldshire",
        map_id=0,
        position={"x": -9462.66, "y": 16.19, "z": 57.05},
        source="area_discovery",
        event="area_discovered",
        area_id=87,
        confidence=1.0,
        verified=True,
    )
    ironforge = {
        "node": 6,
        "name": "Ironforge, Dun Morogh",
        "map_id": 0,
        "position": {"x": -4822.0, "y": -1155.0, "z": 502.0},
    }
    stormwind = {
        "node": 2,
        "name": "Stormwind, Elwynn",
        "map_id": 0,
        "position": {"x": -8841.0, "y": 490.0, "z": 110.0},
    }
    client._travel_on_flight_map(
        {
            "flightmaster": "0xF130000000000106",
            "current_node": 6,
            "known_nodes": [ironforge, stormwind],
            "destinations": [
                {
                    **stormwind,
                    "path": 7,
                    "cost": 50,
                    "estimated_seconds": 197,
                }
            ],
        }
    )

    before = client.plan_travel("Goldshire", policy="cheapest")
    assert before["result"] == "routes"
    assert all(
        step["mode"] not in {"tram", "boat", "zeppelin"}
        for route in before["routes"]
        for step in route["steps"]
    )

    def portal(connection_id: str, trigger: int, source: dict, destination: dict):
        client.travel_knowledge.observe_connection(
            connection_id,
            mode="portal",
            source_endpoint=travel_endpoint(
                kind="area_trigger",
                map_id=source["map_id"],
                position=source["position"],
                trigger=trigger,
            ),
            destination_endpoint=travel_endpoint(
                kind="portal_destination",
                map_id=destination["map_id"],
                position=destination["position"],
            ),
            source="area_trigger_outcome",
            event="portal_traversed",
            directionality="directed",
            confidence=1.0,
            verified=True,
            outcome="traversed",
        )

    portal(
        "portal:2175",
        2175,
        {"map_id": 0, "position": {"x": -4840.26, "y": -1330.46, "z": 508.17}},
        {"map_id": 369, "position": {"x": 69.23, "y": 10.39, "z": -4.3}},
    )
    client.travel_knowledge.observe_connection(
        "tram:176081:369:5:8",
        mode="tram",
        source_endpoint=travel_endpoint(
            kind="transport_dock",
            map_id=369,
            position={"x": 4.53, "y": 8.44, "z": 6.91},
            transport_entry=176081,
            node=0,
        ),
        destination_endpoint=travel_endpoint(
            kind="transport_dock",
            map_id=369,
            position={"x": 4.53, "y": 2490.74, "z": 7.09},
            transport_entry=176081,
            node=26,
        ),
        source="transport_observation",
        event="transport_observed",
        directionality="directed",
        schedules={"period_ms": 143333},
        confidence=0.95,
    )
    portal(
        "portal:2171",
        2171,
        {"map_id": 369, "position": {"x": 80.16, "y": 2490.88, "z": -1.86}},
        {"map_id": 0, "position": {"x": -8354.23, "y": 524.07, "z": 91.8}},
    )

    fastest = client.plan_travel("Goldshire", policy="fastest")
    cheapest = client.plan_travel("Goldshire", policy="cheapest")
    assert fastest["routes"][0]["mode"] == "flight"
    assert fastest["routes"][0]["cost"] == 50
    assert [step["mode"] for step in fastest["routes"][0]["steps"]] == [
        "overland",
        "flight",
        "overland",
    ]
    assert cheapest["routes"][0]["mode"] == "tram"
    assert cheapest["routes"][0]["cost"] == 0
    assert [step["mode"] for step in cheapest["routes"][0]["steps"]] == [
        "overland",
        "portal",
        "overland",
        "tram",
        "overland",
        "portal",
        "overland",
    ]


@pytest.mark.parametrize(
    ("mode", "source_map", "source", "destination_map", "destination", "target"),
    [
        (
            "boat",
            0,
            {"x": -3790.0, "y": -825.0, "z": 7.0},
            1,
            {"x": 6400.0, "y": 830.0, "z": 6.0},
            {"x": 6340.0, "y": 780.0, "z": 10.0},
        ),
        (
            "zeppelin",
            1,
            {"x": 1380.0, "y": -4300.0, "z": 90.0},
            0,
            {"x": 2070.0, "y": -4640.0, "z": 100.0},
            {"x": 2000.0, "y": -4700.0, "z": 100.0},
        ),
    ],
)
def test_transport_route_is_planned_only_after_connection_is_learned(
    tmp_path, mode, source_map, source, destination_map, destination, target
):
    client = make_client(tmp_path)
    client.map_id = source_map
    client.position = Position(source["x"] + 100.0, source["y"] + 100.0, source["z"])
    client.road_book = None
    client.navigator = SimpleNamespace()
    client.travel_knowledge.observe_place(
        f"area:{destination_map}:destination",
        kind="area",
        name="Destination",
        map_id=destination_map,
        position=target,
        source="area_discovery",
        event="area_discovered",
        confidence=1.0,
        verified=True,
    )

    before = client.plan_travel("Destination")
    assert before["result"] == "needs_route", before

    client.travel_knowledge.observe_connection(
        f"{mode}:test",
        mode=mode,
        source_endpoint=travel_endpoint(
            kind="transport_dock",
            map_id=source_map,
            position=source,
            transport_entry=1,
            node=0,
        ),
        destination_endpoint=travel_endpoint(
            kind="transport_dock",
            map_id=destination_map,
            position=destination,
            transport_entry=1,
            node=1,
        ),
        source="transport_arrival",
        event="transport_stopped",
        directionality="directed",
        schedules={"period_ms": 300000},
        confidence=1.0,
        verified=True,
        outcome="arrived",
    )

    after = client.plan_travel("Destination", policy="fastest")
    assert after["result"] == "routes", after
    assert after["routes"][0]["mode"] == mode
    assert [step["mode"] for step in after["routes"][0]["steps"]] == [
        "overland",
        mode,
        "overland",
    ]


def test_ghost_crossing_remembers_a_travel_destination_without_exploration(tmp_path):
    from wowswarm.client.objects import PLAYER_FLAGS_GHOST

    save = tmp_path / "travel.json"
    client = make_client(tmp_path, travel_path=save)
    town = Area(87, 0, 12, 87, "Goldshire")
    zone = Area(12, 0, 0, 12, "Elwynn Forest")
    client.area_lookup = SimpleNamespace(
        by_flag={(0, 87): town, (0, 12): zone},
        flag=lambda _map, x, _y: 87 if -9480 < x < -9440 else 12,
        zone_of=lambda _area: zone,
    )
    client.objects.objects[client.guid] = WorldObject(
        client.guid, "player", {F.PLAYER_FLAGS: PLAYER_FLAGS_GHOST, F.UNIT_HEALTH: 1}
    )

    client.position = Position(-9450, 40, 59)
    client._travel_track_position()
    client.position = Position(-9460, 45, 58)
    client._travel_track_position()
    client.position = Position(-9520, -240, 58)
    client._travel_track_position()
    client.objects.objects[client.guid].fields[F.PLAYER_FLAGS] = 0

    places = TravelKnowledge.load(save).places
    town = places["area:0:87"]
    assert town["name"] == "Goldshire"
    assert town["position"] == {"x": -9450.0, "y": 40.0, "z": 59.0}
    assert town["sources"] == ["ghost_traversal"]
    assert town["verified"] is False
    assert client.plan_travel("Goldshire")["result"] == "routes"
    assert client.plan_travel("Innkeeper Farley")["result"] == "unknown_destination"


@pytest.mark.parametrize(
    "display,heading", [(26, "W"), (27, "W"), (308, "S"), (309, "N"), (386, "W"), (99999, None)]
)
def test_arrow_uses_the_model_local_axis(display, heading):
    assert sign_bearing(display, 0) == heading
    assert sign_bearing(display, None) is None


def test_sign_post_location_is_separate_from_arrow_and_unknown_destination(tmp_path):
    path = tmp_path / "travel.json"
    client = make_client(tmp_path, path)
    post = Position(0, -25, 10, math.pi)
    obj = WorldObject(1234, "gameobject", {F.OBJECT_ENTRY: 500}, position=post)
    client.position = Position(0, 0, 10)
    client.objects.objects[obj.guid] = obj
    client._travel_on_gameobject_template(500, {"type": 5, "display_id": 309}, "Harbor")
    saved = TravelKnowledge.load(path).query()
    data = {"character": {"map_id": 0, "position": client.position.rounded()}, "travel": saved}
    assert road_signs(data) == [
        dict(destination="Harbor", arrow="S", post_bearing="E", post_yards=25, position=(0, -25))
    ]
    assert saved["connections"][0]["destination"]["known"] == "name"
    assert not road_signs(data, radius=20)

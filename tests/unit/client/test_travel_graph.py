import math

import pytest

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.transports import TransportState
from wowswarm.client.travel_graph import (
    TravelKnowledge,
    parse_travel_clue,
    sign_name_candidate,
)
from wowswarm.config import ServerSettings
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

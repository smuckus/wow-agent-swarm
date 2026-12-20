import asyncio
import struct
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.flight import load_taxi_catalog, read_taxi_catalog
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.config import ServerSettings

FLIGHTMASTER = 0xF130000160000001


def string_table(values):
    strings = bytearray(b"\0")
    offsets = {}
    for value in values:
        offsets[value] = len(strings)
        strings.extend(value.encode() + b"\0")
    return bytes(strings), offsets


def pack_dbc(fields, rows, strings):
    return (
        struct.pack("<4s4I", b"WDBC", len(rows), fields, fields * 4, len(strings))
        + b"".join(rows)
        + strings
    )


def write_taxi_data(tmp_path):
    dbc = tmp_path / "mangosd/extracted-data/5875/dbc"
    dbc.mkdir(parents=True)
    strings, offsets = string_table(
        ["Stormwind, Elwynn", "Sentinel Hill, Westfall", "Lakeshire, Redridge", "Unknown"]
    )
    node_rows = []
    for node_id, map_id, x, y, z, name in (
        (10, 0, 0.0, 0.0, 0.0, "Stormwind, Elwynn"),
        (20, 0, 100.0, 0.0, 0.0, "Sentinel Hill, Westfall"),
        (30, 0, 200.0, 0.0, 0.0, "Lakeshire, Redridge"),
        (40, 0, 300.0, 0.0, 0.0, "Unknown"),
    ):
        node_rows.append(
            struct.pack(
                "<IIfff8I3I",
                node_id,
                map_id,
                x,
                y,
                z,
                offsets[name],
                *([0] * 10),
            )
        )
    (dbc / "TaxiNodes.dbc").write_bytes(pack_dbc(16, node_rows, strings))
    path_rows = [
        struct.pack("<IIII", 100, 10, 20, 110),
        struct.pack("<IIII", 101, 10, 40, 50),
    ]
    (dbc / "TaxiPath.dbc").write_bytes(pack_dbc(4, path_rows, b"\0"))
    node_path_rows = [
        struct.pack("<IIIIfffII", 1, 100, 0, 0, 0.0, 0.0, 0.0, 0, 0),
        struct.pack("<IIIIfffII", 2, 100, 1, 0, 50.0, 0.0, 0.0, 0, 0),
        struct.pack("<IIIIfffII", 3, 100, 2, 0, 100.0, 0.0, 0.0, 0, 0),
        struct.pack("<IIIIfffII", 4, 101, 0, 0, 0.0, 0.0, 0.0, 0, 0),
        struct.pack("<IIIIfffII", 5, 101, 1, 0, 300.0, 0.0, 0.0, 0, 0),
    ]
    (dbc / "TaxiPathNode.dbc").write_bytes(pack_dbc(9, node_path_rows, b"\0"))
    return dbc


def known_mask(*nodes):
    words = [0] * 8
    for node in nodes:
        index = node - 1
        words[index // 32] |= 1 << (index % 32)
    return words


def show_taxi_nodes():
    return wm.SMSG_SHOWTAXINODES(
        unknown1=1,
        guid=FLIGHTMASTER,
        nearest_node=10,
        nodes=known_mask(10, 20, 30),
    )


def flight_client(tmp_path):
    write_taxi_data(tmp_path)
    client = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player", {F.PLAYER_FIELD_COINAGE: 110})
    client.objects.objects[FLIGHTMASTER] = WorldObject(
        FLIGHTMASTER,
        "creature",
        {F.UNIT_NPC_FLAGS: 0x8, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(2, 0, 0),
        name="Dungar Longdrink",
    )
    client.conn = object()
    return client


def test_taxi_catalog_parses_nodes_and_route_lengths(tmp_path):
    dbc = write_taxi_data(tmp_path)
    catalog = read_taxi_catalog(
        dbc / "TaxiNodes.dbc", dbc / "TaxiPath.dbc", dbc / "TaxiPathNode.dbc"
    )
    assert catalog.nodes[10].name == "Stormwind, Elwynn"
    assert catalog.nodes[20].name == "Sentinel Hill, Westfall"
    route = catalog.routes_from[10][0]
    assert (route.path, route.source, route.destination, route.cost) == (100, 10, 20, 110)
    assert route.distance == 100.0 and route.estimated_seconds == 3
    assert load_taxi_catalog(str(tmp_path)).nodes[30].map_id == 0


def test_taxi_packets_round_trip_with_protocol_readers():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.guid_body(FLIGHTMASTER))
        reader.feed_eof()
        query = await wm.CMSG_TAXIQUERYAVAILABLENODES.read(reader, 0)
        assert query.guid == FLIGHTMASTER and reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.guid_body(FLIGHTMASTER))
        reader.feed_eof()
        status = await wm.CMSG_TAXINODE_STATUS_QUERY.read(reader, 0)
        assert status.guid == FLIGHTMASTER and reader.at_eof()

        reader = asyncio.StreamReader()
        reader.feed_data(packets.activate_taxi(FLIGHTMASTER, 10, 20))
        reader.feed_eof()
        flight = await wm.CMSG_ACTIVATETAXI.read(reader, 0)
        assert (flight.guid, flight.source_node, flight.destination_node) == (
            FLIGHTMASTER,
            10,
            20,
        )
        assert reader.at_eof()

    asyncio.run(scenario())


def test_flight_map_uses_server_mask_and_only_known_destinations(tmp_path):
    async def scenario():
        client = flight_client(tmp_path)
        assert client.nearby(5)[0]["is_flightmaster"] is True
        sent = []

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            packet = SimpleNamespace(name="SMSG_SHOWTAXINODES", message=show_taxi_nodes())
            assert predicate(packet)
            assert not predicate(
                SimpleNamespace(
                    name="SMSG_SHOWTAXINODES",
                    message=SimpleNamespace(guid=999),
                )
            )
            return packet

        client._request = request
        result = await client.flight_map(FLIGHTMASTER)
        assert sent == [(packets.CMSG_TAXIQUERYAVAILABLENODES, packets.guid_body(FLIGHTMASTER))]
        assert result["result"] == "opened" and result["current_node"] == 10
        assert [node["node"] for node in result["known_nodes"]] == [10, 20, 30]
        assert result["known_nodes"][1]["name"] == "Sentinel Hill, Westfall"
        assert result["destinations"] == [
            {
                "node": 20,
                "name": "Sentinel Hill, Westfall",
                "map_id": 0,
                "position": {"x": 100.0, "y": 0.0, "z": 0.0},
                "path": 100,
                "cost": 110,
                "estimated_seconds": 3,
            }
        ]
        assert client.flight["current_node"] == 10
        assert client.journal.query(["flight_map"])[-1]["destinations"] == result["destinations"]

    asyncio.run(scenario())


def test_flight_map_refreshes_after_a_new_taxi_node_is_learned(tmp_path):
    async def scenario():
        client = flight_client(tmp_path)
        replies = [
            SimpleNamespace(name="SMSG_NEW_TAXI_PATH", message=None),
            SimpleNamespace(name="SMSG_SHOWTAXINODES", message=show_taxi_nodes()),
        ]

        async def request(opcode, body, predicate, timeout):
            packet = replies.pop(0)
            if packet.name == "SMSG_NEW_TAXI_PATH":
                client._on_SMSG_NEW_TAXI_PATH(None)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.flight_map(FLIGHTMASTER)
        assert result["result"] == "opened" and not replies
        assert client.journal.query(["new_taxi_path"])[-1]["kind"] == "new_taxi_path"

    asyncio.run(scenario())


def test_fly_to_activates_a_known_route_and_waits_for_arrival(tmp_path):
    async def scenario():
        client = flight_client(tmp_path)

        async def map_request(opcode, body, predicate, timeout):
            packet = SimpleNamespace(name="SMSG_SHOWTAXINODES", message=show_taxi_nodes())
            assert predicate(packet)
            return packet

        client._request = map_request
        await client.flight_map(FLIGHTMASTER)
        sent = []

        async def activate(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            packet = SimpleNamespace(
                name="SMSG_ACTIVATETAXIREPLY",
                message=wm.SMSG_ACTIVATETAXIREPLY(wm.ActivateTaxiReply.OK),
            )
            assert predicate(packet)
            client.position = Position(100, 0, 0)
            client.journal.record("teleported", map=0, position=client.position.rounded())
            client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 0
            return packet

        client._request = activate
        result = await client.fly_to(FLIGHTMASTER, 20)
        assert sent == [(packets.CMSG_ACTIVATETAXI, packets.activate_taxi(FLIGHTMASTER, 10, 20))]
        assert result == {
            "result": "arrived",
            "flightmaster": "0xF130000160000001",
            "from_node": 10,
            "to_node": 20,
            "cost": 110,
            "money_spent": 110,
            "position": {"x": 100.0, "y": 0.0, "z": 0.0, "o": 0.0},
        }
        assert client.flight is None
        assert [
            event["kind"] for event in client.journal.query(["flight_started", "flight_arrived"])
        ] == [
            "flight_started",
            "flight_arrived",
        ]

    asyncio.run(scenario())


def test_fly_to_reports_unknown_routes_and_server_rejections(tmp_path):
    async def scenario():
        client = flight_client(tmp_path)
        client.flight = {
            "guid": FLIGHTMASTER,
            "current_node": 10,
            "destinations": [{"node": 20, "cost": 110, "estimated_seconds": 3}],
        }
        requests = []

        async def request(*args):
            requests.append(args)
            return SimpleNamespace(
                name="SMSG_ACTIVATETAXIREPLY",
                message=wm.SMSG_ACTIVATETAXIREPLY(wm.ActivateTaxiReply.NOT_ENOUGH_MONEY),
            )

        client._request = request
        assert (await client.fly_to(FLIGHTMASTER, 99))["reason"] == "route_not_available"
        assert requests == []

        rejected = await client.fly_to(FLIGHTMASTER, 20)
        assert rejected == {
            "result": "failed",
            "reason": "not_enough_money",
            "flightmaster": "0xF130000160000001",
            "destination_node": 20,
        }
        client.flight = None
        assert (await client.fly_to(FLIGHTMASTER, 20))["reason"] == "flight_map_not_open"
        client.objects.get(FLIGHTMASTER).position = Position(6, 0, 0)
        assert (await client.flight_map(FLIGHTMASTER))["reason"] == "flightmaster_out_of_range"

    asyncio.run(scenario())


def test_taxi_node_status_is_journaled(tmp_path):
    client = flight_client(tmp_path)
    client._on_SMSG_TAXINODE_STATUS(SimpleNamespace(guid=FLIGHTMASTER, taxi_mask_node_known=True))
    assert client.journal.query(["taxi_node_status"])[-1] == {
        "t": client.journal.events[-1]["t"],
        "kind": "taxi_node_status",
        "journal_id": client.journal.id,
        "sequence": 1,
        "state_version": 1,
        "event_source": "client",
        "flightmaster": "0xF130000160000001",
        "known": True,
    }

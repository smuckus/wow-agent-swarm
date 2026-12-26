import asyncio
import struct
from types import SimpleNamespace

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import Position, WorldObject
from wowswarm.client.portals import load_area_trigger_catalog, read_area_trigger_catalog
from wowswarm.config import ServerSettings


def pack_area_triggers(rows):
    body = b"".join(struct.pack("<IIffffffff", *row) for row in rows)
    return struct.pack("<4s4I", b"WDBC", len(rows), 10, 40, 0) + body


def write_area_trigger_data(root):
    dbc = root / "mangosd/extracted-data/5875/dbc"
    dbc.mkdir(parents=True)
    path = dbc / "AreaTrigger.dbc"
    path.write_bytes(
        pack_area_triggers(
            [
                (78, 0, -11208.5, 1685.34, 25.76, 7.0, 0.0, 0.0, 0.0, 0.0),
                (101, 0, 0.0, 0.0, 0.0, 0.0, 10.0, 4.0, 6.0, 0.0),
                (119, 36, -14.36, -393.38, 64.56, 6.0, 0.0, 0.0, 0.0, 0.0),
            ]
        )
    )
    return dbc


def portal_client(tmp_path, *, map_id=0, x=0.0, y=0.0, z=0.0):
    write_area_trigger_data(tmp_path)
    client = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    client._portal_art = {78: (-11208.5, 1685.34, 25.76)}
    client._visible_portals = {78}
    client.guid = 1
    client.map_id = map_id
    client.position = Position(x, y, z)
    client.conn = SimpleNamespace(send=lambda *args: None, drain=lambda: asyncio.sleep(0))
    return client


def test_area_trigger_catalog_and_volume_geometry(tmp_path):
    dbc = write_area_trigger_data(tmp_path)
    triggers = read_area_trigger_catalog(dbc / "AreaTrigger.dbc")
    assert set(triggers) == {78, 101, 119}
    assert load_area_trigger_catalog(str(tmp_path)) == triggers

    circle = triggers[78]
    assert circle.contains(0, -11208.5, 1685.34, 25.76)
    assert circle.contains(0, -11208.5 + 6.9, 1685.34, 25.76)
    assert not circle.contains(0, -11208.5 + 7.1, 1685.34, 25.76)
    assert not circle.contains(36, -11208.5, 1685.34, 25.76)
    assert circle.distance_to(0, -11208.5 + 9.0, 1685.34, 25.76) == pytest.approx(2.0)

    box = triggers[101]
    assert box.contains(0, 4.9, 1.9, 2.9)
    assert not box.contains(0, 5.1, 0.0, 0.0)
    assert not box.contains(0, 0.0, 2.1, 0.0)
    assert not box.contains(0, 0.0, 0.0, 3.1)
    assert box.distance_to(0, 6.0, 0.0, 0.0) == 1.0


def test_nearby_area_triggers_is_local_and_includes_inside_state(tmp_path):
    client = portal_client(tmp_path, map_id=0, x=-11208.5, y=1685.34, z=25.76)
    nearby = client.nearby_area_triggers(radius=20.0)
    assert [row["trigger"] for row in nearby] == [78]
    assert nearby[0]["inside"] is True
    assert nearby[0]["shape"] == "circle"
    assert nearby[0]["radius"] == 7.0

    client.position = Position(-11180.0, 1685.34, 25.76)
    assert client.nearby_area_triggers(radius=20.0) == []
    assert [row["trigger"] for row in client.nearby_area_triggers(radius=30.0)] == [78]


def test_area_trigger_sync_sends_once_per_entry_and_rearms_after_leaving(tmp_path):
    client = portal_client(tmp_path, map_id=0, x=-11225.0, y=1685.34, z=25.76)
    sent = []
    client.conn = SimpleNamespace(
        send=lambda opcode, body=b"": sent.append((opcode, body)),
        drain=lambda: asyncio.sleep(0),
    )

    client._sync_area_triggers()
    client.position = Position(-11208.5, 1685.34, 25.76)
    client._sync_area_triggers()
    client.position = Position(-11205.0, 1685.34, 25.76)
    client._sync_area_triggers()
    client.position = Position(-11225.0, 1685.34, 25.76)
    client._sync_area_triggers()
    client.position = Position(-11208.5, 1685.34, 25.76)
    client._sync_area_triggers()

    assert sent == [
        (packets.CMSG_AREATRIGGER, packets.area_trigger(78)),
        (packets.CMSG_AREATRIGGER, packets.area_trigger(78)),
    ]
    entered = client.journal.query(["area_trigger_entered"])
    assert [event["trigger"] for event in entered] == [78, 78]


def test_area_trigger_sync_primes_without_sending_when_starting_inside(tmp_path):
    client = portal_client(tmp_path, map_id=0, x=-11208.5, y=1685.34, z=25.76)
    sent = []
    client.conn = SimpleNamespace(
        send=lambda opcode, body=b"": sent.append((opcode, body)),
        drain=lambda: asyncio.sleep(0),
    )

    client._sync_area_triggers(reset=True)

    assert sent == []
    assert client.journal.query(["area_trigger_entered"]) == []


def test_automatic_area_trigger_records_the_server_map_transition(tmp_path):
    client = portal_client(tmp_path, map_id=0, x=-11225.0, y=1685.34, z=25.76)
    client.conn = SimpleNamespace(send=lambda *args, **kwargs: None, drain=lambda: asyncio.sleep(0))
    client._sync_area_triggers()
    client.position = Position(-11208.5, 1685.34, 25.76)
    client._sync_area_triggers()

    client._on_SMSG_NEW_WORLD(
        SimpleNamespace(
            map=SimpleNamespace(value=36),
            position=SimpleNamespace(x=-14.57, y=-385.48, z=62.46),
            orientation=1.57,
        )
    )

    event = client.journal.query(["portal_traversed"])[-1]
    assert event["trigger"] == 78
    assert event["from_map"] == 0 and event["to_map"] == 36
    assert event["to_map"] == client.map_id
    assert client.journal.query(["area_trigger_entered"])[-1]["trigger"] == 78


def test_move_to_sends_area_trigger_after_entering_its_volume(tmp_path):
    async def scenario():
        client = portal_client(tmp_path, map_id=0, x=-11225.0, y=1685.34, z=25.76)
        client.run_speed = 100.0
        sent = []
        client.conn = SimpleNamespace(
            send=lambda opcode, body=b"": sent.append((opcode, body)),
            drain=lambda: asyncio.sleep(0),
        )

        result = await client.move_to(-11208.5, 1685.34, 25.76, pathfind=False)

        assert result["result"] == "arrived", result
        assert sent.count((packets.CMSG_AREATRIGGER, packets.area_trigger(78))) == 1

    asyncio.run(scenario())


def test_enter_area_trigger_reports_requirement_denial(tmp_path):
    async def scenario():
        client = portal_client(tmp_path, map_id=0, x=-11208.5, y=1685.34, z=25.76)
        requests = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            requests.append((opcode, body))
            assert opcode == packets.CMSG_AREATRIGGER
            assert body == packets.area_trigger(78)
            packet = SimpleNamespace(
                name="SMSG_AREA_TRIGGER_MESSAGE",
                message=SimpleNamespace(message="You must be at least level 10 to enter."),
            )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.enter_area_trigger(78)
        assert result == {
            "result": "denied",
            "reason": "requirement_not_met",
            "trigger": 78,
            "from_map": 0,
            "position": {"x": -11208.5, "y": 1685.34, "z": 25.76, "o": 0.0},
            "message": "You must be at least level 10 to enter.",
        }
        assert requests == [(packets.CMSG_AREATRIGGER, packets.area_trigger(78))]
        assert client.map_id == 0
        assert client.journal.query(["area_trigger_used"])[-1]["trigger"] == 78
        denied = client.journal.query(["area_trigger_denied"])[-1]
        assert denied["trigger"] == 78 and "level 10" in denied["message"]

    asyncio.run(scenario())


def test_enter_area_trigger_observes_map_transition_and_journals_it(tmp_path):
    async def scenario():
        client = portal_client(tmp_path, map_id=0, x=-11208.5, y=1685.34, z=25.76)
        sent = []
        client.conn = SimpleNamespace(
            send=lambda opcode, body=b"": sent.append((opcode, body)),
            drain=lambda: asyncio.sleep(0),
        )

        async def request(opcode, body, predicate, timeout):
            del timeout
            assert opcode == packets.CMSG_AREATRIGGER and body == packets.area_trigger(78)
            client._on_SMSG_NEW_WORLD(
                SimpleNamespace(
                    map=SimpleNamespace(value=36),
                    position=SimpleNamespace(x=-14.57, y=-385.48, z=62.46),
                    orientation=1.57,
                )
            )
            client.objects.objects[client.guid] = WorldObject(client.guid, "player", {})
            packet = SimpleNamespace(name="SMSG_NEW_WORLD", message=None)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.enter_area_trigger(78)
        assert result["result"] == "traversed"
        assert result["trigger"] == 78
        assert result["from_map"] == 0 and result["to_map"] == 36
        assert result["position"] == {"x": -14.57, "y": -385.48, "z": 62.46, "o": 1.57}
        assert sent == [(packets.MSG_MOVE_WORLDPORT_ACK, b"")]
        event = client.journal.query(["portal_traversed"])[-1]
        assert event["trigger"] == 78
        assert event["from_map"] == 0 and event["to_map"] == 36
        assert event["position"] == result["position"]

    asyncio.run(scenario())


def test_enter_area_trigger_rejects_invalid_unknown_and_distant_triggers(tmp_path):
    async def scenario():
        client = portal_client(tmp_path, map_id=0, x=0.0, y=0.0, z=0.0)

        async def unexpected_request(*args):
            raise AssertionError("should not send CMSG_AREATRIGGER")

        client._request = unexpected_request
        assert (await client.enter_area_trigger(True))["reason"] == "invalid_trigger"
        assert (await client.enter_area_trigger(9999))["reason"] == "unknown_trigger"
        assert (await client.enter_area_trigger(78))["reason"] == "not_inside_trigger"
        client.map_id = 36
        client.position = Position(-14.36, -393.38, 64.56)
        assert (await client.enter_area_trigger(78))["reason"] == "not_inside_trigger"

    asyncio.run(scenario())


def test_area_trigger_message_is_journaled_and_exposed(tmp_path):
    client = portal_client(tmp_path, map_id=0, x=-11208.5, y=1685.34, z=25.76)
    client._on_SMSG_AREA_TRIGGER_MESSAGE(
        SimpleNamespace(message="You must be at least level 10 to enter.")
    )
    assert client.last_area_trigger_message == {
        "message": "You must be at least level 10 to enter.",
        "map_id": 0,
        "position": {"x": -11208.5, "y": 1685.34, "z": 25.76, "o": 0.0},
    }
    assert client.journal.query(["area_trigger_message"])[-1]["message"].startswith(
        "You must be at least level 10"
    )


def test_area_trigger_packet_round_trips_through_the_protocol_reader():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.area_trigger(78))
        reader.feed_eof()
        message = await wm.CMSG_AREATRIGGER.read(reader, 0)
        assert message.trigger_id == 78
        assert reader.at_eof()

    asyncio.run(scenario())

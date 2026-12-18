import asyncio
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import UNIT_NPC_FLAG_INNKEEPER, F, Position, WorldObject
from wowswarm.config import ServerSettings

INNKEEPER = 0xF13000039D01385F


def binding_client():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(0, 0, 0)
    innkeeper = WorldObject(
        INNKEEPER,
        "creature",
        {
            F.UNIT_NPC_FLAGS: UNIT_NPC_FLAG_INNKEEPER,
            F.UNIT_HEALTH: 100,
            F.UNIT_MAXHEALTH: 100,
        },
        position=Position(2, 0, 0),
        name="Innkeeper",
    )
    client.objects.objects[INNKEEPER] = innkeeper
    client.conn = object()
    return client, innkeeper


def bindpoint():
    return SimpleNamespace(
        position=SimpleNamespace(x=-9461.2, y=16.19, z=56.96),
        map=wm.Map.EASTERN_KINGDOMS,
        area=wm.Area.GOLDSHIRE,
    )


def test_binder_packet_round_trips_with_protocol_reader():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.guid_body(INNKEEPER))
        reader.feed_eof()
        bind = await wm.CMSG_BINDER_ACTIVATE.read(reader, 0)
        assert bind.guid == INNKEEPER and reader.at_eof()

    asyncio.run(scenario())


def test_bind_packets_update_home_and_mark_the_innkeeper():
    client, _ = binding_client()
    assert client.nearby(5)[0]["is_innkeeper"] is True

    client._on_SMSG_BINDPOINTUPDATE(bindpoint())
    assert client.home == {
        "map": "eastern_kingdoms",
        "map_id": 0,
        "area": "goldshire",
        "area_id": wm.Area.GOLDSHIRE.value,
        "position": {"x": -9461.2, "y": 16.19, "z": 56.96},
    }

    client._on_SMSG_PLAYERBOUND(SimpleNamespace(guid=INNKEEPER, area=wm.Area.GOLDSHIRE))
    assert client.home["binder"] == "0xF13000039D01385F"
    assert client.home["area"] == "goldshire"
    assert [event["kind"] for event in client.journal.query(["bindpoint", "player_bound"])] == [
        "bindpoint",
        "player_bound",
    ]


def test_bind_home_sends_the_binder_request_and_returns_confirmed_home():
    async def scenario():
        client, _ = binding_client()
        sent = []

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            client._on_SMSG_BINDPOINTUPDATE(bindpoint())
            packet = SimpleNamespace(
                name="SMSG_PLAYERBOUND",
                message=SimpleNamespace(guid=INNKEEPER, area=wm.Area.GOLDSHIRE),
            )
            client._on_SMSG_PLAYERBOUND(packet.message)
            assert predicate(packet)
            assert not predicate(
                SimpleNamespace(
                    name="SMSG_PLAYERBOUND",
                    message=SimpleNamespace(guid=999, area=wm.Area.GOLDSHIRE),
                )
            )
            return packet

        client._request = request
        result = await client.bind_home(INNKEEPER)

        assert sent == [(packets.CMSG_BINDER_ACTIVATE, packets.guid_body(INNKEEPER))]
        assert result == {
            "result": "bound",
            "map": "eastern_kingdoms",
            "map_id": 0,
            "area": "goldshire",
            "area_id": wm.Area.GOLDSHIRE.value,
            "position": {"x": -9461.2, "y": 16.19, "z": 56.96},
            "binder": "0xF13000039D01385F",
        }
        assert [
            event["kind"]
            for event in client.journal.query(["bindpoint", "player_bound", "home_bound"])
        ] == ["bindpoint", "player_bound", "home_bound"]

    asyncio.run(scenario())


def test_bind_home_validates_the_innkeeper_and_preserves_home_on_timeout():
    async def scenario():
        client, innkeeper = binding_client()
        requests = []

        async def request(*args):
            requests.append(args)
            raise TimeoutError

        client._request = request
        missing = await client.bind_home(999)
        assert missing == {
            "result": "failed",
            "reason": "innkeeper_not_visible",
            "innkeeper": "0x00000000000003E7",
        }
        innkeeper.fields[F.UNIT_NPC_FLAGS] = 4
        assert (await client.bind_home(INNKEEPER))["reason"] == "innkeeper_not_visible"
        innkeeper.fields[F.UNIT_NPC_FLAGS] = UNIT_NPC_FLAG_INNKEEPER
        innkeeper.fields[F.UNIT_HEALTH] = 0
        assert (await client.bind_home(INNKEEPER))["reason"] == "innkeeper_not_visible"
        innkeeper.fields[F.UNIT_HEALTH] = 100
        innkeeper.position = Position(6, 0, 0)
        assert (await client.bind_home(INNKEEPER))["reason"] == "innkeeper_out_of_range"
        innkeeper.position = Position(2, 0, 0)
        client.conn = None
        assert (await client.bind_home(INNKEEPER))["reason"] == "not_connected"
        assert requests == []

        client.conn = object()
        previous = {"area": "northshire_valley"}
        client.home = previous
        assert await client.bind_home(INNKEEPER) == {
            "result": "failed",
            "reason": "timeout",
            "innkeeper": "0xF13000039D01385F",
        }
        assert client.home == previous

    asyncio.run(scenario())

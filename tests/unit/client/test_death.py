import asyncio
import struct
import time
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import PLAYER_FLAGS_GHOST, F, Position, WorldObject
from wowswarm.client.world import Packet
from wowswarm.config import ServerSettings


def dead_client():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player", {F.UNIT_HEALTH: 0, F.UNIT_MAXHEALTH: 51})
    return client


class Connection:
    def __init__(self):
        self.sent = []

    def send(self, opcode, body):
        self.sent.append((opcode, body))

    async def drain(self):
        pass


def test_release_spirit_sends_repop_when_dead():
    async def scenario():
        client = dead_client()
        connection = Connection()
        client.conn = connection

        assert await client.release_spirit() == {"result": "sent"}
        assert connection.sent == [(packets.CMSG_REPOP_REQUEST, b"")]
        assert client.journal.query(["spirit_released"])
        client.objects.get(1).fields[F.UNIT_HEALTH] = 10
        assert await client.release_spirit() == {"result": "alive"}
        assert len(connection.sent) == 1

    asyncio.run(scenario())


def test_ghost_player_flag_counts_as_dead_with_positive_health():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        {F.UNIT_HEALTH: 1, F.UNIT_MAXHEALTH: 51, F.PLAYER_FLAGS: PLAYER_FLAGS_GHOST},
    )
    assert client.dead is True


def test_becoming_a_ghost_requests_the_corpse_marker_once_and_clears_on_resurrection():
    client = dead_client()
    client.conn = Connection()
    client.map_id = 1

    def values(**fields):
        return SimpleNamespace(
            objects=[
                SimpleNamespace(
                    update_type=wm.UpdateType.VALUES,
                    guid1=1,
                    mask1=SimpleNamespace(
                        fields={getattr(F, name): value for name, value in fields.items()}
                    ),
                )
            ]
        )

    client._on_SMSG_UPDATE_OBJECT(values(PLAYER_FLAGS=PLAYER_FLAGS_GHOST))
    client._on_SMSG_UPDATE_OBJECT(values(PLAYER_FLAGS=PLAYER_FLAGS_GHOST))
    assert client.conn.sent == [(packets.MSG_CORPSE_QUERY, b"")]
    assert [event["kind"] for event in client.journal.query(["corpse_query_requested"])] == [
        "corpse_query_requested"
    ]

    client._on_MSG_CORPSE_QUERY_Server(
        SimpleNamespace(
            result=wm.CorpseQueryResult.FOUND,
            map=SimpleNamespace(value=1),
            position=SimpleNamespace(x=10.0, y=20.0, z=30.0),
            corpse_map=SimpleNamespace(value=1),
        )
    )
    assert client.corpse_summary()["distance_yards"] == 37.4

    client._on_SMSG_UPDATE_OBJECT(values(PLAYER_FLAGS=0, UNIT_HEALTH=20))
    assert client.corpse_summary() is None


def test_corpse_query_returns_the_received_corpse_position():
    async def scenario():
        client = dead_client()
        client.conn = Connection()
        client.map_id = 1
        received = SimpleNamespace(
            result=wm.CorpseQueryResult.FOUND,
            map=SimpleNamespace(value=1),
            position=SimpleNamespace(x=10.0, y=20.0, z=30.0),
            corpse_map=SimpleNamespace(value=1),
        )

        async def game_request(action, opcode, body, predicate):
            assert action == "corpse_query" and opcode == packets.MSG_CORPSE_QUERY and body == b""
            client._on_MSG_CORPSE_QUERY_Server(received)
            return Packet(opcode, b"")

        client._game_request = game_request
        assert await client.corpse_query() == {
            "result": "found",
            "map": 1,
            "x": 10.0,
            "y": 20.0,
            "z": 30.0,
            "corpse_map": 1,
            "distance_yards": 37.4,
        }

    asyncio.run(scenario())


def test_reclaim_corpse_sends_self_guid_and_waits_for_ghost_flag_to_clear():
    async def scenario():
        client = dead_client()
        connection = Connection()
        client.conn = connection
        player = client.objects.get(1)
        player.fields[F.UNIT_HEALTH] = 1
        player.fields[F.PLAYER_FLAGS] = PLAYER_FLAGS_GHOST

        async def wait_until(condition, timeout=10.0):
            assert condition() is False
            player.fields[F.PLAYER_FLAGS] = 0
            player.fields[F.UNIT_HEALTH] = 20
            return condition()

        client.wait_until = wait_until
        assert await client.reclaim_corpse() == {"result": "resurrected", "source": "corpse"}
        assert connection.sent == [(packets.CMSG_RECLAIM_CORPSE, struct.pack("<Q", 1))]
        assert client.journal.query(["resurrected"])[-1]["source"] == "corpse"

    asyncio.run(scenario())


def test_reclaim_corpse_honors_the_server_reclaim_delay():
    async def scenario():
        client = dead_client()
        client.conn = Connection()
        player = client.objects.get(1)
        player.fields[F.UNIT_HEALTH] = 1
        player.fields[F.PLAYER_FLAGS] = PLAYER_FLAGS_GHOST
        client._on_SMSG_CORPSE_RECLAIM_DELAY(wm.SMSG_CORPSE_RECLAIM_DELAY(delay=40))

        async def wait_until(condition, timeout=10.0):
            assert condition() is False
            player.fields[F.PLAYER_FLAGS] = 0
            player.fields[F.UNIT_HEALTH] = 20
            return condition()

        client.wait_until = wait_until
        started = time.monotonic()
        result = await client.reclaim_corpse()
        assert result["result"] == "resurrected"
        assert time.monotonic() - started >= 0.03
        assert client.journal.query(["corpse_reclaim_delay"])[-1]["delay"] == 40

    asyncio.run(scenario())


def test_spirit_heal_waits_for_the_ghost_flag_to_clear():
    async def scenario():
        client = dead_client()
        connection = Connection()
        client.conn = connection
        player = client.objects.get(1)
        player.fields[F.UNIT_HEALTH] = 1
        player.fields[F.PLAYER_FLAGS] = PLAYER_FLAGS_GHOST
        client.objects.objects[2] = WorldObject(2, "creature", name="Spirit Healer")

        async def wait_until(condition, timeout=10.0):
            assert condition() is False
            player.fields[F.PLAYER_FLAGS] = 0
            player.fields[F.UNIT_HEALTH] = 20
            return condition()

        client.wait_until = wait_until
        assert await client.spirit_heal(2) == {
            "result": "resurrected",
            "source": "spirit_healer",
        }
        assert connection.sent == [
            (
                packets.CMSG_SPIRIT_HEALER_ACTIVATE,
                struct.pack("<Q", 2),
            )
        ]
        assert (await client.spirit_heal(999))["reason"] == "not_visible"

    asyncio.run(scenario())

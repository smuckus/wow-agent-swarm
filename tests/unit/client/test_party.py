import asyncio
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.party import SAY_RANGE, PartyMemberStats
from wowswarm.client.world import parse_body
from wowswarm.config import ServerSettings


class FakeConnection:
    def __init__(self):
        self.sent = []

    def send(self, opcode, body=b""):
        self.sent.append((opcode, body))

    async def drain(self):
        pass


def player_client(*players):
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player", name="Me")
    for guid, name, x in players:
        client.objects.objects[guid] = WorldObject(
            guid, "player", position=Position(x, 0, 0), name=name
        )
    client.conn = FakeConnection()
    return client


def test_invites_use_an_observed_player_guid_and_enforce_say_range():
    async def scenario():
        client = player_client((2, "Near", 10), (3, "Far", SAY_RANGE + 1))
        client.objects.objects[20] = WorldObject(20, "creature", position=Position(2, 0, 0))

        assert (await client.invite(999))["reason"] == "not_visible"
        assert (await client.invite(20))["reason"] == "not_player"
        assert (await client.invite(3))["reason"] == "out_of_say_range"
        assert client.conn.sent == []

        requests = []

        async def request(opcode, body, predicate, timeout):
            requests.append((opcode, body))
            packet = SimpleNamespace(
                name="SMSG_PARTY_COMMAND_RESULT",
                message=SimpleNamespace(
                    operation=wm.PartyOperation.INVITE,
                    member="Near",
                    result=wm.PartyResult.SUCCESS,
                ),
            )
            assert predicate(packet)
            return packet

        client._request = request
        assert await client.invite(2) == {
            "result": "invited",
            "target": "0x0000000000000002",
            "name": "Near",
        }
        assert requests == [(packets.CMSG_GROUP_INVITE, packets.cstring("Near"))]

    asyncio.run(scenario())


def test_remote_invites_are_declined_without_reaching_the_journal():
    client = player_client((2, "Near", 10), (3, "Far", SAY_RANGE + 1))
    client._on_SMSG_GROUP_INVITE(SimpleNamespace(name="Far"))
    assert client.conn.sent == [(0x073, b"")]
    assert client.journal.query(["party_invite"]) == []

    client._on_SMSG_GROUP_INVITE(SimpleNamespace(name="Near"))
    assert len(client.conn.sent) == 1
    assert client.party["invitation"] == {
        "inviter": "0x0000000000000002",
        "name": "Near",
        "distance": 10.0,
    }
    assert client.journal.query(["party_invite"])[-1]["name"] == "Near"


def test_vanilla_party_stats_layout_keeps_the_smaller_zone_and_signed_position():
    # Captured SMSG_PARTY_MEMBER_STATS_FULL from VMaNGOS for a level-one human
    # warrior at Northshire: zone u16, signed position x/y, and a u32 aura mask.
    body = bytes.fromhex(
        "038d01ffff1f00013c003c00010000e803010009000bdd7cff010000009909"
        "00000000000000000000000000000000000000000000000000000000"
    )
    packet = asyncio.run(parse_body(0x2F2, body))
    assert packet.error is None
    assert isinstance(packet.message, PartyMemberStats)
    stats = packet.message.values
    assert stats["area"] == wm.Area.NORTHSHIRE_VALLEY
    assert (stats["position_x"], stats["position_y"]) == (-8949, -132)
    assert stats["current_health"] == 60 and stats["max_health"] == 60
    assert stats["auras"] == {"mask": 1, "spells": [2457]}


def test_party_observations_are_limited_to_currently_visible_members():
    client = player_client((2, "Visible", 5))
    client.objects.objects[2].fields.update({F.UNIT_HEALTH: 90, F.UNIT_MAXHEALTH: 100})
    client._on_SMSG_GROUP_LIST(
        wm.SMSG_GROUP_LIST(
            wm.GroupType.NORMAL,
            0,
            [
                wm.GroupListMember("Me", 1, True, 0),
                wm.GroupListMember("Visible", 2, True, 0),
                wm.GroupListMember("Remote", 3, True, 0),
            ],
            1,
        )
    )
    client._on_SMSG_PARTY_MEMBER_STATS(
        SimpleNamespace(
            guid=2,
            current_health=90,
            max_health=100,
            area=wm.Area.ELWYNN_FOREST,
        )
    )
    before = len(client.journal.events)
    client._on_SMSG_PARTY_MEMBER_STATS(
        SimpleNamespace(guid=3, current_health=1, area=wm.Area.THE_BARRENS)
    )
    assert len(client.journal.events) == before
    assert client._discarded_party_member_updates == 1

    visible, remote = client.party["members"][1:]
    assert visible["visible"] is True
    assert visible["position"]["x"] == 5
    assert visible["health"] == 90 and visible["zone"] == "elwynn_forest"
    assert remote["visible"] is False
    assert not {"position", "health", "zone"} & remote.keys()

    client._forget(2)
    visible = client.party["members"][1]
    assert visible["visible"] is False
    assert not {"position", "health", "zone"} & visible.keys()


def test_raid_targets_for_remote_units_are_dropped():
    client = player_client()
    visible = WorldObject(20, "player", position=Position(5, 0, 0), name="Visible")
    client.objects.objects[20] = visible
    client._on_MSG_RAID_TARGET_UPDATE_Server(
        wm.MSG_RAID_TARGET_UPDATE_Server(
            wm.RaidTargetUpdateType.FULL,
            [
                wm.RaidTargetUpdate(wm.RaidTargetIndex.UNKNOWN1, 20),
                wm.RaidTargetUpdate(wm.RaidTargetIndex.UNKNOWN2, 99),
            ],
        )
    )
    assert client.raid_targets == [{"guid": "0x0000000000000014", "icon": 1, "name": "Visible"}]
    assert client._discarded_raid_targets == 1
    assert client.journal.query(["raid_targets"])[-1]["targets"] == client.raid_targets

    before = len(client.journal.events)
    client._on_MSG_RAID_TARGET_UPDATE_Server(
        wm.MSG_RAID_TARGET_UPDATE_Server(
            wm.RaidTargetUpdateType.PARTIAL,
            raid_target=wm.RaidTargetUpdate(wm.RaidTargetIndex.UNKNOWN3, 99),
        )
    )
    assert len(client.journal.events) == before
    assert client._discarded_raid_targets == 2

    client._forget(20)
    visible = client.raid_targets
    assert visible == []


def test_accept_and_decline_only_use_a_received_nearby_invitation():
    async def scenario():
        client = player_client((2, "Near", 5))
        assert (await client.accept_invite())["reason"] == "no_invitation"
        assert (await client.decline_invite())["reason"] == "no_invitation"

        client._on_SMSG_GROUP_INVITE(SimpleNamespace(name="Near"))
        seen = {}

        async def request(opcode, body, predicate, timeout):
            seen.update(opcode=opcode, body=body)
            packet = SimpleNamespace(
                name="SMSG_GROUP_LIST",
                message=wm.SMSG_GROUP_LIST(
                    wm.GroupType.NORMAL,
                    0,
                    [],
                    1,
                ),
            )
            assert predicate(packet)
            return packet

        client._request = request
        assert await client.accept_invite() == {"result": "joined"}
        assert seen == {"opcode": 0x072, "body": b""}
        assert client.party["invitation"] is None

        client._on_SMSG_GROUP_INVITE(SimpleNamespace(name="Near"))
        assert await client.decline_invite() == {"result": "declined"}
        assert client.conn.sent[-1] == (0x073, b"")
        assert client.party["invitation"] is None

    asyncio.run(scenario())

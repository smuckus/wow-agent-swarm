import asyncio
import struct
from types import SimpleNamespace

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.loot import LootResponse
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.world import parse_body
from wowswarm.config import ServerSettings


def test_cast_packet_round_trips_with_the_protocol_reader():
    async def scenario():
        for guid in [None, 0xF130000006000001]:
            reader = asyncio.StreamReader()
            reader.feed_data(packets.cast_spell(133, guid))
            reader.feed_eof()
            cast = await wm.CMSG_CAST_SPELL.read(reader, 0)
            assert cast.spell == 133 and cast.targets.unit_target == guid
            assert reader.at_eof()

    asyncio.run(scenario())


def test_loot_parser_preserves_multiple_items_and_signed_random_property():
    body = struct.pack("<QBIB", 123, 1, 7, 2)
    body += struct.pack("<BIIIIiB", 0, 117, 2, 100, 0, -7, 0)
    body += struct.pack("<BIIIIiB", 1, 118, 1, 101, 2, 8, 1)
    packet = asyncio.run(parse_body(0x160, body))
    assert packet.error is None
    assert packet.message.gold == 7
    first, second = packet.message.items
    assert (first.item, first.count, first.random_property) == (117, 2, -7)
    assert (second.slot, second.item, second.slot_type) == (1, 118, 1)


def test_loot_error_packet_ends_after_the_error_byte():
    packet = asyncio.run(parse_body(0x160, struct.pack("<QBB", 123, 0, 4)))
    assert packet.error is None
    assert packet.message.loot_error == 4
    assert packet.message.items == []


@pytest.mark.parametrize(
    "body", [b"", struct.pack("<QBIB", 1, 1, 0, 1), struct.pack("<QBB", 1, 0, 4) + b"junk"]
)
def test_bad_loot_packets_are_recorded_as_parse_errors(body):
    packet = asyncio.run(parse_body(0x160, body))
    assert packet.error and packet.body == body


def client_with_unit():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[2] = WorldObject(2, "creature", {F.UNIT_HEALTH: 10})
    return client


def test_spell_launch_journals_misses_and_learned_spells():
    client = client_with_unit()
    client._on_SMSG_LEARNED_SPELL(wm.SMSG_LEARNED_SPELL(id=133))
    client._on_SMSG_SPELL_GO(
        SimpleNamespace(
            caster=1,
            spell=133,
            hits=[],
            misses=[SimpleNamespace(target=2, miss_info=wm.SpellMissInfo.RESIST)],
        )
    )
    assert client.spells == {133}
    assert client.journal.query(["spell_launched"])[0]["misses"] == [
        {"target": "0x0000000000000002", "reason": "resist"}
    ]


def test_loot_window_tracks_removal_money_and_release():
    client = client_with_unit()
    body = struct.pack("<QBIB", 2, 1, 9, 1) + struct.pack("<BIIIIiB", 0, 117, 2, 100, 0, 0, 0)
    client._on_SMSG_LOOT_RESPONSE(LootResponse.unpack(body))
    client._on_SMSG_LOOT_CLEAR_MONEY(None)
    client._on_SMSG_LOOT_REMOVED(wm.SMSG_LOOT_REMOVED(slot=0))
    assert client.loot_window == {"guid": 2, "gold": 0, "items": []}
    client._on_SMSG_LOOT_RELEASE_RESPONSE(wm.SMSG_LOOT_RELEASE_RESPONSE(guid=2, unknown1=1))
    assert client.loot_window is None


def test_immediate_reply_is_not_lost_during_drain():
    async def scenario():
        client = client_with_unit()
        client._tasks = [object()]  # world reader already running

        class Connection:
            def send(self, opcode, body):
                pass

            async def drain(self):
                # A fast server can answer before drain finishes.
                for predicate, future in list(client._waiters):
                    packet = SimpleNamespace(name="reply")
                    if predicate(packet):
                        future.set_result(packet)
                        client._waiters.remove((predicate, future))

        client.conn = Connection()
        result = await client._request(1, b"", lambda p: p.name == "reply", timeout=0.01)
        assert result.name == "reply"

    asyncio.run(scenario())


def test_melee_hit_flags_can_be_combined_and_keep_all_damage_fields():
    body = struct.pack("<I", 0x702) + packets.pack_guid(1) + packets.pack_guid(2)
    body += struct.pack("<IBIfIII", 7, 1, 1, 7.0, 7, 2, 3)
    body += struct.pack("<IIII", 1, 0, 0, 4)
    p = asyncio.run(parse_body(0x14A, body))
    assert p.error is None
    assert (p.message.hit_info, p.message.total_damage, p.message.blocked_amount) == (0x702, 7, 4)
    assert p.message.damages[0].absorb == 2 and p.message.damages[0].resist == 3
    assert asyncio.run(parse_body(0x14A, body[:-1])).error is not None


def test_spell_damage_keeps_combined_hit_flags():
    body = packets.pack_guid(2) + packets.pack_guid(1)
    body += struct.pack("<IIBIIBBIIB", 133, 20, 2, 3, 4, 0, 0, 0, 0x102, 0)
    p = asyncio.run(parse_body(0x250, body))
    assert p.error is None
    assert (p.message.spell, p.message.damage, p.message.hit_info) == (133, 20, 0x102)


def test_timed_out_or_cancelled_requests_remove_their_waiters():
    async def scenario():
        client = client_with_unit()
        client._tasks = [object()]

        class Connection:
            def send(self, opcode, body):
                pass

            async def drain(self):
                pass

        client.conn = Connection()
        with pytest.raises(TimeoutError):
            await client._request(1, b"", lambda p: True, timeout=0.001)
        assert client._waiters == []
        task = asyncio.create_task(client._request(1, b"", lambda p: True))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._waiters == []

    asyncio.run(scenario())


@pytest.mark.parametrize("status,reason", [(0, None), (2, wm.CastFailureReason.BAD_TARGETS)])
def test_cast_results_read_the_failure_reason_only_on_failure(status, reason):
    body = struct.pack("<IB", 133, status)
    if reason is not None:
        body += bytes([reason.value])
    p = asyncio.run(parse_body(0x130, body))
    assert p.error is None
    assert p.message.reason == reason
    assert p.message.result.value == status


def test_unknown_spells_are_rejected_using_the_received_spellbook():
    async def scenario():
        client = client_with_unit()
        result = await client.cast(133)
        assert result == {"result": "failed", "reason": "not_known", "spell": 133}
        assert client.journal.query(["action_failed"])[-1]["reason"] == "not_known"

    asyncio.run(scenario())


def test_malformed_reply_does_not_crash_the_reader_or_match_an_action():
    async def scenario():
        client = client_with_unit()
        malformed = await parse_body(0x130, b"bad")
        good = await parse_body(0x130, struct.pack("<IB", 133, 0))

        class Connection:
            def __init__(self):
                self.messages = iter([malformed, good])

            def send(self, opcode, body):
                pass

            async def drain(self):
                pass

            async def recv(self):
                await asyncio.sleep(0)
                try:
                    return next(self.messages)
                except StopIteration:
                    raise ConnectionError("done") from None

        client.conn = Connection()
        reader = asyncio.create_task(client._read_loop())
        client._tasks = [reader]
        response = await client._request(
            1,
            b"",
            lambda p: p.name == "SMSG_CAST_RESULT" and p.message.spell == 133,
        )
        assert response is good
        await reader
        assert len(client.journal.query(["unparsed"])) == 1
        assert client._waiters == []

    asyncio.run(scenario())


def test_creature_stop_has_no_spline_block_and_clears_its_motion():
    body = packets.pack_guid(2) + struct.pack("<fffIB", 1, 2, 3, 42, 1)
    p = asyncio.run(parse_body(0xDD, body))
    assert p.error is None
    client = client_with_unit()
    client._dispatch(p)
    assert client.objects.get(2).position == Position(1, 2, 3)
    assert client.objects.get(2).spline is None


def test_batched_moves_support_player_facing_and_heartbeat_in_wire_order():
    import zlib

    info = packets.MovementInfo(10, 20, 30, 0.5, 1234).pack()
    inner_body = packets.pack_guid(2) + info
    data = b"".join(
        struct.pack("<BH", len(inner_body) + 2, op) + inner_body
        for op in [packets.MSG_MOVE_SET_FACING, packets.MSG_MOVE_HEARTBEAT]
    )
    body = struct.pack("<I", len(data)) + zlib.compress(data)
    p = asyncio.run(parse_body(0x2FB, body))
    assert p.error is None
    assert [m.opcode for m in p.message.packets] == [0xDA, 0xEE]
    client = client_with_unit()
    client._dispatch(p)
    assert client.objects.get(2).position == Position(10, 20, 30, 0.5)
    assert not client.journal.query(["unparsed", "client_error"])
    assert asyncio.run(parse_body(0x2FB, struct.pack("<I", len(data) + 1) + body[4:])).error


def test_face_turns_towards_the_observed_unit_without_changing_position():
    async def scenario():
        client = client_with_unit()
        client.objects.get(2).position = Position(0, 5, 0)
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                pass

        client.conn = Connection()
        assert await client.face(2) == {"result": "sent"}
        opcode, body = sent[0]
        facing = packets.MovementInfo.unpack(body)
        assert opcode == packets.MSG_MOVE_SET_FACING
        assert (facing.x, facing.y, facing.z, facing.flags) == (0, 0, 0, 0)
        import math

        assert facing.orientation == pytest.approx(math.pi / 2)
        assert (await client.face(999))["reason"] == "not_visible"
        assert len(sent) == 1

    asyncio.run(scenario())

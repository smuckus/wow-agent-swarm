import asyncio
import struct
from types import SimpleNamespace

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient, guard_route
from wowswarm.client.loot import LootResponse
from wowswarm.client.objects import (
    GAMEOBJECT_DYN_FLAGS,
    GAMEOBJECT_FLAGS,
    GAMEOBJECT_TYPE_ID,
    F,
    Position,
    WorldObject,
)
from wowswarm.client.world import Packet, parse_body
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


def test_exploration_experience_records_the_area_enum_value():
    client = HeadlessClient(ServerSettings(), "test", "test")

    client._on_SMSG_EXPLORATION_EXPERIENCE(
        wm.SMSG_EXPLORATION_EXPERIENCE(area=wm.Area.DUN_MOROGH, experience=42)
    )

    event = client.journal.query(["area_discovered"])[0]
    assert event["area"] == wm.Area.DUN_MOROGH.value
    assert event["experience"] == 42


def test_current_location_uses_the_position_terrain_lookup():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.map_id = 0
    client.position = Position(-9807.0, 106.0, 7.0)
    client.area_lookup = SimpleNamespace(
        locate=lambda map_id, position: {
            "zone": "Elwynn Forest",
            "zone_id": 12,
            "subzone": "Fargodeep Mine",
            "area_id": 57,
            "source": "terrain",
            "position": position,
        }
    )

    assert client.current_location()["subzone"] == "Fargodeep Mine"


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


def test_loot_chest_casts_opening_spell_and_returns_the_loot_window():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[2] = WorldObject(
        2,
        "gameobject",
        {F.OBJECT_ENTRY: 161557, GAMEOBJECT_TYPE_ID: 3},
        position=Position(1, 0, 0),
    )
    client._gameobject_info[161557] = {"type": 3, "raw_data": [43]}
    client._profession_catalog = lambda: SimpleNamespace(
        locks={43: SimpleNamespace(cases=[SimpleNamespace(index=13)])}
    )
    sent = {}

    async def request(action, opcode, body, predicate, **details):
        sent.update(action=action, opcode=opcode, body=body, details=details)
        client.loot_window = {
            "guid": 2,
            "gold": 0,
            "items": [{"slot": 0, "item": 11119, "count": 1}],
        }
        return Packet(0x160, b"", SimpleNamespace(guid=2, loot_error=None))

    client._game_request = request
    opened = asyncio.run(client.loot(2))

    assert sent["action"] == "loot"
    assert sent["opcode"] == packets.CMSG_CAST_SPELL
    assert sent["body"] == packets.cast_spell_gameobject(6478, 2)
    assert opened == {
        "result": "opened",
        "guid": 2,
        "gold": 0,
        "items": [{"slot": 0, "item": 11119, "count": 1}],
    }


def test_generic_loot_rejects_an_observed_herb_without_dispatching():
    client = HeadlessClient(ServerSettings(), "account", "password")
    client.guid = 1
    client.position = Position(0, 0, 0)
    herb = WorldObject(
        2,
        "gameobject",
        {F.OBJECT_ENTRY: 161557, GAMEOBJECT_TYPE_ID: 3},
        position=Position(1, 0, 0),
    )
    client.objects.objects[2] = herb
    client._gameobject_info[161557] = {"type": 3, "raw_data": [43]}
    client._profession_catalog = lambda: SimpleNamespace(
        locks={43: SimpleNamespace(cases=[SimpleNamespace(type=2, index=2, required_skill=1)])}
    )

    async def unexpected_request(*args, **kwargs):
        pytest.fail("generic loot dispatched a gathering action")

    client._game_request = unexpected_request
    assert client._describe_nearby(herb)["gathering_requirements"] == [
        {"skill_id": 182, "required_skill": 1}
    ]
    assert asyncio.run(client.loot(2))["reason"] == "requires_gathering"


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


def parse_client_message(message_type, body):
    async def parse():
        reader = asyncio.StreamReader()
        reader.feed_data(body)
        reader.feed_eof()
        message = await message_type.read(reader, len(body))
        assert reader.at_eof()
        return message

    return asyncio.run(parse())


@pytest.mark.parametrize(
    ("opcode", "message_type", "counter"),
    [
        (0xE8, wm.SMSG_FORCE_MOVE_ROOT, 23),
        (0xEA, wm.SMSG_FORCE_MOVE_UNROOT, 24),
    ],
)
def test_forced_root_packets_use_the_packed_guid_wire_layout(opcode, message_type, counter):
    body = packets.pack_guid(0x1234) + struct.pack("<I", counter)
    packet = asyncio.run(parse_body(opcode, body))
    assert packet.error is None
    assert isinstance(packet.message, message_type)
    assert packet.message.guid == 0x1234 and packet.message.counter == counter


def test_spline_root_notification_uses_the_packed_guid_wire_layout():
    packet = asyncio.run(parse_body(0x31A, packets.pack_guid(0x1234)))
    assert packet.error is None
    assert isinstance(packet.message, wm.SMSG_SPLINE_MOVE_ROOT)
    assert packet.message.guid == 0x1234


def test_forced_speed_change_is_applied_and_acknowledged_with_the_wire_state():
    client = client_with_unit()
    client._movement_flags = packets.MOVEFLAG_FORWARD
    sent = []

    class Connection:
        def send(self, opcode, body):
            sent.append((opcode, body))

    client.conn = Connection()
    client._dispatch(
        Packet(
            0xE2,
            b"",
            wm.SMSG_FORCE_RUN_SPEED_CHANGE(guid=1, move_event=17, speed=10.5),
        )
    )

    assert client.run_speed == 10.5
    assert [opcode for opcode, _ in sent] == [packets.CMSG_FORCE_RUN_SPEED_CHANGE_ACK]
    opcode, body = sent[0]
    assert opcode == 0xE3
    ack = parse_client_message(wm.CMSG_FORCE_RUN_SPEED_CHANGE_ACK, body)
    assert ack.guid == 1
    assert ack.counter == 17
    assert ack.info.flags.value == packets.MOVEFLAG_FORWARD
    assert ack.new_speed == 10.5


def test_forced_root_interrupts_motion_and_both_root_acks_carry_the_right_flags():
    client = client_with_unit()
    client._movement_flags = packets.MOVEFLAG_FORWARD
    sent = []

    class Connection:
        def send(self, opcode, body):
            sent.append((opcode, body))

    client.conn = Connection()
    client._dispatch(Packet(0xE8, b"", wm.SMSG_FORCE_MOVE_ROOT(guid=1, counter=21)))

    assert client._move_interrupted
    root_opcode, root_body = sent[0]
    assert root_opcode == packets.CMSG_FORCE_MOVE_ROOT_ACK
    root = parse_client_message(wm.CMSG_FORCE_MOVE_ROOT_ACK, root_body)
    assert root.guid == 1 and root.movement_counter == 21
    assert root.info.flags.value == packets.MOVEFLAG_ROOT

    client._dispatch(Packet(0xEA, b"", wm.SMSG_FORCE_MOVE_UNROOT(guid=1, counter=22)))

    unroot_opcode, unroot_body = sent[1]
    assert unroot_opcode == packets.CMSG_FORCE_MOVE_UNROOT_ACK
    unroot = parse_client_message(wm.CMSG_FORCE_MOVE_UNROOT_ACK, unroot_body)
    assert unroot.guid == 1 and unroot.movement_counter == 22
    assert unroot.info.flags.value == 0


def test_forced_movement_flag_ack_reports_whether_the_client_applied_it():
    client = client_with_unit()
    sent = []

    class Connection:
        def send(self, opcode, body):
            sent.append((opcode, body))

    client.conn = Connection()
    client._dispatch(Packet(0xDE, b"", wm.SMSG_MOVE_WATER_WALK(guid=1, counter=23)))
    client._dispatch(Packet(0xDF, b"", wm.SMSG_MOVE_LAND_WALK(guid=1, counter=24)))

    assert [opcode for opcode, _ in sent] == [0x2D0, 0x2D0]
    applied = []
    for _, body in sent:
        ack = parse_client_message(wm.CMSG_MOVE_WATER_WALK_ACK, body)
        applied.append((ack.movement_counter, ack.apply, ack.info.flags.value))
    assert applied == [
        (23, True, packets.MOVEFLAG_WATERWALKING),
        (24, False, 0),
    ]


def test_channel_state_follows_server_updates_and_clears(monkeypatch):
    async def scenario():
        clock = [100.0]
        monkeypatch.setattr(
            "wowswarm.client.gameplay.time",
            SimpleNamespace(monotonic=lambda: clock[0]),
        )
        client = HeadlessClient(ServerSettings(), "account", "password")
        started = await parse_body(0x0139, struct.pack("<II", 19688, 20000))
        assert started.error is None
        client._dispatch_observation(started)
        assert client.channel_state() == {"spell": 19688, "remaining_ms": 20000}
        clock[0] += 5
        assert client.channel_state()["remaining_ms"] == 15000

        updated = await parse_body(0x013A, struct.pack("<I", 4000))
        client._dispatch_observation(updated)
        assert client.channel_state()["remaining_ms"] == 4000

        ended = await parse_body(0x013A, struct.pack("<I", 0))
        client._dispatch_observation(ended)
        assert client.channel_state() is None
        assert [row["spell"] for row in client.journal.query(["channel_ended"])] == [19688]

    asyncio.run(scenario())


def test_active_cast_tracks_own_cast_and_clears_on_failure_or_launch(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(
        "wowswarm.client.gameplay.time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    client = client_with_unit()
    cast = SimpleNamespace(caster=1, spell=8690, timer=10000)
    client._on_SMSG_SPELL_START(SimpleNamespace(caster=2, spell=133, timer=2000))
    assert client.cast_state() is None
    client._on_SMSG_SPELL_START(cast)
    clock[0] += 3
    assert client.cast_state() == {"spell": 8690, "remaining_ms": 7000}
    client._on_SMSG_CAST_RESULT(SimpleNamespace(spell=133, result=1, reason="interrupted"))
    assert client.cast_state()["spell"] == 8690
    client._on_SMSG_CAST_RESULT(SimpleNamespace(spell=8690, result=1, reason="interrupted"))
    assert client.cast_state() is None

    client._on_SMSG_SPELL_START(cast)
    client._on_SMSG_SPELL_GO(SimpleNamespace(caster=1, spell=8690, hits=[], misses=[]))
    assert client.cast_state() is None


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


@pytest.mark.parametrize(
    ("guid", "spell", "result"),
    [
        (0x1EF, 2366, wm.SpellCastResult.INTERRUPTED),
        (0x1234, 2330, wm.SpellCastResult.INTERRUPTED_COMBAT),
    ],
)
def test_spell_failure_reads_packed_guid_and_interrupt_reason(guid, spell, result):
    body = packets.pack_guid(guid) + struct.pack("<IB", spell, result.value)
    packet = asyncio.run(parse_body(0x133, body))
    assert packet.error is None
    assert isinstance(packet.message, wm.SMSG_SPELL_FAILURE)
    assert packet.message.guid == guid
    assert packet.message.spell == spell
    assert packet.message.result == result
    assert asyncio.run(parse_body(0x133, body + b"\0")).error is not None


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


def test_attack_observation_does_not_interrupt_generic_movement():
    async def scenario():
        client = client_with_unit()
        client.map_id = 389
        client.run_speed = 2.0
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                pass

        client.conn = Connection()
        moving = asyncio.create_task(client.move_to(20, 0, 0, pathfind=False))
        assert await client.wait_until(lambda: bool(sent))
        await asyncio.sleep(0.05)
        client._on_SMSG_ATTACKSTART(wm.SMSG_ATTACKSTART(attacker=99, victim=client.guid))
        await asyncio.sleep(0.02)

        assert not moving.done()
        assert client.journal.query(["attack_started"])[-1]["attacker"] == "0x0000000000000063"
        moving.cancel()
        await asyncio.gather(moving, return_exceptions=True)

    asyncio.run(scenario())


def test_route_control_checks_before_dispatch_and_while_moving(monkeypatch):
    async def scenario():
        client = client_with_unit()
        client.map_id = 0
        sent = []
        paths = []
        started = []

        def check(points):
            paths.append(points)
            return "new danger" if len(paths) > 1 else None

        async def drain():
            pass

        client.conn = SimpleNamespace(send=lambda op, body: sent.append(op), drain=drain)
        monkeypatch.setattr("wowswarm.client.client.HEARTBEAT_INTERVAL_S", 0.05)
        with guard_route(check, on_start=started.append):
            result = await client.move_to(10, 0, 0, pathfind=False)
            assert result["reason"] == "new danger"
            assert 0 < paths[1][0][0] < 10
            assert sent == [packets.MSG_MOVE_START_FORWARD, packets.MSG_MOVE_STOP]
            assert (await client.move_to(10, 0, 0, pathfind=False))["result"] == "interrupted"
            assert len(sent) == 2
        assert (await client.move_to(1, 0, 0, pathfind=False))["result"] == "arrived"
        assert started == [paths[0]]

    asyncio.run(scenario())


def test_forced_speed_change_while_running_keeps_movement_continuous(monkeypatch):
    async def scenario():
        client = client_with_unit()
        client.map_id = 0
        client.run_speed = 20.0
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                pass

        client.conn = Connection()
        monkeypatch.setattr("wowswarm.client.client.HEARTBEAT_INTERVAL_S", 0.05)
        moving = asyncio.create_task(client.move_to(10, 0, 0, pathfind=False))
        await asyncio.sleep(0.12)
        client._on_SMSG_FORCE_RUN_SPEED_CHANGE(
            wm.SMSG_FORCE_RUN_SPEED_CHANGE(guid=client.guid, move_event=77, speed=10.0)
        )

        result = await asyncio.wait_for(moving, timeout=2.0)
        assert result["result"] == "arrived"
        assert client.run_speed == 10.0
        positions = [
            packets.MovementInfo.unpack(body).x
            for opcode, body in sent
            if opcode
            in (
                packets.MSG_MOVE_START_FORWARD,
                packets.MSG_MOVE_HEARTBEAT,
                packets.MSG_MOVE_SET_FACING,
                packets.MSG_MOVE_STOP,
            )
        ]
        assert positions == sorted(positions)
        assert client.position is not None and client.position.x == pytest.approx(10.0)

    asyncio.run(scenario())


def test_move_to_cancelled_during_initial_drain_sends_stop():
    async def scenario():
        client = client_with_unit()
        client.map_id = 0
        draining = asyncio.Event()
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                draining.set()
                await asyncio.Future()

        client.conn = Connection()
        moving = asyncio.create_task(client.move_to(10, 0, 0, pathfind=False))
        await asyncio.wait_for(draining.wait(), timeout=1.0)
        moving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await moving

        assert [opcode for opcode, _ in sent] == [
            packets.MSG_MOVE_START_FORWARD,
            packets.MSG_MOVE_STOP,
        ]
        assert client.journal.query(("move_cancelled",))

    asyncio.run(scenario())


def test_move_to_waits_for_unroot_and_stops_promptly_when_rooted_mid_route(monkeypatch):
    async def scenario():
        client = client_with_unit()
        client.map_id = 0
        client.run_speed = 20.0
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                pass

        client.conn = Connection()
        monkeypatch.setattr("wowswarm.client.client.HEARTBEAT_INTERVAL_S", 0.05)
        client._on_SMSG_FORCE_MOVE_ROOT(wm.SMSG_FORCE_MOVE_ROOT(guid=client.guid, counter=1))
        moving = asyncio.create_task(client.move_to(10, 0, 0, pathfind=False))
        await asyncio.sleep(0.1)
        assert not moving.done()
        assert not any(opcode == packets.MSG_MOVE_START_FORWARD for opcode, _body in sent)
        client._on_SMSG_FORCE_MOVE_UNROOT(wm.SMSG_FORCE_MOVE_UNROOT(guid=client.guid, counter=2))
        assert (await asyncio.wait_for(moving, timeout=2.0))["result"] == "arrived"

        client.position = Position(0, 0, 0)
        sent.clear()
        moving = asyncio.create_task(client.move_to(10, 0, 0, pathfind=False))
        await asyncio.sleep(0.08)
        client._on_SMSG_FORCE_MOVE_ROOT(wm.SMSG_FORCE_MOVE_ROOT(guid=client.guid, counter=3))
        interrupted = await asyncio.wait_for(moving, timeout=0.5)
        assert interrupted["result"] == "interrupted"
        client._on_SMSG_FORCE_MOVE_UNROOT(wm.SMSG_FORCE_MOVE_UNROOT(guid=client.guid, counter=4))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("packet_name", "reason"),
    [
        ("SMSG_ATTACKSWING_NOTINRANGE", "notinrange"),
        ("SMSG_ATTACKSWING_BADFACING", "badfacing"),
        ("SMSG_ATTACKSWING_CANT_ATTACK", "cant_attack"),
    ],
)
def test_attack_reports_a_prompt_swing_rejection(packet_name, reason):
    async def scenario():
        client = client_with_unit()

        async def request(opcode, body, predicate, timeout):
            del opcode, body, timeout
            rejection = SimpleNamespace(name=packet_name, message=None)
            assert predicate(rejection)
            return rejection

        client._request = request
        result = await client.attack(2)
        assert result == {
            "result": "failed",
            "reason": reason,
            "target": "0x0000000000000002",
        }

    asyncio.run(scenario())


def test_move_to_rejects_dead_body_but_allows_released_ghost():
    async def scenario():
        client = client_with_unit()
        client.map_id = 389
        client.run_speed = 1000.0
        me = WorldObject(
            1,
            "player",
            fields={F.UNIT_HEALTH: 0, F.PLAYER_FLAGS: 0},
        )
        client.objects.objects[1] = me
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                pass

        client.conn = Connection()

        dead_result = await client.move_to(20, 0, 0, pathfind=False)

        assert dead_result == {"result": "failed", "reason": "dead"}
        assert sent == []
        assert client.position.rounded() == {"x": 0.0, "y": 0.0, "z": 0.0, "o": 0.0}
        assert client.journal.query(["move_failed"])[-1]["reason"] == "dead"

        me.fields[F.PLAYER_FLAGS] = 0x10
        ghost_result = await client.move_to(20, 0, 0, pathfind=False)

        assert ghost_result["result"] == "arrived"
        assert sent

    asyncio.run(scenario())


def test_move_to_can_stop_at_a_bounded_path_distance():
    from wowswarm.navigation import Path

    async def scenario():
        client = client_with_unit()
        client.map_id = 389
        client.position = Position(0, 0, 0)
        client.run_speed = 1000.0
        sent = []

        class Connection:
            def send(self, opcode, body):
                sent.append((opcode, body))

            async def drain(self):
                pass

        class Navigator:
            async def apath(self, *args, **kwargs):
                return Path(
                    "complete",
                    points=[(0, 0, 0), (50, 0, 0), (100, 0, 0), (150, 0, 0)],
                    length=150.0,
                )

        client.conn = Connection()
        client.navigator = Navigator()

        result = await client.move_to(150, 0, 0, max_yards=120)

        assert result["result"] == "partial"
        assert result["stopped"] == "step_limit"
        assert result["planned_path_yards"] == 150.0
        assert result["remaining_yards"] == 30.0
        assert client.position.x == pytest.approx(120.0)
        assert sent[-1][0] == packets.MSG_MOVE_STOP

    asyncio.run(scenario())


def test_conditional_objects_share_names_but_not_activation():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.position = Position(0, 0, 0)
    sent = []
    client.conn = SimpleNamespace(send=lambda opcode, body: sent.append(opcode))

    def create(guid, flags, dynamic):
        fields = {F.OBJECT_ENTRY: 123, GAMEOBJECT_TYPE_ID: 10, GAMEOBJECT_FLAGS: flags}
        if dynamic is not None:
            fields[GAMEOBJECT_DYN_FLAGS] = dynamic
        update = SimpleNamespace(
            update_type=wm.UpdateType.CREATE_OBJECT,
            guid3=guid,
            object_type=wm.ObjectType.GAME_OBJECT,
            movement2=SimpleNamespace(position=Position(1, 0, 0), orientation=0),
            mask2=SimpleNamespace(fields=fields),
        )
        client._on_SMSG_UPDATE_OBJECT(SimpleNamespace(objects=[update]))

    def change(guid, fields):
        update = SimpleNamespace(
            update_type=wm.UpdateType.VALUES, guid1=guid, mask1=SimpleNamespace(fields=fields)
        )
        client._on_SMSG_UPDATE_OBJECT(SimpleNamespace(objects=[update]))

    # Missing activation and the animation bit alone both leave scenery inactive.
    create(2, 0x04, None)
    create(3, 0x44, 0x02)
    assert not sent and not client.nearby()
    create(4, 0x04, 0x03)
    assert sent == [packets.CMSG_GAMEOBJECT_QUERY]
    client._on_SMSG_GAMEOBJECT_QUERY_RESPONSE(
        SimpleNamespace(entry_id=123, name1="Tablet", info_type=10, raw_data=[], display_id=1)
    )
    assert [row["name"] for row in client.nearby()] == ["Tablet"]
    assert len(client.journal.query(["identified"])) == 1
    assert client.observe(2) is None and client.observe(3) is None
    change(2, {GAMEOBJECT_DYN_FLAGS: 1})
    assert client.observe(2)["name"] == "Tablet"
    change(2, {GAMEOBJECT_DYN_FLAGS: 0})
    assert client.observe(2) is None and client.observe(4)["name"] == "Tablet"
    change(3, {GAMEOBJECT_FLAGS: 0})
    assert client.observe(3)["name"] == "Tablet"
    client._forget(2)
    change(2, {GAMEOBJECT_DYN_FLAGS: 1})
    assert client.observe(2) is None
    assert len(client.journal.query(["appeared"])) == 3
    assert len(client.journal.query(["disappeared"])) == 1


def test_chest_deactivating_during_template_lookup_cannot_be_opened():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.objects.create(
        2,
        wm.ObjectType.GAME_OBJECT,
        None,
        SimpleNamespace(
            fields={
                F.OBJECT_ENTRY: 123,
                GAMEOBJECT_TYPE_ID: 3,
                GAMEOBJECT_FLAGS: 0x04,
                GAMEOBJECT_DYN_FLAGS: 1,
            }
        ),
    )

    async def lookup(entry, guid):
        client.objects.update_values(guid, SimpleNamespace(fields={GAMEOBJECT_DYN_FLAGS: 0}))
        return {"type": 3, "raw_data": []}

    client._ensure_gameobject_info = lookup
    assert asyncio.run(client.loot(2))["reason"] == "not_visible"
    assert not client.journal.query(["action_sent"])


@pytest.mark.parametrize(
    "seated, error, expected",
    [
        (True, None, ["stand", 2]),
        (False, None, [2]),
        (False, "notstanding", [2, "stand", 2]),
        (False, "not_lootable", [2]),
        (True, "notstanding", ["stand", 2]),
    ],
)
def test_client_loot_handles_posture_without_retargeting(seated, error, expected):
    client = client_with_unit()
    client.objects.objects[1] = WorldObject(1, "player", {F.UNIT_BYTES_1: 256 + int(seated)})
    log = []

    async def open_window(guid, timeout):
        log.append(guid)
        return dict(result="failed", reason=error) if error else dict(result="opened")

    async def stand():
        log.append("stand")
        return dict(result="stood")

    client._stand = stand
    client._open_loot = open_window
    asyncio.run(asyncio.wait_for(client.loot(2), 1))
    assert log == expected

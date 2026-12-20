import asyncio
import struct
import zlib

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.world import Packet, parse_body
from wowswarm.config import ServerSettings


def test_pack_guid_keeps_only_nonzero_bytes():
    assert packets.pack_guid(0) == b"\x00"
    assert packets.pack_guid(0x2) == b"\x01\x02"
    guid = 0xF130000000000005
    packed = packets.pack_guid(guid)
    assert packed[0] == 0b11000001 and packed[1:] == bytes([0x05, 0x30, 0xF1])


def test_movement_info_is_28_bytes_for_plain_movement():
    info = packets.MovementInfo(1.0, 2.0, 3.0, 0.5, timestamp=1234, flags=packets.MOVEFLAG_FORWARD)
    data = info.pack()
    assert len(data) == 28
    flags, ts, x, y, z, o, fall = struct.unpack("<IIffffI", data)
    assert (flags, ts, x, y, z, o, fall) == (1, 1234, 1.0, 2.0, 3.0, 0.5, 0)


def test_teleport_ack_uses_full_guid_counter_and_time():
    guid = 0x0000000000000422
    assert packets.teleport_ack(guid, 7, 1234) == struct.pack("<QII", guid, 7, 1234)


def test_say_counts_bytes_not_characters():
    body = packets.say("héllo", packets.LANG_COMMON)
    assert body == struct.pack("<II", 0, 7) + "héllo".encode() + b"\0"


def test_join_channel_and_channel_message_layouts_round_trip():
    async def scenario():
        body = packets.join_channel("WowSwarmViewer", "secret")
        reader = asyncio.StreamReader()
        reader.feed_data(body)
        reader.feed_eof()
        joined = await wm.CMSG_JOIN_CHANNEL.read(reader, len(body))
        assert (joined.channel_name, joined.channel_password) == ("WowSwarmViewer", "secret")
        assert reader.at_eof()

        body = packets.channel_message("WowSwarmViewer", "WSV1:VIEW:3:Alice")
        reader = asyncio.StreamReader()
        reader.feed_data(body)
        reader.feed_eof()
        chat = await wm.CMSG_MESSAGECHAT.read(reader, len(body))
        assert chat.chat_type is wm.ChatType.CHANNEL
        assert chat.language is wm.Language.COMMON
        assert chat.channel == "WowSwarmViewer"
        assert chat.message == "WSV1:VIEW:3:Alice"
        assert reader.at_eof()

    asyncio.run(scenario())


def test_default_language_by_faction():
    assert packets.default_language(1) == packets.LANG_COMMON  # human
    assert packets.default_language(2) == packets.LANG_ORCISH  # orc


def test_char_create_layout():
    body = packets.char_create("Abc", race=1, class_=1, gender=0)
    assert body == b"Abc\0" + bytes([1, 1, 0, 0, 0, 0, 0, 0, 0])


def test_auth_session_layout():
    body = packets.auth_session(5875, "ALICE", 0xDEADBEEF, b"p" * 20)
    assert body.startswith(struct.pack("<II", 5875, 0) + b"ALICE\0")
    offset = 8 + 6
    assert struct.unpack_from("<I", body, offset)[0] == 0xDEADBEEF
    assert body[offset + 4 : offset + 24] == b"p" * 20


def test_parse_body_known_and_unknown():
    packet = asyncio.run(parse_body(0x1EC, struct.pack("<I", 42)))  # SMSG_AUTH_CHALLENGE
    assert packet.error is None and packet.message.server_seed == 42
    assert asyncio.run(parse_body(0xFFFF, b"x")).error == "unknown opcode"


def character_enum_body(flags: int) -> bytes:
    gear = b"".join(struct.pack("<IB", 0, 0) for _ in range(19))
    return (
        b"\x01"
        + struct.pack("<Q", 947)
        + b"Ostrid\0"
        + bytes([5, 5, 0, 0, 0, 0, 0, 0, 6])
        + struct.pack("<II", 0, 0)
        + struct.pack("<fff", 2265.2, 251.05, 41.11)
        + struct.pack("<II", 0, flags)
        + b"\x00"
        + struct.pack("<III", 0, 0, 0)
        + gear
        + struct.pack("<I", 0)
        + b"\x00"
    )


def test_character_enum_tolerates_unknown_server_flag_bits():
    unknown = asyncio.run(parse_body(0x3B, character_enum_body(0x2)))
    assert unknown.error is None
    assert [
        (character.name, character.level, character.flags.value)
        for character in unknown.message.characters
    ] == [("Ostrid", 6, 0)]

    known_and_unknown = asyncio.run(parse_body(0x3B, character_enum_body(0x2002)))
    assert known_and_unknown.error is None
    assert known_and_unknown.message.characters[0].flags is wm.CharacterFlags.GHOST


def test_characters_reports_an_unparsed_character_enum():
    async def scenario():
        client = HeadlessClient(ServerSettings(navigation_url=None), "test", "test")

        async def unparsed(*_args, **_kwargs):
            return Packet(0x3B, b"", error="ValueError: invalid flag")

        client._request = unparsed
        with pytest.raises(ClientError, match="could not parse SMSG_CHAR_ENUM"):
            await client.characters()

    asyncio.run(scenario())


def test_parse_body_accepts_successful_and_failed_sell_results():
    sold = asyncio.run(parse_body(0x1A1, struct.pack("<QQB", 10, 20, 0)))
    assert sold.error is None
    assert sold.message.guid == 10 and sold.message.item == 20
    assert sold.message.result == 0 and sold.message.reason == "sold"

    rejected = asyncio.run(parse_body(0x1A1, struct.pack("<QQB", 10, 20, 2)))
    assert rejected.error is None
    assert rejected.message.result == 2
    assert rejected.message.reason == "cant_sell_item"


def test_repair_item_packet_round_trips_all_and_single_item():
    async def scenario():
        for item in (0, 20):
            reader = asyncio.StreamReader()
            reader.feed_data(packets.repair_item(10, item))
            reader.feed_eof()
            repair = await wm.CMSG_REPAIR_ITEM.read(reader, 0)
            assert repair.npc == 10 and repair.item == item
            assert reader.at_eof()

    asyncio.run(scenario())


def test_parse_body_keeps_raw_bytes_on_bad_input():
    packet = asyncio.run(parse_body(0x0A9, b"\x01"))  # truncated SMSG_UPDATE_OBJECT
    assert packet.error is not None and packet.body == b"\x01"


def item_query_body():
    fields = [9002, 1, 0, 0, 25, 0, 0xFFFFFFFF, 0xFFFFFFFF, 5, 1]
    fields += [0] * 9 + [0]  # required-skill through container slots
    assert len(fields) == 20
    tail = (
        bytes(10 * 8)  # stats
        + bytes(5 * 12)  # damage
        + bytes(7 * 4)  # armor and six resistances
        + bytes(3 * 4)  # delay, ammo type, ranged range modifier
        + bytes(5 * 24)  # item spells
        + bytes(4)  # bonding
        + b"\0"  # description
        + bytes(14 * 4)
    )
    return (
        struct.pack("<IQ", 117, 1 << 32)
        + b"Tough Jerky\0\0\0\0"
        + struct.pack("<20I", *fields)
        + tail
    )


def test_item_query_parser_accepts_all_class_and_race_flags():
    packet = asyncio.run(parse_body(0x058, item_query_body()))

    assert packet.error is None
    assert packet.message.item == 117
    assert packet.message.name1 == "Tough Jerky"
    assert packet.message.display_id == 9002
    assert packet.message.quality == 1
    assert packet.message.sell_price == 25
    assert packet.message.item_level == 5
    assert packet.message.required_level == 1
    assert asyncio.run(parse_body(0x058, item_query_body()[:-1])).error is not None


def test_movement_info_round_trips():
    info = packets.MovementInfo(1.5, -2.25, 3.0, 0.5, 123456, packets.MOVEFLAG_FORWARD, 7)
    assert packets.MovementInfo.unpack(info.pack()) == info


def test_compressed_update_object_reads_full_transport_guid_in_self_movement():
    player_guid = 0x20E
    transport_guid = 0x800000000002B0B6
    update_flags = (
        wm.UpdateFlag.SELF | wm.UpdateFlag.ALL | wm.UpdateFlag.LIVING | wm.UpdateFlag.HAS_POSITION
    )
    movement = bytearray([update_flags.value])
    movement += struct.pack(
        "<IIffff",
        wm.MovementFlags.ONTRANSPORT.value,
        1234,
        5816.26,
        1237.06,
        6.1,
        4.026,
    )
    movement += struct.pack("<Qffff", transport_guid, -5.0, -8.0, 6.1, 2.31)
    movement += struct.pack("<f", 0.0)
    movement += struct.pack("<6f", 2.5, 7.0, 4.5, 4.7, 2.5, 3.14)
    movement += struct.pack("<I", 1)

    mask = wm.UpdateMask(
        {
            wm.UpdateMaskValue.OBJECT_ENTRY: 0,
            wm.UpdateMaskValue.UNIT_HEALTH: 2609,
            wm.UpdateMaskValue.UNIT_MAXHEALTH: 2609,
        }
    )
    fmt, data = mask.write("<", [])
    mask_bytes = struct.pack(fmt, *data)
    update = (
        bytes([wm.UpdateType.CREATE_OBJECT.value])
        + packets.pack_guid(player_guid)
        + bytes([wm.ObjectType.PLAYER.value])
        + bytes(movement)
        + mask_bytes
    )
    decompressed = struct.pack("<IB", 1, 1) + update
    compressed = struct.pack("<I", len(decompressed)) + zlib.compress(decompressed)

    parsed = asyncio.run(parse_body(0x1F6, compressed))

    assert parsed.error is None
    assert len(parsed.message.objects) == 1
    obj = parsed.message.objects[0]
    assert obj.guid3 == player_guid
    assert obj.movement2.transport_guid == transport_guid
    assert obj.movement2.transport_position.x == -5.0
    assert obj.movement2.transport_position.y == -8.0
    assert obj.movement2.running_speed == 7.0
    assert obj.movement2.transport_position.z == pytest.approx(6.1)
    assert obj.movement2.transport_orientation == pytest.approx(2.31)
    assert obj.movement2.running_speed == 7.0
    assert obj.mask2.fields[wm.UpdateMaskValue.UNIT_HEALTH] == 2609
    assert obj.mask2.fields[wm.UpdateMaskValue.UNIT_MAXHEALTH] == 2609

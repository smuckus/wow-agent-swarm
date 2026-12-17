import asyncio
import struct

from wowswarm.client import packets
from wowswarm.client.world import parse_body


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


def test_say_counts_bytes_not_characters():
    body = packets.say("héllo", packets.LANG_COMMON)
    assert body == struct.pack("<II", 0, 7) + "héllo".encode() + b"\0"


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


def test_parse_body_keeps_raw_bytes_on_bad_input():
    packet = asyncio.run(parse_body(0x0A9, b"\x01"))  # truncated SMSG_UPDATE_OBJECT
    assert packet.error is not None and packet.body == b"\x01"


def item_query_body():
    fields = [9002, 1, 0, 0, 0, 0, 0xFFFFFFFF, 0xFFFFFFFF, 5, 1]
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
    assert packet.message.item_level == 5
    assert packet.message.required_level == 1
    assert asyncio.run(parse_body(0x058, item_query_body()[:-1])).error is not None


def test_movement_info_round_trips():
    info = packets.MovementInfo(1.5, -2.25, 3.0, 0.5, 123456, packets.MOVEFLAG_FORWARD, 7)
    assert packets.MovementInfo.unpack(info.pack()) == info

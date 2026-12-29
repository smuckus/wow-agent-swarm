"""Client-to-server messages for 1.12.1, built by hand.

Layouts follow https://gtker.com/wow_messages/. (The generated
`wow_world_messages` writers encrypt client headers with the server routine and
size strings by characters, so they are only used for reading server messages.)
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field

CMSG_CHAR_CREATE = 0x036
CMSG_CHAR_ENUM = 0x037
CMSG_CHAR_DELETE = 0x038
CMSG_PLAYER_LOGIN = 0x03D
CMSG_LOGOUT_REQUEST = 0x04B
CMSG_NAME_QUERY = 0x050
CMSG_ITEM_QUERY_SINGLE = 0x056
CMSG_PAGE_TEXT_QUERY = 0x05A
CMSG_GAMEOBJECT_QUERY = 0x05E
CMSG_CREATURE_QUERY = 0x060
CMSG_MESSAGECHAT = 0x095
CMSG_JOIN_CHANNEL = 0x097
MSG_MOVE_START_FORWARD = 0x0B5
MSG_MOVE_STOP = 0x0B7
MSG_MOVE_TELEPORT_ACK = 0x0C7
MSG_MOVE_SET_FACING = 0x0DA
MSG_MOVE_WORLDPORT_ACK = 0x0DC
MSG_MOVE_HEARTBEAT = 0x0EE
CMSG_FORCE_RUN_SPEED_CHANGE_ACK = 0x0E3
CMSG_FORCE_RUN_BACK_SPEED_CHANGE_ACK = 0x0E5
CMSG_FORCE_SWIM_SPEED_CHANGE_ACK = 0x0E7
CMSG_FORCE_MOVE_ROOT_ACK = 0x0E9
CMSG_FORCE_MOVE_UNROOT_ACK = 0x0EB
CMSG_MOVE_HOVER_ACK = 0x0F6
CMSG_MOVE_FEATHER_FALL_ACK = 0x2CF
CMSG_MOVE_WATER_WALK_ACK = 0x2D0
CMSG_FORCE_WALK_SPEED_CHANGE_ACK = 0x2DB
CMSG_FORCE_SWIM_BACK_SPEED_CHANGE_ACK = 0x2DD
CMSG_FORCE_TURN_RATE_CHANGE_ACK = 0x2DF
CMSG_PING = 0x1DC
CMSG_AUTH_SESSION = 0x1ED
CMSG_SET_ACTIVE_MOVER = 0x26A
CMSG_COMPLETE_CINEMATIC = 0x0FC
CMSG_USE_ITEM = 0x0AB
CMSG_STANDSTATECHANGE = 0x101
CMSG_AUTOEQUIP_ITEM = 0x10A
CMSG_SWAP_ITEM = 0x10C
CMSG_DESTROYITEM = 0x111
CMSG_GROUP_INVITE = 0x06E
CMSG_GROUP_ACCEPT = 0x072
CMSG_GROUP_DECLINE = 0x073
CMSG_REQUEST_PARTY_MEMBER_STATS = 0x27F
MSG_RAID_TARGET_UPDATE = 0x321
CMSG_AUTOSTORE_LOOT_ITEM = 0x108
CMSG_LIST_INVENTORY = 0x19E
CMSG_SELL_ITEM = 0x1A0
CMSG_BUY_ITEM = 0x1A2
CMSG_TRAINER_LIST = 0x1B0
CMSG_TRAINER_BUY_SPELL = 0x1B2
CMSG_BINDER_ACTIVATE = 0x1B5
CMSG_LEARN_TALENT = 0x251
MSG_TALENT_WIPE_CONFIRM = 0x2AA
CMSG_BUYBACK_ITEM = 0x290
CMSG_REPAIR_ITEM = 0x2A8
CMSG_CAST_SPELL = 0x12E
CMSG_SET_SELECTION = 0x13D
CMSG_ATTACKSWING = 0x141
CMSG_ATTACKSTOP = 0x142
CMSG_LOOT = 0x15D
CMSG_LOOT_MONEY = 0x15E
CMSG_LOOT_RELEASE = 0x15F
CMSG_REPOP_REQUEST = 0x15A
CMSG_RECLAIM_CORPSE = 0x1D2
MSG_CORPSE_QUERY = 0x216
CMSG_SPIRIT_HEALER_ACTIVATE = 0x21C
CMSG_QUEST_QUERY = 0x05C
CMSG_GOSSIP_HELLO = 0x17B
CMSG_GOSSIP_SELECT_OPTION = 0x17C
CMSG_NPC_TEXT_QUERY = 0x17F
CMSG_QUESTGIVER_STATUS_QUERY = 0x182
CMSG_QUESTGIVER_QUERY_QUEST = 0x186
CMSG_QUESTGIVER_ACCEPT_QUEST = 0x189
CMSG_QUESTGIVER_COMPLETE_QUEST = 0x18A
CMSG_QUESTGIVER_REQUEST_REWARD = 0x18C
CMSG_QUESTGIVER_CHOOSE_REWARD = 0x18E
CMSG_QUESTLOG_REMOVE_QUEST = 0x194
CMSG_GAMEOBJ_USE = 0x0B1
CMSG_AREATRIGGER = 0x0B4
CMSG_SEND_MAIL = 0x238
CMSG_GET_MAIL_LIST = 0x23A
CMSG_ITEM_TEXT_QUERY = 0x243
CMSG_MAIL_TAKE_MONEY = 0x245
CMSG_MAIL_TAKE_ITEM = 0x246
CMSG_MAIL_MARK_AS_READ = 0x247
CMSG_MAIL_RETURN_TO_SENDER = 0x248
CMSG_MAIL_DELETE = 0x249
MSG_AUCTION_HELLO = 0x255
CMSG_AUCTION_SELL_ITEM = 0x256
CMSG_AUCTION_REMOVE_ITEM = 0x257
CMSG_AUCTION_LIST_ITEMS = 0x258
CMSG_AUCTION_LIST_OWNER_ITEMS = 0x259
CMSG_AUCTION_PLACE_BID = 0x25A
CMSG_AUCTION_LIST_BIDDER_ITEMS = 0x264
CMSG_TAXINODE_STATUS_QUERY = 0x1AA
CMSG_TAXIQUERYAVAILABLENODES = 0x1AC
CMSG_ACTIVATETAXI = 0x1AD

CHAT_SAY = 0x00
CHAT_WHISPER = 0x06
CHAT_CHANNEL = 0x0E
LANG_UNIVERSAL = 0
LANG_ORCISH = 1
LANG_COMMON = 7

MOVEFLAG_NONE = 0x0
MOVEFLAG_FORWARD = 0x1
MOVEFLAG_MASK_MOVING = 0xF
MOVEFLAG_ROOT = 0x1000
MOVEFLAG_ONTRANSPORT = 0x02000000
MOVEFLAG_WATERWALKING = 0x10000000
MOVEFLAG_SAFE_FALL = 0x20000000
MOVEFLAG_HOVER = 0x40000000

HORDE_RACES = {2, 5, 6, 8}  # orc, undead, tauren, troll

TARGET_FLAG_UNIT = 0x0002
TARGET_FLAG_GAMEOBJECT = 0x0800
TARGET_FLAG_LOCKED = 0x4000  # TARGET_FLAG_GAMEOBJECT_ITEM in some classic cores


def cstring(text: str) -> bytes:
    data = text.encode("utf-8")
    if b"\0" in data:
        raise ValueError("strings cannot contain NUL")
    return data + b"\0"


def default_language(race: int) -> int:
    return LANG_ORCISH if race in HORDE_RACES else LANG_COMMON


def auth_session(build: int, username: str, client_seed: int, client_proof: bytes) -> bytes:
    # No addons: an empty, zlib-compressed addon list.
    addons = struct.pack("<I", 0) + zlib.compress(b"")
    return (
        struct.pack("<II", build, 0)
        + cstring(username)
        + struct.pack("<I", client_seed)
        + bytes(client_proof)
        + addons
    )


@dataclass(frozen=True)
class Appearance:
    skin: int = 0
    face: int = 0
    hair_style: int = 0
    hair_color: int = 0
    facial_hair: int = 0


def char_create(
    name: str, race: int, class_: int, gender: int, look: Appearance = Appearance()
) -> bytes:
    return cstring(name) + bytes(
        [
            race,
            class_,
            gender,
            look.skin,
            look.face,
            look.hair_style,
            look.hair_color,
            look.facial_hair,
            0,  # outfit id
        ]
    )


def guid_body(guid: int) -> bytes:
    return struct.pack("<Q", guid)


def cast_spell(spell: int, target: int | None = None) -> bytes:
    # Vanilla has no cast counter; UNIT targets use a packed GUID and a u16 mask.
    return struct.pack("<IH", spell, 0 if target is None else 2) + (
        b"" if target is None else pack_guid(target)
    )


def cast_spell_gameobject(spell: int, gameobject: int) -> bytes:
    # TARGET_FLAG_GAMEOBJECT = 0x0800; the object GUID is a packed GUID in 1.12.1.
    return struct.pack("<IH", spell, 0x0800) + pack_guid(gameobject)


def cast_spell_item(spell: int, item: int) -> bytes:
    # TARGET_FLAG_ITEM = 0x0010; the item GUID is a packed GUID in 1.12.1.
    return struct.pack("<IH", spell, 0x0010) + pack_guid(item)


def use_item(
    bag_index: int,
    bag_slot: int,
    spell_index: int = 0,
    target: int | None = None,
    *,
    target_flags: int | None = None,
) -> bytes:
    # Vanilla has no cast counter. Targets use a packed GUID and a u16 mask.
    flags = 0
    if target is not None:
        flags = TARGET_FLAG_UNIT if target_flags is None else target_flags
    return struct.pack("<BBBH", bag_index, bag_slot, spell_index, flags) + (
        b"" if target is None else pack_guid(target)
    )


def destroy_item(bag_index: int, bag_slot: int, amount: int = 1) -> bytes:
    # 1.12 sends six bytes; the trailing three fields are reserved zeroes.
    return struct.pack("<BBBBBB", bag_index, bag_slot, amount, 0, 0, 0)


def auto_equip_item(bag_index: int, bag_slot: int) -> bytes:
    return struct.pack("<BB", bag_index, bag_slot)


def swap_item(dest_bag: int, dest_slot: int, src_bag: int, src_slot: int) -> bytes:
    return struct.pack("<BBBB", dest_bag, dest_slot, src_bag, src_slot)


def sell_item(vendor: int, item: int, amount: int = 1) -> bytes:
    return struct.pack("<QQB", vendor, item, amount)


def buy_item(vendor: int, item: int, bundles: int = 1) -> bytes:
    return struct.pack("<QIBB", vendor, item, bundles, 0)


def buyback_item(vendor: int, slot: int) -> bytes:
    return struct.pack("<QI", vendor, slot)


def repair_item(vendor: int, item: int = 0) -> bytes:
    return struct.pack("<QQ", vendor, item)


def trainer_spell(guid: int, offer: int) -> bytes:
    return struct.pack("<QI", guid, offer)


def learn_talent(talent: int, requested_rank: int) -> bytes:
    return struct.pack("<II", talent, requested_rank)


def quest_at(guid: int, quest: int) -> bytes:
    return struct.pack("<QI", guid, quest)


def quest_reward(guid: int, quest: int, choice: int) -> bytes:
    return struct.pack("<QII", guid, quest, choice)


def gossip_option(guid: int, option: int, code: str | None = None) -> bytes:
    return struct.pack("<QI", guid, option) + (cstring(code) if code is not None else b"")


def send_mail(
    mailbox: int,
    recipient: str,
    subject: str,
    body: str,
    money: int = 0,
    item: int = 0,
    cod: int = 0,
) -> bytes:
    # Stationery 41 (ordinary mail), no package, one attachment at most. Build 5875
    # ends with a reserved u64 AND a u8; the generated writer omits the last byte.
    return (
        guid_body(mailbox)
        + cstring(recipient)
        + cstring(subject)
        + cstring(body)
        + struct.pack("<IIQIIQB", 41, 0, item, money, cod, 0, 0)
    )


def auction_sell_item(
    auctioneer: int,
    item: int,
    starting_bid: int,
    buyout: int,
    duration_minutes: int,
) -> bytes:
    return struct.pack("<QQIII", auctioneer, item, starting_bid, buyout, duration_minutes)


def auction_remove_item(auctioneer: int, auction_id: int) -> bytes:
    return struct.pack("<QI", auctioneer, auction_id)


def auction_list_items(
    auctioneer: int,
    *,
    start: int = 0,
    name: str = "",
    min_level: int = 0,
    max_level: int = 0,
    item_slot: int = 0xFFFFFFFF,
    main_category: int = 0xFFFFFFFF,
    sub_category: int = 0xFFFFFFFF,
    quality: int = 0xFFFFFFFF,
    usable: int = 0,
) -> bytes:
    return (
        struct.pack("<QI", auctioneer, start)
        + cstring(name)
        + struct.pack(
            "<BBIIIIB",
            min_level,
            max_level,
            item_slot,
            main_category,
            sub_category,
            quality,
            usable,
        )
    )


def auction_list_owner_items(auctioneer: int, start: int = 0) -> bytes:
    return struct.pack("<QI", auctioneer, start)


def auction_list_bidder_items(
    auctioneer: int, start: int = 0, outbid_ids: list[int] | None = None
) -> bytes:
    outbid_ids = list(outbid_ids or [])
    return struct.pack("<QII", auctioneer, start, len(outbid_ids)) + b"".join(
        struct.pack("<I", auction_id) for auction_id in outbid_ids
    )


def auction_place_bid(auctioneer: int, auction_id: int, price: int) -> bytes:
    return struct.pack("<QII", auctioneer, auction_id, price)


def activate_taxi(flightmaster: int, source_node: int, destination_node: int) -> bytes:
    return struct.pack("<QII", flightmaster, source_node, destination_node)


def creature_query(entry: int, guid: int) -> bytes:
    return struct.pack("<IQ", entry, guid)


def item_query(entry: int, guid: int) -> bytes:
    return struct.pack("<IQ", entry, guid)


def gameobject_query(entry: int, guid: int) -> bytes:
    return struct.pack("<IQ", entry, guid)


def area_trigger(trigger_id: int) -> bytes:
    return struct.pack("<I", trigger_id)


def page_text_query(page_id: int, guid: int) -> bytes:
    return struct.pack("<IQ", page_id, guid)


def say(message: str, language: int) -> bytes:
    return struct.pack("<II", CHAT_SAY, language) + cstring(message)


def whisper(recipient: str, message: str, language: int) -> bytes:
    if not (2 <= len(recipient) <= 12 and recipient.isalpha()):
        raise ValueError("expected a character name")
    if not message.strip() or len(message.encode()) > 255 or not message.isprintable():
        raise ValueError("expected a single chat message of up to 255 bytes")
    return struct.pack("<II", CHAT_WHISPER, language) + cstring(recipient) + cstring(message)


def join_channel(channel: str, password: str = "") -> bytes:
    return cstring(channel) + cstring(password)


def channel_message(channel: str, message: str, language: int = LANG_COMMON) -> bytes:
    return struct.pack("<II", CHAT_CHANNEL, language) + cstring(channel) + cstring(message)


def ping(sequence: int, latency_ms: int) -> bytes:
    return struct.pack("<II", sequence, latency_ms)


def raid_target(icon: int, guid: int) -> bytes:
    return struct.pack("<BQ", icon, guid)


@dataclass
class MovementInfo:
    """The movement block every client movement message carries (no swimming/falling)."""

    x: float
    y: float
    z: float
    orientation: float
    timestamp: int
    flags: int = MOVEFLAG_NONE
    fall_time: int = 0
    extra: bytes = field(default=b"", repr=False)
    transport_guid: int | None = None
    transport_x: float = 0.0
    transport_y: float = 0.0
    transport_z: float = 0.0
    transport_orientation: float = 0.0

    def pack(self) -> bytes:
        parts = [
            struct.pack(
                "<IIffff",
                self.flags,
                self.timestamp & 0xFFFFFFFF,
                self.x,
                self.y,
                self.z,
                self.orientation,
            )
        ]
        if self.flags & MOVEFLAG_ONTRANSPORT:
            parts.append(
                struct.pack(
                    "<Qffff",
                    self.transport_guid or 0,
                    self.transport_x,
                    self.transport_y,
                    self.transport_z,
                    self.transport_orientation,
                )
            )
        parts.append(struct.pack("<I", self.fall_time & 0xFFFFFFFF))
        parts.append(self.extra)
        return b"".join(parts)

    @classmethod
    def unpack(cls, body: bytes) -> MovementInfo:
        flags, timestamp, x, y, z, orientation = struct.unpack_from("<IIffff", body)
        offset = 24
        transport_guid = None
        transport_x = transport_y = transport_z = transport_orientation = 0.0
        if flags & MOVEFLAG_ONTRANSPORT:
            (
                transport_guid,
                transport_x,
                transport_y,
                transport_z,
                transport_orientation,
            ) = struct.unpack_from("<Qffff", body, offset)
            offset += 24
        (fall_time,) = struct.unpack_from("<I", body, offset)
        offset += 4
        return cls(
            x,
            y,
            z,
            orientation,
            timestamp,
            flags,
            fall_time,
            body[offset:],
            transport_guid,
            transport_x,
            transport_y,
            transport_z,
            transport_orientation,
        )


def teleport_ack(guid: int, counter: int, timestamp: int) -> bytes:
    """MSG_MOVE_TELEPORT_ACK uses a full ObjectGuid, counter and client time."""
    return guid_body(guid) + struct.pack("<II", counter, timestamp & 0xFFFFFFFF)


def forced_movement_ack(
    guid: int, counter: int, info: MovementInfo, value: float | int | None = None
) -> bytes:
    """Acknowledge a server-directed speed or movement-state change.

    In 1.12.1 these packets use a full GUID and the client's current movement
    block. Speed changes append the accepted speed as a float; flag changes
    append whether the state was applied as a u32.
    """
    body = guid_body(guid) + struct.pack("<I", counter) + info.pack()
    if value is None:
        return body
    if isinstance(value, float):
        return body + struct.pack("<f", value)
    return body + struct.pack("<I", value)


def pack_guid(guid: int) -> bytes:
    """Packed GUID: a mask byte, then only the non-zero bytes."""
    mask = 0
    data = bytearray()
    for i in range(8):
        byte = (guid >> (8 * i)) & 0xFF
        if byte:
            mask |= 1 << i
            data.append(byte)
    return bytes([mask]) + bytes(data)

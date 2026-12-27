"""World server connection: framing, header encryption and the auth handshake.

Server headers are 4 bytes (u16 big-endian size including the opcode, u16
opcode); client headers are 6 bytes (u16 big-endian size, u32 opcode). After
the handshake both are encrypted with the 1.12 header cipher from `wow_srp`.

Message bodies from the server are parsed with `wow_world_messages.vanilla`.
A body that fails to parse, or an opcode it does not know, still arrives as a
`Packet` with its raw bytes, so one bad message never desynchronizes the stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
import zlib
from dataclasses import dataclass
from typing import Any

import wow_srp
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.auth import CLIENT_BUILD, LoginSession
from wowswarm.client.combat import CastResult, MeleeUpdate, SpellDamage
from wowswarm.client.factions import REPUTATION_PACKETS, reputation_rows
from wowswarm.client.items import ItemQueryResponse, SellItemResponse
from wowswarm.client.loot import LootResponse
from wowswarm.client.mail import MailResult
from wowswarm.client.party import read_party_member_stats
from wowswarm.client.quests import QuestDialog, read_quest_info, read_xp_gain

SMSG_AUTH_CHALLENGE = 0x1EC
SMSG_AUTH_RESPONSE = 0x1EE
AUTH_OK = 0x0C


def _known_character_flags() -> int:
    mask = 0
    for flag in wm.CharacterFlags:
        mask |= flag.value
    return mask


KNOWN_CHARACTER_FLAGS = _known_character_flags()


class WorldError(Exception):
    pass


@dataclass
class Packet:
    opcode: int
    body: bytes
    message: Any = None  # the parsed wow_world_messages object, if parsing worked
    error: str | None = None

    @property
    def name(self) -> str:
        cls = wm.server_opcodes.get(self.opcode)
        return cls.__name__ if cls else f"0x{self.opcode:04X}"


@dataclass
class CompressedMoves:
    packets: list[Packet]


async def _read_movement_block(reader: asyncio.StreamReader) -> wm.MovementBlock:
    """Read a 1.12.1 movement block.

    The generated parser checks the obsolete ``ON_TRANSPORT`` bit and treats the
    living-unit transport GUID as packed.  VMaNGOS sets ``ONTRANSPORT`` and
    writes the full eight-byte ObjectGuid followed by the four local transport
    floats, so using the generated parser shifts every later field, including
    the run speed and update mask of a player changing maps aboard a ship.
    """
    values: dict[str, Any] = {}
    update_flag = wm.UpdateFlag(await wm.read_int(reader, 1))

    if wm.UpdateFlag.LIVING in update_flag:
        flags = wm.MovementFlags(await wm.read_int(reader, 4))
        values["flags"] = flags
        values["timestamp"] = await wm.read_int(reader, 4)
        values["living_position"] = await wm.Vector3d.read(reader)
        values["living_orientation"] = await wm.read_float(reader)

        if wm.MovementFlags.ONTRANSPORT in flags:
            values["transport_guid"] = await wm.read_int(reader, 8)
            values["transport_position"] = await wm.Vector3d.read(reader)
            values["transport_orientation"] = await wm.read_float(reader)

        if wm.MovementFlags.SWIMMING in flags:
            values["pitch"] = await wm.read_float(reader)

        values["fall_time"] = await wm.read_float(reader)
        if wm.MovementFlags.JUMPING in flags:
            values["z_speed"] = await wm.read_float(reader)
            values["cos_angle"] = await wm.read_float(reader)
            values["sin_angle"] = await wm.read_float(reader)
            values["xy_speed"] = await wm.read_float(reader)
        if wm.MovementFlags.SPLINE_ELEVATION in flags:
            values["spline_elevation"] = await wm.read_float(reader)

        values["walking_speed"] = await wm.read_float(reader)
        values["running_speed"] = await wm.read_float(reader)
        values["backwards_running_speed"] = await wm.read_float(reader)
        values["swimming_speed"] = await wm.read_float(reader)
        values["backwards_swimming_speed"] = await wm.read_float(reader)
        values["turn_rate"] = await wm.read_float(reader)

        if wm.MovementFlags.SPLINE_ENABLED in flags:
            spline_flags = wm.SplineFlag(await wm.read_int(reader, 4))
            values["spline_flags"] = spline_flags
            if wm.SplineFlag.FINAL_ANGLE in spline_flags:
                values["angle"] = await wm.read_float(reader)
            elif wm.SplineFlag.FINAL_TARGET in spline_flags:
                values["target"] = await wm.read_int(reader, 8)
            elif wm.SplineFlag.FINAL_POINT in spline_flags:
                values["spline_final_point"] = await wm.Vector3d.read(reader)
            values["time_passed"] = await wm.read_int(reader, 4)
            values["duration"] = await wm.read_int(reader, 4)
            values["id"] = await wm.read_int(reader, 4)
            amount_of_nodes = await wm.read_int(reader, 4)
            values["nodes"] = [await wm.Vector3d.read(reader) for _ in range(amount_of_nodes)]
            values["final_node"] = await wm.Vector3d.read(reader)
    elif wm.UpdateFlag.HAS_POSITION in update_flag:
        values["position"] = await wm.Vector3d.read(reader)
        values["orientation"] = await wm.read_float(reader)

    if wm.UpdateFlag.HIGH_GUID in update_flag:
        values["unknown0"] = await wm.read_int(reader, 4)
    if wm.UpdateFlag.ALL in update_flag:
        values["unknown1"] = await wm.read_int(reader, 4)
    if wm.UpdateFlag.MELEE_ATTACKING in update_flag:
        values["guid"] = await wm.read_packed_guid(reader)
    if wm.UpdateFlag.TRANSPORT in update_flag:
        values["transport_progress_in_ms"] = await wm.read_int(reader, 4)

    return wm.MovementBlock(update_flag=update_flag, **values)


# Both regular and compressed SMSG_UPDATE_OBJECT readers call this classmethod.
wm.MovementBlock.read = staticmethod(_read_movement_block)


async def parse_body(opcode: int, body: bytes) -> Packet:
    cls = wm.server_opcodes.get(opcode)
    if cls is None:
        return Packet(opcode, body, error="unknown opcode")
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    try:
        if opcode in REPUTATION_PACKETS:
            message = reputation_rows(opcode, body)
        elif opcode == 0x123:
            (message,) = struct.unpack("<I", body)
        elif opcode == 0x2FB:
            (size,) = struct.unpack_from("<I", body)
            if size > 900_000:
                raise ValueError("compressed movement batch too large")
            decompressor = zlib.decompressobj()
            data = decompressor.decompress(body[4:], size + 1)
            if len(data) != size or not decompressor.eof or decompressor.unused_data:
                raise ValueError("invalid compressed movement size")
            moves = []
            offset = 0
            while offset < size:
                length = data[offset]  # opcode + body, excludes this length byte
                if length < 2 or offset + 1 + length > size:
                    raise ValueError("invalid batched movement length")
                (inner_opcode,) = struct.unpack_from("<H", data, offset + 1)
                if inner_opcode == opcode:
                    raise ValueError("nested compressed movement")
                moves.append(await parse_body(inner_opcode, data[offset + 3 : offset + 1 + length]))
                offset += length + 1
            message = CompressedMoves(moves)
        elif (
            opcode == 0xDD
            and len(body) >= 1 + body[0].bit_count() + 17
            and (body[1 + body[0].bit_count() + 16] == wm.MonsterMoveType.STOP.value)
        ):
            # STOP ends after move_type; it has no flags, duration or path.
            guid = await wm.read_packed_guid(reader)
            point = await wm.Vector3d.read(reader)
            spline_id = await wm.read_int(reader, 4)
            await wm.read_int(reader, 1)
            if not reader.at_eof():
                raise ValueError("trailing monster stop bytes")
            message = wm.SMSG_MONSTER_MOVE(
                guid,
                point,
                spline_id,
                wm.MonsterMoveType.STOP,
                wm.SplineFlag(0),
                0,
                wm.MonsterMoveSpline([]),
            )
        elif opcode == 0x160:
            message = LootResponse.unpack(body)
        elif opcode == 0x058:
            message = ItemQueryResponse.unpack(body)
        elif opcode == 0x1A1:
            message = SellItemResponse.unpack(body)
        elif opcode == 0x1D0:
            message = await read_xp_gain(reader)
        elif opcode == 0x05D:
            message = await read_quest_info(reader)
        elif opcode == 0x05F:
            message = await read_gameobject_query_response(reader)
        elif opcode == 0x239:
            message = await MailResult.read(reader)
        elif opcode in (0x188, 0x18D):
            message = await QuestDialog.read(reader, offer=opcode == 0x18D)
        elif opcode in (0x07E, 0x2F2):
            message = await read_party_member_stats(reader)
        elif opcode == 0x130:
            message = await CastResult.read(reader)
        elif opcode == 0x3B:
            message = await read_character_enum(reader)
        elif opcode == 0x133:
            # CMaNGOS sends SMSG_SPELL_FAILURE with a packed GUID, while the
            # generated 1.12.1 definition reads a fixed 8-byte GUID. The
            # generated parser otherwise drops interrupt notifications from
            # gathering and crafting casts as unparsed packets.
            guid = await wm.read_packed_guid(reader)
            spell = await wm.read_int(reader, 4)
            result = wm.SpellCastResult(await wm.read_int(reader, 1))
            if not reader.at_eof():
                raise ValueError("trailing spell failure bytes")
            message = wm.SMSG_SPELL_FAILURE(guid=guid, spell=spell, result=result)
        elif opcode in (0x14A, 0x250):
            combat_reader = MeleeUpdate if opcode == 0x14A else SpellDamage
            message = await combat_reader.read(reader)
            if not reader.at_eof():
                raise ValueError("trailing combat message bytes")
        elif opcode in (0xE8, 0xEA):
            # The generated 1.12.1 definitions read a full u64 GUID, while the
            # server sends these controller packets with a packed GUID followed
            # by the movement counter. A failed parse would leave the server
            # waiting for the forced-root acknowledgement.
            guid = await wm.read_packed_guid(reader)
            counter = await wm.read_int(reader, 4)
            if not reader.at_eof():
                raise ValueError("trailing forced movement bytes")
            message = cls(guid=guid, counter=counter)
        elif opcode == 0x31A:
            # The root spline notification has the same generated-layout
            # mismatch, although it is informational and needs no ACK.
            guid = await wm.read_packed_guid(reader)
            if not reader.at_eof():
                raise ValueError("trailing spline root bytes")
            message = cls(guid=guid)
        else:
            message = await cls.read(reader, len(body))
    except Exception as exc:  # generated parsers raise all sorts of errors on bad input
        return Packet(opcode, body, error=f"{type(exc).__name__}: {exc}")
    return Packet(opcode, body, message=message)


async def read_character_enum(reader: asyncio.StreamReader) -> wm.SMSG_CHAR_ENUM:
    """Read the 1.12 character list while tolerating server-side flag bits.

    The generated enum rejects unknown CharacterFlags values even though VMaNGOS
    can send extra bits (for example 0x2). Those bits do not affect the headless
    client, so retain every known flag and ignore the rest instead of dropping
    the whole character list.
    """
    count = await wm.read_int(reader, 1)
    characters = []
    for _ in range(count):
        guid = await wm.read_int(reader, 8)
        name = await wm.read_cstring(reader)
        race = wm.Race(await wm.read_int(reader, 1))
        class_type = wm.Class(await wm.read_int(reader, 1))
        gender = wm.Gender(await wm.read_int(reader, 1))
        skin = await wm.read_int(reader, 1)
        face = await wm.read_int(reader, 1)
        hair_style = await wm.read_int(reader, 1)
        hair_color = await wm.read_int(reader, 1)
        facial_hair = await wm.read_int(reader, 1)
        level = await wm.read_int(reader, 1)
        area = wm.Area(await wm.read_int(reader, 4))
        map_id = wm.Map(await wm.read_int(reader, 4))
        position = await wm.Vector3d.read(reader)
        guild_id = await wm.read_int(reader, 4)
        raw_flags = await wm.read_int(reader, 4)
        flags = wm.CharacterFlags(raw_flags & KNOWN_CHARACTER_FLAGS)
        first_login = await wm.read_bool(reader, 1)
        pet_display_id = await wm.read_int(reader, 4)
        pet_level = await wm.read_int(reader, 4)
        pet_family = wm.CreatureFamily(await wm.read_int(reader, 4))
        equipment = [await wm.CharacterGear.read(reader) for _ in range(19)]
        await wm.read_int(reader, 4)
        await wm.read_int(reader, 1)
        characters.append(
            wm.Character(
                guid=guid,
                name=name,
                race=race,
                class_type=class_type,
                gender=gender,
                skin=skin,
                face=face,
                hair_style=hair_style,
                hair_color=hair_color,
                facial_hair=facial_hair,
                level=level,
                area=area,
                map=map_id,
                position=position,
                guild_id=guild_id,
                flags=flags,
                first_login=first_login,
                pet_display_id=pet_display_id,
                pet_level=pet_level,
                pet_family=pet_family,
                equipment=equipment,
            )
        )
    if not reader.at_eof():
        raise ValueError("trailing character enum bytes")
    return wm.SMSG_CHAR_ENUM(characters=characters)


async def read_gameobject_query_response(reader: asyncio.StreamReader):
    """Read the 1.12 query reply, including all template data slots.

    The generated vanilla definition stops after six data fields, while the
    server sends the full game-object data union. Read through EOF so readable
    page slots beyond the generated prefix remain available to the client.
    """
    entry = await wm.read_int(reader, 4)
    if reader.at_eof():
        return wm.SMSG_GAMEOBJECT_QUERY_RESPONSE(
            entry_id=entry,
            info_type=None,
            display_id=None,
            name1=None,
            name2=None,
            name3=None,
            name4=None,
            name5=None,
            raw_data=None,
        )
    info_type = await wm.read_int(reader, 4)
    display_id = await wm.read_int(reader, 4)
    names = [await wm.read_cstring(reader) for _ in range(5)]
    raw_data = []
    while not reader.at_eof():
        raw_data.append(await wm.read_int(reader, 4))
    if len(raw_data) < 6:
        raise ValueError("truncated gameobject query response")
    return wm.SMSG_GAMEOBJECT_QUERY_RESPONSE(
        entry_id=entry,
        info_type=info_type,
        display_id=display_id,
        name1=names[0],
        name2=names[1],
        name3=names[2],
        name4=names[3],
        name5=names[4],
        raw_data=raw_data,
    )


class WorldConnection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._crypto: wow_srp.VanillaHeaderCrypto | None = None

    @classmethod
    async def open(
        cls, host: str, port: int, session: LoginSession, timeout: float = 15.0
    ) -> WorldConnection:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        conn = cls(reader, writer)
        try:
            await asyncio.wait_for(conn._handshake(session), timeout)
        except BaseException:
            await conn.close()
            raise
        return conn

    async def _handshake(self, session: LoginSession) -> None:
        challenge = await self.recv()
        if challenge.opcode != SMSG_AUTH_CHALLENGE:
            raise WorldError(f"expected SMSG_AUTH_CHALLENGE, got {challenge.name}")
        (server_seed,) = struct.unpack_from("<I", challenge.body)

        seed = wow_srp.VanillaProofSeed()
        proof, crypto = seed.into_client_header_crypto(
            session.username, session.session_key, server_seed
        )
        self.send(
            packets.CMSG_AUTH_SESSION,
            packets.auth_session(CLIENT_BUILD, session.username, seed.seed(), bytes(proof)),
        )
        self._crypto = crypto

        response = await self.recv()
        if response.opcode != SMSG_AUTH_RESPONSE:
            raise WorldError(f"expected SMSG_AUTH_RESPONSE, got {response.name}")
        if not response.body or response.body[0] != AUTH_OK:
            code = response.body[0] if response.body else None
            raise WorldError(f"world server refused the session (result {code})")

    def send(self, opcode: int, body: bytes = b"") -> None:
        size = len(body) + 4
        if size > 0xFFFF:
            raise ValueError("client messages are limited to 64 KiB")
        if self._crypto is None:
            header = struct.pack(">H", size) + struct.pack("<I", opcode)
        else:
            header = bytes(self._crypto.encrypt_client_header(size, opcode))
        self._writer.write(header + body)

    async def drain(self) -> None:
        await self._writer.drain()

    async def recv(self) -> Packet:
        header = await self._reader.readexactly(4)
        if self._crypto is None:
            (size,) = struct.unpack_from(">H", header)
            (opcode,) = struct.unpack_from("<H", header, 2)
        else:
            size, opcode = self._crypto.decrypt_server_header(header)
        body = await self._reader.readexactly(size - 2)
        return await parse_body(opcode, body)

    async def close(self) -> None:
        self._writer.close()
        with contextlib.suppress(OSError):
            await self._writer.wait_closed()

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
from dataclasses import dataclass
from typing import Any

import wow_srp
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.auth import CLIENT_BUILD, LoginSession

SMSG_AUTH_CHALLENGE = 0x1EC
SMSG_AUTH_RESPONSE = 0x1EE
AUTH_OK = 0x0C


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


async def parse_body(opcode: int, body: bytes) -> Packet:
    cls = wm.server_opcodes.get(opcode)
    if cls is None:
        return Packet(opcode, body, error="unknown opcode")
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    try:
        message = await cls.read(reader, len(body))
    except Exception as exc:  # generated parsers raise all sorts of errors on bad input
        return Packet(opcode, body, error=f"{type(exc).__name__}: {exc}")
    return Packet(opcode, body, message=message)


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

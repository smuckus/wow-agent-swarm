"""Login server (realmd) client for 1.12.1: SRP6 logon and the realm list.

The message layouts follow https://gtker.com/wow_messages/ (protocol version 3).
The cryptography comes from `wow_srp`.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
from dataclasses import dataclass

import wow_srp

from wowswarm.client.integrity import integrity_hash, integrity_proof

CMD_AUTH_LOGON_CHALLENGE = 0x00
CMD_AUTH_LOGON_PROOF = 0x01
CMD_REALM_LIST = 0x10

PROTOCOL_VERSION = 3
CLIENT_VERSION = (1, 12, 1)
CLIENT_BUILD = 5875

LOGIN_RESULTS = {
    0x00: "success",
    0x03: "account banned",
    0x04: "unknown account",
    0x05: "incorrect password",
    0x06: "account already online",
    0x07: "no game time",
    0x08: "database busy",
    0x09: "invalid version",
    0x0A: "download file",
    0x0C: "account suspended",
    0x10: "login rate limited",
}


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Realm:
    name: str
    address: str  # "host:port" of the world server
    realm_type: int
    flags: int
    population: float
    characters: int
    timezone: int
    realm_id: int

    @property
    def host_port(self) -> tuple[str, int]:
        host, _, port = self.address.rpartition(":")
        return host, int(port)


@dataclass(frozen=True)
class LoginSession:
    username: str  # upper case, as the server stores it
    session_key: bytes  # 40 bytes, needed by the world server handshake
    realms: list[Realm]


def _fourcc(text: str) -> bytes:
    """Four-character codes are sent as little-endian u32, i.e. reversed and NUL-padded."""
    return text.encode("ascii")[::-1].ljust(4, b"\0")


def build_logon_challenge(username: str) -> bytes:
    name = username.encode("ascii")
    if not 1 <= len(name) <= 16:
        raise ValueError("account names are 1-16 characters")
    body = (
        _fourcc("WoW")
        + bytes(CLIENT_VERSION)
        + struct.pack("<H", CLIENT_BUILD)
        + _fourcc("x86")
        + _fourcc("Win")
        + _fourcc("enUS")
        + struct.pack("<I", 0)  # UTC offset in minutes
        + bytes([127, 0, 0, 1])  # client IP; the server does not rely on it
        + bytes([len(name)])
        + name
    )
    return struct.pack("<BBH", CMD_AUTH_LOGON_CHALLENGE, PROTOCOL_VERSION, len(body)) + body


def parse_realm_list(body: bytes) -> list[Realm]:
    """Parse a CMD_REALM_LIST reply body (after the command byte and u16 size)."""
    offset = 4  # unknown u32
    (count,) = struct.unpack_from("<B", body, offset)
    offset += 1
    realms = []
    for _ in range(count):
        realm_type, flags = struct.unpack_from("<IB", body, offset)
        offset += 5
        name, offset = _cstring(body, offset)
        address, offset = _cstring(body, offset)
        population, characters, timezone, realm_id = struct.unpack_from("<fBBB", body, offset)
        offset += 7
        realms.append(
            Realm(name, address, realm_type, flags, population, characters, timezone, realm_id)
        )
    return realms


def _cstring(data: bytes, offset: int) -> tuple[str, int]:
    end = data.index(b"\0", offset)
    return data[offset:end].decode("utf-8", errors="replace"), end + 1


async def login(
    host: str,
    port: int,
    username: str,
    password: str,
    client_dir: str | None = None,
    timeout: float = 15.0,
) -> LoginSession:
    """Authenticate with the login server and fetch the realm list.

    `client_dir` is a 1.12.1 client folder used for the integrity proof (see
    `integrity.py`); without it the server must run with `StrictVersionCheck = 0`.
    """
    username = username.upper()
    password = password.upper()  # the 1.12 client upper-cases both before hashing
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        return await asyncio.wait_for(
            _login(reader, writer, username, password, client_dir), timeout
        )
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def _login(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    username: str,
    password: str,
    client_dir: str | None,
) -> LoginSession:
    writer.write(build_logon_challenge(username))
    await writer.drain()

    cmd, _protocol, result = await reader.readexactly(3)
    if cmd != CMD_AUTH_LOGON_CHALLENGE:
        raise AuthError(f"unexpected reply 0x{cmd:02x} to the logon challenge")
    if result != 0:
        raise AuthError(f"login refused: {LOGIN_RESULTS.get(result, hex(result))}")

    server_public_key = await reader.readexactly(32)
    (g_len,) = await reader.readexactly(1)
    generator = int.from_bytes(await reader.readexactly(g_len), "little")
    (n_len,) = await reader.readexactly(1)
    large_safe_prime = await reader.readexactly(n_len)
    salt = await reader.readexactly(32)
    version_challenge = await reader.readexactly(16)
    (security_flags,) = await reader.readexactly(1)
    if security_flags:
        raise AuthError(f"account needs extra security (flags 0x{security_flags:02x})")

    try:
        challenge = wow_srp.SrpClientChallenge(
            username, password, generator, large_safe_prime, server_public_key, salt
        )
    except Exception as exc:  # wow_srp raises on an invalid server public key
        raise AuthError(f"invalid SRP parameters from the server: {exc}") from exc

    client_public_key = bytes(challenge.client_public_key())
    integrity = integrity_hash(client_dir, version_challenge) if client_dir else None
    writer.write(
        bytes([CMD_AUTH_LOGON_PROOF])
        + client_public_key
        + bytes(challenge.client_proof())
        + integrity_proof(client_public_key, integrity)
        + bytes([0, 0])  # number of telemetry keys, security flags
    )
    await writer.drain()

    cmd, result = await reader.readexactly(2)
    if cmd != CMD_AUTH_LOGON_PROOF:
        raise AuthError(f"unexpected reply 0x{cmd:02x} to the logon proof")
    if result != 0:
        raise AuthError(f"login refused: {LOGIN_RESULTS.get(result, hex(result))}")
    server_proof = await reader.readexactly(20)
    await reader.readexactly(4)  # hardware survey id
    client = challenge.verify_server_proof(server_proof)
    if client is None:
        raise AuthError("the server's proof is wrong: it does not know this password")

    writer.write(bytes([CMD_REALM_LIST]) + bytes(4))
    await writer.drain()
    (cmd,) = await reader.readexactly(1)
    if cmd != CMD_REALM_LIST:
        raise AuthError(f"unexpected reply 0x{cmd:02x} to the realm list request")
    (size,) = struct.unpack("<H", await reader.readexactly(2))
    realms = parse_realm_list(await reader.readexactly(size))

    return LoginSession(username=username, session_key=bytes(client.session_key()), realms=realms)

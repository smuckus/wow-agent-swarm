import struct

import pytest

from wowswarm.client.auth import build_logon_challenge, parse_realm_list
from wowswarm.client.integrity import integrity_hash, integrity_proof


def test_logon_challenge_layout():
    data = build_logon_challenge("ALICE")
    cmd, protocol, size = struct.unpack_from("<BBH", data)
    assert (cmd, protocol) == (0x00, 3)
    assert size == len(data) - 4 == 30 + len("ALICE")
    body = data[4:]
    assert body[0:4] == b"WoW\x00"
    assert tuple(body[4:7]) == (1, 12, 1)
    assert struct.unpack_from("<H", body, 7)[0] == 5875
    assert body[9:13] == b"68x\0"  # "x86" as a little-endian four-character code
    assert body[-6:] == bytes([5]) + b"ALICE"


def test_logon_challenge_rejects_long_names():
    with pytest.raises(ValueError):
        build_logon_challenge("A" * 17)


def test_parse_realm_list():
    realm = (
        struct.pack("<IB", 1, 0)
        + b"Agent Swarm\x00127.0.0.1:8085\x00"
        + struct.pack("<fBBB", 0.5, 2, 1, 7)
    )
    body = struct.pack("<IB", 0, 1) + realm + b"\x02\x00"
    (r,) = parse_realm_list(body)
    assert (r.name, r.host_port, r.characters, r.realm_id) == (
        "Agent Swarm",
        ("127.0.0.1", 8085),
        2,
        7,
    )


def test_integrity_proof_without_client_files_is_zero():
    assert integrity_proof(b"A" * 32, None) == bytes(20)


def test_integrity_hash_covers_all_client_files_in_order(tmp_path):
    names = ["WoW.exe", "fmod.dll", "ijl15.dll", "dbghelp.dll", "unicows.dll"]
    for i, name in enumerate(names):
        (tmp_path / name).write_bytes(bytes([i]) * 10)
    first = integrity_hash(tmp_path, b"k" * 16)
    assert len(first) == 20
    assert integrity_hash(tmp_path, b"j" * 16) != first  # keyed by the server challenge


def test_integrity_hash_reports_missing_files(tmp_path):
    with pytest.raises(FileNotFoundError):
        integrity_hash(tmp_path / "nowhere", b"k" * 16)

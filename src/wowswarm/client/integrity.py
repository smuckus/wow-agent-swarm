"""The client-integrity proof that a 1.12.1 Windows client sends during logon.

The client hashes its own executable files with HMAC-SHA1, keyed by a 16-byte
challenge from the login server, and then proves knowledge of that value:
proof = SHA1(A || HMAC). With `StrictVersionCheck` the server compares it with
the value it expects for build 5875, so headless clients compute it from the
same files of the owner's client. Nothing derived from those files is stored
in this repository.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
from pathlib import Path

# The files a 1.12.1 Windows client hashes, in order.
INTEGRITY_FILES = ("WoW.exe", "fmod.dll", "ijl15.dll", "dbghelp.dll", "unicows.dll")


@functools.lru_cache(maxsize=4)
def _client_files(client_dir: str) -> bytes:
    base = Path(client_dir)
    missing = [name for name in INTEGRITY_FILES if not (base / name).is_file()]
    if missing:
        raise FileNotFoundError(f"client folder {client_dir!r} lacks {', '.join(missing)}")
    return b"".join((base / name).read_bytes() for name in INTEGRITY_FILES)


def integrity_hash(client_dir: str | Path, challenge: bytes) -> bytes:
    return hmac.new(challenge, _client_files(str(client_dir)), hashlib.sha1).digest()


def integrity_proof(client_public_key: bytes, integrity: bytes | None) -> bytes:
    """What goes into the logon proof; 20 zero bytes when no client files are available."""
    if integrity is None:
        return bytes(20)
    return hashlib.sha1(client_public_key + integrity).digest()

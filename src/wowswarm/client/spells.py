"""Read static spell metadata from the local 1.12.1 client DBC.

Callers pass spell IDs observed in the character's spellbook or trainer
dialog. This lookup gives those IDs names and costs from the local client data.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class SpellInfo:
    id: int
    name: str
    rank: str
    description: str
    passive: bool
    power_type: str = ""
    power_cost: int = 0


POWER_TYPES = {
    0: "mana",
    1: "rage",
    2: "focus",
    3: "energy",
    4: "happiness",
    5: "health",
}


def _read_string(strings: bytes, offset: int) -> str:
    if offset <= 0 or offset >= len(strings):
        return ""
    end = strings.find(b"\0", offset)
    if end == -1:
        return ""
    return strings[offset:end].decode("utf-8", "replace")


def read_spell_catalog(path: Path) -> dict[int, SpellInfo]:
    """Read the fields used by observations from a 1.12.1 Spell.dbc."""
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    strings_start = 20 + count * size
    if (
        magic != b"WDBC"
        or fields < 139
        or size != fields * 4
        or strings_start + string_size != len(data)
    ):
        raise ValueError("expected a 1.12.1 Spell.dbc")
    strings = data[strings_start:]
    catalog = {}
    for index in range(count):
        row = struct.unpack_from(f"<{fields}I", data, 20 + index * size)
        spell_id = int(row[0])
        name = _read_string(strings, int(row[120]))
        if not spell_id or not name:
            continue
        catalog[spell_id] = SpellInfo(
            id=spell_id,
            name=name,
            rank=_read_string(strings, int(row[129])),
            description=_read_string(strings, int(row[138])),
            # 1.12.1 Spell.dbc column 6 carries SPELL_ATTR_PASSIVE in bit 0x40.
            passive=bool(int(row[6]) & 0x40),
            # 1.12.1 Spell.dbc offsets 0x7C and 0x80 (columns 31 and 32).
            power_type=POWER_TYPES.get(int(row[31]), ""),
            power_cost=int(row[32]),
        )
    return catalog


def _default_catalog_path(data_dir: str | None) -> Path | None:
    explicit = os.environ.get("WOWSWARM_SPELL_DBC")
    if explicit:
        return Path(explicit)
    data_dir = data_dir or os.environ.get("WOWSWARM_DATA_DIR")
    if not data_dir:
        return None
    root = Path(data_dir)
    for relative in (
        Path("mangosd/extracted-data/5875/dbc/Spell.dbc"),
        Path("extracted-data/5875/dbc/Spell.dbc"),
        Path("5875/dbc/Spell.dbc"),
    ):
        candidate = root / relative
        if candidate.is_file():
            return candidate
    return None


@lru_cache(maxsize=4)
def _cached_catalog(path_text: str, mtime_ns: int) -> dict[int, SpellInfo]:
    del mtime_ns
    try:
        return read_spell_catalog(Path(path_text))
    except (OSError, ValueError, struct.error):
        return {}


def _catalog(data_dir: str | None) -> dict[int, SpellInfo]:
    path = _default_catalog_path(data_dir)
    if path is None:
        return {}
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return {}
    return _cached_catalog(str(path.resolve()), mtime_ns)


def describe_spells(spell_ids: list[int], *, data_dir: str | None = None) -> list[dict]:
    """Return detached metadata for spell ids observed from the server."""
    catalog = _catalog(data_dir)
    result = []
    for spell_id in sorted(set(spell_ids)):
        info = catalog.get(spell_id)
        result.append(
            {
                "id": spell_id,
                "name": info.name if info else "",
                "rank": info.rank if info else "",
                "description": info.description[:160] if info else "",
                "passive": info.passive if info else None,
                "power_type": info.power_type if info else "",
                "power_cost": info.power_cost if info else 0,
            }
        )
    return result

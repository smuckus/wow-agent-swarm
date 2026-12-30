"""Read static spell metadata from the local 1.12.1 client DBC.

Callers pass spell IDs observed in the character's spellbook or trainer
dialog. This lookup gives those IDs names and costs from the local client data.
"""

from __future__ import annotations

import contextlib
import math
import os
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .dbc import dbc_version


@dataclass(frozen=True)
class SpellInfo:
    id: int
    name: str
    rank: str
    description: str
    passive: bool
    power_type: str = ""
    power_cost: int = 0
    effects: tuple[int, ...] = ()
    effect_misc: tuple[int, ...] = ()
    reagents: tuple[tuple[int, int], ...] = ()
    outputs: tuple[tuple[int, int], ...] = ()
    proc_charges: int = 0
    stack_limit: int = 0
    category: int = 0
    recovery_ms: int = 0
    category_recovery_ms: int = 0
    global_category: int = 0
    global_recovery_ms: int = 0
    power_cost_percent: int = 0
    range_id: int = 0
    around_caster: bool = False
    nearby_entry: bool = False
    caster_only: bool = False
    targets_enemy: bool = False
    out_of_combat_only: bool = False
    base_heal: tuple[int, int] | None = None
    combat_target: str = ""
    cast_ms: int = 0
    radius: float = 0
    base_damage: float = 0
    periodic_damage: float = 0
    periodic_heal: float = 0
    on_swing: bool = False
    form: bool = False
    equipment_class: int = -1
    equipment_mask: int = 0

    def accepts_equipment(self, equipped) -> bool:
        """Compare the Spell.dbc requirement with packed item-query class fields."""
        if self.equipment_class < 0:
            return True
        for raw in equipped:
            if not isinstance(raw, int) or raw & 0xFFFFFFFF != self.equipment_class:
                continue
            subtype = raw >> 32
            if not self.equipment_mask or (
                0 <= subtype < 32 and self.equipment_mask & (1 << subtype)
            ):
                return True
        return False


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


def _signed32(value: int) -> int:
    return value - 0x100000000 if value & 0x80000000 else value


def _effect_table(path, fmt):
    """Optional companion DBCs. Missing records default to zero radius or cast time."""
    try:
        data = path.read_bytes()
        magic, count, fields, size, _ = struct.unpack_from("<4s4I", data)
        if magic != b"WDBC" or size != 4 * fields or size < 8:
            return {}
        return dict(struct.unpack_from("<I" + fmt, data, 20 + size * i) for i in range(count))
    except (OSError, struct.error):
        return {}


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
    casts = _effect_table(path.with_name("SpellCastTimes.dbc"), "i")
    radii = _effect_table(path.with_name("SpellRadius.dbc"), "f")
    for index in range(count):
        row = struct.unpack_from(f"<{fields}I", data, 20 + index * size)
        spell_id = int(row[0])
        name = _read_string(strings, int(row[120]))
        if not spell_id or not name:
            continue
        reagents = tuple(
            (int(item), int(count))
            for item, count in zip(row[42:50], row[50:58], strict=True)
            if _signed32(int(item)) > 0 and int(count) > 0
        )
        effects = tuple(int(value) for value in row[61:64])
        # Target 22 is the caster's location, with 15 selecting nearby enemies.
        targets = {
            (row[82 + index], row[85 + index]) for index, effect in enumerate(effects) if effect
        }
        # Vanilla implicit targets: hostile unit, caster's area, friendly
        # unit, caster or party. Do not infer combat spells from names.
        combat_target = ""
        # Bind by implicit target, independently of whether we can estimate
        # the effect magnitude (e.g. server-scripted heals).
        if not row[6] & (0x20 | 0x40 | 0x80):  # trade sublist, passive, hidden
            if any(6 in t for t in targets):
                combat_target = "enemy"
            elif targets == {(22, 15)}:
                combat_target = "area"
            elif targets and targets <= {(21, 0), (1, 0), (20, 0)}:
                combat_target = "friend" if (21, 0) in targets else "caster"

        # SpellEffects base points are stored minus one. Periodic magnitudes
        # describe one tick, not a guarantee of the full duration.
        def magnitude(i, row=row):
            return max(0, _signed32(row[76 + i]) + (1 + max(1, row[64 + i])) / 2)

        outputs = []
        heals = []
        for effect_index, effect in enumerate(effects):
            if effect == 10:  # SPELL_EFFECT_HEAL
                base = _signed32(row[76 + effect_index])
                dice = row[64 + effect_index]
                heals.append((base + 1, base + max(1, dice)))
            if effect != 24:  # SPELL_EFFECT_CREATE_ITEM
                continue
            item = int(row[103 + effect_index])
            if item <= 0:
                continue
            count = max(1, _signed32(int(row[76 + effect_index])) + int(row[67 + effect_index]))
            outputs.append((item, count))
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
            range_id=int(row[36]),
            targets_enemy=any(6 in pair for pair in targets),
            around_caster=targets == {(22, 15)},
            # Caster with a secondary scripted selection in the vicinity.
            nearby_entry=targets == {(1, 38)},
            # Target 1 is the caster. A secondary target of 9 is their home destination.
            caster_only=bool(targets) and targets <= {(1, 0), (1, 9)},
            out_of_combat_only=bool(row[6] & 0x10000000),
            base_heal=(sum(low for low, _ in heals), sum(high for _, high in heals))
            if heals
            else None,
            effects=effects,
            combat_target=combat_target,
            cast_ms=max(0, casts.get(row[18], 0)),
            radius=max(radii.get(row[i], 0) for i in range(88, 91)),
            base_damage=sum(magnitude(i) for i, e in enumerate(effects) if e in (2, 17, 58)),
            periodic_damage=sum(
                magnitude(i) for i, e in enumerate(effects) if e == 6 and row[91 + i] == 3
            ),
            periodic_heal=sum(
                magnitude(i) for i, e in enumerate(effects) if e == 6 and row[91 + i] == 8
            ),
            on_swing=bool(row[6] & (4 | 0x400)),
            form=36 in row[91:94],
            equipment_class=_signed32(row[58]),
            equipment_mask=row[59],
            effect_misc=tuple(_signed32(int(value)) for value in row[106:109]),
            reagents=reagents,
            outputs=tuple(outputs),
            proc_charges=int(row[26]),
            stack_limit=int(row[39]),
            category=int(row[2]),
            recovery_ms=int(row[19]),
            category_recovery_ms=int(row[20]),
            power_cost_percent=int(row[156]) if fields > 158 else 0,
            global_category=int(row[157]) if fields > 158 else 0,
            global_recovery_ms=int(row[158]) if fields > 158 else 0,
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
    version = dbc_version("Spell.dbc", data_dir)
    if not version:
        return {}
    path, mtime_ns = version
    return _cached_catalog(str(path), mtime_ns)


def load_spell_catalog(data_dir: str | None = None) -> dict[int, SpellInfo]:
    """Return cached spell metadata from this private client-data directory."""
    return _catalog(data_dir)


@lru_cache(maxsize=4)
def _spell_ranges(path: Path, mtime_ns: int) -> dict[int, tuple[float, float]]:
    del mtime_ns
    try:
        data = path.read_bytes()
        magic, rows, fields, size, string_size = struct.unpack_from("<4s4I", data)
        if magic != b"WDBC" or fields != 22 or size != fields * 4:
            return {}
        if 20 + rows * size + string_size != len(data):
            return {}
    except (OSError, struct.error):
        return {}
    ranges = {}
    for offset in range(20, 20 + rows * size, size):
        range_id, minimum, maximum = struct.unpack_from("<Iff", data, offset)
        if math.isfinite(minimum) and math.isfinite(maximum) and 0 <= minimum <= maximum:
            ranges[range_id] = minimum, maximum
    return ranges


def describe_spells(spell_ids: list[int], *, data_dir: str | None = None) -> list[dict]:
    """Return detached metadata for spell ids observed from the server."""
    catalog = _catalog(data_dir)
    spell_path = _default_catalog_path(data_dir)
    ranges = {}
    if spell_path is not None:
        range_path = spell_path.with_name("SpellRange.dbc")
        with contextlib.suppress(OSError):
            ranges = _spell_ranges(range_path, range_path.stat().st_mtime_ns)
    result = []
    for spell_id in sorted(set(spell_ids)):
        info = catalog.get(spell_id)
        bounds = ranges.get(info.range_id) if info else None
        result.append(
            {
                "id": spell_id,
                "name": info.name if info else "",
                "rank": info.rank if info else "",
                "description": info.description[:160] if info else "",
                "passive": info.passive if info else None,
                "power_type": info.power_type if info else "",
                "power_cost": info.power_cost if info else 0,
                "power_cost_percent": info.power_cost_percent if info else 0,
                **({"around_caster": True} if info and info.around_caster else {}),
                **(
                    {
                        "min_range_yards": bounds[0],
                        "max_range_yards": bounds[1],
                        "direct_damage": 2 in info.effects,  # SPELL_EFFECT_SCHOOL_DAMAGE
                    }
                    if bounds is not None and info is not None
                    else {}
                ),
            }
        )
    return result

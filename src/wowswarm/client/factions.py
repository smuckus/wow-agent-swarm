"""Static faction reactions from the 1.12.1 client tables."""

import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from wowswarm.client.objects import (
    UNIT_NPC_FLAG_AUCTIONEER,
    UNIT_NPC_FLAG_FLIGHTMASTER,
    UNIT_NPC_FLAG_INNKEEPER,
    UNIT_NPC_FLAG_QUESTGIVER,
    UNIT_NPC_FLAG_REPAIR,
    UNIT_NPC_FLAG_SPIRITHEALER,
    UNIT_NPC_FLAG_TRAINER,
    UNIT_NPC_FLAG_VENDOR,
)
from wowswarm.client.perception import combat_flag_blocker

_SERVICE_FLAGS = (
    UNIT_NPC_FLAG_AUCTIONEER
    | UNIT_NPC_FLAG_FLIGHTMASTER
    | UNIT_NPC_FLAG_INNKEEPER
    | UNIT_NPC_FLAG_QUESTGIVER
    | UNIT_NPC_FLAG_REPAIR
    | UNIT_NPC_FLAG_SPIRITHEALER
    | UNIT_NPC_FLAG_TRAINER
    | UNIT_NPC_FLAG_VENDOR
)


def combat_target_blocker(unit: dict) -> str | None:
    """Use observed faction and NPC roles without assuming neutral wildlife is friendly."""
    if blocker := combat_flag_blocker(unit):
        return blocker
    reaction = unit.get("static_faction_reaction")
    if reaction == "friendly":
        return "friendly"
    if (
        reaction != "hostile"
        and unit.get("type") == "creature"
        and (unit.get("npc_flags") or 0) & _SERVICE_FLAGS
    ):
        return "a non-hostile service or quest NPC"
    return None


@dataclass(frozen=True, slots=True)
class FactionTemplate:
    faction: int
    group: int
    friendly_groups: int
    hostile_groups: int
    enemies: tuple[int, ...]
    friends: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class FactionCatalog:
    templates: dict[int, FactionTemplate]
    static_factions: frozenset[int]

    def reaction(self, creature: int, player: int) -> str | None:
        observer = self.templates.get(player)
        observed = self.templates.get(creature)
        if observer is None or observed is None or observed.faction not in self.static_factions:
            return None
        if observer.faction and observer.faction in observed.enemies:
            return "hostile"
        if observer.faction and observer.faction in observed.friends:
            return "friendly"
        if observed.hostile_groups & observer.group:
            return "hostile"
        if observed.friendly_groups & observer.group or observed.group & observer.friendly_groups:
            return "friendly"
        return "neutral"


def _rows(path: Path, fields: int):
    data = path.read_bytes()
    magic, count, width, size, strings = struct.unpack_from("<4sIIII", data)
    end = 20 + count * size
    if magic != b"WDBC" or width != fields or size != fields * 4 or end + strings != len(data):
        raise ValueError(f"invalid {path.name} for client build 5875")
    return struct.iter_unpack(f"<{fields}I", memoryview(data)[20:end])


@lru_cache(maxsize=8)
def faction_catalog(data_dir: str | None) -> FactionCatalog:
    if data_dir:
        root = Path(data_dir)
        for layout in ("mangosd/extracted-data/5875/dbc", "extracted-data/5875/dbc", "5875/dbc"):
            dbc = root / layout
            try:
                templates = {
                    row[0]: FactionTemplate(row[1], row[3], row[4], row[5], row[6:10], row[10:14])
                    for row in _rows(dbc / "FactionTemplate.dbc", 14)
                }
                # Reputation-dependent standing is unavailable here. Keep those reactions unknown.
                static = frozenset(
                    row[0] for row in _rows(dbc / "Faction.dbc", 37) if row[1] == 0xFFFFFFFF
                )
            except (OSError, ValueError, struct.error):
                continue
            return FactionCatalog(templates, static)
    return FactionCatalog({}, frozenset())


_HEADINGS = ("N", "NW", "W", "SW", "S", "SE", "E", "NE")


def compass_bearing(dx: float, dy: float) -> str | None:
    from math import atan2, tau

    if dx == dy == 0:
        return None
    return _HEADINGS[round(8 * atan2(dy, dx) / tau) % 8]

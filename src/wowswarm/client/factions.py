"""Client faction templates, character reputation and combat eligibility."""

import struct
from bisect import bisect_right
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import wow_world_messages.vanilla as wm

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
    # A yellow creature can belong to a faction that requires declaring
    # war. Wildlife with no reputation list entry has no such requirement.
    if "at_war" in unit:
        if unit["at_war"] is None:
            return "awaiting faction standing"
        if not unit["at_war"]:
            return "not at war with this faction"
        return None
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
    contested_guard: bool


@dataclass(frozen=True, slots=True)
class ReputationEntry:
    slot: int
    bases: tuple[tuple[int, int, int], ...]

    def base(self, race, class_id):
        for races, classes, standing in self.bases:
            if (not races or races & (1 << (race - 1))) and (
                not classes or classes & (1 << (class_id - 1))
            ):
                return standing
        return 0


@dataclass(frozen=True, slots=True)
class FactionCatalog:
    templates: dict[int, FactionTemplate]
    static_factions: frozenset[int]
    reputation: dict[int, ReputationEntry]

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
                    row[0]: FactionTemplate(
                        row[1], row[3], row[4], row[5], row[6:10], row[10:14], bool(row[2] & 0x1000)
                    )
                    for row in _rows(dbc / "FactionTemplate.dbc", 14)
                }
                static = set()
                reputation = {}
                for row in _rows(dbc / "Faction.dbc", 37):
                    if row[1] == 0xFFFFFFFF:
                        static.add(row[0])
                    else:
                        standing = struct.unpack("<4i", struct.pack("<4I", *row[10:14]))
                        reputation[row[0]] = ReputationEntry(
                            row[1], tuple(zip(row[2:6], row[6:10], standing, strict=True))
                        )
            except (OSError, ValueError, struct.error):
                continue
            return FactionCatalog(templates, frozenset(static), reputation)
    return FactionCatalog({}, frozenset(), {})


# Login and visibility/standing updates use reputation list slots.
# Forced reactions use Faction.dbc IDs instead. The generated standing
# reader consumes a 16-bit enum where VMaNGOS sends a 32-bit slot.
REPUTATION_PACKETS = {0x122: "<Bi", 0x124: "<Ii", 0x2A5: "<II"}


def reputation_rows(opcode, body):
    (count,) = struct.unpack_from("<I", body)
    fmt = REPUTATION_PACKETS[opcode]
    if len(body) != 4 + count * struct.calcsize(fmt):
        raise ValueError("Invalid reputation packet length")
    return tuple(struct.iter_unpack(fmt, body[4:]))


_RANKS = ("hated", "hostile", "unfriendly", "neutral", "friendly", "honored", "revered", "exalted")
_AT_WAR = wm.FactionFlag.AT_WAR.value
_PEACE = wm.FactionFlag.PEACE_FORCED.value
_VISIBLE = wm.FactionFlag.VISIBLE.value
_HIDDEN = wm.FactionFlag.HIDDEN.value | wm.FactionFlag.INVISIBLE_FORCED.value


@dataclass
class Standing:
    points: int
    flags: int

    @property
    def rank(self):
        return bisect_right((-6000, -3000, 0, 3000, 9000, 21000, 42000), self.points)

    @property
    def at_war(self):
        return bool(self.flags & _AT_WAR)


class Reputation:
    """Private to a login. Only the immutable DBC data is shared."""

    def __init__(self, catalog, race, class_id):
        self.catalog = catalog
        self.slots = {
            entry.slot: (faction, entry.base(race, class_id))
            for faction, entry in catalog.reputation.items()
        }
        self.standings = {}
        self.forced = {}

    def initialize(self, rows):
        self.standings = {
            fid: Standing(base + rows[i][1], rows[i][0])
            for i, (fid, base) in self.slots.items()
            if i < len(rows)
        }

    def update(self, rows):
        for slot, offset in rows:
            if slot not in self.slots:
                continue
            faction, base = self.slots[slot]
            if state := self.standings.get(faction):
                state.points = base + offset
                # Standing packets omit flags. VMaNGOS sets war on becoming
                # hostile, but does not clear it on later reputation gains.
                if state.rank <= 1 and (not state.flags & _PEACE or offset < -6000):
                    state.flags |= _AT_WAR

    def reveal(self, slot):
        if slot in self.slots and (state := self.standings.get(self.slots[slot][0])):
            state.flags |= _VISIBLE

    def visible(self):
        return {
            fid: dict(standing=s.points, rank=_RANKS[s.rank], at_war=s.at_war)
            for fid, s in self.standings.items()
            if s.flags & _VISIBLE and not s.flags & _HIDDEN
        }

    def disposition(self, creature, player, contested=False):
        """Return the apparent NPC reaction and any separate war requirement."""
        template = self.catalog.templates.get(creature)
        if template is None:
            return None, {}
        faction = template.faction
        if faction in self.forced:
            rank = self.forced[faction]
        elif contested and template.contested_guard:
            return "hostile", {}
        elif faction in self.catalog.reputation:
            state = self.standings.get(faction)
            if state is None:
                return None, {"at_war": None}
            rank = min(state.rank, 3) if state.at_war else state.rank
            return _reaction(rank), {"at_war": state.at_war}
        else:
            return self.catalog.reaction(creature, player), {}
        return _reaction(rank), {}


def _reaction(rank):
    return "hostile" if rank <= 1 else "friendly" if rank >= 4 else "neutral"


_HEADINGS = ("N", "NW", "W", "SW", "S", "SE", "E", "NE")


def compass_bearing(dx: float, dy: float) -> str | None:
    from math import atan2, tau

    if dx == dy == 0:
        return None
    return _HEADINGS[round(8 * atan2(dy, dx) / tau) % 8]

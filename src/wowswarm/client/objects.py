"""What the client knows about the objects around it, built only from server messages."""

from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass, field

import wow_world_messages.vanilla as wm

F = wm.UpdateMaskValue

OBJECT_KINDS = {
    wm.ObjectType.OBJECT: "object",
    wm.ObjectType.ITEM: "item",
    wm.ObjectType.CONTAINER: "container",
    wm.ObjectType.UNIT: "creature",
    wm.ObjectType.PLAYER: "player",
    wm.ObjectType.GAME_OBJECT: "gameobject",
    wm.ObjectType.DYNAMIC_OBJECT: "dynamicobject",
    wm.ObjectType.CORPSE: "corpse",
}
WORLD_KINDS = {"creature", "player", "gameobject", "dynamicobject", "corpse"}
# Vanilla 1.12 game-object update fields are missing from the generated mask enum.
GAMEOBJECT_FLAGS = 0x09
GAMEOBJECT_DYN_FLAGS = 0x13
GAMEOBJECT_TYPE_ID = 0x15
GO_FLAG_INTERACT_COND = 0x04
GO_DYNFLAG_LO_ACTIVATE = 0x01
PLAYER_FLAGS_GHOST = 0x10
PLAYER_FLAGS_RESTING = 0x20
UNIT_FLAG_IN_COMBAT = 0x00080000
POWER_MAX_FIELDS = {
    "max_mana": F.UNIT_MAXPOWER1,
    "max_rage": F.UNIT_MAXPOWER2,
    "max_energy": F.UNIT_MAXPOWER4,
}
REST_STATES = {1: "rested", 2: "normal", 3: "tired", 4: "very_tired", 5: "exhausted"}
UNIT_DYNFLAG_LOOTABLE = 0x01
UNIT_NPC_FLAG_QUESTGIVER = 0x02
UNIT_NPC_FLAG_VENDOR = 0x04
UNIT_NPC_FLAG_FLIGHTMASTER = 0x08
UNIT_NPC_FLAG_TRAINER = 0x10
UNIT_NPC_FLAG_SPIRITHEALER = 0x20
UNIT_NPC_FLAG_INNKEEPER = 0x80
UNIT_NPC_FLAG_AUCTIONEER = 0x1000
UNIT_NPC_FLAG_REPAIR = 0x4000


def as_float(raw: int) -> float:
    return struct.unpack("<f", struct.pack("<I", raw & 0xFFFFFFFF))[0]


@dataclass
class Position:
    x: float
    y: float
    z: float
    orientation: float = 0.0

    def distance_to(self, other: Position) -> float:
        return math.dist((self.x, self.y, self.z), (other.x, other.y, other.z))

    def rounded(self) -> dict[str, float]:
        return {
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "z": round(self.z, 2),
            "o": round(self.orientation, 3),
        }


@dataclass
class Spline:
    """A creature walking from `start` to `end`, as SMSG_MONSTER_MOVE announced it."""

    start: Position
    end: Position
    started_at: float
    duration_s: float

    def position_at(self, now: float) -> Position:
        if self.duration_s <= 0:
            return self.end
        f = min(1.0, max(0.0, (now - self.started_at) / self.duration_s))
        s, e = self.start, self.end
        return Position(
            s.x + (e.x - s.x) * f, s.y + (e.y - s.y) * f, s.z + (e.z - s.z) * f, e.orientation
        )


@dataclass
class WorldObject:
    guid: int
    kind: str
    fields: dict[int, int] = field(default_factory=dict)
    position: Position | None = None
    spline: Spline | None = None
    name: str | None = None
    first_seen: float = field(default_factory=time.time)
    transport_progress_ms: int | None = None
    transport_progress_at: float | None = None
    in_sight: bool = False
    # A server response belongs to this streamed spawn, through changes in sight.
    # Destroy, re-create and map transfer naturally drop it with the object.
    questgiver_status: str | None = None

    @property
    def entry(self) -> int:
        return self.fields.get(F.OBJECT_ENTRY, 0)

    @property
    def is_unit(self) -> bool:
        return self.kind in ("creature", "player")

    @property
    def gameobject_type(self) -> int | None:
        return self.fields.get(GAMEOBJECT_TYPE_ID) if self.kind == "gameobject" else None

    @property
    def inactive_for_player(self) -> bool:
        """Conditional scenery becomes an agent target only on server activation."""
        return (
            self.kind == "gameobject"
            and bool(self.fields.get(GAMEOBJECT_FLAGS, 0) & GO_FLAG_INTERACT_COND)
            and not self.fields.get(GAMEOBJECT_DYN_FLAGS, 0) & GO_DYNFLAG_LO_ACTIVATE
        )

    def current_position(self, now: float | None = None) -> Position | None:
        if self.spline is not None:
            return self.spline.position_at(time.time() if now is None else now)
        return self.position

    def unit_stats(self) -> dict[str, int]:
        if not self.is_unit:
            return {}
        f = self.fields
        return {
            "level": f.get(F.UNIT_LEVEL, 0),
            "health": f.get(F.UNIT_HEALTH, 0),
            "max_health": f.get(F.UNIT_MAXHEALTH, 0),
            "faction_template": f.get(F.UNIT_FACTIONTEMPLATE, 0),
            "mana": f.get(F.UNIT_POWER1, 0),
            "rage": f.get(F.UNIT_POWER2, 0),
            "energy": f.get(F.UNIT_POWER4, 0),
            "flags": f.get(F.UNIT_FLAGS, 0),
            "dynamic_flags": f.get(F.UNIT_DYNAMIC_FLAGS, 0),
            "npc_flags": f.get(F.UNIT_NPC_FLAGS, 0),
            **{name: f[key] for name, key in POWER_MAX_FIELDS.items() if key in f},
        }

    def character_sheet(self) -> dict:
        f = self.fields
        return {
            "attributes": {
                key: f[field]
                for key, field in zip(
                    ("strength", "agility", "stamina", "intellect", "spirit"),
                    range(F.UNIT_STRENGTH, F.UNIT_SPIRIT + 1),
                    strict=True,
                )
                if field in f
            },
            "armor": f.get(F.UNIT_NORMAL_RESISTANCE),
            "attack_power": f.get(F.UNIT_ATTACK_POWER),
            "ranged_attack_power": f.get(F.UNIT_RANGED_ATTACK_POWER),
            "resistances": {
                school: f[field]
                for school, field in zip(
                    ("holy", "fire", "nature", "frost", "shadow", "arcane"),
                    range(F.UNIT_HOLY_RESISTANCE, F.UNIT_ARCANE_RESISTANCE + 1),
                    strict=True,
                )
                if field in f
            },
            "xp": f.get(F.PLAYER_XP),
            "next_level_xp": f.get(F.PLAYER_NEXT_LEVEL_XP),
            "resting": bool(f.get(F.PLAYER_FLAGS, 0) & PLAYER_FLAGS_RESTING),
            "rest_state": REST_STATES.get((f.get(F.PLAYER_BYTES_2, 0) >> 24) & 0xFF),
            "rested_xp": f.get(F.PLAYER_REST_STATE_EXPERIENCE),
        }

    def describe(self, origin: Position | None = None) -> dict:
        info: dict = {"guid": f"0x{self.guid:016X}", "type": self.kind, "entry": self.entry}
        if self.name:
            info["name"] = self.name
        pos = self.current_position()
        if pos is not None:
            info["position"] = pos.rounded()
            if origin is not None:
                info["distance"] = round(origin.distance_to(pos), 1)
        info.update(self.unit_stats())
        if self.is_unit:
            info["is_vendor"] = bool(int(info.get("npc_flags") or 0) & UNIT_NPC_FLAG_VENDOR)
            info["is_flightmaster"] = bool(
                int(info.get("npc_flags") or 0) & UNIT_NPC_FLAG_FLIGHTMASTER
            )
            info["is_trainer"] = bool(int(info.get("npc_flags") or 0) & UNIT_NPC_FLAG_TRAINER)
            info["is_innkeeper"] = bool(int(info.get("npc_flags") or 0) & UNIT_NPC_FLAG_INNKEEPER)
            info["is_auctioneer"] = bool(int(info.get("npc_flags") or 0) & UNIT_NPC_FLAG_AUCTIONEER)
            info["can_repair"] = bool(int(info.get("npc_flags") or 0) & UNIT_NPC_FLAG_REPAIR)
        if self.is_unit:
            target = self.fields.get(F.UNIT_TARGET, 0) | (
                self.fields.get(F.UNIT_TARGET + 1, 0) << 32
            )
            info["target"] = f"0x{target:016X}" if target else None
            info["in_combat"] = bool(self.fields.get(F.UNIT_FLAGS, 0) & UNIT_FLAG_IN_COMBAT)
            info["alive"] = int(info.get("health") or 0) > 0
            info["lootable"] = not info["alive"] and bool(
                int(info.get("dynamic_flags") or 0) & UNIT_DYNFLAG_LOOTABLE
            )
        if self.kind == "player" and (identity := self.fields.get(F.UNIT_BYTES_0, 0)):
            races, classes = wm.Race._value2member_map_, wm.Class._value2member_map_
            if race := races.get(identity & 0xFF):
                info["race"] = race.name.lower()
            if class_type := classes.get((identity >> 8) & 0xFF):
                info["class"] = class_type.name.lower()
            power_type = wm.Power._value2member_map_.get((identity >> 24) & 0xFF)
            if power_type is not None:
                info["power_type"] = power_type.name.lower()
        if self.gameobject_type is not None:
            info["gameobject_type"] = self.gameobject_type
        return info


def position_from_block(block) -> Position | None:
    """Position from an update's MovementBlock (living units or stationary objects)."""
    if block is None:
        return None
    if getattr(block, "living_position", None) is not None:
        p = block.living_position
        return Position(p.x, p.y, p.z, block.living_orientation or 0.0)
    if getattr(block, "position", None) is not None:
        p = block.position
        return Position(p.x, p.y, p.z, block.orientation or 0.0)
    return None


def position_from_fields(obj: WorldObject) -> Position | None:
    """Game objects also carry their position in update fields."""
    names = ("GAMEOBJECT_POS_X", "GAMEOBJECT_POS_Y", "GAMEOBJECT_POS_Z", "GAMEOBJECT_FACING")
    keys = [getattr(F, n, None) for n in names]
    if obj.kind != "gameobject" or any(k is None or k not in obj.fields for k in keys[:3]):
        return None
    x, y, z = (as_float(obj.fields[k]) for k in keys[:3])
    o = as_float(obj.fields[keys[3]]) if keys[3] in obj.fields else 0.0
    return Position(x, y, z, o)


class ObjectManager:
    """Store client knowledge. Only get(), nearby() and objects expose visual contacts.

    raw() and wire_objects() are for protocol handlers and perception projections.
    They must never serve as the lookup path for player actions.
    """

    def __init__(self, perception=None) -> None:
        self.perception = perception
        self.objects: dict[int, WorldObject] = {}
        # The server can activate the same GUID with just a VALUES packet.
        # Keep its wire state out of all observer and action lookups until then.
        self._inactive: dict[int, WorldObject] = {}

    def raw(self, guid: int) -> WorldObject | None:
        return self.objects.get(guid) or self._inactive.get(guid)

    def wire_objects(self):
        # A visibility pass may move a spawn between the two dictionaries.
        return (*self.objects.values(), *self._inactive.values())

    def store(self, obj: WorldObject) -> None:
        visible = self.perception.visible(obj) if self.perception else not obj.inactive_for_player
        if not visible:
            obj.in_sight = False
            self.objects.pop(obj.guid, None)
            self._inactive[obj.guid] = obj
        else:
            self._inactive.pop(obj.guid, None)
            self.objects[obj.guid] = obj

    def get(self, guid: int) -> WorldObject | None:
        return self.objects.get(guid)

    def create(self, guid: int, object_type, block, mask) -> WorldObject:
        kind = OBJECT_KINDS.get(object_type, "object")
        obj = WorldObject(guid=guid, kind=kind, fields=dict(mask.fields) if mask else {})
        obj.position = position_from_block(block) or position_from_fields(obj)
        progress = getattr(block, "transport_progress_in_ms", None)
        if progress is not None:
            obj.transport_progress_ms = int(progress)
            obj.transport_progress_at = time.monotonic()
        self.store(obj)
        return obj

    def update_values(self, guid: int, mask) -> tuple[WorldObject | None, dict[int, int]]:
        """Apply changed fields; returns the object and the fields that changed."""
        obj = self.objects.get(guid) or self._inactive.get(guid)
        if obj is None or mask is None:
            return obj, {}
        changed = {k: v for k, v in mask.fields.items() if obj.fields.get(k) != v}
        obj.fields.update(mask.fields)
        if (
            obj.kind == "gameobject"
            and (GAMEOBJECT_FLAGS in changed or GAMEOBJECT_DYN_FLAGS in changed)
        ) or (obj.is_unit and F.UNIT_FLAGS in changed):
            self.store(obj)
        return obj, changed

    def move(
        self, guid: int, position: Position, *, transport_progress_ms: int | None = None
    ) -> WorldObject | None:
        obj = self.objects.get(guid) or self._inactive.get(guid)
        if obj is not None:
            obj.position = position
            obj.spline = None
            if transport_progress_ms is not None:
                obj.transport_progress_ms = int(transport_progress_ms)
                obj.transport_progress_at = time.monotonic()
        return obj

    def remove(self, guid: int) -> WorldObject | None:
        self._inactive.pop(guid, None)
        return self.objects.pop(guid, None)

    def clear(self) -> None:
        self._inactive.clear()
        self.objects.clear()

    def nearby(
        self, origin: Position, radius: float, exclude: int | None = None
    ) -> list[WorldObject]:
        now = time.time()
        found = []
        for obj in self.objects.values():
            if obj.guid == exclude or obj.kind not in WORLD_KINDS:
                continue
            pos = obj.current_position(now)
            if pos is not None and origin.distance_to(pos) <= radius:
                found.append(obj)
        found.sort(key=lambda o: origin.distance_to(o.current_position(now)))
        return found

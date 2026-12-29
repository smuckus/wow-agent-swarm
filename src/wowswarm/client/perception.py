"""Player-facing view of Vanilla object updates.

A spawn is wire state, not evidence that the player saw it. Only published
objects participate in name resolution, journal observations and actions.
"""

from __future__ import annotations

import asyncio
import math
import time

from wowswarm.client import structures
from wowswarm.client.objects import (
    GAMEOBJECT_DYN_FLAGS,
    GAMEOBJECT_FLAGS,
    UNIT_NPC_FLAG_QUESTGIVER,
    WORLD_KINDS,
    F,
    Position,
)
from wowswarm.client.road_signs import POINTER_AXIS
from wowswarm.navigation import NavigationError

# UnitDefines.h and GameObjectDefines.h, build 5875.
NOT_SELECTABLE = 0x02000000
IMMUNE_TO_PLAYER = 0x100
CANNOT_ATTACK = NOT_SELECTABLE | IMMUNE_TO_PLAYER | 0x2 | 0x80 | 0x10000 | 0x100000
AURAS_VISIBLE = 0x08000000
TAPPED = 0x04
TAPPED_BY_PLAYER = 0x08
GO_IN_USE = 0x01
GO_LOCKED = 0x02
GO_NO_INTERACT = 0x10
GO_DYNAMIC_NO_INTERACT = 0x04
# Client approximations for the size of a visible object and local sight range.
SIGHT_RANGE = 130
SIGHT_TOLERANCE = 3.0
NODE_DETAIL_RANGE = 30
TRACK_RANGE = 100
SKULL_DELTA = 10


def combat_flag_blocker(unit: dict) -> str | None:
    flags = unit.get("flags") or 0
    if flags & NOT_SELECTABLE:
        return "not selectable"
    if flags & IMMUNE_TO_PLAYER:
        return "immune to players"
    if flags & CANNOT_ATTACK:
        return "not attackable"
    return None


def interaction_blocker(obj) -> str | None:
    if obj.is_unit and obj.fields.get(F.UNIT_FLAGS, 0) & NOT_SELECTABLE:
        return "not_selectable"
    if obj.kind != "gameobject":
        return None
    flags = obj.fields.get(GAMEOBJECT_FLAGS, 0)
    dynamic = obj.fields.get(GAMEOBJECT_DYN_FLAGS, 0)
    if obj.inactive_for_player or flags & GO_NO_INTERACT or dynamic & GO_DYNAMIC_NO_INTERACT:
        return "not_interactable"
    if flags & GO_IN_USE:
        return "in_use"
    if flags & GO_LOCKED:
        return "locked"
    return None


def loot_target(row: dict) -> bool:
    if row.get("type") == "gameobject":
        return (
            row.get("gameobject_type") == 3
            and row.get("interactable", True)
            and not row.get("gathering_requirements")
            and row.get("lootable", True)
        )
    return row.get("alive") is False and row.get("lootable") is True


def slot_blocker(slot_type: int) -> str | None:
    # OWNER is an allowed slot with no binding confirmation.
    return {0: None, 1: "roll_pending", 2: "master_loot", 3: "locked", 4: None}.get(
        slot_type, "restricted"
    )


class PlayerPerception:
    def __init__(self, client):
        self.client = client
        self.online = False
        self._refresh_lock = asyncio.Lock()
        self._view = None
        self._last_cover = None
        self.failed = False

    def eligible(self, obj):
        if obj.guid == self.client.guid:
            return True
        if obj.inactive_for_player:
            return False
        # Environmental helpers use untargetable, immune creature spawns.
        flags = obj.fields.get(F.UNIT_FLAGS, 0)
        return not (obj.kind == "creature" and flags & NOT_SELECTABLE and flags & IMMUNE_TO_PLAYER)

    def visible(self, obj):
        if obj.guid == self.client.guid or obj.kind not in WORLD_KINDS:
            return True
        return self.eligible(obj) and (not self.online or obj.in_sight)

    def questgiver(self, obj):
        """Whether the client may maintain private quest status for this spawn."""
        return self.eligible(obj) and (
            (
                obj.kind == "creature"
                and bool(obj.fields.get(F.UNIT_NPC_FLAGS, 0) & UNIT_NPC_FLAG_QUESTGIVER)
            )
            or obj.gameobject_type == 2
        )

    def minimap_turn_ins(self, radius):
        """Yellow dots and hover labels, independent of the visual contact list."""
        from wowswarm.client.factions import compass_bearing

        c = self.client
        origin = c.position
        if origin is None or c.map_id is None:
            return []
        dots = []
        for obj in c.objects.wire_objects():
            if (
                obj.kind != "creature"
                or obj.questgiver_status not in {"reward2", "reward_old"}
                or not self.questgiver(obj)
                or not obj.fields.get(F.UNIT_HEALTH)
                or interaction_blocker(obj)
            ):
                continue
            point = obj.current_position()
            if point is None:
                continue
            dx, dy = point.x - origin.x, point.y - origin.y
            distance = math.hypot(dx, dy)
            if distance > min(TRACK_RANGE, radius):
                continue
            dot = {
                "bearing": compass_bearing(dx, dy),
                "approx_yards": round(distance / 5) * 5,
                "approx_vertical_yards": round((point.z - origin.z) / 5) * 5,
            }
            if name := c._creature_names.get(obj.entry) or obj.name:
                dot["name"] = name
            dots.append(dot)
        return sorted(dots, key=lambda d: d["approx_yards"])

    def interaction_error(self, guid, kinds):
        """All directed interactions start from the visual set, then check flags."""
        obj = self.client.objects.get(guid)
        if obj is None or obj.kind not in kinds:
            return "not_visible"
        return interaction_blocker(obj)

    def witness(self, *guids):
        """Own combat results are direct evidence. Spectator events require sight."""
        c = self.client
        return not self.online or c.guid in guids or all(c.objects.get(g) for g in guids)

    def friendly(self, obj):
        c = self.client
        if obj.guid == c.guid:
            return True
        if (
            obj.kind == "player"
            and c._group
            and any(m["guid"] == obj.guid for m in c._group["members"])
        ):
            return True
        if c.me is None:
            return False
        own = c.me.fields.get(F.UNIT_FACTIONTEMPLATE)
        faction = obj.fields.get(F.UNIT_FACTIONTEMPLATE)
        return bool(own and own == faction) or c._reaction(obj) == "friendly"

    def show_buffs(self, obj):
        return bool(obj.fields.get(F.UNIT_FLAGS, 0) & AURAS_VISIBLE) or self.friendly(obj)

    def unit_fields(self, obj, row):
        c = self.client
        if row.get("target") and not c.objects.get(int(row["target"], 16)):
            row["target"] = None
        if obj.guid == c.guid:
            return row
        level = c.me.fields.get(F.UNIT_LEVEL, 0) if c.me else 0
        if level and row.get("level", 0) >= level + SKULL_DELTA and not self.friendly(obj):
            row.update(level=None, skull=True)
        dyn = row.get("dynamic_flags", 0)
        if dyn & TAPPED:
            row["claim"] = "ours" if dyn & TAPPED_BY_PLAYER else "other"
        return row

    def node_range(self, needs):
        tracking = self.client.tracked_resources()
        if any(
            (r["skill_id"] == 182 and tracking["herbs"])
            or (r["skill_id"] == 186 and tracking["minerals"])
            for r in needs
        ):
            return TRACK_RANGE
        return NODE_DETAIL_RANGE

    def _point(self, obj):
        c = self.client
        if obj.gameobject_type == 15:
            # Ship CREATE coordinates are placeholders. Resolve its actual position
            # privately from the client animation before allowing a sighting.
            schedule = c._transport_schedule(obj, c._gameobject_info.get(obj.entry))
            if schedule is None:
                return None
            phase = c._transport_phase(obj, schedule)
            state = schedule.state_at_phase(phase) if phase is not None else None
            if state is None or state.map_id != c.map_id:
                return None
            obj.position = Position(state.x, state.y, state.z, state.orientation)
        return obj.current_position()

    def _publish(self, obj, clear):
        c = self.client
        shown = c.objects.get(obj.guid) is obj
        if obj.in_sight == clear and shown == (clear and self.eligible(obj)):
            return
        obj.in_sight = clear
        c.objects.store(obj)
        if not shown and c.objects.get(obj.guid) is obj:
            c._appeared(obj)
        elif shown and c.objects.get(obj.guid) is None:
            c._disappeared(obj)

    def surroundings(self):
        c = self.client
        if self.failed or not self._view or c.position is None:
            return None
        map_id, origin, info = self._view
        if c.map_id == map_id and c.position.distance_to(origin) < 4:
            return dict(info)
        return None

    def _observe_cover(self, map_id, origin, eye, sky):
        cover = structures.cover(sky)
        info = {"overhead": cover}
        if cover == "covered":
            # Test containment only at the actual player. Bounding boxes can
            # overlap and are insufficient without evidence of a ceiling.
            matches = structures.nearby(self.client.settings.data_dir, map_id, eye, 0)
            shapes = {row.shape for row in matches if row.contains(eye)}
            if len(shapes) == 1:
                info["possible_interior"] = shapes.pop()
        self._view = (map_id, origin, info)
        if cover == "partial":
            return
        if self._last_cover:
            old_map, previous, old = self._last_cover
            if old_map == map_id and old != cover and previous.distance_to(origin) <= 10:
                self.client.journal.record(
                    "cover_changed", map_id=map_id, position=origin.rounded(), previous=old, **info
                )
        self._last_cover = (map_id, origin, cover)

    def current(self):
        if not self._view or self.failed:
            return False
        map_id, origin, _ = self._view
        return self._at_origin(map_id, origin)

    def _at_origin(self, map_id, origin):
        c = self.client
        return (
            c.map_id == map_id
            and c.position is not None
            and c.position.distance_to(origin) < SIGHT_TOLERANCE
        )

    async def refresh(self, *, if_needed=False):
        # The decision loop can join a background refresh after a movement leg.
        # Bound the immediate retry so continuous motion cannot monopolize sight.
        async with self._refresh_lock:
            if if_needed and self.current():
                return
            if await self._refresh_once():
                await self._refresh_once()

    async def _refresh_once(self):
        """Publish one consistent observation, returning True if it needs a retry."""
        c = self.client
        origin, map_id = c.position, c.map_id
        if origin is None or map_id is None or not c.me:
            return
        rays = []
        hidden = []
        # No per-object waits. Only a single frame can be in flight per player.
        for obj in c.objects.wire_objects():
            if obj.guid == c.guid or obj.kind not in WORLD_KINDS:
                continue
            point = self._point(obj) if self.eligible(obj) else None
            distance = origin.distance_to(point) if point else float("inf")
            if distance > SIGHT_RANGE:
                if obj.in_sight:
                    hidden.append(obj)
                continue
            if obj.gameobject_type == 3:
                if obj.entry not in c._gameobject_info:
                    continue
                needs = c._gathering_requirements(c._gameobject_info[obj.entry])
                if needs and distance > self.node_range(needs):
                    if obj.in_sight:
                        hidden.append(obj)
                    continue
            height = 1.35 if obj.is_unit and obj.fields.get(F.UNIT_HEALTH) else 0.7
            # A road sign is read at board height. A ray to its base hits the post itself.
            if (
                obj.gameobject_type == 5
                and (c._gameobject_info.get(obj.entry) or {}).get("display_id") in POINTER_AXIS
            ):
                height = 2.1
            rays.append((obj, (point.x, point.y, point.z + height)))
        eye = (origin.x, origin.y, origin.z + 1.7)
        catalog = c._area_trigger_catalog()
        markers = {
            key: point
            for key, point in c._portal_art.items()
            if key in catalog
            and catalog[key].map_id == map_id
            and math.dist(point, eye) <= SIGHT_RANGE
        }
        sky = structures.sky_rays(eye)
        try:
            if c.navigator is None:
                raise NavigationError("sight checks require the navigation service")
            clear = await asyncio.to_thread(
                c.navigator.sight, map_id, eye, [p for _, p in rays] + list(markers.values()) + sky
            )
        except NavigationError as exc:
            if not self.failed:
                c.journal.record("sight_unavailable", reason=str(exc)[:160])
            self.failed = True
            clear = [False] * (len(rays) + len(markers))
        else:
            # A late answer says nothing about visibility at our new location.
            # In particular, never turn it into a mass disappearance event.
            if not self._at_origin(map_id, origin):
                return True
            self.failed = False
            self._observe_cover(map_id, origin, eye, clear[-len(sky) :])
            clear = clear[: -len(sky)]
        if c.map_id != map_id or c.position is None:
            return False
        for obj in hidden:
            if c.objects.raw(obj.guid) is obj:
                self._publish(obj, False)
        c._visible_portals = {
            key
            for key, seen in zip(markers, clear[len(rays) :], strict=True)
            if seen or key in c._area_trigger_inside
        }
        retry = False
        for (obj, ray), visible in zip(rays, clear[: len(rays)], strict=True):
            if c.objects.raw(obj.guid) is not obj:
                continue
            point = obj.current_position()
            if (
                not self.failed
                and point
                and math.hypot(point.x - ray[0], point.y - ray[1]) >= SIGHT_TOLERANCE
            ):
                retry = True
                continue
            self._publish(obj, bool(visible and point))
        return retry

    async def run(self):
        while True:
            started = time.monotonic()
            try:
                await self.refresh()
            except Exception as exc:
                # An unexpected bad packet or geometry must not freeze the last
                # visible set indefinitely. Drop the frame and retry next tick.
                if not self.failed:
                    self.client.journal.record("sight_unavailable", reason=repr(exc)[:160])
                self.failed = True
                self.client._visible_portals.clear()
                for obj in tuple(self.client.objects.objects.values()):
                    if obj.guid != self.client.guid and obj.kind in WORLD_KINDS:
                        self._publish(obj, False)
            await asyncio.sleep(max(0.05, 0.25 - (time.monotonic() - started)))

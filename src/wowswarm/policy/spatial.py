"""Spatial observations derived from one client's own journal."""

import contextlib
import math
from collections import OrderedDict, deque

from wowswarm.client.journal import Journal
from wowswarm.client.objects import UNIT_NPC_FLAG_REPAIR, UNIT_NPC_FLAG_VENDOR

COMPASS = ("north", "northwest", "west", "southwest", "south", "southeast", "east", "northeast")


def _position(event):
    p = event.get("position") or {}
    if all(isinstance(p.get(axis), (int, float)) for axis in ("x", "y", "z")):
        return {axis: p[axis] for axis in ("x", "y", "z")}
    return None


def _relative(point, origin):
    dx, dy = point["x"] - origin.x, point["y"] - origin.y
    yards = round(math.hypot(dx, dy), 1)
    octant = round(math.atan2(dy, dx) / (math.pi / 4)) % len(COMPASS)
    return {"yards": yards, "bearing": COMPASS[octant] if yards else "here"}


def _matches(value, filter_value):
    if filter_value is None:
        return True
    if isinstance(filter_value, (tuple, list)):
        return value in filter_value
    return value == filter_value


class SpatialMemory:
    """Index sightings and visited positions without reading hidden world state."""

    def __init__(self, journal: Journal):
        self._journal = journal
        self._last_event = None
        self._loaded = False
        self._map = None
        self._sightings = OrderedDict()
        self._waypoints = deque(maxlen=64)

    def _refresh(self):
        events = self._journal.events
        last = events[-1] if events else None
        if not self._loaded:
            self._loaded = True
            history = events
            if self._journal.path is not None:
                with contextlib.suppress(OSError, ValueError):
                    history = Journal.load(self._journal.path)
            for event in history:
                self._remember(event)
        elif last is not self._last_event:
            pending = []
            for event in reversed(events):
                if event is self._last_event:
                    break
                pending.append(event)
            for event in reversed(pending):
                self._remember(event)
        self._last_event = last

    def _remember(self, event):
        kind = event.get("kind")
        if kind in ("entered_world", "teleported"):
            self._map = event.get("map")
        if self._map is None:
            return
        position = _position(event)
        if kind in (
            "entered_world",
            "teleported",
            "move_finished",
            "move_interrupted",
            "move_cancelled",
            "move_sample",
        ):
            if position is not None:
                self._waypoints.append(
                    {"map": self._map, "position": position, "t": event.get("t")}
                )
            return

        if kind == "unit_changed":
            guid = event.get("guid")
            record = self._sightings.get((self._map, guid)) if guid is not None else None
            if record is not None:
                if isinstance(event.get("is_vendor"), bool):
                    record["is_vendor"] = event["is_vendor"]
                if isinstance(event.get("can_repair"), bool):
                    record["can_repair"] = event["can_repair"]
                elif "npc_flags" in event:
                    npc_flags = event.get("npc_flags")
                    record["npc_flags"] = npc_flags
                    record["is_vendor"] = bool(
                        int(npc_flags or 0) & UNIT_NPC_FLAG_VENDOR
                    )
                    record["can_repair"] = bool(
                        int(npc_flags or 0) & UNIT_NPC_FLAG_REPAIR
                    )
                for field in ("faction_template", "level"):
                    if event.get(field) is not None:
                        record[field] = event[field]
            return

        if event.get("type") not in ("creature", "gameobject"):
            return
        guid = event.get("guid")
        if guid is None:
            return
        key = (self._map, guid)
        if kind == "identified" and key in self._sightings:
            self._sightings[key]["name"] = event.get("name")
        if kind not in ("appeared", "disappeared") or position is None:
            return
        if kind == "appeared" and event.get("health") == 0:
            return
        # Preserve the last observed position even after a unit leaves view.
        previous = self._sightings.get(key, {})
        npc_flags = event.get("npc_flags", previous.get("npc_flags"))
        if isinstance(event.get("is_vendor"), bool):
            is_vendor = event["is_vendor"]
        else:
            is_vendor = bool(int(npc_flags or 0) & UNIT_NPC_FLAG_VENDOR)
        if isinstance(event.get("can_repair"), bool):
            can_repair = event["can_repair"]
        else:
            can_repair = bool(int(npc_flags or 0) & UNIT_NPC_FLAG_REPAIR)
        self._sightings[key] = {
            "map": self._map,
            "name": event.get("name") or previous.get("name"),
            "entry": event.get("entry"),
            "type": event.get("type"),
            "position": position,
            "t": event.get("t"),
            "npc_flags": npc_flags,
            "is_vendor": is_vendor,
            "can_repair": can_repair,
            "faction_template": event.get(
                "faction_template", previous.get("faction_template")
            ),
            "level": event.get("level", previous.get("level")),
        }
        self._sightings.move_to_end(key)
        while len(self._sightings) > 4096:
            self._sightings.popitem(last=False)

    def sightings(
        self,
        map_id,
        origin,
        *,
        name=None,
        entry=None,
        type=None,
        is_vendor=None,
        can_repair=None,
        limit=8,
    ):
        self._refresh()
        if origin is None or limit <= 0:
            return []
        matches = [
            {**record, **_relative(record["position"], origin)}
            for record in reversed(self._sightings.values())
            if record["map"] == map_id
            and _matches(record["type"], type)
            and _matches(record["name"], name)
            and _matches(record["entry"], entry)
            and _matches(record.get("is_vendor"), is_vendor)
            and _matches(record.get("can_repair"), can_repair)
        ]
        matches.sort(key=lambda record: record["yards"])
        return matches[:limit]

    def waypoints(self, map_id, origin):
        self._refresh()
        if origin is None:
            return []
        seen = set()
        waypoints = []
        for point in reversed(self._waypoints):
            if point["map"] != map_id:
                continue
            p = point["position"]
            cell = (round(p["x"] / 10), round(p["y"] / 10))
            if cell in seen:
                continue
            seen.add(cell)
            waypoints.append({**point, **_relative(p, origin)})
            if len(waypoints) == 8:
                break
        return waypoints

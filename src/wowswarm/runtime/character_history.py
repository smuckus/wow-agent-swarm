"""Dashboard counters and route samples from the character's observation journal."""

import json
import math
from collections import deque

_MOVEMENT = {"entered_world", "teleported", "move_sample", "move_finished", "move_interrupted"}
_COUNTS = {
    "quest_rewarded": "quest_rewards",
    "resurrected": "resurrections",
    "xp_gained": "xp_events",
    "spirit_released": "corpse_releases",
    "area_discovered": "area_discoveries",
}


class CharacterHistory:
    def __init__(self, guid):
        self.guid = f"0x{int(guid):016X}"
        self.counts = dict.fromkeys((*_COUNTS.values(), "deaths"), 0)
        self.route = deque(maxlen=160)
        self.visits = deque(maxlen=30)
        self.distance = 0.0
        self._zone = self._position = self._map = self._dead = None
        self._segment = self._offset = self._sequence = 0
        self._latest = None
        self._active = False

    def observe(self, row, locate):
        kind = row.get("kind")
        if kind == "entered_world":
            self._active = row.get("guid") == self.guid
            self._zone = None
        if not self._active:
            return
        if kind == "unit_changed" and row.get("guid") == self.guid:
            health = row.get("health")
            if health == 0:
                if self._dead is False:
                    self.counts["deaths"] += 1
                self._dead = True
            elif isinstance(health, int) and health > 1 and self._dead is None:
                self._dead = False
        if kind == "resurrected":
            self._dead = False
        if counter := _COUNTS.get(kind):
            self.counts[counter] += 1
        if kind not in _MOVEMENT or not isinstance(row.get("position"), dict):
            return
        map_id = row.get("map", self._map)
        x, y = (row["position"].get(axis) for axis in ("x", "y"))
        if type(map_id) is not int or not all(
            type(axis) in (int, float) and math.isfinite(axis) for axis in (x, y)
        ):
            return
        previous = self._position
        delta = math.dist(previous, (x, y)) if previous else 0
        transition = kind in {"entered_world", "teleported"} or map_id != self._map or delta > 100
        if transition:
            self._segment += 1
        else:
            self.distance += delta
        self._position = (x, y)
        self._map = map_id
        self._latest = [map_id, round(x, 1), round(y, 1), row["t"], self._segment]
        last = self.route[-1] if self.route else None
        if not last or transition or math.dist(last[1:3], (x, y)) >= 10:
            self.route.append(self._latest)
            location = locate(map_id, row["position"]) if locate else None
            if location:
                key = (map_id, location["area_id"])
                if key != self._zone:
                    self._zone = key
                    self.visits.append(
                        {"time": row["t"], "zone": location["zone"], "subzone": location["subzone"]}
                    )

    def update(self, journal, locate=None):
        """Read each durable journal line once, without delaying the game loop."""
        path = getattr(journal, "path", None)
        scope = "retained"
        if path and path.is_file():
            with path.open("rb") as stream:
                stream.seek(self._offset)
                # Keep catching up in bounded batches for existing long-running agents.
                chunk = stream.read(4 * 1024 * 1024)
                finished = stream.read(1) == b""
                size = chunk.rfind(b"\n") + 1
                self._offset += size
            for line in chunk[:size].splitlines():
                try:
                    row = json.loads(line)
                except (UnicodeError, ValueError):
                    continue
                if isinstance(row, dict):
                    self.observe(row, locate)
            scope = "journal" if finished else "catching_up"
        else:
            for row in list(getattr(journal, "events", ())):
                if row["sequence"] > self._sequence:
                    self.observe(row, locate)
                    self._sequence = row["sequence"]
        route = list(self.route)
        if self._latest and route[-1] != self._latest:
            route = [*route[-159:], self._latest]
        return {
            "scope": scope,
            "counts": dict(self.counts),
            "distance_yards": round(self.distance),
            "route": route,
            "visits": list(self.visits),
        }

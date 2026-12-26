"""Area-trigger portals and instance entrances.

In 1.12.1, instance entrances and most world portals are client-side area
trigger volumes from ``AreaTrigger.dbc``. The server enforces requirements and
answers with ``SMSG_AREA_TRIGGER_MESSAGE`` on denial, or teleports the player
(``SMSG_NEW_WORLD`` / ``MSG_MOVE_TELEPORT_ACK``) on success. Only triggers
within a local radius of the character are exposed, and destination/requirement
facts come from those server responses rather than a preloaded topology.
"""

from __future__ import annotations

import json
import math
import os
import struct
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from wowswarm.client import packets


@dataclass(frozen=True)
class AreaTrigger:
    id: int
    map_id: int
    x: float
    y: float
    z: float
    radius: float
    box_x: float = 0.0
    box_y: float = 0.0
    box_z: float = 0.0
    box_orientation: float = 0.0

    def contains(self, map_id: int, x: float, y: float, z: float, delta: float = 0.0) -> bool:
        if map_id != self.map_id:
            return False
        if self.radius > 0:
            reach = max(0.0, self.radius + delta)
            return math.dist((x, y, z), (self.x, self.y, self.z)) <= reach
        dx, dy = self._box_coordinates(x, y)
        dz = z - self.z
        return (
            abs(dx) <= self.box_x / 2 + delta
            and abs(dy) <= self.box_y / 2 + delta
            and abs(dz) <= self.box_z / 2 + delta
        )

    def distance_to(self, map_id: int, x: float, y: float, z: float) -> float:
        if map_id != self.map_id:
            return math.inf
        if self.radius > 0:
            return max(0.0, math.dist((x, y, z), (self.x, self.y, self.z)) - self.radius)
        dx, dy = self._box_coordinates(x, y)
        dz = z - self.z
        excess_x = max(0.0, abs(dx) - self.box_x / 2)
        excess_y = max(0.0, abs(dy) - self.box_y / 2)
        excess_z = max(0.0, abs(dz) - self.box_z / 2)
        return math.sqrt(excess_x**2 + excess_y**2 + excess_z**2)

    def _box_coordinates(self, x: float, y: float) -> tuple[float, float]:
        rotation = 2 * math.pi - self.box_orientation
        sin_val = math.sin(rotation)
        cos_val = math.cos(rotation)
        dx = x - self.x
        dy = y - self.y
        return (
            dx * cos_val - dy * sin_val,
            dy * cos_val + dx * sin_val,
        )

    def describe(self, map_id: int, x: float, y: float, z: float) -> dict:
        distance = self.distance_to(map_id, x, y, z)
        payload = {
            "trigger": self.id,
            "map_id": self.map_id,
            "position": {"x": round(self.x, 2), "y": round(self.y, 2), "z": round(self.z, 2)},
            "distance": round(distance, 2),
            "inside": self.contains(map_id, x, y, z, 0.5),
        }
        if self.radius > 0:
            payload["shape"] = "circle"
            payload["radius"] = round(self.radius, 2)
        else:
            payload["shape"] = "box"
            payload["box"] = {
                "x": round(self.box_x, 2),
                "y": round(self.box_y, 2),
                "z": round(self.box_z, 2),
                "orientation": round(self.box_orientation, 3),
            }
        return payload


EMPTY_AREA_TRIGGER_CATALOG: dict[int, AreaTrigger] = {}
AUTO_AREA_TRIGGER_RESPONSE_TIMEOUT_S = 2.0


def read_area_trigger_catalog(path: Path) -> dict[int, AreaTrigger]:
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    strings_start = 20 + count * size
    if (
        magic != b"WDBC"
        or fields < 10
        or size != fields * 4
        or strings_start + string_size != len(data)
    ):
        raise ValueError(f"expected a valid {path.name}")
    triggers: dict[int, AreaTrigger] = {}
    for index in range(count):
        row = struct.unpack_from("<IIffffffff", data, 20 + index * size)
        trigger_id = int(row[0])
        if trigger_id:
            triggers[trigger_id] = AreaTrigger(
                id=trigger_id,
                map_id=int(row[1]),
                x=float(row[2]),
                y=float(row[3]),
                z=float(row[4]),
                radius=float(row[5]),
                box_x=float(row[6]),
                box_y=float(row[7]),
                box_z=float(row[8]),
                box_orientation=float(row[9]),
            )
    return triggers


def _dbc_path(filename: str, data_dir: str | None) -> Path | None:
    root_text = data_dir or os.environ.get("WOWSWARM_DATA_DIR")
    if not root_text:
        return None
    root = Path(root_text)
    for relative in (
        Path("mangosd/extracted-data/5875/dbc"),
        Path("extracted-data/5875/dbc"),
        Path("5875/dbc"),
    ):
        candidate = root / relative / filename
        if candidate.is_file():
            return candidate
    return None


@lru_cache(maxsize=4)
def _cached_area_triggers(path: str, mtime_ns: int) -> dict[int, AreaTrigger]:
    del mtime_ns
    try:
        return read_area_trigger_catalog(Path(path))
    except (OSError, ValueError, struct.error):
        return EMPTY_AREA_TRIGGER_CATALOG


def load_area_trigger_catalog(data_dir: str | None = None) -> dict[int, AreaTrigger]:
    path = _dbc_path("AreaTrigger.dbc", data_dir)
    if path is None:
        return EMPTY_AREA_TRIGGER_CATALOG
    resolved = path.resolve()
    try:
        mtime = resolved.stat().st_mtime_ns
    except OSError:
        return EMPTY_AREA_TRIGGER_CATALOG
    return _cached_area_triggers(str(resolved), mtime)


@lru_cache(maxsize=4)
def portal_art(data_dir: str | None) -> dict[int, tuple[float, float, float]]:
    """Associate each rendered swirl with the closest local client trigger, if any."""
    dbc = _dbc_path("AreaTrigger.dbc", data_dir)
    if not dbc:
        return {}
    catalog = load_area_trigger_catalog(data_dir)
    try:
        markers = json.loads((dbc.parents[2] / "portal-art.json").read_text())
    except (OSError, ValueError):
        return {}
    result = {}
    for mid, x, y, z in markers:
        nearest = min(
            (t for t in catalog.values() if t.map_id == mid and t.distance_to(mid, x, y, z) <= 3),
            key=lambda t: math.dist((t.x, t.y, t.z), (x, y, z)),
            default=None,
        )
        if nearest:
            result[nearest.id] = (x, y, z + 2)
    return result


class PortalMixin:
    def _init_portals(self) -> None:
        self._portal_art = portal_art(self.settings.data_dir)
        self._visible_portals: set[int] = set()
        self.last_area_trigger_message: dict | None = None
        self._area_trigger_map_id: int | None = None
        self._area_trigger_inside: set[int] = set()
        self._pending_auto_area_triggers: list[dict] = []

    def _reset_portal_observations(self) -> None:
        self._visible_portals.clear()
        self.last_area_trigger_message = None
        self._area_trigger_map_id = None
        self._area_trigger_inside = set()
        self._pending_auto_area_triggers = []

    def _area_trigger_catalog(self) -> dict[int, AreaTrigger]:
        return load_area_trigger_catalog(self.settings.data_dir)

    def _containing_area_triggers(self) -> set[int]:
        if self.map_id is None or self.position is None:
            return set()
        return {
            trigger.id
            for trigger in self._area_trigger_catalog().values()
            if trigger.contains(self.map_id, self.position.x, self.position.y, self.position.z)
        }

    def _sync_area_triggers(self, *, reset: bool = False) -> None:
        """Report outside-to-inside AreaTrigger.dbc crossings like the game client."""
        if self.map_id is None or self.position is None:
            self._area_trigger_map_id = None
            self._area_trigger_inside = set()
            return
        map_id = int(self.map_id)
        current = self._containing_area_triggers()
        if reset or self._area_trigger_map_id != map_id:
            self._area_trigger_map_id = map_id
            self._area_trigger_inside = current
            return
        entered = current - self._area_trigger_inside
        self._area_trigger_inside = current
        if not entered or self.conn is None or self.closed.is_set():
            return
        position = self.position.rounded()
        sent_at = time.monotonic()
        for trigger_id in sorted(entered):
            self.conn.send(packets.CMSG_AREATRIGGER, packets.area_trigger(trigger_id))
            # All crossings go to the server, including hidden quest/inn triggers.
            # Only a rendered portal can generate a public discovery event.
            if trigger_id not in self._portal_art:
                continue
            self._pending_auto_area_triggers.append(
                {
                    "trigger": trigger_id,
                    "from_map": map_id,
                    "from_position": position,
                    "sent_at": sent_at,
                }
            )
            self.journal.record(
                "area_trigger_entered",
                trigger=trigger_id,
                map_id=map_id,
                position=position,
            )

    def _take_pending_auto_area_trigger(self) -> dict | None:
        now = time.monotonic()
        self._pending_auto_area_triggers = [
            pending
            for pending in self._pending_auto_area_triggers
            if now - pending["sent_at"] <= AUTO_AREA_TRIGGER_RESPONSE_TIMEOUT_S
        ]
        return self._pending_auto_area_triggers.pop(0) if self._pending_auto_area_triggers else None

    def _finish_auto_area_trigger(self, *, denied: bool = False, message: str = "") -> None:
        if self._travel_active_action == "portal":
            return
        pending = self._take_pending_auto_area_trigger()
        if pending is None:
            return
        trigger_id = pending["trigger"]
        from_map = pending["from_map"]
        from_position = pending["from_position"]
        if denied:
            result = {
                "result": "denied",
                "reason": "requirement_not_met",
                "trigger": trigger_id,
                "from_map": from_map,
                "position": from_position,
                "message": message,
            }
            self.journal.record(
                "area_trigger_denied",
                trigger=trigger_id,
                from_map=from_map,
                position=from_position,
                message=message,
            )
            self._travel_on_portal_result(trigger_id, result=result, denied=True)
            return
        to_map = self.map_id
        to_position = self.position.rounded() if self.position else None
        result = {
            "result": "traversed",
            "trigger": trigger_id,
            "from_map": from_map,
            "from_position": from_position,
            "to_map": to_map,
            "position": to_position,
        }
        self.journal.record(
            "portal_traversed",
            trigger=trigger_id,
            from_map=from_map,
            to_map=to_map,
            from_position=from_position,
            position=to_position,
        )
        self._travel_on_portal_result(trigger_id, result=result)

    def nearby_area_triggers(self, radius: float = 20.0) -> list[dict]:
        """Return client-known area triggers whose volume is within ``radius``."""
        if (
            self.map_id is None
            or self.position is None
            or isinstance(radius, bool)
            or not isinstance(radius, (int, float))
            or not math.isfinite(radius)
            or radius < 0
        ):
            return []
        found = []
        for trigger in self._area_trigger_catalog().values():
            if trigger.map_id != self.map_id or trigger.id not in self._visible_portals:
                continue
            distance = trigger.distance_to(
                self.map_id, self.position.x, self.position.y, self.position.z
            )
            if distance <= radius:
                found.append(
                    trigger.describe(self.map_id, self.position.x, self.position.y, self.position.z)
                )
        found.sort(key=lambda row: (row["distance"], row["trigger"]))
        self._travel_on_nearby_area_triggers(found)
        return found

    async def enter_area_trigger(self, trigger_id: int) -> dict:
        """Enter a nearby area-trigger portal and observe denial or map change."""
        async with self._actions:
            if isinstance(trigger_id, bool) or not isinstance(trigger_id, int) or trigger_id <= 0:
                return self._failure("enter_area_trigger", "invalid_trigger", trigger=trigger_id)
            trigger = self._area_trigger_catalog().get(trigger_id)
            if trigger is None or trigger_id not in self._visible_portals:
                return self._failure("enter_area_trigger", "unknown_trigger", trigger=trigger_id)
            if self.conn is None:
                return self._failure("enter_area_trigger", "not_connected", trigger=trigger_id)
            if self.map_id is None or self.position is None:
                return self._failure("enter_area_trigger", "no_position", trigger=trigger_id)
            if not trigger.contains(
                self.map_id, self.position.x, self.position.y, self.position.z, delta=0.5
            ):
                return self._failure("enter_area_trigger", "not_inside_trigger", trigger=trigger_id)

            from_map = self.map_id
            from_position = self.position.rounded()
            self._pending_auto_area_triggers.clear()
            self.journal.record(
                "area_trigger_used",
                trigger=trigger_id,
                map_id=from_map,
                position=from_position,
            )
            self._travel_active_action = "portal"
            try:
                reply = await self._game_request(
                    "enter_area_trigger",
                    packets.CMSG_AREATRIGGER,
                    packets.area_trigger(trigger_id),
                    lambda packet: (
                        packet.name == "SMSG_AREA_TRIGGER_MESSAGE"
                        or packet.name == "SMSG_NEW_WORLD"
                        or (
                            packet.name == "MSG_MOVE_TELEPORT_ACK_Server"
                            and packet.message.guid == self.guid
                        )
                    ),
                    trigger=trigger_id,
                )
            finally:
                self._travel_active_action = None
            if reply is None:
                self._travel_on_portal_result(
                    trigger_id,
                    result={
                        "from_map": from_map,
                        "from_position": from_position,
                        "reason": "timeout",
                    },
                    denied=True,
                )
                return self._failure("enter_area_trigger", "timeout", trigger=trigger_id)
            if reply.name == "SMSG_AREA_TRIGGER_MESSAGE":
                message = str(reply.message.message)
                result = {
                    "result": "denied",
                    "reason": "requirement_not_met",
                    "trigger": trigger_id,
                    "from_map": from_map,
                    "position": from_position,
                    "message": message,
                }
                self.journal.record(
                    "area_trigger_denied",
                    trigger=trigger_id,
                    from_map=from_map,
                    position=from_position,
                    message=message,
                )
                self._travel_on_portal_result(trigger_id, result=result, denied=True)
                return result

            if reply.name == "SMSG_NEW_WORLD" and self.guid is not None:
                if self.conn is not None:
                    await self.conn.drain()
                await self.wait_until(
                    lambda: self.objects.get(self.guid) is not None,
                    timeout=5.0,
                )
            to_map = self.map_id
            to_position = self.position.rounded() if self.position else None
            result = {
                "result": "traversed",
                "trigger": trigger_id,
                "from_map": from_map,
                "from_position": from_position,
                "to_map": to_map,
                "position": to_position,
            }
            self.journal.record(
                "portal_traversed",
                trigger=trigger_id,
                from_map=from_map,
                to_map=to_map,
                from_position=from_position,
                position=to_position,
            )
            self._travel_on_portal_result(trigger_id, result=result)
            return result

    def _on_SMSG_AREA_TRIGGER_MESSAGE(self, m) -> None:
        message = str(m.message)
        self.last_area_trigger_message = {
            "message": message,
            "map_id": self.map_id,
            "position": self.position.rounded() if self.position else None,
        }
        self.journal.record("area_trigger_message", **self.last_area_trigger_message)
        self._finish_auto_area_trigger(denied=True, message=message)

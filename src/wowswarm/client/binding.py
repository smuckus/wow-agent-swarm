"""Innkeeper home binding and home-location observations."""

from __future__ import annotations

from copy import deepcopy

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text
from wowswarm.client.objects import UNIT_NPC_FLAG_INNKEEPER, F


def _enum_name(value) -> str:
    name = getattr(value, "name", None)
    return name.lower() if isinstance(name, str) else str(value).lower()


def _rounded_position(position) -> dict[str, float]:
    return {
        "x": round(float(position.x), 2),
        "y": round(float(position.y), 2),
        "z": round(float(position.z), 2),
    }


class BindingMixin:
    def _reset_binding_observations(self) -> None:
        self.home: dict | None = None

    def _innkeeper_error(self, innkeeper: int) -> str | None:
        creature = self.objects.get(innkeeper)
        if (
            creature is None
            or creature.kind != "creature"
            or not int(creature.fields.get(F.UNIT_NPC_FLAGS, 0)) & UNIT_NPC_FLAG_INNKEEPER
            or int(creature.fields.get(F.UNIT_HEALTH, 1)) <= 0
        ):
            return "innkeeper_not_visible"
        position = creature.current_position()
        if position is None or self.position is None or position.distance_to(self.position) > 5:
            return "innkeeper_out_of_range"
        if self.conn is None:
            return "not_connected"
        return None

    def _on_SMSG_BINDPOINTUPDATE(self, m) -> None:
        self.home = {
            "map": _enum_name(m.map),
            "map_id": int(getattr(m.map, "value", 0)),
            "area": _enum_name(m.area),
            "area_id": int(getattr(m.area, "value", 0)),
            "position": _rounded_position(m.position),
        }
        self.journal.record("bindpoint", **deepcopy(self.home))
        self._travel_on_player_bound(deepcopy(self.home))

    def _on_SMSG_PLAYERBOUND(self, m) -> None:
        binder = guid_text(int(m.guid))
        area = _enum_name(m.area)
        area_id = int(getattr(m.area, "value", 0))
        if self.home is None:
            self.home = {
                "map": str(self.map_id),
                "map_id": self.map_id,
                "position": self.position.rounded() if self.position else None,
            }
        self.home["area"] = area
        self.home["area_id"] = area_id
        self.home["binder"] = binder
        self.journal.record("player_bound", binder=binder, area=area, area_id=area_id)
        self._travel_on_player_bound(deepcopy(self.home))

    async def bind_home(self, innkeeper: int) -> dict:
        """Bind this character at a visible, living innkeeper within 5 yards."""
        async with self._actions:
            action = "bind_home"
            if error := self._innkeeper_error(innkeeper):
                return self._failure(action, error, innkeeper=guid_text(innkeeper))
            reply = await self._game_request(
                action,
                packets.CMSG_BINDER_ACTIVATE,
                packets.guid_body(innkeeper),
                lambda p: p.name == "SMSG_PLAYERBOUND" and p.message.guid == innkeeper,
                innkeeper=guid_text(innkeeper),
            )
            if reply is None:
                return self._failure(action, "timeout", innkeeper=guid_text(innkeeper))
            binder = guid_text(innkeeper)
            if self.home is None:
                self.home = {
                    "map": str(self.map_id),
                    "map_id": self.map_id,
                    "position": self.position.rounded() if self.position else None,
                }
            self.home["binder"] = binder
            self.home["area"] = _enum_name(reply.message.area)
            self.home["area_id"] = int(getattr(reply.message.area, "value", 0))
            home = deepcopy(self.home)
            self.journal.record("home_bound", **deepcopy(home))
            self._travel_on_player_bound(deepcopy(home))
            return {"result": "bound", **home}

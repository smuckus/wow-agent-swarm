"""Player-facing observations and controls for a single logged-in character."""

import asyncio
import math
import time
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy

from wowswarm.client.client import ClientError, HeadlessClient
from wowswarm.client.events import (
    Callback,
    CallbackSubscription,
    ConditionEvent,
    ObservationEvent,
    ObservationStream,
    invoke_callback,
    player_visible,
)
from wowswarm.client.objects import F
from wowswarm.client.spells import describe_spells
from wowswarm.roads import DEFAULT_ROAD_VIEW_RADIUS

RECOVERY_OBSERVATION_RADIUS = 130.0
# Spirit Healer resurrection damages equipment and can impose resurrection
# sickness. Walk to the corpse for normal graveyard runs and reserve the healer
# for genuinely distant or unavailable corpses.
CORPSE_PRIORITY_RADIUS = 500.0


def character_alive(character: Mapping | None) -> bool:
    """Whether a snapshot describes a living, non-ghost character."""
    return (
        isinstance(character, Mapping)
        and bool(character.get("alive"))
        and not character.get("ghost")
        and not character.get("dead")
    )


class PlayerAPI:
    """Expose controls for scripted play and the client's own observations."""

    def __init__(self, client: HeadlessClient) -> None:
        self._client = client

    def snapshot(self, *, radius: float = 50.0) -> dict:
        """Return a detached view of the character's observations and current UI."""
        client = self._client
        client._sync_transport_position()
        me = client.me
        character = me.describe() if me is not None else None
        location = client.current_location()
        if character is not None:
            character["position"] = client.position.rounded() if client.position else None
            character["map_id"] = client.map_id
            character["location"] = location
            character["money"] = client.money
            character["xp"] = me.fields.get(F.PLAYER_XP)
            character["next_level_xp"] = me.fields.get(F.PLAYER_NEXT_LEVEL_XP)
            character["auras"] = client.auras()
            character["sheet"] = me.character_sheet()
            character["ghost"] = client.ghost
            character["dead"] = client.dead
        # Capture this immediately after the character state above. Building
        # the rest of the snapshot can take long enough for a moving transport
        # to advance, which would make the two positions describe different
        # instants.
        transport = client.transport_ride_summary()
        nearby = client.nearby(radius)
        creature_names: dict[int, str] = {}
        raw_names = getattr(client, "_creature_names", {})
        if isinstance(raw_names, dict):
            for entry, name in raw_names.items():
                if len(creature_names) >= 512:
                    break
                if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name:
                    creature_names[entry] = name[:48]
        for unit in nearby:
            if unit.get("type") != "creature":
                continue
            entry = unit.get("entry")
            name = unit.get("name")
            if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name:
                creature_names.setdefault(entry, name[:48])
        item_names: dict[int, str] = {}
        raw_items = getattr(client, "_item_info", {})
        if isinstance(raw_items, dict):
            for entry, info in raw_items.items():
                if len(item_names) >= 512:
                    break
                name = info.get("name") if isinstance(info, dict) else None
                if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name:
                    item_names[entry] = name[:48]
        gameobject_names: dict[int, str] = {}
        raw_objects = getattr(client, "_gameobject_names", {})
        if isinstance(raw_objects, dict):
            for entry, name in raw_objects.items():
                if len(gameobject_names) >= 512:
                    break
                if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name:
                    gameobject_names[entry] = name[:48]
        for unit in nearby:
            if unit.get("type") != "gameobject":
                continue
            entry = unit.get("entry")
            name = unit.get("name")
            if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name:
                gameobject_names.setdefault(entry, name[:48])
        quests = deepcopy(client.quests)
        for observed in quests.values():
            if not isinstance(observed, dict):
                continue
            objectives = observed.get("objectives")
            if not isinstance(objectives, list):
                continue
            for objective in objectives:
                if not isinstance(objective, dict):
                    continue
                creature_id = objective.get("creature_id")
                creature_id = creature_id if isinstance(creature_id, int) else 0
                gameobject_id = objective.get("gameobject_id")
                gameobject_id = gameobject_id if isinstance(gameobject_id, int) else 0
                if not gameobject_id and creature_id & 0x80000000:
                    gameobject_id = creature_id & 0x7FFFFFFF
                    creature_id = 0
                    objective["creature_id"] = 0
                    objective["gameobject_id"] = gameobject_id
                if objective.get("label"):
                    continue
                if creature_id in creature_names:
                    objective["label"] = creature_names[creature_id]
                    continue
                if gameobject_id in gameobject_names:
                    objective["label"] = gameobject_names[gameobject_id]
                    continue
                item_id = objective.get("required_item_id")
                if isinstance(item_id, int) and item_id in item_names:
                    objective["label"] = item_names[item_id]
        return {
            "character": character,
            "spellbook": self.spellbook(),
            "nearby": nearby,
            "creature_names": creature_names,
            "item_names": item_names,
            "gameobject_names": gameobject_names,
            "dialog": deepcopy(client.dialog),
            "readable": deepcopy(client.readable),
            "page_texts": deepcopy(client.page_texts),
            "professions": client.professions(),
            "tracked_resources": client.tracked_resources(),
            "tracked_nodes": client.tracked_nodes(radius),
            "recipes": client.recipes(),
            "last_area_trigger_message": deepcopy(client.last_area_trigger_message),
            "transports": client.cached_transports(),
            "transport": transport,
            "travel": client.travel_graph(),
            "quests": quests,
            "quest_log": client.quest_log,
            "party": client.party,
            "trade": client.trade,
            "inventory": client.carried_inventory,
            "equipment": client.equipment,
            "buyback": client.buyback,
            "home": deepcopy(client.home),
            "corpse": client.corpse_summary(),
            "talent_points": client.talent_points(),
            "auction": deepcopy(client.auction_house),
            "flight": deepcopy(client.flight),
            "roads": client.nearby_roads(radius),
            "journal_id": client.journal.id,
            "state_version": client.journal.state_version,
            "event_sequence": client.journal.sequence,
        }

    async def refresh_snapshot(self) -> dict:
        """Read current observations after a world-message round trip."""
        client = self._client
        if client.closed.is_set() or client.conn is None or client.me is None:
            raise ClientError("a logged-in character is required for fresh observations")
        await client.sync()
        if client.closed.is_set() or client.conn is None or client.me is None:
            raise ClientError("the character disconnected during observation refresh")
        return self.snapshot()

    def events(
        self,
        kinds: Iterable[str] | None = None,
        *,
        since: float | None = None,
        until: float | None = None,
        after: int | None = None,
    ) -> list[dict]:
        """Read detached journal entries, with player chat restricted to /say."""
        entries = self._client.journal.query(kinds, since=since, until=until, after=after)
        return deepcopy([entry for entry in entries if player_visible(entry)])

    def observe_events(
        self,
        kinds: Iterable[str] | None = None,
        *,
        after: int | None = None,
        max_pending: int = 256,
    ) -> ObservationStream:
        """Subscribe now, optionally replaying retained observations after a cursor."""
        return ObservationStream(self._client.journal, kinds, after, max_pending)

    def event_at(self, journal_id: str, sequence: int) -> dict | None:
        """Read one player-visible event from this client's retained journal."""
        journal = self._client.journal
        entry = journal.get(sequence) if journal.id == journal_id else None
        return deepcopy(entry) if entry is not None and player_visible(entry) else None

    def on_event(
        self,
        callback: Callback[ObservationEvent],
        kinds: Iterable[str] | None = None,
        *,
        after: int | None = None,
        max_pending: int = 256,
    ) -> CallbackSubscription:
        """Deliver each matching observation to a synchronous or async callback."""
        return CallbackSubscription(
            self.observe_events(kinds, after=after, max_pending=max_pending), callback
        )

    def on_condition(
        self,
        kind: str,
        predicate: Callable[[ObservationEvent, dict], bool],
        callback: Callback[ConditionEvent],
        kinds: Iterable[str] | None = None,
        *,
        mode: str = "rising",
        max_pending: int = 256,
    ) -> CallbackSubscription:
        """Evaluate a policy-supplied condition on matching observations."""
        if mode not in ("rising", "level", "changed"):
            raise ValueError("mode must be rising, level, or changed")
        previous = False

        async def evaluate(event: ObservationEvent) -> None:
            nonlocal previous
            snapshot = self.snapshot()
            active = bool(predicate(event, snapshot))
            changed = active != previous
            previous = active
            if (active and (mode == "level" or changed)) or (changed and mode == "changed"):
                await invoke_callback(
                    callback, ConditionEvent(kind, active, snapshot["state_version"], event)
                )

        return self.on_event(evaluate, kinds, max_pending=max_pending)

    async def move_to(
        self,
        x: float,
        y: float,
        z: float,
        *,
        pathfind: bool = True,
        max_yards: float | None = None,
    ) -> dict:
        return await self._client.move_to(x, y, z, pathfind=pathfind, max_yards=max_yards)

    def nearby_roads(self, radius: float = DEFAULT_ROAD_VIEW_RADIUS) -> dict:
        return self._client.nearby_roads(radius)

    async def follow_road(
        self,
        heading: float | None = None,
        *,
        max_yards: float = 50.0,
        stop_at_junction: bool = True,
        segment: int | None = None,
    ) -> dict:
        return await self._client.follow_road(
            heading, max_yards=max_yards, stop_at_junction=stop_at_junction, segment=segment
        )

    async def travel_road_to(
        self,
        x: float,
        y: float,
        z: float | None = None,
        *,
        max_yards: float | None = None,
    ) -> dict:
        return await self._client.travel_road_to(x, y, z, max_yards=max_yards)

    async def face(self, guid: int) -> dict:
        return await self._client.face(guid)

    async def turn(self, heading: float) -> dict:
        return await self._client.turn(heading)

    async def target(self, guid: int | None) -> dict:
        return await self._client.target(guid)

    async def attack(self, guid: int) -> dict:
        return await self._client.attack(guid)

    async def stop_attack(self) -> dict:
        return await self._client.stop_attack()

    def auras(self, guid: int | None = None) -> list[dict]:
        return self._client.auras(guid)

    async def cancel_aura(self, spell: int) -> dict:
        return await self._client.cancel_aura(spell)

    async def cast(self, spell: int, guid: int | None = None) -> dict:
        return await self._client.cast(spell, guid)

    async def loot(self, guid: int, *, timeout: float = 10.0) -> dict:
        return await self._client.loot(guid, timeout=timeout)

    async def loot_item(self, slot: int) -> dict:
        return await self._client.loot_item(slot)

    async def loot_money(self) -> dict:
        return await self._client.loot_money()

    async def release_spirit(self) -> dict:
        return await self._client.release_spirit()

    async def reclaim_corpse(self) -> dict:
        return await self._client.reclaim_corpse()

    async def spirit_heal(self, guid: int) -> dict:
        return await self._client.spirit_heal(guid)

    @staticmethod
    def _spirit_healer(snapshot: dict) -> dict | None:
        return next(
            (
                unit
                for unit in snapshot.get("nearby", ())
                if isinstance(unit, Mapping) and int(unit.get("npc_flags") or 0) & 0x20
            ),
            None,
        )

    @staticmethod
    def _valid_position(value) -> tuple[float, float, float] | None:
        if not isinstance(value, Mapping):
            return None
        try:
            return (float(value["x"]), float(value["y"]), float(value["z"]))
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _unit_distance(unit: Mapping, character: Mapping) -> float | None:
        distance = unit.get("distance")
        if isinstance(distance, (int, float)) and not isinstance(distance, bool):
            return float(distance)
        origin = PlayerAPI._valid_position(character.get("position"))
        target = PlayerAPI._valid_position(unit.get("position"))
        if origin is None or target is None:
            return None
        return math.dist(origin, target)

    @staticmethod
    def _corpse_distance(character: Mapping, corpse: object) -> float | None:
        if not isinstance(corpse, Mapping) or corpse.get("result") != "found":
            return None
        if corpse.get("map") != character.get("map_id"):
            return None
        distance = corpse.get("distance_yards")
        if isinstance(distance, (int, float)) and not isinstance(distance, bool):
            return float(distance)
        origin = PlayerAPI._valid_position(character.get("position"))
        target = PlayerAPI._valid_position(corpse)
        if origin is None or target is None:
            return None
        return math.dist(origin, target)

    async def _recover_at_safe_point(self, safe_position: Mapping, *, path_segments: int) -> dict:
        target = self._valid_position(safe_position)
        if target is None:
            return {"result": "failed", "reason": "invalid_safe_position"}
        for _ in range(max(1, path_segments)):
            snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
            character = snapshot.get("character") or {}
            if character_alive(character):
                return {"result": "alive"}
            if healer := self._spirit_healer(snapshot):
                distance = self._unit_distance(healer, character)
                if distance is None or distance <= 4.0:
                    return await self.spirit_heal(int(healer["guid"], 16))
                healer_position = self._valid_position(healer.get("position"))
                if healer_position is None:
                    return await self.spirit_heal(int(healer["guid"], 16))
                moved = await self.move_to(*healer_position, max_yards=150.0)
                if moved.get("result") not in {"arrived", "partial"}:
                    break
                continue
            moved = await self.move_to(*target, max_yards=150.0)
            if moved.get("result") not in {"arrived", "partial"}:
                break
        snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
        character = snapshot.get("character") or {}
        if character_alive(character):
            return {"result": "alive"}
        if (healer := self._spirit_healer(snapshot)) and (
            self._unit_distance(healer, character) is None
            or self._unit_distance(healer, character) <= 5.0
        ):
            return await self.spirit_heal(int(healer["guid"], 16))
        return {"result": "failed", "reason": "no_spirit_healer"}

    async def _finish_corpse_reclaim(self, reclaimed: dict) -> dict:
        if reclaimed.get("result") == "resurrected":
            escaped = await self.escape_attackers(proactive=True)
            if escaped.get("result") == "dead":
                return {"result": "failed", "reason": "died_during_recovery_escape"}
        return reclaimed

    async def recover(
        self,
        *,
        path_segments: int = 8,
        safe_position: Mapping | None = None,
    ) -> dict:
        """Release spirit, reclaim the corpse, or fall back to a visible spirit healer."""
        if type(path_segments) is not int or path_segments < 0:
            raise ValueError("path_segments must be a non-negative integer")
        snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
        character = snapshot.get("character") or {}
        if character_alive(character):
            return {"result": "alive"}
        if not character.get("ghost"):
            released = await self.release_spirit()
            if released.get("result") not in {"sent", "already_ghost"}:
                return released
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
                character = snapshot.get("character") or {}
                if character_alive(character):
                    return {"result": "alive"}
                if character.get("ghost"):
                    break
        safe_target = self._valid_position(safe_position)
        corpse = snapshot.get("corpse")
        ghost_corpse_distance = self._corpse_distance(character, corpse)
        if ghost_corpse_distance is not None and ghost_corpse_distance <= 15.0:
            reclaimed = await self.reclaim_corpse()
            if reclaimed.get("result") in {"resurrected", "delayed"}:
                return await self._finish_corpse_reclaim(reclaimed)
            snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
            character = snapshot.get("character") or {}
            corpse = snapshot.get("corpse")
            ghost_corpse_distance = self._corpse_distance(character, corpse)
        prefer_safe_point = safe_target is not None and character.get("ghost")
        if prefer_safe_point and isinstance(corpse, dict) and corpse.get("result") == "found":
            try:
                corpse_distance = math.dist(
                    (float(corpse["x"]), float(corpse["y"]), float(corpse["z"])),
                    safe_target,
                )
                prefer_safe_point = corpse_distance >= 80.0 and (
                    ghost_corpse_distance is None or ghost_corpse_distance > CORPSE_PRIORITY_RADIUS
                )
            except (KeyError, TypeError, ValueError):
                pass
        if prefer_safe_point:
            recovered = await self._recover_at_safe_point(
                safe_position, path_segments=path_segments
            )
            if recovered.get("result") in {"alive", "resurrected"}:
                return recovered
        for _ in range(path_segments):
            snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
            character = snapshot.get("character") or {}
            if character_alive(character):
                return {"result": "alive"}
            corpse = snapshot.get("corpse")
            if not isinstance(corpse, dict) or corpse.get("result") != "found":
                break
            if corpse.get("map") != character.get("map_id"):
                break
            if float(corpse.get("distance_yards", float("inf"))) <= 15.0:
                reclaimed = await self.reclaim_corpse()
                if reclaimed.get("result") in {"resurrected", "delayed"}:
                    return await self._finish_corpse_reclaim(reclaimed)
                break
            moved = await self.move_to(
                float(corpse["x"]),
                float(corpse["y"]),
                float(corpse["z"]),
                max_yards=100.0,
            )
            if moved.get("result") not in {"arrived", "partial"}:
                break
        snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
        character = snapshot.get("character") or {}
        if character_alive(character):
            return {"result": "alive"}
        corpse = snapshot.get("corpse")
        if (
            isinstance(corpse, dict)
            and corpse.get("result") == "found"
            and corpse.get("map") == character.get("map_id")
            and float(corpse.get("distance_yards", float("inf"))) <= 15.0
        ):
            reclaimed = await self.reclaim_corpse()
            if reclaimed.get("result") in {"resurrected", "delayed"}:
                return await self._finish_corpse_reclaim(reclaimed)
        healer = self._spirit_healer(snapshot)
        healer_distance = self._unit_distance(healer, character) if healer is not None else None
        if healer is not None:
            if healer_distance is None or healer_distance <= 5.0:
                healed = await self.spirit_heal(int(healer["guid"], 16))
                if healed.get("result") == "resurrected":
                    return healed
            elif healer_position := self._valid_position(healer.get("position")):
                recovered = await self._recover_at_safe_point(
                    {"x": healer_position[0], "y": healer_position[1], "z": healer_position[2]},
                    path_segments=path_segments,
                )
                if recovered.get("result") in {"alive", "resurrected"}:
                    return recovered
        return {"result": "failed", "reason": "no_recovery_path"}

    @staticmethod
    def _attacking_units(snapshot: Mapping) -> list[Mapping]:
        character = snapshot.get("character") or {}
        own_guid = str(character.get("guid") or "").casefold()
        if not own_guid:
            return []
        return [
            unit
            for unit in snapshot.get("nearby", ()) or ()
            if isinstance(unit, Mapping)
            and unit.get("alive", True)
            and str(unit.get("target") or "").casefold() == own_guid
        ]

    @staticmethod
    def _nearby_threats(snapshot: Mapping, *, radius: float = 20.0) -> list[Mapping]:
        character = snapshot.get("character") or {}
        origin = PlayerAPI._valid_position(character.get("position"))
        if origin is None:
            return []
        raw_character_level = character.get("level")
        character_level = (
            raw_character_level
            if isinstance(raw_character_level, int) and not isinstance(raw_character_level, bool)
            else 0
        )
        service_flags = (
            "is_questgiver",
            "is_vendor",
            "is_trainer",
            "is_flightmaster",
            "is_innkeeper",
            "is_auctioneer",
            "can_repair",
        )
        threats = []
        for unit in snapshot.get("nearby", ()) or ():
            if not isinstance(unit, Mapping) or unit.get("type") != "creature":
                continue
            if not unit.get("alive", True):
                continue
            if any(unit.get(flag) for flag in service_flags):
                continue
            raw_level = unit.get("level")
            level = (
                raw_level if isinstance(raw_level, int) and not isinstance(raw_level, bool) else 0
            )
            if level <= 0:
                continue
            if character_level > 0 and not (character_level - 2 <= level <= character_level + 10):
                continue
            position = PlayerAPI._valid_position(unit.get("position"))
            if position is not None and math.dist(origin, position) <= radius:
                threats.append(unit)
        return threats

    @classmethod
    def _retreat_points(
        cls, character: Mapping, threats: list[Mapping], distance: float
    ) -> list[tuple[float, float, float]]:
        origin = cls._valid_position(character.get("position"))
        if origin is None:
            return []
        x, y, z = origin
        threat_positions = []
        for unit in threats:
            position = cls._valid_position(unit.get("position"))
            if position is not None:
                threat_positions.append((position[0], position[1]))
        scored = []
        for step in range(8):
            angle = math.radians(step * 45)
            px = x + distance * math.cos(angle)
            py = y + distance * math.sin(angle)
            clearance = (
                min(math.hypot(px - tx, py - ty) for tx, ty in threat_positions)
                if threat_positions
                else 0.0
            )
            scored.append((-clearance, angle, px, py))
        scored.sort(key=lambda row: (row[0], row[1]))
        points = [(px, py, z) for _, _, px, py in scored]
        for _, angle, _, _ in scored[:4]:
            points.append(
                (
                    x + distance * 0.45 * math.cos(angle),
                    y + distance * 0.45 * math.sin(angle),
                    z,
                )
            )
        return points

    async def escape_attackers(
        self, *, distance: float = 45.0, path_segments: int = 3, proactive: bool = False
    ) -> dict:
        """Run clear of attackers or nearby dangerous mobs after recovery."""
        if type(path_segments) is not int or path_segments < 1:
            raise ValueError("path_segments must be a positive integer")
        if (
            not isinstance(distance, (int, float))
            or isinstance(distance, bool)
            or not math.isfinite(distance)
            or distance <= 0
        ):
            raise ValueError("distance must be a positive finite number")
        moved = False
        tracked: dict[str, Mapping] = {}
        for _ in range(path_segments):
            snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
            character = snapshot.get("character") or {}
            if not character_alive(character):
                return {"result": "dead"}
            threats = self._attacking_units(snapshot)
            if character.get("in_combat") and not threats:
                threats = self._nearby_threats(snapshot, radius=20.0)
            if proactive and not threats:
                if not tracked:
                    tracked = {
                        str(unit.get("guid")): unit
                        for unit in self._nearby_threats(snapshot, radius=20.0)
                        if unit.get("guid")
                    }
                if tracked:
                    origin = self._valid_position(character.get("position"))
                    nearby = {
                        str(unit.get("guid")): unit
                        for unit in snapshot.get("nearby", ()) or ()
                        if isinstance(unit, Mapping) and unit.get("guid")
                    }
                    next_tracked = {}
                    tracked_threats = []
                    for guid, unit in tracked.items():
                        current = nearby.get(guid, unit)
                        if not current.get("alive", True):
                            continue
                        position = self._valid_position(current.get("position"))
                        if (
                            origin is None
                            or position is None
                            or math.dist(origin, position) <= 65.0
                        ):
                            next_tracked[guid] = current
                            tracked_threats.append(current)
                    tracked = next_tracked
                    threats = tracked_threats
            if not threats and not character.get("in_combat"):
                return {"result": "escaped" if moved else "safe"}
            candidates = self._retreat_points(character, threats, float(distance))
            if not candidates:
                break
            for destination in candidates[:12]:
                result = await self.move_to(*destination, max_yards=float(distance))
                if result.get("result") in {"arrived", "partial"}:
                    moved = True
                    break
            else:
                break
        snapshot = self.snapshot(radius=RECOVERY_OBSERVATION_RADIUS)
        character = snapshot.get("character") or {}
        if not character_alive(character):
            return {"result": "dead"}
        if self._attacking_units(snapshot) or character.get("in_combat"):
            if moved:
                return {"result": "moved"}
            return {"result": "failed", "reason": "remained_in_combat"}
        return {"result": "escaped" if moved else "safe"}

    async def release_loot(self) -> dict:
        return await self._client.release_loot()

    async def talk_to(self, guid: int) -> dict:
        return await self._client.talk_to(guid)

    async def read_object(self, guid: int) -> dict:
        return await self._client.read_object(guid)

    async def read_page(self, page_id: int) -> dict:
        return await self._client.read_page(page_id)

    def skills(self) -> list[dict]:
        return self._client.skills()

    def professions(self) -> list[dict]:
        return self._client.professions()

    def tracked_resources(self) -> dict:
        return self._client.tracked_resources()

    def tracked_nodes(self, radius: float = 100.0) -> list[dict]:
        return self._client.tracked_nodes(radius)

    def recipes(self) -> list[dict]:
        return self._client.recipes()

    def recipe(self, recipe_id: int) -> dict | None:
        return self._client.recipe(recipe_id)

    async def track(self, skill_id: int) -> dict:
        return await self._client.track(skill_id)

    async def craft(self, recipe_id: int) -> dict:
        return await self._client.craft(recipe_id)

    async def gather(self, node: int) -> dict:
        return await self._client.gather(node)

    async def skin(self, corpse: int) -> dict:
        return await self._client.skin(corpse)

    async def disenchant(self, item: int) -> dict:
        return await self._client.disenchant(item)

    async def fish(self, *, timeout: float = 60.0) -> dict:
        return await self._client.fish(timeout=timeout)

    async def transports(self) -> list[dict]:
        return await self._client.observe_transports()

    async def transport_status(self, guid: int) -> dict | None:
        return await self._client.transport_status(guid)

    async def transport_point(
        self,
        guid: int,
        local_x: float = 0.0,
        local_y: float = 0.0,
        local_z: float = 0.0,
        local_orientation: float = 0.0,
    ) -> dict | None:
        return await self._client.transport_point(
            guid, local_x, local_y, local_z, local_orientation
        )

    async def wait_for_transport_stop(
        self, entry: int, *, map_id: int | None = None, timeout: float = 600.0
    ) -> dict:
        return await self._client.wait_for_transport_stop(entry, map_id=map_id, timeout=timeout)

    async def board_transport(self, guid: int) -> dict:
        return await self._client.board_transport(guid)

    async def leave_transport(self) -> dict:
        return await self._client.leave_transport()

    def travel_graph(
        self,
        *,
        mode: str | None = None,
        verified_only: bool = False,
        include_partial: bool = True,
    ) -> dict:
        return self._client.travel_graph(
            mode=mode,
            verified_only=verified_only,
            include_partial=include_partial,
        )

    def taxi_knowledge(self) -> dict:
        return self._client.taxi_knowledge()

    def plan_travel(self, destination: str, *, policy: str = "fastest") -> dict:
        return self._client.plan_travel(destination, policy=policy)

    async def travel_to(self, destination: str, *, policy: str = "fastest") -> dict:
        return await self._client.travel_to(destination, policy=policy)

    def travel_connection(self, connection_id: str) -> dict | None:
        return self._client.travel_connection(connection_id)

    def travel_places(self, *, map_id: int | None = None, name: str | None = None) -> list[dict]:
        places = self._client.travel_graph()["places"]
        if map_id is not None:
            places = [place for place in places if place.get("map_id") == map_id]
        if name is not None:
            wanted = name.replace("_", " ").casefold()
            places = [
                place for place in places if str(place.get("name") or "").casefold() == wanted
            ]
        return places

    def save_travel_knowledge(self, path: str | None = None) -> dict:
        return self._client.save_travel_knowledge(path)

    def load_travel_knowledge(self, source: str | dict) -> dict:
        return self._client.load_travel_knowledge(source)

    async def select_gossip(self, guid: int, option: int, code: str | None = None) -> dict:
        return await self._client.select_gossip(guid, option, code)

    async def quest_status(self, guid: int) -> dict:
        return await self._client.quest_status(guid)

    async def quest_details(self, guid: int, quest: int) -> dict:
        return await self._client.quest_details(guid, quest)

    async def quest_info(self, quest: int) -> dict:
        return await self._client.quest_info(quest)

    async def accept_quest(self, guid: int, quest: int) -> dict:
        return await self._client.accept_quest(guid, quest)

    async def complete_quest(self, guid: int, quest: int) -> dict:
        return await self._client.complete_quest(guid, quest)

    async def abandon_quest(self, quest: int) -> dict:
        return await self._client.abandon_quest(quest)

    async def choose_reward(self, guid: int, quest: int, choice: int = 0) -> dict:
        return await self._client.choose_reward(guid, quest, choice)

    async def list_vendor_stock(self, vendor: int) -> dict:
        return await self._client.list_vendor_stock(vendor)

    async def buy_item(self, vendor: int, item: int, bundles: int = 1) -> dict:
        return await self._client.buy_item(vendor, item, bundles)

    async def sell_item(self, item: int, vendor: int, count: int | None = None) -> dict:
        return await self._client.sell_item(item, vendor, count)

    async def repair_items(self, vendor: int | None = None) -> dict:
        return await self._client.repair_items(vendor)

    async def repair_item(self, item: int, vendor: int | None = None) -> dict:
        return await self._client.repair_item(item, vendor)

    async def buyback_item(self, item: int, vendor: int) -> dict:
        return await self._client.buyback_item(item, vendor)

    async def open_auction(self, auctioneer: int) -> dict:
        return await self._client.open_auction(auctioneer)

    async def list_auctions(self, auctioneer: int, name: str = "", *, start: int = 0) -> dict:
        return await self._client.list_auctions(auctioneer, name, start=start)

    async def list_my_auctions(self, auctioneer: int, start: int = 0) -> dict:
        return await self._client.list_my_auctions(auctioneer, start)

    async def list_bid_auctions(
        self, auctioneer: int, start: int = 0, outbid_ids: list[int] | None = None
    ) -> dict:
        return await self._client.list_bid_auctions(auctioneer, start, outbid_ids)

    async def sell_auction_item(
        self,
        auctioneer: int,
        item: int,
        starting_bid: int,
        buyout: int = 0,
        duration_minutes: int = 480,
    ) -> dict:
        return await self._client.sell_auction_item(
            auctioneer, item, starting_bid, buyout, duration_minutes
        )

    async def bid_auction(self, auctioneer: int, auction_id: int, price: int) -> dict:
        return await self._client.bid_auction(auctioneer, auction_id, price)

    async def cancel_auction(self, auctioneer: int, auction_id: int) -> dict:
        return await self._client.cancel_auction(auctioneer, auction_id)

    async def flight_map(self, flightmaster: int) -> dict:
        return await self._client.flight_map(flightmaster)

    async def fly_to(self, flightmaster: int, destination_node: int) -> dict:
        return await self._client.fly_to(flightmaster, destination_node)

    async def equip_item(self, item: int, slot: int | None = None) -> dict:
        return await self._client.equip_item(item, slot)

    async def unequip_item(self, item: int) -> dict:
        return await self._client.unequip_item(item)

    async def destroy_item(self, item: int, count: int | None = None) -> dict:
        return await self._client.destroy_item(item, count)

    async def use_item(
        self,
        item: int,
        target: int | None = None,
        spell_index: int = 0,
        *,
        target_flags: int | None = None,
    ) -> dict:
        return await self._client.use_item(item, target, spell_index, target_flags=target_flags)

    def cooldown(self, spell: int) -> dict:
        return self._client.cooldown(spell)

    def item_cooldowns(self, item: int) -> dict:
        client = self._client
        obj = client.objects.get(item)
        if obj is None or client._item_position(item) is None:
            return {}
        return {
            spell: client.cooldown(spell, category=category)
            for spell, trigger, _, _, category, _ in client._item_info.get(obj.entry, {}).get(
                "item_spells", ()
            )
            if trigger == 0
        }

    def spellbook(self) -> list[dict]:
        client = self._client
        spells = describe_spells(client.spells, data_dir=client.settings.data_dir)
        me = client.me
        fields = me.fields if me else {}
        resources = {
            "mana": fields.get(F.UNIT_POWER1, 0),
            "rage": fields.get(F.UNIT_POWER2, 0) / 10,
            "energy": fields.get(F.UNIT_POWER4, 0),
            "health": fields.get(F.UNIT_HEALTH, 0),
        }
        for spell in spells:
            cooldown = self.cooldown(spell["id"])
            resource = resources.get(spell["power_type"])
            cost = spell["power_cost"]
            percent = spell["power_cost_percent"]
            if spell["power_type"] == "mana" and percent:
                cost += fields.get(F.UNIT_BASE_MANA, 0) * percent // 100
            elif spell["power_type"] == "rage":
                cost /= 10
            spell["cooldown"] = cooldown
            spell["ready"] = (
                me is not None
                and spell["passive"] is False
                and not client.dead
                and cooldown["remaining_ms"] == 0
                and (resource is None or resource >= cost)
            )
        return spells

    async def list_trainer(self, trainer: int) -> dict:
        return await self._client.list_trainer(trainer)

    async def train_spell(self, trainer: int, offer: int) -> dict:
        return await self._client.train_spell(trainer, offer)

    async def bind_home(self, innkeeper: int) -> dict:
        return await self._client.bind_home(innkeeper)

    def talents(self) -> dict:
        return self._client.talents()

    async def learn_talent(self, talent: int, rank: int | None = None) -> dict:
        return await self._client.learn_talent(talent, rank)

    async def confirm_talent_respec(self, trainer: int) -> dict:
        return await self._client.confirm_talent_respec(trainer)

    async def mailbox(self, guid: int) -> dict:
        return await self._client.mailbox(guid)

    async def send_mail(
        self,
        mailbox: int,
        recipient: str,
        subject: str,
        body: str,
        *,
        money: int = 0,
        item: int = 0,
        cod: int = 0,
    ) -> dict:
        return await self._client.send_mail(
            mailbox, recipient, subject, body, money=money, item=item, cod=cod
        )

    async def read_mail(self, mail: int) -> dict:
        return await self._client.read_mail(mail)

    async def take_mail_money(self, mail: int) -> dict:
        return await self._client.take_mail_money(mail)

    async def take_mail_item(self, mail: int) -> dict:
        return await self._client.take_mail_item(mail)

    async def delete_mail(self, mail: int) -> dict:
        return await self._client.delete_mail(mail)

    async def return_mail(self, mail: int) -> dict:
        return await self._client.return_mail(mail)

    async def inspect(self, guid: int) -> dict:
        return await self._client.inspect(guid)

    async def request_trade(self, guid: int) -> dict:
        return await self._client.request_trade(guid)

    async def open_trade(self) -> dict:
        return await self._client.open_trade()

    async def offer_trade_item(self, slot: int, item: int | None) -> dict:
        return await self._client.offer_trade_item(slot, item)

    async def offer_trade_money(self, copper: int) -> dict:
        return await self._client.offer_trade_money(copper)

    async def accept_trade(self) -> dict:
        return await self._client.accept_trade()

    async def withdraw_trade_acceptance(self) -> dict:
        return await self._client.withdraw_trade_acceptance()

    async def cancel_trade(self) -> dict:
        return await self._client.cancel_trade()

    async def say(self, message: str) -> None:
        await self._client.say(message)

    async def invite(self, guid: int) -> dict:
        return await self._client.invite(guid)

    async def decline_invite(self) -> dict:
        return await self._client.decline_invite()

    async def accept_invite(self) -> dict:
        return await self._client.accept_invite()

"""Player-facing observations and controls for a single logged-in character."""

import asyncio
import math
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from copy import deepcopy
from itertools import pairwise

from wowswarm.client.client import ClientError, HeadlessClient, _limit_polyline
from wowswarm.client.events import (
    Callback,
    CallbackSubscription,
    ConditionEvent,
    ObservationEvent,
    ObservationStream,
    invoke_callback,
    player_visible,
)
from wowswarm.client.item_context import (
    HEARTHSTONE_ITEM,
    HEARTHSTONE_SPELL,
    WEAPON_PROFICIENCIES,
    armor_class,
    consumable_options,
    equipment_options,
    home_travel_option,
    item_activations,
)
from wowswarm.client.items import EQUIPMENT_SLOT_NAMES
from wowswarm.client.objects import F
from wowswarm.client.spells import describe_spells, load_spell_catalog
from wowswarm.navigation import NavigationError
from wowswarm.reference.matching import numeric_reference, resolve_id
from wowswarm.roads import DEFAULT_ROAD_SNAP, DEFAULT_ROAD_VIEW_RADIUS

Reference = int | str


def _id(value: Reference, field: str) -> int:
    return resolve_id(value, field=field)


def _optional_id(value: Reference | None, field: str) -> int | None:
    return None if value is None else _id(value, field)


def _row_id(reference, field, rows, key, *, hexadecimal=False, names="name"):
    def choices():
        for row in rows():
            if row and row.get(key) is not None and row.get(names):
                ident = resolve_id(row[key], field=field, hexadecimal=hexadecimal)
                name = row[names]
                rank = row.get("rank")
                aliases = (name, f"{name} ({rank})") if isinstance(rank, str) and rank else (name,)
                yield ident, aliases

    return resolve_id(reference, field=field, choices=choices, hexadecimal=hexadecimal)


class PlayerAPI:
    """Expose controls for scripted play and the client's own observations."""

    def __init__(self, client: HeadlessClient) -> None:
        self._client = client

    def _unit_id(self, reference: Reference, field: str = "target") -> int:
        if isinstance(reference, str) and reference.strip().casefold() == "self":
            if self._client.guid is None:
                raise ValueError("self is unavailable before character login")
            return self._client.guid
        return _row_id(
            reference,
            field,
            lambda: self._client.nearby(130),
            "guid",
            hexadecimal=True,
        )

    def _item_id(self, reference: Reference, *, source: str = "carried_inventory") -> int:
        return _row_id(
            reference,
            "item",
            lambda: getattr(self._client, source),
            "guid",
            hexadecimal=True,
        )

    def _owned_item_id(self, reference: Reference) -> int:
        return _row_id(
            reference,
            "item",
            lambda: (*self._client.carried_inventory, *self._client.equipment),
            "guid",
            hexadecimal=True,
        )

    def _transport_id(self, reference: Reference) -> int:
        return _row_id(
            reference,
            "transport",
            self._client.cached_transports,
            "transport",
            hexadecimal=True,
        )

    def _loot_items(self):
        for row in (self._client.loot_window or {}).get("items", ()):
            yield {**row, "name": self._client._item_info.get(row["item"], {}).get("name")}

    def _vendor_items(self, vendor: int):
        stock = self._client._vendor_inventory
        if stock is not None and stock[0] == vendor:
            for entry in stock[1]:
                yield {"entry": entry, "name": self._client._item_info.get(entry, {}).get("name")}

    def _trainer_spell_id(self, reference: Reference, trainer: int) -> int:
        def offers():
            cached = self._client._trainer_offers
            if cached is not None and cached[0] == trainer:
                return describe_spells(cached[1], data_dir=self._client.settings.data_dir)
            return ()

        return _row_id(reference, "trainer offer", offers, "id")

    def _talent_id(self, reference: Reference) -> int:
        return _row_id(
            reference,
            "talent",
            lambda: (row for tab in self.talents()["tabs"] for row in tab["talents"]),
            "id",
        )

    def _flight_destination(self, reference: Reference, flightmaster: int) -> int:
        def destinations():
            flight = self._client.flight or {}
            return flight.get("destinations", ()) if flight.get("guid") == flightmaster else ()

        return _row_id(reference, "flight destination", destinations, "node")

    def _gossip_option(self, reference: Reference, guid: int) -> int:
        def options():
            dialog = self._client.dialog or {}
            return dialog.get("options", ()) if dialog.get("guid") == guid else ()

        return _row_id(reference, "gossip option", options, "id", names="message")

    @staticmethod
    def _equipment_slot(reference: Reference) -> int:
        return resolve_id(
            reference,
            field="equipment slot",
            choices=lambda: ((slot, (name,)) for slot, name in enumerate(EQUIPMENT_SLOT_NAMES)),
        )

    def _quest_id(self, reference: Reference) -> int:
        def choices():
            dialog = self._client.dialog or {}
            for row in [*(dialog.get("quests", dialog.get("quest_items")) or ()), dialog]:
                if type(row.get("quest_id")) is int and row.get("title"):
                    yield row["quest_id"], (row["title"],)
            for quest, row in self._client.quests.items():
                if row.get("title"):
                    yield quest, (row["title"],)

        return resolve_id(reference, field="quest", choices=choices)

    def _spell_id(self, reference: Reference) -> int:
        return _row_id(reference, "spell", self.spellbook, "id")

    def snapshot(self, *, radius: float | None = 50.0) -> dict:
        """Read observations and UI state. None includes all client-visible entities."""
        entity_radius = float("inf") if radius is None else radius
        client = self._client
        client._sync_transport_position()
        me = client.me
        character = client.perception.unit_fields(me, me.describe()) if me is not None else None
        location = client.current_location()
        if character is not None:
            character["alive"] = not client.dead
            character["ghost"] = client.ghost
            character["position"] = client.position.rounded() if client.position else None
            character["map_id"] = client.map_id
            character["location"] = location
            if surroundings := client.perception.surroundings():
                character["surroundings"] = surroundings
            character["money"] = client.money
            character["auras"] = client.auras()
            character["sheet"] = me.character_sheet()
        # Capture this immediately after the character state above. Building
        # the rest of the snapshot can take long enough for a moving transport
        # to advance, which would make the two positions describe different
        # instants.
        transport = client.transport_ride_summary()
        quest_log = client.quest_log
        inventory = client.carried_inventory
        equipment = client.equipment
        storage = client.storage_capacity(inventory)
        skills = {row["id"]: row["value"] for row in client.skills()}
        return {
            "character": character,
            "explored_area_flags": client.explored_area_flags,
            "spellbook": self.spellbook(),
            "active_cast": client.cast_state(),
            "channel": client.channel_state(),
            **client.environment_observations(),
            "nearby": client.nearby(entity_radius),
            "dialog": client.quest_dialog_snapshot(),
            "readable": deepcopy(client.readable),
            "page_texts": deepcopy(client.page_texts),
            "professions": client.professions(),
            "tracked_resources": client.tracked_resources(),
            "tracked_nodes": client.tracked_nodes(entity_radius),
            "minimap_turn_ins": client.perception.minimap_turn_ins(entity_radius),
            "recipes": client.recipes(),
            "last_area_trigger_message": deepcopy(client.last_area_trigger_message),
            "transports": client.cached_transports(),
            "transport": transport,
            "travel": client.travel_graph(),
            "quests": self._observed_quests(quest_log, inventory),
            "quest_log": quest_log,
            "party": client.party,
            "trade": client.trade,
            "inventory": inventory,
            "storage_capacity": storage,
            "equipment": equipment,
            "armor_class": armor_class(skills),
            "weapon_skills": {k: skills[k] for k in WEAPON_PROFICIENCIES.values() if k in skills},
            "equipment_options": equipment_options(
                inventory,
                equipment,
                storage,
                character or {},
                skills,
                client.spells,
            ),
            "consumables": consumable_options(
                inventory,
                character or {},
                skills,
                client.spells,
                load_spell_catalog(client.settings.data_dir),
                client.cooldown,
            ),
            "buyback": client.buyback,
            "reputations": client.reputation.visible(),
            "home_travel": self._home_travel(inventory, character),
            "home": deepcopy(client.home),
            "corpse": client.corpse_summary(),
            "talent_points": client.talent_points(),
            "auction": deepcopy(client.auction_house),
            "flight": deepcopy(client.flight),
            "roads": client.nearby_roads() if radius is None else client.nearby_roads(radius),
            "journal_id": client.journal.id,
            "state_version": client.journal.state_version,
            "event_sequence": client.journal.sequence,
        }

    def _home_travel(self, inventory, character):
        client = self._client
        stone = next((row for row in inventory if row.get("entry") == HEARTHSTONE_ITEM), None)
        if stone is None:
            return None
        home = client.home or {}
        position = home.get("position")
        lookup = client.area_lookup
        location = (
            lookup.locate(home["map_id"], position)
            if lookup is not None and position and home.get("map_id") is not None
            else None
        )
        effects = stone.get("item_spells") or ()
        category = next((effect[4] for effect in effects if effect[0] == HEARTHSTONE_SPELL), None)
        return home_travel_option(
            inventory,
            character,
            home,
            location,
            client.cooldown(HEARTHSTONE_SPELL, category=category),
        )

    async def wait_for_item_cast(self, spell: int, after: int) -> dict:
        """Observe the actual launch (including pushback) and any following channel."""
        client = self._client
        outcome = {}

        def settled():
            if client.dead:
                outcome.update(result="failed", reason="died during item use")
                return True
            for row in client.journal.query(("spell_launched", "action_failed"), after=after):
                if row.get("spell") != spell:
                    continue
                if row["kind"] == "action_failed":
                    outcome.update(result="failed", reason=row.get("reason") or "cast failed")
                    return True
                if int(row["caster"], 16) == client.guid:
                    outcome.update(result="launched")
            return bool(outcome) and (client.channel_state() or {}).get("spell") != spell

        if await client.wait_until(settled, timeout=60):
            return outcome
        return {"result": "failed", "reason": "item cast outcome unknown"}

    async def wait_for_hearthstone(self, after: int) -> dict:
        """Wait for the observed home teleport or an interrupted cast."""
        client = self._client
        home = deepcopy(client.home) or {}
        position = home.get("position")
        if not position or home.get("map_id") is None:
            return {"result": "failed", "reason": "No confirmed bind point to verify."}
        destination = tuple(position[axis] for axis in ("x", "y", "z"))
        result = {}

        def finished():
            for row in client.journal.query(("teleported", "action_failed"), after=after):
                if row["kind"] == "teleported" and row.get("map") == home["map_id"]:
                    end = tuple(row["position"][axis] for axis in ("x", "y", "z"))
                    if math.dist(destination, end) <= 5:
                        result.update(result="arrived", reason="Hearthstone teleport confirmed")
                        return True
                if row["kind"] == "action_failed" and row.get("spell") == HEARTHSTONE_SPELL:
                    result.update(
                        result="failed", reason=row.get("reason") or "Hearthstone interrupted"
                    )
                    return True
            if client.dead:
                result.update(result="failed", reason="Died before the Hearthstone teleport.")
                return True
            return False

        if await client.wait_until(finished, timeout=16):
            return result
        return {"result": "failed", "reason": "Server did not confirm the Hearthstone teleport."}

    def _observed_quests(self, quest_log: dict, inventory: list[dict]) -> dict:
        """Attach observed names and progress to the server's objective records."""
        client = self._client
        quests = deepcopy(client.quests)
        carried: Counter[int] = Counter()
        for item in inventory:
            carried[item["entry"]] += item["count"]
        for quest_id, quest in quests.items():
            counters = quest_log.get(quest_id, {}).get("counts", ())
            for index, objective in enumerate(quest.get("objectives") or ()):
                if not isinstance(objective, dict):
                    continue
                creature = int(objective.get("creature_id") or 0)
                if creature & 0x80000000:
                    gameobject = creature & 0x7FFFFFFF
                    objective["gameobject_id"] = gameobject
                    objective["gameobject_count"] = objective.pop("kill_count", 0)
                    objective.pop("creature_id")
                    name = client._gameobject_names.get(gameobject)
                else:
                    name = client._creature_names.get(creature)
                if name:
                    objective.setdefault("target_name", name)
                if index < len(counters):
                    objective["server_count"] = counters[index]
                if item_id := objective.get("required_item_id"):
                    objective["inventory_count"] = carried[item_id]
                    item_name = client._item_info.get(item_id, {}).get("name")
                    if item_name:
                        objective.setdefault("item_name", item_name)
        return quests

    async def ensure_current_sight(self) -> bool:
        """Wait for sight from the current position before planning after movement."""
        perception = getattr(self._client, "perception", None)
        if not perception or not perception.online:
            return True
        await perception.refresh(if_needed=True)
        return perception.current()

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
        after: Reference | None = None,
    ) -> list[dict]:
        """Read detached journal entries, with player chat limited to /say and direct whispers."""
        after = _optional_id(after, "event cursor")
        entries = self._client.journal.query(kinds, since=since, until=until, after=after)
        return deepcopy([entry for entry in entries if player_visible(entry)])

    def observe_events(
        self,
        kinds: Iterable[str] | None = None,
        *,
        after: Reference | None = None,
        max_pending: int = 256,
    ) -> ObservationStream:
        """Subscribe now, optionally replaying retained observations after a cursor."""
        after = _optional_id(after, "event cursor")
        return ObservationStream(self._client.journal, kinds, after, max_pending)

    def event_at(self, journal_id: str, sequence: Reference) -> dict | None:
        """Read one player-visible event from this client's retained journal."""
        sequence = _id(sequence, "event sequence")
        journal = self._client.journal
        entry = journal.get(sequence) if journal.id == journal_id else None
        return deepcopy(entry) if entry is not None and player_visible(entry) else None

    def on_event(
        self,
        callback: Callback[ObservationEvent],
        kinds: Iterable[str] | None = None,
        *,
        after: Reference | None = None,
        max_pending: int = 256,
    ) -> CallbackSubscription:
        """Deliver each matching observation to a synchronous or async callback."""
        after = _optional_id(after, "event cursor")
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

    async def project_walkable(
        self,
        x: float,
        y: float,
        z: float,
        *,
        search: tuple[float, float, float] = (4.0, 4.0, 30.0),
    ) -> tuple[float, float, float] | None:
        """Resolve a nearby ground point on the current map's navigation mesh."""
        navigator = self._client.navigator
        map_id = self._client.map_id
        if navigator is None or map_id is None:
            return None
        point = await navigator.anearest(map_id, (x, y, z), search=search)
        return point if self._client.map_id == map_id else None

    async def unstuck(self) -> dict:
        """Request VMaNGOS player Unstuck and wait for the server's relocation."""
        client = self._client
        character = self.snapshot()["character"]
        if character is None or not character["alive"] or character.get("in_combat"):
            return {"result": "failed", "reason": "Unstuck requires a living, out-of-combat player"}
        if client._transport is not None:
            return {"result": "failed", "reason": "Unstuck is unavailable on transport"}
        stuck_spell = 7355
        if client.cooldown(stuck_spell).get("remaining_ms", 0) > 0:
            return {"result": "failed", "reason": "Unstuck is on cooldown."}
        after = client.journal.sequence

        # .start casts the player Stuck spell. A server rejection can arrive
        # before a cooldown is available locally.
        def result():
            for e in client.journal.query(("teleported", "action_failed"), after=after):
                if e["kind"] == "teleported":
                    return {"result": "teleported", "position": e["position"]}
                if e.get("spell") == stuck_spell:
                    return {"result": "failed", "reason": e.get("reason") or "Unstuck failed."}
            return None

        await client.say(".start")
        if await client.wait_until(lambda: result() is not None, timeout=15):
            return result()
        return {"result": "failed", "reason": "Server did not confirm an Unstuck relocation"}

    async def can_route_to(
        self, destination: tuple[float, float, float], *, max_yards: float | None = None
    ) -> bool:
        return await self.walkable_route(destination, max_yards=max_yards) is not None

    async def walkable_route(
        self, destination: tuple[float, float, float], *, max_yards: float | None = None
    ) -> list[tuple[float, float, float]] | None:
        """Preview a complete route with the same water and distance checks as can_route_to."""
        client = self._client
        navigator, map_id, position = client.navigator, client.map_id, client.position
        if navigator is None or map_id is None or position is None:
            return None
        start = (position.x, position.y, position.z)
        path = await navigator.apath(map_id, start, destination)
        if path.status != "complete" or (
            max_yards is not None
            and sum(math.dist(a, b) for a, b in pairwise(path.points)) > max_yards
        ):
            return None
        water = client.terrain_water
        points = [start, *path.points[1:]]
        if (
            water
            and not client.ghost
            and await asyncio.to_thread(water.blocks_route, map_id, points)
        ):
            return None
        return points if client.map_id == map_id else None

    async def terrain_visibility(self, viewpoint, points) -> list[bool]:
        """Static sight lines to ground samples, independent of any object or spawn data."""
        client = self._client
        nav, map_id = client.navigator, client.map_id
        if not nav or map_id is None:
            raise NavigationError("No map geometry available")
        eye = (*viewpoint[:2], viewpoint[2] + 1.7)
        targets = [(*p[:2], p[2] + 1.4) for p in points]
        return await asyncio.to_thread(nav.sight, map_id, eye, targets)

    def unsafe_water_position(self, map_id: int, point: tuple[float, float, float]) -> bool:
        """True when the next living position would be submerged in known terrain water."""
        water = self._client.terrain_water
        return water is not None and water.submerged(map_id, point)

    def dry_shore_points(
        self, map_id: int, center: tuple[float, float, float], radius: float
    ) -> list[tuple[float, float, float]]:
        """Sample local dry terrain. The caller still checks the navigation mesh."""
        water = self._client.terrain_water
        return water.shore_points(map_id, center, radius) if water else []

    async def find_dry_escape(self) -> tuple[float, float, float] | None:
        """Find a short mesh route to dry ground from a known underwater position."""
        client = self._client
        navigator, map_id, position = client.navigator, client.map_id, client.position
        water = client.terrain_water
        if water is None or navigator is None or map_id is None or position is None:
            return None
        start = (position.x, position.y, position.z)
        if not water.submerged(map_id, start):
            return None
        candidates = await asyncio.to_thread(water.shore_points, map_id, start, 45)
        routes = []

        async def check(candidate):
            try:
                path = await navigator.apath(map_id, start, candidate, timeout=0.35)
            except NavigationError:
                return
            if path.status != "complete" or not path.found:
                return
            route = [start, *path.points[1:]]
            distance = sum(math.dist(a[:2], b[:2]) for a, b in pairwise(route))
            depth = water.depth(map_id, route[-1])
            if (
                1 <= distance <= 45
                and (depth is None or depth <= 0)
                and not water.blocks_route(map_id, route)
            ):
                routes.append((distance, route[-1]))

        try:
            async with asyncio.timeout(0.5):
                await asyncio.gather(*(check(candidate) for candidate in candidates[:8]))
        except TimeoutError:
            pass
        if (
            not routes
            or client.map_id != map_id
            or client.position is None
            or client.position.distance_to(position) > 1
        ):
            return None
        return min(routes)[1]

    async def preview_retreat_routes(
        self, destinations: Sequence[tuple[float, float, float]], *, max_yards: float
    ) -> dict[tuple[float, float, float], list[tuple[float, float, float]] | None]:
        """Preview a bounded batch without moving. Missing results can be retried."""
        client = self._client
        navigator, map_id, position = client.navigator, client.map_id, client.position
        if navigator is None or map_id is None or position is None:
            return {}
        start = (position.x, position.y, position.z)
        previews = {}
        water = getattr(client, "terrain_water", None)

        async def preview(destination):
            try:
                path = await navigator.apath(map_id, start, destination, timeout=0.25)
            except NavigationError:
                return
            if not path.found:
                previews[destination] = None
                return
            points, _ = _limit_polyline([start, *path.points[1:]], max_yards)
            blocked = water and not client.ghost and water.blocks_route(map_id, points)
            previews[destination] = (
                points if not blocked and math.dist(start[:2], points[-1][:2]) >= 1 else None
            )

        try:
            async with asyncio.timeout(0.3):
                await asyncio.gather(*(preview(destination) for destination in destinations[:8]))
        except TimeoutError:
            pass
        current = client.position
        if (
            client.map_id != map_id
            or current is None
            or math.dist((current.x, current.y, current.z), start) >= 1
        ):
            return {}
        return previews

    async def _confined(self, navigator, map_id, start):
        """Can any route leave the local pocket? Only classify with positive mesh evidence."""

        async def probe(turn):
            angle = turn * math.pi / 4
            goal = (start[0] + 110 * math.cos(angle), start[1] + 110 * math.sin(angle), start[2])
            end = await navigator.anearest(map_id, goal, search=(18, 18, 100))
            if end is None or math.dist(start[:2], end[:2]) < 85:
                return None
            route = await navigator.apath(map_id, start, end)
            if route.status == "complete" or any(
                math.dist(p[:2], start[:2]) >= 85 for p in route.points
            ):
                return False
            return True if route.status == "partial" and route.points else None

        results = await asyncio.gather(*(probe(turn) for turn in range(8)))
        return False not in results and results.count(True) >= 6

    async def find_walkable_escape(
        self,
        destination: tuple[float, float, float] | None = None,
    ) -> tuple[float, float, float] | None:
        """Find a bounded, complete mesh route out of the current local area."""
        client = self._client
        navigator, map_id, position = client.navigator, client.map_id, client.position
        if navigator is None or map_id is None or position is None:
            return None
        start = (position.x, position.y, position.z)
        failures = self.events(("move_failed",))
        if await self._confined(navigator, map_id, start):
            # Short moves on an isolated mesh island cannot be an escape.
            return None
        failed_target = failures[-1].get("to") if failures else None
        if failed_target:
            bearing = math.atan2(start[1] - failed_target["y"], start[0] - failed_target["x"])
        else:
            bearing = position.orientation + math.pi

        async def candidate(angle, radius):
            wanted = (
                start[0] + radius * math.cos(angle),
                start[1] + radius * math.sin(angle),
                start[2],
            )
            ground = await navigator.anearest(map_id, wanted, search=(3, 3, 7))
            if ground is None or math.dist(start[:2], ground[:2]) < 12:
                return None
            route = await self.walkable_route(ground, max_yards=45)
            if not route or len(route) < 2:
                return None
            if destination is not None:
                onward = await navigator.apath(map_id, ground, destination)
                return ground, onward.status == "complete"
            return ground, True

        # A bad destination can be unreachable from every local exit. Do not
        # burn a Hearthstone just because the onward route is disconnected.
        fallback = None
        for radius in (18, 30):
            for offset in (0, 4):
                points = await asyncio.gather(
                    *(
                        candidate(bearing + turn * math.pi / 4, radius)
                        for turn in range(offset, offset + 4)
                    )
                )
                if client.map_id != map_id or client.position is None:
                    return None
                current = (client.position.x, client.position.y, client.position.z)
                if math.dist(start, current) > 1:
                    return None
                for result in points:
                    if result is None:
                        continue
                    point, connected = result
                    if connected:
                        return point
                    if fallback is None:
                        fallback = point
        return fallback

    def nearby_roads(self, radius: float = DEFAULT_ROAD_VIEW_RADIUS) -> dict:
        return self._client.nearby_roads(radius)

    def observed_road_polylines(self, map_id: int, travel: dict) -> list[tuple]:
        """Read current geometry only for road segments in this character's memory."""
        road_map = self._client.road_book.map(map_id)
        if road_map is None:
            return []
        polylines = []
        for row in travel.get("connections", ()):
            if row.get("mode") != "road" or "road_visibility" not in row.get("sources", ()):
                continue
            start, end = row.get("source") or {}, row.get("destination") or {}
            if start.get("map_id") != map_id or end.get("map_id") != map_id:
                continue
            segment = road_map.segments_by_id.get(start.get("segment"))
            if segment is None:
                continue
            # Ignore stale observations if this ID now belongs to a different road.
            endpoints = (start.get("position") or {}, end.get("position") or {})
            if all(
                saved.get("x") == round(point[0], 2) and saved.get("y") == round(point[1], 2)
                for saved, point in zip(
                    endpoints, (segment.points[0], segment.points[-1]), strict=True
                )
            ):
                polylines.append(segment.points)
        return polylines

    async def preview_search_road(
        self, heading: float, yards: int, destination: tuple[float, float, float], tolerance: float
    ) -> bool:
        """Check that a local road leg starts here and ends near the search waypoint."""
        client = self._client
        position, map_id = client.position, client.map_id
        if client.navigator is None or position is None or map_id is None:
            return False
        nearby = self.nearby_roads(125)
        distance = nearby.get("distance")
        if distance is None or distance > DEFAULT_ROAD_SNAP:
            return False
        trace = client.road_book.trace(
            map_id,
            position.x,
            position.y,
            heading,
            max_yards=yards,
            continuation=client._road_continuation,
        )
        segments = {segment["id"] for segment in nearby.get("segments", ())}
        if (
            not trace.get("found")
            or not trace["points"]
            or trace["distance"] < 10
            or not set(trace["segments"]).issubset(segments)
            or math.dist(trace["points"][-1], destination[:2]) > tolerance
        ):
            return False
        planned, info = await client._plan_road_movement(trace["points"], strict_road=True)
        return bool(
            planned
            and not info.get("partial")
            and client.map_id == map_id
            and client.position is not None
            and client.position.distance_to(position) <= 1
            and math.dist(planned[-1], destination) <= tolerance
        )

    async def follow_road(
        self,
        heading: float | None = None,
        *,
        max_yards: float = 50.0,
        stop_at_junction: bool = True,
        segment: Reference | None = None,
    ) -> dict:
        segment = _optional_id(segment, "road segment")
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

    async def stand(self) -> dict:
        """Stand in place, ending food and drink recovery."""
        return await self._client.stand()

    async def face(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.face(guid)

    async def turn(self, heading: float) -> dict:
        return await self._client.turn(heading)

    async def target(self, guid: Reference | None) -> dict:
        guid = None if guid is None else self._unit_id(guid)
        return await self._client.target(guid)

    async def attack(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.attack(guid)

    async def stop_attack(self) -> dict:
        return await self._client.stop_attack()

    def auras(self, guid: Reference | None = None) -> list[dict]:
        guid = None if guid is None else self._unit_id(guid)
        return self._client.auras(guid)

    async def cancel_aura(self, spell: Reference) -> dict:
        spell = _row_id(
            spell,
            "cancelable aura",
            lambda: (row for row in self.auras() if row["cancelable"]),
            "spell",
        )
        return await self._client.cancel_aura(spell)

    async def cast(self, spell: Reference, guid: Reference | None = None) -> dict:
        guid = None if guid is None else self._unit_id(guid)
        spell = self._spell_id(spell)
        return await self._client.cast(spell, guid)

    async def loot(self, guid: Reference, *, timeout: float = 10.0) -> dict:
        guid = self._unit_id(guid)
        return await self._client.loot(guid, timeout=timeout)

    async def loot_item(self, slot: Reference) -> dict:
        if (number := numeric_reference(slot)) is not None:
            return await self._client.loot_item(number)
        window = self._client.loot_window
        if window and any(not row.get("name") for row in self._loot_items()):
            await self._client.wait_until(
                lambda: (
                    self._client.loot_window is not window
                    or all(row.get("name") for row in self._loot_items())
                ),
                timeout=2,
            )
            if self._client.loot_window is not window:
                raise ValueError("loot window changed while resolving the name")
            if any(not row.get("name") for row in self._loot_items()):
                raise ValueError("loot names are unavailable; use the observed slot")
        slot = _row_id(slot, "loot slot", self._loot_items, "slot")
        return await self._client.loot_item(slot, expected_window=window)

    async def loot_money(self) -> dict:
        return await self._client.loot_money()

    async def release_spirit(self) -> dict:
        return await self._client.release_spirit()

    async def reclaim_corpse(self) -> dict:
        return await self._client.reclaim_corpse()

    async def spirit_heal(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.spirit_heal(guid)

    async def release_loot(self) -> dict:
        return await self._client.release_loot()

    async def talk_to(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.talk_to(guid)

    async def read_object(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.read_object(guid)

    async def read_page(self, page_id: Reference) -> dict:
        page_id = _id(page_id, "page")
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

    async def observe_recipes(self) -> list[dict]:
        return await self._client.observe_recipes()

    def recipe(self, recipe_id: Reference) -> dict | None:
        recipe_id = _row_id(recipe_id, "recipe", self.recipes, "recipe")
        return self._client.recipe(recipe_id)

    async def track(self, skill_id: Reference) -> dict:
        skill_id = _row_id(skill_id, "profession", self.professions, "id")
        return await self._client.track(skill_id)

    async def craft(self, recipe_id: Reference) -> dict:
        recipe_id = _row_id(recipe_id, "recipe", self.recipes, "recipe")
        return await self._client.craft(recipe_id)

    async def gather(self, node: Reference) -> dict:
        node = self._unit_id(node, "resource node")
        return await self._client.gather(node)

    async def skin(self, corpse: Reference) -> dict:
        corpse = self._unit_id(corpse, "corpse")
        return await self._client.skin(corpse)

    async def disenchant(self, item: Reference) -> dict:
        item = self._item_id(item)
        return await self._client.disenchant(item)

    async def fish(self, *, timeout: float = 60.0) -> dict:
        return await self._client.fish(timeout=timeout)

    async def transports(self) -> list[dict]:
        return await self._client.observe_transports()

    async def transport_status(self, guid: Reference) -> dict | None:
        guid = self._transport_id(guid)
        return await self._client.transport_status(guid)

    async def transport_point(
        self,
        guid: Reference,
        local_x: float = 0.0,
        local_y: float = 0.0,
        local_z: float = 0.0,
        local_orientation: float = 0.0,
    ) -> dict | None:
        guid = self._transport_id(guid)
        return await self._client.transport_point(
            guid, local_x, local_y, local_z, local_orientation
        )

    async def wait_for_transport_stop(
        self,
        entry: int | str,
        *,
        map_id: Reference | None = None,
        after_node: Reference | None = None,
        max_distance: float | None = None,
        timeout: float = 600.0,
    ) -> dict:
        map_id = _optional_id(map_id, "map")
        after_node = _optional_id(after_node, "transport node")
        if (number := numeric_reference(entry)) is not None:
            entry = number
        return await self._client.wait_for_transport_stop(
            entry, map_id=map_id, after_node=after_node, max_distance=max_distance, timeout=timeout
        )

    async def board_transport(self, guid: Reference) -> dict:
        guid = self._transport_id(guid)
        return await self._client.board_transport(guid)

    async def leave_transport(self) -> dict:
        return await self._client.leave_transport()

    def nearby_portals(self, radius: float = 20.0) -> list[dict]:
        """Return nearby portal triggers the client can observe."""
        return [
            {k: v for k, v in portal.items() if k not in {"shape", "radius", "box"}}
            for portal in self._client.nearby_area_triggers(radius)
        ]

    async def enter_portal(self, trigger: Reference) -> dict:
        trigger = _id(trigger, "portal trigger")
        return await self._client.enter_area_trigger(trigger)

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

    def travel_places(
        self,
        *,
        map_id: Reference | None = None,
        name: str | None = None,
    ) -> list[dict]:
        map_id = _optional_id(map_id, "map")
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

    async def choose_dialog_option(
        self,
        guid: Reference,
        option: Reference,
        code: str | None = None,
    ) -> dict:
        """Choose a visible NPC conversation option by its label or ID."""
        guid = self._unit_id(guid)
        option = self._gossip_option(option, guid)
        return await self._client.select_gossip(guid, option, code)

    async def quest_details(self, guid: Reference, quest: Reference) -> dict:
        guid = self._unit_id(guid)
        quest = self._quest_id(quest)
        return await self._client.quest_details(guid, quest)

    async def quest_info(self, quest: Reference) -> dict:
        quest = self._quest_id(quest)
        return await self._client.quest_info(quest)

    async def quest_status(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.quest_status(guid)

    async def accept_quest(self, guid: Reference, quest: Reference) -> dict:
        guid = self._unit_id(guid)
        quest = self._quest_id(quest)
        return await self._client.accept_quest(guid, quest)

    async def complete_quest(self, guid: Reference, quest: Reference) -> dict:
        guid = self._unit_id(guid)
        quest = self._quest_id(quest)
        return await self._client.complete_quest(guid, quest)

    async def abandon_quest(self, quest: Reference) -> dict:
        quest = self._quest_id(quest)
        return await self._client.abandon_quest(quest)

    async def choose_reward(self, guid: Reference, quest: Reference, choice: int | str = 0) -> dict:
        guid = self._unit_id(guid)
        quest = self._quest_id(quest)
        return await self._client.choose_reward(guid, quest, choice)

    async def list_vendor_stock(self, vendor: Reference) -> dict:
        vendor = self._unit_id(vendor, "vendor")
        return await self._client.list_vendor_stock(vendor)

    async def buy_item(self, vendor: Reference, item: Reference, bundles: int = 1) -> dict:
        vendor = self._unit_id(vendor, "vendor")
        item = _row_id(item, "vendor item", lambda: self._vendor_items(vendor), "entry")
        return await self._client.buy_item(vendor, item, bundles)

    async def sell_item(self, item: Reference, vendor: Reference, count: int | None = None) -> dict:
        item = self._item_id(item)
        vendor = self._unit_id(vendor, "vendor")
        return await self._client.sell_item(item, vendor, count)

    async def repair_items(self, vendor: Reference | None = None) -> dict:
        vendor = None if vendor is None else self._unit_id(vendor, "vendor")
        return await self._client.repair_items(vendor)

    async def repair_item(self, item: Reference, vendor: Reference | None = None) -> dict:
        item = self._owned_item_id(item)
        vendor = None if vendor is None else self._unit_id(vendor, "vendor")
        return await self._client.repair_item(item, vendor)

    async def buyback_item(self, item: Reference, vendor: Reference) -> dict:
        item = self._item_id(item, source="buyback")
        vendor = self._unit_id(vendor, "vendor")
        return await self._client.buyback_item(item, vendor)

    async def open_auction(self, auctioneer: Reference) -> dict:
        auctioneer = self._unit_id(auctioneer, "auctioneer")
        return await self._client.open_auction(auctioneer)

    async def list_auctions(self, auctioneer: Reference, name: str = "", *, start: int = 0) -> dict:
        auctioneer = self._unit_id(auctioneer, "auctioneer")
        return await self._client.list_auctions(auctioneer, name, start=start)

    async def list_my_auctions(self, auctioneer: Reference, start: int = 0) -> dict:
        auctioneer = self._unit_id(auctioneer, "auctioneer")
        return await self._client.list_my_auctions(auctioneer, start)

    async def list_bid_auctions(
        self, auctioneer: Reference, start: int = 0, outbid_ids: list[Reference] | None = None
    ) -> dict:
        auctioneer = self._unit_id(auctioneer, "auctioneer")
        if outbid_ids is not None:
            outbid_ids = [_id(value, "auction listing") for value in outbid_ids]
        return await self._client.list_bid_auctions(auctioneer, start, outbid_ids)

    async def sell_auction_item(
        self,
        auctioneer: Reference,
        item: Reference,
        starting_bid: int,
        buyout: int = 0,
        duration_minutes: int = 480,
    ) -> dict:
        item = self._item_id(item)
        auctioneer = self._unit_id(auctioneer, "auctioneer")
        return await self._client.sell_auction_item(
            auctioneer, item, starting_bid, buyout, duration_minutes
        )

    async def bid_auction(self, auctioneer: Reference, auction_id: Reference, price: int) -> dict:
        auctioneer = self._unit_id(auctioneer, "auctioneer")
        auction_id = _id(auction_id, "auction listing")
        return await self._client.bid_auction(auctioneer, auction_id, price)

    async def cancel_auction(self, auctioneer: Reference, auction_id: Reference) -> dict:
        auctioneer = self._unit_id(auctioneer, "auctioneer")
        auction_id = _id(auction_id, "auction listing")
        return await self._client.cancel_auction(auctioneer, auction_id)

    async def flight_map(self, flightmaster: Reference) -> dict:
        flightmaster = self._unit_id(flightmaster, "flight master")
        return await self._client.flight_map(flightmaster)

    async def fly_to(self, flightmaster: Reference, destination_node: Reference) -> dict:
        flightmaster = self._unit_id(flightmaster, "flight master")
        destination_node = self._flight_destination(destination_node, flightmaster)
        return await self._client.fly_to(flightmaster, destination_node)

    async def equip_item(self, item: Reference, slot: Reference | None = None) -> dict:
        item = self._item_id(item)
        slot = None if slot is None else self._equipment_slot(slot)
        return await self._client.equip_item(item, slot)

    async def unequip_item(self, item: Reference) -> dict:
        item = self._item_id(item, source="equipment")
        return await self._client.unequip_item(item)

    async def destroy_item(self, item: Reference, count: int | None = None) -> dict:
        item = self._item_id(item)
        return await self._client.destroy_item(item, count)

    async def use_item(
        self,
        item: Reference,
        target: Reference | None = None,
        spell_index: Reference = 0,
    ) -> dict:
        item = self._owned_item_id(item)
        spell_index = _id(spell_index, "item spell slot")
        target = None if target is None else self._unit_id(target)
        return await self._client.use_item(item, target, spell_index)

    def cooldown(self, spell: Reference) -> dict:
        spell = self._spell_id(spell)
        return self._client.cooldown(spell)

    def item_cooldowns(self, item: Reference) -> dict:
        item = self._owned_item_id(item)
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

    def combat_items(self, snapshot):
        """Resolve on-use spells from carried instances, including equipped items."""
        client = self._client
        equipped = {i["guid"] for i in snapshot["equipment"] if i}
        seen = set()
        for item, info, blockers, _, remaining in item_activations(
            snapshot["inventory"],
            snapshot["character"],
            {row["id"]: row["value"] for row in client.skills()},
            client.spells,
            load_spell_catalog(client.settings.data_dir),
            client.cooldown,
        ):
            if blockers or remaining or item["entry"] in seen:
                continue
            if item.get("inventory_type") and item["guid"] not in equipped:
                continue
            seen.add(item["entry"])
            yield item, info

    def combat_metadata(self):
        """Static ability properties only for spells this character knows."""
        catalog = load_spell_catalog(self._client.settings.data_dir)
        equipped = [
            self._client._item_info.get(item["entry"], {}).get("class_and_subclass")
            for item in self._client.equipment
            if item and not (item.get("max_durability") and not item.get("durability"))
        ]
        return {
            sid: info
            for sid in self._client.spells
            if (info := catalog.get(sid))
            and info.combat_target
            and not info.passive
            and info.accepts_equipment(equipped)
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

    async def list_trainer(self, trainer: Reference) -> dict:
        trainer = self._unit_id(trainer, "trainer")
        return await self._client.list_trainer(trainer)

    async def train_spell(self, trainer: Reference, offer: Reference) -> dict:
        trainer = self._unit_id(trainer, "trainer")
        offer = self._trainer_spell_id(offer, trainer)
        return await self._client.train_spell(trainer, offer)

    async def bind_home(self, innkeeper: Reference) -> dict:
        innkeeper = self._unit_id(innkeeper, "innkeeper")
        return await self._client.bind_home(innkeeper)

    def talents(self) -> dict:
        return self._client.talents()

    async def learn_talent(self, talent: Reference, rank: Reference | None = None) -> dict:
        talent = self._talent_id(talent)
        rank = _optional_id(rank, "talent rank")
        return await self._client.learn_talent(talent, rank)

    async def confirm_talent_respec(self, trainer: Reference) -> dict:
        trainer = self._unit_id(trainer, "trainer")
        return await self._client.confirm_talent_respec(trainer)

    async def mailbox(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.mailbox(guid)

    async def send_mail(
        self,
        mailbox: Reference,
        recipient: str,
        subject: str,
        body: str,
        *,
        money: int = 0,
        item: Reference = 0,
        cod: int = 0,
    ) -> dict:
        mailbox = self._unit_id(mailbox, "mailbox")
        item = 0 if numeric_reference(item) == 0 else self._item_id(item)
        return await self._client.send_mail(
            mailbox, recipient, subject, body, money=money, item=item, cod=cod
        )

    async def read_mail(self, mail: Reference) -> dict:
        mail = _id(mail, "mail letter")
        return await self._client.read_mail(mail)

    async def take_mail_money(self, mail: Reference) -> dict:
        mail = _id(mail, "mail letter")
        return await self._client.take_mail_money(mail)

    async def take_mail_item(self, mail: Reference) -> dict:
        mail = _id(mail, "mail letter")
        return await self._client.take_mail_item(mail)

    async def delete_mail(self, mail: Reference) -> dict:
        mail = _id(mail, "mail letter")
        return await self._client.delete_mail(mail)

    async def return_mail(self, mail: Reference) -> dict:
        mail = _id(mail, "mail letter")
        return await self._client.return_mail(mail)

    async def inspect(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.inspect(guid)

    async def request_trade(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.request_trade(guid)

    async def open_trade(self) -> dict:
        return await self._client.open_trade()

    async def offer_trade_item(self, slot: Reference, item: Reference | None) -> dict:
        slot = _id(slot, "trade slot")
        item = None if item is None else self._item_id(item)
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

    async def whisper(self, recipient: str, message: str) -> None:
        """Send a private in-game message. A send is not a delivery receipt."""
        await self._client.whisper(recipient, message)

    async def invite(self, guid: Reference) -> dict:
        guid = self._unit_id(guid)
        return await self._client.invite(guid)

    async def decline_invite(self) -> dict:
        return await self._client.decline_invite()

    async def accept_invite(self) -> dict:
        return await self._client.accept_invite()

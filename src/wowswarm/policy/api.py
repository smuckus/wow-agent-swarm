"""Explicit policy controls and detached observations from one headless client.

This facade is not a Python sandbox. The policy runtime must expose only the
allowlisted interface over its process boundary, never the underlying client.
"""

import asyncio
import copy
import inspect
import math
import re
import time
from functools import wraps

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import UNIT_NPC_FLAG_REPAIR, UNIT_NPC_FLAG_VENDOR, F
from wowswarm.client.quests import (
    observed_quest_counts,
    quest_objectives_satisfied,
    quest_target_summary,
)
from wowswarm.client.spells import describe_spells
from wowswarm.navigation import NavigationError
from wowswarm.policy.spatial import COMPASS, SpatialMemory

ACTIONS = frozenset(
    [
        "face",
        "target",
        "attack",
        "stop_attack",
        "loot",
        "loot_item",
        "loot_money",
        "release_loot",
        "talk_to",
        "select_gossip",
        "quest_details",
        "quest_info",
        "quest_status",
        "accept_quest",
        "complete_quest",
        "request_reward",
        "choose_reward",
        "abandon_quest",
        "mailbox",
        "send_mail",
        "read_mail",
        "take_mail_money",
        "take_mail_item",
        "delete_mail",
        "return_mail",
        "use_item",
        "destroy_item",
        "sell_item",
        "repair_item",
        "repair_items",
        "accept_invite",
        "decline_invite",
        "release_spirit",
        "corpse_query",
        "reclaim_corpse",
        "spirit_heal",
    ]
)

GUID_ARGUMENT_NAMES = frozenset(["guid", "target", "item", "mailbox", "vendor"])
_QUEST_DIRECTION_PATTERN = re.compile(
    r"\b(northwest|northeast|southwest|southeast|north|south|east|west|"
    r"northern|southern|eastern|western)\b",
    re.IGNORECASE,
)
_QUEST_DIRECTION_ALIASES = {
    "northern": "north",
    "southern": "south",
    "eastern": "east",
    "western": "west",
}


def _observed_guid(value):
    """Accept a raw int or the detached observation shape policies already have."""
    if isinstance(value, dict) and "guid" in value:
        value = value["guid"]
    if isinstance(value, str) and value.lower().startswith("0x"):
        try:
            return int(value, 16)
        except ValueError:
            return value
    return value


def _observed_position(value):
    """Accept x/y/z numbers or a detached observation carrying a position."""
    candidate = value
    if isinstance(value, dict):
        nested = value.get("position")
        candidate = nested if isinstance(nested, dict) else value
    if isinstance(candidate, dict):
        coordinates = tuple(candidate.get(axis) for axis in ("x", "y", "z"))
    elif isinstance(candidate, (list, tuple)) and len(candidate) >= 3:
        coordinates = tuple(candidate[:3])
    else:
        return None
    if not all(
        isinstance(item, (int, float))
        and not isinstance(item, bool)
        and math.isfinite(item)
        for item in coordinates
    ):
        return None
    return tuple(float(item) for item in coordinates)


def _coerce_guid_arguments(function, args, kwargs):
    """Normalize GUID-like values without broadening any method's signature."""
    signature = inspect.signature(function)
    signature = signature.replace(parameters=list(signature.parameters.values())[1:])
    try:
        bound = signature.bind_partial(*args, **kwargs)
    except TypeError:
        return args, kwargs
    for name in GUID_ARGUMENT_NAMES & bound.arguments.keys():
        bound.arguments[name] = _observed_guid(bound.arguments[name])
    return bound.args, bound.kwargs


def _normalize_dialog_observation(value):
    """Expose quest-list offers under the stable policy-facing ``quests`` key."""
    if isinstance(value, dict):
        offers = value.get("quest_items")
        if isinstance(offers, list) and "quests" not in value:
            value["quests"] = offers
        if (
            value.get("kind") == "quest_details"
            and value.get("quest_id") is not None
            and "quests" not in value
        ):
            offer = {"quest_id": value["quest_id"]}
            if isinstance(value.get("title"), str):
                offer["title"] = value["title"]
            value["quests"] = [offer]
    return value


def _quest_direction_hints(info: dict) -> list[str]:
    hints = []
    for key in ("objective_text", "details", "end_text"):
        text = info.get(key)
        if not isinstance(text, str):
            continue
        for match in _QUEST_DIRECTION_PATTERN.finditer(text):
            raw = match.group(1).lower()
            direction = _QUEST_DIRECTION_ALIASES.get(raw, raw)
            if direction not in hints:
                hints.append(direction)
    return hints[:4]


def _quest_objective_progress(client, status: dict, info: dict) -> list[dict]:
    objectives = info.get("objectives")
    if not isinstance(objectives, list):
        return []
    counts = observed_quest_counts(status, info, client.inventory)
    creature_names = getattr(client, "_creature_names", {}) or {}
    item_info = getattr(client, "_item_info", {}) or {}
    nearby_names = {
        obj.entry: obj.name
        for obj in client.objects.objects.values()
        if obj.kind == "creature" and obj.entry and obj.name
    }
    progress = []
    for index, objective in enumerate(objectives[:4]):
        if not isinstance(objective, dict):
            continue
        creature_id = int(objective.get("creature_id") or 0)
        kill_required = int(objective.get("kill_count") or 0)
        item_id = int(objective.get("required_item_id") or 0)
        item_required = int(objective.get("required_item_count") or 0)
        if not kill_required and not item_required:
            continue
        label = ""
        if creature_id:
            label = creature_names.get(creature_id) or nearby_names.get(creature_id, "")
        if item_id and not label:
            label = item_info.get(item_id, {}).get("name", "")
        required = kill_required or item_required
        current = int(counts[index] or 0) if index < len(counts) else 0
        progress.append(
            {
                "index": index,
                "kind": "kill" if kill_required else "item",
                "creature_id": creature_id,
                "item_id": item_id,
                "label": label,
                "current": min(current, required),
                "required": required,
                "remaining": max(0, required - current),
                "complete": current >= required,
            }
        )
    return progress


class GameAPI:
    """Construct in trusted host code, then pass the facade to handwritten policies."""

    def __init__(
        self,
        client: HeadlessClient,
        *,
        last_quest_giver=None,
        work_plan=None,
        decision_brief=None,
        movement_guard=None,
    ):
        self._client = client
        self._last_quest_giver = last_quest_giver
        self._work_plan = work_plan
        self._decision_brief = decision_brief
        self._movement_guard = movement_guard
        self._spatial = SpatialMemory(client.journal)

    @property
    def me(self):
        c = self._client
        obj = c.me
        if obj is None:
            return None
        data = obj.describe()
        data["position"] = c.position.rounded() if c.position else None
        data["map"] = c.map_id
        data["money"] = obj.fields.get(F.PLAYER_FIELD_COINAGE, 0)
        data["xp"] = obj.fields.get(F.PLAYER_XP, 0)
        data["next_level_xp"] = obj.fields.get(F.PLAYER_NEXT_LEVEL_XP, 0)
        data["dead"] = self._client.dead
        data["attacking"] = f"0x{c.attacking:016X}" if c.attacking is not None else None
        data["attackers"] = self._recent_attackers()
        data["spells"] = sorted(c.spells)
        data["spellbook"] = describe_spells(data["spells"])
        return copy.deepcopy(data)

    def _recent_attackers(self, *, window_seconds: float = 8.0, radius: float = 60.0):
        client = self._client
        if client.guid is None:
            return []
        own = f"0x{client.guid:016X}"
        cutoff = time.time() - window_seconds
        attacker_guids = []
        for event in reversed(client.journal.events):
            if float(event.get("t") or 0.0) < cutoff:
                break
            if event.get("kind") not in ("attack_started", "melee", "spell_damage"):
                continue
            if event.get("target") != own:
                continue
            attacker = event.get("attacker")
            if (
                isinstance(attacker, str)
                and attacker != own
                and attacker not in attacker_guids
            ):
                attacker_guids.append(attacker)
        if not attacker_guids:
            return []
        visible = {item.get("guid"): item for item in self.nearby(radius)}
        return [
            visible[guid]
            for guid in attacker_guids
            if guid in visible and visible[guid].get("alive") is not False
        ][:4]

    def nearby(self, radius=50.0, **filters) -> list[dict]:
        observations = self._client.nearby(radius)
        recent_method = getattr(self._client, "recent_attacker_guids", None)
        recent_attackers = recent_method() if callable(recent_method) else set()
        for observation in observations:
            guid = _observed_guid(observation.get("guid"))
            observation["recent_attacker"] = bool(
                isinstance(guid, int) and not isinstance(guid, bool) and guid in recent_attackers
            )
        if filters:

            def matches(observation):
                for field, value in filters.items():
                    if field == "npc_flags" and isinstance(value, int) and value > 0:
                        if int(observation.get(field) or 0) & value != value:
                            return False
                    elif field == "name" and isinstance(value, str):
                        actual = str(observation.get(field) or "").strip().casefold()
                        expected = value.strip().casefold()
                        if not expected or expected not in actual:
                            return False
                    elif isinstance(value, (list, tuple, set, frozenset)):
                        if observation.get(field) not in value:
                            return False
                    elif observation.get(field) != value:
                        return False
                return True

            observations = [observation for observation in observations if matches(observation)]
        return copy.deepcopy(observations)

    def nearest(self, *, name=None, type=None, radius=50.0, **filters) -> dict | None:
        if name is not None:
            filters["name"] = name
        if type is not None:
            filters["type"] = type
        return next(iter(self.nearby(radius, **filters)), None)

    def observe(self, target):
        """Refresh a target by GUID while it remains visible to this client."""
        guid = _observed_guid(target)
        if not isinstance(guid, int):
            return None
        observation = copy.deepcopy(self._client.observe(guid))
        if isinstance(observation, dict):
            recent_method = getattr(self._client, "recent_attacker_guids", None)
            recent_attackers = recent_method() if callable(recent_method) else set()
            observation["recent_attacker"] = guid in recent_attackers
        return observation

    def sightings(
        self,
        *,
        name=None,
        entry=None,
        type=None,
        is_vendor=None,
        can_repair=None,
        radius=None,
        limit=8,
    ) -> list[dict]:
        """Historical locations of creatures or landmarks observed by this client."""
        client = self._client
        if radius is not None and (
            isinstance(radius, bool)
            or not isinstance(radius, (int, float))
            or not math.isfinite(radius)
            or radius < 0
        ):
            return client._failure("sightings", "invalid_radius")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            return client._failure("sightings", "invalid_limit")
        limit = min(limit, 64)
        matches = self._spatial.sightings(
            client.map_id,
            client.position,
            name=name,
            entry=entry,
            type=type,
            is_vendor=is_vendor,
            can_repair=can_repair,
            limit=64,
        )
        if isinstance(name, str) and not matches:
            query = name.strip().casefold()
            if query:
                matches = [
                    item
                    for item in self._spatial.sightings(
                        client.map_id,
                        client.position,
                        entry=entry,
                        type=type,
                        is_vendor=is_vendor,
                        can_repair=can_repair,
                        limit=64,
                    )
                    if query in str(item.get("name") or "").casefold()
                ]
        if radius is not None:
            matches = [
                item for item in matches if float(item.get("yards") or 0.0) <= float(radius)
            ]
        return copy.deepcopy(matches[:limit])

    @property
    def spatial(self):
        client = self._client
        return {
            "explored_area_flags": client.explored_area_flags,
            "recent_waypoints": copy.deepcopy(
                self._spatial.waypoints(client.map_id, client.position)
            ),
        }

    @property
    def quest_log(self):
        log = copy.deepcopy(self._client.quest_log)
        inventory = self._client.inventory
        quests = self._client.quests
        for quest_id, status in log.items():
            info = quests.get(quest_id)
            if not isinstance(info, dict):
                continue
            status["counts"] = observed_quest_counts(status, info, inventory)
            progress = _quest_objective_progress(self._client, status, info)
            if progress:
                status["objective_progress"] = progress
            hints = _quest_direction_hints(info)
            if hints:
                status["direction_hints"] = hints
            if quest_objectives_satisfied(status, info, inventory):
                status["complete"] = True
        return log

    @property
    def quests(self):
        quests = copy.deepcopy(self._client.quests)
        log = self.quest_log
        for quest_id in log:
            info = quests.get(quest_id)
            if isinstance(info, dict):
                for key, value in quest_target_summary(info).items():
                    info.setdefault(key, value)
                progress = _quest_objective_progress(self._client, log[quest_id], info)
                if progress:
                    info["objective_progress"] = progress
                hints = _quest_direction_hints(info)
                if hints:
                    info["direction_hints"] = hints
        return quests

    @property
    def quest_targets(self):
        quests = self.quests
        targets = {}
        for quest_id in quests:
            info = quests.get(quest_id)
            if isinstance(info, dict):
                target = quest_target_summary(info)
                if info.get("objective_progress"):
                    target["objective_progress"] = copy.deepcopy(info["objective_progress"])
                if info.get("direction_hints"):
                    target["direction_hints"] = copy.deepcopy(info["direction_hints"])
                targets[quest_id] = target
        return copy.deepcopy(targets)

    @property
    def dialog(self):
        return _normalize_dialog_observation(copy.deepcopy(self._client.dialog))

    @property
    def last_quest_giver(self):
        if self._last_quest_giver is None:
            return None
        return copy.deepcopy(self._last_quest_giver())

    @property
    def work_plan(self):
        """Read-only snapshot of the agent's own durable plan, or None."""
        if self._work_plan is None:
            return None
        value = self._work_plan()
        return copy.deepcopy(value) if isinstance(value, dict) else None

    @property
    def decision_brief(self):
        """Read-only snapshot of the host guidance for the current decision, or None."""
        if self._decision_brief is None:
            return None
        value = self._decision_brief()
        return copy.deepcopy(value) if isinstance(value, dict) else None

    @property
    def mails(self):
        return copy.deepcopy(self._client.mails)

    @property
    def visible_vendors(self):
        """Current nearby creatures the server marks as vendors."""
        vendors = []
        for unit in self._client.nearby(40):
            if unit.get("is_vendor") or (
                unit.get("type") == "creature"
                and int(unit.get("npc_flags") or 0) & UNIT_NPC_FLAG_VENDOR
            ):
                vendors.append(unit)
        return copy.deepcopy(vendors)

    @property
    def visible_quest_givers(self):
        """Current nearby creatures with a client-observed questgiver status."""
        return copy.deepcopy(
            [
                unit
                for unit in self._client.nearby(40)
                if unit.get("quest_status") is not None
                or unit.get("quest_marker") is not None
            ]
        )

    @property
    def visible_repairers(self):
        """Current nearby creatures the server marks as able to repair items."""
        return copy.deepcopy(
            [
                unit
                for unit in self._client.nearby(40)
                if unit.get("can_repair")
                or (
                    unit.get("type") == "creature"
                    and int(unit.get("npc_flags") or 0) & UNIT_NPC_FLAG_REPAIR
                )
            ]
        )

    @property
    def party(self):
        return copy.deepcopy(self._client.party)

    @property
    def raid_targets(self):
        return copy.deepcopy(self._client.raid_targets)

    @property
    def inventory(self):
        return copy.deepcopy(self._client.inventory)

    @property
    def inventory_details(self):
        """Client-observed equipment, bag contents and item metadata for planning."""
        view = self._client.inventory_view
        metadata = view.get("items") or {}
        inventory_by_guid = {}
        for owned in self._client.inventory:
            if not isinstance(owned, dict) or not isinstance(owned.get("guid"), str):
                continue
            try:
                inventory_by_guid[int(owned["guid"], 16)] = owned
            except ValueError:
                continue

        me = self._client.me

        def equipment_wear(slot: int) -> tuple[str | None, dict]:
            if me is None:
                return None, {}
            field = int(F.PLAYER_FIELD_INV_HEAD) + slot * 2
            guid = self._client._item_field_guid(me, field)
            if not guid:
                return None, {}
            return f"0x{guid:016X}", inventory_by_guid.get(guid, {})

        def item_fields(entry: int) -> dict:
            info = metadata.get(str(entry), {})
            raw_info = (getattr(self._client, "_item_info", {}) or {}).get(entry, {})
            return {
                "name": info.get("name", ""),
                "quality": info.get("quality", ""),
                "category": info.get("category", ""),
                "subtype": info.get("subtype", ""),
                "item_level": int(info.get("item_level") or 0),
                "required_level": int(info.get("required_level") or 0),
                "sell_price_copper": int(raw_info.get("sell_price") or 0),
            }

        equipment = []
        for slot, item in enumerate(view.get("equipment") or []):
            if not isinstance(item, dict) or not item.get("entry"):
                continue
            entry = int(item["entry"])
            guid, wear = equipment_wear(slot)
            equipment.append(
                {
                    "slot": slot,
                    "guid": guid,
                    "entry": entry,
                    "count": int(item.get("count") or 1),
                    **item_fields(entry),
                    "durability": int(wear.get("durability") or 0),
                    "max_durability": int(wear.get("max_durability") or 0),
                    "broken": bool(wear.get("broken")),
                }
            )

        totals: dict[int, int] = {}
        guids_by_entry: dict[int, list[str]] = {}
        used_slots = 0
        total_slots = 0
        for bag in view.get("bags") or []:
            slots = bag.get("slots") if isinstance(bag, dict) else None
            if not isinstance(slots, list):
                continue
            total_slots += len(slots)
            for item in slots:
                if not isinstance(item, dict) or not item.get("entry"):
                    continue
                used_slots += 1
                entry = int(item["entry"])
                totals[entry] = totals.get(entry, 0) + int(item.get("count") or 1)

        for owned in self._client.inventory:
            if not isinstance(owned, dict) or owned.get("type") not in (
                "item",
                "container",
            ):
                continue
            try:
                entry = int(owned.get("entry") or 0)
                item_guid = int(owned.get("guid") or "", 16)
            except (TypeError, ValueError):
                continue
            guid = owned.get("guid")
            if (
                entry
                and isinstance(guid, str)
                and self._client._bag_item_position(item_guid) is not None
            ):
                guids_by_entry.setdefault(entry, [])
                if guid not in guids_by_entry[entry]:
                    guids_by_entry[entry].append(guid)

        required_entries: set[int] = set()
        for raw_quest_id in self._client.quest_log:
            try:
                quest_id = int(raw_quest_id)
            except (TypeError, ValueError):
                continue
            info = self._client.quests.get(quest_id) or self._client.quests.get(str(quest_id))
            if not isinstance(info, dict):
                continue
            for objective in info.get("objectives") or []:
                if not isinstance(objective, dict):
                    continue
                required_id = objective.get("required_item_id") or objective.get("item_id")
                if isinstance(required_id, int) and required_id:
                    required_entries.add(required_id)

        items = []
        for entry, count in sorted(totals.items())[:80]:
            guids = guids_by_entry.get(entry, [])
            wears = [
                inventory_by_guid[int(guid, 16)]
                for guid in guids
                if int(guid, 16) in inventory_by_guid
                and int(inventory_by_guid[int(guid, 16)].get("max_durability") or 0) > 0
            ]
            if wears:
                worst = min(
                    wears,
                    key=lambda wear: (
                        int(wear["durability"]) / int(wear["max_durability"]),
                        int(wear["durability"]),
                    ),
                )
                durability = int(worst.get("durability") or 0)
                max_durability = int(worst.get("max_durability") or 0)
                broken = any(bool(wear.get("broken")) for wear in wears)
            else:
                durability = 0
                max_durability = 0
                broken = False
            items.append(
                {
                "entry": entry,
                "count": count,
                **item_fields(entry),
                "durability": durability,
                "max_durability": max_durability,
                "broken": broken,
                "guid": (guids or [None])[0],
                "guids": guids,
                "required_by_active_quest": entry in required_entries,
            }
            )
        return copy.deepcopy(
            {
                "equipment": equipment[:19],
                "items": items,
                "bags": {
                    "used_slots": used_slots,
                    "total_slots": total_slots,
                    "free_slots": max(0, total_slots - used_slots),
                },
            }
        )

    @property
    def loot_window(self):
        return copy.deepcopy(self._client.loot_window)

    async def dispatch(self, method, args=None, kwargs=None):
        """Host-side request entry point. Unknown/private names are never resolved.

        This is suitable for an eventual RPC transport, not an execution sandbox.
        """
        if method not in METHODS and method not in SNAPSHOTS:
            return {"result": "failed", "reason": "unknown_method"}
        args = [] if args is None else args
        kwargs = {} if kwargs is None else kwargs
        if not isinstance(args, (list, tuple)) or not isinstance(kwargs, dict):
            return {"result": "failed", "reason": "invalid_arguments"}
        if method in SNAPSHOTS:
            if args or kwargs:
                return {"result": "failed", "reason": "invalid_arguments"}
            return copy.deepcopy(getattr(self, method))
        function = getattr(self, method)
        try:
            inspect.signature(function).bind(*args, **kwargs)
        except TypeError as exc:
            return {"result": "failed", "reason": "invalid_arguments", "detail": str(exc)}
        value = function(*args, **kwargs)
        if hasattr(value, "__await__"):
            value = await value
        return copy.deepcopy(value)

    def journal(self, kinds=None, since=None, until=None):
        # Other chat channels are not agent communication channels (R5).
        return copy.deepcopy(
            [
                e
                for e in self._client.journal.query(kinds, since, until)
                if e["kind"] != "chat" or e.get("chat_type") == "say"
            ]
        )

    def log(self, message):
        self._client.journal.record("policy_log", message=str(message))

    async def sleep(self, seconds):
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("sleep duration must be finite and nonnegative")
        await asyncio.sleep(seconds)

    async def move_to(self, x, y=None, z=None, stop_on_attack=False, max_yards=120.0):
        """Move along a route for at most ``max_yards`` of path travel per call.

        Pass either ``x, y, z`` numbers or one observed object/position dict
        (for example a target from ``g.nearest`` or a sighting).
        A long destination returns ``partial`` with a new position and
        ``remaining_yards`` so the policy can observe, fight, or continue next turn.
        Pass ``max_yards=None`` only when the explicit policy timeout covers the route.
        """
        if y is None and z is None:
            position = _observed_position(x)
            if position is None:
                return self._client._failure(
                    "move_to",
                    "invalid_destination",
                    detail=(
                        "move_to requires x, y, z numbers or one observed object with a "
                        "position; a missing target returns None"
                    ),
                )
            x, y, z = position
        elif not all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            for value in (x, y, z)
        ):
            return self._client._failure(
                "move_to",
                "invalid_destination",
                detail="move_to requires finite x, y and z numbers",
            )
        if max_yards is not None and (
            isinstance(max_yards, bool)
            or not isinstance(max_yards, (int, float))
            or not math.isfinite(max_yards)
            or max_yards <= 0
        ):
            return self._client._failure("move_to", "invalid_max_yards")
        if (
            self._movement_guard is not None
            and all(isinstance(value, (int, float)) for value in (x, y, z))
        ):
            blocked = self._movement_guard(x, y, z)
            if blocked:
                details = dict(blocked) if isinstance(blocked, dict) else {}
                reason = str(details.pop("reason", "blocked"))
                return self._client._failure("move_to", reason, **details)
        return copy.deepcopy(
            await self._client.move_to(
                x,
                y,
                z,
                stop_on_attack=stop_on_attack,
                max_yards=max_yards,
            )
        )

    def _observed_spell_id(self, spell) -> tuple[int | None, str | None]:
        if isinstance(spell, bool):
            return None, "not_in_spellbook"
        if isinstance(spell, int):
            return spell, None
        if isinstance(spell, dict):
            candidate = spell.get("id", spell.get("spell_id"))
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                return candidate, None
            return None, "not_in_spellbook"
        if isinstance(spell, str):
            text = spell.strip()
            if not text:
                return None, "not_in_spellbook"
            if text.isdigit():
                return int(text), None
            expected = text.casefold()
            matches = [
                entry
                for entry in describe_spells(sorted(self._client.spells))
                if str(entry.get("name") or "").strip().casefold() == expected
            ]
            if len(matches) == 1:
                return int(matches[0]["id"]), None
            if len(matches) > 1:
                return None, "ambiguous_spell_name"
        return None, "not_in_spellbook"

    async def cast(self, spell, guid=None, timeout=15.0):
        """Cast an observed spell id, spellbook entry or exact observed spell name."""
        spell_id, reason = self._observed_spell_id(spell)
        if spell_id is None:
            return self._client._failure(
                "cast",
                reason or "not_in_spellbook",
                spell=spell,
                observed_spellbook=describe_spells(sorted(self._client.spells)),
            )
        target = _observed_guid(guid) if guid is not None else None
        if target is not None and not isinstance(target, int):
            return self._client._failure("cast", "not_visible", spell=spell_id)
        if timeout == 15.0:
            result = (
                await self._client.cast(spell_id)
                if target is None
                else await self._client.cast(spell_id, target)
            )
        else:
            result = await self._client.cast(spell_id, target, timeout=timeout)
        return copy.deepcopy(result)

    async def move_heading(self, bearing, yards, stop_on_attack=False):
        """Move a short compass step over known ground; prefer explore for unknown terrain."""
        if (
            bearing not in COMPASS
            or not isinstance(yards, (int, float))
            or not math.isfinite(yards)
            or yards <= 0
        ):
            return self._client._failure("move_heading", "invalid_bearing_or_distance")
        p = self._client.position
        if p is None:
            return self._client._failure("move_heading", "no_position")
        radians = COMPASS.index(bearing) * math.pi / 4
        return await self.move_to(
            p.x + yards * math.cos(radians), p.y + yards * math.sin(radians), p.z, stop_on_attack
        )

    async def explore(
        self, bearing, yards=60, stop_on_discovery=True, stop_on_attack=False
    ):
        """Scout a compass heading using terrain heights and reachable navmesh paths.

        The model chooses the heading; the navigation service chooses a walkable
        reachable point along it, with shorter distances or nearby headings only as
        fallbacks when the exact ray is blocked. The client moves in bounded chunks
        and stops at the first new map discovery when requested.
        """
        if (
            bearing not in COMPASS
            or isinstance(yards, bool)
            or not isinstance(yards, (int, float))
            or not math.isfinite(yards)
            or not 0 < yards <= 500
        ):
            return self._client._failure("explore", "invalid_bearing_or_distance")
        if not isinstance(stop_on_discovery, bool):
            return self._client._failure("explore", "invalid_stop_on_discovery")
        if not isinstance(stop_on_attack, bool):
            return self._client._failure("explore", "invalid_stop_on_attack")
        client = self._client
        navigator = client.navigator
        position = client.position
        map_id = client.map_id
        if navigator is None:
            return client._failure("explore", "no_navigation_service")
        if position is None or map_id is None:
            return client._failure("explore", "no_position")

        start = (position.x, position.y, position.z)
        requested_index = COMPASS.index(bearing)
        requested_angle = requested_index * math.pi / 4
        ux, uy = math.cos(requested_angle), math.sin(requested_angle)
        min_progress = min(8.0, max(2.0, float(yards) * 0.2))
        chosen = None
        try:
            for offset in (0, 1, -1, 2, -2, 3, -3):
                index = (requested_index + offset) % len(COMPASS)
                angle = index * math.pi / 4
                distances = (
                    (yards, yards * 0.75, yards * 0.5, yards * 0.25)
                    if offset == 0
                    else (yards, yards * 0.5, yards * 0.25)
                )
                for distance in distances:
                    tx = start[0] + distance * math.cos(angle)
                    ty = start[1] + distance * math.sin(angle)
                    ground_z = await navigator.aheight(
                        map_id, (tx, ty, start[2]), search=1000.0
                    )
                    if ground_z is None:
                        continue
                    path = await navigator.apath(
                        map_id, start, (tx, ty, ground_z), step=2.0
                    )
                    if not path.found:
                        continue
                    end = path.points[-1]
                    progress = (end[0] - start[0]) * ux + (end[1] - start[1]) * uy
                    if progress < min_progress:
                        continue
                    chosen = (COMPASS[index], path)
                    break
                if chosen is not None:
                    break
        except NavigationError as exc:
            return client._failure("explore", str(exc))

        if chosen is None:
            return {
                "result": "no_path",
                "requested_heading": bearing,
                "requested_yards": round(float(yards), 1),
                "reason": "no reachable walkable point along that heading",
                "position": position.rounded(),
            }

        chosen_bearing, path = chosen
        before_flags = set(client.explored_area_flags or [])
        chunks = []
        accumulated = 0.0
        previous = path.points[0]
        for point in path.points[1:]:
            accumulated += math.dist(previous[:2], point[:2])
            previous = point
            if accumulated >= 24.0:
                chunks.append(point)
                accumulated = 0.0
        if not chunks or math.dist(chunks[-1][:2], path.points[-1][:2]) > 0.5:
            chunks.append(path.points[-1])

        moved_yards = 0.0
        current = client.position
        for chunk in chunks:
            result = await self.move_to(
                chunk[0], chunk[1], chunk[2], stop_on_attack=stop_on_attack
            )
            current = client.position or current
            if current is not None:
                moved_yards = math.dist(start[:2], (current.x, current.y))
            status = result.get("result")
            if status != "arrived":
                reported = status if status in ("partial", "interrupted", "no_path") else "failed"
                return {
                    "result": reported,
                    "requested_heading": bearing,
                    "heading": chosen_bearing,
                    "requested_yards": round(float(yards), 1),
                    "moved_yards": round(moved_yards, 1),
                    "path_status": path.status,
                    "position": current.rounded() if current is not None else None,
                    "reason": result.get("reason") or result.get("detail") or status,
                }
            after_flags = set(client.explored_area_flags or [])
            new_flags = sorted(after_flags - before_flags)
            if stop_on_discovery and new_flags:
                return {
                    "result": "discovered",
                    "requested_heading": bearing,
                    "heading": chosen_bearing,
                    "requested_yards": round(float(yards), 1),
                    "moved_yards": round(moved_yards, 1),
                    "path_status": path.status,
                    "position": current.rounded() if current is not None else None,
                    "new_area_flags": new_flags,
                }

        after_flags = set(client.explored_area_flags or [])
        new_flags = sorted(after_flags - before_flags)
        return {
            "result": "partial" if path.status == "partial" else "arrived",
            "requested_heading": bearing,
            "heading": chosen_bearing,
            "requested_yards": round(float(yards), 1),
            "moved_yards": round(moved_yards, 1),
            "path_length": round(path.length, 1),
            "path_status": path.status,
            "position": current.rounded() if current is not None else None,
            "new_area_flags": new_flags,
        }

    async def say(self, message):
        await self._client.say(message)
        return {"result": "sent"}

    async def invite(self, unit):
        """Invite a player object obtained from this policy's own observations.

        A name string is never accepted. The client resolves the object's GUID
        against its current object set and enforces /say distance before sending.
        """
        if not isinstance(unit, dict) or unit.get("type") != "player":
            return self._client._failure("invite", "invalid_unit")
        raw_guid = unit.get("guid")
        if not isinstance(raw_guid, str) or not raw_guid.startswith("0x"):
            return self._client._failure("invite", "invalid_unit")
        try:
            guid = int(raw_guid, 16)
        except ValueError:
            return self._client._failure("invite", "invalid_unit")
        return copy.deepcopy(await self._client.invite(guid))


def _action(name):
    original = getattr(HeadlessClient, name)

    @wraps(original)
    async def action(self, *args, **kwargs):
        args, kwargs = _coerce_guid_arguments(original, args, kwargs)
        result = copy.deepcopy(await getattr(self._client, name)(*args, **kwargs))
        return _normalize_dialog_observation(result)

    action.__name__ = name
    return action


for _name in ACTIONS:
    setattr(GameAPI, _name, _action(_name))


SNAPSHOTS = frozenset(
    [
        "me",
        "quests",
        "quest_targets",
        "quest_log",
        "dialog",
        "last_quest_giver",
        "work_plan",
        "decision_brief",
        "mails",
        "visible_vendors",
        "visible_repairers",
        "visible_quest_givers",
        "party",
        "raid_targets",
        "inventory",
        "inventory_details",
        "loot_window",
        "spatial",
    ]
)
METHODS = ACTIONS | frozenset(
    [
        "nearby",
        "nearest",
        "observe",
        "sightings",
        "journal",
        "log",
        "sleep",
        "move_to",
        "move_heading",
        "explore",
        "cast",
        "say",
        "invite",
    ]
)

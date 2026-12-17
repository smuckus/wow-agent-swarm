"""Explicit policy controls and detached observations from one headless client.

This facade is not a Python sandbox. The policy runtime must expose only the
allowlisted interface over its process boundary, never the underlying client.
"""

import asyncio
import copy
import inspect
import math
from functools import wraps

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F
from wowswarm.client.quests import quest_target_summary
from wowswarm.client.spells import describe_spells
from wowswarm.policy.spatial import COMPASS, SpatialMemory

ACTIONS = frozenset(
    [
        "face",
        "target",
        "cast",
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
        "accept_invite",
        "decline_invite",
        "release_spirit",
        "corpse_query",
        "reclaim_corpse",
        "spirit_heal",
    ]
)

GUID_ARGUMENT_NAMES = frozenset(["guid", "target", "item", "mailbox"])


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


def _objectives_satisfied(status: dict, info: dict, inventory: list[dict]) -> bool:
    objectives = info.get("objectives")
    if not isinstance(objectives, list):
        return False
    counts = status.get("counts") or []
    has_requirement = False
    for index, objective in enumerate(objectives[:4]):
        if not isinstance(objective, dict):
            continue
        kill_required = int(objective.get("kill_count") or 0)
        if kill_required > 0:
            has_requirement = True
            if index >= len(counts) or int(counts[index] or 0) < kill_required:
                return False
        item_required = int(objective.get("required_item_count") or 0)
        if item_required > 0:
            has_requirement = True
            item_id = int(objective.get("required_item_id") or 0)
            item_count = sum(
                int(item.get("count") or 0)
                for item in inventory
                if item_id and int(item.get("entry") or 0) == item_id
            )
            if item_count < item_required:
                return False
    return has_requirement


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


class GameAPI:
    """Construct in trusted host code, then pass the facade to handwritten policies."""

    def __init__(self, client: HeadlessClient, *, last_quest_giver=None):
        self._client = client
        self._last_quest_giver = last_quest_giver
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
        data["spells"] = sorted(c.spells)
        data["spellbook"] = describe_spells(data["spells"])
        return copy.deepcopy(data)

    def nearby(self, radius=50.0, **filters):
        observations = self._client.nearby(radius)
        if filters:

            def matches(observation):
                for field, value in filters.items():
                    if field == "npc_flags" and isinstance(value, int) and value > 0:
                        if int(observation.get(field) or 0) & value != value:
                            return False
                    elif isinstance(value, (list, tuple, set, frozenset)):
                        if observation.get(field) not in value:
                            return False
                    elif observation.get(field) != value:
                        return False
                return True

            observations = [observation for observation in observations if matches(observation)]
        return copy.deepcopy(observations)

    def nearest(self, *, name=None, type=None, radius=50.0, **filters):
        if name is not None:
            filters["name"] = name
        if type is not None:
            filters["type"] = type
        return next(iter(self.nearby(radius, **filters)), None)

    def observe(self, target):
        """Refresh a target by GUID while it remains visible to this client."""
        guid = _observed_guid(target)
        return copy.deepcopy(self._client.observe(guid)) if isinstance(guid, int) else None

    def sightings(self, *, name=None, entry=None, limit=8):
        """Historical locations of creatures or landmarks observed by this client."""
        client = self._client
        return copy.deepcopy(
            self._spatial.sightings(
                client.map_id, client.position, name=name, entry=entry, limit=min(limit, 12)
            )
        )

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
            if isinstance(info, dict) and _objectives_satisfied(status, info, inventory):
                status["complete"] = True
        return log

    @property
    def quests(self):
        quests = copy.deepcopy(self._client.quests)
        for quest_id in self._client.quest_log:
            info = quests.get(quest_id)
            if isinstance(info, dict):
                for key, value in quest_target_summary(info).items():
                    info.setdefault(key, value)
        return quests

    @property
    def quest_targets(self):
        quests = self._client.quests
        targets = {}
        for quest_id in self._client.quest_log:
            info = quests.get(quest_id)
            if isinstance(info, dict):
                targets[quest_id] = quest_target_summary(info)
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
    def mails(self):
        return copy.deepcopy(self._client.mails)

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

    async def move_to(self, x, y, z, stop_on_attack=False):
        return copy.deepcopy(await self._client.move_to(x, y, z, stop_on_attack=stop_on_attack))

    async def move_heading(self, bearing, yards, stop_on_attack=False):
        """Move by a compass bearing and distance, using the usual pathfinder."""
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
        "mails",
        "party",
        "raid_targets",
        "inventory",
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
        "say",
        "invite",
    ]
)

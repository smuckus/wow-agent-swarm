"""Player-facing controls shared by the live benchmark adapters."""

import asyncio
import math
import time

from wowswarm.client.factions import combat_target_blocker
from wowswarm.client.item_context import HEARTHSTONE_ITEM
from wowswarm.client.mail import MAILBOX
from wowswarm.client.objects import UNIT_NPC_FLAG_SPIRITHEALER
from wowswarm.client.transports import TRANSPORT_DOCK_VIEW_YARDS, TRANSPORT_PASSENGER_RANGE
from wowswarm.navigation import NavigationError
from wowswarm.reference import load_manual
from wowswarm.reference.matching import numeric_reference, ranked_name_matches, resolve_id
from wowswarm.runtime import SkillResult
from wowswarm.runtime.context import learned_directions
from wowswarm.terrain_water import CORPSE_WATER_DANGER

from .profession_skills import PROFESSION_SKILLS, ProfessionSkills
from .quest_skills import (
    HEADINGS,
    NAME_OR_ID,
    RADIUS,
    action_result,
    carried_item,
    combat_target,
    coordinates,
    observed_reference,
    reference_options,
    service_matches,
    service_options,
    visible,
)

TARGET = {"type": "string", "required": True, "minLength": 1}
ID = {"type": "integer", "required": True, "minimum": 1}
PORTAL_APPROACH_RADIUS = 40.0
# VMaNGOS allows reclaim within 39 yards in 3D. Leave room for movement rounding.
CORPSE_RECLAIM_SAFE_RANGE = 35.0
CORPSE_THREAT_RADIUS = 30.0
# Reserve more space for unknown high levels and the stationary home cast.
SKULL_CLEARANCE = 45.0
CORPSE_DANGER = "Observed hostiles threaten the reclaim position. Choose how to resurrect."


def _spec(description, **inputs):
    return {"description": description, "input_schema": inputs}


RECOVERY_SKILLS = {
    "recover_and_hearth": _spec(
        "Reclaim at a safer spot and immediately cast a ready Hearthstone to escape."
    ),
    "recover_corpse": _spec(
        "As a ghost, pick a safer spot within reclaim range and reclaim the corpse."
    ),
    "spirit_heal": _spec(
        "As a ghost, use a Spirit Healer if reclaiming is too dangerous. "
        "It costs 25% durability on equipped and carried gear and can cause resurrection sickness."
    ),
}


SCENARIO_SKILLS = {
    **{name: PROFESSION_SKILLS[name] for name in ("open_vendor", "buy", "open_trainer", "train")},
    "sell": _spec(
        "Sell units of a carried item to a visible vendor.",
        target=TARGET,
        item={**NAME_OR_ID, "required": True},
        count=ID,
    ),
    "buy_back": _spec(
        "Buy back an observed stack by item name or GUID.",
        target=TARGET,
        guid={**NAME_OR_ID, "required": True},
    ),
    "unequip": _spec(
        "Put an equipped item by name or ID into a bag.", item={**NAME_OR_ID, "required": True}
    ),
    "learn_talent": _spec(
        "Spend a point on an observed talent by name or ID.",
        talent={**NAME_OR_ID, "required": True},
    ),
    "bind_home": _spec("Bind at a visible innkeeper.", target=TARGET),
    "search_manual": _spec("Search the WoW 1.12.1 mechanics manual.", query=TARGET),
    "read_manual": _spec(
        "Read a manual entry by the ID or title returned from search_manual.", entry=TARGET
    ),
    "engage": _spec(
        "Approach a visible living target, start melee combat and return control to the planner.",
        target=TARGET,
    ),
    "cancel_aura": _spec(
        "Remove an observed cancelable aura from yourself by name or spell ID.",
        spell={**NAME_OR_ID, "required": True},
    ),
    "release": _spec("Release your spirit after death."),
    "return_to_corpse": _spec("Move as a ghost to the observed corpse marker."),
    "reclaim": _spec("Reclaim your corpse when you are nearby and the delay has passed."),
    "recover_corpse": _spec("Release if needed, return to the observed corpse, and reclaim it."),
    "say": _spec("Speak locally so nearby characters can hear you.", message=TARGET),
    "join_party": _spec("Accept the currently observed party invitation."),
    "choose_dialog_option": _spec(
        "Choose an option in the open NPC conversation by its text or ID. Use talk to open it.",
        option={**NAME_OR_ID, "minimum": 0, "required": True},
    ),
    "read_object": _spec("Read a visible sign or other readable object.", target=TARGET),
    "follow_road": _spec(
        "Follow a nearby road in a compass direction.",
        heading={"type": "string", "enum": list(HEADINGS), "required": True},
        yards=ID,
    ),
    "open_flight_map": _spec(
        "Use a visible flight master's NPC name to discover the node and inspect its routes.",
        target=TARGET,
    ),
    "fly": _spec(
        "Take a flight to a destination by name or node ID from the open flight map.",
        node={**NAME_OR_ID, "required": True},
    ),
    "board": _spec(
        "Approach the observed transport dock and board when the transport is stopped.",
        target=TARGET,
    ),
    "wait_for_transport": _spec(
        "Wait up to 30 seconds for a named transport to dock or for your ride to reach a new stop.",
        target=TARGET,
    ),
    "disembark": _spec("Leave your transport after it stops at a different dock."),
    "observe_transports": _spec(
        "Refresh transport names, stops, and times in observed_transports."
    ),
    "enter_portal": _spec("Walk through a trigger listed under nearby_portals.", trigger=ID),
    "open_mail": _spec("Open the inbox using a name from visible_mailboxes.", target=TARGET),
    "send_letter": _spec(
        "Send a text-only letter from the open mailbox. Check confirmed_mail for earlier sends.",
        recipient=TARGET,
        subject=TARGET,
        body=TARGET,
    ),
    "read_letter": _spec("Read a letter by its observed inbox ID.", mail=ID),
    "delete_letter": _spec("Delete a read letter from the inbox.", mail=ID),
    "collect_attachment": _spec("Collect the item attachment of an observed letter.", mail=ID),
    "find_auction": _spec(
        "Search at a visible auctioneer by NPC name and item name. The seller is a player.",
        target=TARGET,
        name=TARGET,
    ),
    "bid": _spec(
        "Place a bid on an observed auction at the specified price in copper.",
        auction=ID,
        price=ID,
    ),
    "opening_bid": _spec("Place the listed starting bid on an auction with no bids.", auction=ID),
    "buyout": _spec("Buy an observed auction at its listed buyout price.", auction=ID),
}

SCENARIO_ACTIONS = (
    "list_vendor_stock",
    "buy_item",
    "sell_item",
    "buyback_item",
    "list_trainer",
    "train_spell",
    "observe_recipes",
    "unequip_item",
    "learn_talent",
    "bind_home",
    "cancel_aura",
    "release_spirit",
    "reclaim_corpse",
    "say",
    "accept_invite",
    "choose_dialog_option",
    "read_object",
    "follow_road",
    "flight_map",
    "fly_to",
    "board_transport",
    "wait_for_transport_stop",
    "leave_transport",
    "transports",
    "enter_portal",
    "mailbox",
    "send_mail",
    "read_mail",
    "delete_mail",
    "take_mail_item",
    "open_auction",
    "list_auctions",
    "bid_auction",
)


def active_gossip(snapshot: dict) -> dict | None:
    dialog = snapshot.get("dialog")
    if not dialog or dialog.get("kind") != "gossip":
        return None
    guid = dialog.get("guid")
    if type(guid) is not int:
        return None
    source = visible(snapshot, f"0x{guid:016X}", alive=True)
    return dialog if source and source["distance"] <= 6 else None


def gossip_options(dialog: dict | None) -> list[dict]:
    return [
        {"id": row["id"], "name": (row.get("message") or "").strip()}
        for row in (dialog or {}).get("options", ())
    ]


class ScenarioSkills(ProfessionSkills):
    def __init__(self, sightings, player, skills, counterpart):
        super().__init__(sightings)
        self.player = player
        self.skills = frozenset(skills)
        self.manual_result = None
        self.manual_entries_read = {}
        self.manual_matches = []
        self.counterpart = counterpart
        self.death_sites = lambda: ()
        self.observe_reclaim = lambda snapshot: None
        self._ghost_threats = {}
        self._ghost_cursor = 0
        self.mailbox = None
        self.inbox = []
        self.letter = None
        self.auctioneer = None
        self.auctions = []

    async def _near(self, ctx, flag=None):
        units = (
            unit for unit in ctx.snapshot(radius=RADIUS)["nearby"] if not flag or unit.get(flag)
        )
        targets = service_matches(units, ctx.inputs["target"])
        if not targets:
            return None, SkillResult("needs_replan", "requested service target is not visible")
        if len(targets) != 1:
            return None, SkillResult("needs_replan", "service target is ambiguous; use its GUID")
        unit = targets[0]
        moved = await self._approach(ctx, unit)
        return int(unit["guid"], 16), moved

    async def sell(self, ctx):
        items = ctx.snapshot()["inventory"]
        requested = ctx.inputs["item"]
        exact_stack = isinstance(requested, str) and requested.strip().lower().startswith("0x")
        try:
            number = (
                resolve_id(requested, field="stack", hexadecimal=True)
                if exact_stack
                else numeric_reference(requested)
            )
        except ValueError:
            return SkillResult("needs_replan", "invalid item stack GUID")
        item = next((row for row in items if int(row["guid"], 16) == number), None)
        if exact_stack and item is None:
            return SkillResult("needs_replan", "item stack no longer carried")
        if item is None:
            item = carried_item(items, requested)
            if item is None:
                return SkillResult("needs_replan", "carried item is missing or ambiguous")
            stacks = [row for row in items if row["entry"] == item["entry"]]
            if len(stacks) > 1:
                # Only interchangeable stacks. Never resolve different pieces
                # of equipment, charges or variants by incidental slot order.
                def properties(row):
                    return {k: v for k, v in row.items() if k not in {"guid", "count"}}

                if (
                    not any(row.get("count", 0) > 1 for row in stacks)
                    or item.get("inventory_type")
                    or item.get("max_durability")
                    or any(properties(row) != properties(item) for row in stacks)
                ):
                    return SkillResult(
                        "needs_replan", "multiple stacks match; use the item stack GUID"
                    )
                eligible = [row for row in stacks if row["count"] >= ctx.inputs["count"]]
                if not eligible:
                    return SkillResult("needs_replan", "requested count exceeds each single stack")
                item = min(eligible, key=lambda row: (row["count"], row["guid"]))
        vendor, move = await self._near(ctx, "is_vendor")
        if move.status != "done":
            return move
        return action_result(
            await ctx.action("sell_item", int(item["guid"], 16), vendor, ctx.inputs["count"]),
            "sold",
        )

    async def buy_back(self, ctx):
        vendor, move = await self._near(ctx, "is_vendor")
        if move.status != "done":
            return move
        try:
            result = await ctx.action("buyback_item", ctx.inputs["guid"], vendor)
        except ValueError as exc:
            return SkillResult("needs_replan", str(exc))
        return action_result(result, "bought_back")

    async def unequip(self, ctx):
        item = carried_item([row for row in ctx.snapshot()["equipment"] if row], ctx.inputs["item"])
        if item is None:
            return SkillResult("needs_replan", "requested item is not equipped")
        result = await ctx.action("unequip_item", int(item["guid"], 16))
        if result["result"] == "unequipped" and (slot_name := result.get("slot_name")):
            name = item.get("name") or f"item {item['entry']}"
            return SkillResult("done", f"Moved {name} from {slot_name} into bags")
        return action_result(result, "unequipped")

    async def learn_talent(self, ctx):
        return action_result(await ctx.action("learn_talent", ctx.inputs["talent"]), "learned")

    async def bind_home(self, ctx):
        guid, move = await self._near(ctx, "is_innkeeper")
        if move.status != "done":
            return move
        result = await ctx.action("bind_home", guid)
        if result["result"] == "bound":
            location = str(result.get("area") or "this inn").replace("_", " ").title()
            return SkillResult("done", f"Home bound in {location} with {ctx.inputs['target']}")
        return action_result(result, "bound")

    async def search_manual(self, ctx):
        self.manual_result = load_manual().search(ctx.inputs["query"], limit=4)
        self.manual_matches = self.manual_result["matches"]
        return SkillResult("done", "manual search returned entry IDs")

    async def read_manual(self, ctx):
        manual = load_manual()
        entry = ctx.inputs["entry"]
        result = manual.get(entry)
        if not result["found"]:
            matches = ranked_name_matches(entry, ((row["title"],) for row in self.manual_matches))
            if len(matches) == 1:
                result = manual.get(self.manual_matches[matches[0]]["id"])
            elif matches:
                return SkillResult("needs_replan", "manual title is ambiguous; use its entry ID")
        self.manual_result = result
        if not result["found"]:
            return SkillResult("needs_replan", "manual entry was not found")
        entry = result["entry"]
        self.manual_entries_read[entry["id"]] = entry.get("title")
        return SkillResult("done", f"read manual entry {entry['id']}")

    async def cancel_aura(self, ctx):
        return action_result(await ctx.action("cancel_aura", ctx.inputs["spell"]), "removed")

    async def release(self, ctx):
        return action_result(await ctx.action("release_spirit"), "sent")

    async def return_to_corpse(self, ctx):
        corpse = ctx.snapshot()["corpse"]
        if not corpse or not all(axis in corpse for axis in ("x", "y", "z")):
            return SkillResult("needs_replan", "no corpse position is observed")
        return action_result(
            await ctx.action("move_to", corpse["x"], corpse["y"], corpse["z"]), "arrived"
        )

    async def reclaim(self, ctx):
        result = await ctx.action("reclaim_corpse")
        if result["result"] == "delayed":
            return SkillResult(
                "needs_replan", f"corpse reclaim is available in {result['retry_after']} seconds"
            )
        return action_result(result, "resurrected")

    @staticmethod
    def spirit_healers(snapshot):
        return [
            unit
            for unit in snapshot["nearby"]
            if unit.get("position") and unit.get("npc_flags", 0) & UNIT_NPC_FLAG_SPIRITHEALER
        ]

    def release_graveyard(self, snapshot):
        # Use the teleport the player actually observed immediately after release.
        events = self.player.events(("spirit_released", "teleported", "resurrected"))
        release = None
        for event in reversed(events):
            if event["kind"] == "resurrected":
                break
            if event["kind"] == "spirit_released":
                release = event
                break
        if release is None:
            return None
        return next(
            (
                event["position"]
                for event in events
                if event["kind"] == "teleported"
                and 0 <= event["t"] - release["t"] <= 5
                and event["map"] == snapshot["character"]["map_id"]
            ),
            None,
        )

    async def spirit_heal(self, ctx):
        snapshot = ctx.snapshot(radius=RADIUS)
        if not snapshot["character"].get("ghost"):
            return SkillResult("needs_replan", "Release as a ghost to use a Spirit Healer.")
        healers = self.spirit_healers(snapshot)
        if not healers and (graveyard := self.release_graveyard(snapshot)):
            moved = await ctx.action("move_to", *coordinates(graveyard))
            if moved["result"] not in {"arrived", "partial"}:
                return action_result(moved, "arrived")
            healers = self.spirit_healers(ctx.snapshot(radius=RADIUS))
        healer = min(healers, key=lambda row: row["distance"], default=None)
        if healer is None:
            return SkillResult(
                "needs_replan", "No Spirit Healer is visible at the observed graveyard."
            )
        approached = await self._approach(ctx, healer)
        if approached.status != "done":
            return approached
        return action_result(
            await ctx.action("spirit_heal", int(healer["guid"], 16)), "resurrected"
        )

    def _reclaim_threats(self, snapshot, corpse):
        # Walking away from the corpse can hide a nearby mob from the ghost.
        # Keep its last observed position briefly and update by exact identity.
        origin = coordinates(corpse)
        now = time.monotonic()
        # Include contacts seen while moving or waiting for the server timer.
        # Re-reading an old sighting must not renew its age.
        events = getattr(self.player, "events", None)
        wall = time.time()
        seen = (
            events(("appeared",), since=wall - 240, after=self._ghost_cursor)
            if events and snapshot.get("event_sequence")
            else ()
        )
        self._ghost_cursor = snapshot.get("event_sequence", self._ghost_cursor)
        for unit in (*seen, *snapshot.get("nearby", ())):
            if unit.get("map_id", corpse.get("map")) != corpse.get("map"):
                continue
            if unit.get("type") != "creature" or not unit.get("position"):
                continue
            point = coordinates(unit["position"])
            key = (corpse.get("map"), unit.get("guid") or point)
            if not unit.get("alive") or unit.get("static_faction_reaction") != "hostile":
                self._ghost_threats.pop(key, None)
            else:
                radius = SKULL_CLEARANCE if unit.get("skull") else CORPSE_THREAT_RADIUS
                stamp = now - max(0, wall - unit.get("t", wall))
                self._ghost_threats[key] = (stamp, point, radius)
        self._ghost_threats = {
            key: (stamp, point, radius)
            for key, (stamp, point, radius) in self._ghost_threats.items()
            if key[0] == corpse.get("map")
            and now - stamp <= 240
            and math.dist(origin[:2], point[:2]) <= CORPSE_RECLAIM_SAFE_RANGE + radius
        }
        return [(p, radius) for t, p, radius in self._ghost_threats.values() if now - t <= 60]

    def _reclaim_underwater(self, snapshot, point):
        check = getattr(self.player, "unsafe_water_position", None)
        return check is not None and check(snapshot["character"]["map_id"], point)

    async def _dry_reclaim_position(self, ctx, snapshot, corpse):
        center = coordinates(corpse)
        map_id = snapshot["character"]["map_id"]
        candidates = self.player.dry_shore_points(map_id, center, CORPSE_RECLAIM_SAFE_RANGE)
        threats = self._reclaim_threats(snapshot, corpse)
        position = snapshot["character"].get("position")
        current = coordinates(position) if position else center
        candidates.sort(
            key=lambda point: (
                sum(math.dist(point[:2], enemy[:2]) < radius for enemy, radius in threats),
                math.dist(point, current),
            )
        )
        for candidate in candidates[:8]:
            try:
                ground = await ctx.action("project_walkable", *candidate, search=(3, 3, 5))
                if (
                    ground is not None
                    and math.dist(ground, center) <= CORPSE_RECLAIM_SAFE_RANGE
                    and not self.player.unsafe_water_position(map_id, ground)
                    and await ctx.action("can_route_to", ground)
                ):
                    return ground
            except NavigationError:
                return None
        return None

    async def _safer_reclaim_position(self, ctx, snapshot, corpse):
        position = snapshot["character"].get("position")
        if not position:
            return None
        origin = coordinates(corpse)
        current = coordinates(position)
        threats = self._reclaim_threats(snapshot, corpse)
        # Ghosts can lose sight of the creatures that killed them.
        sites = [
            d
            for d in self.death_sites()
            if d["map"] == corpse["map"] and math.dist((d["x"], d["y"]), origin[:2]) <= 50
        ]
        history = [(d["x"], d["y"]) for d in sites] if len(sites) >= 2 else []
        # The reclaim timer can last two minutes. The last living view is
        # still useful then, but an old contact cannot veto a resurrection.
        hints = [(p[:2], r) for _, p, r in self._ghost_threats.values()]
        hints.extend((site, CORPSE_THREAT_RADIUS) for site in history)
        if not hints:
            return None

        def risk(point):
            # Prioritize clearing present threats, then maximize the minimum
            # separation from recently observed patrols and fatal positions.
            live = [math.dist(point[:2], t[:2]) - r for t, r in threats]
            prior = [math.dist(point[:2], site) - r for site, r in hints]
            exposed = sum(d < 0 for d in live)
            return exposed, -min(live if exposed else prior)

        current_risk = risk(current)
        if current_risk[1] <= 0:
            return None
        candidates = [
            (origin[0] + radius * math.cos(angle), origin[1] + radius * math.sin(angle), origin[2])
            for radius in (22, 32)
            for angle in (turn * math.pi / 8 for turn in range(16))
        ]
        best = None
        best_risk = current_risk
        for candidate in sorted(candidates, key=risk)[:8]:
            ground = await ctx.action("project_walkable", *candidate, search=(3, 3, 6))
            if ground is None or math.dist(ground, origin) > CORPSE_RECLAIM_SAFE_RANGE:
                continue
            if self._reclaim_underwater(snapshot, ground):
                continue
            ground_risk = risk(ground)
            # Avoid moving for a negligible difference in clearance.
            if ground_risk >= best_risk or (
                ground_risk[0] == current_risk[0] and ground_risk[1] > current_risk[1] - 4
            ):
                continue
            if await ctx.action("can_route_to", ground):
                best, best_risk = ground, ground_risk
                if best_risk[0] == 0:
                    break
        return best

    async def release_as_ghost(self, ctx):
        snapshot = ctx.snapshot()
        if snapshot["character"]["alive"] or snapshot["character"]["ghost"]:
            return SkillResult("done")
        released = await self.release(ctx)
        if released.status != "done":
            return released
        for _ in range(20):
            snapshot = ctx.snapshot()
            if snapshot["character"]["ghost"] or snapshot["character"]["alive"]:
                return SkillResult("done")
            await asyncio.sleep(0.25)
        return SkillResult("needs_replan", "spirit release was not confirmed")

    async def recover_and_hearth(self, ctx):
        before = ctx.snapshot()
        travel = before.get("home_travel") or {}
        if (
            not before["character"].get("ghost")
            or not travel.get("destination")
            or travel.get("cooldown_ms") != 0
        ):
            return SkillResult(
                "needs_replan", "A ghost with a ready Hearthstone and known bind is required."
            )
        # A patrol can close a safe window while the player is moving. Re-evaluate
        # before giving up the escape, without fitting a death to an untried cast.
        for attempt in range(7):
            recovery = await self.recover_corpse(ctx, require_clear=True)
            if recovery.status == "done":
                break
            if recovery.reason != CORPSE_DANGER or attempt == 6:
                return recovery
            await asyncio.sleep(6)
        fresh = ctx.snapshot()
        char = fresh["character"]
        # The new life can end during the cast, before the outer loop polls.
        self.observe_reclaim(fresh)
        if not char.get("alive") or char.get("in_combat"):
            return SkillResult("needs_replan", "Reassess safety before casting Hearthstone.")
        item = carried_item(fresh["inventory"], HEARTHSTONE_ITEM)
        if not item or not (fresh.get("home_travel") or {}).get("call"):
            return SkillResult("needs_replan", "Hearthstone is no longer available.")
        result = await ctx.action("use_item", int(item["guid"], 16), None)
        if result.get("result") not in {"started", "launched"}:
            return action_result(result, "started")
        return action_result(
            await ctx.action("wait_for_hearthstone", fresh["event_sequence"]), "arrived"
        )

    async def recover_corpse(self, ctx, *, require_clear=False):
        release = await self.release_as_ghost(ctx)
        if release.status != "done":
            return release
        snapshot = ctx.snapshot()
        if snapshot["character"]["alive"]:
            return SkillResult("done", "character is alive")

        for _ in range(20):
            corpse = snapshot.get("corpse")
            if corpse and corpse.get("result") == "found":
                break
            if snapshot["character"]["alive"]:
                return SkillResult("done", "character is alive")
            await asyncio.sleep(0.25)
            snapshot = ctx.snapshot()
        else:
            return SkillResult("needs_replan", "server did not provide a corpse marker")
        if corpse.get("map") != snapshot["character"]["map_id"]:
            return SkillResult("needs_replan", "corpse marker is on a different map")
        within_range = corpse.get("distance_yards", math.inf) <= CORPSE_RECLAIM_SAFE_RANGE
        position = snapshot["character"].get("position")
        underwater = position and self._reclaim_underwater(snapshot, coordinates(position))
        if underwater or (
            not within_range and self._reclaim_underwater(snapshot, coordinates(corpse))
        ):
            shore = await self._dry_reclaim_position(ctx, snapshot, corpse)
            if shore is None:
                return SkillResult("needs_replan", CORPSE_WATER_DANGER)
            moved = await ctx.action("move_to", *shore)
            snapshot = ctx.snapshot()
            corpse = snapshot.get("corpse") or {}
            position = snapshot["character"].get("position")
            if (
                moved["result"] not in {"arrived", "partial"}
                or corpse.get("map") != snapshot["character"]["map_id"]
                or corpse.get("distance_yards", math.inf) > CORPSE_RECLAIM_SAFE_RANGE
                or not position
                or self._reclaim_underwater(snapshot, coordinates(position))
            ):
                return SkillResult("needs_replan", CORPSE_WATER_DANGER)
            ctx.log("Reached shore within corpse reclaim range.")
        elif not within_range:
            moved = await self.return_to_corpse(ctx)
            snapshot = ctx.snapshot()
            corpse = snapshot.get("corpse") or {}
            if corpse.get("distance_yards", math.inf) > CORPSE_RECLAIM_SAFE_RANGE:
                return SkillResult("needs_replan", f"could not reach corpse: {moved.reason}")
        # Only wait after a reclaim was chosen. Recheck location, threats
        # and the server marker after the timer, before deciding where to rez.
        delay = corpse.get("reclaim_in_seconds", 0)
        if delay > 0:
            await asyncio.sleep(min(delay, 120))
            snapshot = ctx.snapshot()
            if snapshot["character"].get("alive"):
                return SkillResult("done", "character is alive")
            if (snapshot.get("corpse") or {}).get("result") != "found" or (
                snapshot["corpse"].get("map") != snapshot["character"]["map_id"]
                or coordinates(snapshot["corpse"]) != coordinates(corpse)
                or snapshot["corpse"].get("distance_yards", math.inf) > CORPSE_RECLAIM_SAFE_RANGE
            ):
                return SkillResult("needs_replan", "Corpse marker changed during reclaim delay.")
            corpse = snapshot["corpse"]
        for _ in range(4):
            point = await self._safer_reclaim_position(ctx, snapshot, corpse)
            if not point:
                break
            moved = await ctx.action("move_to", *point)
            snapshot = ctx.snapshot()
            corpse = snapshot.get("corpse") or {}
            if (
                moved["result"] not in {"arrived", "partial"}
                or corpse.get("map") != snapshot["character"]["map_id"]
                or corpse.get("distance_yards", math.inf) > CORPSE_RECLAIM_SAFE_RANGE
            ):
                return SkillResult("needs_replan", "Could not reach the safer reclaim position.")
            ctx.log("Moved away from observed hostiles before reclaiming the corpse.")
            if not require_clear:
                break
        if (
            require_clear
            and (position := snapshot["character"].get("position"))
            and any(
                math.dist(coordinates(position)[:2], threat[:2]) < radius
                for threat, radius in self._reclaim_threats(snapshot, corpse)
            )
        ):
            return SkillResult("needs_replan", CORPSE_DANGER)
        return await self.reclaim(ctx)

    async def say(self, ctx):
        await ctx.action("say", ctx.inputs["message"])
        return SkillResult("done", "spoke locally")

    async def join_party(self, ctx):
        return action_result(await ctx.action("accept_invite"), "joined")

    async def engage(self, ctx):
        snapshot = ctx.snapshot(radius=RADIUS)
        target = combat_target(snapshot, ctx.inputs["target"])
        if target is None:
            return SkillResult("needs_replan", "living engage target is not visible")
        if blocker := combat_target_blocker(target):
            return SkillResult(
                "needs_replan", f"{target.get('name') or target['guid']} is {blocker}."
            )
        moved = await self._approach(ctx, target, distance=3)
        if moved.status != "done":
            return moved
        guid = int(target["guid"], 16)
        await ctx.action("face", guid)
        result = await ctx.action("attack", guid)
        if result["result"] == "started":
            return SkillResult(
                "done", f"Started melee combat with {target.get('name') or target['guid']}"
            )
        return action_result(result, "started")

    async def choose_dialog_option(self, ctx):
        dialog = active_gossip(ctx.snapshot())
        if dialog is None:
            return SkillResult("needs_replan", "talk to a nearby NPC to open a conversation first")
        option = observed_reference(gossip_options(dialog), ctx.inputs["option"], key="id")
        if option is None:
            return SkillResult(
                "needs_replan", "option is missing or ambiguous in the open conversation"
            )
        result = await ctx.action("choose_dialog_option", dialog["guid"], option["id"])
        if result.get("kind") in {"trainer_list", "vendor_stock"}:
            unit = visible(ctx.snapshot(), f"0x{dialog['guid']:016X}", alive=True)
            if result["kind"] == "trainer_list":
                if unit:
                    self._remember_trainer(ctx, unit, result)
                return SkillResult("done", "Trainer offers opened")
            if unit:
                self._remember_vendor(ctx, unit, result)
            return SkillResult("done", "Vendor stock opened")
        if directions := result.get("directions"):
            names = ", ".join(pin["name"] for pin in directions if pin.get("name"))
            return SkillResult("done", f"Learned directions from the NPC: {names or 'map pin'}")
        return action_result(result, "opened")

    async def read_object(self, ctx):
        guid, move = await self._near(ctx)
        if move.status != "done":
            return move
        return action_result(await ctx.action("read_object", guid), "opened")

    async def open_flight_map(self, ctx):
        guid, move = await self._near(ctx, "is_flightmaster")
        if move.status != "done":
            return move
        result = await ctx.action("flight_map", guid)
        if "current_node" in result:
            count = len(result["destinations"])
            if not count:
                return SkillResult(
                    "done",
                    "Flight map opened with no known destinations. Reach another flight master "
                    "overland to discover a destination.",
                )
            return SkillResult("done", f"Flight map opened with {count} known destinations")
        return action_result(result, "opened")

    async def fly(self, ctx):
        flight = self._active_flight(ctx.snapshot(radius=RADIUS))
        destination = observed_reference(
            (flight or {}).get("destinations", ()),
            ctx.inputs["node"],
            key="node",
        )
        if not destination:
            return SkillResult("needs_replan", "destination is not on the current flight map")
        result = await ctx.action("fly_to", flight["guid"], destination["node"])
        return action_result(result, "arrived")

    async def _observe_transport(self, ctx):
        target = ctx.inputs["target"].strip().casefold()
        transports = await ctx.action("transports")
        ident = numeric_reference(target)
        exact = next(
            (
                row
                for row in transports
                if row["transport"].casefold() == target
                or (ident is not None and int(row["transport"], 16) == ident)
            ),
            None,
        )
        if exact:
            return exact
        choices = ranked_name_matches(target, ((row["name"],) for row in transports))
        matches = {transports[index]["transport"]: transports[index] for index in choices}
        if len(matches) > 1:
            local = self._local_transports(ctx.snapshot(), matches.values())
            if len(local) == 1:
                return matches[local[0]["transport"]]
        return next(iter(matches.values())) if len(matches) == 1 else None

    async def board(self, ctx):
        row = await self._observe_transport(ctx)
        if not row:
            return SkillResult(
                "needs_replan",
                "transport is missing or ambiguous; use an observed GUID",
            )
        stop = row.get("next_local_stop")
        position = ctx.snapshot()["character"].get("position")
        if stop and position:
            dock = coordinates(stop["position"])
            if math.dist(coordinates(position), dock) > TRANSPORT_PASSENGER_RANGE:
                x, y, z = dock[0], dock[1], dock[2] + 6
                if row.get("transport_type") == "elevator":
                    # These vehicles' path origins can sit above the platform floor.
                    # Use the near side of the stop on the player's current floor.
                    dx, dy = position["x"] - x, position["y"] - y
                    offset = 8.0 / max(8.0, math.hypot(dx, dy))
                    x, y, z = x + offset * dx, y + offset * dy, position["z"]
                point = await ctx.action("project_walkable", x, y, z, search=(20.0, 20.0, 15.0))
                if point is None or math.dist(point, dock) > TRANSPORT_PASSENGER_RANGE:
                    return SkillResult("needs_replan", "no walkable point near the observed dock")
                moved = await ctx.action("move_to", *point, max_yards=350.0)
                if moved.get("stopped") == "step_limit":
                    return SkillResult("progress", f"Approaching the dock for {row['name']}")
                if moved["result"] != "arrived":
                    return action_result(moved, "arrived")
        return action_result(
            await ctx.action("board_transport", int(row["transport"], 16)), "boarded"
        )

    async def wait_for_transport(self, ctx):
        target = ctx.inputs["target"]
        snapshot = ctx.snapshot()
        ride = snapshot.get("transport")
        if ride:
            if target.casefold() not in {ride["name"].casefold(), ride["transport"].casefold()}:
                return SkillResult("needs_replan", f"You are currently riding {ride['name']}")
            result = await ctx.action(
                "wait_for_transport_stop",
                ride["transport"],
                after_node=ride.get("last_stop_node"),
                timeout=30.0,
            )
        else:
            selector = target.strip().casefold()
            is_pin = any(
                (pin.get("name") or "").casefold() == selector
                for pin in learned_directions(snapshot)
            )
            has_service = any(
                (row.get("name") or "").casefold() == selector
                for row in snapshot.get("transports", ())
            )
            if is_pin and not has_service:
                nearby = self._local_transports(snapshot, snapshot.get("transports", ()))
                names = list(dict.fromkeys(row["name"] for row in nearby if row.get("name")))[:4]
                reason = f"{target} is a map pin."
                if names:
                    reason += f" Nearby scheduled vehicles: {', '.join(names)}."
                else:
                    reason += " Check nearby portals or look for a vessel."
                return SkillResult("needs_replan", reason)
            result = await ctx.action(
                "wait_for_transport_stop",
                target,
                map_id=snapshot["character"]["map_id"],
                max_distance=TRANSPORT_DOCK_VIEW_YARDS,
                timeout=30.0,
            )
        if result["result"] == "stopped":
            name = result.get("name") or target
            if ride:
                return SkillResult("done", f"You are aboard {name} at a new stop")
            return SkillResult("done", f"{name} is docked. Use board to approach and board it.")
        if result.get("reason") in {"timeout", "no_transports"}:
            destination = "its next stop" if ride else "this map"
            return SkillResult("progress", f"Still waiting for {target} to reach {destination}")
        return action_result(result, "stopped")

    @staticmethod
    def _disembark_blocker(ride):
        if ride is None:
            return "Disembark becomes available after boarding and riding to a different stop."
        if not ride["stopped"] or ride.get("boarded_at_node") == ride["node_index"]:
            return "Wait for the transport to reach a different stop."
        return None

    def unavailable_actions(self, snapshot):
        ride = snapshot.get("transport")
        unavailable = {}
        character = snapshot.get("character") or {}
        if "recover_corpse" in self.skills and character.get("alive"):
            unavailable["recover_corpse"] = "Corpse recovery is available after death."
        if ride:
            ground_skills = ("travel", "goto", "scout", "search", "follow_road", "enter_portal")
            hint = "Wait for the next stop and disembark before using ground navigation."
            unavailable.update(dict.fromkeys(ground_skills, hint))
        if "disembark" in self.skills and (reason := self._disembark_blocker(ride)):
            unavailable["disembark"] = reason
        if "join_party" in self.skills and not (snapshot.get("party") or {}).get("invitation"):
            unavailable["join_party"] = "No pending party invitation is observed."
        if "sell" in self.skills and (
            not snapshot.get("inventory") or not self._visible_service(snapshot, "is_vendor")
        ):
            unavailable["sell"] = "Selling requires a carried item and a visible vendor."
        return unavailable

    async def disembark(self, ctx):
        ride = ctx.snapshot().get("transport")
        if reason := self._disembark_blocker(ride):
            return SkillResult("needs_replan", reason)
        pier = None
        if ride and ride["stopped"] and ride.get("transport_type") == "ship":
            deck = coordinates(ride["position"])
            point = await ctx.action("project_walkable", *deck, search=(30.0, 30.0, 3.0))
            if point is not None and 2 < math.dist(deck, point) <= 30:
                pier = point
        result = await ctx.action("leave_transport")
        if result["result"] != "left":
            return action_result(result, "left")
        if pier is not None:
            # Deck tiles are outside the terrain mesh. Step off at deck height
            # to the nearby known pier, then use ground navigation from there.
            moved = await ctx.action("move_to", *pier, pathfind=False)
            if moved["result"] != "arrived":
                return action_result(moved, "arrived")
        place = result.get("location") or {}
        dock = place.get("subzone") or place.get("zone")
        name = result.get("name") or "the transport"
        arrival = f" at {dock}" if dock else ""
        return SkillResult("done", f"Disembarked from {name}{arrival}")

    async def observe_transports(self, ctx):
        rows = await ctx.action("transports")
        local = self._local_transports(ctx.snapshot(), rows)
        labels = ", ".join(row["name"] or row["transport"] for row in local[:4])
        return SkillResult(
            "done",
            f"Nearby scheduled transports: {labels}" if local else "No local stops observed",
        )

    async def enter_portal(self, ctx):
        trigger = next(
            (
                row
                for row in self.player.nearby_portals(PORTAL_APPROACH_RADIUS)
                if row["trigger"] == ctx.inputs["trigger"]
            ),
            None,
        )
        if trigger is None:
            return SkillResult("needs_replan", "portal trigger is not nearby")
        if not trigger["inside"]:
            pos = trigger["position"]
            moved = await ctx.action("move_to", pos["x"], pos["y"], pos["z"])
            character = ctx.snapshot().get("character") or {}
            if character.get("map_id") not in (None, trigger["map_id"]):
                return SkillResult("done", "walked through portal")
            if moved["result"] != "arrived":
                return action_result(moved, "arrived")
        result = await ctx.action("enter_portal", trigger["trigger"])
        return action_result(result, "traversed")

    async def open_mail(self, ctx):
        guid, move = await self._near(ctx)
        if move.status != "done":
            return move
        result = await ctx.action("mailbox", guid)
        if result["result"] == "opened":
            self.mailbox = guid
            self.inbox = result["mails"]
            return SkillResult("done", f"Mailbox opened. {len(self.inbox)} letters observed.")
        return action_result(result, "opened")

    async def send_letter(self, ctx):
        if self.mailbox is None:
            return SkillResult("needs_replan", "open a nearby mailbox first")
        recipient = ctx.inputs["recipient"]
        if self.counterpart is None or recipient.casefold() != self.counterpart[0].casefold():
            return SkillResult("needs_replan", "recipient is outside this exchange")
        result = await ctx.action(
            "send_mail",
            self.mailbox,
            recipient,
            ctx.inputs["subject"],
            ctx.inputs["body"],
        )
        if result["result"] == "sent":
            return SkillResult("done", f"Sent {ctx.inputs['subject']!r} to {recipient}")
        return action_result(result, "sent")

    async def read_letter(self, ctx):
        result = await ctx.action("read_mail", ctx.inputs["mail"])
        if result["result"] == "read":
            self.letter = result
        return action_result(result, "read")

    async def delete_letter(self, ctx):
        result = await ctx.action("delete_mail", ctx.inputs["mail"])
        if result["result"] == "done":
            self.inbox = [row for row in self.inbox if row["id"] != ctx.inputs["mail"]]
        return action_result(result, "done")

    async def collect_attachment(self, ctx):
        mail = ctx.inputs["mail"]
        result = await ctx.action("take_mail_item", mail)
        if result["result"] == "done":
            for letter in self.inbox:
                if letter["id"] == mail:
                    letter["item"] = 0
                    letter["item_stack_size"] = 0
        return action_result(result, "done")

    async def find_auction(self, ctx):
        guid, move = await self._near(ctx, "is_auctioneer")
        if move.status != "done":
            return move
        opened = await ctx.action("open_auction", guid)
        if opened["result"] != "opened":
            return action_result(opened, "opened")
        name = ctx.inputs["name"].strip()
        if self.counterpart:
            seller = self.counterpart[0]
            for prefix in (f"{seller}'s ", f"{seller}’s "):
                if name.casefold().startswith(prefix.casefold()):
                    name = name[len(prefix) :].strip()
                    break
        result = await ctx.action("list_auctions", guid, name)
        if result["result"] != "found":
            return action_result(result, "found")
        self.auctioneer = guid
        self.auctions = [
            row
            for row in result["auctions"]
            if self.counterpart and row["owner"] == self.counterpart[1]
        ]
        if not self.auctions:
            return SkillResult("needs_replan", f"No matching listings for {name!r} from the seller")
        return SkillResult("done", f"Found {len(self.auctions)} matching listings for {name!r}")

    async def bid(self, ctx):
        return await self._make_offer(ctx, ctx.inputs["price"])

    async def opening_bid(self, ctx):
        return await self._make_offer(ctx, listed_price="starting_bid")

    async def buyout(self, ctx):
        return await self._make_offer(ctx, listed_price="buyout")

    async def _make_offer(self, ctx, price=None, *, listed_price=None):
        auction = next(
            (row for row in self.auctions if row["auction_id"] == ctx.inputs["auction"]), None
        )
        if not auction or not self.counterpart or auction["owner"] != self.counterpart[1]:
            return SkillResult("needs_replan", "auction is outside this exchange")
        if listed_price == "starting_bid" and auction.get("current_bid"):
            return SkillResult("needs_replan", "auction already has a confirmed bid")
        if listed_price:
            price = auction.get(listed_price)
            if not price:
                return SkillResult("needs_replan", "auction does not show the requested price")
        result = await ctx.action("bid_auction", self.auctioneer, auction["auction_id"], price)
        if result["result"] == "bought_out":
            self.auctions = [row for row in self.auctions if row is not auction]
            return SkillResult("done", f"Bought out {auction['name']} for {price} copper")
        if result["result"] == "bid_placed":
            auction["current_bid"] = result["price"]
            auction["highest_bidder"] = ctx.snapshot()["character"]["guid"]
            auction.pop("next_bid", None)
            return SkillResult("done", f"Bid {price} copper on {auction['name']}")
        if result.get("reason") == "not_enough_money" and "minimum_balance" in result:
            return SkillResult(
                "needs_replan",
                f"Offer requires {result['minimum_balance']} copper on hand. "
                f"You have {result['money']} copper.",
            )
        return action_result(result, "bid_placed")

    @staticmethod
    def _visible_service(snapshot, flag):
        return [unit for unit in snapshot.get("nearby", ()) if unit.get(flag) and unit.get("name")]

    def _active_flight(self, snapshot):
        flight = snapshot.get("flight")
        if flight and any(
            unit.get("guid") == flight.get("flightmaster") and unit["distance"] <= 5
            for unit in self._visible_service(snapshot, "is_flightmaster")
        ):
            return flight
        return None

    @staticmethod
    def _visible_mailboxes(snapshot):
        return [
            unit
            for unit in snapshot.get("nearby", ())
            if unit.get("gameobject_type") == MAILBOX and unit.get("name")
        ]

    @staticmethod
    def _local_transports(snapshot, transports):
        character = snapshot.get("character") or {}
        position = character.get("position")
        if not position:
            return []
        local = []
        for row in transports:
            stop = row.get("next_local_stop")
            if not stop or stop["map_id"] != character.get("map_id"):
                continue
            yards = math.dist(coordinates(position), coordinates(stop["position"]))
            if yards > TRANSPORT_DOCK_VIEW_YARDS:
                continue
            local.append(
                {
                    "transport": row["transport"],
                    "name": row["name"],
                    "dock_distance_yards": round(yards, 1),
                    "local_stop": stop,
                }
            )
        return sorted(local, key=lambda row: row["dock_distance_yards"])

    def observed_inputs(self, snapshot):
        inputs = {}
        if vendors := self.skills & {"open_vendor", "buy"}:
            known = self.vendor_inputs(snapshot)
            inputs.update((name, known[name]) for name in vendors)
        if trainers := self.skills & {"open_trainer", "train"}:
            known = super().observed_inputs(snapshot)
            inputs.update((name, known[name]) for name in trainers)
        if "buy_back" in self.skills:
            stacks = [{**row, "id": int(row["guid"], 16)} for row in snapshot["buyback"]]
            inputs["buy_back"] = (
                "guid",
                [*(row["guid"] for row in stacks), *reference_options(stacks, key="id")],
            )
        if self.skills & {"open_flight_map", "fly"}:
            flight = self._active_flight(snapshot) or {}
            if "open_flight_map" in self.skills:
                active_npc = flight.get("flightmaster")
                targets = service_options(
                    self._visible_service(snapshot, "is_flightmaster"),
                    lambda unit: unit.get("guid") != active_npc or not flight,
                )
                inputs["open_flight_map"] = ("target", targets)
            if "fly" in self.skills:
                nodes = reference_options(flight.get("destinations", ()), key="node")
                inputs["fly"] = ("node", nodes)
        if "find_auction" in self.skills:
            units = self._visible_service(snapshot, "is_auctioneer")
            inputs["find_auction"] = ("target", service_options(units))
        if "bid" in self.skills:
            inputs["bid"] = ("auction", [row["auction_id"] for row in self.auctions])
        if "opening_bid" in self.skills:
            inputs["opening_bid"] = (
                "auction",
                [row["auction_id"] for row in self.auctions if not row.get("current_bid")],
            )
        if "buyout" in self.skills:
            inputs["buyout"] = (
                "auction",
                [row["auction_id"] for row in self.auctions if row.get("buyout")],
            )
        if "board" in self.skills:
            transports = () if snapshot.get("transport") else snapshot.get("transports", ())
            local = self._local_transports(snapshot, transports)[:8]
            targets = [key for row in local for key in (row["name"], row["transport"]) if key]
            inputs["board"] = ("target", list(dict.fromkeys(targets)))
        if "unequip" in self.skills:
            items = [item for item in snapshot["equipment"] if item]
            inputs["unequip"] = ("item", reference_options(items, key="entry"))
        if "bind_home" in self.skills:
            home = snapshot.get("home") or {}
            innkeepers = self._visible_service(snapshot, "is_innkeeper")
            binder = home.get("binder")
            targets = service_options(innkeepers, lambda unit: unit["guid"] != binder)
            inputs["bind_home"] = ("target", targets)
        if "open_mail" in self.skills:
            boxes = self._visible_mailboxes(snapshot)
            inputs["open_mail"] = ("target", service_options(boxes))
        for skill in self.skills & {"read_letter", "delete_letter"}:
            inputs[skill] = ("mail", [row["id"] for row in self.inbox])
        if "collect_attachment" in self.skills:
            inputs["collect_attachment"] = (
                "mail",
                [row["id"] for row in self.inbox if row.get("item")],
            )
        if "enter_portal" in self.skills:
            portals = self.player.nearby_portals(PORTAL_APPROACH_RADIUS)
            inputs["enter_portal"] = ("trigger", [portal["trigger"] for portal in portals])
        return inputs

    def benchmark_observations(self, snapshot):
        facts = {}
        if self.skills & {"follow_road", "board", "bind_home"}:
            innkeepers = self._visible_service(snapshot, "is_innkeeper")
            if innkeepers:
                facts["visible_innkeepers"] = [
                    {"name": unit["name"], "distance": unit["distance"]} for unit in innkeepers[:6]
                ]
        if "open_vendor" in self.skills:
            vendors = self._visible_service(snapshot, "is_vendor")
            facts["visible_vendors"] = [
                {"name": unit["name"], "distance": unit["distance"]} for unit in vendors
            ][:8]
            fields = (
                "kind",
                "vendor",
                "entry",
                "item_name",
                "count",
                "money_received",
                "money_spent",
            )
            events = ("item_bought", "item_sold", "item_bought_back")
            facts["confirmed_vendor_activity"] = [
                {key: row[key] for key in fields if key in row}
                for row in self.player.events(events)[-6:]
            ]
            if self.vendor and any(unit["guid"] == self.vendor["guid"] for unit in vendors):
                facts["open_vendor"] = self.vendor["target"]
                facts["vendor_stock"] = self.vendor["items"][:16]
            if "buy_back" in self.skills:
                facts["buyback"] = snapshot["buyback"]
        if "open_trainer" in self.skills or self.trainer:
            facts["visible_trainers"] = [
                {"name": unit["name"], "distance": unit["distance"]}
                for unit in self._visible_service(snapshot, "is_trainer")
            ][:8]
            facts["trainer_offers"] = [
                row for row in (self.trainer or {}).get("offers", ()) if row["state"] == "available"
            ][:12]
        if "unequip" in self.skills:
            facts["equipped"] = [
                {key: row[key] for key in ("entry", "name", "slot_name", "guid")}
                for row in snapshot["equipment"]
                if row
            ]
            names = {item["guid"]: item.get("name") for item in snapshot["inventory"]}
            changes = {}
            for row in self.player.events(("item_unequipped", "item_equipped")):
                guid = row["item"]
                change = changes.setdefault(
                    guid,
                    {
                        "item": guid,
                        "name": names.get(guid),
                        "entry": row["entry"],
                        "unequipped_during_run": False,
                    },
                )
                change["unequipped_during_run"] |= row["kind"] == "item_unequipped"
                change["last_change"] = row["kind"]
                change["slot_name"] = row["slot_name"]
            facts["equipment_activity"] = list(changes.values())[:20]
        if "learn_talent" in self.skills:
            facts["talent_points"] = snapshot["talent_points"]
            facts["available_talents"] = [
                {key: row[key] for key in ("id", "name", "current_rank")}
                for branch in self.player.talents()["tabs"]
                for row in branch["talents"]
                if row["can_learn"]
            ][:24]
        if "bind_home" in self.skills:
            home = snapshot["home"]
            facts["home"] = home
            if home:
                character = snapshot["character"]
                position = character.get("position")
                if position and home.get("position") and home.get("map_id") == character["map_id"]:
                    yards = math.dist(coordinates(position), coordinates(home["position"]))
                    facts["home_distance_yards"] = round(yards, 1)
                binder = home.get("binder")
                for unit in self._visible_service(snapshot, "is_innkeeper"):
                    if unit["guid"] == binder:
                        facts["bound_innkeeper"] = unit["name"]
                        break
        if "cancel_aura" in self.skills:
            character = snapshot["character"]
            facts["current_auras"] = character.get("auras", [])
            changes, activity = [], {}
            for row in self.player.events(("aura_applied", "aura_refreshed", "aura_removed")):
                if row["guid"] != character["guid"]:
                    continue
                spell, name = row["aura"]["spell"], row["aura"].get("name")
                change = row["kind"].removeprefix("aura_")
                entry = activity.pop(spell, {"spell": spell, "name": name})
                entry[change] = entry.get(change, 0) + 1
                activity[spell] = entry
                changes.append({"kind": row["kind"], "spell": spell, "name": name})
            facts["aura_activity"] = list(activity.values())[-8:]
            facts["recent_aura_changes"] = changes[-8:]
        if "release" in self.skills:
            facts["corpse"] = snapshot["corpse"]
        if "join_party" in self.skills:
            facts["party"] = snapshot["party"]
            facts["local_chat"] = self.player.events(("chat",))[-5:]
        if "read_object" in self.skills:
            facts["readable"] = snapshot["readable"]
        if "follow_road" in self.skills:
            facts["road_headings"] = self._road_headings(snapshot)
        if "open_flight_map" in self.skills:
            facts["visible_flightmasters"] = [
                {"name": unit["name"], "distance": unit["distance"]}
                for unit in self._visible_service(snapshot, "is_flightmaster")
            ][:8]
            facts["flight_map"] = self._active_flight(snapshot)
            taxi = snapshot.get("travel", {}).get("taxi", {})
            facts["known_flight_nodes"] = [
                {"node": row["node"], "name": row["name"]} for row in taxi.get("nodes", ())[:12]
            ]
            facts["confirmed_flights"] = [
                {key: row[key] for key in ("from_node", "to_node", "cost")}
                for row in self.player.events(("flight_arrived",))[-6:]
            ]
        if "board" in self.skills:
            facts["transport_ride"] = snapshot["transport"]
            facts["transport_passenger_state"] = "aboard" if snapshot["transport"] else "ashore"
            events = (
                "transport_boarded",
                "transport_map_changed",
                "transport_stopped",
                "transport_left",
            )
            fields = (
                "kind",
                "name",
                "entry",
                "map_id",
                "from_map",
                "to_map",
                "node_index",
                "location",
            )
            observed_activity = self.player.events(events)
            facts["transport_activity"] = [
                {key: row[key] for key in fields if key in row} for row in observed_activity[-6:]
            ]
            for row in reversed(observed_activity):
                if row["kind"] == "transport_left":
                    facts["last_disembarkation"] = {
                        key: row[key] for key in ("name", "map_id", "location") if key in row
                    }
                    break
            local = self._local_transports(snapshot, snapshot["transports"])
            facts["observed_transports"] = local[:8]
        if "enter_portal" in self.skills:
            facts["nearby_portals"] = self.player.nearby_portals(PORTAL_APPROACH_RADIUS)[:8]
            facts["confirmed_portal_transfers"] = [
                {key: row[key] for key in ("trigger", "from_map", "to_map") if key in row}
                for row in self.player.events(("portal_traversed",))[-6:]
            ]
        if self.skills & {"send_letter", "read_letter", "delete_letter"}:
            deleted = [
                row["mail_id"]
                for row in self.player.events(("mail_changed",))
                if row.get("operation") == "delete_mail"
            ]
            facts["confirmed_mail"] = {
                "sent": [
                    {
                        "recipient": row["recipient"],
                        "subject": row["subject"],
                        "body": row["body"][:180],
                    }
                    for row in self.player.events(("mail_sent",))[-4:]
                ],
                "read": [
                    {"mail": row["mail_id"], "subject": row["subject"], "body": row["body"][:180]}
                    for row in self.player.events(("mail_read",))[-4:]
                ],
                "deleted": deleted[-8:],
            }
        if "open_mail" in self.skills:
            facts["visible_mailboxes"] = [
                {"name": unit["name"], "distance": unit["distance"]}
                for unit in self._visible_mailboxes(snapshot)
            ][:8]
            facts["mail_inbox"] = self.inbox[:8] if self.mailbox is not None else None
            facts["read_letter"] = self.letter
        if "find_auction" in self.skills:
            facts["visible_auctioneers"] = [
                {"name": unit["name"], "distance": unit["distance"]}
                for unit in self._visible_service(snapshot, "is_auctioneer")
            ][:8]
            facts["auctions"] = self.auctions[:8]
            facts["confirmed_auction_activity"] = [
                {key: row[key] for key in ("kind", "auction_id", "price", "money_spent")}
                for row in self.player.events(("auction_bid_placed", "auction_bought_out"))[-6:]
            ]
        if self.manual_entries_read:
            facts["manual_entries_read"] = [
                {"id": entry_id, "title": title}
                for entry_id, title in list(self.manual_entries_read.items())[-8:]
            ]
        if self.manual_result:
            facts["manual_result"] = self.manual_result
        return facts

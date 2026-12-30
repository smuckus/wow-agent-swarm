"""Client-observable effects, independent of a planner's description of success."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from wowswarm.client.items import EQUIPMENT_SLOT_NAMES

from .prediction import WINDOWS, fraction, power
from .spatial import EXPLORATION_HEADINGS, scout_endpoint

# Receipts for irreversible knowledge or work. Menu state and equipment identity
# are compared at the ends of a sequence instead of counting each toggle.
WORK = frozenset(
    {
        "quest_kill",
        "quest_item",
        "quest_complete",
        "quest_rewarded",
        "quest_accepted",
        "crafted",
        "spell_learned",
        "area_discovered",
    }
)


def _gear(state):
    return {row["guid"]: row for row in state.get("equipment", ()) if row and row.get("guid")}


def state_key(s):
    """Ignore version, clock, orientation and nearby NPC motion."""
    c = s["character"]
    inventory = sorted(
        (str(i.get("guid", i.get("entry"))), i.get("count")) for i in s.get("inventory", ())
    )
    gear = sorted(
        (key, row.get("slot_name"), row.get("durability")) for key, row in _gear(s).items()
    )
    quests = sorted(
        (str(k), tuple(v.get("counts", ())), v.get("complete"))
        for k, v in s.get("quest_log", {}).items()
    )
    return (
        tuple(c.get(k) for k in ("map_id", "level", "xp", "money", "health", "alive", "in_combat")),
        inventory,
        gear,
        quests,
        (s.get("storage_capacity") or {}).get("free_slots"),
    )


def effects(before, after, events):
    a, b = _gear(before), _gear(after)
    changes = [
        b[k]["durability"] - a[k]["durability"]
        for k in a.keys() & b.keys()
        if all(isinstance(x[k].get("durability"), int) for x in (a, b))
    ]
    fixed = sum(max(0, n) for n in changes)
    old, new = before.get("storage_capacity") or {}, after.get("storage_capacity") or {}
    a_money, b_money = (s["character"].get("money") for s in (before, after))
    # A sale converts an existing asset into cash. Preserve the money delta
    # while separating other earnings in the same observation window.
    proceeds = sum(e.get("money_received", 0) for e in events if e["kind"] == "item_sold")
    earned = a_money is not None and b_money is not None and b_money - a_money > proceeds
    result = {"work": int(bool(fixed or earned or any(e["kind"] in WORK for e in events)))}
    if proceeds:
        result["sale_proceeds"] = proceeds
    if "equipment" in before and "equipment" in after:
        result["durability_gain"] = fixed
        result["durability_loss"] = -sum(min(0, n) for n in changes)
    result["loot"] = int(any(e["kind"] == "item_received" for e in events))
    for name, key in (("health", "health"), ("power", power(before["character"]))):
        if name == "power" and key != power(after["character"]):
            continue
        start, end = (fraction(state["character"], key) for state in (before, after))
        if start is not None and end is not None:
            result[name + "_change"] = round(end - start, 4)
    if "free_slots" in old and "free_slots" in new:
        result["capacity_denied"] = int(
            any(
                e["kind"] == "action_failed"
                and e.get("reason") in ("inventory_full", "quest_failed_inventory_full")
                for e in events
            )
        )
        result["space_delta"] = new["free_slots"] - old["free_slots"]
    return result


def bearing_context(snapshot, args, model):
    """Compare the intended endpoint with places actually reached, including before restart."""
    char = snapshot["character"]
    pos = char.get("position")
    heading, yards = args.get("heading"), args.get("yards")
    if not pos or heading not in EXPLORATION_HEADINGS or not isinstance(yards, (int, float)):
        return {}, ()
    origin = tuple(pos[k] for k in "xyz")
    end = scout_endpoint(origin, heading, yards)
    map_id = char["map_id"]
    # Requested points use the current elevation. Compare horizontally on the
    # same floor, allowing the projection's vertical search tolerance on slopes.
    visited = (
        r.location
        for r in model.private.get("action:move_to", ())
        if r.outcomes.get("arrived") and len(r.location) == 4
    )
    gap = min(
        (
            math.dist(end[:2], p[1:3])
            for p in visited
            if p[0] == map_id and abs(p[3] - end[2]) <= 11
        ),
        default=0,
    )
    angle = math.radians(EXPLORATION_HEADINGS[heading])
    return dict(
        bearing_north=math.cos(angle),
        bearing_west=math.sin(angle),
        route_yards=yards,
        novel_yards=min(yards, gap),
    ), (map_id, *end)


def equip_context(args):
    item, slot = args.get("item"), args.get("slot")
    x = {}
    if isinstance(item, int):
        x["equip_entry"] = item
    if slot in EQUIPMENT_SLOT_NAMES:
        slot = EQUIPMENT_SLOT_NAMES.index(slot)
    if isinstance(slot, int):
        x["equip_slot"] = slot
    return x


def context(snapshot, action, args):
    """Natural units shared between candidate forecasts and actual dispatch."""
    c = snapshot["character"]
    x = {}
    if action.startswith("skill:"):
        if "quest_log" in snapshot:
            x["active_quests"] = len(snapshot["quest_log"])
        if "roads" in snapshot:
            x["nearby_road"] = int(bool((snapshot["roads"] or {}).get("nearest")))
        if args.get("heading") in EXPLORATION_HEADINGS and "yards" in args:
            angle = math.radians(EXPLORATION_HEADINGS[args["heading"]])
            x.update(
                bearing_north=math.cos(angle),
                bearing_west=math.sin(angle),
                route_yards=args["yards"],
            )
    if action in (
        "skill:repair",
        "skill:sell",
        "skill:buy",
        "skill:equip",
        "skill:discard",
        "skill:loot",
        "skill:turn_in",
        "skill:gather",
        "skill:craft",
    ):
        if c.get("money") is not None:
            x["copper"] = c["money"]
        space = (snapshot.get("storage_capacity") or {}).get("free_slots")
        if space is not None:
            x["free_slots"] = space
            x["bag_full"] = int(space == 0)
    if action == "skill:equip":
        x.update(equip_context(args))
        if "equipment" in snapshot:
            x["off_hand_occupied"] = int(
                any(row and row.get("slot_name") == "off_hand" for row in snapshot["equipment"])
            )
    if action in ("skill:sell", "skill:discard"):
        row = next(
            (i for i in snapshot.get("inventory", ()) if i.get("guid") == args.get("item")), None
        )
        if row:
            count = args.get("count") or row["count"]
            entry = row.get("entry")
            x.update(
                sale_copper=(row.get("sell_price") or 0) * count,
                clears_stack=int(count == row["count"]),
                sale_count=count,
                sale_usable=int(bool(row.get("activation") or row.get("item_spells"))),
                sale_wearable=int(bool(row.get("inventory_type"))),
            )
            if entry:
                x["sale_entry"] = entry
                x["sale_remaining"] = (
                    sum(i.get("count", 1) for i in snapshot["inventory"] if i.get("entry") == entry)
                    - count
                )
                x["sale_objective"] = int(
                    any(
                        obj.get("required_item_id") == entry
                        for q in snapshot.get("quest_log", {})
                        for obj in snapshot.get("quests", {}).get(q, {}).get("objectives") or ()
                    )
                )
                x["sale_reagent"] = int(
                    any(
                        r.get("item") == entry
                        for recipe in snapshot.get("recipes", ())
                        for r in recipe.get("reagents", ())
                    )
                )
    if action == "skill:repair":
        costs = [
            i.get("base_repair_copper")
            for i in _gear(snapshot).values()
            if i.get("broken") and (not args.get("slot") or i.get("slot_name") == args["slot"])
        ]
        if costs and all(costs) and "copper" in x:
            x["price_gap"] = min(costs) - x["copper"]
    return x


@dataclass
class Horizon:
    """One dispatch, sampled by the clock even if no further skill runs.

    Keep receipts since dispatch, separately from the action's direct effects.
    Stop at death so a corpse run cannot undo the death or earn the kill.
    """

    start: float
    journal: str
    cursor: int
    before: dict
    receipts: list = field(default_factory=list)
    labels: dict = field(default_factory=dict)
    sample: object = None
    index: int = 0
    lived: bool = False

    def observe(self, now, after, events):
        char = after["character"]
        if self.journal != after.get("journal_id") or self.cursor > after["event_sequence"]:
            return None
        for event in events:
            if event["sequence"] > self.cursor:
                if event["kind"] == "disconnected":
                    return None
                self.receipts.append(event)
        self.cursor = after["event_sequence"]
        self.lived |= bool(char.get("alive"))
        died = self.lived and not char.get("alive")
        elapsed = now - self.start
        seconds = WINDOWS[self.index]
        if elapsed < seconds and not died:
            return {}
        if elapsed > seconds + 2:
            return None  # missing observation, don't backfill it from later play
        changes = effects(self.before, after, self.receipts)
        xp = sum(e.get("total_exp") or 0 for e in self.receipts if e["kind"] == "xp_gained")
        update = {}
        for horizon in WINDOWS[self.index :]:
            metrics = dict(death=int(died), work=changes["work"], xp=xp, loot=changes["loot"])
            for k in ("health_change", "power_change", "durability_loss"):
                if k in changes:
                    metrics[k] = changes[k]
            # Full bags censor demand. A sale or new bag changes capacity
            # independently of what the player picked up.
            if (
                not died
                and "space_delta" in changes
                and (after.get("storage_capacity") or {}).get("free_slots", 0) > 0
                and not any(e["kind"] in ("item_sold", "item_equipped") for e in self.receipts)
            ):
                metrics["slots_used"] = max(0, -changes["space_delta"])
            update.update({f"{k}_{horizon}s": v for k, v in metrics.items()})
            self.index += 1
            if not died:
                break
        self.labels.update(update)
        if self.sample:
            self.sample.outcomes.update(update)
        return update

"""Client-observable effects, independent of a planner's description of success."""

from __future__ import annotations

import math
from collections import deque

from .prediction import position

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
    fixed = sum(
        max(0, b[k]["durability"] - a[k]["durability"])
        for k in a.keys() & b.keys()
        if all(isinstance(x[k].get("durability"), int) for x in (a, b))
    )
    old, new = before.get("storage_capacity") or {}, after.get("storage_capacity") or {}
    a_money, b_money = (s["character"].get("money") for s in (before, after))
    earned = a_money is not None and b_money is not None and b_money > a_money
    result = {"work": int(bool(fixed or earned or any(e["kind"] in WORK for e in events)))}
    if "equipment" in before and "equipment" in after:
        result["durability_gain"] = fixed
    if "free_slots" in old and "free_slots" in new:
        result["space_delta"] = new["free_slots"] - old["free_slots"]
    return result


def context(snapshot, action, args):
    """Natural units shared between candidate forecasts and actual dispatch."""
    c = snapshot["character"]
    x = {}
    if action in ("skill:repair", "skill:sell", "skill:buy", "skill:equip"):
        if c.get("money") is not None:
            x["copper"] = c["money"]
        space = (snapshot.get("storage_capacity") or {}).get("free_slots")
        if space is not None:
            x["free_slots"] = space
    if action == "skill:repair":
        costs = [
            i.get("base_repair_copper")
            for i in _gear(snapshot).values()
            if i.get("broken") and (not args.get("slot") or i.get("slot_name") == args["slot"])
        ]
        if costs and all(costs) and "copper" in x:
            x["price_gap"] = min(costs) - x["copper"]
    return x


class Horizon:
    """Observed next two decisions, separated by execution layer and journal.

    A continuation is an association under the agent's current policy. Do not
    assign later receipts to the initial action as direct credit.
    """

    def __init__(self):
        self.traces = {key: deque(maxlen=3) for key in ("skill", "move")}

    def observe(self, layer, journal, row, sample, before, after, stamp):
        trace = self.traces[layer]
        if trace and (trace[-1][0] != journal or stamp - trace[-1][1] > 180):
            trace.clear()
        trace.append(
            (
                journal,
                stamp,
                row,
                sample,
                position(before["character"]),
                before["character"].get("map_id"),
            )
        )
        died = sample.outcomes.get("death")
        updates = []
        terminal = died or sample.outcomes.get("found") or sample.outcomes.get("work")
        while len(trace) == 3 or (trace and terminal):
            _, _, key, first, start, map_id = trace[0]
            values = [t[3].outcomes for t in trace]
            gain = any(
                y.get("work")
                or y.get("xp")
                or y.get("found")
                or y.get("durability_gain")
                or y.get("money", 0) > 0
                for y in values
            )
            labels = {"horizon_gain": int(gain), "horizon_death": int(bool(died))}
            end = position(after["character"])
            if start and end and after["character"].get("map_id") == map_id:
                labels["horizon_yards"] = round(math.dist(start, end), 2)
            first.outcomes.update(labels)
            updates.append((key, labels))
            trace.popleft()
        return updates

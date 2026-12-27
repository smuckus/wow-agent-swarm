"""Client-observable effects, independent of a planner's description of success."""

from __future__ import annotations

from dataclasses import dataclass, field

from .prediction import WINDOWS, fraction, power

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
    earned = a_money is not None and b_money is not None and b_money > a_money
    result = {"work": int(bool(fixed or earned or any(e["kind"] in WORK for e in events)))}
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
            update.update({f"{k}_{horizon}s": v for k, v in metrics.items()})
            self.index += 1
            if not died:
                break
        self.labels.update(update)
        if self.sample:
            self.sample.outcomes.update(update)
        return update

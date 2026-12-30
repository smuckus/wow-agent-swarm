"""Value the next vendor opportunity from private activity and reachable paths."""

import asyncio
import math
import time
from itertools import pairwise
from statistics import median

from wowswarm.navigation import NavigationError
from wowswarm.runtime.consequences import context
from wowswarm.runtime.prediction import WINDOWS, features, position, target_unit
from wowswarm.runtime.services import sale_stacks, service_context

from .starter_tactics import value

HORIZON = WINDOWS[-1]


def _movement(example, _):
    y = example.outcomes
    yards = example.inputs.get("route_yards")
    if yards and y.get("arrived") and y.get("seconds"):
        return dict(y, pace=y["seconds"] / yards)
    return y


def _demand(model, state):
    """Expected net new stacks over the model's longest observation window."""
    x = features(state)
    loot = model.predict("skill:loot", x)
    key = f"slots_used_{HORIZON}s"
    if loot.support.get(key):
        return loot.mean[key]
    # Bootstrap from direct receipts until the first full horizon arrives.
    per_loot = max(0, -loot.mean.get("space_delta", 0))
    if not per_loot:
        return 0
    seconds = loot.mean.get("seconds", 0) + sum(
        model.predict(action, x).mean.get("seconds", 0) for action in ("skill:fight", "skill:rest")
    )
    return per_loot * HORIZON / seconds if seconds else 0


def marginal_space(model, inputs, free):
    """Estimate avoided refusals for one more slot from personal attempts."""
    if free is None or not model:
        return 0.0

    def denied(sample, query):
        # A refusal establishes insufficient capacity at the attempted
        # count. It says nothing about how many more slots would suffice.
        if sample.inputs.get("free_slots") != query["free_slots"]:
            return {}
        return sample.outcomes

    def probability(key, slots):
        query = inputs | dict(free_slots=slots, bag_full=int(slots == 0))
        return model.predict(key, query, project=denied).adjusted("capacity_denied")

    return max(
        (
            probability(key, free) - probability(key, free + 1)
            for key, rows in model.private.items()
            if any(row.outcomes.get("capacity_denied") for row in rows)
        ),
        default=0.0,
    )


def objective_loss(state, x):
    # Measurable reduction in currently satisfied item requirements.
    return sum(
        max(0, min(x["sale_count"], (o.get("required_item_count") or 0) - x["sale_remaining"]))
        for q in state.get("quest_log", {})
        for o in state.get("quests", {}).get(q, {}).get("objectives") or ()
        if o.get("required_item_id") == x.get("sale_entry") and o.get("required_item_id")
    )


class Inventory:
    def __init__(self):
        self.routes = None
        self.gains = {}

    @staticmethod
    def contacts(state, sightings, blocked, proactive):
        stacks = sale_stacks(state)
        services = service_context(
            state, sightings, needs_space=blocked, consider_sale=proactive and bool(stacks)
        )
        return stacks, services

    async def preview(self, player, state, sightings, blocked, proactive):
        """Cache only completed path checks. Let the caller reobserve after I/O."""
        stacks, services = self.contacts(state, sightings, blocked, proactive)
        destinations = {}
        for skill in ("repair", "sell"):
            if skill == "sell" and not stacks:
                continue
            service = services.get(skill, {})
            for name in service.get("visible_targets", ()):
                unit = target_unit(state, name)
                if unit and unit.get("distance", 0) > 4 and (point := position(unit)):
                    destinations[name] = point
            for row in service.get("last_seen_targets", ()):
                name = row["target"]
                destinations[name] = position(sightings[name])
        char = state["character"]
        here = position(char)
        if not destinations or not here:
            self.routes = None
            return False
        if self.routes:
            when, origin, map_id, old, _ = self.routes
            if (
                map_id == char.get("map_id")
                and old == destinations
                and time.monotonic() - when < 30
                and math.dist(here, origin) < 8
            ):
                return False

        async def preview_one(point):
            try:
                return await asyncio.wait_for(player.walkable_route(point), timeout=2)
            except (TimeoutError, NavigationError):
                return None

        paths = await asyncio.gather(*(preview_one(p) for p in destinations.values()))
        self.routes = (
            time.monotonic(),
            here,
            char["map_id"],
            destinations,
            dict(zip(destinations, paths, strict=True)),
        )
        return True

    def journey(self, state, model, target, remembered):
        char = state["character"]
        here = position(char)
        unit = target_unit(state, target) or {}
        if remembered or (self.routes and target in self.routes[-1]):
            if not here:
                return None
            if self.routes:
                path = self.routes[-1].get(target)
                if not path:
                    return None
                path = [here, *path[1:]]
            else:
                # Offline callers without navigation can still price the lower bound.
                path = [here, remembered]
        else:
            point = position(unit)
            path = [here, point] if here and point else []
        yards = sum(math.dist(a, b) for a, b in pairwise(path)) if path else unit.get("distance", 0)
        if not remembered and unit.get("distance", yards) <= 4:
            return dict(yards=0, seconds=0, risk=0)
        pace = 1 / 7
        risk = 0
        if model and path:
            inputs = features(state, route=path)
            movement = model.predict(
                "action:move_to",
                inputs,
                location=(char["map_id"], *path[-1]),
                route=path,
                project=_movement,
            )
            pace = movement.adjusted("pace", pace)
            risk = max(inputs["pull_pressure"], movement.adjusted("contact")) + movement.adjusted(
                "death"
            )
        return dict(yards=round(yards, 1), seconds=round(yards * pace, 2), risk=round(risk, 3))

    def consider(self, state, sightings, model, blocked, offer, trace):
        self.gains.clear()
        stacks, services = self.contacts(state, sightings, blocked, model is not None)
        if not services and not model:
            return
        free = (state.get("storage_capacity") or {}).get("free_slots")
        demand = _demand(model, state) if model and stacks else 0
        summary = dict(
            free_slots=free,
            expected_slots=round(demand, 2),
            seconds_until_full=0
            if free == 0
            else round(HORIZON * free / demand)
            if demand and free
            else None,
            visits=[],
        )
        trace["inventory_forecast"] = summary
        sales = []
        inputs = features(state) if model else {}
        space = marginal_space(model, inputs, free)
        summary["marginal_space"] = round(space, 4)
        if model and state["character"].get("alive"):
            # Compare whole stacks before the bounded planner shortlist.
            # A discard gives up the stack's share of liquid inventory value.
            worn = {r.get("guid") for r in state.get("equipment", ()) if r}
            prices = [r["count"] * r["copper_each"] for r in stacks]
            # No resale quote is not evidence that replacement is free.
            unknown = median(prices) if prices else 1
            liquidation = sum(prices) + unknown * (len(state.get("inventory", ())) - len(prices))
            discards = []
            for item in state.get("inventory", ()):
                guid = item.get("guid")
                if not guid or guid in worn or item.get("equipped_bag") or not item.get("count"):
                    continue
                args = dict(item=guid, count=item["count"])
                x = context(state, "skill:discard", args)
                est = model.predict("skill:discard", inputs | x)
                loss = objective_loss(state, x) + (x["sale_copper"] or unknown) / max(
                    1, liquidation
                )
                # Value the change in capacity only if the stack actually clears.
                gain = space * est.adjusted("effect:discarded", 1) - loss
                discards.append((gain + min(0, value(est)), args))
            if discards:
                gain, args = max(discards, key=lambda row: row[0])
                summary["discard"] = dict(**args, net=round(gain, 4))
                # Keeping the stack has zero change in value.
                if gain > 0:
                    self.gains[("discard", None, args["item"])] = gain
                    offer("discard", args, "discarded")
        for row in stacks:
            args = dict(item=row["stack"], count=row["count"])
            x = context(state, "skill:sell", args)
            est = model.predict("skill:sell", inputs | x) if model else None
            # Use the same observed outcomes and utility as other local actions.
            score = (
                value(est) + space * est.adjusted("effect:sold", 1) - objective_loss(state, x)
                if est
                else 0
            )
            sales.append((args, score, x["sale_copper"]))
        for skill in ("sell", "repair"):
            service = services.get(skill)
            if not service or (skill == "sell" and not sales):
                continue
            if unknown := service.get("search_for"):
                if skill == "sell":
                    arrival = (
                        model.predict("skill:explore_for", inputs).adjusted("effect:sighted")
                        if model
                        else 0
                    )
                    self.gains[("explore_for", unknown, None)] = arrival * max(s[1] for s in sales)
                offer("explore_for", dict(target=unknown, target_kind="service"))
                continue
            remembered = {
                r["target"]: position(sightings[r["target"]])
                for r in service.get("last_seen_targets", ())
            }
            for target in (*service.get("visible_targets", ()), *remembered):
                trip = self.journey(state, model, target, remembered.get(target))
                if trip is None:
                    summary["visits"].append(dict(target=target, route="unavailable"))
                    continue
                if skill == "repair" and target not in remembered:
                    for item in state.get("equipment", ()):
                        if item and item.get("broken") and item.get("slot_name"):
                            offer("repair", dict(target=target, slot=item["slot_name"]))
                    continue
                cost = trip["seconds"] / HORIZON + trip["risk"]
                if skill == "sell":
                    _, gain, proceeds = max(sales, key=lambda s: s[1])
                    proceeds = round(proceeds, 2)
                else:
                    proceeds = 0
                    gain = 1.0
                net = gain - cost
                summary["visits"].append(
                    dict(
                        target=target,
                        skill=skill,
                        **trip,
                        potential_copper=proceeds,
                        net=round(net, 4),
                    )
                )
                if skill == "repair" and net <= 0:
                    continue
                if target in remembered:
                    key = ("approach_known_target", target, None)
                    self.gains[key] = max(net, self.gains.get(key, net))
                    offer("approach_known_target", dict(target=target))
                    continue
                for args, score, _ in sales:
                    self.gains[("sell", target, args["item"])] = score - cost
                    offer("sell", dict(target=target, **args))

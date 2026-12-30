"""Rank observed opportunities without replacing the planner's requested action."""

from __future__ import annotations

import json
from collections import Counter

from wowswarm.runtime.commitment import forecast
from wowswarm.runtime.consequences import context
from wowswarm.runtime.prediction import features
from wowswarm.runtime.services import sale_stacks

from .utility import value


def opportunities(snapshot, tags, loot, services, markers):
    """A bounded sample of choices. The rest of the library remains available."""
    for row in loot[:2]:
        yield {"action": "loot", "target": row["target"]}, {"possible": "items or money"}
    for row in markers[:3]:
        yield (
            {"action": "talk", "target": row["name"]},
            {"marker": row["quest_marker"], "yards": row["distance"]},
        )
    for vendor in services.get("sell", {}).get("visible_targets", [])[:1]:
        for stack in sale_stacks(snapshot):
            yield (
                {
                    "action": "sell",
                    "item": stack["stack"],
                    "target": vendor,
                    "count": stack["count"],
                },
                {"item": stack["item"], "copper_if_sold": stack["copper_each"] * stack["count"]},
            )
    for vendor in services.get("repair", {}).get("visible_targets", [])[:1]:
        for item in snapshot.get("equipment", ()):
            if item and item.get("broken") and item.get("slot_name"):
                yield (
                    {"action": "repair", "target": vendor, "slot": item["slot_name"]},
                    {"repair": item["slot_name"], "base_copper": item.get("base_repair_copper")},
                )
    for row in snapshot.get("equipment_options", ())[:5]:
        if row.get("eligibility") == "eligible" and row.get("call", {}).get("action") == "equip":
            yield (
                row["call"],
                {"changes_only": row.get("slots"), "stat_change": row.get("stat_changes")},
            )
    for row in tags[:6]:
        yield (
            {"action": "fight", "target": row["tag"]},
            {"name": row["name"], "level": row.get("level"), "yards": row["yards"]},
        )
    for name in (
        "search_nearby",
        "explore_for",
        "follow_road_segment",
        "move_by_bearing",
        "approach_known_target",
        "travel_to_known_place",
        "survey_services",
        "talk",
        "rest",
        "walk_out_of_obstacle",
        "leave_water",
        "request_unstuck",
    ):
        yield {"action": name}, {}


def rank(policy, snapshot, available, tags, loot, services, markers, identities):
    """Facts and estimates stay separate. Unsupported estimates stay absent."""
    blocked = policy.history.repeats(snapshot)
    options = []
    model = policy.history.model
    for call, facts in opportunities(snapshot, tags, loot, services, markers):
        name = call["action"]
        if name not in available:
            continue
        action = "skill:" + name
        target = identities.get(call.get("target"), call.get("target"))
        x = features(snapshot, target=target) | context(snapshot, action, call)
        opening = name in ("fight", "engage") and not x["combat"]
        est = forecast(model, snapshot, target, x, action) if opening else model.predict(action, x)
        score = value(est, reserve=opening)
        multi = ("work_30s", "death_30s", "xp_30s", "work_120s", "death_120s")
        keys = (
            *(k for k in est.mean if k.startswith("effect:")),
            "work",
            "money",
            "durability_gain",
            "xp",
            "space_delta",
            "death",
            "interrupted",
            "depleted",
            "withdrew",
            "seconds",
            *multi,
        )
        learned = {
            k: round(est.mean[k], 2)
            for k in keys
            if est.support.get(k, 0) >= 0.4
            and (est.mean[k] or k.startswith("effect:") or k in ("work", "death"))
        }
        if not facts and not learned:
            continue
        if learned:
            learned["weight"] = round(min(est.support[k] for k in learned), 2)
        options.append(
            (
                score,
                {
                    "choice": call,
                    **({"observed": facts} if facts else {}),
                    **({"estimate": learned} if learned else {}),
                },
            )
        )
    selected = []
    counts = Counter()
    for _, row in sorted(options, key=lambda x: -x[0]):
        action = row["choice"]["action"]
        if counts[action] < 2:
            selected.append(row)
            counts[action] += 1
        if len(selected) == 5:
            break
    return selected, [
        {"action": action, "args": json.loads(args), "same_state_returns": count}
        for (action, _, args), count in blocked.most_common(3)
        if count >= 2
    ]

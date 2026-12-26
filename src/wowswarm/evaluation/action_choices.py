"""Rank observed opportunities without replacing the planner's requested action."""

from __future__ import annotations

import json
from collections import Counter

from wowswarm.runtime.consequences import context
from wowswarm.runtime.prediction import features
from wowswarm.runtime.services import spare_junk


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
        for junk in spare_junk(snapshot)[:2]:
            yield (
                {"action": "sell", "item": junk["stack"], "target": vendor, "count": junk["count"]},
                {"item": junk["item"], "copper_if_sold": junk["copper_each"] * junk["count"]},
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
        "search",
        "map_search",
        "follow_road",
        "scout",
        "goto",
        "travel",
        "survey",
        "talk",
        "rest",
    ):
        yield {"action": name}, {}


def rank(policy, snapshot, available, tags, loot, services, markers, identities):
    """Facts and estimates stay separate. Unsupported estimates stay absent."""
    intention = policy.history.intention()
    proof = (intention or {}).get("progress", {})
    path = proof.get("path", [])
    primary = {
        "money": "money",
        "xp": "xp",
        "health": "health_delta",
        "durability": "durability_gain",
    }.get(path[-1] if path else "", "work")
    blocked = policy.history.repeats(snapshot)
    options = []
    model = policy.history.model
    for call, facts in opportunities(snapshot, tags, loot, services, markers):
        name = call["action"]
        if name not in available:
            continue
        action = "skill:" + name
        target = identities.get(call.get("target"), call.get("target"))
        x = features(snapshot, target=target, intention=intention) | context(snapshot, action, call)
        est = model.predict(action, x)
        y = est.adjusted
        score = (
            0.7 * y("work")
            + 0.45 * y("horizon_gain")
            + 0.20 * y("found")
            + 0.3 * y("discovery")
            + 0.18 * min(1, y("xp") / 20)
            - 2 * y("death")
            - 1.2 * y("horizon_death")
            - 0.4 * y("interrupted")
            - 0.12 * min(1, y("seconds") / 40)
        )
        score += 0.45 * min(1, max(-1, y(primary)))
        if "copper_if_sold" in facts:
            score += 0.6 if primary == "money" else 0.2
        if "repair" in facts:
            score += 0.6 if primary == "durability_gain" else 0.15
        if "changes_only" in facts and (facts.get("stat_change") or {}).get("armor", 0) < 0:
            score -= 0.25
        multi = ("horizon_gain", "horizon_death")
        keys = (
            "work",
            "money",
            "durability_gain",
            "xp",
            "space_delta",
            "death",
            "interrupted",
            "seconds",
            *multi,
        )
        learned = {
            k: round(est.mean[k], 2)
            for k in keys
            if est.support.get(k, 0) >= 0.4 and (est.mean[k] or k in (primary, "work", "death"))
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

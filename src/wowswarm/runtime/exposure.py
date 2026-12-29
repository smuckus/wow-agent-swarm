"""Local exposure estimates from the player's own damage receipts and breath meter."""

import math

# Fire can tick four seconds apart. Don't keep treating the last hit as
# ongoing damage after leaving its vicinity or missing the next tick.
TICK_WINDOW = 6
IMPACT_RADIUS = 4


def ongoing_damage(state):
    char = state.get("character") or {}
    hit = state.get("environmental_damage") or {}
    if (
        not char.get("alive")
        or hit.get("target") != char.get("guid")
        or hit.get("damage_type") not in {"fire", "lava", "slime", "drowning", "exhausted"}
        or not 0 <= hit.get("age_seconds", math.inf) <= TICK_WINDOW
        or not hit.get("damage")
        or hit.get("map_id") != char.get("map_id")
    ):
        return None
    then, now = hit.get("position"), char.get("position")
    if (
        then
        and now
        and math.dist([then[k] for k in "xyz"], [now[k] for k in "xyz"]) > IMPACT_RADIUS
    ):
        return None
    return hit


def breath_pressure(state):
    """Fraction of the breath meter used while actively losing breath."""
    timer = state.get("breath") or {}
    if timer.get("seconds_to_empty") is None or not timer.get("duration_seconds"):
        return 0
    return 1 - timer["remaining_seconds"] / timer["duration_seconds"]


def rest_interruption(state):
    if hit := ongoing_damage(state):
        return hit["damage_type"]
    if (state.get("breath") or {}).get("seconds_to_empty") is not None:
        return "losing breath"
    return None

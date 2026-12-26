"""Static exposure heuristic for the reference search and retreat skills."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from itertools import pairwise

from wowswarm.client.factions import combat_target_blocker

Point = tuple[float, float, float]
_REACTION_RISK = {"hostile": 1.0, "neutral": 0.08}


def _bounded(number: float, lower=0.0, upper=1.0) -> float:
    return min(upper, max(lower, number))


def _xyz(position: Mapping) -> Point:
    return position["x"], position["y"], position["z"]


def _segment_distance(point: Point, start: Point, end: Point) -> float:
    dx, dy, dz = (b - a for a, b in zip(start, end, strict=True))
    x, y, z = (p - a for p, a in zip(point, start, strict=True))
    square = dx * dx + dy * dy + dz * dz
    fraction = _bounded((dx * x + dy * y + dz * z) / square) if square else 0.0
    return math.hypot(x - fraction * dx, y - fraction * dy, z - fraction * dz)


def _visible_risk(snapshot: Mapping, route: Sequence[Point]) -> dict:
    character = snapshot.get("character") or {}
    own = character.get("guid")
    level = character.get("level") or 1
    max_health = character.get("max_health")
    health = character.get("health")
    start, end = route[0], route[-1]
    segments = tuple(pairwise(route))
    yards = sum(math.dist(a[:2], b[:2]) for a, b in segments)
    unexposed, exit_safe = 1.0, 1.0
    exposed_hostiles = 0
    attacker_count = 0
    attacker_delta = 0
    attacker_distances = []
    for unit in snapshot.get("nearby", ()):
        if not unit.get("alive") or unit.get("type") not in {"creature", "player"}:
            continue
        position = unit.get("position")
        delta = 10 if unit.get("skull") else (unit.get("level") or level) - level
        attacking = (
            own is not None
            and unit.get("target") == own
            and (unit.get("in_combat") or character.get("in_combat"))
        )
        if attacking:
            attacker_delta = max(attacker_delta, delta) if attacker_count else delta
            attacker_count += 1
            if position:
                point = _xyz(position)
                attacker_distances.append((math.dist(start, point), math.dist(end, point)))
            continue
        if not position or unit.get("type") != "creature" or combat_target_blocker(unit):
            continue

        point = _xyz(position)
        start_distance = math.dist(start, point)
        end_distance = math.dist(end, point)
        radius = _bounded(20 + delta, 8, 36)
        band = radius + 4
        if math.dist(start[:2], point[:2]) > band + yards:
            continue
        closest = min((_segment_distance(point, a, b) for a, b in segments), default=end_distance)
        closing = closest < start_distance - 0.25
        # Retreating out of an existing proximity hazard is preferable to staying in it.
        exposure = _bounded((band - closest) / band) if closing else 0.0
        remaining = _bounded((band - end_distance) / band)
        reaction = unit.get("static_faction_reaction")
        weight = _REACTION_RISK.get(reaction, 0.22)
        unexposed *= 1 - weight * max(exposure, 0.5 * remaining)
        exit_safe *= 1 - weight * remaining
        if reaction == "hostile" and (end_distance < radius or (closing and closest < radius)):
            exposed_hostiles += 1

    start_distance = min((before for before, _ in attacker_distances), default=0.0)
    exit_distance = min((after for _, after in attacker_distances), default=0.0)
    safe_positions = (snapshot.get("control") or {}).get("recent_safe_positions", ())
    return {
        "exposed_hostiles": exposed_hostiles,
        "pull_pressure": round(1 - unexposed, 3),
        "exit_pressure": round(1 - exit_safe, 3),
        "attacker_count": min(5, attacker_count),
        "attacker_level_delta": _bounded(attacker_delta, -10, 10),
        "attacker_exit_distance": round(min(80, exit_distance), 1),
        "attacker_distance_gain": round(_bounded(exit_distance - start_distance, -45, 45), 1),
        "health_fraction": round(_bounded(health / max_health), 3)
        if max_health and health is not None
        else 0.5,
        "route_yards": round(yards, 1),
        "detour_fraction": round(_bounded(1 - math.dist(start[:2], end[:2]) / yards), 3)
        if yards
        else 0.0,
        "known_exit": int(any(math.dist(end, _xyz(position)) < 6 for position in safe_positions)),
    }


def _prior(features: Mapping) -> tuple[float, float]:
    """Weak priors from visible exposure, travel, and escape separation."""
    pull = features["pull_pressure"]
    baseline = 0.025 + 0.001 * min(60, features["route_yards"])
    extra = baseline + (1 - baseline) * pull
    clearance = (
        -0.65
        + min(1.5, features["attacker_exit_distance"] / 35)
        + _bounded(features["attacker_distance_gain"] / 32, -1, 1)
        + 0.8 * (features["health_fraction"] - 0.5)
        - 0.38 * features["attacker_count"]
        - 0.15 * max(0, features["attacker_level_delta"])
        - 1.25 * features["exit_pressure"]
        - 0.9 * pull
        - 0.7 * features["detour_fraction"]
        + 0.25 * features["known_exit"]
    )
    return extra, 1 / (1 + math.exp(-clearance))


def route_exposure(snapshot: Mapping, route: Sequence[Point]) -> dict:
    """Score a nonempty candidate path against currently visible enemies."""
    features = _visible_risk(snapshot, route)
    extra, clearance = _prior(features)
    return {
        "extra_pull": extra,
        "clearance": clearance,
        "exposed_hostiles": features["exposed_hostiles"],
    }

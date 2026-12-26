"""Estimate escape risks from visible geometry and private retreat outcomes."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Mapping, Sequence
from itertools import pairwise

from wowswarm.client.factions import combat_target_blocker

Point = tuple[float, float, float]
_HISTORY = 512
_PRIOR_WEIGHT = 3.0
_REACTION_RISK = {"hostile": 1.0, "neutral": 0.08}
_WIDTHS = {
    "pull_pressure": 0.28,
    "exit_pressure": 0.35,
    "attacker_count": 0.9,
    "attacker_level_delta": 3.0,
    "attacker_exit_distance": 20.0,
    "attacker_distance_gain": 20.0,
    "health_fraction": 0.25,
    "route_yards": 26.0,
    "detour_fraction": 0.38,
    "known_exit": 1.0,
}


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


class RouteRisk:
    """Localized Bernoulli estimates with fractional counts from similar routes."""

    def __init__(self) -> None:
        self._samples: deque[tuple[dict, bool | None, bool | None]] = deque(maxlen=_HISTORY)

    def features(self, snapshot: Mapping, route: Sequence[Point]) -> dict:
        """Extract compact features without storing identity or world coordinates."""
        if not route:
            position = (snapshot.get("character") or {}).get("position")
            route = [_xyz(position) if position else (0.0, 0.0, 0.0)]
        return _visible_risk(snapshot, route)

    def estimate(self, snapshot: Mapping, route: Sequence[Point]) -> dict:
        return self.estimate_features(self.features(snapshot, route))

    def estimate_features(self, features: Mapping) -> dict:
        extra, clearance = _prior(features)
        extra_hits, clearance_hits = extra * _PRIOR_WEIGHT, clearance * _PRIOR_WEIGHT
        extra_support, clearance_support = 0.0, 0.0
        for previous, pulled, cleared in self._samples:
            cost = sum(
                ((features[key] - previous[key]) / width) ** 2 for key, width in _WIDTHS.items()
            )
            weight = math.exp(-0.5 * cost)
            if pulled is not None:
                extra_hits += weight * pulled
                extra_support += weight
            if cleared is not None:
                clearance_hits += weight * cleared
                clearance_support += weight
        return {
            "extra_pull": extra_hits / (_PRIOR_WEIGHT + extra_support),
            "clearance": clearance_hits / (_PRIOR_WEIGHT + clearance_support),
            "support": max(extra_support, clearance_support),
            "extra_support": extra_support,
            "clearance_support": clearance_support,
            "exposed_hostiles": features["exposed_hostiles"],
        }

    def update(self, record: Mapping) -> None:
        """Attribute outcomes within each executed leg's observation window."""
        if not record.get("learnable", True):
            return
        legs = record.get("retreat_legs", ())
        first_seen = record.get("attacker_at", record.get("additional_attackers", {}))
        deaths = record.get("deaths", ())
        for index, leg in enumerate(legs):
            features = leg.get("route_features") or {}
            if any(key not in features for key in _WIDTHS):
                continue
            start = leg["at"]
            life = leg.get("preceding_deaths", 0)
            death = deaths[life]["at"] if life < len(deaths) else math.inf
            clearance = record.get("clearance_at")
            if clearance is None or not record.get("survived_clearance") or clearance >= death:
                clearance = math.inf
            # A subsequent leg or combat tactic takes credit from its start onward.
            handoff = legs[index + 1]["at"] if index + 1 < len(legs) else math.inf
            handoff = min(
                handoff,
                min(
                    (
                        choice["at"]
                        for choice in record.get("choices", ())
                        if choice["at"] > start
                        and choice["context"]["phase"] == "contact"
                        and choice["tactic"] != "retreat"
                    ),
                    default=math.inf,
                ),
            )
            known_end = min(handoff, death, clearance)
            # Bound credit after movement ends, including time for slows and clearance lag.
            horizon = start + 4 + features["route_yards"] / 4
            end = min(known_end, horizon, record["duration_seconds"])
            if end < start:
                continue
            known_attackers = set(leg.get("known_attackers", ()))
            pulled = any(
                guid not in known_attackers and start <= seen <= end and seen < handoff
                for guid, seen in first_seen.items()
            )
            extra = True if pulled else False if known_end <= end else None
            cleared = None
            if death <= end and death < handoff:
                cleared = False
            elif clearance <= end and clearance < handoff:
                cleared = True
            if extra is not None or cleared is not None:
                self._samples.append((dict(features), extra, cleared))

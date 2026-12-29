"""Small conditional outcome model. An example is one executed transition.

All inputs are measured before dispatch. Similarity is continuous so two
encounters can inform one another even with different identities and gear.
The estimator knows nothing about the agent's preferences.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass
from heapq import nlargest
from itertools import pairwise

from .exposure import breath_pressure, ongoing_damage
from .route_risk import _segment_distance, _visible_risk
from .skill_effects import BOUND, UNBOUND
from .spatial import named_dot

VERSION = 1
PRIVATE_LIMIT = 192
WINDOWS = (5, 30, 120)
CHANGES = ("death", "work", "xp", "loot", "health_change", "power_change", "durability_loss")
# One bandwidth per input in natural units. Keep both current and relative HP.
SCALES = dict(
    environmental_hit=0.06,
    breath_pressure=0.4,
    health=180,
    health_fraction=0.33,
    max_health=300,
    power_fraction=0.6,
    level=6,
    broken=1,
    equipment=8,
    abilities=10,
    consumables=5,
    attackers=1.1,
    exit_known=1,
    other_hp=1,
    incoming_rate=0.06,
    outgoing_rate=0.1,
    attack_delta=3,
    combat=0.65,
    hostile_count=4,
    reclaim_clearance=20,
    distance=48,
    dot_horizontal=48,
    dot_vertical=25,
    target_delta=2,
    target_hp=0.6,
    hostile=1,
    target_health=240,
    target_visible=1,
    target_pack=2,
    route_yards=80,
    pull_pressure=0.45,
    exit_pressure=0.55,
    attacker_distance_gain=26,
    detour_fraction=0.5,
    climb=25,
    coverage=1,
    copper=30,
    free_slots=4,
    price_gap=8,
    elapsed=12,
    active_effect=0.5,
    repeated=0.8,
    effect_left=8,
)
OUTCOMES = frozenset(
    [
        "death",
        "contact",
        "cleared",
        "interrupted",
        "completed",
        "credit",
        "effect",
        *("effect:" + kind for kind in (*BOUND, *UNBOUND)),
        "xp",
        "health",
        "power",
        "health_delta",
        "hp_spent",
        "withdrew",
        "power_delta",
        "displacement",
        "seconds",
        "inventory",
        "equipment",
        "level",
        "discovery",
        "money",
        "found",
        "arrived",
        "recovery",
        "work",
        "space_delta",
        "durability_gain",
        "censored",
        *CHANGES,
        *(f"{k}_{n}s" for n in WINDOWS for k in CHANGES),
        "delayed_death",
        "delayed_credit",
    ]
)


def fraction(row, field):
    maximum = row.get("max_" + field)
    if maximum and row.get(field) is not None:
        return row[field] / maximum
    return None


def position(char):
    if p := char.get("position"):
        return tuple(p[k] for k in "xyz")
    return None


def power(char):
    return char.get("power_type") or "mana"


def target_unit(snapshot, selector):
    if not isinstance(selector, str) or not selector:
        return None
    key = selector.casefold()
    units = snapshot.get("nearby", ())
    if key.startswith("0x"):
        return next((u for u in units if u["guid"].casefold() == key), None)
    return min(
        (u for u in units if (u.get("name") or "").casefold() == key and u.get("alive", True)),
        key=lambda u: u.get("distance", math.inf),
        default=None,
    )


def features(snapshot, *, target=None, route=None, coverage=None):
    char = snapshot["character"]
    level = char.get("level")
    units = snapshot.get("nearby", ())
    living = [u for u in units if u.get("alive") and u.get("type") in ("player", "creature")]
    attackers = [
        u
        for u in living
        if u.get("target") == char["guid"] and (u.get("in_combat") or char.get("in_combat"))
    ]
    hostiles = [u for u in living if u.get("static_faction_reaction") == "hostile"]
    unit = target_unit(snapshot, target)
    opponent = unit or next(iter(attackers), {})
    gear = [item for item in snapshot.get("equipment", ()) if item]

    def delta(u):
        if u.get("skull"):
            return 10
        if level and u.get("level"):
            return u["level"] - level
        return None

    hit = ongoing_damage(snapshot)
    row = dict(
        environmental_hit=hit["damage"] / (char.get("max_health") or 1) if hit else 0,
        breath_pressure=breath_pressure(snapshot),
        health=char.get("health"),
        max_health=char.get("max_health"),
        health_fraction=fraction(char, "health"),
        power_fraction=fraction(char, power(char)),
        level=level,
        broken=sum(
            item.get("durability") == 0 and bool(item.get("max_durability")) for item in gear
        ),
        equipment=len(gear),
        abilities=len(snapshot.get("spellbook") or ()),
        consumables=len(snapshot.get("consumables") or ()),
        attackers=len(attackers),
        other_hp=sum(
            fraction(u, "health") if fraction(u, "health") is not None else 1
            for u in attackers
            if u is not opponent
        ),
        attack_delta=max((delta(u) for u in attackers if delta(u) is not None), default=None),
        hostile_count=sum(u.get("distance", 999) < 36 for u in hostiles),
        combat=int(bool(char.get("in_combat"))),
        target_visible=int(unit is not None) if target else None,
        target_hp=fraction(opponent, "health"),
        target_health=opponent.get("health"),
        target_delta=delta(opponent),
        distance=opponent.get("distance"),
        hostile=int(opponent["static_faction_reaction"] == "hostile")
        if opponent.get("static_faction_reaction")
        else None,
        coverage=coverage,
    )
    if not unit and (dot := named_dot(snapshot, target)):
        row["dot_horizontal"] = dot.get("approx_yards")
        row["dot_vertical"] = dot.get("approx_vertical_yards")
    if char.get("ghost") and (here := position(char)):
        distances = [math.dist(here, position(u)) for u in hostiles if u.get("position")]
        if distances:
            row["reclaim_clearance"] = min(distances)
    if p := position(opponent):
        row["target_pack"] = sum(
            u is not opponent and math.dist(p, position(u)) < 18
            for u in hostiles
            if u.get("position")
        )
    if route:
        risk = _visible_risk(snapshot, route)
        for k in (
            "route_yards",
            "pull_pressure",
            "exit_pressure",
            "attacker_distance_gain",
            "detour_fraction",
        ):
            row[k] = risk[k]
        row["climb"] = route[-1][2] - route[0][2]
    return {k: round(v, 4) for k, v in row.items() if v is not None and math.isfinite(v)}


@dataclass(frozen=True)
class Feature:
    """An optional interaction. No code, I/O, targets or post-action data."""

    left: str
    right: str
    operation: str

    def __post_init__(self):
        if (
            self.left not in SCALES
            or self.right not in SCALES
            or self.operation not in ("product", "difference")
        ):
            raise ValueError("Unknown observation or feature operation")

    def apply(self, inputs):
        if self.left in inputs and self.right in inputs:
            a, b = (inputs[k] / SCALES[k] for k in (self.left, self.right))
            return min(4, max(-4, a * b if self.operation == "product" else a - b))
        return None


@dataclass(frozen=True)
class Example:
    action: str
    inputs: dict
    outcomes: dict
    revision: str = ""
    location: tuple = ()
    contact_point: tuple = ()
    opponent: str = ""
    category: str = ""

    @classmethod
    def from_record(cls, data):
        return cls(
            **(
                data
                | {
                    "location": tuple(data.get("location", ())),
                    "contact_point": tuple(data.get("contact_point", ())),
                }
            )
        )


@dataclass(frozen=True)
class Estimate:
    mean: dict
    support: dict
    deviation: dict

    def adjusted(self, label, default=0.0):
        weight = self.support.get(label, 0)
        return (weight * self.mean.get(label, 0) + 2 * default) / (weight + 2)


def censored(action, labels):
    # Also recognize records written before explicit censoring was introduced.
    return labels.get("censored") or (
        action in ("skill:fight", "skill:retreat")
        and labels.get("interrupted")
        and not labels.get("death")
    )


class OutcomeModel:
    """Bounded kernel regression with a weak, immutable offline prior."""

    def __init__(self, foundation=(), extensions=()):
        self.frozen = defaultdict(list)
        for sample in foundation:
            if (
                sample.location
                or sample.revision
                or sample.contact_point
                or sample.opponent
                or sample.category
            ):
                raise ValueError("Foundation must be anonymous")
            self.frozen[sample.action].append(sample)
        self.private = defaultdict(lambda: deque(maxlen=PRIVATE_LIMIT))
        self.extensions = tuple(extensions)
        if len(self.extensions) > 4:
            raise ValueError("At most four additional features")

    def learn(self, sample):
        if sample.outcomes and not censored(sample.action, sample.outcomes):
            self.private[sample.action].append(sample)

    def predict(
        self,
        action,
        inputs,
        revision="",
        location=(),
        route=(),
        *,
        trial=None,
        opponent="",
        category="",
    ):
        interactions = (*self.extensions, trial) if trial else self.extensions

        def similarity(example):
            other = example.inputs
            cost = sum(
                min(4.0, ((value - other[k]) / SCALES[k]) ** 2) if k in other else 0.25
                for k, value in inputs.items()
            )
            cost += 0.25 * len(other.keys() - inputs.keys())
            for ext in interactions:
                a, b = ext.apply(inputs), ext.apply(other)
                if a is not None and b is not None:
                    cost += min(4, (a - b) ** 2)
            weight = math.exp(-0.32 * cost)
            if revision and example.revision and revision != example.revision:
                weight *= 0.55
            if location and example.location:
                # A local match matters most for movements. Evidence from
                # elsewhere still transfers, including across maps.
                nearby = (
                    location[0] == example.location[0]
                    and math.dist(location[1:], example.location[1:]) < 30
                )
                weight *= 1.6 if nearby else 0.65
                if route and example.contact_point and location[0] == example.location[0]:
                    # A leg may end long before its intended destination. A
                    # subsequent path through the observed contact point is a
                    # closer match than one ending nearby on a different floor.
                    gap = min(
                        (
                            _segment_distance(example.contact_point, a, b)
                            for a, b in pairwise(route)
                        ),
                        default=math.inf,
                    )
                    weight += 5 * math.exp(-((gap / 16) ** 2) - 0.15 * cost)
            return weight

        def neighbors(rows, limit, strength):
            if category:
                # Categorical outcomes have no distance ordering. Use all exact
                # trials in the private window, including rare positives.
                return [(strength, i, ex) for i, ex in enumerate(rows) if ex.category == category]
            ranked = (
                (similarity(ex) * strength, i, ex) for i, ex in enumerate(rows) if not ex.category
            )
            if not opponent:
                return nlargest(limit, ranked)
            # Pool observations across opponents, without letting repeats on
            # a different type/level drown out direct evidence. Give that
            # pool at most one neighbor's weight before level-distance decay.
            direct, prior = [], []
            level = inputs.get("target_delta")
            for w, i, ex in ranked:
                other = ex.inputs.get("target_delta")
                if ex.opponent == opponent and level == other:
                    direct.append((w, i, ex))
                else:
                    prior.append((w, i, ex))
            scale = 1 / ((1 + sum(w for w, _, _ in direct)) * max(1, sum(w for w, _, _ in prior)))
            for w, i, ex in prior:
                other = ex.inputs.get("target_delta")
                gap = abs(level - other) if level is not None and other is not None else 0
                direct.append((w * scale * math.exp(-gap), i, ex))
            return nlargest(limit, direct)

        totals, first, second = (defaultdict(float) for _ in range(3))
        for w, _, ex in [
            *neighbors(self.private.get(action, ()), 24, 1),
            *neighbors(self.frozen.get(action, ()), 8, 0.25),
        ]:
            if w < 0.001:
                continue
            labels = ex.outcomes
            # Empirical tail probability, with the same weights and prior as
            # other outcomes. Threshold each observation, not the mean loss.
            if inputs.get("health") and "health_delta" in labels:
                spent = labels.get("hp_spent", -labels["health_delta"])
                if spent >= inputs["health"] or not labels.get("death"):
                    # A fatal loss is only a lower bound on the HP needed.
                    labels = dict(labels, depleted=int(spent >= inputs["health"]))
            for label, y in labels.items():
                totals[label] += w
                first[label] += w * y
                second[label] += w * y * y
        means = {k: first[k] / w for k, w in totals.items()}
        return Estimate(
            means,
            dict(totals),
            {k: math.sqrt(max(0, second[k] / w - means[k] ** 2)) for k, w in totals.items()},
        )


TRIAL_LABELS = (
    "contact",
    "interrupted",
    "death",
    "cleared",
    "effect",
    "completed",
    "found",
    "arrived",
)
FEATURE_SCHEMA = {
    "type": "object",
    "properties": {
        "left": {"enum": sorted(SCALES)},
        "right": {"enum": sorted(SCALES)},
        "operation": {"enum": ["product", "difference"]},
        "predict": {"enum": list(TRIAL_LABELS)},
    },
    "additionalProperties": False,
    "required": ["left", "right", "operation", "predict"],
}


def proposed_feature(spec):
    if (
        not isinstance(spec, dict)
        or spec.keys() != FEATURE_SCHEMA["properties"].keys()
        or any(
            type(v) is not str or v not in FEATURE_SCHEMA["properties"][k]["enum"]
            for k, v in spec.items()
        )
    ):
        raise ValueError("Invalid feature proposal")
    return Feature(spec["left"], spec["right"], spec["operation"])

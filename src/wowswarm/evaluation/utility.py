"""Value observable consequences. A skill's return status has no value in itself."""

from __future__ import annotations

import math

from wowswarm.runtime.prediction import WINDOWS, fraction, target_unit


def value(est, stance="balanced", *, reserve=False):
    # These cumulative observations overlap. Blend them, don't award a kill
    # four times or assign the next skill's work as direct credit.
    def metric(name):
        total = weight = 0
        for suffix, w in zip(("", *(f"_{n}s" for n in WINDOWS)), (1, 0.5, 0.3, 0.12), strict=True):
            key = name + suffix
            if est.support.get(key):
                total += w * est.adjusted(key)
                weight += w
        return total / weight if weight else 0

    death = max(est.adjusted("death"), metric("death"), 0.65 * est.adjusted("delayed_death"))
    if reserve:
        # Death and exhausting the current HP reserve overlap.
        death = max(death, est.adjusted("depleted"))
    return (
        0.6 * metric("work")
        + 0.38 * math.tanh(metric("xp") / 20)
        + 0.08 * metric("loot")
        + 0.22 * est.adjusted("found")
        + 0.35 * metric("health_change")
        + 0.1 * metric("power_change")
        - 0.12 * math.tanh(metric("durability_loss") / 10)
        + est.adjusted("recovery", 0.5)
        - 0.5
        - 2.4 * death * (1 if stance == "balanced" else 1.5)
        - 0.12 * min(1, est.adjusted("seconds") / 45)
    )


def uncertainty(est):
    # Approximate standard error, with a weak floor for sparse observations.
    spread = math.hypot(
        *(
            scale * est.deviation.get(k, 0)
            for k, scale in (("death", 2.4), ("work", 0.6), ("health_change", 0.35))
        )
    )
    support = max(
        (est.support.get(k, 0) for k in ("death", "work", "health_change", "xp")), default=0
    )
    return min(0.18, math.hypot(0.085, spread) / math.sqrt(1 + support))


class Exchange:
    """Recent health bars on one contact. Never compare raw mob % with player HP."""

    def __init__(self):
        self.last = None
        self.identity = None

    def current(self, snapshot, targets, now):
        if self.identity and self.last and now - self.last[0] < 3:
            journal, owner, guid = self.identity
            if (
                journal == snapshot.get("journal_id")
                and owner == snapshot["character"]["guid"]
                and guid in targets
            ):
                return guid
        return None

    def observe(self, snapshot, target, now):
        char = snapshot["character"]
        unit = target_unit(snapshot, target)
        if not unit:
            return {}
        identity = (snapshot.get("journal_id"), char["guid"], unit["guid"])
        hp, enemy = fraction(char, "health"), fraction(unit, "health")
        if hp is None or enemy is None:
            return {}
        if self.identity != identity:
            self.identity = identity
            self.last = (now, hp, enemy)
            self.incoming = self.outgoing = self.span = 0.0
            return {}
        # Decay instead of dropping old hits abruptly. Otherwise a pause
        # between casts can make a nearly dead mob appear invincible.
        previous, a, b = self.last
        self.last = (now, hp, enemy)
        decay = math.exp(-(now - previous) / 6)
        self.incoming = max(0, self.incoming * decay + a - hp)
        self.outgoing = max(0, self.outgoing * decay + b - enemy)
        self.span = self.span * decay + 6 * (1 - decay)
        if self.span <= 0:
            return {}
        return dict(
            incoming_rate=self.incoming / self.span,
            outgoing_rate=self.outgoing / self.span,
            span=self.span,
        )


def projected_risk(x, elapsed):
    """Evidence the player would run out of HP before finishing the attackers.

    Compare time to depletion by cross multiplication, including stalls when
    outgoing damage is zero. Shrink short/noisy exchanges toward no adjustment.
    """
    incoming = x.get("incoming_rate", 0) * elapsed
    outgoing = x.get("outgoing_rate", 0) * elapsed
    if not incoming or "target_hp" not in x or "health_fraction" not in x:
        return 0.0
    # Current incoming damage includes the whole pack. As attackers die,
    # their contributions drop out. Approximate that decline linearly.
    enemy = x["target_hp"] + 0.5 * x.get("other_hp", 0)
    deficit = incoming * enemy - outgoing * x["health_fraction"]
    noise = 0.10 * (enemy + x["health_fraction"])
    return (elapsed / (elapsed + 3)) * math.tanh(max(0, deficit) / max(0.001, noise))

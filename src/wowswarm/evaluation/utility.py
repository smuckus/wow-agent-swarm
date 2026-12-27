"""Value observable consequences. A skill's return status has no value in itself."""

from __future__ import annotations

import math

from wowswarm.runtime.prediction import fraction, target_unit

from .starter_tactics import value as value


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

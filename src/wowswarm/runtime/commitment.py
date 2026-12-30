"""One observed consequence of entering combat, independent of skill boundaries."""

from __future__ import annotations

from dataclasses import dataclass

from .loadout import loadout, project_sheet
from .prediction import Example, features, target_unit

COMMIT = "combat:commit"
# Compare opponents at contact. Distance to the pull, approach vs defense and
# live swing rates aren't comparable between the two sides of first contact.
_FIELDS = {
    "health",
    "max_health",
    "health_fraction",
    "power_fraction",
    "level",
    "broken",
    "equipment",
    "abilities",
    "consumables",
    "target_delta",
    "target_hp",
    "target_health",
    "target_pack",
    "other_hp",
}


def contact_inputs(inputs, snapshot):
    context = {k: v for k, v in inputs.items() if k in _FIELDS}
    if "equipment" in snapshot:
        worn = loadout(snapshot["equipment"], snapshot.get("armor_class"))
        context.update(worn)
        context.update(
            project_sheet(snapshot["character"], worn, worn, context.get("target_delta"))
        )
    return context


def opponent(snapshot, target):
    unit = target_unit(snapshot, target) or {}
    return (unit.get("name") or "").casefold()


def forecast(model, snapshot, target, inputs, fallback="skill:fight"):
    est = model.predict(
        COMMIT, contact_inputs(inputs, snapshot), opponent=opponent(snapshot, target)
    )
    if not est.mean and fallback:
        # Existing private histories and portable mechanics have skill samples only.
        return model.predict(fallback, inputs)
    return est


def _receipt(event, guid):
    ref = event.get("target") if event["kind"] == "xp_gained" else event.get("guid")
    return ref == guid or (guid.startswith("0x") and ref == int(guid, 16))


@dataclass
class Commitment:
    row: int
    started: float
    journal: str
    cursor: int
    target: str
    name: str
    inputs: dict
    xp: int = 0
    work: int = 0
    minimum: int | None = None
    withdrew: bool = False
    dealt: int = 0
    swings: int = 0
    taken: int = 0
    physical: int = 0
    first_hit: float | None = None
    last_hit: float | None = None
    initial_mana: int | None = None

    @classmethod
    def from_attempt(cls, action, labels, row, started, before, target, inputs):
        # A rejection or a cancelled walk without contact doesn't demonstrate
        # the outcome of fighting this target.
        if action in ("skill:fight", "skill:engage") and (
            before["character"].get("in_combat")
            or labels.get("contact")
            or labels.get("death")
            or labels.get("effect:damaged")
            or labels.get("effect:defeated")
        ):
            return cls.begin(row, started, before, target, inputs)
        return None

    @classmethod
    def begin(cls, row, started, before, target, inputs=None):
        unit = target_unit(before, target)
        if not unit or not before["character"].get("alive"):
            return None
        return cls(
            row,
            started,
            before["journal_id"],
            before["event_sequence"],
            unit["guid"],
            opponent(before, target),
            contact_inputs(inputs or features(before, target=target), before),
            initial_mana=before["character"].get("mana")
            if before["character"].get("power_type", "mana") == "mana"
            else None,
        )

    def observe(self, after, events):
        for event in events:
            if event.get("sequence", self.cursor + 1) <= self.cursor:
                continue
            if event["kind"] in ("disconnected", "resurrected"):
                return False
            if event["kind"] in ("melee", "spell_damage"):
                owner = after["character"]["guid"]
                damage = event.get("damage", 0)
                if event.get("target") == self.target and event.get("attacker") == owner:
                    self.dealt += damage
                    if event["kind"] == "melee":
                        self.swings += damage
                    if event.get("t") is not None:
                        if self.first_hit is None:
                            self.first_hit = event["t"]
                        self.last_hit = event["t"]
                elif event.get("target") == owner:
                    self.taken += damage
                    if event["kind"] == "melee":
                        self.physical += damage
            if event["kind"] == "xp_gained" and _receipt(event, self.target):
                self.xp += event.get("total_exp") or 0
            if event["kind"] == "quest_kill" and _receipt(event, self.target):
                self.work = 1
        self.cursor = after["event_sequence"]
        hp = after["character"].get("health")
        if hp is not None:
            self.minimum = hp if self.minimum is None else min(self.minimum, hp)
        return True

    def result(self, char, now):
        # These labels describe what followed the opening under the policy
        # actually played. They say nothing about staying instead of fleeing.
        y = dict(
            death=int(not char["alive"]),
            withdrew=int(self.withdrew),
            xp=self.xp,
            work=self.work,
            seconds=round(now - self.started, 3),
        )
        if self.dealt:
            y["swing_share"] = self.swings / self.dealt
        if self.taken:
            y["physical_share"] = self.physical / self.taken
        if self.first_hit is not None and self.last_hit is not None:
            y["damage_seconds"] = max(0, min(y["seconds"], self.last_hit - self.first_hit))
        if (
            self.inputs.get("sheet_mana")
            and self.initial_mana is not None
            and char.get("power_type", "mana") == "mana"
            and char.get("mana") is not None
        ):
            y["power_delta"] = char["mana"] - self.initial_mana
            y["power_change"] = y["power_delta"] / self.inputs["sheet_mana"]
        initial = self.inputs.get("health")
        final = char.get("health") if char["alive"] else 0
        if initial is not None and final is not None:
            y["health_delta"] = final - initial
            y["hp_spent"] = max(
                0, initial - min(final, self.minimum if self.minimum is not None else final)
            )
            if self.inputs.get("max_health"):
                y["health_change"] = y["health_delta"] / self.inputs["max_health"]
        return Example(COMMIT, self.inputs, y, opponent=self.name)

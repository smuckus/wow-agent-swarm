"""Bounded per-character estimates from dispatched contact tactics."""

from __future__ import annotations

import math
from collections import Counter, defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from wowswarm.client.item_context import STAT_NAMES, WEAPON_PROFICIENCIES

from .tactic_learning import similarity

if TYPE_CHECKING:
    from .encounters import EncounterContext

_HISTORY = 512
_WEAPON_SLOTS = ("main_hand", "off_hand", "ranged")
_ATTRIBUTES = ("strength", "agility", "stamina", "intellect", "spirit")
_METRICS = (
    "survival",
    "kill_probability",
    "kill_seconds",
    "health_left",
    "resource_left",
    "ready_probability",
    "ready_seconds",
    "recovery_seconds",
    "interrupt_probability",
)
_NUMERIC_WIDTHS = {
    "level": (3, 0),
    "target_health": (15, 0.5),
    "armor": (15, 0.35),
    **{name: (4, 0.3) for name in _ATTRIBUTES},
    **{f"{slot}_dps": (1, 0.3) for slot in _WEAPON_SLOTS},
    **{f"{slot}_seconds": (0.45, 0) for slot in _WEAPON_SLOTS},
    **{f"{slot}_skill": (10, 0) for slot in _WEAPON_SLOTS},
}
_CATEGORICAL = ("style", "power_type", "broken_slots", *(f"{s}_type" for s in _WEAPON_SLOTS))
_WEAPON_FEATURES = tuple(
    f"{slot}_{key}" for slot in _WEAPON_SLOTS for key in ("type", "dps", "seconds", "skill")
)
_CENSORED_OUTCOMES = {
    "character_changed",
    "character_unavailable",
    "disconnected",
    "encounter_elapsed",
    "observation_gap",
    "session_ended",
}


def _number(value):
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def _fraction(state, key):
    value = _number(state.get(key))
    maximum = _number(state.get(f"max_{key}"))
    return min(value / maximum, 1) if value is not None and maximum else None


def _guid(value):
    """Combat events use hex strings while XP and quest packets use integers."""
    if type(value) is int:
        return value or None
    if isinstance(value, str) and value:
        if value.startswith(("0x", "0X")):
            try:
                return int(value, 16) or None
            except ValueError:
                return None
        return value
    return None


def _kill_time(record, target, start, end):
    if target is None:
        return None
    for event in record.get("progress", ()):
        at = event.get("at")
        if at is None or not start <= at <= end:
            continue
        evidence = event.get("evidence") or {}
        if event.get("kind") == "xp_gained":
            if (
                evidence.get("exp_type") in (None, "kill")
                and (evidence.get("total_exp") or 0) > 0
                and _guid(evidence.get("target")) == target
            ):
                return at - start
        elif event.get("kind") == "quest_kill" and _guid(evidence.get("guid")) == target:
            return at - start
    return None


def _equipment(snapshot):
    return {
        slot: item
        for item in snapshot.get("equipment") or ()
        if isinstance(item, Mapping) and (slot := item.get("slot_name"))
    }


def _weapon_features(equipment, skills):
    result = {}
    for slot in _WEAPON_SLOTS:
        item = equipment.get(slot) or {}
        subtype = (item.get("subtype") or "").casefold().removesuffix(" armor")
        if subtype:
            result[f"{slot}_type"] = subtype
        elif slot not in equipment:
            result[f"{slot}_type"] = "empty"
        if (skill_id := WEAPON_PROFICIENCIES.get(subtype)) is not None:
            skill = _number(skills.get(skill_id, skills.get(str(skill_id))))
            if skill is not None:
                result[f"{slot}_skill"] = skill
        if (delay := _number(item.get("weapon_delay_ms"))) and (damage := item.get("damage")):
            dps = sum(low + high for low, high, _ in damage) * 500 / delay
            result[f"{slot}_dps"] = 0 if item.get("broken") else round(dps, 2)
            result[f"{slot}_seconds"] = delay / 1000
    result["broken_slots"] = sorted(slot for slot, item in equipment.items() if item.get("broken"))
    return result


def _tooltip_stats(items):
    """Sum the observed stats of the slots involved in a projected swap."""
    stats = Counter()
    for item in items:
        if item.get("broken"):
            continue
        for key, amount in item.get("stat_bonuses", ()):
            stats[STAT_NAMES.get(key, f"stat_{key}")] += amount
        for index, amount in enumerate(item.get("resistances") or ()):
            stats["armor" if index == 0 else f"resistance_{index}"] += amount
    return stats


def _feature_weight(actual, expected):
    cost = missing = 0.0
    for key, (width, relative) in _NUMERIC_WIDTHS.items():
        a, b = actual.get(key), expected.get(key)
        if a is not None and b is not None:
            cost += min(5, ((a - b) / max(width, relative * max(a, b))) ** 2)
        elif a != b:
            missing += 0.25
    for key in _CATEGORICAL:
        a, b = actual.get(key), expected.get(key)
        if a != b:
            if a is None or b is None:
                missing += 0.25
            else:
                cost += 1.4
    return math.exp(-0.5 * (cost + min(1.6, missing)))


@dataclass(frozen=True, slots=True)
class _Contact:
    context: EncounterContext
    features: dict
    values: dict


class CombatCost:
    """Predict an opening and its follow-up from similar observed contacts.

    Health and resource outcomes include zero usable bars on death. Kill and
    readiness times are conditional on seeing those receipts. Their probabilities
    and individual evidence weights report how often timings could be observed.
    """

    def __init__(self):
        self._contacts = {tactic: deque(maxlen=_HISTORY) for tactic in ("fight", "retreat")}
        self._styles = deque(maxlen=12)

    @staticmethod
    def is_ready(character: Mapping) -> bool:
        """An alive, out-of-combat character with sufficient health and power."""
        if character.get("alive") is not True or character.get("in_combat") is not False:
            return False
        if (_fraction(character, "health") or 0) < 0.8:
            return False
        power = character.get("power_type")
        return power == "rage" or (
            power in {"mana", "energy"} and (_fraction(character, power) or 0) >= 0.5
        )

    def features(self, snapshot: Mapping, target: str | None = None) -> dict:
        """Extract compact, JSON-compatible observations available before dispatch."""
        character = snapshot.get("character") or {}
        sheet = character.get("sheet") or {}
        attributes = sheet.get("attributes") or {}
        enemy_guid = _guid(target)
        enemy = (
            next(
                (
                    row
                    for row in snapshot.get("nearby") or ()
                    if _guid(row.get("guid")) == enemy_guid
                ),
                {},
            )
            if enemy_guid is not None
            else {}
        )
        result = {
            key: value
            for key, raw in {
                "level": character.get("level"),
                "target_health": enemy.get("health"),
                "armor": sheet.get("armor"),
                **{name: attributes.get(name) for name in _ATTRIBUTES},
            }.items()
            if (value := _number(raw)) is not None
        }
        if (power := character.get("power_type")) in {"mana", "rage", "energy"}:
            result["power_type"] = power
        if snapshot.get("active_cast") or snapshot.get("channel"):
            result["style"] = "spell"
        elif self._styles:
            counts = Counter(self._styles)
            result["style"] = counts.most_common(1)[0][0] if len(counts) == 1 else "mixed"
        if snapshot.get("equipment") is not None:
            result.update(
                _weapon_features(_equipment(snapshot), snapshot.get("weapon_skills") or {})
            )
        return result

    def update(self, record: dict) -> None:
        """Learn once per observed, first-life contact opening."""
        from .encounters import EncounterContext

        if not record.get("learnable", True) or record.get("began_dead"):
            return
        contact_at = record.get("contact_at")
        if contact_at is None:
            return
        choices = [
            choice
            for choice in record.get("choices", ())
            if choice.get("context", {}).get("phase") == "contact"
            and choice.get("preceding_deaths", 0) == 0
        ]
        if not choices:
            return
        opening = choices[0]
        tactic = opening.get("tactic")
        if tactic not in self._contacts:
            return
        if opening.get("basis") in {"forced_safety", "failed_fight", "continuation"}:
            return
        if record.get("schema_version", 1) == 1 and tactic == "retreat":
            # Version one could record fallback retreats as if they were the opening.
            return
        outcome = record.get("outcome")
        start = opening["at"]
        end = record["duration_seconds"]
        handoff = next((row["at"] for row in choices[1:] if row["tactic"] != tactic), None)
        deaths = record.get("deaths") or ()
        death_at = deaths[0]["at"] if deaths else None
        if death_at is not None and death_at < start:
            return
        if handoff is not None and death_at is not None and handoff <= death_at:
            death_at = None
        clearance = record.get("clearance_at")
        cleared = (
            handoff is None
            and not deaths
            and clearance is not None
            and start <= clearance <= end
            and record.get("survived_clearance") is True
        )
        values = {}
        features = dict(opening.get("combat_features") or {})
        power = features.get("power_type") or (
            record.get("contact_position_and_resources") or {}
        ).get("power_type")
        if power in {"mana", "rage", "energy"}:
            features["power_type"] = power
        if death_at is not None:
            values.update(survival=0, health_left=0, ready_probability=0)
            if power in {"mana", "rage", "energy"}:
                values["resource_left"] = 0
        if cleared:
            values["survival"] = 1
            state = record.get("combat_clearance_state") or {}
            for key, resource in (("health_left", "health"), ("resource_left", power)):
                if resource and (remaining := _fraction(state, resource)) is not None:
                    values[key] = remaining
            ready_at = record.get("combat_ready_at")
            if ready_at is not None and clearance <= ready_at <= end:
                values.update(
                    ready_probability=1,
                    ready_seconds=ready_at - start,
                    recovery_seconds=ready_at - clearance,
                )
            elif outcome == "followup_elapsed" and state:
                # With this window fully observed, the readiness threshold was never reached.
                values["ready_probability"] = 0
        target = _guid(opening.get("target"))
        if handoff is not None or cleared or death_at is not None:
            values["interrupt_probability"] = int(handoff is not None)
        if handoff is None and opening.get("superseded"):
            # A saturated choices log can omit the transition's timestamp.
            values = {"interrupt_probability": 1}
        elif tactic == "fight" and target is not None:
            target_switch = next(
                (
                    row["at"]
                    for row in choices[1:]
                    if row.get("target") and _guid(row["target"]) != target
                ),
                None,
            )
            stop = min(
                at
                for at in (end, death_at, clearance if cleared else None, handoff, target_switch)
                if at is not None
            )
            if (seconds := _kill_time(record, target, max(start, contact_at), stop)) is not None:
                values.update(kill_seconds=seconds + max(0, contact_at - start), kill_probability=1)
            elif (
                death_at is not None
                or handoff is not None
                or target_switch is not None
                or (cleared and outcome not in _CENSORED_OUTCOMES)
            ):
                values["kill_probability"] = 0
        self._contacts[tactic].append(
            _Contact(EncounterContext(**opening["context"]), features, values)
        )
        first_attack = record.get("first_observed_attack") or {}
        if (
            tactic == "fight"
            and target is not None
            and _guid(first_attack.get("target")) == target
            and (kind := first_attack.get("kind")) in {"melee", "spell_damage"}
        ):
            self._styles.append("melee" if kind == "melee" else "spell")

    def estimate(self, context: EncounterContext, tactic: str, features: Mapping) -> dict:
        """Return fractions and seconds with separately weighted support for each metric."""
        return self._estimate(context, tactic, features)

    def _estimate(self, context, tactic, features, *, required=None):
        totals = defaultdict(float)
        weights = defaultdict(float)
        opportunities = censored = 0
        for row in self._contacts.get(tactic, ()):
            if required and any(row.features.get(key) != features.get(key) for key in required):
                continue
            weight = similarity(context, row.context) * _feature_weight(row.features, features)
            if weight < 0.08:
                continue
            opportunities += 1
            censored += "survival" not in row.values
            for key, value in row.values.items():
                if key == "resource_left" and row.features.get("power_type") != features.get(
                    "power_type"
                ):
                    continue
                totals[key] += weight * value
                weights[key] += weight
        result = {
            key: round(totals[key] / weights[key], 3) if weights[key] else None for key in _METRICS
        }
        survival = result["survival"]
        return result | {
            "death_probability": round(1 - survival, 3) if survival is not None else None,
            "support": round(weights["survival"], 3),
            "metric_support": {key: round(weights[key], 3) for key in _METRICS},
            "observations": opportunities,
            "censored": censored,
        }

    def gear_options(
        self,
        snapshot: Mapping,
        context: EncounterContext | None = None,
        target: str | None = None,
    ) -> list[dict]:
        """Show observed feature changes and contact estimates for supported swaps."""
        if snapshot.get("equipment") is None:
            return []
        equipment = _equipment(snapshot)
        current = self.features(snapshot, target)
        skills = snapshot.get("weapon_skills") or {}
        inventory = {
            (row.get("entry"), row.get("name")): row
            for row in snapshot.get("inventory") or ()
            if not row.get("broken") and not row.get("equipped_bag")
        }
        result = []
        for option in snapshot.get("equipment_options") or ():
            if option.get("eligibility") != "eligible":
                continue
            item = inventory.get((option.get("entry"), option.get("name")))
            if item is None:
                continue
            for slot in option.get("slots", ()):
                if slot == "bag" or (
                    slot == "off_hand"
                    and (equipment.get("main_hand") or {}).get("inventory_type") == 17
                ):
                    continue
                projected = dict(equipment)
                affected = {slot}
                if item.get("inventory_type") == 17:
                    affected.add("off_hand")
                    projected.pop("off_hand", None)
                projected[slot] = item
                old_items = [equipment[s] for s in affected if s in equipment]
                removed = _tooltip_stats(old_items)
                added = _tooltip_stats((item,))
                delta = {key: added[key] - removed[key] for key in added.keys() | removed.keys()}
                candidate = {
                    key: value for key, value in current.items() if key not in _WEAPON_FEATURES
                } | _weapon_features(projected, skills)
                for key in (*_ATTRIBUTES, "armor"):
                    if key in candidate:
                        candidate[key] = max(0, candidate[key] + delta.get(key, 0))
                changes = {
                    key: {"before": current.get(key), "after": candidate.get(key)}
                    for key in current.keys() | candidate.keys()
                    if current.get(key) != candidate.get(key)
                }
                if not changes:
                    continue
                row = {
                    "name": option.get("name"),
                    "entry": option.get("entry"),
                    "slot": slot,
                    "affected_slots": sorted(affected),
                    "feature_changes": changes,
                }
                if (
                    context is not None
                    and all(k in (*_ATTRIBUTES, "armor") or not v for k, v in delta.items())
                    and all(
                        not affected_item.get("item_spells") and affected_item.get("requirements")
                        for affected_item in (*old_items, item)
                    )
                    and not delta.get("agility")
                    and all(not delta.get(key) or key in current for key in (*_ATTRIBUTES, "armor"))
                ):
                    required = {*changes, *[f"{s}_type" for s in _WEAPON_SLOTS]}
                    baseline = self._estimate(context, "fight", current, required=required)
                    alternative = self._estimate(context, "fight", candidate, required=required)
                    if min(baseline["support"], alternative["support"]) >= 2:
                        row["current_estimate"] = baseline
                        row["estimate"] = alternative
                result.append(row)
        return result

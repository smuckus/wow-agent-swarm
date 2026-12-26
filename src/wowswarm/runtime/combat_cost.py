"""Bounded per-character estimates from dispatched contact tactics."""

from __future__ import annotations

import math
from collections import Counter, defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from wowswarm.client.item_context import STAT_NAMES, WEAPON_PROFICIENCIES

from .tactic_learning import similarity

if TYPE_CHECKING:
    from .encounters import EncounterContext

_HISTORY = 512
_ENEMY_PRIOR_WEIGHT = 1.25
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
    "unsustainable_probability",
    "damage_fraction",
    "enemy_damage_fraction",
    "handoff_health_left",
    "damage_taken_per_second",
    "damage_dealt_per_second",
    "seconds_between_hits",
    "damage_per_hit",
    "damage_per_bar",
)
_RATE_FIELDS = (
    "damage_taken_per_second",
    "damage_dealt_per_second",
    "seconds_between_hits",
    "damage_per_hit",
    "damage_per_bar",
)
# Keep a buffer for escaping. The standing low-health rules still apply independently.
ESCAPE_RESERVE = 0.30
_NUMERIC_WIDTHS = {
    "level": (3, 0),
    "max_health": (20, 0.25),
    "max_power": (20, 0.25),
    "target_level": (2, 0),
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
_EMERGENCY_HANDOFFS = {"failed_fight", "forced_safety"}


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


def _same_enemy(actual, expected):
    """Creature entries persist across respawns. Use an observed name if one is missing."""
    entry = actual.get("target_entry")
    other_entry = expected.get("target_entry")
    if entry and other_entry:
        return entry == other_entry
    name = actual.get("target_name")
    return bool(name and name == expected.get("target_name"))


def _combat_receipts(opening, features, start, stop):
    """Measure the observed opening window, including fights that had to be abandoned."""
    values = {}
    max_health = _number(opening.get("max_health")) or features.get("max_health")
    taken = _number(opening.get("damage_taken"))
    if max_health and taken is not None:
        values["damage_fraction"] = taken / max_health
    enemy_damage = _number(opening.get("enemy_damage"))
    if max_health and enemy_damage is not None:
        values["enemy_damage_fraction"] = enemy_damage / max_health
    health = _number(opening.get("health_at_handoff"))
    if max_health and health is not None:
        values["handoff_health_left"] = min(1, health / max_health)
    segment = opening.get("exchange")
    if segment:
        opening = {**opening, **segment}
        start = max(start, segment["at"])
        enemy_damage = segment["enemy_damage"]
    seconds = stop - start
    hits = _number(opening.get("hits_taken"))
    if seconds >= 1:
        incoming = enemy_damage if enemy_damage is not None else taken
        outgoing = _number(opening.get("damage_dealt"))
        for direction, damage in (("taken", incoming), ("dealt", outgoing)):
            count = _number(opening.get(f"hits_{direction}"))
            if count == 0:
                values[f"damage_{direction}_per_second"] = 0
            elif count is not None and damage is not None:
                values[f"damage_{direction}_per_second"] = damage / seconds
    first = _number(opening.get("first_hit_at"))
    last = _number(opening.get("last_hit_at"))
    if (
        hits
        and hits > 1
        and first is not None
        and last is not None
        and start <= first < last <= stop
    ):
        values["seconds_between_hits"] = (last - first) / (hits - 1)
        if enemy_damage:
            values["damage_per_hit"] = enemy_damage / hits
    # NPC bars can be percentages. Calibrate against the damage this character
    # actually dealt, without assuming 100 on the wire means 100 hit points.
    maximum = features.get("target_max_health")
    initial = opening.get("initial_health", features.get("target_health"))
    final = opening.get("last_target_health")
    if maximum and maximum != 100:
        # The server masks ordinary hostile health with a maximum of 100.
        values["damage_per_bar"] = maximum
    elif (
        maximum
        and initial
        and final is not None
        and initial - final >= 0.10 * maximum
        and (opening.get("hits_dealt") or 0) >= 2
        and opening.get("damage_dealt")
        and not opening.get("assisted")
    ):
        values["damage_per_bar"] = opening["damage_dealt"] * maximum / (initial - final)
    return values


def project_exchange(rates, health, maximum, remaining):
    """Project the health reserve on finishing the visible part of one opponent's bar."""
    if (
        not maximum
        or health is None
        or not remaining
        or not all(rates.get(k) for k in _RATE_FIELDS)
    ):
        return {}
    # Cadence corrects for partial swings at the edges of short windows.
    incoming = (
        rates["damage_taken_per_second"] + rates["damage_per_hit"] / rates["seconds_between_hits"]
    ) / 2
    seconds = remaining * rates["damage_per_bar"] / rates["damage_dealt_per_second"]
    loss = incoming * seconds / maximum
    return dict(
        incoming_dps=round(incoming, 3),
        remaining_seconds=round(seconds, 2),
        projected_health_left=round(max(0, health - loss), 3),
    )


def live_exchange(opening, character, enemy, elapsed):
    """Update only from distinct observed hits. Repeated scheduler polls add no evidence."""
    features = opening.get("combat_features") or {}
    maximum = features.get("target_max_health")
    remaining = _fraction(enemy, "health")
    segment = opening.get("exchange") or opening
    hits = segment.get("hits_taken", 0)
    if (
        hits < 3
        or not remaining
        or not maximum
        or enemy.get("max_health") != maximum
        or opening.get("assisted")
        or not enemy.get("alive")
        or elapsed - segment["at"] < 4
    ):
        return {}
    window = dict(opening, last_target_health=enemy["health"])
    rates = _combat_receipts(window, features, opening["at"], elapsed)
    if (
        not segment.get("hits_dealt")
        and elapsed - segment["at"] >= 8
        and remaining >= 0.95
        and rates.get("seconds_between_hits", 0) >= 0.5
        and character.get("max_health")
        and segment.get("enemy_damage", 0) >= 0.20 * character["max_health"]
    ):
        return {
            "no_damage_dealt": True,
            "incoming_dps": round(rates["damage_taken_per_second"], 3),
            "projected_health_left": 0,
        }
    if not all(rates.get(k) for k in _RATE_FIELDS) or rates["seconds_between_hits"] < 0.5:
        return {}
    prior = opening.get("predictions", {}).get("fight", {})
    # At most two earlier hits' worth of evidence. The current fight quickly dominates.
    weight = min(2, prior.get("rate_support", 0))
    if weight and all(prior.get(k) for k in _RATE_FIELDS):
        for key in _RATE_FIELDS:
            rates[key] = (rates[key] * hits + prior[key] * weight) / (hits + weight)
    if maximum != 100:
        rates["damage_per_bar"] = maximum
    return project_exchange(
        rates, _fraction(character, "health"), character.get("max_health"), remaining
    )


def _fight_values(record, choices, features, handoff, death_at, clearance):
    opening = choices[0]
    target = _guid(opening.get("target"))
    start = max(opening["at"], record["contact_at"])
    handoff_unlogged = handoff is None and opening.get("superseded")
    target_switch = next(
        (
            choice["at"]
            for choice in choices[1:]
            if target is not None and choice.get("target") and _guid(choice["target"]) != target
        ),
        None,
    )
    stop = min(
        at
        for at in (
            record["duration_seconds"],
            death_at,
            clearance,
            handoff["at"] if handoff else None,
            target_switch,
        )
        if at is not None
    )
    kill = _kill_time(record, target, start, stop) if not handoff_unlogged else None
    if kill is not None:
        stop = start + kill
    values = _combat_receipts(opening, features, start, start if handoff_unlogged else stop)
    if kill is not None:
        values.update(kill_seconds=kill + start - opening["at"], kill_probability=1)
    elif (
        target is not None
        and not handoff_unlogged
        and (
            death_at is not None
            or handoff is not None
            or target_switch is not None
            or (clearance is not None and record.get("outcome") not in _CENSORED_OUTCOMES)
        )
    ):
        values["kill_probability"] = 0

    handoff_in_scope = target_switch is None or (handoff and handoff["at"] <= target_switch)
    death_in_scope = death_at is not None and (target_switch is None or death_at <= target_switch)
    if not handoff_in_scope:
        values.pop("handoff_health_left", None)
    low_health = values.get("handoff_health_left", 1) <= 0.35
    emergency = handoff_in_scope and handoff and handoff.get("basis") in _EMERGENCY_HANDOFFS
    if emergency or low_health or (death_in_scope and not handoff_unlogged):
        values["unsustainable_probability"] = 1
    elif clearance is not None and kill is not None:
        values["unsustainable_probability"] = 0
    return values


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
    Fatal and emergency-interrupted openings can establish enemy difficulty
    before there is enough evidence to estimate a time to kill.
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
                "max_health": character.get("max_health"),
                "target_level": enemy.get("level"),
                "target_health": enemy.get("health"),
                "target_max_health": enemy.get("max_health"),
                "armor": sheet.get("armor"),
                **{name: attributes.get(name) for name in _ATTRIBUTES},
            }.items()
            if (value := _number(raw)) is not None
        }
        if entry := _number(enemy.get("entry")):
            result["target_entry"] = entry
        if isinstance(name := enemy.get("name"), str) and name.strip():
            result["target_name"] = " ".join(name.casefold().split())[:64]
        if (power := character.get("power_type")) in {"mana", "rage", "energy"}:
            result["power_type"] = power
            if maximum := _number(character.get(f"max_{power}")):
                result["max_power"] = maximum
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
        handoff_choice = next((row for row in choices[1:] if row["tactic"] != tactic), None)
        handoff = handoff_choice["at"] if handoff_choice else None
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
        if tactic == "fight":
            values.update(
                _fight_values(
                    record,
                    choices,
                    features,
                    handoff_choice,
                    death_at,
                    clearance if cleared else None,
                )
            )
        context = EncounterContext(**opening["context"])
        if tactic == "fight":
            context = replace(context, exit_kind="unknown")
        self._contacts[tactic].append(_Contact(context, features, values))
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

    def enemy_difficulty(self, context: EncounterContext, features: Mapping) -> dict:
        """Forecast committing to this opponent before approach, pull, or contact."""
        contact = replace(context, phase="contact", threat_count=max(1, context.threat_count))
        estimate = self._estimate(contact, "fight", features)
        maximum = features.get("target_max_health")
        remaining = (features.get("target_health") or 0) / maximum if maximum else None
        if estimate["rate_support"]:
            if maximum and maximum != 100:
                estimate["damage_per_bar"] = maximum
            estimate.update(
                project_exchange(
                    estimate, context.health_fraction, features.get("max_health"), remaining
                )
            )
        return estimate | {"support": estimate["metric_support"]["unsustainable_probability"]}

    def _estimate(self, context, tactic, features, *, required=None):
        if tactic == "fight":
            context = replace(context, exit_kind="unknown")
        other_totals = defaultdict(float)
        other_weights = defaultdict(float)
        enemy_totals = defaultdict(float)
        enemy_weights = defaultdict(float)
        opportunities = censored = enemy_observations = 0
        rate_support = 0.0
        known_enemy = tactic == "fight" and (
            features.get("target_entry") or features.get("target_name")
        )
        for row in self._contacts.get(tactic, ()):
            if required and any(row.features.get(key) != features.get(key) for key in required):
                continue
            weight = similarity(context, row.context) * _feature_weight(row.features, features)
            if weight < 0.08:
                continue
            opportunities += 1
            censored += "survival" not in row.values
            same_enemy = known_enemy and _same_enemy(row.features, features)
            enemy_observations += bool(same_enemy)
            if same_enemy and all(row.values.get(k) for k in _RATE_FIELDS):
                rate_support += weight
            totals = enemy_totals if same_enemy else other_totals
            weights = enemy_weights if same_enemy else other_weights
            for key, value in row.values.items():
                if key == "resource_left" and row.features.get("power_type") != features.get(
                    "power_type"
                ):
                    continue
                totals[key] += weight * value
                weights[key] += weight
        result = {}
        support = {}
        enemy_support = enemy_weights["unsustainable_probability"]
        for key in _METRICS:
            local_weight = enemy_weights[key]
            prior_weight = other_weights[key]
            if known_enemy:
                # General fights provide a small prior. Repeated opponent-specific
                # results with no observed timings leave those timings unknown.
                prior_weight = min(prior_weight, _ENEMY_PRIOR_WEIGHT)
                if key in _RATE_FIELDS and rate_support:
                    # A different species can have a very different health pool.
                    prior_weight = 0
                if not local_weight and enemy_support >= 2:
                    prior_weight = 0
            combined = local_weight + prior_weight
            prior_total = (
                other_totals[key] * prior_weight / other_weights[key] if prior_weight else 0
            )
            result[key] = (
                round((enemy_totals[key] + prior_total) / combined, 3) if combined else None
            )
            support[key] = round(combined, 3)
        survival = result["survival"]
        return result | {
            "death_probability": round(1 - survival, 3) if survival is not None else None,
            "support": support["survival"],
            "metric_support": support,
            "observations": opportunities,
            "censored": censored,
            "enemy_support": round(enemy_support, 3),
            "rate_support": round(rate_support, 3),
            "enemy_observations": enemy_observations,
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

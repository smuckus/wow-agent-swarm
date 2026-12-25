import json
from dataclasses import asdict, replace

from wowswarm.runtime.combat_cost import CombatCost
from wowswarm.runtime.encounters import EncounterContext

CONTACT = EncounterContext("contact", 1, 0, 0.9, 0.8, "traversed")
TARGET = "0x000000000000002A"


def record(*, features=None, tactic="fight", **changes):
    opening = {
        "context": asdict(CONTACT),
        "tactic": tactic,
        "target": TARGET,
        "at": 3,
        "basis": "assigned",
        "preceding_deaths": 0,
    }
    if features is not None:
        opening["combat_features"] = features
    return {
        "schema_version": 2,
        "contact_at": 2,
        "duration_seconds": 30,
        "choices": [opening],
        "deaths": [],
        "clearance_at": 14,
        "survived_clearance": True,
        "outcome": "returned_to_work",
        "progress_known": True,
        "progress": [],
        **changes,
    }


def xp(target=42, *, exp_type="kill", at=10):
    return {
        "kind": "xp_gained",
        "at": at,
        "evidence": {"target": target, "exp_type": exp_type, "total_exp": 30},
    }


def test_death_counts_in_health_and_readiness_and_kill_time_has_its_own_support():
    model = CombatCost()
    power = {"power_type": "mana"}
    model.update(
        record(
            features=power,
            progress=[xp()],
            combat_clearance_state={"health": 80, "max_health": 100, "mana": 20, "max_mana": 50},
            combat_ready_at=20,
        )
    )
    model.update(
        record(
            features=power,
            deaths=[{"at": 7}],
            outcome="session_ended",
            # Even after a later resurrection this life was lost before clearance.
            combat_ready_at=22,
            progress=[xp(at=20)],
        )
    )
    stats = model.estimate(CONTACT, "fight", power)
    assert stats["survival"] == stats["death_probability"] == 0.5
    assert stats["kill_probability"] == stats["ready_probability"] == 0.5
    assert stats["health_left"] == 0.4
    assert stats["resource_left"] == 0.2
    assert stats["kill_seconds"] == 7
    assert stats["ready_seconds"] == 17
    assert stats["recovery_seconds"] == 6
    assert stats["metric_support"]["kill_seconds"] == stats["metric_support"]["ready_seconds"] == 1
    assert stats["support"] == stats["metric_support"]["health_left"] == 2


def test_censoring_keeps_completed_receipts_and_ignores_synthetic_progress():
    model = CombatCost()
    model.update(
        record(
            outcome="session_ended",
            survived_clearance=False,
            clearance_at=None,
            progress_known=False,
            progress=[xp(0), xp(41), xp(exp_type="non_kill"), {"kind": "quest_complete", "at": 8}],
        )
    )
    model.update(
        record(
            outcome="session_ended",
            progress_known=False,
            progress=[{"kind": "quest_kill", "at": 13, "evidence": {"guid": TARGET}}],
        )
    )
    stats = model.estimate(CONTACT, "fight", {})
    assert stats["support"] == stats["censored"] == 1
    assert stats["survival"] == 1
    assert stats["kill_seconds"] == 10
    assert stats["kill_probability"] == 1
    assert stats["metric_support"]["kill_probability"] == 1
    assert stats["ready_seconds"] is None


def test_no_verified_kill_and_unobserved_recovery_are_distinct():
    model = CombatCost()
    model.update(record(progress=[xp(100), xp(0)], outcome="next_approach", progress_known=False))
    model.update(
        record(
            outcome="followup_elapsed",
            combat_clearance_state={"health": 30, "max_health": 100},
        )
    )
    stats = model.estimate(CONTACT, "fight", {})
    assert stats["survival"] == 1
    assert stats["kill_probability"] == 0
    assert stats["kill_seconds"] is None
    assert stats["health_left"] == 0.3
    assert stats["ready_probability"] == 0
    assert stats["metric_support"]["ready_probability"] == 1
    assert stats["ready_seconds"] is None


def test_handoff_and_forced_retreat_are_separate_from_completed_openings():
    model = CombatCost()
    interrupted = record(progress=[xp()], combat_ready_at=20)
    retreat = interrupted["choices"][0] | {"tactic": "retreat", "at": 8, "basis": "forced_safety"}
    interrupted["choices"].append(retreat)
    model.update(interrupted)
    model.update(record(tactic="retreat", choices=[retreat]))
    model.update(record(tactic="retreat", schema_version=1))
    stats = model.estimate(CONTACT, "fight", {})
    assert stats["support"] == 0
    assert stats["censored"] == stats["interrupt_probability"] == 1
    assert stats["survival"] is stats["health_left"] is stats["ready_seconds"] is None
    assert stats["kill_probability"] == 0
    assert model.estimate(CONTACT, "retreat", {})["observations"] == 0


def weapon(entry, *, subtype="one-handed mace", damage=4, slot="main_hand", **changes):
    return {
        "name": f"Weapon {entry}",
        "entry": entry,
        "category": "Weapon",
        "subtype": subtype,
        "slot_name": slot,
        "inventory_type": 21,
        "weapon_delay_ms": 2000,
        "damage": [(damage, damage, 0)],
        "requirements": {"level": 1},
        **changes,
    }


def loadout(main, *additional):
    return {
        "character": {
            "level": 5,
            "power_type": "mana",
            "sheet": {"armor": 37, "attributes": {"intellect": 15}},
        },
        "nearby": [{"guid": TARGET, "health": 69}],
        "equipment": [None, main, *additional],
        "weapon_skills": {54: 22, 160: 1},
    }


def test_features_use_exact_weapon_skill_speed_wear_and_target_without_identity():
    model = CombatCost()
    state = loadout(weapon(1), weapon(3, slot="off_hand", broken=True))
    state["active_cast"] = {"spell": 1}
    features = model.features(state, TARGET)
    assert features["main_hand_skill"] == 22
    assert features["main_hand_dps"] == features["main_hand_seconds"] == 2
    assert features["off_hand_dps"] == 0
    assert features["broken_slots"] == ["off_hand"]
    assert features["style"] == "spell"
    assert features["target_health"] == 69
    assert TARGET not in json.dumps(features, allow_nan=False)
    model.update(record(progress=[xp()]))
    assert model.estimate(CONTACT, "fight", features)["kill_seconds"] == 7


def test_gear_swaps_require_evidence_for_each_loadout_and_remove_the_offhand():
    model = CombatCost()
    main, off = weapon(1), weapon(2, slot="off_hand")
    twohand = weapon(3, subtype="two-handed mace", inventory_type=17, damage=12)
    state = loadout(main, off) | {
        "inventory": [twohand],
        "equipment_options": [
            {"entry": 3, "name": "Weapon 3", "slots": ["main_hand"], "eligibility": "eligible"}
        ],
    }
    projected = model.features(loadout(twohand), TARGET)
    base = model.features(state, TARGET)
    for _ in range(3):
        model.update(record(features=base, progress=[xp(at=11)]))
    [option] = model.gear_options(state, CONTACT, TARGET)
    assert option["affected_slots"] == ["main_hand", "off_hand"]
    assert option["feature_changes"]["main_hand_skill"] == {"before": 22, "after": 1}
    assert option["feature_changes"]["off_hand_type"] == {
        "before": "one-handed mace",
        "after": "empty",
    }
    assert "estimate" not in option

    for _ in range(3):
        model.update(record(features=projected, progress=[xp(at=9)]))
    [option] = model.gear_options(state, CONTACT, TARGET)
    assert option["current_estimate"]["kill_seconds"] == 8
    assert option["estimate"]["kill_seconds"] == 6


def test_readiness_uses_observed_health_and_resource_type():
    state = {
        "alive": True,
        "in_combat": False,
        "health": 80,
        "max_health": 100,
        "mana": 25,
        "max_mana": 50,
        "power_type": "mana",
    }
    assert CombatCost.is_ready(state)
    assert not CombatCost.is_ready(state | {"in_combat": True})
    assert not CombatCost.is_ready(state | {"mana": 24})
    assert CombatCost.is_ready(state | {"power_type": "rage", "mana": 0})


def enemy_state(target, entry, name, *, player_level=5, max_health=100, max_mana=100):
    return {
        "character": {
            "level": player_level,
            "max_health": max_health,
            "power_type": "mana",
            "max_mana": max_mana,
        },
        "nearby": [{"guid": target, "entry": entry, "name": name, "level": 5, "health": 140}],
    }


def tunneler_intervention(model, target):
    features = model.features(enemy_state(target, 201, "Kobold Tunneler"), target)
    attempt = record(features=features)
    opening = attempt["choices"][0]
    opening.update(
        target=target,
        max_health=100,
        health_at_handoff=28,
        damage_taken=72,
        enemy_damage=54,
        damage_dealt=32,
        hits_taken=3,
        hits_dealt=2,
        first_hit_at=5,
        last_hit_at=11,
        superseded=True,
    )
    attempt["choices"].append(opening | {"tactic": "retreat", "at": 15, "basis": "forced_safety"})
    return attempt


def test_repeated_tunneler_interventions_outweigh_worker_wins_before_approach():
    model = CombatCost()
    worker = model.features(enemy_state(TARGET, 200, "Kobold Worker"), TARGET)
    for _ in range(25):
        model.update(record(features=worker, progress=[xp()]))
    for guid in ("0x2B", "0x2C", "0x2D", "0x2E"):
        model.update(tunneler_intervention(model, guid))

    next_target = "0x2F"
    features = model.features(enemy_state(next_target, 201, "Kobold Tunneler"), next_target)
    assert features["target_entry"] == 201
    assert features["target_level"] == 5
    assert features["target_name"] == "kobold tunneler"
    assert next_target not in json.dumps(features)
    approach = replace(CONTACT, phase="approach", threat_count=0)
    stats = model.enemy_difficulty(approach, features)
    assert stats["enemy_support"] == stats["enemy_observations"] == 4
    assert stats["unsustainable_probability"] > 0.75
    assert stats["damage_fraction"] == 0.72
    assert stats["enemy_damage_fraction"] == 0.54
    assert stats["handoff_health_left"] == 0.28
    assert stats["seconds_between_hits"] == 3
    assert stats["damage_taken_per_second"] == 4.5
    assert stats["damage_dealt_per_second"] == 2.667
    assert stats["kill_seconds"] is stats["survival"] is None
    assert model.estimate(CONTACT, "fight", features)["kill_probability"] < 0.25

    worker_stats = model.enemy_difficulty(approach, worker)
    assert worker_stats["enemy_support"] == 25
    assert worker_stats["unsustainable_probability"] < 0.05
    assert worker_stats["kill_seconds"] == 7


def test_enemy_difficulty_adapts_to_observed_player_power_and_level():
    model = CombatCost()
    for guid in ("0x2B", "0x2C", "0x2D", "0x2E"):
        model.update(tunneler_intervention(model, guid))
    stronger = model.features(
        enemy_state(TARGET, 201, "Kobold Tunneler", player_level=10, max_health=410, max_mana=310),
        TARGET,
    )
    context = replace(CONTACT, level_delta=-5)
    assert model.enemy_difficulty(context, stronger)["enemy_support"] == 0

    attempt = record(features=stronger, progress=[xp()])
    attempt["choices"][0]["context"] = asdict(context)
    model.update(attempt)
    stats = model.enemy_difficulty(context, stronger)
    assert stats["enemy_support"] == 1
    assert stats["unsustainable_probability"] == 0


def test_exit_knowledge_changes_retreat_support_without_changing_fight_difficulty():
    model = CombatCost()
    attempt = tunneler_intervention(model, TARGET)
    features = attempt["choices"][0]["combat_features"]
    model.update(attempt)
    model.update(record(features=features, tactic="retreat"))
    unknown = replace(CONTACT, exit_kind="unknown")
    assert model.enemy_difficulty(CONTACT, features) == model.enemy_difficulty(unknown, features)
    assert model.estimate(CONTACT, "fight", features) == model.estimate(unknown, "fight", features)
    assert (
        model.estimate(CONTACT, "retreat", features)["support"]
        > model.estimate(unknown, "retreat", features)["support"]
    )


def test_partial_fight_keeps_observed_damage_without_labeling_difficulty_outcome():
    model = CombatCost()
    features = model.features(enemy_state(TARGET, 201, "Kobold Tunneler"), TARGET)
    attempt = record(
        features=features,
        outcome="session_ended",
        clearance_at=None,
        survived_clearance=False,
        duration_seconds=8,
    )
    attempt["choices"][0].update(
        damage_taken=17,
        enemy_damage=16,
        damage_dealt=6,
        hits_taken=2,
        hits_dealt=1,
        first_hit_at=4,
        last_hit_at=7,
    )
    model.update(attempt)
    stats = model.enemy_difficulty(CONTACT, features)
    assert stats["enemy_support"] == 0
    assert stats["unsustainable_probability"] is None
    assert stats["damage_fraction"] == 0.17
    assert stats["seconds_between_hits"] == 3


def test_intervention_after_switching_opponents_is_unknown_for_original_opponent():
    model = CombatCost()
    attempt = tunneler_intervention(model, TARGET)
    opening = attempt["choices"][0]
    attempt["choices"].insert(1, opening | {"target": "0x2B", "at": 10})
    model.update(attempt)
    stats = model.enemy_difficulty(CONTACT, opening["combat_features"])
    assert stats["enemy_support"] == 0
    assert stats["unsustainable_probability"] is None
    assert stats["handoff_health_left"] is None

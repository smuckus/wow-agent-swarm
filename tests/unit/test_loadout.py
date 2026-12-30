"""Player-visible sheet mechanics and transfer of measured combat costs."""

from copy import deepcopy

import pytest

from wowswarm.runtime.commitment import COMMIT, Commitment
from wowswarm.runtime.loadout import loadout, project_fight, project_sheet
from wowswarm.runtime.prediction import Example, OutcomeModel


def test_sheet_projection_matches_recorded_warrior_swap_both_ways():
    cutlass = loadout(
        [
            dict(
                name="A",
                slot_name="main_hand",
                stat_bonuses=[(4, 2), (3, 2)],
                damage=[(20, 34, 0)],
                weapon_delay_ms=2200,
            )
        ]
    )
    sword = loadout(
        [
            dict(
                name="B",
                slot_name="main_hand",
                stat_bonuses=[(7, 3)],
                damage=[(15, 25, 0)],
                weapon_delay_ms=2000,
            )
        ]
    )
    char = {
        "class": "warrior",
        "level": 9,
        "max_health": 212,
        "sheet": dict(
            attributes=dict(strength=34, agility=28, stamina=30),
            armor=56,
            attack_power=75,
            ranged_attack_power=27,
        ),
    }
    before = project_sheet(char, cutlass, cutlass, -3)
    after = project_sheet(char, cutlass, sword, -3)
    assert after["sheet_melee_dps"] == pytest.approx(10 + 71 / 14)
    assert after["sheet_mitigation"] == pytest.approx(52 / (52 + 400 + 85 * 6))
    assert after["sheet_physical_hp"] == pytest.approx(242 / (1 - after["sheet_mitigation"]))
    assert after["max_health"] == 242 and after["sheet_ranged_attack_power"] == 25
    char.update(
        max_health=242,
        sheet=dict(
            attributes=dict(strength=32, agility=26, stamina=33),
            armor=52,
            attack_power=71,
            ranged_attack_power=25,
        ),
    )
    assert project_sheet(char, sword, cutlass, -3) == before


def test_sheet_crosses_pool_breakpoints_and_retains_unrelated_bonuses():
    char = {
        "class": "mage",
        "max_health": 130,
        "max_mana": 300,
        "level": 5,
        "sheet": dict(attributes=dict(stamina=18, intellect=19), attack_power=10, armor=70),
    }
    worn = loadout([])
    candidate = loadout(
        [
            dict(
                name="Hood",
                slot_name="head",
                stat_bonuses=[(7, 4), (5, 3), (0, 10), (1, 8), (4, 2)],
                resistances=[12],
            )
        ]
    )
    sheet = project_sheet(char, worn, candidate, 0)
    assert sheet["max_health"] == 130 + 2 + 20 + 8
    assert sheet["sheet_mana"] == 300 + 1 + 30 + 10
    assert sheet["sheet_attack_power"] == 12
    assert sheet["sheet_armor"] == 82
    assert "sheet_mana" not in project_sheet(dict(char, max_mana=0), worn, candidate, 0)
    assert not project_sheet({}, worn, candidate)
    assert "sheet_mitigation" not in project_sheet(char, worn, candidate)


def test_projection_respects_spell_damage_approach_and_censored_outcomes():
    old = dict(max_health=100, sheet_melee_dps=10, sheet_mitigation=0.2, sheet_mana=100)
    inputs = dict(
        max_health=120,
        sheet_melee_dps=20,
        sheet_mitigation=0.4,
        sheet_mana=200,
        power_fraction=0.5,
        health_fraction=1,
    )
    labels = dict(
        xp=45,
        seconds=12,
        damage_seconds=9,
        swing_share=0.5,
        physical_share=0.5,
        hp_spent=24,
        health_delta=-24,
        power_delta=-50,
        health_change=-0.24,
    )
    sample = Example(COMMIT, old, deepcopy(labels))
    model = OutcomeModel()
    model.learn(sample)
    y = model.predict(COMMIT, inputs, project=project_fight).mean
    # Three seconds approaching, nine seconds dealing mixed spell and melee damage.
    assert y["seconds"] == pytest.approx(3 + 9 / 1.5)
    assert y["health_delta"] == pytest.approx(-24 / 1.5 * (0.5 + 0.5 * 0.6 / 0.8))
    assert y["hp_spent"] == pytest.approx(14)
    assert y["health_change"] == pytest.approx(-14 / 120)
    assert y["power_change"] == pytest.approx(-0.25)
    assert y["mana_seconds_left"] == pytest.approx(18)
    assert y["health_seconds_left"] == pytest.approx(9 * 120 / 14)
    assert sample.outcomes == labels
    for stopped in (dict(death=1), dict(withdrew=1), dict(xp=0)):
        original = labels | stopped
        assert project_fight(Example(COMMIT, old, original), inputs) == original
    spell_only = labels | dict(swing_share=0, physical_share=0)
    y = project_fight(Example(COMMIT, old, spell_only), inputs)
    assert y["kill_seconds"] == 12 and y["health_delta"] == -24


def test_fight_mix_is_scoped_to_player_target_and_journal_cursor():
    char = dict(guid="me", alive=True, health=90, mana=40)
    snap = dict(character=char, event_sequence=3)
    trace = Commitment(
        1,
        0,
        "session",
        0,
        "enemy",
        "wolf",
        dict(health=100, max_health=100, power_fraction=0.8, sheet_mana=100),
        initial_mana=80,
    )
    events = [
        dict(kind="melee", attacker="me", target="enemy", damage=30, t=10, sequence=1),
        dict(kind="spell_damage", attacker="enemy", target="me", damage=10, t=12, sequence=2),
        dict(kind="melee", attacker="other", target="enemy", damage=500, t=13, sequence=3),
    ]
    assert trace.observe(snap, events)
    snap["event_sequence"] = 4
    assert trace.observe(
        snap,
        events
        + [dict(kind="spell_damage", attacker="me", target="enemy", damage=10, t=14, sequence=4)],
    )
    y = trace.result(char, 7).outcomes
    assert y["swing_share"] == 0.75 and y["physical_share"] == 0
    assert y["damage_seconds"] == 4 and y["power_delta"] == -40


def test_planner_can_forecast_untried_sword_from_one_measured_fight():
    from wowswarm.evaluation.local_adventuring import equipment_comparison

    sword = dict(
        entry=1, name="A", slot_name="main_hand", damage=[(8, 12, 0)], weapon_delay_ms=2000
    )
    alternative = dict(entry=2, name="B", damage=[(18, 22, 0)], weapon_delay_ms=2000)
    char = {
        "class": "warrior",
        "level": 9,
        "max_health": 220,
        "sheet": dict(attributes=dict(stamina=30), armor=52, attack_power=70),
    }
    state = dict(
        character=char,
        equipment=[sword],
        inventory=[alternative],
        equipment_options=[
            dict(entry=2, eligibility="eligible", slots=["main_hand"], call=dict(action="equip"))
        ],
    )
    worn = loadout(state["equipment"])
    model = OutcomeModel()
    opening = (
        dict(level=9, target_delta=-3, health_fraction=1)
        | worn
        | project_sheet(char, worn, worn, -3)
    )
    model.learn(
        Example(
            COMMIT,
            opening,
            dict(
                xp=45,
                seconds=18,
                damage_seconds=15,
                swing_share=1,
                health_delta=-30,
                health_change=-30 / 220,
            ),
        )
    )
    change, keep = equipment_comparison(state, model)
    assert change["args"] == dict(item=2, slot="main_hand")
    assert change["trials"] == 0 and keep["trials"] == 1
    assert change["predicted"]["kill_seconds"] == pytest.approx(13)
    assert keep["predicted"]["kill_seconds"] == pytest.approx(18)
    assert change["predicted"]["health_delta"] == pytest.approx(-20)
    assert change["score"] - change["exploration"] > keep["score"] - keep["exploration"]


def test_profile_is_shared_by_swaps_and_real_contacts():
    from wowswarm.client.item_context import armor_class
    from wowswarm.runtime.commitment import contact_inputs
    from wowswarm.runtime.loadout import swaps

    assert armor_class({433: 1}) is None
    assert armor_class({413: 1, 293: 1}) == "plate"
    cloth = dict(
        name="Old", entry=1, slot_name="boots", subtype="Cloth Armor", item_level=4, quality="poor"
    )
    mail = dict(name="New", entry=2, subtype="Mail Armor", item_level=9, quality="normal")
    option = dict(entry=2, eligibility="eligible", slots=["boots"], call=dict(action="equip"))
    state = dict(
        character={},
        armor_class=armor_class({415: 1, 413: 1, 433: 1}),
        equipment=[cloth],
        inventory=[mail, mail],
        equipment_options=[option, option],
    )
    old = contact_inputs({}, state)
    assert old["gear_boots_appropriate_armor_class"] == old["gear_boots_quality"] == 0
    [(_, proposed)] = swaps(state)
    assert proposed["gear_boots_ilvl"] == 9
    assert proposed["gear_boots_quality"] == proposed["gear_boots_appropriate_armor_class"] == 1
    state["equipment"] = [dict(mail, slot_name="boots")]
    assert contact_inputs({}, state) == proposed
    assert "gear_back_appropriate_armor_class" not in loadout(
        [dict(cloth, slot_name="back")], "mail"
    )
    assert "gear_boots_appropriate_armor_class" not in loadout([cloth])
    assert "gear_boots_ilvl" not in loadout([dict(cloth, broken=True)], "mail")


@pytest.mark.parametrize(
    "field,change", [("ilvl", 5), ("quality", 1), ("appropriate_armor_class", 1)]
)
def test_profile_weights_similarity_without_forcing_a_preference(field, change):
    key = "gear_boots_" + field
    model = OutcomeModel()
    model.learn(Example(COMMIT, {key: 0}, {"xp": 40}))
    model.learn(Example(COMMIT, {key: change}, {"xp": 0}))
    assert model.predict(COMMIT, {key: 0}).mean["xp"] > 20
    assert model.predict(COMMIT, {key: change}).mean["xp"] < 20
    assert model.predict(COMMIT, {}).mean["xp"] == 20
    legacy = OutcomeModel()
    legacy.learn(Example(COMMIT, {}, {"xp": 1}))
    assert legacy.predict(COMMIT, {key: change}) == legacy.predict(COMMIT, {})

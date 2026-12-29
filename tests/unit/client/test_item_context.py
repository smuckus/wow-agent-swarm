from wowswarm.client.item_context import consumable_options, equipment_options
from wowswarm.client.spells import SpellInfo

REQUIREMENTS = dict.fromkeys(
    (
        "class_mask",
        "race_mask",
        "level",
        "skill",
        "skill_rank",
        "spell",
        "honor_rank",
        "city_rank",
        "reputation_faction",
        "reputation_rank",
    ),
    0,
)


def test_equipment_compares_current_slot_and_omits_equipped_bags():
    cloak = {
        "name": "Cloak",
        "guid": "01",
        "entry": 10,
        "inventory_type": 16,
        "category": "Armor",
        "requirements": REQUIREMENTS,
        "resistances": (7,),
        "stat_bonuses": ((7, 2),),
    }
    current = {
        **cloak,
        "name": "Old Cloak",
        "guid": "02",
        "entry": 11,
        "slot_name": "back",
        "resistances": (4,),
        "stat_bonuses": ((5, 1),),
    }
    bag = {
        "name": "Worn Bag",
        "guid": "03",
        "entry": 12,
        "inventory_type": 18,
        "category": "Bag",
        "equipped_bag": True,
        "requirements": REQUIREMENTS,
    }
    mail = {
        **cloak,
        "name": "Mail Leggings",
        "guid": "04",
        "inventory_type": 7,
        "subtype": "Mail Armor",
    }
    choices = equipment_options(
        [cloak, current, bag, mail],
        [current],
        {"empty_bag_slots": 3},
        {"class": "mage", "level": 8},
        {415: 1},
        set(),
    )
    upgrade, blocked = choices
    assert upgrade["stat_changes"] == {"armor": 3, "intellect": -1, "stamina": 2}
    assert upgrade["call"] == {"action": "equip", "item": "Cloak"}
    assert blocked["blockers"] == ["Mail proficiency is not learned."]
    assert "call" not in blocked


def test_combat_consumables_expose_cooldown_and_food_restrictions():
    potion = {
        "name": "Healing Potion",
        "entry": 1,
        "count": 2,
        "category": "Consumable",
        "requirements": REQUIREMENTS,
        "item_spells": ((439, 0, 0, 0, 4, 0),),
    }
    food = {**potion, "name": "Bread", "entry": 2, "item_spells": ((433, 0, 0, 0, 11, 0),)}
    catalog = {
        439: SpellInfo(439, "Healing Potion", "", "", False, caster_only=True, base_heal=(70, 90)),
        433: SpellInfo(433, "Food", "", "", False, caster_only=True, out_of_combat_only=True),
    }
    rows = consumable_options(
        [food, potion],
        {"level": 8, "in_combat": True},
        {},
        set(),
        catalog,
        lambda spell, category: {"remaining_ms": 1250 if category == 4 else 0},
    )
    heal, meal = rows
    assert heal["usable_in_combat"] and heal["cooldown_ms"] == 1250 and heal["carried"] == 2
    assert heal["base_heal"] == [70, 90]
    assert "call" not in heal
    assert not meal["usable_in_combat"] and meal["blockers"] == ["Cannot be used in combat."]
    assert "call" not in meal


def test_offhand_requires_a_free_hand_and_rechecks_after_weapon_swap():
    shield = dict(
        name="Shield",
        entry=8,
        guid="1",
        category="Armor",
        subtype="Shield",
        inventory_type=14,
        requirements=REQUIREMENTS,
    )
    hammer = dict(name="Hammer", guid="2", slot_name="main_hand", inventory_type=17)

    def option():
        return equipment_options([shield], [hammer], {}, {}, {433: 1}, set())[0]

    assert option()["eligibility"] == "blocked"
    assert "call" not in option()
    hammer["inventory_type"] = 13
    assert option()["eligibility"] == "eligible"
    assert option()["call"]["item"] == "Shield"

"""Player-visible loadout and consumable facts derived from item tooltips."""

from wow_world_messages import vanilla as wm

# InventoryType values from the item query response.
SLOTS = {
    1: ("head",),
    2: ("neck",),
    3: ("shoulders",),
    4: ("shirt",),
    5: ("chest",),
    6: ("waist",),
    7: ("legs",),
    8: ("boots",),
    9: ("wrist",),
    10: ("hands",),
    11: ("ring1", "ring2"),
    12: ("trinket1", "trinket2"),
    13: ("main_hand", "off_hand"),
    14: ("off_hand",),
    15: ("ranged",),
    16: ("back",),
    17: ("main_hand",),
    18: ("bag",),
    19: ("tabard",),
    20: ("chest",),
    21: ("main_hand",),
    22: ("off_hand",),
    23: ("off_hand",),
    25: ("ranged",),
    26: ("ranged",),
    28: ("ranged",),
}
ARMOR_PROFICIENCIES = {"cloth": 415, "leather": 414, "mail": 413, "plate": 293, "shield": 433}
WEAPON_PROFICIENCIES = {
    "one-handed axe": 44,
    "two-handed axe": 172,
    "bow": 45,
    "gun": 46,
    "one-handed mace": 54,
    "two-handed mace": 160,
    "polearm": 229,
    "one-handed sword": 43,
    "two-handed sword": 55,
    "staff": 136,
    "fist weapon": 473,
    "dagger": 173,
    "thrown": 176,
    "crossbow": 226,
    "wand": 228,
}
STAT_NAMES = {
    0: "mana",
    1: "health",
    3: "agility",
    4: "strength",
    5: "intellect",
    6: "spirit",
    7: "stamina",
}


ARMOR_TIERS = ("cloth", "leather", "mail", "plate")


def armor_class(skills):
    return next((t for t in reversed(ARMOR_TIERS) if ARMOR_PROFICIENCIES[t] in skills), None)


def _requirements(item, character, skills, spells):
    requirement = item.get("requirements")
    if not requirement:
        return [], ["Item requirements have not been observed."]
    blockers, unknown = [], []
    for key, enum, label in (("class_mask", wm.Class, "class"), ("race_mask", wm.Race, "race")):
        mask = requirement[key]
        if mask in (0, 0xFFFFFFFF):
            continue
        member = enum.__members__.get(str(character.get(label, "")).upper())
        if member is None:
            unknown.append(f"Character {label} is unknown.")
        elif not mask & (1 << (member.value - 1)):
            blockers.append(f"Restricted to a different {label}.")
    level = requirement["level"]
    if level and level > (character.get("level") or 0):
        blockers.append(f"Requires level {level}.")
    if skill := requirement["skill"]:
        rank = max(requirement["skill_rank"], 1)
        if skills.get(skill, 0) < rank:
            blockers.append(f"Requires skill {skill} at {rank}.")
    if (spell := requirement["spell"]) and spell not in spells:
        blockers.append(f"Requires learned spell {spell}.")
    if any(requirement[key] for key in ("honor_rank", "city_rank", "reputation_faction")):
        unknown.append("Honor, rank, or reputation requirement needs verification.")
    return blockers, unknown


def item_stats(item):
    stats = {
        STAT_NAMES.get(key, f"stat_{key}"): value for key, value in item.get("stat_bonuses", ())
    }
    if resistances := item.get("resistances"):
        for name, amount in zip(
            ("armor", "holy", "fire", "nature", "frost", "shadow", "arcane"),
            resistances,
            strict=False,
        ):
            if amount:
                stats[name if name == "armor" else f"{name}_resistance"] = amount
    if (damage := item.get("damage")) and (delay := item.get("weapon_delay_ms")):
        stats["weapon_dps"] = round(sum(low + high for low, high, _ in damage) * 500 / delay, 2)
    return stats


def item_stat_changes(previous, current):
    """Compare the visible tooltip stats of two items in one slot."""
    old_stats, new_stats = item_stats(previous or {}), item_stats(current)
    return {
        stat: round(new_stats.get(stat, 0) - old_stats.get(stat, 0), 2)
        for stat in sorted(new_stats.keys() | old_stats.keys())
        if old_stats.get(stat, 0) != new_stats.get(stat, 0)
    }


def equipment_options(inventory, equipment, storage, character, skills, spells):
    equipped = {row["guid"] for row in equipment if row}
    by_slot = {row["slot_name"]: row for row in equipment if row}
    result = []
    for item in inventory:
        slots = SLOTS.get(item.get("inventory_type"))
        if (
            not slots
            or not item.get("name")
            or item["guid"] in equipped
            or item.get("equipped_bag")
        ):
            continue
        blockers, unknown = _requirements(item, character, skills, spells)
        subtype = item.get("subtype", "").casefold().removesuffix(" armor")
        # A cloak uses the back slot regardless of the armor material in its name.
        proficiency = None
        if item.get("category") == "Armor" and slots != ("back",):
            proficiency = ARMOR_PROFICIENCIES.get(subtype)
        if item.get("category") == "Weapon":
            proficiency = WEAPON_PROFICIENCIES.get(subtype)
            if proficiency is None:
                unknown.append("Weapon proficiency needs verification.")
        if proficiency is not None and proficiency not in skills:
            blockers.append(f"{subtype.title()} proficiency is not learned.")
        if slots == ("off_hand",) and by_slot.get("main_hand", {}).get("inventory_type") == 17:
            blockers.append("A two-handed weapon occupies both hands.")
        if (
            item.get("inventory_type") == 17
            and by_slot.get("main_hand")
            and by_slot.get("off_hand")
            and storage.get("free_slots") == 0
        ):
            blockers.append("No bag space to stow both equipped items after the swap.")
        bag = slots == ("bag",)
        if bag and not storage.get("empty_bag_slots"):
            blockers.append("No empty bag slot.")
        if bag and item.get("category") != "Bag":
            unknown.append("Container compatibility needs verification.")
        current = [by_slot.get(slot) for slot in slots]
        new_stats = item_stats(item)
        row = {
            "name": item["name"],
            "entry": item["entry"],
            "slots": list(slots),
            "eligibility": "blocked" if blockers else "unverified" if unknown else "eligible",
            **({"blockers": blockers} if blockers else {}),
            **({"unverified": unknown} if unknown else {}),
            **({"broken": True} if item.get("broken") else {}),
        }
        if bag:
            row["adds_slots"] = next(
                (
                    candidate["adds_slots"]
                    for candidate in storage.get("bags_to_equip", ())
                    if candidate["entry"] == item["entry"]
                ),
                None,
            )
        else:
            row["currently_equipped"] = [old["name"] if old else None for old in current]
            row["stats"] = new_stats
            if item.get("inventory_type") == 17 and (off_hand := by_slot.get("off_hand")):
                row["also_replaces_off_hand"] = off_hand["name"]
            elif len(current) == 1 and (current[0] is None or current[0].get("requirements")):
                row["stat_changes"] = item_stat_changes(current[0], item)
        if not blockers:
            row["call"] = {"action": "equip", "item": item["name"]}
        result.append(row)
    order = {"eligible": 0, "blocked": 1, "unverified": 2}
    return sorted(result, key=lambda row: order[row["eligibility"]])


HEARTHSTONE_ITEM = 6948
HEARTHSTONE_SPELL = 8690


def home_travel_option(inventory, character, home, location, cooldown):
    """Describe the carried home-return item, which is classified as Miscellaneous."""
    if not any(
        item.get("entry") == HEARTHSTONE_ITEM and item.get("count", 0) for item in inventory
    ):
        return None
    position = (home or {}).get("position")
    result = {
        "item": "Hearthstone",
        "effect": "Teleport to your bound home",
        "cooldown_ms": cooldown["remaining_ms"],
        "cast_seconds": 10,
        "guidance": "Get away from attackers and stay still until the teleport is confirmed.",
    }
    if position and home.get("map_id") is not None:
        result["destination"] = {
            "name": (location or {}).get("subzone")
            or (home.get("area") or "bound home").replace("_", " ").title(),
            "map_id": home["map_id"],
            "position": position,
        }
    else:
        result["blocker"] = "Home bind point has not been observed."
    if character and character.get("alive") is False:
        result["blocker"] = "Character is dead."
    if cooldown["remaining_ms"]:
        result["blocker"] = "Hearthstone is on cooldown."
    if "blocker" not in result:
        result["call"] = {"action": "use", "item": "Hearthstone", "target": "self"}
    return result


def item_activations(inventory, character, skills, spells, catalog, cooldown):
    """The default client activation is the first on-use effect, even after an equip proc."""
    for item in inventory:
        effect = next((e for e in item.get("item_spells", ()) if e[1] == 0), None)
        if not effect:
            continue
        spell, _, _, _, category, _ = effect
        info = catalog.get(spell)
        if info is None:
            continue
        blockers, unknown = _requirements(item, character, skills, spells)
        if info.out_of_combat_only and character.get("in_combat"):
            blockers.append("Cannot be used in combat.")
        if character.get("alive") is False:
            blockers.append("Character is dead.")
        yield item, info, blockers, unknown, cooldown(spell, category=category)["remaining_ms"]


def consumable_options(inventory, character, skills, spells, catalog, cooldown):
    result = []
    items = (i for i in inventory if i.get("category") == "Consumable" and i.get("name"))
    for item, info, blockers, unknown, remaining in item_activations(
        items, character, skills, spells, catalog, cooldown
    ):
        row = {
            "name": item["name"],
            "entry": item["entry"],
            "carried": item["count"],
            "effect": info.name,
            "usable_in_combat": not info.out_of_combat_only,
            "cooldown_ms": remaining,
            **({"base_heal": list(info.base_heal)} if info.base_heal else {}),
            **({"blockers": blockers} if blockers else {}),
            **({"unverified": unknown} if unknown else {}),
        }
        if not blockers and row["cooldown_ms"] == 0 and info.caster_only:
            action = "rest" if info.out_of_combat_only and info.name in {"Food", "Drink"} else "use"
            row["call"] = {"action": action, "item": item["name"]}
        result.append(row)
    return sorted(result, key=lambda row: ("base_heal" not in row, "blockers" in row))

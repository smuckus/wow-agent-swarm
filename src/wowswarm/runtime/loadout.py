"""Observable equipment features at contact and for hypothetical swaps."""

from wow_world_messages import vanilla as wm

from wowswarm.client.item_context import ARMOR_TIERS, item_stats
from wowswarm.client.items import EQUIPMENT_SLOT_NAMES

DUAL_WIELD = 674

# Similarity bandwidths in tooltip units. No direction of preference.
GEAR_SCALES = {
    "gear_armor": 40,
    "gear_health": 30,
    "gear_mana": 45,
    **{"gear_" + s: 3 for s in ("strength", "agility", "stamina", "intellect", "spirit")},
    **{
        "gear_" + s + "_resistance": 10
        for s in ("holy", "fire", "nature", "frost", "shadow", "arcane")
    },
    **{"gear_" + s + "_dps": 3 for s in ("main_hand", "off_hand", "ranged")},
}


# Compare like slots. Cloaks, shirts and jewelry have no armor proficiency tier.
ARMOR_SLOTS = {"head", "shoulders", "chest", "waist", "legs", "boots", "wrist", "hands"}
QUALITY = {q.name.lower(): q.value for q in wm.ItemQuality}
PROFILE_SCALES = {
    **{
        f"gear_{slot}_{field}": scale
        for slot in EQUIPMENT_SLOT_NAMES
        if slot not in {"shirt", "tabard"}
        for field, scale in (("ilvl", 5), ("quality", 1))
    },
    **{f"gear_{slot}_appropriate_armor_class": 1 for slot in ARMOR_SLOTS},
}


def loadout(gear, armor_type=None):
    result = dict.fromkeys(GEAR_SCALES, 0)
    for item in gear:
        if not item or item.get("broken"):
            continue
        if not item.get("name") or not item.get("slot_name"):
            return {}  # Pending item query. Don't learn a naked character.
        slot = item["slot_name"]
        prefix = f"gear_{slot}_"
        if prefix + "ilvl" in PROFILE_SCALES:
            if item.get("item_level"):
                result[prefix + "ilvl"] = item["item_level"]
            if item.get("quality") in QUALITY:
                result[prefix + "quality"] = QUALITY[item["quality"]]
        material = item.get("subtype", "").casefold().removesuffix(" armor")
        if slot in ARMOR_SLOTS and armor_type in ARMOR_TIERS and material in ARMOR_TIERS:
            result[prefix + "appropriate_armor_class"] = int(material == armor_type)
        for key, amount in item_stats(item).items():
            if key == "weapon_dps":
                key = item["slot_name"] + "_dps"
            if "gear_" + key in result:
                result["gear_" + key] += amount
    return result


def swaps(state):
    worn = {i["slot_name"]: i for i in state["equipment"] if i}
    carried = {i["entry"]: i for i in state.get("inventory", ())}
    seen = set()
    for row in state.get("equipment_options", ()):
        item = carried.get(row["entry"])
        if not item or row["eligibility"] != "eligible" or row.get("broken") or not row.get("call"):
            continue
        for slot in row["slots"]:
            if slot == "bag" or (row["entry"], slot) in seen:
                continue
            if slot == "off_hand":
                if worn.get("main_hand", {}).get("inventory_type") == 17:
                    continue
                if item.get("inventory_type") in (13, 22) and not any(
                    spell["id"] == DUAL_WIELD for spell in state.get("spellbook", ())
                ):
                    continue
            seen.add((row["entry"], slot))
            proposed = worn | {slot: dict(item, slot_name=slot)}
            if item.get("inventory_type") == 17:
                proposed.pop("off_hand", None)
            yield (
                dict(item=row["entry"], slot=slot),
                loadout(proposed.values(), state.get("armor_class")),
            )


# Vanilla character sheet mechanics. These are distance scales, not utilities.
SHEET_SCALES = {
    "sheet_armor": 100,
    "sheet_attack_power": 40,
    "sheet_ranged_attack_power": 40,
    "sheet_mana": 180,
    "sheet_melee_dps": 6,
    "sheet_mitigation": 0.1,
    "sheet_physical_hp": 180,
}


def _pool(attribute, change, multiplier):
    # Only points above the first twenty get the full multiplier.
    return change + (multiplier - 1) * (max(0, attribute + change - 20) - max(0, attribute - 20))


def project_sheet(char, worn, proposed, target_delta=None):
    """Apply tooltip deltas to the observed sheet, preserving non-gear bonuses."""
    sheet = char.get("sheet") or {}
    attrs = sheet.get("attributes", {})
    if not worn or not proposed or not attrs:
        return {}

    def delta(key):
        return proposed["gear_" + key] - worn["gear_" + key]

    result = {}
    if char.get("max_health") and "stamina" in attrs:
        result["max_health"] = (
            char["max_health"] + delta("health") + _pool(attrs["stamina"], delta("stamina"), 10)
        )
    if char.get("max_mana") and "intellect" in attrs:
        result["sheet_mana"] = (
            char["max_mana"] + delta("mana") + _pool(attrs["intellect"], delta("intellect"), 15)
        )

    agility = delta("agility")
    if sheet.get("armor") is not None:
        armor = max(0, sheet["armor"] + delta("armor") + 2 * agility)
        result["sheet_armor"] = armor
        if char.get("level") and target_delta is not None:
            level = max(1, char["level"] + target_delta)
            reduction = min(0.75, armor / (armor + 400 + 85 * level))
            result["sheet_mitigation"] = reduction
            if "max_health" in result:
                result["sheet_physical_hp"] = result["max_health"] / (1 - reduction)

    # Only the slopes are needed. The observed AP already includes the
    # character's level and base stats. Omit uncertain form-specific damage.
    role = char.get("class")
    if not role or (
        role == "druid"
        and any(
            a.get("name") in ("Cat Form", "Bear Form", "Dire Bear Form")
            for a in char.get("auras", ())
        )
    ):
        return result
    if sheet.get("ranged_attack_power") is not None:
        result["sheet_ranged_attack_power"] = sheet["ranged_attack_power"] + agility * (
            2 if role == "hunter" else 1
        )
    if sheet.get("attack_power") is not None:
        strength = delta("strength")
        if role in ("warrior", "paladin", "shaman", "druid"):
            strength *= 2
        ap = sheet["attack_power"] + strength + (agility if role in ("rogue", "hunter") else 0)
        result["sheet_attack_power"] = ap
        if proposed["gear_main_hand_dps"]:
            result["sheet_melee_dps"] = proposed["gear_main_hand_dps"] + max(0, ap) / 14
            if off := proposed["gear_off_hand_dps"]:
                result["sheet_melee_dps"] += (off + max(0, ap) / 14) / 2
    return result


def project_fight(example, inputs):
    """Transfer a kill to another sheet using the observed mix of damage.

    Only the active damage window scales with throughput. Preserve approach,
    unknown outcomes, deaths and withdrawals as observed.
    """
    y = example.outcomes
    old = example.inputs
    if y.get("death") or y.get("withdrew") or not (y.get("xp") or y.get("work")):
        return y
    if not old.get("max_health") or not inputs.get("max_health"):
        return y
    scale = 1.0
    if old.get("sheet_melee_dps") and inputs.get("sheet_melee_dps") and y.get("damage_seconds"):
        ratio = inputs["sheet_melee_dps"] / old["sheet_melee_dps"]
        scale = 1 / (1 + y.get("swing_share", 0) * (ratio - 1))
    adjusted = dict(y)
    if "seconds" in y:
        adjusted["seconds"] += (scale - 1) * y.get("damage_seconds", 0)
        adjusted["kill_seconds"] = adjusted["seconds"]
    if "damage_seconds" in y:
        adjusted["damage_seconds"] *= scale
    exposure = scale
    if "sheet_mitigation" in inputs and "sheet_mitigation" in old:
        ratio = (1 - inputs["sheet_mitigation"]) / (1 - old["sheet_mitigation"])
        exposure *= 1 + y.get("physical_share", 0) * (ratio - 1)
    if "hp_spent" in y:
        adjusted["hp_spent"] *= exposure
    if "health_delta" in y:
        if y["health_delta"] < 0:
            adjusted["health_delta"] *= exposure
        adjusted["health_change"] = adjusted["health_delta"] / inputs["max_health"]
    if "power_delta" in y and inputs.get("sheet_mana"):
        adjusted["power_change"] = y["power_delta"] / inputs["sheet_mana"]
    # Linear exhaustion estimates at the observed net rates. A resource
    # that did not decline supplies no finite exhaustion observation.
    for resource, change, starting in (
        ("health", "health_change", "health_fraction"),
        ("mana", "power_change", "power_fraction"),
    ):
        if adjusted.get(change, 0) < 0 and starting in inputs and adjusted.get("seconds"):
            adjusted[resource + "_seconds_left"] = (
                inputs[starting] * adjusted["seconds"] / -adjusted[change]
            )
    return adjusted

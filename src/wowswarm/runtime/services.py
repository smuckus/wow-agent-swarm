"""Service names and personal observations for search and planning."""

import math

from wowswarm.client.factions import combat_target_blocker, compass_bearing
from wowswarm.client.objects import UNIT_NPC_FLAG_REPAIR, UNIT_NPC_FLAG_VENDOR
from wowswarm.client.perception import loot_target
from wowswarm.runtime.spatial import in_area

SEARCH_SERVICES = {
    "auctioneer": "is_auctioneer",
    "flight master": "is_flightmaster",
    "flightmaster": "is_flightmaster",
    "innkeeper": "is_innkeeper",
    "repair vendor": "can_repair",
    "repairer": "can_repair",
    "trainer": "is_trainer",
    "vendor": "is_vendor",
}


def service_flag(target):
    return SEARCH_SERVICES.get(" ".join(target.casefold().replace("_", " ").split()))


def offers_service(unit, flag):
    return bool(flag and unit.get(flag) and unit.get("alive") and unit.get("interactable", True))


SEARCH_KINDS = ("any", "area", "living", "attackable", "object", "service", "corpse", "lootable")


def search_contact(snapshot, target, kind="any"):
    """Share the caller's eligibility requirement across planning, motion and receipts."""
    if kind not in SEARCH_KINDS or not isinstance(target, str) or not target.strip():
        return None
    name = target.strip().casefold()
    flag = service_flag(name)
    for unit in sorted(snapshot.get("nearby", ()), key=lambda u: u.get("distance", math.inf)):
        if kind in ("service", "any") and offers_service(unit, flag):
            return unit
        if kind in ("area", "service") or name not in (
            (unit.get("name") or "").casefold(),
            (unit.get("guid") or "").casefold(),
        ):
            continue
        if kind == "lootable":
            if loot_target(unit):
                return unit
            continue
        if unit.get("type") == "corpse" or (
            unit.get("type") in ("creature", "player") and unit.get("alive") is False
        ):
            if kind == "corpse":
                return unit
            continue
        if kind == "corpse":
            continue
        if unit.get("type") == "gameobject":
            if kind in ("any", "object") and unit.get("interactable") is not False:
                return unit
            continue
        if kind == "object" or unit.get("alive") is False:
            continue
        if kind == "living" and not unit.get("alive"):
            continue
        if kind == "attackable" and (
            unit.get("type") != "creature"
            or not unit.get("alive")
            or combat_target_blocker(unit)
            or unit.get("claim") == "other"
        ):
            continue
        return unit
    return None


def search_satisfied(snapshot, target, kind="any"):
    return (kind in ("area", "any") and in_area(snapshot.get("character") or {}, target)) or (
        search_contact(snapshot, target, kind) is not None
    )


def repair_shortfall(snapshot):
    """Unknown prices cannot establish a shortfall."""
    broken = [i for i in snapshot.get("equipment", ()) if i and i.get("broken")]
    prices = [i.get("base_repair_copper") for i in broken]
    money = snapshot["character"].get("money")
    if not prices or money is None:
        return False
    return money == 0 or (all(prices) and min(prices) > money)


def spare_junk(snapshot):
    worn = {i.get("guid") for i in snapshot.get("equipment", ()) if i}
    return [
        dict(item=i["name"], count=i["count"], stack=i["guid"], copper_each=i["sell_price"])
        for i in snapshot.get("inventory", ())
        if i.get("quality") == "poor"
        and i.get("name")
        and i.get("guid")
        and i["guid"] not in worn
        and i.get("count")
        and i.get("sell_price")
        and not i.get("inventory_type")
        and not i.get("equipped_bag")
        and i.get("category") != "Quest"
    ][:3]


def service_context(snapshot, sightings, *, needs_space=False):
    """Offer contacts from this player's own view. A remembered NPC only supports travel."""
    char = snapshot["character"]
    if not char.get("alive") or char.get("in_combat") or not char.get("position"):
        return {}
    storage = snapshot.get("storage_capacity") or {}
    full = needs_space or storage.get("free_slots") == 0
    broken = any(i and i.get("broken") for i in snapshot.get("equipment", ()))
    if not (full or broken):
        return {}
    prices = {
        i["slot_name"]: i.get("base_repair_copper")
        for i in snapshot.get("equipment", ())
        if i and i.get("broken") and i.get("slot_name")
    }
    balance = char.get("money")
    unfunded = repair_shortfall(snapshot)
    short = unfunded and prices and all(prices.values())
    junk = spare_junk(snapshot)
    visible = snapshot.get("nearby", ())
    options = {}
    for action, flag, bit, needed in (
        ("repair", "can_repair", UNIT_NPC_FLAG_REPAIR, broken and not unfunded),
        (
            "sell",
            "is_vendor",
            UNIT_NPC_FLAG_VENDOR,
            full or (unfunded and bool(junk)),
        ),
    ):
        if not needed:
            continue
        contacts = sorted(
            (u for u in visible if u.get("name") and offers_service(u, flag)),
            key=lambda u: u.get("distance", math.inf),
        )
        if contacts:
            options[action] = {
                "visible_targets": [
                    u["guid"]
                    if sum(row["name"] == u["name"] for row in contacts) > 1
                    else u["name"]
                    for u in contacts[:2]
                ]
            }
            continue
        remembered = []
        for name, row in sightings.items():
            if (
                row.get("map_id") != char.get("map_id")
                or not row.get("position")
                or not ((row.get("npc_flags") or 0) & bit)
            ):
                continue
            dx, dy = (row["position"][k] - char["position"][k] for k in ("x", "y"))
            remembered.append(
                dict(target=name, yards=round(math.hypot(dx, dy)), bearing=compass_bearing(dx, dy))
            )
        options[action] = (
            {"last_seen_targets": sorted(remembered, key=lambda row: row["yards"])[:2]}
            if remembered
            else {"search_for": "repairer" if action == "repair" else "vendor"}
        )
    if full:
        options["free_space"] = (
            "Equip a carried bag."
            if storage.get("bags_to_equip")
            else "Selling an entire stack frees a slot. Empty bag slots only hold bags."
        )
    if prices and any(prices.values()):
        options["broken_slots_base_copper"] = {k: v for k, v in prices.items() if v}
    if short:
        options["repair_cost"] = (
            f"You have {balance} copper. Cheapest broken slot costs about {min(prices.values())} "
            "before discounts. Earn money from other work or loot. Broken gear only loses "
            "its own bonuses. No need to unequip it."
        )
    elif unfunded:
        options["repair_cost"] = "You have 0 copper. Earn money before paying for repairs."
    if full or unfunded:
        options["poor_quality_stacks"] = junk
    if unfunded and not full and not junk:
        options["next_opportunity"] = (
            "No spare junk to sell. Consider level-appropriate work for income."
        )
    return options

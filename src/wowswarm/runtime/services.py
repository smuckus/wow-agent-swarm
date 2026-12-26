"""Service names and personal observations for search and planning."""

import math

from wowswarm.client.factions import compass_bearing
from wowswarm.client.objects import UNIT_NPC_FLAG_REPAIR, UNIT_NPC_FLAG_VENDOR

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


def repair_shortfall(snapshot):
    """Unknown prices cannot establish a shortfall."""
    broken = [i for i in snapshot.get("equipment", ()) if i and i.get("broken")]
    prices = [i.get("base_repair_copper") for i in broken]
    money = snapshot["character"].get("money")
    if not prices or money is None:
        return False
    return money == 0 or (all(prices) and min(prices) > money)


def repair_retry_key(snapshot):
    """Only suppress a failed request when no damaged slot looks affordable.

    Allow an initial attempt even below list price since discounts may apply.
    A change of funds or damaged gear invalidates the observation.
    """
    if not repair_shortfall(snapshot):
        return None
    money = snapshot["character"]["money"]
    gear = []
    for i in snapshot["equipment"]:
        if not i or i.get("max_durability", 0) <= i.get("durability", 0):
            continue
        if i.get("base_repair_copper", 0) <= money:
            return None
        gear.append([i["guid"], i["durability"]])
    return [money, gear] if gear else None


def repair_paused(snapshot, recent):
    key = repair_retry_key(snapshot)
    return key is not None and any(row.get("unfunded_repair") == key for row in recent[-18:])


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


def service_context(snapshot, sightings, recent=()):
    """Offer contacts from this player's own view. A remembered NPC only supports travel."""
    char = snapshot["character"]
    if not char.get("alive") or char.get("in_combat") or not char.get("position"):
        return {}
    storage = snapshot.get("storage_capacity") or {}
    full = storage.get("free_slots") == 0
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
    # The server can leave a repair unanswered. Do not assert a price or
    # insufficiency without confirmation. Offer alternatives to another retry.
    unanswered = (
        broken
        and sum(
            row.get("action") == "repair" and row.get("result") == "no_repair_update"
            for row in recent[-12:]
        )
        >= 2
    )
    visible = snapshot.get("nearby", ())
    options = {}
    for action, flag, bit, needed in (
        ("repair", "can_repair", UNIT_NPC_FLAG_REPAIR, broken and not unfunded),
        (
            "sell",
            "is_vendor",
            UNIT_NPC_FLAG_VENDOR,
            full or (unfunded and bool(junk)) or (unanswered and not unfunded),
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
            {"last_seen_goto": sorted(remembered, key=lambda row: row["yards"])[:2]}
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
    elif unanswered:
        options["repair_cost"] = (
            f"No durability gain after repeated requests. {char.get('money')} copper "
            "may be insufficient. Try a different slot or earn money before retrying."
        )
    if full or unfunded or unanswered:
        options["poor_quality_stacks"] = junk
    if unfunded and not full and not junk:
        options["next_opportunity"] = (
            "No spare junk to sell. Consider level-appropriate work for income."
        )
    if repair_paused(snapshot, recent):
        options["repair_paused"] = "No repair was confirmed with this gear and balance."
    return options

"""Observable, per-invocation effects. Never use a skill's return value as evidence."""

from __future__ import annotations

import math
from dataclasses import dataclass

from wowswarm.client.item_context import item_stat_changes
from wowswarm.runtime.services import search_satisfied
from wowswarm.runtime.spatial import in_area

# Each receipt is bound to an input of the invoked revision. The author can't
# write a predicate, choose an arbitrary snapshot path or manufacture a receipt.
_RECEIPTS = {
    "read": ("quest_info", ("quest_id",)),
    "accepted": ("quest_accepted", ("quest_id",)),
    "rewarded": ("quest_rewarded", ("quest_id",)),
    "crafted": ("crafted", ("recipe", "name")),
    "tracking": ("tracking_activated", ("skill_id", "skill")),
    "trained": ("spell_trained", ("offer",)),
    "used": ("item_use_result", ("item", "entry", "item_name")),
    "bought": ("item_bought", ("entry", "item_name")),
    "discarded": ("item_destroyed", ("item",)),
    "sold": ("item_sold", ("item", "entry", "item_name")),
    "cast": ("spell_launched", ("spell",)),
    "vendor": ("vendor_stock", ("vendor",)),
    "trainer": ("trainer_offers", ("trainer",)),
}
EVENTS = {event for event, _ in _RECEIPTS.values()} | {
    "dialog",
    "dialog_closed",
    "gossip_poi",
    "loot_opened",
    "teleported",
    "attack_started",
    "melee",
    "spell_damage",
    "xp_gained",
    "area_discovered",
    "disconnected",
}
UNBOUND = (
    "moved",
    "discovered",
    "healed",
    "mana_restored",
    "escaped",
    "revived",
    "returned_home",
    "released",
    "dialog_changed",
)
BOUND = (
    *_RECEIPTS,
    "approached",
    "in_range",
    "sighted",
    "damaged",
    "melee_started",
    "defeated",
    "equipped",
    "repaired",
    "dialog",
    "looted",
)


@dataclass(frozen=True)
class Effect:
    kind: str
    input: str | None = None


def _target(*kinds):
    return tuple(Effect(k, "target") for k in kinds)


_SEARCH = (*_target("sighted"), Effect("discovered"))
_MOVE = (Effect("moved"), Effect("discovered"))
_REVIVE = (Effect("revived"),)
_FIGHT = _target("damaged", "defeated")
STARTER_EFFECTS = {
    "approach_known_target": _target("approached", "in_range"),
    "search_nearby": _SEARCH,
    "explore_for": (*_SEARCH, Effect("moved")),
    "move_by_bearing": _MOVE,
    "request_unstuck": _MOVE,
    "walk_out_of_obstacle": _MOVE,
    "leave_water": _MOVE,
    "follow_road_segment": _MOVE,
    "travel_to_known_place": _MOVE,
    "survey_services": _MOVE,
    "scout_waypoint": _MOVE,
    "return_to_corpse": _MOVE,
    "fight": _FIGHT,
    "adaptive_fight": _FIGHT,
    "engage": _target("melee_started"),
    "cast": (Effect("cast", "spell"),),
    "talk": _target("dialog"),
    "choose_dialog_option": (Effect("dialog_changed"),),
    "read": (Effect("read", "quest"),),
    "accept": (Effect("accepted", "quest"),),
    "turn_in": (Effect("rewarded", "quest"),),
    "equip": (Effect("equipped", "item"),),
    "repair": (Effect("repaired", "slot"),),
    "loot": _target("looted"),
    "gather": _target("looted"),
    "open_vendor": _target("vendor"),
    "open_trainer": _target("trainer"),
    "track": (Effect("tracking", "skill_id"),),
    "train": (Effect("trained", "offer"),),
    "use": (Effect("used", "item"),),
    "discard": (Effect("discarded", "item"),),
    "sell": (Effect("sold", "item"),),
    "buy": (Effect("bought", "item"),),
    "craft": (Effect("crafted", "recipe"),),
    "rest": (Effect("healed"), Effect("mana_restored")),
    "retreat": (Effect("escaped"),),
    "release": (Effect("released"),),
    "reclaim": _REVIVE,
    "recover_corpse": _REVIVE,
    "spirit_heal": _REVIVE,
    "recover_and_hearth": (*_REVIVE, Effect("returned_home")),
}

EFFECT_SCHEMA = {
    "type": "array",
    "maxItems": 3,
    "items": {
        "oneOf": [
            {
                "type": "object",
                "properties": {"kind": {"enum": list(UNBOUND)}},
                "required": ["kind"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {"kind": {"enum": list(BOUND)}, "input": {"type": "string"}},
                "required": ["kind", "input"],
                "additionalProperties": False,
            },
        ]
    },
}


def authored_effects(program):
    entries = program.get("effects", [])
    if not isinstance(entries, list) or len(entries) > 3:
        raise ValueError("effects must be an array of at most three observations")
    result = []
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            raise ValueError(f"effects[{index}] must be an object")
        kind, key = item.get("kind"), item.get("input")
        if kind in UNBOUND and item.keys() == {"kind"}:
            result.append(Effect(kind))
        elif (
            kind in BOUND
            and item.keys() == {"kind", "input"}
            and isinstance(key, str)
            and key in program["input_schema"]
        ):
            result.append(Effect(kind, key))
        else:
            raise ValueError(f"effects[{index}] requires a supported kind and its declared input")
    # Re-authoring a starter never weakens the original checks.
    fixed = STARTER_EFFECTS.get(program["name"])
    if fixed and result and tuple(result) != fixed:
        raise ValueError("effects are inherited for starter revisions. Omit effects.")
    if len({e.kind for e in result}) != len(result):
        raise ValueError("effects must have distinct kinds")
    return fixed or tuple(result)


def _id(value):
    if value is None:
        return None
    text = str(value).strip().casefold()
    if text.startswith("0x"):
        try:
            return str(int(text, 16))
        except ValueError:
            pass
    return text


def _matches(value, *options):
    return value is not None and any(_id(value) == _id(o) for o in options)


def _unit(state, value):
    rows = [u for u in state.get("nearby", ()) if _matches(value, u.get("guid"), u.get("name"))]
    return rows[0] if len(rows) == 1 else None


def _gear(state):
    return {
        i["slot_name"]: i for i in state["equipment"] if i and i.get("slot_name") and i.get("guid")
    }


def _equipment(kind, value, slot, before, after):
    if "equipment" not in before or "equipment" not in after:
        return None
    if kind == "equipped" and slot is None:
        old_bags = {i["guid"] for i in before.get("inventory", ()) if i.get("equipped_bag")}
        for bag in after.get("inventory", ()):
            if (
                bag.get("equipped_bag")
                and bag.get("guid")
                and bag["guid"] not in old_bags
                and _matches(value, bag["guid"], bag.get("entry"), bag.get("name"))
            ):
                if "inventory" not in before:
                    return None
                return dict(item=bag["guid"], slot="bag", bag_slot=bag.get("bag_slot"))
    old, new = _gear(before), _gear(after)
    repairs = []
    for key, item in new.items():
        if slot is not None and not _matches(slot, key, item.get("slot")):
            continue
        prior = old.get(key, {})
        if kind == "equipped":
            if prior.get("guid") != item["guid"] and _matches(
                value, item.get("guid"), item.get("entry"), item.get("name")
            ):
                change = dict(slot=key, item=item["guid"], replaced=prior.get("guid"))
                if item.get("requirements") and (not prior or prior.get("requirements")):
                    change["slot_stat_changes"] = item_stat_changes(prior, item)
                return change
        elif prior.get("guid") == item["guid"]:
            a, b = prior.get("durability"), item.get("durability")
            if a is None or b is None:
                if slot is not None:
                    return None
            elif b > a:
                repairs.append(dict(slot=key, item=item["guid"], durability_gain=b - a))
    if not repairs:
        return False
    cost = before["character"].get("money")
    remaining = after["character"].get("money")
    if cost is not None and remaining is not None:
        repairs[0]["copper_spent"] = cost - remaining
    if len(repairs) > 1:
        repairs[0]["also_repaired"] = repairs[1:]
    return repairs[0]


def _measure(effect, args, before, after, events):
    """Return concrete evidence, False for no change, or None if unobservable."""
    k = effect.kind
    value = args.get(effect.input)
    a, b = before["character"], after["character"]
    if effect.input and value is None and k != "repaired":
        return None
    if k in _RECEIPTS:
        event, fields = _RECEIPTS[k]
        if k in ("vendor", "trainer") and (source := _unit(before, value)):
            value = source["guid"]
        if k == "cast" and isinstance(value, str) and not value.isdecimal():
            matches = [
                s["id"] for s in before.get("spellbook", ()) if _matches(value, s.get("name"))
            ]
            if len(matches) != 1:
                return None
            value = matches[0]
        for e in events:
            if e["kind"] != event or not _matches(value, *(e.get(f) for f in fields)):
                continue
            if k == "crafted" and not e.get("outputs"):
                continue
            if k in ("bought", "sold") and not e.get("count"):
                continue
            if k == "cast" and not _matches(a["guid"], e.get("caster")):
                continue
            if k == "used" and e.get("result") not in ("started", "launched"):
                continue
            return dict(event=event, sequence=e["sequence"], subject=value)
        return False
    if k in ("equipped", "repaired"):
        return _equipment(k, value, value if k == "repaired" else args.get("slot"), before, after)
    if k == "returned_home":
        home = (before.get("home_travel") or {}).get("destination") or {}
        if not home.get("position") or home.get("map_id") is None:
            return None
        for e in events:
            if (
                e["kind"] == "teleported"
                and e.get("map") == home["map_id"]
                and e.get("position")
                and math.dist(
                    [home["position"][axis] for axis in "xyz"],
                    [e["position"][axis] for axis in "xyz"],
                )
                <= 5
            ):
                return dict(sequence=e["sequence"], destination=home.get("name"))
        return False
    if k == "moved":
        if a.get("map_id") != b.get("map_id") or not a.get("position") or not b.get("position"):
            return None
        distance = math.dist(
            [a["position"][axis] for axis in "xyz"], [b["position"][axis] for axis in "xyz"]
        )
        return distance >= 1 and dict(yards=round(distance, 1))
    if k == "discovered":
        return next(
            (
                dict(area=e.get("area"), sequence=e["sequence"])
                for e in events
                if e["kind"] == "area_discovered"
            ),
            False,
        )
    if k in ("healed", "mana_restored", "escaped", "revived", "released"):
        field = {
            "healed": "health",
            "mana_restored": "mana",
            "escaped": "in_combat",
            "revived": "alive",
            "released": "ghost",
        }[k]
        x, y = a.get(field), b.get(field)
        if x is None or y is None or k == "escaped" and not b.get("alive"):
            return None
        return (y < x if k == "escaped" else y > x) and {field: [x, y]}
    if k == "dialog_changed":
        return next(
            (
                dict(sequence=e["sequence"])
                for e in events
                if e["kind"]
                in ("dialog", "dialog_closed", "quest_accepted", "quest_rewarded", "gossip_poi")
            ),
            False,
        )
    u = _unit(before, value)
    if (
        not u
        and k != "sighted"
        and any(_matches(value, r.get("name")) for r in before.get("nearby", ()))
    ):
        return None  # An ambiguous name cannot become specific when one mob leaves.
    guid = u.get("guid") if u else value
    v = _unit(after, guid)
    if k == "melee_started":
        return next(
            (
                dict(sequence=e["sequence"], target=guid)
                for e in events
                if e["kind"] == "attack_started"
                and _matches(a["guid"], e.get("attacker"))
                and _matches(guid, e.get("target"))
            ),
            False,
        )
    if k == "dialog":
        return next(
            (
                dict(sequence=e["sequence"], target=guid)
                for e in events
                if e["kind"] == "dialog" and _matches(guid, e["dialog"].get("guid"))
            ),
            False,
        )
    if k == "looted":
        if "inventory" not in before or "inventory" not in after:
            return None
        if not any(e["kind"] == "loot_opened" and _matches(guid, e.get("guid")) for e in events):
            return False

        def count(s):
            return sum(
                i.get("count", 1)
                for i in s["inventory"]
                if args.get("item") is None or _matches(args["item"], i.get("entry"), i.get("name"))
            )

        items = count(after) - count(before)
        copper = b.get("money", 0) - a.get("money", 0)
        return (items > 0 or args.get("item") is None and copper > 0) and dict(
            items=items, copper=copper
        )
    if "nearby" not in before or "nearby" not in after or a.get("map_id") != b.get("map_id"):
        return None
    if k == "sighted":
        kind = args.get("target_kind", "any")
        if search_satisfied(before, value, kind) or not search_satisfied(after, value, kind):
            return False
        return dict(target=value, **({"area": True} if in_area(b, value) else {}))
    if k in ("damaged", "defeated") and u:
        hit = any(
            e["kind"] in {"melee", "spell_damage"}
            and _matches(guid, e.get("target"))
            and _matches(a["guid"], e.get("attacker"))
            and e.get("damage", 0) > 0
            for e in events
        )
        if k == "damaged" and hit:
            return dict(target=guid)
        if (
            k == "defeated"
            and u.get("alive")
            and any(
                e["kind"] == "xp_gained"
                and e.get("exp_type") == "kill"
                and _matches(guid, e.get("target"))
                for e in events
            )
        ):
            return dict(target=guid)
        if (
            not v
            or not hit
            and (v.get("health") != u.get("health") or v.get("alive") != u.get("alive"))
        ):
            return None
    if not v:
        return None
    if k == "in_range":
        if v.get("distance") is None:
            return None
        # Already in range is a true fact, but remaining there is no new effect.
        if u and u.get("distance") is not None and u["distance"] <= 4:
            return None
        return v["distance"] <= 4 and dict(target=v["guid"], yards=v["distance"])
    if not u:
        return None
    if k == "defeated":
        if "alive" not in u or "alive" not in v:
            return None
        return u["alive"] and not v["alive"] and dict(target=guid)
    if k not in ("approached", "damaged"):
        return None
    field = "distance" if k == "approached" else "health"
    x, y = u.get(field), v.get(field)
    if x is None or y is None:
        return None
    return y < x and dict(target=guid, **{field: [x, y]})


def measure(contract, args, before, after, events):
    """Measure only this character, journal and action interval, including on replay."""
    if not contract:
        return []
    a, b = before.get("character") or {}, after.get("character") or {}
    start, end = before.get("event_sequence", 0), after.get("event_sequence", 0)
    journal = before.get("journal_id")
    valid = (
        journal
        and journal == after.get("journal_id")
        and a.get("guid")
        and a["guid"] == b.get("guid")
        and start <= end
    )
    fresh = [
        e
        for e in events
        if e.get("journal_id") == journal
        and start < e.get("sequence", 0) <= end
        and (e.get("event_source") == "client" or e.get("event_source", "").startswith("SMSG_"))
    ]
    valid = valid and not any(e["kind"] == "disconnected" for e in events)
    rows = []
    for effect in contract:
        evidence = _measure(effect, args, before, after, fresh) if valid else None
        status = "unknown" if evidence is None else "verified" if evidence else "unconfirmed"
        rows.append(dict(kind=effect.kind, status=status, **(evidence or {})))
    return rows

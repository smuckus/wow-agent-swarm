"""Player-equivalent local mechanics for the single-agent quest benchmark."""

import asyncio
import contextlib
import math
import re
import time
from collections.abc import Mapping

from wowswarm.client import packets
from wowswarm.client.quests import (
    observed_quest_counts,
    quest_objectives_satisfied,
    quest_target_summary,
)
from wowswarm.runtime import SkillResult

RADIUS = 130.0
HEADINGS = {"N": 0, "NE": -45, "E": -90, "SE": -135, "S": 180, "SW": 135, "W": 90, "NW": 45}
REPAIR_SLOT_PRIORITY = {
    "main_hand": 0,
    "off_hand": 1,
    "chest": 2,
    "legs": 3,
    "boots": 4,
    "hands": 5,
    "waist": 6,
    "wrist": 7,
    "shoulders": 8,
    "head": 9,
    "back": 10,
}
REPAIR_QUALITY_FACTORS = {
    "poor": 0.6,
    "normal": 0.8,
    "uncommon": 1.0,
    "rare": 1.25,
    "epic": 2.5,
    "legendary": 3.0,
}
MANA_CLASSES = frozenset({"druid", "mage", "paladin", "priest", "shaman", "warlock"})
WEAPON_SKILL_BY_SUBTYPE = {
    "bow": "bows",
    "crossbow": "crossbows",
    "dagger": "daggers",
    "fist weapon": "fist weapons",
    "gun": "guns",
    "one-handed axe": "one-handed axes",
    "one-handed mace": "one-handed maces",
    "one-handed sword": "one-handed swords",
    "polearm": "polearms",
    "staff": "staves",
    "thrown": "thrown",
    "two-handed axe": "two-handed axes",
    "two-handed mace": "two-handed maces",
    "two-handed sword": "two-handed swords",
    "wand": "wands",
}
WEAPON_SKILL_NAMES = frozenset(WEAPON_SKILL_BY_SUBTYPE.values())
DRINK_SPELL_ID = 430


def repair_cost_floor(snapshot: Mapping) -> int | None:
    """Conservative copper estimate for the first item repair prioritizes."""
    estimates = []
    for item in snapshot.get("equipment", ()) or ():
        if not isinstance(item, Mapping):
            continue
        maximum = int(item.get("max_durability") or 0)
        current = int(item.get("durability") or 0)
        if maximum <= 0 or current >= maximum:
            continue
        level = int(item.get("item_level") or 0)
        quality = str(item.get("quality") or "").strip().casefold()
        factor = REPAIR_QUALITY_FACTORS.get(quality)
        if level <= 0 or factor is None:
            continue
        multiplier = max(1, level // 6)
        slot = str(item.get("slot_name") or "")
        ratio = current / maximum
        priority = (REPAIR_SLOT_PRIORITY.get(slot, 20), ratio, slot)
        estimates.append((priority, max(1, int((maximum - current) * factor * multiplier))))
    if not estimates:
        return None
    estimates.sort(key=lambda row: row[0])
    return estimates[0][1]


def vendor_sell_proceeds(item: Mapping) -> int:
    """Expected vendor copper after VMaNGOS deducts missing-durability cost."""
    sell_price = int(item.get("sell_price") or 0)
    if sell_price <= 0:
        return 0
    maximum = int(item.get("max_durability") or 0)
    current = int(item.get("durability") or 0)
    if maximum <= 0 or current >= maximum:
        return sell_price
    level = int(item.get("item_level") or 0)
    quality = str(item.get("quality") or "").strip().casefold()
    factor = REPAIR_QUALITY_FACTORS.get(quality)
    if level <= 0 or factor is None:
        return 1
    repair_cost = max(1, int((maximum - current) * factor * max(1, level // 6)))
    if repair_cost > sell_price:
        return 1
    return sell_price - repair_cost


def _main_hand_broken(snapshot: Mapping) -> bool:
    for item in snapshot.get("equipment", ()) or ():
        if not isinstance(item, Mapping) or item.get("slot_name") != "main_hand":
            continue
        maximum = int(item.get("max_durability") or 0)
        durability = int(item.get("durability") or 0)
        return maximum > 0 and durability <= 0
    return False


def _repair_funding_candidates(snapshot: Mapping) -> list[dict]:
    """Spare or broken items this character can vendor to pay for a weapon repair."""
    if not _main_hand_broken(snapshot):
        return []
    character = snapshot.get("character") or {}
    character_class = str(character.get("class") or "").strip().casefold()
    equipment = [row for row in snapshot.get("equipment", ()) or () if isinstance(row, Mapping)]
    equipped_guids = {str(row.get("guid") or "").casefold() for row in equipment if row.get("guid")}
    equipped_weapon_levels = [
        int(row.get("item_level") or 0)
        for row in equipment
        if str(row.get("category") or "").strip().casefold() == "weapon"
        and int(row.get("max_durability") or 0) > 0
    ]
    best_equipped_weapon_level = max(equipped_weapon_levels, default=0)
    weapon_skills = {
        str(spell.get("name") or "").strip().casefold()
        for spell in snapshot.get("spellbook", ()) or ()
        if isinstance(spell, Mapping)
        and str(spell.get("name") or "").strip().casefold() in WEAPON_SKILL_NAMES
    }
    protected_entries = {6948}
    for quest_id in snapshot.get("quest_log") or {}:
        observed = (snapshot.get("quests") or {}).get(quest_id)
        if not isinstance(observed, Mapping):
            continue
        for objective in observed.get("objectives") or ():
            if not isinstance(objective, Mapping):
                continue
            item_id = objective.get("required_item_id")
            if isinstance(item_id, int) and item_id > 0:
                protected_entries.add(item_id)

    def broken_armor_candidate(item: Mapping, *, priority: int, equipped: bool) -> dict | None:
        guid = str(item.get("guid") or "").casefold()
        entry = item.get("entry")
        if not guid or not isinstance(entry, int) or entry in protected_entries:
            return None
        category = str(item.get("category") or "").strip().casefold()
        subtype = str(item.get("subtype") or "").strip().casefold()
        if category != "armor" or subtype == "quest":
            return None
        slot_name = str(item.get("slot_name") or "").strip().casefold()
        if equipped and slot_name in {"", "main_hand", "off_hand"}:
            return None
        maximum = int(item.get("max_durability") or 0)
        durability = int(item.get("durability") or 0)
        broken = bool(item.get("broken")) or (maximum > 0 and durability <= 0)
        if maximum <= 0 or not broken:
            return None
        vendor_copper = vendor_sell_proceeds(item)
        if vendor_copper <= 0:
            return None
        name = str(item.get("name") or "").strip() or f"item {entry}"
        return {
            "priority": priority,
            "guid": guid,
            "entry": entry,
            "name": name,
            "stack_count": 1 if equipped else max(1, int(item.get("count") or 1)),
            "vendor_copper": vendor_copper,
            "item_level": int(item.get("item_level") or 0),
            "liquidation_rank": (100 - REPAIR_SLOT_PRIORITY.get(slot_name, 20) if equipped else 0),
            "requires_unequip": equipped,
            "reason": (
                "broken equipped armor provides no armor and can fund the weapon repair"
                if equipped
                else "broken spare armor provides no armor and can fund the weapon repair"
            ),
        }

    candidates = []
    for item in snapshot.get("inventory", ()) or ():
        if not isinstance(item, Mapping):
            continue
        guid = str(item.get("guid") or "").casefold()
        entry = item.get("entry")
        if (
            not guid
            or guid in equipped_guids
            or not isinstance(entry, int)
            or entry in protected_entries
        ):
            continue
        count = int(item.get("count") or 0)
        vendor_copper = vendor_sell_proceeds(item)
        category = str(item.get("category") or "").strip().casefold()
        subtype = str(item.get("subtype") or "").strip().casefold()
        if count <= 0 or vendor_copper <= 0 or category.startswith("quest") or subtype == "quest":
            continue
        name = str(item.get("name") or "").strip() or f"item {entry}"
        spells = item.get("item_spells") or ()
        if (
            character_class not in MANA_CLASSES
            and category == "consumable"
            and any(
                isinstance(spell, (list, tuple)) and spell and spell[0] == DRINK_SPELL_ID
                for spell in spells
            )
        ):
            candidates.append(
                {
                    "priority": 0,
                    "guid": guid,
                    "entry": entry,
                    "name": name,
                    "stack_count": count,
                    "vendor_copper": vendor_copper,
                    "reason": "mana drink is unusable by this class",
                }
            )
            continue
        if category == "armor":
            candidate = broken_armor_candidate(item, priority=3, equipped=False)
            if candidate is not None:
                candidates.append(candidate)
            continue
        if category != "weapon":
            continue
        broken = bool(item.get("broken")) or (
            int(item.get("max_durability") or 0) > 0 and int(item.get("durability") or 0) <= 0
        )
        item_level = int(item.get("item_level") or 0)
        if broken and item_level > 0 and best_equipped_weapon_level > item_level:
            candidates.append(
                {
                    "priority": 1,
                    "guid": guid,
                    "entry": entry,
                    "name": name,
                    "stack_count": count,
                    "vendor_copper": vendor_copper,
                    "reason": "broken spare weapon is worse than the equipped weapon",
                }
            )
            continue
        required_skill = WEAPON_SKILL_BY_SUBTYPE.get(subtype)
        if weapon_skills and required_skill and required_skill not in weapon_skills and broken:
            candidates.append(
                {
                    "priority": 2,
                    "guid": guid,
                    "entry": entry,
                    "name": name,
                    "stack_count": count,
                    "vendor_copper": vendor_copper,
                    "reason": f"weapon skill {required_skill} is not trained",
                }
            )
    for item in equipment:
        candidate = broken_armor_candidate(item, priority=4, equipped=True)
        if candidate is not None:
            candidates.append(candidate)

    def candidate_order(row: Mapping) -> tuple:
        if int(row["priority"]) >= 3:
            return (
                int(row["priority"]),
                int(row.get("item_level") or 0),
                int(row.get("liquidation_rank") or 0),
                int(row["vendor_copper"]),
                int(row["entry"]),
                str(row["guid"]),
            )
        return (
            int(row["priority"]),
            int(row["vendor_copper"]),
            int(row["entry"]),
            str(row["guid"]),
        )

    candidates.sort(key=candidate_order)
    return candidates


def repair_funding_plan(snapshot: Mapping) -> list[dict] | None:
    """Return the items needed to fund a broken main-hand repair, if possible."""
    if not _main_hand_broken(snapshot):
        return None
    cost = repair_cost_floor(snapshot)
    if cost is None:
        return None
    money = int((snapshot.get("character") or {}).get("money") or 0)
    if money >= cost:
        return []
    shortfall = cost - money
    plan = []
    raised = 0
    for candidate in _repair_funding_candidates(snapshot):
        if raised >= shortfall:
            break
        price = int(candidate["vendor_copper"])
        stack_count = int(candidate["stack_count"])
        count = min(stack_count, max(1, math.ceil((shortfall - raised) / price)))
        plan.append({**candidate, "count": count})
        raised += count * price
    return plan if raised >= shortfall else None


def coordinates(position: dict) -> tuple[float, float, float]:
    return position["x"], position["y"], position["z"]


def visible(snapshot: dict, name: str, *, alive: bool | None = None) -> dict | None:
    matches = [
        unit
        for unit in snapshot["nearby"]
        if name.casefold()
        in (str(unit.get("name", "")).casefold(), str(unit.get("guid", "")).casefold())
        and (alive is None or bool(unit.get("alive", True)) is alive)
    ]
    if not matches:
        return None
    return min(matches, key=lambda unit: unit.get("distance", float("inf")))


def action_result(result: dict, expected: str) -> SkillResult:
    reason = result.get("reason") or result.get("kind") or result["result"]
    return SkillResult("done" if result["result"] == expected else "needs_replan", reason)


def _creature_names(snapshot: dict) -> dict[int, str]:
    names: dict[int, str] = {}
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("type") != "creature":
            continue
        entry = unit.get("entry")
        name = unit.get("name")
        if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name.strip():
            names.setdefault(entry, name.strip()[:48])
    gameobjects = {
        name.casefold()
        for name in _gameobject_names(snapshot).values()
        if isinstance(name, str) and name.strip()
    }
    raw = snapshot.get("creature_names")
    if isinstance(raw, Mapping):
        for entry, name in raw.items():
            try:
                creature_id = int(entry)
            except (TypeError, ValueError):
                continue
            if (
                creature_id > 0
                and isinstance(name, str)
                and name.strip()
                and name.strip().casefold() not in gameobjects
            ):
                names.setdefault(creature_id, name.strip()[:48])
    return names


def _item_names(snapshot: dict) -> dict[int, str]:
    names: dict[int, str] = {}
    for item in snapshot.get("inventory", ()):
        if not isinstance(item, Mapping):
            continue
        entry = item.get("entry")
        name = item.get("name")
        if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name.strip():
            names.setdefault(entry, name.strip()[:48])
    raw = snapshot.get("item_names")
    if isinstance(raw, Mapping):
        for entry, name in raw.items():
            try:
                item_id = int(entry)
            except (TypeError, ValueError):
                continue
            if item_id > 0 and isinstance(name, str) and name.strip():
                names.setdefault(item_id, name.strip()[:48])
    return names


def _gameobject_names(snapshot: dict) -> dict[int, str]:
    names: dict[int, str] = {}
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("type") != "gameobject":
            continue
        entry = unit.get("entry")
        name = unit.get("name")
        if isinstance(entry, int) and entry > 0 and isinstance(name, str) and name.strip():
            names.setdefault(entry, name.strip()[:48])
    raw = snapshot.get("gameobject_names")
    if isinstance(raw, Mapping):
        for entry, name in raw.items():
            try:
                gameobject_id = int(entry)
            except (TypeError, ValueError):
                continue
            if gameobject_id > 0 and isinstance(name, str) and name.strip():
                names.setdefault(gameobject_id, name.strip()[:48])
    return names


_KILL_PHRASE = re.compile(
    r"\b(\d+)\s+([A-Z][A-Za-z'’-]*(?:\s+[A-Z][A-Za-z'’-]*){0,3}?)"
    r"(?=\s+(?:and|or|then|before|after|while|to|from)\b|[.,;:]|$)"
)

_ITEM_PHRASE = re.compile(
    r"\b(\d+)\s+([A-Z][A-Za-z'’-]*(?:\s+(?:(?:of|the|a|an)\s+)?[A-Z][A-Za-z'’-]*){0,4}?)"
    r"(?=\s+(?:and|or|then|before|after|while|to|from|for|in|at|near|outside|inside|by|on|"
    r"beside|within|between|when|once|if)\b|[.,;:]|$)"
)

_KILL_CLAUSE = re.compile(
    r"\b(?:kill|slay|destroy|defeat|eliminate|assassinate)\b\s+(.+?)(?="
    r"\.|;|\b(?:bring|collect|gather|return|report|then)\b|$)",
    re.IGNORECASE,
)


def _singular_candidates(phrase: str) -> list[str]:
    normalized = " ".join(phrase.split()).strip(" .,;:").casefold()
    if not normalized:
        return []
    candidates = [normalized]
    words = normalized.split()
    last = words[-1]
    endings: list[str] = []
    if last.endswith("ies") and len(last) > 3:
        endings.extend((last[:-1], last[:-3] + "y"))
    elif last.endswith("es") and len(last) > 2:
        endings.extend((last[:-1], last[:-2]))
    elif last.endswith("s") and not last.endswith("ss"):
        endings.append(last[:-1])
    for ending in endings:
        candidate = " ".join([*words[:-1], ending])
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _singular_phrase(phrase: str) -> str:
    """Normalize a simple plural objective phrase while preserving display casing."""
    normalized = " ".join(str(phrase).split()).strip(" .,;:")
    words = normalized.split()
    if not words:
        return normalized
    last = words[-1]
    folded = last.casefold()
    if len(last) <= 1 or not folded.endswith("s") or folded.endswith(("ss", "us", "is")):
        return normalized
    return " ".join([*words[:-1], last[:-1]])


def _kill_clauses(text: str) -> list[str]:
    clauses = []
    for match in _KILL_CLAUSE.finditer(text):
        clause = re.sub(r"\s+", " ", match.group(1)).strip(" ,;:.")
        clause = re.sub(r"\b(?:and|or)\s*$", "", clause, flags=re.IGNORECASE).strip(" ,;:.")
        if clause:
            clauses.append(clause)
    return clauses


def _split_kill_names(clause: str) -> list[str]:
    names = []
    for part in re.split(r"\s*(?:,|\band\b|\bor\b)\s*", clause, flags=re.IGNORECASE):
        name = part.strip(" .,;:")
        name = re.sub(r"^(?:the|a|an)\s+", "", name, flags=re.IGNORECASE)
        if name and name[0].isupper():
            names.append(name)
    return names


def _kill_target_phrases(text: str) -> list[tuple[int, str]]:
    phrases = []
    for clause in _kill_clauses(text):
        numeric = [(int(count), phrase.strip()) for count, phrase in _KILL_PHRASE.findall(clause)]
        if numeric:
            phrases.extend(numeric)
        else:
            phrases.extend((0, name) for name in _split_kill_names(clause))
    return phrases


def quest_kill_names(observed: Mapping) -> list[str]:
    """Extract named kill targets from narrative objective text."""
    parts = [observed.get("objective_text")]
    objective_texts = observed.get("objective_texts")
    if isinstance(objective_texts, (list, tuple)):
        parts.extend(objective_texts)
    names = []
    seen = set()
    for part in parts:
        if not isinstance(part, str):
            continue
        for _count, phrase in _kill_target_phrases(part):
            name = _singular_phrase(phrase)
            key = name.casefold()
            if name and key not in seen:
                seen.add(key)
                names.append(name)
    return names


def _item_target_phrases(text: str) -> list[tuple[int, str]]:
    if not re.search(
        r"\b(?:require|requires|required|collect|gather|bring|obtain|find|get)\b",
        text,
        re.IGNORECASE,
    ):
        return []
    return [(int(count), phrase.strip()) for count, phrase in _ITEM_PHRASE.findall(text)]


_ITEM_NOUNS = {
    "bone",
    "bones",
    "claw",
    "claws",
    "ear",
    "ears",
    "eye",
    "eyes",
    "fang",
    "fangs",
    "feather",
    "feathers",
    "fur",
    "furs",
    "gill",
    "gills",
    "head",
    "heads",
    "heart",
    "hearts",
    "horn",
    "horns",
    "liver",
    "livers",
    "meat",
    "paw",
    "paws",
    "pelt",
    "pelts",
    "scale",
    "scales",
    "silk",
    "tail",
    "tails",
    "tallow",
    "tooth",
    "teeth",
    "venom",
    "web",
    "webs",
    "wing",
    "wings",
}
_CONTAINER_NOUNS = {
    "barrel",
    "barrels",
    "box",
    "boxes",
    "chest",
    "chests",
    "container",
    "containers",
    "crate",
    "crates",
    "sack",
    "sacks",
    "supplies",
    "supply",
}
_HEALING_FOOD_WORDS = (
    "apple",
    "banana",
    "berry",
    "berries",
    "biscuit",
    "bread",
    "cake",
    "cap",
    "cheese",
    "chowder",
    "corn",
    "egg",
    "fillet",
    "fish",
    "fruit",
    "haunch",
    "jerky",
    "loaf",
    "meat",
    "mushroom",
    "pie",
    "potato",
    "ribs",
    "roast",
    "soup",
    "stew",
)
_PHRASE_STOPWORDS = {"a", "an", "and", "of", "the"}
_DIRECTION_WORDS = {
    "north": "N",
    "northeast": "NE",
    "east": "E",
    "southeast": "SE",
    "south": "S",
    "southwest": "SW",
    "west": "W",
    "northwest": "NW",
}


def _phrase_tokens(phrase: str) -> set[str]:
    tokens: set[str] = set()
    for word in re.findall(r"[a-z]+", str(phrase).casefold()):
        if len(word) < 2 or word in _PHRASE_STOPWORDS:
            continue
        tokens.update(_singular_candidates(word))
    return tokens


def healing_consumable(snapshot: dict) -> dict | None:
    """Choose a carried healing potion or food item for recovery."""
    best = None
    for item in snapshot.get("inventory", ()):
        if not isinstance(item, Mapping):
            continue
        if str(item.get("category") or "").casefold() != "consumable":
            continue
        if int(item.get("count") or 0) <= 0:
            continue
        name = str(item.get("name") or "").casefold()
        spell_ids = set()
        for effect in item.get("item_spells") or ():
            if isinstance(effect, Mapping):
                spell_id = effect.get("spell") or effect.get("spell_id") or effect.get("id")
            elif isinstance(effect, (list, tuple)) and effect:
                spell_id = effect[0]
            else:
                spell_id = None
            if isinstance(spell_id, int) and spell_id > 0:
                spell_ids.add(spell_id)
        if 439 in spell_ids or ("healing" in name and "potion" in name):
            rank = 0
        elif 433 in spell_ids or any(word in name for word in _HEALING_FOOD_WORDS):
            rank = 1
        else:
            continue
        candidate = (rank, -int(item.get("count") or 0), item)
        if best is None or candidate[:2] < best[:2]:
            best = candidate
    return best[2] if best is not None else None


def direction_from_text(text: str) -> str | None:
    lowered = str(text).casefold()
    for word, heading in _DIRECTION_WORDS.items():
        if re.search(rf"\b{word}\b", lowered):
            return heading
    return None


_OFFENSIVE_SPELL_HINTS = (
    "arcane missile",
    "arcane explosion",
    "chain lightning",
    "corruption",
    "earth shock",
    "fire blast",
    "fireball",
    "flame shock",
    "frostbolt",
    "heroic strike",
    "holy fire",
    "immolate",
    "insect swarm",
    "lightning bolt",
    "mind blast",
    "moonfire",
    "rend",
    "searing pain",
    "shadow bolt",
    "shadow word",
    "sinister strike",
    "smite",
    "soul fire",
    "starfire",
    "wrath",
)

_HEALING_SPELL_HINTS = (
    "holy light",
    "rejuvenation",
    "regrowth",
)


def _spell_affordable(snapshot: dict, spell: Mapping) -> bool:
    if not spell.get("ready"):
        return False
    power_type = str(spell.get("power_type") or "mana").casefold()
    resource = (snapshot.get("character") or {}).get(power_type)
    cost = int(spell.get("power_cost") or 0)
    if not isinstance(resource, (int, float)) or isinstance(resource, bool):
        return True
    return resource >= cost


def offensive_spell(snapshot: dict, *, exclude: set[int] | None = None) -> int | None:
    """Return a ready, affordable damaging spell copied from the spellbook."""
    excluded = exclude or set()
    for spell in snapshot.get("spellbook", ()):
        if not isinstance(spell, Mapping) or not _spell_affordable(snapshot, spell):
            continue
        name = str(spell.get("name") or "").casefold()
        if not any(hint in name for hint in _OFFENSIVE_SPELL_HINTS):
            continue
        spell_id = spell.get("id")
        if isinstance(spell_id, int) and spell_id > 0 and spell_id not in excluded:
            return spell_id
    return None


_RANGED_OFFENSIVE_SPELL_HINTS = (
    ("arcane missile", 30.0),
    ("chain lightning", 30.0),
    ("corruption", 30.0),
    ("earth shock", 18.0),
    ("fire blast", 18.0),
    ("fireball", 30.0),
    ("flame shock", 18.0),
    ("frostbolt", 28.0),
    ("holy fire", 30.0),
    ("immolate", 30.0),
    ("insect swarm", 30.0),
    ("lightning bolt", 30.0),
    ("mind blast", 30.0),
    ("moonfire", 30.0),
    ("searing pain", 30.0),
    ("shadow bolt", 30.0),
    ("shadow word", 30.0),
    ("smite", 30.0),
    ("soul fire", 30.0),
    ("starfire", 30.0),
    ("wrath", 30.0),
)


def _ranged_cast_range(snapshot: Mapping, *, preferred_spell: int | None = None) -> float | None:
    ranges = []
    for spell in snapshot.get("spellbook", ()) or ():
        if not isinstance(spell, Mapping) or not _spell_affordable(snapshot, spell):
            continue
        spell_id = spell.get("id")
        if preferred_spell is not None and spell_id != preferred_spell:
            continue
        name = str(spell.get("name") or "").casefold()
        for hint, range_yards in _RANGED_OFFENSIVE_SPELL_HINTS:
            if hint in name:
                ranges.append(range_yards)
                break
    return max(ranges) if ranges else None


def healing_spell(snapshot: dict) -> int | None:
    """Return a ready, affordable direct healing spell copied from the spellbook."""
    for spell in snapshot.get("spellbook", ()):
        if not isinstance(spell, Mapping) or not _spell_affordable(snapshot, spell):
            continue
        name = str(spell.get("name") or "").casefold()
        words = set(name.split())
        if not ({"heal", "healing"} & words or any(hint in name for hint in _HEALING_SPELL_HINTS)):
            continue
        spell_id = spell.get("id")
        if isinstance(spell_id, int) and spell_id > 0:
            return spell_id
    return None


COMBAT_ESCAPE_YARDS = 45.0
MOVEMENT_CHECK_YARDS = 15.0
ROAD_MOVE_SEGMENT_YARDS = 20.0
ROAD_GOTO_MIN_YARDS = 45.0


def active_attackers(snapshot: dict) -> list[dict]:
    """Return living units currently targeting this character."""
    own_guid = str((snapshot.get("character") or {}).get("guid") or "").casefold()
    if not own_guid:
        return []
    found = {}
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("alive", True) is False:
            continue
        if str(unit.get("target") or "").casefold() != own_guid:
            continue
        key = str(unit.get("guid") or unit.get("name") or len(found))
        found.setdefault(key, dict(unit))
    return list(found.values())


def retreat_destinations(
    snapshot: dict,
    threats: list[dict],
    target: Mapping | None = None,
    *,
    safe_position: Mapping | None = None,
) -> list[tuple[float, float, float]]:
    """Rank nearby retreat points, preferring clearance and reachable directions."""
    position = (snapshot.get("character") or {}).get("position")
    if not isinstance(position, Mapping):
        return []
    try:
        x, y, z = (
            float(position["x"]),
            float(position["y"]),
            float(position.get("z") or 0.0),
        )
    except (KeyError, TypeError, ValueError):
        return []
    threat_positions = []
    for unit in [*threats, *([target] if isinstance(target, Mapping) else [])]:
        other = unit.get("position") if isinstance(unit, Mapping) else None
        if not isinstance(other, Mapping):
            continue
        try:
            threat_positions.append((float(other["x"]), float(other["y"])))
        except (KeyError, TypeError, ValueError):
            continue
    scored = []
    for step in range(8):
        angle = math.radians(step * 45)
        px = x + COMBAT_ESCAPE_YARDS * math.cos(angle)
        py = y + COMBAT_ESCAPE_YARDS * math.sin(angle)
        clearance = (
            min(math.hypot(px - tx, py - ty) for tx, ty in threat_positions)
            if threat_positions
            else 0.0
        )
        scored.append((clearance, angle))
    scored.sort(key=lambda row: (-row[0], row[1]))
    candidates = []

    def add_direction(angle: float) -> None:
        for radius in (COMBAT_ESCAPE_YARDS, 20.0):
            candidates.append((x + radius * math.cos(angle), y + radius * math.sin(angle), z))

    safe_direction = None
    if isinstance(safe_position, Mapping):
        try:
            sx, sy = float(safe_position["x"]), float(safe_position["y"])
        except (KeyError, TypeError, ValueError):
            sx = sy = None
        if sx is not None and sy is not None and math.hypot(sx - x, sy - y) > 1.0:
            safe_direction = math.atan2(sy - y, sx - x)

    if threat_positions:
        primary = scored[:2]
        remaining = scored[2:]
    else:
        primary = []
        remaining = scored
    for _clearance, angle in primary:
        add_direction(angle)
    if safe_direction is not None:
        add_direction(safe_direction)
    for _clearance, angle in remaining:
        add_direction(angle)

    unique = []
    for candidate in candidates:
        if any(
            math.hypot(candidate[0] - seen[0], candidate[1] - seen[1]) <= 0.5 for seen in unique
        ):
            continue
        unique.append(candidate)
    return unique


def movement_danger(snapshot: dict) -> bool:
    """Whether movement should stop and disengage from active attackers."""
    character = snapshot.get("character") or {}
    if character.get("alive", True) is False:
        return False
    attackers = active_attackers(snapshot)
    if not character.get("in_combat") and not attackers:
        return False
    if len(attackers) >= 2:
        return True
    health = int(character.get("health") or 0)
    max_health = int(character.get("max_health") or 0)
    ratio = health / max_health if max_health > 0 else 1.0
    return ratio <= 0.60


_SERVICE_FLAGS = (
    "is_questgiver",
    "is_vendor",
    "is_flightmaster",
    "is_trainer",
    "is_innkeeper",
    "is_auctioneer",
    "can_repair",
)


def matching_visible(
    snapshot: dict, name: str, *, alive: bool = True, allow_contested: bool = True
) -> dict | None:
    """Find the best visible match, preferring mobs not fighting another unit."""
    key = name.casefold()
    nearby = [unit for unit in snapshot.get("nearby", ()) if isinstance(unit, Mapping)]
    matches = [
        unit
        for unit in nearby
        if str(unit.get("name", "")).casefold() == key
        and (alive is None or bool(unit.get("alive", True)) is alive)
    ]
    if not matches:
        candidates = set(_singular_candidates(name))
        matches = [
            unit
            for unit in nearby
            if str(unit.get("name", "")).casefold() in candidates
            and (alive is None or bool(unit.get("alive", True)) is alive)
        ]
    if not matches:
        return None
    own_guid = str((snapshot.get("character") or {}).get("guid") or "").casefold()
    claimed = {
        str(unit.get("target")).casefold()
        for unit in nearby
        if unit.get("type") == "player"
        and own_guid
        and str(unit.get("guid", "")).casefold() != own_guid
        and unit.get("target")
    }

    def contested(unit: Mapping) -> bool:
        if any(unit.get(flag) for flag in _SERVICE_FLAGS):
            return False
        target = unit.get("target")
        if str(unit.get("guid", "")).casefold() in claimed:
            return True
        return bool(
            own_guid and unit.get("in_combat") and target and str(target).casefold() != own_guid
        )

    ranked = sorted(matches, key=lambda unit: (contested(unit), unit.get("distance", float("inf"))))
    uncontested = [unit for unit in ranked if not contested(unit)]
    if not uncontested:
        return ranked[0] if allow_contested else None
    if not own_guid:
        return uncontested[0]
    nearest = float(uncontested[0].get("distance", float("inf")))
    choices = [
        unit for unit in uncontested if float(unit.get("distance", float("inf"))) <= nearest + 15
    ]
    if len(choices) <= 1:
        return choices[0] if choices else uncontested[0]
    try:
        digits = re.sub(r"[^0-9a-f]", "", own_guid)
        value = int(digits or "0", 16)
    except ValueError:
        value = 0
    value ^= value >> 16
    value = (value * 0x7FEB352D) & 0xFFFFFFFF
    value ^= value >> 15
    return choices[value % len(choices)]


def quest_summary(snapshot: dict, observed: Mapping, *, known_names: Mapping | None = None) -> dict:
    """Return quest targets with observed creature and item names filled in."""
    summary = quest_target_summary(
        dict(observed),
        _creature_names(snapshot),
        _item_names(snapshot),
        _gameobject_names(snapshot),
    )
    objective_text = str(summary.get("objective_text") or "")
    kill_targets = summary.get("kill_targets") or []
    known: dict[str, str] = {}
    for unit in snapshot.get("nearby", ()):
        if isinstance(unit, Mapping) and isinstance(unit.get("name"), str):
            known.setdefault(unit["name"].casefold(), unit["name"])
    raw = snapshot.get("creature_names")
    if isinstance(raw, Mapping):
        for name in raw.values():
            if isinstance(name, str) and name.strip():
                known.setdefault(name.casefold(), name)
    if isinstance(known_names, Mapping):
        for name in known_names:
            if isinstance(name, str) and name.strip():
                display = name if any(character.isupper() for character in name) else name.title()
                known.setdefault(name.casefold(), display)
    if kill_targets:
        phrases = _kill_target_phrases(objective_text)
        for index, target in enumerate(kill_targets):
            if not isinstance(target, dict) or target.get("name") or index >= len(phrases):
                continue
            count, phrase = phrases[index]
            if target.get("count") and count and count != target["count"]:
                continue
            match = next(
                (
                    known[candidate]
                    for candidate in _singular_candidates(phrase)
                    if candidate in known
                ),
                None,
            )
            if match:
                target["name"] = match
            else:
                target["text_name"] = _singular_phrase(phrase)
    item_targets = summary.get("item_targets") or []
    if item_targets:
        known_items = {
            name.casefold(): name for name in _item_names(snapshot).values() if name.strip()
        }
        item_phrases = _item_target_phrases(objective_text)
        for index, target in enumerate(item_targets):
            if not isinstance(target, dict) or target.get("name") or index >= len(item_phrases):
                continue
            count, phrase = item_phrases[index]
            if target.get("count") and count != target["count"]:
                continue
            match = next(
                (
                    known_items[candidate]
                    for candidate in _singular_candidates(phrase)
                    if candidate in known_items
                ),
                None,
            )
            if match:
                target["name"] = match
            else:
                target["text_name"] = phrase
    return summary


def likely_source_creatures(
    snapshot: dict,
    item_name: str,
    *,
    observed: Mapping | None = None,
    known_names: Mapping | None = None,
) -> list[str]:
    """Rank observed creature names that share a meaningful token with an item name."""
    item_tokens = _phrase_tokens(item_name)
    item_tokens = {token for token in item_tokens if token not in _ITEM_NOUNS} or item_tokens
    if not item_tokens:
        return []
    gameobject_names = {
        str(unit.get("name", "")).strip().casefold()
        for unit in snapshot.get("nearby", ())
        if isinstance(unit, Mapping)
        and unit.get("type") == "gameobject"
        and str(unit.get("name", "")).strip()
    }
    gameobject_names.update(
        str(name).strip().casefold()
        for name in _gameobject_names(snapshot).values()
        if isinstance(name, str) and name.strip()
    )
    if isinstance(known_names, Mapping):
        gameobject_names.update(
            key.strip().casefold()
            for key, entry in known_names.items()
            if isinstance(key, str)
            and key.strip()
            and isinstance(entry, Mapping)
            and entry.get("type") == "gameobject"
        )
    candidates: dict[str, str] = {}
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("type") != "creature":
            continue
        name = unit.get("name")
        if isinstance(name, str) and name.strip():
            candidates.setdefault(name.casefold(), name.strip()[:48])
    raw = snapshot.get("creature_names")
    if isinstance(raw, Mapping):
        for name in raw.values():
            if (
                isinstance(name, str)
                and name.strip()
                and name.strip().casefold() not in gameobject_names
            ):
                candidates.setdefault(name.casefold(), name.strip()[:48])
    if isinstance(known_names, Mapping):
        for name in known_names:
            if (
                isinstance(name, str)
                and name.strip()
                and name.strip().casefold() not in gameobject_names
            ):
                display = name if any(character.isupper() for character in name) else name.title()
                candidates.setdefault(name.casefold(), display)

    own_position = (snapshot.get("character") or {}).get("position")

    def observed_distance(name_key: str, display: str) -> float:
        unit = visible(snapshot, display, alive=None)
        if unit is not None:
            return float(unit.get("distance", float("inf")))
        if isinstance(known_names, Mapping) and isinstance(own_position, Mapping):
            sighting = known_names.get(name_key)
            position = sighting.get("position") if isinstance(sighting, Mapping) else None
            if isinstance(position, Mapping):
                try:
                    return math.dist(
                        (own_position["x"], own_position["y"], own_position["z"]),
                        (position["x"], position["y"], position["z"]),
                    )
                except (KeyError, TypeError, ValueError):
                    pass
        return float("inf")

    observed_text = quest_text(observed).casefold() if isinstance(observed, Mapping) else ""

    def mentioned_in_text(name_key: str) -> bool:
        if not observed_text:
            return False
        variants = {name_key, f"{name_key}s"}
        words = name_key.split()
        if words and words[-1].endswith("y"):
            variants.add(" ".join([*words[:-1], words[-1][:-1] + "ies"]))
        pattern = "|".join(sorted((re.escape(item) for item in variants), key=len, reverse=True))
        return bool(re.search(rf"(?<![a-z])(?:{pattern})(?![a-z])", observed_text))

    ranked = []
    for key, display in candidates.items():
        tokens = _phrase_tokens(display)
        overlap = item_tokens & tokens
        mentioned = mentioned_in_text(key)
        if not overlap and not mentioned:
            continue
        ranked.append(
            (
                (
                    -len(overlap),
                    0 if mentioned else 1,
                    len(tokens - item_tokens),
                    observed_distance(key, display),
                    len(tokens),
                    key,
                ),
                display,
            )
        )
    ranked.sort(key=lambda entry: entry[0])
    overlapping = [entry for entry in ranked if entry[0][0] < 0]
    if overlapping:
        return [display for _rank, display in overlapping]
    return [display for _rank, display in ranked]


def likely_source_gameobjects(
    snapshot: dict,
    item_name: str,
    observed: Mapping,
    *,
    known_names: Mapping | None = None,
) -> list[str]:
    """Rank containers whose names match an item objective's quest text."""
    item_tokens = _phrase_tokens(item_name)
    text_tokens = _phrase_tokens(quest_text(observed)) | item_tokens
    if not text_tokens:
        return []
    container_hint = bool(text_tokens & _CONTAINER_NOUNS)
    creature_names = {
        str(unit.get("name", "")).strip().casefold()
        for unit in snapshot.get("nearby", ())
        if isinstance(unit, Mapping)
        and unit.get("type") == "creature"
        and str(unit.get("name", "")).strip()
    }
    raw_creatures = snapshot.get("creature_names")
    if isinstance(raw_creatures, Mapping):
        creature_names.update(
            str(name).strip().casefold()
            for name in raw_creatures.values()
            if isinstance(name, str) and name.strip()
        )
    if isinstance(known_names, Mapping):
        creature_names.update(
            key.strip().casefold()
            for key, entry in known_names.items()
            if isinstance(key, str)
            and key.strip()
            and isinstance(entry, Mapping)
            and entry.get("type") == "creature"
        )

    def eligible(display: str, *, is_chest: bool) -> bool:
        tokens = _phrase_tokens(display)
        return bool(
            tokens & item_tokens
            or (tokens & text_tokens and tokens & _CONTAINER_NOUNS)
            or (is_chest and container_hint)
        )

    candidates: dict[str, tuple[str, bool]] = {}
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("type") != "gameobject":
            continue
        if unit.get("gameobject_type") == 5:
            continue
        name = unit.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        is_chest = unit.get("gameobject_type") == 3
        if eligible(name, is_chest=is_chest):
            candidates.setdefault(name.casefold(), (name.strip()[:48], is_chest))
    for name in _gameobject_names(snapshot).values():
        if not isinstance(name, str) or not name.strip():
            continue
        if eligible(name, is_chest=False):
            candidates.setdefault(name.casefold(), (name.strip()[:48], False))
    if isinstance(known_names, Mapping):
        for raw in known_names:
            if (
                not isinstance(raw, str)
                or not raw.strip()
                or raw.strip().casefold() in creature_names
            ):
                continue
            display = raw if any(character.isupper() for character in raw) else raw.title()
            if eligible(display, is_chest=False):
                candidates.setdefault(display.casefold(), (display[:48], False))

    own_position = (snapshot.get("character") or {}).get("position")

    def observed_distance(name_key: str, display: str) -> float:
        for unit in visible_gameobjects(snapshot, display):
            return float(unit.get("distance", float("inf")))
        if isinstance(known_names, Mapping) and isinstance(own_position, Mapping):
            sighting = known_names.get(name_key)
            position = sighting.get("position") if isinstance(sighting, Mapping) else None
            if isinstance(position, Mapping):
                try:
                    return math.dist(
                        (own_position["x"], own_position["y"], own_position["z"]),
                        (position["x"], position["y"], position["z"]),
                    )
                except (KeyError, TypeError, ValueError):
                    pass
        return float("inf")

    ranked = []
    for key, (display, is_chest) in candidates.items():
        tokens = _phrase_tokens(display)
        overlap = tokens & text_tokens
        if not overlap and not is_chest:
            continue
        ranked.append(
            (
                (
                    -len(overlap),
                    0 if is_chest else 1,
                    -len(tokens & _CONTAINER_NOUNS),
                    observed_distance(key, display),
                    len(tokens),
                    key,
                ),
                display,
            )
        )
    ranked.sort(key=lambda entry: entry[0])
    return [display for _rank, display in ranked]


def lootable_visible(
    snapshot: dict,
    name: str,
    *,
    ignored: set[tuple[str, int]] | None = None,
    item_id: int | None = None,
) -> dict | None:
    candidates = set(_singular_candidates(name))
    matches = [
        unit
        for unit in snapshot.get("nearby", ())
        if isinstance(unit, Mapping)
        and unit.get("alive", True) is False
        and unit.get("lootable")
        and str(unit.get("name", "")).casefold() in candidates
        and not (
            ignored
            and (
                (str(unit.get("guid", "")), 0) in ignored
                or (item_id is not None and (str(unit.get("guid", "")), item_id) in ignored)
            )
        )
    ]
    if not matches:
        return None
    return min(matches, key=lambda unit: unit.get("distance", float("inf")))


def remaining_item_objectives(
    snapshot: dict, state: Mapping, observed: Mapping, *, known_names: Mapping | None = None
) -> list[dict]:
    summary = quest_summary(snapshot, observed, known_names=known_names)
    counts = observed_quest_counts(dict(state), dict(observed), snapshot.get("inventory") or [])
    remaining = []
    for position, target in enumerate(summary.get("item_targets") or []):
        if not isinstance(target, Mapping):
            continue
        index = target.get("index", position)
        if not isinstance(index, int):
            index = position
        required = int(target.get("count") or 0)
        have = int(counts[index]) if 0 <= index < len(counts) else 0
        if required <= have:
            continue
        item_id = int(target.get("item_id") or 0)
        name = target.get("name") or target.get("text_name") or f"item {item_id}"
        remaining.append(
            {
                "item_id": item_id,
                "name": name,
                "count": required,
                "have": have,
                "remaining": required - have,
                "index": index,
            }
        )
    return remaining


def quest_text(observed: Mapping) -> str:
    parts = [
        observed.get("objective_text"),
        observed.get("details"),
        observed.get("text"),
    ]
    objective_texts = observed.get("objective_texts")
    if isinstance(objective_texts, (list, tuple)):
        parts.extend(objective_texts)
    return " ".join(str(part).strip() for part in parts if isinstance(part, str) and part.strip())


def named_quest_creature(
    snapshot: dict,
    observed: Mapping,
    *,
    known_names: Mapping | None = None,
    exclude: set[str] | None = None,
) -> tuple[str, dict | None] | None:
    """Find a creature named in quest details, preferring a visible living one."""
    details = str(observed.get("details") or "").casefold()
    if not details.strip():
        details = quest_text(observed).casefold()
    excluded = {name.casefold() for name in exclude or () if name}
    own_guid = str((snapshot.get("character") or {}).get("guid") or "").casefold()
    visible_matches = []
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("type") != "creature":
            continue
        if unit.get("alive", True) is False or any(unit.get(flag) for flag in _SERVICE_FLAGS):
            continue
        name = str(unit.get("name") or "").strip()
        key = name.casefold()
        if not name or key in excluded or key not in details:
            continue
        target = unit.get("target")
        contested = bool(
            own_guid and unit.get("in_combat") and target and str(target).casefold() != own_guid
        )
        visible_matches.append(
            (contested, float(unit.get("distance", float("inf"))), key, name, unit)
        )
    if visible_matches:
        visible_matches.sort(key=lambda row: row[:3])
        _, _, _, name, unit = visible_matches[0]
        return name, unit
    if isinstance(known_names, Mapping):
        remembered = []
        for raw_name in known_names:
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            display = (
                raw_name if any(character.isupper() for character in raw_name) else raw_name.title()
            )
            key = display.casefold()
            if key in excluded or key not in details:
                continue
            remembered.append((-len(display.split()), key, display))
        if remembered:
            remembered.sort()
            return remembered[0][2], None
    return None


def named_lootable_corpse(
    snapshot: dict,
    observed: Mapping,
    *,
    ignored: set[tuple[str, int]] | None = None,
) -> dict | None:
    text_key = quest_text(observed).casefold()
    matches = []
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("alive", True) is not False:
            continue
        if unit.get("type") not in {"creature", "corpse"} or not unit.get("lootable"):
            continue
        name = str(unit.get("name") or "").strip()
        if not name or name.casefold() not in text_key:
            continue
        guid = str(unit.get("guid", ""))
        if ignored and ((guid, 0) in ignored or (guid, None) in ignored):
            continue
        matches.append(unit)
    if not matches:
        return None
    return min(matches, key=lambda unit: unit.get("distance", float("inf")))


def quest_inventory_item(snapshot: dict, observed: Mapping) -> dict | None:
    text = quest_text(observed)
    text_key = text.casefold()
    text_tokens = _phrase_tokens(text)
    best = None
    for item in snapshot.get("inventory", ()):
        if not isinstance(item, Mapping):
            continue
        entry = item.get("entry")
        name = str(item.get("name") or "").strip()
        if not isinstance(entry, int) or entry <= 0 or not name:
            continue
        category = str(item.get("category") or "").strip().casefold()
        if category and category != "quest item":
            continue
        tokens = _phrase_tokens(name)
        overlap = {token for token in tokens & text_tokens if len(token) >= 3}
        if not overlap:
            continue
        if not category and name.casefold() not in text_key and len(overlap) < 2:
            continue
        score = (-len(overlap), -len(tokens), name.casefold())
        if best is None or score < best[0]:
            best = (score, dict(item))
    return best[1] if best else None


def visible_gameobjects(
    snapshot: dict, name: str = "", *, gameobject_id: int | None = None
) -> list[dict]:
    key = name.casefold()
    matches = []
    for unit in snapshot.get("nearby", ()):
        if not isinstance(unit, Mapping) or unit.get("type") != "gameobject":
            continue
        if (
            gameobject_id is not None
            and unit.get("entry") == gameobject_id
            or key
            and str(unit.get("name", "")).casefold() == key
        ):
            matches.append(unit)
    return sorted(matches, key=lambda unit: unit.get("distance", float("inf")))


def visible_gameobject(
    snapshot: dict, name: str = "", *, gameobject_id: int | None = None
) -> dict | None:
    matches = visible_gameobjects(snapshot, name, gameobject_id=gameobject_id)
    return matches[0] if matches else None


def format_objective_targets(summary: Mapping) -> str:
    parts = []
    for target in summary.get("kill_targets") or []:
        if not isinstance(target, Mapping):
            continue
        name = (
            target.get("name") or target.get("text_name") or f"creature {target.get('creature_id')}"
        )
        parts.append(f"{name} x{target.get('count', 0)}")
    for target in summary.get("item_targets") or []:
        if not isinstance(target, Mapping):
            continue
        name = target.get("name") or target.get("text_name") or f"item {target.get('item_id')}"
        parts.append(f"{name} x{target.get('count', 0)}")
    for target in summary.get("gameobject_targets") or []:
        if not isinstance(target, Mapping):
            continue
        name = (
            target.get("name")
            or target.get("text_name")
            or f"gameobject {target.get('gameobject_id')}"
        )
        parts.append(f"{name} x{target.get('count', 0)}")
    return ", ".join(parts)


def objective_requirements_satisfied(snapshot: dict, state: Mapping, observed: Mapping) -> bool:
    summary = quest_summary(snapshot, observed)
    if not (
        summary.get("kill_targets")
        or summary.get("item_targets")
        or summary.get("gameobject_targets")
    ):
        return True
    if state.get("complete"):
        return True
    return quest_objectives_satisfied(dict(state), dict(observed), snapshot.get("inventory") or [])


def incomplete_objective_reason(
    snapshot: dict,
    *,
    quest: int | None = None,
    target: str | None = None,
    known_names: Mapping | None = None,
) -> str | None:
    """Explain why an incomplete kill/item quest cannot be advanced at an NPC."""
    log = snapshot.get("quest_log") or {}
    quests = snapshot.get("quests") or {}
    target_key = target.casefold() if isinstance(target, str) else None
    reasons = []
    for quest_id, raw_state in log.items():
        if quest is not None and quest_id != quest:
            continue
        state = raw_state if isinstance(raw_state, Mapping) else {}
        observed = quests.get(quest_id)
        if not isinstance(observed, Mapping):
            continue
        summary = quest_summary(snapshot, observed, known_names=known_names)
        kill_targets = summary.get("kill_targets") or []
        item_targets = summary.get("item_targets") or []
        gameobject_targets = summary.get("gameobject_targets") or []
        if not kill_targets and not item_targets and not gameobject_targets:
            continue
        if objective_requirements_satisfied(snapshot, state, observed):
            continue
        speak_with = [
            str(name).strip() for name in summary.get("speak_with") or [] if str(name).strip()
        ]
        if target_key is not None:
            if summary.get("speak_with_role") != "turn_in":
                continue
            if target_key not in {name.casefold() for name in speak_with}:
                continue
        counts = state.get("counts") or [0, 0, 0, 0]
        targets = format_objective_targets(summary) or "the quest objectives"
        if target_key is not None:
            reasons.append(
                f"{target} is the return NPC for incomplete quest {quest_id} "
                f"(counts={counts}); {target} cannot advance it yet. "
                f"Objective targets: {targets}. Use goto/search for those targets first."
            )
        else:
            tail = ""
            if speak_with and summary.get("speak_with_role") == "turn_in":
                tail = f"; return to {', '.join(speak_with)} only after objectives complete"
            reasons.append(
                f"quest {quest_id} is INCOMPLETE (counts={counts}); do not turn in yet; "
                f"objective targets: {targets}{tail}"
            )
    return "; ".join(reasons) if reasons else None


def return_npc_guard(
    snapshot: dict,
    target: str,
    *,
    known_names: Mapping | None = None,
    allow_waypoint: bool = False,
    explicit_waypoint: bool = False,
) -> str | None:
    """Block travel to a return-only NPC while its quest still needs objectives."""
    if not isinstance(target, str) or not target.strip():
        return None
    visible_npc = visible(snapshot, target, alive=True)
    if visible_npc and visible_npc.get("quest_status") in {
        "available",
        "chat",
        "complete",
        "reward",
        "reward2",
        "reward_old",
    }:
        return None
    key = target.casefold()
    log = snapshot.get("quest_log") or {}
    quests = snapshot.get("quests") or {}
    blocked = False
    for quest_id, raw_state in log.items():
        observed = quests.get(quest_id)
        if not isinstance(observed, Mapping):
            continue
        summary = quest_summary(snapshot, observed, known_names=known_names)
        speaks = {str(name).casefold() for name in summary.get("speak_with") or []}
        if key not in speaks:
            continue
        kill_targets = summary.get("kill_targets") or []
        item_targets = summary.get("item_targets") or []
        gameobject_targets = summary.get("gameobject_targets") or []
        if not kill_targets and not item_targets and not gameobject_targets:
            return None
        state = raw_state if isinstance(raw_state, Mapping) else {}
        if objective_requirements_satisfied(snapshot, state, observed):
            return None
        if explicit_waypoint and (gameobject_targets or item_targets):
            return None
        if (
            allow_waypoint
            and gameobject_targets
            and quest_inventory_item(snapshot, observed) is not None
        ):
            return None
        blocked = True
    return (
        incomplete_objective_reason(snapshot, target=target, known_names=known_names)
        if blocked
        else None
    )


def _is_item_target_name(snapshot: Mapping, target: object) -> bool:
    if not isinstance(target, str) or not target.strip():
        return False
    key = " ".join(target.split()).casefold()
    if re.fullmatch(r"item \d+", key):
        return True
    for name in (snapshot.get("item_names") or {}).values():
        if isinstance(name, str) and " ".join(name.split()).casefold() == key:
            return True
    quest_log = snapshot.get("quest_log") or {}
    quests = snapshot.get("quests") or {}
    for quest_id in quest_log:
        observed = quests.get(quest_id)
        if not isinstance(observed, Mapping):
            continue
        for row in quest_summary(snapshot, observed).get("item_targets") or ():
            if not isinstance(row, Mapping):
                continue
            for field_name in ("name", "text_name"):
                name = row.get(field_name)
                if isinstance(name, str) and " ".join(name.split()).casefold() == key:
                    return True
    return False


class QuestSkills:
    def __init__(self, sightings: dict) -> None:
        self.sightings = sightings
        self._searches: dict[str, dict] = {}
        self.ignored_corpses: dict[tuple[str, int], float] = {}

    @staticmethod
    def _is_quest_target(snapshot: dict, target: str) -> bool:
        key = target.strip().casefold()
        if not key:
            return False
        quests = snapshot.get("quests") or {}
        for quest_id in snapshot.get("quest_log") or {}:
            observed = quests.get(quest_id)
            if isinstance(observed, Mapping) and key in quest_text(observed).casefold():
                return True
        return False

    def _nearest_safe_position(self, snapshot: dict) -> Mapping | None:
        character = snapshot.get("character") or {}
        position = character.get("position")
        map_id = character.get("map_id")
        if not isinstance(position, Mapping):
            return None
        try:
            origin = (float(position["x"]), float(position["y"]))
        except (KeyError, TypeError, ValueError):
            return None
        best = None
        for raw_name, sighting in (getattr(self, "sightings", {}) or {}).items():
            if not isinstance(sighting, Mapping) or sighting.get("map_id") != map_id:
                continue
            name = str(raw_name or "").strip().casefold()
            if not (
                sighting.get("can_repair")
                or sighting.get("is_questgiver")
                or name == "spirit healer"
            ):
                continue
            target = sighting.get("position")
            if not isinstance(target, Mapping):
                continue
            try:
                target_xy = (float(target["x"]), float(target["y"]))
            except (KeyError, TypeError, ValueError):
                continue
            distance = math.dist(origin, target_xy)
            if distance <= 1.0:
                continue
            if best is None or distance < best[0]:
                best = (distance, target)
        return best[1] if best is not None else None

    async def _move_checked(
        self,
        ctx,
        destination: tuple[float, float, float],
        *,
        max_yards: float | None = None,
        target_name: str = "target",
        road: bool = False,
    ) -> tuple[dict, SkillResult | None]:
        budget = float(max_yards) if max_yards is not None else float(RADIUS)
        action_name = "travel_road_to" if road else "move_to"
        segment_yards = ROAD_MOVE_SEGMENT_YARDS if road else MOVEMENT_CHECK_YARDS
        moved = 0.0
        last = {"result": "arrived"}
        while moved < budget:
            snapshot = ctx.snapshot(radius=RADIUS)
            if movement_danger(snapshot):
                return last, await self._disengage(ctx, snapshot, target_name)
            step = min(segment_yards, max(1.0, budget - moved))
            try:
                result = await ctx.action(action_name, *destination, max_yards=step)
            except TypeError:
                if road:
                    return {"result": "no_road", "reason": "road_action_unavailable"}, None
                result = await ctx.action("move_to", *destination)
                return result, None
            if not isinstance(result, Mapping):
                return {"result": "failed", "reason": "invalid_move_result"}, None
            last = dict(result)
            if road and result.get("result") in {"no_road", "no_path", "failed"}:
                return last, None
            if result.get("result") not in {"arrived", "partial"}:
                return last, None
            if result.get("result") == "arrived":
                return last, None
            moved += step
            snapshot = ctx.snapshot(radius=RADIUS)
            if movement_danger(snapshot):
                return last, await self._disengage(ctx, snapshot, target_name)
        return last, None

    async def _approach_ranged(self, ctx, unit: dict, distance: float) -> SkillResult:
        target_guid = unit.get("guid")
        target_name = unit.get("name")
        label = target_name or target_guid or "target"
        for _ in range(3):
            target_distance = float(unit.get("distance", float("inf")))
            if target_distance <= distance + 0.5:
                return SkillResult(
                    "done",
                    f"within {distance:g} yards of {label}; "
                    f"choose an interaction or objective skill",
                )
            snapshot = ctx.snapshot(radius=RADIUS)
            character_position = (snapshot.get("character") or {}).get("position")
            target_position = unit.get("position")
            if not isinstance(character_position, Mapping) or not isinstance(
                target_position, Mapping
            ):
                return SkillResult("needs_replan", "target has no observed position")
            cx, cy, cz = coordinates(character_position)
            tx, ty, _tz = coordinates(target_position)
            dx, dy = cx - tx, cy - ty
            length = math.hypot(dx, dy)
            if length <= distance + 0.5:
                return SkillResult(
                    "done",
                    f"within {distance:g} yards of {label}; "
                    f"choose an interaction or objective skill",
                )
            ratio = distance / length
            destination = (tx + dx * ratio, ty + dy * ratio, cz)
            result, retreat = await self._move_checked(ctx, destination, target_name=str(label))
            if retreat is not None:
                return retreat
            if result["result"] not in {"arrived", "partial"}:
                return action_result(result, "arrived")
            snapshot = ctx.snapshot(radius=RADIUS)
            updated = visible(
                snapshot,
                target_guid if isinstance(target_guid, str) and target_guid else str(label),
                alive=True,
            )
            if updated is None:
                return SkillResult("needs_replan", "target left observation range")
            if updated.get("alive") is False:
                return SkillResult("needs_replan", f"{updated.get('name', label)} is dead")
            unit = updated
        if float(unit.get("distance", float("inf"))) <= distance + 0.5:
            return SkillResult(
                "done",
                f"within {distance:g} yards of {label}; choose an interaction or objective skill",
            )
        return SkillResult(
            "needs_replan",
            f"target is still {float(unit.get('distance', 0.0)):.1f} yards away; "
            f"use goto/search again",
        )

    async def _approach(self, ctx, unit: dict, distance: float = 4) -> SkillResult:
        target_guid = unit.get("guid")
        target_name = unit.get("name")
        allow_dead = unit.get("alive") is False
        for _ in range(3):
            if unit.get("distance", float("inf")) <= distance:
                label = unit.get("name") or target_name or target_guid or "target"
                return SkillResult(
                    "done",
                    f"within {distance:g} yards of {label}; "
                    f"choose an interaction or objective skill",
                )
            position = unit.get("position")
            if not isinstance(position, Mapping):
                return SkillResult("needs_replan", "target has no observed position")
            result, retreat = await self._move_checked(
                ctx,
                coordinates(position),
                target_name=str(target_name or target_guid or "target"),
            )
            if retreat is not None:
                return retreat
            if result["result"] not in {"arrived", "partial"}:
                return action_result(result, "arrived")
            snapshot = ctx.snapshot(radius=RADIUS)
            updated = visible(
                snapshot,
                target_guid if isinstance(target_guid, str) and target_guid else str(target_name),
                alive=None if allow_dead else True,
            )
            if updated is None:
                return SkillResult("needs_replan", "target left observation range")
            if not allow_dead and updated.get("alive") is False:
                return SkillResult(
                    "needs_replan", f"{updated.get('name', target_name or 'target')} is dead"
                )
            unit = updated
        if unit.get("distance", float("inf")) <= distance:
            label = unit.get("name") or target_name or target_guid or "target"
            return SkillResult(
                "done",
                f"within {distance:g} yards of {label}; choose an interaction or objective skill",
            )
        return SkillResult(
            "needs_replan",
            f"target is still {float(unit.get('distance', 0.0)):.1f} yards away; "
            f"use goto/search again",
        )

    async def scout(self, ctx) -> SkillResult:
        current = ctx.snapshot(radius=RADIUS)["character"]
        x, y, z = coordinates(current["position"])
        angle = math.radians(HEADINGS[ctx.inputs["heading"]])
        distance = ctx.inputs["yards"]
        result, retreat = await self._move_checked(
            ctx,
            (
                x + distance * math.cos(angle),
                y + distance * math.sin(angle),
                z,
            ),
            max_yards=float(distance),
            target_name="scouting route",
        )
        if retreat is not None:
            return retreat
        return SkillResult(
            "done" if result["result"] in {"arrived", "partial"} else "needs_replan",
            result.get("reason") or result["result"],
        )

    async def travel(self, ctx) -> SkillResult:
        destination = str(ctx.inputs["destination"]).strip()
        result = await ctx.action("travel_to", destination)
        if result.get("result") == "arrived":
            mode = result.get("mode")
            suffix = f" via {mode}" if mode else ""
            return SkillResult("done", f"arrived at {destination}{suffix}")
        reason = result.get("reason") or result.get("result") or "travel_failed"
        return SkillResult("needs_replan", f"could not travel to {destination}: {reason}")

    async def goto(self, ctx) -> SkillResult:
        target = ctx.inputs["target"]
        snapshot = ctx.snapshot(radius=RADIUS)
        if blocked := return_npc_guard(
            snapshot,
            target,
            known_names=self.sightings,
            allow_waypoint=True,
            explicit_waypoint=bool(ctx.inputs.get("waypoint")),
        ):
            return SkillResult("needs_replan", blocked)
        if unit := matching_visible(snapshot, target, alive=True, allow_contested=False):
            if unit["distance"] <= 4:
                return SkillResult(
                    "needs_replan",
                    f"already within 4 yards of {target}; choose an interaction or objective skill",
                )
            return await self._approach(ctx, unit)
        if matching_visible(snapshot, target, alive=True):
            return await self.search(ctx)
        if visible(snapshot, target, alive=False):
            return await self.search(ctx)
        known = self.sightings.get(target.casefold())
        valid_known = bool(known and known.get("map_id") == snapshot["character"]["map_id"])
        if not valid_known and _is_item_target_name(snapshot, target):
            return SkillResult(
                "needs_replan",
                f"{target} is an item, not a creature or location; "
                "target a source creature or container instead",
            )
        if not valid_known:
            return await self.search(ctx)
        destination = coordinates(known["position"])
        character_position = (snapshot.get("character") or {}).get("position")
        distance = None
        if isinstance(character_position, Mapping):
            with contextlib.suppress(KeyError, TypeError, ValueError):
                distance = math.dist(
                    (float(character_position["x"]), float(character_position["y"])),
                    (float(destination[0]), float(destination[1])),
                )
        supports_action = getattr(ctx, "supports_action", None)
        can_use_road = bool(
            distance is not None
            and distance > ROAD_GOTO_MIN_YARDS
            and callable(supports_action)
            and supports_action("travel_road_to")
        )
        moved = None
        retreat = None
        if can_use_road:
            moved, retreat = await self._move_checked(
                ctx,
                destination,
                max_yards=80.0,
                target_name=target,
                road=True,
            )
            if retreat is not None:
                return retreat
            if moved.get("result") in {"no_road", "no_path", "failed"}:
                moved = None
        if moved is None:
            moved, retreat = await self._move_checked(
                ctx,
                destination,
                max_yards=150.0,
                target_name=target,
            )
        if retreat is not None:
            return retreat
        if moved["result"] not in {"arrived", "partial"}:
            return SkillResult("needs_replan", moved.get("reason") or moved["result"])
        arrived = ctx.snapshot(radius=RADIUS)
        unit = matching_visible(arrived, target, alive=True, allow_contested=False)
        if (
            unit is None
            and moved["result"] == "partial"
            and moved.get("stopped")
            in {
                "step_limit",
                "max_yards",
            }
        ):
            remaining = moved.get("remaining_yards")
            suffix = f"; {remaining:g} yards remaining" if remaining is not None else ""
            return SkillResult("progress", f"moving toward {target}{suffix}")
        if unit is None:
            if not self._is_quest_target(arrived, target):
                self.sightings.pop(target.casefold(), None)
            return await self.search(ctx)
        return await self._approach(ctx, unit)

    async def search(self, ctx) -> SkillResult:
        target_text = ctx.inputs["target"]
        snapshot = ctx.snapshot(radius=RADIUS)
        if blocked := return_npc_guard(snapshot, target_text, known_names=self.sightings):
            return SkillResult("needs_replan", blocked)
        if unit := matching_visible(snapshot, target_text, alive=True, allow_contested=False):
            return await self._approach(ctx, unit)
        key = target_text.casefold()
        if _is_item_target_name(snapshot, target_text) and key not in self.sightings:
            return SkillResult(
                "needs_replan",
                f"{target_text} is an item, not a creature or location; "
                "target a source creature or container instead",
            )
        search = self._searches.get(key)
        if search is None:
            character = snapshot["character"]
            search = {
                "center": coordinates(character["position"]),
                "index": 0,
            }
            self._searches[key] = search
        center = search["center"]
        waypoints = ((40, 0), (40, -90), (40, 180), (40, 90)) + tuple(
            (90, angle) for angle in (0, -45, -90, -135, 180, 135, 90, 45)
        )
        end = min(search["index"] + 3, len(waypoints))
        for radius, angle in waypoints[search["index"] : end]:
            radians = math.radians(angle)
            result, retreat = await self._move_checked(
                ctx,
                (
                    center[0] + radius * math.cos(radians),
                    center[1] + radius * math.sin(radians),
                    center[2],
                ),
                max_yards=float(radius),
                target_name=target_text,
            )
            if retreat is not None:
                return retreat
            snapshot = ctx.snapshot(radius=RADIUS)
            if unit := matching_visible(snapshot, target_text, alive=True, allow_contested=False):
                self._searches.pop(key, None)
                moved = await self._approach(ctx, unit)
                return (
                    moved
                    if moved.status != "done"
                    else SkillResult(
                        "done",
                        f"found {target_text}; within 4 yards; "
                        f"choose an interaction or objective skill",
                    )
                )
            if result.get("result") not in {"arrived", "partial"}:
                continue
        search["index"] = end
        if end >= len(waypoints):
            self._searches.pop(key, None)
            return SkillResult(
                "needs_replan",
                f"{target_text} was not seen alive after searching around the area",
            )
        return SkillResult(
            "progress",
            f"searched {end}/{len(waypoints)} waypoints for {target_text}",
        )

    async def talk(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        if blocked := return_npc_guard(snapshot, ctx.inputs["target"], known_names=self.sightings):
            return SkillResult("needs_replan", blocked)
        unit = visible(snapshot, ctx.inputs["target"], alive=True)
        if unit is None:
            return SkillResult("needs_replan", "talk target is not visible; travel there first")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        return action_result(await ctx.action("talk_to", int(unit["guid"], 16)), "opened")

    async def accept(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot()
        dialog = snapshot["dialog"]
        if not dialog:
            return SkillResult("needs_replan", "open the giver's quest dialog before accepting")
        return action_result(
            await ctx.action("accept_quest", dialog["guid"], ctx.inputs["quest"]), "accepted"
        )

    async def read(self, ctx) -> SkillResult:
        return action_result(await ctx.action("quest_info", ctx.inputs["quest"]), "read")

    async def _disengage(self, ctx, snapshot: dict, target_name: str) -> SkillResult:
        for _ in range(6):
            character = snapshot.get("character") or {}
            if not character.get("alive"):
                break
            threats = active_attackers(snapshot)
            if not character.get("in_combat") and not threats:
                break
            target = next(
                (
                    unit
                    for unit in snapshot.get("nearby", ())
                    if isinstance(unit, Mapping)
                    and str(unit.get("name") or "").casefold() == target_name.casefold()
                ),
                None,
            )
            destinations = retreat_destinations(
                snapshot,
                threats,
                target,
                safe_position=self._nearest_safe_position(snapshot),
            )
            if not destinations:
                break
            moved_ok = False
            for destination in destinations[:8]:
                before = (snapshot.get("character") or {}).get("position")
                moved = await ctx.action("move_to", *destination, max_yards=COMBAT_ESCAPE_YARDS)
                snapshot = ctx.snapshot(radius=RADIUS)
                character = snapshot.get("character") or {}
                if not character.get("alive"):
                    break
                if moved.get("result") in {"arrived", "partial"}:
                    moved_ok = True
                    break
                after = character.get("position")
                if isinstance(before, Mapping) and isinstance(after, Mapping):
                    try:
                        if (
                            math.dist(
                                (float(before["x"]), float(before["y"])),
                                (float(after["x"]), float(after["y"])),
                            )
                            > 1.0
                        ):
                            moved_ok = True
                            break
                    except (KeyError, TypeError, ValueError):
                        pass
            if not moved_ok or not (snapshot.get("character") or {}).get("alive"):
                break
        if (snapshot.get("character") or {}).get("alive"):
            await ctx.action("stop_attack")
        character = snapshot.get("character") or {}
        return SkillResult(
            "needs_replan",
            f"retreated from {target_name} at "
            f"{int(character.get('health') or 0)}/{int(character.get('max_health') or 0)} health",
        )

    async def fight(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        target = matching_visible(snapshot, ctx.inputs["target"], alive=True, allow_contested=False)
        if target is not None and target.get("type") not in {"creature", "player"}:
            return SkillResult("needs_replan", f"{ctx.inputs['target']} is not a creature")
        if target is None:
            if matching_visible(snapshot, ctx.inputs["target"], alive=True) is not None:
                return SkillResult(
                    "needs_replan",
                    f"{ctx.inputs['target']} is already claimed by another player; "
                    f"use search to find another",
                )
            if visible(snapshot, ctx.inputs["target"], alive=False):
                return SkillResult(
                    "needs_replan",
                    f"the {ctx.inputs['target']} in view is dead; "
                    f"use goto or search to find a living one",
                )
            return SkillResult("needs_replan", "living fight target is not visible")
        guid = int(target["guid"], 16)
        requested_spell = ctx.inputs.get("spell")
        if requested_spell is not None and not any(
            entry.get("id") == requested_spell for entry in ctx.snapshot()["spellbook"]
        ):
            return SkillResult("needs_replan", "requested spell is not in the spellbook")
        character = snapshot.get("character") or {}
        health = int(character.get("health") or 0)
        max_health = int(character.get("max_health") or 0)
        if max_health > 0 and health < max_health * 0.35:
            if character.get("in_combat"):
                return await self._disengage(ctx, snapshot, ctx.inputs["target"])
            return SkillResult(
                "needs_replan",
                f"health is {health}/{max_health}; rest before starting another fight",
            )
        ranged_range = _ranged_cast_range(snapshot, preferred_spell=requested_spell)
        if ranged_range is not None:
            moved = await self._approach_ranged(ctx, target, max(10.0, ranged_range - 4.0))
        else:
            moved = await self._approach(ctx, target, distance=3)
        if moved.status != "done":
            return moved
        snapshot = ctx.snapshot(radius=RADIUS)
        refreshed = visible(snapshot, target["guid"])
        if refreshed is not None:
            target = refreshed
        await ctx.action("face", guid)
        auto_attacking = False
        if float(target.get("distance", float("inf"))) <= 4.0:
            attack = await ctx.action("attack", guid)
            if attack["result"] != "started":
                return action_result(attack, "started")
            auto_attacking = True
        disabled_spells: set[int] = set()
        async with asyncio.timeout(90):
            while True:
                snapshot = ctx.snapshot(radius=RADIUS)
                unit = visible(snapshot, target["guid"])
                character = snapshot.get("character") or {}
                if not character.get("alive"):
                    return SkillResult("needs_replan", "character died in combat")
                if unit is None:
                    return SkillResult("needs_replan", "fight target left observation range")
                if not unit["alive"]:
                    return SkillResult("done", f"defeated {target.get('name', target['guid'])}")
                health = int(character.get("health") or 0)
                max_health = int(character.get("max_health") or 0)
                health_ratio = health / max_health if max_health > 0 else 1.0
                target_health = int(unit.get("health") or 0)
                target_max_health = int(unit.get("max_health") or 0)
                target_ratio = target_health / target_max_health if target_max_health > 0 else 1.0
                attackers = active_attackers(snapshot)
                if (
                    len(attackers) >= 3
                    or (len(attackers) >= 2 and (health_ratio <= 0.75 or target_ratio > 0.25))
                    or (health_ratio <= 0.35 and target_ratio > 0.15)
                ):
                    return await self._disengage(
                        ctx, snapshot, str(target.get("name") or ctx.inputs["target"])
                    )
                ranged_range = _ranged_cast_range(snapshot, preferred_spell=requested_spell)
                if unit["distance"] > 4:
                    if ranged_range is not None:
                        standoff = max(10.0, ranged_range - 4.0)
                        if unit["distance"] > standoff:
                            moved = await self._approach_ranged(ctx, unit, standoff)
                            if moved.status != "done":
                                return moved
                            snapshot = ctx.snapshot(radius=RADIUS)
                            unit = visible(snapshot, target["guid"]) or unit
                            character = snapshot.get("character") or character
                    else:
                        moved = await self._approach(ctx, unit, distance=3)
                        if moved.status != "done":
                            return moved
                        snapshot = ctx.snapshot(radius=RADIUS)
                        unit = visible(snapshot, target["guid"]) or unit
                        character = snapshot.get("character") or character
                await ctx.action("face", guid)
                if unit["distance"] > 4:
                    auto_attacking = False
                elif not auto_attacking:
                    attack = await ctx.action("attack", guid)
                    if attack["result"] != "started":
                        return action_result(attack, "started")
                    auto_attacking = True
                if len(attackers) <= 1 and health_ratio <= 0.60:
                    heal = healing_spell(snapshot)
                    if heal is not None:
                        healed = await ctx.action("cast", heal)
                        if healed.get("result") in {"started", "launched", "sent"}:
                            await asyncio.sleep(0.3)
                            continue
                spell = (
                    requested_spell
                    if requested_spell is not None and requested_spell not in disabled_spells
                    else offensive_spell(snapshot, exclude=disabled_spells)
                )
                if spell is not None and any(
                    entry.get("id") == spell and _spell_affordable(snapshot, entry)
                    for entry in snapshot.get("spellbook", ())
                    if isinstance(entry, Mapping)
                ):
                    cast = await ctx.action("cast", spell, guid)
                    reason = str(cast.get("reason") or cast.get("result") or "").casefold()
                    if "equipped_item_class" in reason:
                        disabled_spells.add(spell)
                        if requested_spell == spell:
                            requested_spell = None
                    elif "range" in reason and ranged_range is not None:
                        moved = await self._approach_ranged(ctx, unit, max(6.0, ranged_range - 8.0))
                        if moved.status != "done":
                            return moved
                await asyncio.sleep(0.3)

    async def loot(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        character = snapshot.get("character") or {}
        if active_attackers(snapshot) or character.get("in_combat"):
            health = int(character.get("health") or 0)
            max_health = int(character.get("max_health") or 0)
            if max_health > 0 and health < max_health * 0.45:
                return await self._disengage(ctx, snapshot, "attacker")
            return SkillResult("needs_replan", "in combat; defeat the attacker before looting")
        target = ctx.inputs["target"]
        item = ctx.inputs.get("item")
        target_key = target.casefold()
        candidates = []
        for unit in snapshot.get("nearby", ()):
            if not isinstance(unit, Mapping):
                continue
            if target_key not in (
                str(unit.get("name", "")).casefold(),
                str(unit.get("guid", "")).casefold(),
            ):
                continue
            if unit.get("type") == "gameobject":
                if unit.get("gameobject_type") not in {None, 3}:
                    continue
            elif unit.get("alive", True) is not False or not unit.get("lootable", True):
                continue
            guid = str(unit.get("guid", ""))
            if (guid, 0) in self.ignored_corpses or (
                isinstance(item, int) and (guid, item) in self.ignored_corpses
            ):
                continue
            candidates.append(unit)
        candidates.sort(
            key=lambda unit: (
                float(unit.get("distance", float("inf"))),
                str(unit.get("guid", "")),
            )
        )
        if candidates:
            nearest = float(candidates[0].get("distance", float("inf")))
            close = [
                unit
                for unit in candidates
                if float(unit.get("distance", float("inf"))) <= nearest + 30.0
            ]
            far = [unit for unit in candidates if unit not in close]
            character_guid = str((snapshot.get("character") or {}).get("guid") or "")
            try:
                offset = int(character_guid, 16) % len(close)
            except ValueError:
                offset = 0
            candidates = close[offset:] + close[:offset] + far
        container_names = {name.casefold() for name in _gameobject_names(snapshot).values() if name}
        target_kind = "container" if target_key in container_names else "corpse"
        if not candidates:
            return SkillResult(
                "needs_replan",
                f"no unchecked {target} {target_kind} is visible; use goto/search for another "
                f"source creature",
            )

        loot_target = None
        result = None
        last_failure = None
        retryable = {
            "bad_targets",
            "chest_in_use",
            "not_visible",
            "out_of_range",
            "target_left_observation",
            "timeout",
        }
        for candidate in candidates[:3]:
            candidate_guid = str(candidate.get("guid", ""))
            moved = await self._approach(
                ctx, candidate, distance=2 if target_kind == "container" else 4
            )
            if moved.status != "done":
                last_failure = moved
                if candidate_guid:
                    self.ignored_corpses[(candidate_guid, 0 if item is None else item)] = (
                        time.monotonic()
                    )
                continue
            opened = await ctx.action("loot", int(candidate["guid"], 16))
            if opened["result"] == "opened":
                loot_target = candidate
                result = opened
                break
            reason = opened.get("reason") or opened.get("kind") or opened["result"]
            if reason not in retryable:
                return action_result(opened, "opened")
            last_failure = opened
            if candidate_guid:
                self.ignored_corpses[(candidate_guid, 0 if item is None else item)] = (
                    time.monotonic()
                )
        if target_kind == "container":
            self.sightings.pop(target_key, None)
        if loot_target is None or result is None:
            if last_failure is not None:
                if isinstance(last_failure, dict):
                    return action_result(last_failure, "opened")
                return last_failure
            return SkillResult(
                "needs_replan",
                f"no unchecked {target} {target_kind} is visible; use goto/search for another "
                f"source creature",
            )
        target_guid_text = str(loot_target.get("guid", ""))
        try:
            if item is None:
                stored = []
                for row in list(result.get("items") or []):
                    outcome = await ctx.action("loot_item", row["slot"])
                    if outcome.get("result") != "stored":
                        break
                    stored.append((int(row["item"]), int(row.get("count") or 1)))
                gold = int(result.get("gold") or 0)
                if gold:
                    await ctx.action("loot_money")
                if target_guid_text:
                    self.ignored_corpses[(target_guid_text, 0)] = time.monotonic()
                if not stored and not gold:
                    return SkillResult("needs_replan", f"{target} {target_kind} was empty")
                for _ in range(10):
                    inventory = ctx.snapshot().get("inventory", ())
                    if not isinstance(inventory, list):
                        break
                    by_entry = {
                        item.get("entry"): item for item in inventory if isinstance(item, Mapping)
                    }
                    if all(by_entry.get(entry, {}).get("name") for entry, _count in stored):
                        break
                    await asyncio.sleep(0.05)
                parts = [f"item {entry} x{count}" for entry, count in stored]
                if gold:
                    parts.append(f"{gold} copper")
                return SkillResult("done", "looted " + ", ".join(parts))
            row = next((row for row in result["items"] if row["item"] == item), None)
            if row is None:
                if target_guid_text:
                    self.ignored_corpses[(target_guid_text, item)] = time.monotonic()
                gold = int(result.get("gold") or 0)
                if gold:
                    await ctx.action("loot_money")
                coin = f"; took {gold} copper" if gold else ""
                return SkillResult("needs_replan", f"item {item} is not in the loot window{coin}")
            stored = await ctx.action("loot_item", row["slot"])
            if stored.get("result") == "stored":
                if target_guid_text:
                    self.ignored_corpses[(target_guid_text, item)] = time.monotonic()
                count = int(row.get("count") or 1)
                gold = int(result.get("gold") or 0)
                if gold:
                    await ctx.action("loot_money")
                coin = f" and {gold} copper" if gold else ""
                return SkillResult("done", f"looted item {item} x{count}{coin}")
            return action_result(stored, "stored")
        finally:
            await ctx.action("release_loot")

    async def equip(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot()
        equipped = {row["guid"] for row in snapshot["equipment"] if row}
        candidates = [
            row
            for row in snapshot["inventory"]
            if row["entry"] == ctx.inputs["item"] and row["guid"] not in equipped
        ]
        if not candidates:
            return SkillResult("needs_replan", "no carried copy of that item is unequipped")
        item = max(
            candidates,
            key=lambda row: (
                int(row.get("item_level", 0)),
                int(row.get("required_level", 0)),
            ),
        )
        return action_result(
            await ctx.action("equip_item", int(item["guid"], 16)),
            "equipped",
        )

    async def repair(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        damaged = [
            item
            for item in snapshot.get("equipment", ())
            if isinstance(item, Mapping)
            and int(item.get("max_durability") or 0) > 0
            and int(item.get("durability") or 0) < int(item.get("max_durability") or 0)
        ]
        if not damaged:
            return SkillResult("done", "equipment durability is already full")
        target_name = ctx.inputs.get("target")
        vendor = None
        if isinstance(target_name, str) and target_name.strip():
            vendor = visible(snapshot, target_name, alive=True)
            if vendor is None or vendor.get("type") != "creature":
                return SkillResult("needs_replan", f"repair vendor {target_name} is not visible")
            if not vendor.get("can_repair"):
                return SkillResult("needs_replan", f"{target_name} cannot repair equipment")
        else:
            vendors = [
                unit
                for unit in snapshot.get("nearby", ())
                if isinstance(unit, Mapping)
                and unit.get("type") == "creature"
                and unit.get("alive", True)
                and unit.get("can_repair")
            ]
            if not vendors:
                return SkillResult(
                    "needs_replan", "no repair-capable vendor is visible; travel to one first"
                )
            vendor = min(vendors, key=lambda unit: float(unit.get("distance", float("inf"))))
        moved = await self._approach(ctx, vendor, distance=4)
        if moved.status != "done":
            return moved

        def repair_priority(item: Mapping) -> tuple[int, float, str]:
            slot = str(item.get("slot_name") or "")
            maximum = int(item.get("max_durability") or 0)
            current = int(item.get("durability") or 0)
            ratio = current / maximum if maximum > 0 else 1.0
            return (REPAIR_SLOT_PRIORITY.get(slot, 20), ratio, slot)

        name = str(vendor.get("name") or "repair vendor")
        vendor_guid = int(vendor["guid"], 16)
        repaired_count = 0
        money_spent = 0
        remaining = len(damaged)
        last_failure = None
        funding_sold = 0
        funding_copper = 0
        funding = repair_funding_plan(snapshot) if vendor.get("is_vendor") else None
        if funding:
            for candidate in funding:
                if candidate.get("requires_unequip"):
                    unequipped = await ctx.action("unequip_item", int(candidate["guid"], 16))
                    if unequipped.get("result") != "unequipped":
                        last_failure = unequipped
                        break
                result = await ctx.action(
                    "sell_item",
                    int(candidate["guid"], 16),
                    vendor_guid,
                    int(candidate["count"]),
                )
                if result.get("result") != "sold":
                    break
                funding_sold += int(result.get("count") or candidate["count"])
                funding_copper += int(result.get("money_received") or 0)
                if candidate.get("requires_unequip"):
                    remaining -= 1
        funding_note = (
            f"sold {funding_sold} items for {funding_copper} copper; " if funding_sold else ""
        )
        for item in sorted(damaged, key=repair_priority):
            result = await ctx.action("repair_item", int(item["guid"], 16), vendor_guid)
            if result.get("result") in {"repaired", "already_repaired", "nothing_to_repair"}:
                if result.get("result") == "repaired":
                    repaired_count += 1
                remaining -= 1
                money_spent += int(result.get("money_spent") or 0)
                continue
            last_failure = result
            break
        if remaining <= 0:
            return SkillResult(
                "done",
                f"{funding_note}repaired {repaired_count} items for {money_spent} copper "
                f"with {name}",
            )
        if repaired_count > 0:
            reason = (
                str(last_failure.get("reason") or last_failure.get("result") or "failed")
                if isinstance(last_failure, Mapping)
                else "failed"
            )
            return SkillResult(
                "done",
                f"{funding_note}partially repaired equipment: {repaired_count} items repaired, "
                f"{remaining} still damaged (spent {money_spent} copper; {reason})",
            )
        failed = action_result(
            last_failure or {"result": "failed", "reason": "no_repair_update"}, "repaired"
        )
        if funding_note:
            return SkillResult(failed.status, f"{funding_note}{failed.reason}")
        return failed

    async def use(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        item = next(
            (row for row in snapshot["inventory"] if row["entry"] == ctx.inputs["item"]),
            None,
        )
        if item is None:
            return SkillResult("needs_replan", "that item is not in the carried inventory")
        item_guid = int(item["guid"], 16)
        target = ctx.inputs.get("target")
        if isinstance(target, str) and target.strip():
            gameobject = visible_gameobject(snapshot, target)
            if gameobject is not None:
                # VMaNGOS reads the GO GUID on GAMEOBJECT; LOCKED matches the spell data.
                result = await ctx.action(
                    "use_item",
                    item_guid,
                    int(gameobject["guid"], 16),
                    0,
                    target_flags=(packets.TARGET_FLAG_GAMEOBJECT | packets.TARGET_FLAG_LOCKED),
                )
            else:
                unit = matching_visible(snapshot, target, alive=None)
                if unit is None:
                    return SkillResult(
                        "needs_replan", f"{target} is not visible; travel there first"
                    )
                result = await ctx.action("use_item", item_guid, int(unit["guid"], 16))
        else:
            result = await ctx.action("use_item", item_guid)
        if result["result"] in {"started", "launched"}:
            return SkillResult("done", result["result"])
        return action_result(result, "started")

    async def rest(self, ctx) -> SkillResult:
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            snapshot = ctx.snapshot(radius=RADIUS)
            character = snapshot.get("character") or {}
            health = int(character.get("health") or 0)
            max_health = int(character.get("max_health") or 0)
            if character.get("ghost") or not character.get("alive") or health <= 0:
                return SkillResult("needs_replan", "character died while resting")
            if character.get("in_combat") or active_attackers(snapshot):
                return await self._disengage(ctx, snapshot, "attacker")
            if max_health <= 0:
                return SkillResult("needs_replan", "maximum health is not observed")
            target_health = max(1, int(max_health * 0.8))
            if health >= target_health:
                return SkillResult("done", f"recovered to {health}/{max_health} health")
            food_active = any(
                isinstance(aura, Mapping)
                and (
                    int(aura.get("spell") or 0) == 433
                    or str(aura.get("name") or "").casefold() == "food"
                )
                for aura in character.get("auras") or ()
            )
            if not food_active:
                item = healing_consumable(snapshot)
                if item is not None:
                    used = await ctx.action("use_item", int(item["guid"], 16))
                    if used.get("result") not in {"started", "launched"}:
                        return action_result(used, "started")
            await asyncio.sleep(0.5)
        snapshot = ctx.snapshot(radius=RADIUS)
        character = snapshot.get("character") or {}
        return SkillResult(
            "progress",
            f"health is {int(character.get('health') or 0)}/"
            f"{int(character.get('max_health') or 0)}; continue resting",
        )

    async def train(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        unit = visible(snapshot, ctx.inputs["target"], alive=True)
        if unit is None:
            return SkillResult("needs_replan", "trainer is not visible; travel there first")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        guid = int(unit["guid"], 16)
        screen = await ctx.action("list_trainer", guid)
        if screen["result"] != "opened":
            return action_result(screen, "opened")
        money = int(snapshot["character"].get("money") or 0)
        offers = sorted(
            (
                offer
                for offer in screen.get("offers", [])
                if offer.get("state") == "available" and int(offer.get("price") or 0) <= money
            ),
            key=lambda offer: (
                int(offer.get("price") or 0),
                int(offer.get("required_level") or 0),
                int(offer.get("offer") or 0),
            ),
        )
        if not offers:
            return SkillResult("needs_replan", "no affordable available trainer offer")
        offer = offers[0]
        return action_result(
            await ctx.action("train_spell", guid, offer["offer"]),
            "trained",
        )

    async def turn_in(self, ctx) -> SkillResult:
        snapshot = ctx.snapshot(radius=RADIUS)
        quest = ctx.inputs["quest"]
        if quest not in (snapshot.get("quest_log") or {}):
            return SkillResult(
                "needs_replan",
                f"quest {quest} is not in your quest_log; you do not have it accepted. "
                f"Check quest_log or accept it before calling turn_in",
            )
        if blocked := incomplete_objective_reason(
            snapshot, quest=quest, known_names=self.sightings
        ):
            return SkillResult("needs_replan", blocked)
        unit = visible(snapshot, ctx.inputs["target"], alive=True)
        if unit is None:
            return SkillResult("needs_replan", "reward giver is not visible; travel there first")
        moved = await self._approach(ctx, unit)
        if moved.status != "done":
            return moved
        guid = int(unit["guid"], 16)
        dialog = snapshot["dialog"] or {}
        if (
            dialog.get("kind") == "offer_reward"
            and dialog.get("guid") == guid
            and dialog.get("quest_id") == quest
        ):
            offered = dialog
        else:
            offered = await ctx.action("complete_quest", guid, quest)
        if offered.get("kind") != "offer_reward":
            return SkillResult(
                "needs_replan", offered.get("reason") or offered.get("kind") or offered["result"]
            )
        choices = offered.get("choice_item_rewards", [])
        choice = ctx.inputs.get("choice")
        if len(choices) > 1 and choice is None:
            return SkillResult("needs_replan", "choose an observed reward index")
        return action_result(
            await ctx.action("choose_reward", guid, quest, choice or 0), "rewarded"
        )

    async def wait(self, _ctx) -> SkillResult:
        await asyncio.sleep(6)
        return SkillResult("done", "waited for a new observation")

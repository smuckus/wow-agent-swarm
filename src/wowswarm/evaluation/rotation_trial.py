"""Author class rotations from client observations, without access to game actions."""

from __future__ import annotations

import json
import re
from copy import deepcopy

from .encounter_script import EncounterScript

CONTRACT = """Write a solo combat rotation for this level 40 WoW Classic character. Inspect the
learned talents and spellbook. Use the build's synergies and keep dealing damage until
the selected enemy is dead. Handle multiple enemies, enemies casting and low health.
Combat is already requested. No decisions about fleeing, routing, or target selection.
Output only Python source for def rotation(s): . The controller runs again after each
action. Return ONE exact string from s.ready, which contains the names of currently
usable spells (highest known rank, in range, affordable, cooldown ready, legal target).
ALWAYS guard spells with membership, e.g. if 'Name' in s.ready: return 'Name'
Also always available: 'basic' (approach and start melee) and 'wait' (brief pause).
s.hp and s.enemy_hp are fractions 0 to 1. s.power is actual mana or rage points.
s.distance is yards. s.combat is bool, s.enemies counts opponents incl target.
s.casting means the enemy is casting. s.buffs and s.debuffs are sets of exact names
of active effects on you and the enemy respectively. Avoid repeatedly applying active
effects. Prefer a useful damage spell over 'basic' for casters.
Use only if/elif/else, return, assignments to local variables, comparisons,
in/not in, and/or/not, arithmetic. No calls, indexing, loops, collections, imports,
helper functions or docstrings. Only the listed s attributes exist. Under 90 lines.
Use short comments to explain how talents affect the priorities."""

# Non-combat and ground-targeted spells are outside this one-target experiment.
EXCLUDE = {
    "Attack",
    "Attacking",
    "Duel",
    "Opening",
    "Closing",
    "Grovel",
    "Stuck",
    "Opening - No Text",
    "Remove Insignia",
    "Honorless Target",
    "Shoot",
    "Perception",
    "Blizzard",
    "Flamestrike",
    "Blink",
    "Shield Bash",
    "Overpower",
    "Polymorph",
    "Dispel Magic",
    "Psychic Scream",
    "Battle Stance",
    "Fade",
}


def abilities(spells):
    chosen = {}
    for spell in spells:
        name = spell["name"]
        if spell["passive"] is not False or not name or name in EXCLUDE:
            continue
        rank = int((re.findall(r"\d+", spell["rank"]) or [0])[0])
        if name not in chosen or chosen[name][0] < rank:
            chosen[name] = (rank, spell)
    return {key: row for key, (_, row) in sorted(chosen.items())}


def profile(raw):
    talents = raw["talents"]
    learned = {}
    for tree in talents["tabs"]:
        for talent in tree["talents"]:
            rank = talent["current_rank"]
            if rank:
                learned.setdefault(tree["name"], []).append(
                    [talent["name"], rank, talent["ranks"][rank - 1]["description"]]
                )
    book = {}
    for name, spell in abilities(raw["spellbook"]).items():
        cost = spell["power_cost"] / (10 if spell["power_type"] == "rage" else 1)
        book[name] = [spell["rank"], cost, spell.get("max_range_yards"), spell["description"]]
    return dict(
        level=raw["level"],
        character_class=talents["class"],
        learned_talents=learned,
        spell_fields=["rank", "base cost", "max yards (0 for self or area)", "description"],
        spellbook=book,
    )


def matched_mages(fire, frost):
    """Counterfactual inputs with identical spells and just passive build differences."""
    common = abilities(fire["spellbook"]).keys() & abilities(frost["spellbook"]).keys()
    result = {}
    for name, raw in (("Fire", fire), ("Frost", frost)):
        mage = deepcopy(raw)
        active = abilities(raw["spellbook"]).keys() - common
        mage["spellbook"] = [s for s in raw["spellbook"] if s["name"] in common]
        for tab in mage["talents"]["tabs"]:
            for talent in tab["talents"]:
                if talent["name"] in active:
                    talent["current_rank"] = 0
        result[name] = mage
    if profile(result["Fire"])["spellbook"] != profile(result["Frost"])["spellbook"]:
        raise ValueError("Mage spellbooks differ")
    return result


def initial_messages(raw):
    return [
        dict(role="system", content=CONTRACT),
        dict(role="user", content=json.dumps(profile(raw), separators=(",", ":"))),
    ]


def complete(client, model, messages):
    response = (
        client.post(
            "/api/chat",
            json=dict(
                model=model,
                messages=messages,
                stream=False,
                think=False,
                options=dict(num_ctx=8192, num_predict=2048, temperature=0, num_thread=8),
                keep_alive="3m",
            ),
        )
        .raise_for_status()
        .json()
    )
    source = (
        response["message"]["content"]
        .strip()
        .removeprefix("```python")
        .removeprefix("```")
        .removesuffix("```")
        .strip()
    )
    return source, response


# Receiver type is part of the single-target test adapter. Self-centred abilities
# are still legal without a selected unit. No spell receives a preference here.
SELF = {
    "Arcane Intellect",
    "Mana Shield",
    "Ice Armor",
    "Mage Armor",
    "Frost Armor",
    "Ice Barrier",
    "Ice Block",
    "Cold Snap",
    "Evocation",
    "Combustion",
    "Power Word: Fortitude",
    "Inner Fire",
    "Power Word: Shield",
    "Shadowform",
    "Renew",
    "Flash Heal",
    "Lesser Heal",
    "Greater Heal",
    "Heal",
    "Bloodrage",
    "Battle Shout",
    "Sweeping Strikes",
}
AREA = {"Thunder Clap", "Demoralizing Shout", "Arcane Explosion", "Frost Nova", "Cone of Cold"}
HOLY = {"Renew", "Flash Heal", "Lesser Heal", "Greater Heal", "Heal", "Holy Fire", "Smite"}


def available(book, state, *, live=False):
    ready = {"basic", "wait"}
    for name, row in book.items():
        if live and not row["ready"]:
            continue
        cost = row["power_cost"] / (10 if row["power_type"] == "rage" else 1)
        if not live and cost > state["power"]:
            continue
        if name not in SELF:
            distance = state["distance"]
            limit = 8 if name in AREA else row.get("max_range_yards", 0)
            if not row.get("min_range_yards", 0) <= distance <= limit:
                continue
        if name == "Execute" and state["enemy_hp"] >= 0.2:
            continue
        if name == "Charge" and state["combat"]:
            continue
        if name in HOLY and "Shadowform" in state["buffs"]:
            continue
        if name == "Power Word: Shield" and "Weakened Soul" in state["buffs"]:
            continue
        ready.add(name)
    return ready


def probes(raw):
    """Independent decisions, including cooldown loss and pre-existing auras."""
    book = abilities(raw["spellbook"])
    warrior = raw["talents"]["class"] == "warrior"
    for distance in (3, 18):
        for hp in (0.2, 1):
            for enemy in (0.15, 1):
                for power in (0, 20, 60) if warrior else (0, 180, 1800):
                    state = dict(
                        distance=distance,
                        hp=hp,
                        enemy_hp=enemy,
                        power=power,
                        enemies=1,
                        casting=False,
                        combat=True,
                        buffs=set(),
                        debuffs=set(),
                    )
                    ready = available(book, state)
                    yield dict(state, ready=ready)
                    yield dict(state, ready=ready, casting=True, enemies=3)
                    yield dict(
                        state,
                        ready=ready,
                        buffs=ready & SELF,
                        debuffs=ready - SELF - {"basic", "wait"},
                    )
                    for name in sorted(ready - {"basic", "wait"}):
                        yield dict(state, ready=ready - {name})


def check(raw, source):
    import ast
    from collections import Counter

    try:
        script = EncounterScript(source, rotation=True)
    except ValueError as exc:
        return dict(errors=[str(exc)])
    legal = set(abilities(raw["spellbook"])) | {"basic", "wait"}
    impossible = sorted(
        {
            node.value.value
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Return)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and node.value.value not in legal
        }
    )
    choices = Counter()
    failures = Counter()
    errors = []
    if impossible:
        errors.append(f"Not castable (passive or absent): {impossible}")
    for state in probes(raw):
        try:
            choices[script.decide(state)] += 1
        except ValueError as exc:
            failures[str(exc)] += 1
    if failures:
        errors.append(f"Missing readiness checks: {dict(failures)}")
    return dict(
        cases=sum(choices.values()) + sum(failures.values()),
        invalid=sum(failures.values()),
        errors=errors,
        actions=choices,
    )

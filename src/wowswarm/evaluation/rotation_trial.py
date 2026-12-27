"""Author class rotations from client observations, without access to game actions."""

from __future__ import annotations

import ast
import json
import re
from copy import deepcopy

from .encounter_script import EncounterScript
from .skill_types import FIELD_DOCS, SUPPLY_DOCS, action_docs, command_spells, validate
from .supplies import ITEM_COMMANDS, SUPPLY_INTERFACE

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

CYCLE_CONTRACT = """\
Write one solo WoW Classic Python script for this level 40 character to win three
consecutive fights efficiently and survive. Inspect the learned talents and spellbook.
Health, resources, cooldowns and active effects carry over. Output exactly three functions:
def prepare(s): before each pull, handle buffs and readiness, return 'done' to engage.
def combat(s): open and fight one selected enemy until dead, including defensive decisions.
def recover(s): between fights, handle recovery, return 'done' when ready for the next pull.
Each function returns ONE string from s.ready, then gets called again with fresh state.
s.ready is a set of exact spell names for supported active spells currently usable
(highest known rank, affordable, in range, cooldown ready). Guard each spell with
membership in s.ready. Passive talents inform priorities but cannot be cast.
'wait' is always available (one short pause). Only combat has 'basic' (start melee,
approaching if needed). Combat starts before the first attack, even if s.combat is False.
During prepare and recover the only actions are 'done', 'wait', ready self spells and
available supplies. Avoid loops.
s.hp and s.enemy_hp are fractions from 0 to 1. s.power is current mana or rage in
points, s.max_power is its maximum. s.buffs and s.debuffs are sets of active effect
names on you and the enemy respectively. Avoid reapplying active effects.
s.distance is yards, s.combat is whether engaged, s.enemies counts opponents, s.casting
means enemy casting. No targeting, routing or retreat decisions.
Use only if/elif/else, return, assignments to local variables, comparisons, in/not in,
and/or/not, arithmetic. No calls, indexing, loops, collections, imports, helper functions
or docstrings. Only the listed s attributes exist. Use brief comments. Output Python only."""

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


def command_docs(raw, name):
    spells = command_spells(name, abilities(raw["spellbook"]), SELF)
    groups = {"self": spells & SELF, "target": spells - SELF - AREA, "area": spells & AREA}
    return action_docs(name) + "".join(
        f". Spell enum ({scope}): {', '.join(sorted(names))}"
        for scope, names in groups.items()
        if names
    )


def initial_messages(raw, *, cycle=False):
    contract = CYCLE_CONTRACT if cycle else CONTRACT
    contract += "\n" + FIELD_DOCS + "\nCombat: " + command_docs(raw, "combat")
    if cycle:
        contract += "\nPrepare and recover: " + command_docs(raw, "recover") + ". " + SUPPLY_DOCS
        contract += SUPPLY_INTERFACE
    return [
        dict(role="system", content=contract),
        dict(role="user", content=json.dumps(profile(raw), separators=(",", ":"))),
    ]


def replace_recovery(source: str, draft: str) -> str:
    """Preserve the original prepare and combat text, including comments."""
    EncounterScript(source, cycle=True)
    original = ast.parse(source).body[-1]
    if original.name != "recover":
        raise ValueError("Expected recover last in the incumbent")
    body = ast.parse(draft).body
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef) or body[0].name != "recover":
        raise ValueError("Return only the replacement recover(s) and diagnosis comments.")
    candidate = "".join(source.splitlines(keepends=True)[: original.lineno - 1]) + draft + "\n"
    EncounterScript(candidate, cycle=True)
    return candidate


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
                        max_power=100 if warrior else 1800,
                        enemies=1,
                        food_count=0,
                        drink_count=0,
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


def outside_ready(book, state, supplies, *, live=False):
    ready = available(book, state, live=live) & SELF
    if state["hp"] < 1 and "eat" in supplies:
        ready.add("eat")
    if state["power"] < state["max_power"] and "drink" in supplies:
        ready.add("drink")
    return ready | {"done", "wait"}


def cycle_probes(raw):
    warrior = raw["talents"]["class"] == "warrior"
    maximum = 100 if warrior else 1800
    for state in probes(raw):
        yield "combat", state
    book = abilities(raw["spellbook"])
    for phase in ("prepare", "recover"):
        for hp in (0.25, 1):
            for power in (0, 1, maximum // 2, maximum - 1, maximum):
                # Probe refreshable effects only. Instant heals and cooldowns such as
                # Cold Snap cannot be active, repeatable buffs.
                refreshable = {
                    "Arcane Intellect",
                    "Frost Armor",
                    "Mage Armor",
                    "Ice Armor",
                    "Mana Shield",
                    "Power Word: Fortitude",
                    "Inner Fire",
                    "Shadowform",
                    "Battle Shout",
                    "Renew",
                }
                for buffs in (set(), refreshable & book.keys()):
                    state = dict(
                        hp=hp,
                        power=power,
                        max_power=maximum,
                        combat=False,
                        distance=0,
                        enemies=0,
                        enemy_hp=0,
                        casting=False,
                        buffs=buffs,
                        debuffs=set(),
                    )
                    for supplies in (set(), {"eat"} if warrior else {"eat", "drink"}):
                        state.update(
                            food_count=int("eat" in supplies), drink_count=int("drink" in supplies)
                        )
                        ready = outside_ready(book, state, supplies)
                        yield phase, dict(state, ready=ready)
                        yield phase, dict(state, ready={"wait", "done"})


def check(raw, source, *, cycle=False, edited=None):
    """Type-check new code, then probe the entire executable, including frozen functions."""
    try:
        script = EncounterScript(source, rotation=not cycle, cycle=cycle)
        book = abilities(raw["spellbook"])
        if edited is not None and edited not in script.functions:
            raise ValueError(f"Unknown function {edited!r}")
        for name, body in script.functions.items():
            if edited is None or name == edited:
                offset = script.function_lines[name] - 1 if edited else 0
                validate(name, body, book=book, self_spells=SELF, area=AREA, line_offset=offset)
    except (ValueError, RecursionError) as exc:
        return dict(errors=[str(exc)])
    return _probe(raw, script, cycle)


def probe(raw, source, *, cycle=False):
    """Run the original sandbox and mechanical checks even for archived programs."""
    try:
        script = EncounterScript(source, rotation=not cycle, cycle=cycle)
    except ValueError as exc:
        return dict(errors=[str(exc)])
    return _probe(raw, script, cycle)


def _probe(raw, script, cycle):
    from collections import Counter

    legal = set(abilities(raw["spellbook"])) | {"basic", "wait"}
    if cycle:
        legal.update(("done", "eat", "drink", *ITEM_COMMANDS))
    impossible = sorted(
        {
            node.value.value
            for body in script.functions.values()
            for statement in body
            for node in ast.walk(statement)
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
    cases = cycle_probes(raw) if cycle else (("combat", s) for s in probes(raw))
    total = 0
    for phase, state in cases:
        total += 1
        try:
            cmd = script.decide(state, phase=phase)
            choices[f"{phase}.{cmd}" if cycle else cmd] += 1
            if phase != "combat" and state["hp"] == 1 and state["power"] == state["max_power"]:
                if cmd == "wait" and state["ready"] == {"wait", "done"}:
                    failures[
                        f"{phase} never finishes. wait is ALWAYS available. "
                        "Remove unconditional wait branches outside combat. "
                        "Return done when finished"
                    ] += 1
                if cmd in state["buffs"]:
                    failures[f"{phase} recasts an already active effect with full resources"] += 1
        except ValueError as exc:
            failures[str(exc)] += 1
    if failures:
        errors.append(f"Validation failures: {dict(failures)}")
    return dict(
        cases=total,
        invalid=sum(failures.values()),
        errors=errors,
        actions=choices,
    )

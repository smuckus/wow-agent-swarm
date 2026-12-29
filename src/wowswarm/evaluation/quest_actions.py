"""Offline action binding examples. Only the two text fields reach the ranker."""

import argparse
import hashlib
import json
import random
import re
from collections import Counter, defaultdict
from pathlib import Path

from wowswarm.client.spells import load_spell_catalog
from wowswarm.evaluation.quest_dataset import BUILD, PATCH, rows, text


def action(skill, target, alive=True, item="", tooltip="", implicit=False):
    return dict(
        skill=skill, target=target, alive=alive, item=item, tooltip=tooltip, implicit=implicit
    )


def pair(document, complete, a):
    """Exactly the same encoding for live observations and offline examples."""
    candidate = f"{a['skill']} {a['item']} {'near' if a['implicit'] else 'on'} {a['target']}"
    state = "alive" if a["alive"] else "dead"
    return (
        ("Ready to turn in. " if complete else "Objective pending. ") + document,
        f"{candidate} ({state}). {a['tooltip']}",
    )


def tools():
    # Mirror ObjectMgr::LoadItemRequiredTarget and SpellMgr::LoadSpellScriptTarget.
    # A script entry identifies a nearby spell binding, not a guaranteed quest credit.
    targets = ",".join(f"effectImplicitTarget{k}{i}" for k in "AB" for i in range(1, 4))
    types = {}
    for spell, _, *modes in sorted(
        rows("spell_template", "entry,build," + targets, f"build <= {BUILD}")
    ):
        types[spell] = set(modes)
    scripts = defaultdict(list)
    for spell, kind, target, cond, mask in rows(
        "spell_script_target",
        "entry,type,targetEntry,conditionId,inverseEffectMask",
        f"{BUILD} BETWEEN build_min AND build_max",
    ):
        scripts[spell].append((kind, target, cond, mask))
    return types, scripts, load_spell_catalog()


def verified_tool(labels, metadata):
    types, scripts, catalog = metadata
    [source] = labels["supplied"]
    if len(source["activations"]) != 1:
        return
    [spell] = source["activations"]
    modes = types.get(spell, set())
    if spell not in catalog:
        return
    if spell in scripts:
        if not modes & {38, 46} or any(
            k not in (1, 2) or not t or c or m for k, t, c, m in scripts[spell]
        ):
            return
        via = "spell_script_target"
    elif modes & {6, 25}:
        via = "item_required_target"
    else:
        return
    legal = {(t["name"], t["mode"] == 1) for t in labels["tool_target"] if t["via"] == via}
    s = catalog[spell]
    if legal:
        return (
            via,
            legal,
            dict(
                item=source["name"],
                tooltip=s.description[:160],
                implicit=s.nearby_entry or s.around_caster or s.caster_only,
            ),
        )


def make_group(row, skill, legal, negatives, rng, proof, extra=None, mixed=None):
    """One legal binding, five alternatives. Don't label another valid name negative."""
    extra = extra or {}
    good = rng.choice(sorted(legal))
    allowed = {name.casefold() for name, _ in legal}
    choices = [action(skill, *good, **extra)]
    paired = skill == "use" and (good[0], not good[1]) not in legal
    if paired:
        choices.append(action(skill, good[0], not good[1], **extra))
    if mixed:
        choices.extend(mixed)
    for name in negatives:
        if name.casefold() not in allowed:
            allowed.add(name.casefold())
            choices.append(action(skill, name, good[1] if not paired else True, **extra))
            if paired:
                choices.append(action(skill, name, False, **extra))
        if len(choices) == 6:
            break
    if len(choices) < 6:
        return
    valid = choices[0]
    rng.shuffle(choices)
    return dict(
        id=row["id"],
        family=row["family"],
        split=row["split"],
        proof=proof,
        complete=skill == "turn_in",
        candidates=choices,
        correct=choices.index(valid),
    )


def direct_kills(labels, flags, eligible):
    """Only train kill decisions for actual spawned, selectable combat creatures."""
    if flags & 2 or any(k in labels for k in ("supplied", "spell", "area")):
        return set()
    counters = labels.get("creature", ())
    if any(t["id"] not in eligible for t in counters):
        return set()
    return {(t["name"], True) for t in counters}


def generate(data):
    metadata = tools()
    if not metadata[2]:
        raise ValueError("Set WOWSWARM_DATA_DIR to the game data directory")
    # Distractors come only from this partition, including other NPCs named
    # in the text, the issuing NPC, and creatures from the same zone.
    zones = {
        q: (z, flags)
        for q, z, flags in rows("quest_template", "entry,ZoneOrSort,SpecialFlags", versioned=True)
    }
    units = rows(
        "creature_template", "entry,name,npc_flags,static_flags1,type,faction", versioned=True
    )
    names = {entry: name for entry, name, *_ in units}
    spawned = {
        entry for (entry,) in rows("creature", "id", f"{PATCH} BETWEEN patch_min AND patch_max")
    }
    # CreatureDefines.h: unkillable, immune to players, uninteractible.
    # Drop service NPCs, triggers, and universally friendly faction templates.
    eligible = {
        entry
        for entry, _, npc, bits, kind, faction in units
        if entry in spawned
        and not npc
        and not bits & (0x08 | 0x20 | 0x200)
        and kind != 10
        and faction != 35
    }
    issuers = defaultdict(set)
    for entry, q in rows(
        "creature_questrelation", "id,quest", f"{PATCH} BETWEEN patch_min AND patch_max"
    ):
        if entry in names:
            issuers[q].add(names[entry])
    pools = defaultdict(set)
    for r in data:
        for role in ("recipient", "creature", "tool_target"):
            for t in r["labels"].get(role, ()):
                if t["kind"] == "creature" and t["name"]:
                    pools[
                        r["split"], "npc" if role == "recipient" else "mob", zones[r["id"]][0]
                    ].add(t["name"])
    all_names = defaultdict(set)
    for (split, kind, _), values in pools.items():
        all_names[split, kind].update(values)
    # Index by first word so finding in-document hard alternatives is cheap.
    index = defaultdict(set)
    for (split, _), values in all_names.items():
        for name in values:
            index[split, name.split()[0].casefold()].add(name)
    for r in data:
        q, s, labels = r["id"], r["split"], r["labels"]
        zone, flags = zones[q]
        rng = random.Random(f"action-v1-{q}")
        doc = text(r).casefold()
        named = {
            n for w in set(re.findall(r"[\w'-]+", doc)) for n in index[s, w] if n.casefold() in doc
        }

        def distractors(kind, *, s=s, zone=zone, rng=rng, q=q, named=named):
            for pool in (named, issuers[q], pools[s, kind, zone], all_names[s, kind]):
                values = sorted(pool)
                rng.shuffle(values)
                yield from values

        recipients = {
            (v["name"], True) for v in labels.get("recipient", ()) if v["kind"] == "creature"
        }
        # KilledMonsterCredit only counts direct creature slots with no required
        # spell. Skip scripted exploration and supplied tools (proxy counters).
        kills = direct_kills(labels, flags, eligible)
        for skill, legal, kind, proof in (
            ("turn_in", recipients, "npc", "creature_involvedrelation"),
            ("fight", kills, "mob", "direct_kill_counter"),
        ):
            if not legal:
                continue
            group = make_group(r, skill, legal, distractors(kind), rng, proof)
            if group:
                yield group
            if kills and recipients:
                # Same quest before and after completion. At completion all kill
                # counters are full. Before it, reward requests cannot succeed.
                other = "fight" if skill == "turn_in" else "turn_in"
                alt = kills if skill == "turn_in" else recipients
                wrong = [action(other, *rng.choice(sorted(alt)))]
                for n in distractors("mob" if other == "fight" else "npc"):
                    if n not in {a["target"] for a in wrong}:
                        wrong.append(action(other, n))
                    if len(wrong) == 3:
                        break
                mixed = make_group(
                    r, skill, legal, distractors(kind), rng, "mixed_" + proof, mixed=wrong
                )
                if mixed:
                    yield mixed
        if labels.get("tool_target") and (tool := verified_tool(labels, metadata)):
            proof, legal, extra = tool
            group = make_group(r, "use", legal, distractors("mob"), rng, proof, extra)
            if group:
                yield group


def verify_group(g, quest):
    """Recheck every shuffled option against *all* bindings for the phase."""
    labels = quest["labels"]

    def matches(a):
        if g["complete"]:
            return a["skill"] == "turn_in" and any(
                v["kind"] == "creature" and v["name"] == a["target"] for v in labels["recipient"]
            )
        if a["skill"] == "fight":
            return a["alive"] and any(v["name"] == a["target"] for v in labels["creature"])
        if a["skill"] == "use":
            return a["item"] == labels["supplied"][0]["name"] and any(
                v["via"] == g["proof"]
                and v["name"] == a["target"]
                and (v["mode"] == 1) == a["alive"]
                for v in labels["tool_target"]
            )
        return False

    options = g["candidates"]
    if (
        len(options) != 6
        or len({pair("", g["complete"], a) for a in options}) != 6
        or [i for i, a in enumerate(options) if matches(a)] != [g["correct"]]
    ):
        raise ValueError(f"Invalid action group for quest {quest['id']} ({g['proof']})")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("quests", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    data = {r["id"]: r for r in map(json.loads, args.quests.read_text().splitlines())}
    groups = list(generate(data.values()))
    for group in groups:
        verify_group(group, data[group["id"]])
    args.output.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in groups))
    print(hashlib.sha256(args.output.read_bytes()).hexdigest())
    for s in ("train", "dev", "test"):
        print(s, Counter(r["proof"] for r in groups if r["split"] == s))


if __name__ == "__main__":
    main()

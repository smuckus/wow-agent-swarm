"""Offline weak supervision. No database or catalog access in the reader."""

import argparse
import hashlib
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path

PATCH = 10
BUILD = 5875
ROLES = ("recipient", "item", "creature", "object", "supplied", "tool_target")
FLAGS = ("item", "creature", "object", "supplied", "activatable", "area", "spell")
# Lock the previously discussed probes away from both selection and fitting.
PROBES = {5441, 2926, 6061, 2561, 788, 363, 233}
SLOTS = range(1, 5)


def rows(table, columns, where="1", *, versioned=False):
    if versioned:
        table = (
            f"{table} t JOIN (SELECT entry,MAX(patch) patch FROM {table} "
            f"WHERE patch <= {PATCH} GROUP BY entry) v USING (entry,patch)"
        )
    sql = f"SELECT JSON_ARRAY({columns}) FROM {table} WHERE {where} ORDER BY 1"
    command = [
        "docker",
        "exec",
        "-i",
        "wowswarm-database-1",
        "sh",
        "-c",
        'MYSQL_PWD="$MARIADB_PASSWORD" exec mariadb -u "$MARIADB_USER" '
        "--default-character-set=utf8mb4 -BNr mangos",
    ]
    result = subprocess.run(command, input=sql.encode(), stdout=subprocess.PIPE, check=True)
    return [json.loads(line) for line in result.stdout.split(b"\n") if line]


def extract():
    names = {}
    for kind in ("creature", "gameobject", "item"):
        names[kind] = dict(rows(kind + "_template", "entry,name", versioned=True))
    recipients = defaultdict(list)
    for kind in ("creature", "gameobject"):
        for entry, qid in rows(
            kind + "_involvedrelation", "id,quest", f"{PATCH} BETWEEN patch_min AND patch_max"
        ):
            recipients[qid].append((kind, entry))
    areas = defaultdict(list)
    for trigger, qid in rows("areatrigger_involvedrelation", "id,quest"):
        areas[qid].append(trigger)
    targets = defaultdict(list)
    for item, mode, entry in rows("item_required_target", "entry,type,target_entry"):
        if mode in (1, 2):
            targets[item].append((entry, mode))
    spell_targets = defaultdict(list)
    for spell, mode, entry in rows(
        "spell_script_target",
        "entry,type,targetEntry",
        f"{BUILD} BETWEEN build_min AND build_max AND type IN (1,2) AND targetEntry > 0",
    ):
        spell_targets[spell].append((entry, mode))
    spells = defaultdict(list)
    effects = ",".join(f"spellid_{i},spelltrigger_{i}" for i in range(1, 6))
    for item, *values in rows("item_template", "entry," + effects, versioned=True):
        for spell, trigger in zip(values[::2], values[1::2], strict=True):
            if spell and not trigger:
                spells[item].append(spell)
    objectives = ",".join(
        f"ReqItemId{i},ReqItemCount{i},ReqCreatureOrGOId{i},ReqCreatureOrGOCount{i},ReqSpellCast{i}"
        for i in SLOTS
    )
    columns = (
        "entry,Title,Objectives,Details,ObjectiveText1,ObjectiveText2,ObjectiveText3,"
        "ObjectiveText4,PrevQuestId,NextQuestId,NextQuestInChain,BreadcrumbForQuestId,"
        "ExclusiveGroup,SrcItemId," + objectives
    )
    for qid, title, objective, details, *rest in rows("quest_template", columns, versioned=True):
        labels = defaultdict(list)

        def add(role, kind, entry, *, labels=labels, **attrs):
            labels[role].append(dict(id=entry, name=names[kind].get(entry), kind=kind, **attrs))

        for kind, entry in recipients[qid]:
            add("recipient", kind, entry)
        source = rest[9]
        if source:
            add("supplied", "item", source, activations=spells[source])
            for entry, mode in targets[source]:
                add("tool_target", "creature", entry, mode=mode, via="item_required_target")
            for spell in spells[source]:
                for entry, mode in spell_targets[spell]:
                    add("tool_target", "creature", entry, mode=mode, via="spell_script_target")
        for i in SLOTS:
            start = 10 + (i - 1) * 5
            item, n, target, count, spell = rest[start : start + 5]
            if item and n:
                add("item", "item", item, count=n, slot=i)
            if target and count:
                kind = "creature" if target > 0 else "gameobject"
                add("creature" if target > 0 else "object", kind, abs(target), count=count, slot=i)
            if spell:
                labels["spell"].append(dict(id=spell, slot=i))
        if areas[qid]:
            labels["area"] = areas[qid]
        yield dict(
            id=qid,
            title=title or "",
            objective=objective or "",
            details=details or "",
            lines=[s or "" for s in rest[:4]],
            links=rest[4:8],
            exclusive=rest[8],
            labels=dict(labels),
        )


def text(row):
    """The only model input. Never append hidden identifiers or database names."""
    return re.sub(
        r"\$[bB]",
        "\n",
        "\n".join(x for x in (row["title"], row["objective"], row["details"], *row["lines"]) if x),
    )


def variants(name):
    yield name
    yield name + "s"
    yield name + "es"
    if name.endswith("y"):
        yield name[:-1] + "ies"


def mentions(document, name):
    if name:
        pattern = r"(?<!\w)(?:" + "|".join(map(re.escape, variants(name))) + r")(?!\w)"
        for m in re.finditer(pattern, document, re.I):
            yield m.span()


def annotate(row):
    doc = text(row)
    labels = row["labels"]
    spans = {}
    for role in ROLES:
        spans[role] = sorted(
            {span for obj in labels.get(role, ()) for span in mentions(doc, obj["name"])}
        )
    flags = {k: bool(labels.get(k)) for k in FLAGS}
    flags["activatable"] = any(x["activations"] for x in labels.get("supplied", ()))
    return dict(row, spans=spans, flags=flags)


def normalized(s):
    return " ".join(re.findall(r"[a-z]+", s.casefold()))


def families(data):
    """Transitive components also include links through excluded/empty rows."""
    parent = {r["id"]: r["id"] for r in data}

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        if b in parent:
            a, b = root(a), root(b)
            parent[max(a, b)] = min(a, b)

    keys = {}
    for r in data:
        q = r["id"]
        for link in r["links"]:
            union(q, abs(link))
        for k, v in (
            ("title", normalized(r["title"])),
            ("group", r["exclusive"]),
            ("objective", normalized(r["objective"])),
            ("details", normalized(r["details"])),
        ):
            if not v or (k == "details" and len(v) < 60):
                continue
            union(q, keys.setdefault((k, v), q))
    return {q: root(q) for q in parent}


def partition(data):
    groups = families(data)
    probes = {groups[q] for q in PROBES if q in groups}
    for r in data:
        if not r["title"].strip() or not (r["objective"].strip() or r["details"].strip()):
            continue
        family = groups[r["id"]]
        bucket = int(hashlib.sha256(f"quest-v1-{family}".encode()).hexdigest(), 16) % 100
        split = "test" if family in probes or bucket < 15 else "dev" if bucket < 25 else "train"
        yield dict(annotate(r), family=family, split=split)


def scored(r, role):
    # No supplied activatable item rules out a supplied-tool link. When
    # one exists, a missing link may simply mean a scripted interaction.
    if role == "tool_target":
        return bool(r["labels"].get(role)) or not r["flags"]["activatable"]
    return role != "recipient" or bool(r["labels"].get(role))


def gold(r):
    doc = text(r)
    return {k: {doc[a:b].casefold() for a, b in r["spans"][k]} for k in ROLES}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    data = list(partition(list(extract())))
    args.output.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in data))
    for split in ("train", "dev", "test"):
        part = [r for r in data if r["split"] == split]
        print(
            split,
            len(part),
            len({r["family"] for r in part}),
            {k: sum(bool(r["spans"][k]) for r in part) for k in ROLES},
            {k: sum(r["flags"][k] for r in part) for k in FLAGS},
        )


if __name__ == "__main__":
    main()

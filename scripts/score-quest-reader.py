"""Compare the text reader to the actual lexical cues used by local planning."""

import argparse
import hashlib
import json
import math
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from quest_regex_baseline import _NAME, _RECIPIENT, _USE, _mentions, uses

from wowswarm.evaluation.quest_dataset import FLAGS, ROLES, gold, mentions, scored, text


def heuristics(objective, details):
    recipient = _RECIPIENT.search(objective)
    return dict(
        recipient=[recipient[1].casefold()] if recipient else [],
        leads=[x.casefold() for x in _NAME.findall(objective)],
        use=bool(_USE.search(objective) or _USE.search(details)),
    )


def tool_probe(row, names):
    """Offline candidate matching only. No simulated movement or interaction."""
    # Give both interpreters the same candidates. Include the other named
    # creature roles as distractors and allow both corpse and living matches.
    labels = row["labels"]
    doc = text(row)
    candidates = {
        obj["name"].casefold()
        for role in ("recipient", "creature", "tool_target")
        for obj in labels.get(role, ())
        if obj["kind"] == "creature" and any(mentions(doc, obj["name"]))
    }
    expected = {t["name"].casefold() for t in labels["tool_target"]} & candidates
    state = dict(
        inventory=[dict(entry=1, activation=dict(implicit=False))],
        nearby=[
            dict(type="creature", name=name, guid=name, alive=alive, distance=1)
            for name in sorted(candidates)
            for alive in (True, False)
        ],
    )
    quest = dict(source_item_id=1, objective_text=row["objective"], details=row["details"])
    return dict(
        gold=expected,
        candidates=candidates,
        rules={a.guid for a in uses(state, quest)},
        model={c for c in candidates if any(_mentions(n, c) for n in names)},
    )


def measure(pairs):
    pairs = list(pairs)
    tp = sum(len(g & p) for g, p in pairs)
    gold_count = sum(len(g) for g, _ in pairs)
    predictions = sum(len(p) for _, p in pairs)
    present = sum(bool(g) for g, _ in pairs)
    return dict(
        n=len(pairs),
        positive_rows=present,
        empty_predictions=sum(not p for _, p in pairs),
        exact=sum(g == p for g, p in pairs),
        positive_exact=sum(bool(g) and g == p for g, p in pairs),
        precision=tp / max(1, predictions),
        recall=tp / max(1, gold_count),
        f1=2 * tp / max(1, predictions + gold_count),
    )


def pct(values):
    return {str(n): sorted(values)[math.ceil(len(values) * n / 100) - 1] for n in (50, 95, 99)}


def paired_delta(rows, role, rule):
    # Resample whole families, retaining the pairing between methods.
    grouped = defaultdict(list)
    for x in rows:
        correct = x["gold"][role] == set(x["names"][role])
        baseline = x["gold"][role] == set(rule(x))
        grouped[x["family"]].append(int(correct) - int(baseline))
    if not grouped:
        return None
    units = [(sum(v), len(v)) for v in grouped.values()]
    rng = random.Random(845)
    deltas = []
    for _ in range(2000):
        sample = rng.choices(units, k=len(units))
        deltas.append(sum(t for t, _ in sample) / sum(n for _, n in sample))
    deltas.sort()
    return dict(
        family_mean_delta=sum(t / n for t, n in units) / len(units),
        families=len(units),
        delta=sum(t for t, _ in units) / len(rows),
        low=deltas[49],
        high=deltas[1949],
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dataset", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    folder = args.output
    manifest = json.loads((folder / "manifest.json").read_text())
    if hashlib.sha256(args.dataset.read_bytes()).hexdigest() != manifest["dataset"]:
        p.error("Dataset differs from training")
    rows = [json.loads(line) for line in args.dataset.read_text().splitlines()]
    test = {r["id"]: r for r in rows if r["split"] == "test"}
    pred = json.loads((folder / "predictions.json").read_text())
    if not test or len(test) != len(pred) or set(test) != {x["id"] for x in pred}:
        p.error("Expected exactly one prediction for every held-out quest")
    result = []
    for x in pred:
        r = test[x["id"]]
        start = time.perf_counter_ns()
        h = heuristics(r["objective"], r["details"])
        elapsed = (time.perf_counter_ns() - start) / 1e6
        result.append(
            dict(
                **x,
                title=r["title"],
                family=r["family"],
                gold=gold(r),
                true_flags=r["flags"],
                rules=h,
                rules_ms=elapsed,
                roles=[k for k in ROLES if scored(r, k)],
            )
        )
    for x in result:
        if x["gold"]["tool_target"]:
            x["candidate_probe"] = tool_probe(test[x["id"]], x["names"]["tool_target"])
    probes = [x["candidate_probe"] for x in result if "candidate_probe" in x]
    metrics = dict(
        tool_candidate_model=measure((v["gold"], v["model"]) for v in probes),
        tool_candidate_rules=measure((v["gold"], v["rules"]) for v in probes),
        tool_candidate_families=len({x["family"] for x in result if "candidate_probe" in x}),
        tool_with_distractors=sum(bool(v["candidates"] - v["gold"]) for v in probes),
        quests=len(test),
        families=len({r["family"] for r in result}),
        model_ms=pct([r["ms"] for r in result]),
        rules_ms=pct([r["rules_ms"] for r in result]),
    )
    previous = "\n".join(text(r).casefold() for r in rows if r["split"] != "test")
    for role in ROLES:
        known = [x for x in result if role in x["roles"]]
        metrics[role] = measure((x["gold"][role], set(x["names"][role])) for x in known)
        if role == "recipient":
            unseen = [
                x
                for x in known
                if x["gold"][role] and all(s not in previous for s in x["gold"][role])
            ]
            metrics["unseen_recipient"] = measure(
                (x["gold"][role], set(x["names"][role])) for x in unseen
            )
            metrics["unseen_recipient_rule"] = measure(
                (x["gold"][role], set(x["rules"]["recipient"])) for x in unseen
            )
            # Exploratory fallback, evaluated separately from either frozen method.
            metrics["recipient_fallback"] = measure(
                (
                    x["gold"][role],
                    set(
                        x["rules"][role] or (x["names"][role] if len(x["names"][role]) == 1 else [])
                    ),
                )
                for x in known
            )
            metrics["recipient_delta"] = paired_delta(
                known, role, lambda x: x["rules"]["recipient"]
            )
            metrics["recipient_rule"] = measure(
                (x["gold"][role], set(x["rules"]["recipient"])) for x in known
            )
        if role == "creature":
            # Give both sides the same knowledge that a creature counter exists.
            active = [x for x in known if x["true_flags"]["creature"]]
            metrics["creature_delta"] = paired_delta(
                active, role, lambda x: x["rules"]["leads"][:2]
            )
            metrics["creature_on_counter"] = measure(
                (x["gold"][role], set(x["names"][role])) for x in active
            )
            metrics["creature_rule_on_counter"] = measure(
                (x["gold"][role], set(x["rules"]["leads"][:2])) for x in active
            )
    for k in FLAGS:
        metrics["flag_" + k] = measure(
            ({k} if x["true_flags"][k] else set(), {k} if x["flags"][k] else set()) for x in result
        )
    metrics["use_verb_proxy"] = measure(
        ({1} if x["true_flags"]["activatable"] else set(), {1} if x["rules"]["use"] else set())
        for x in result
    )
    metrics["exact_names"] = sum(
        all(set(x["names"][k]) == x["gold"][k] for k in x["roles"]) for x in result
    )
    metrics["exact_flags"] = sum(x["flags"] == x["true_flags"] for x in result)
    metrics["exact_both"] = sum(
        x["flags"] == x["true_flags"]
        and all(set(x["names"][k]) == x["gold"][k] for k in x["roles"])
        for x in result
    )
    metrics["all_names"] = measure(
        (x["gold"][k], set(x["names"][k])) for x in result for k in x["roles"]
    )
    (folder / "review.json").write_text(json.dumps(result, default=sorted, indent=2))
    (folder / "metrics.json").write_text(json.dumps(metrics, indent=2))
    for k, v in metrics.items():
        print(k, v)


if __name__ == "__main__":
    main()

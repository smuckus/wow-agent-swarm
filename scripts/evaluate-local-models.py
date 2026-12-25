"""Walk saved contacts in order, scoring predictions before revealing their outcomes."""

import argparse
import json
import sqlite3
import statistics
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from wowswarm.runtime.encounters import EncounterContext, EncounterLearning
from wowswarm.runtime.tactic_learning import attributed_choices


def evaluate(directory, *, end=None):
    errors = defaultdict(list)
    elapsed = defaultdict(list)
    observed = defaultdict(list)
    counts = defaultdict(int)
    for path in sorted(directory.glob("*/encounters.sqlite")):
        counts["characters"] += 1
        models = {
            key: EncounterLearning(path.parent, local_models=enabled, learn=False)
            for key, enabled in (("weighted", False), ("local", True))
        }
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for (payload,) in db.execute("SELECT payload FROM encounters ORDER BY rowid"):
                record = json.loads(payload)
                if not record["learnable"] or (end and record["recorded_at"] > end):
                    continue
                for choice, outcome in attributed_choices(record):
                    context = EncounterContext(**choice["context"])
                    if context.phase != "contact" or choice["preceding_deaths"]:
                        continue
                    tactic = choice["tactic"]
                    if tactic not in ("fight", "retreat"):
                        continue
                    counts[tactic] += 1
                    # Historical archives lack a pre-action loadout and exit candidates.
                    # Do not reconstruct them from the future or query the server.
                    view = {"character": record.get("contact_position_and_resources") or {}}
                    for name, model in models.items():
                        start = time.perf_counter_ns()
                        model.recommend(context, ["fight", "retreat"], "fight", snapshot=view)
                        elapsed[name].append((time.perf_counter_ns() - start) / 1e6)
                        stats = model.summary()["last_comparison"]["options"][tactic]
                        for key, value in (
                            ("progress", outcome["progress"]),
                            ("survival", outcome["survived"]),
                        ):
                            if value is None:
                                continue
                            prediction = (
                                stats["progress_probability"]
                                if key == "progress"
                                else 1 - stats["death_probability"]
                            )
                            if name == "weighted":
                                observed[key].append(int(value))
                            errors[name + "_" + key].append((prediction - value) ** 2)
                for model in models.values():
                    model._include(record)
    return {
        "counts": dict(counts),
        "outcomes": {k: {"known": len(v), "positive": sum(v)} for k, v in observed.items()},
        "mean_squared_probability_error": {
            k: round(statistics.mean(v), 6) for k, v in errors.items()
        },
        "decision_ms": {
            k: {
                "p50": round(statistics.median(v), 4),
                "p95": round(sorted(v)[int(0.95 * len(v))], 4),
            }
            for k, v in elapsed.items()
        },
    }


def replay_transfer(directory):
    """Would the weighted controller pick the same tactic given this arm's own training?"""
    rows = []
    for path in sorted(directory.rglob("held-out-encounter-pair.json")):
        if path.parent.is_symlink():
            continue
        report = json.loads(path.read_text())
        if report.get("comparison") != "weighted_vs_local":
            continue
        for arm, decision in zip(
            ("weighted", "local_models"), report["first_decisions"], strict=True
        ):
            if not decision or not decision.get("comparison"):
                continue
            original = decision["comparison"]
            folder = path.parent / arm
            model = EncounterLearning(folder, learn=False)
            database = (folder / "encounters.sqlite").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(database, uri=True)) as db:
                for (payload,) in db.execute("SELECT payload FROM encounters ORDER BY rowid"):
                    record = json.loads(payload)
                    if not record["learnable"]:
                        break  # Evaluation begins. Never include outcomes from this point.
                    model._include(record)
            replayed = model.recommend(
                EncounterContext(**original["context"]),
                list(original["options"]),
                original["default"],
            )
            stats = model.summary()["last_comparison"]["options"]
            if any(row["weight"] != original["options"][k]["weight"] for k, row in stats.items()):
                raise ValueError(f"Training support differs for {path.parent.name} {arm}")
            rows.append(
                {
                    "case": report["case"],
                    "pair": report["pair"],
                    "arm": arm,
                    "dispatched": decision["tactic"],
                    "weighted_on_same_history": replayed,
                    "different": replayed != decision["tactic"],
                }
            )
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--end", type=float, help="Last Unix timestamp to include")
    mode.add_argument("--transfer", action="store_true", help="Replay frozen paired test openings")
    args = parser.parse_args()
    root = args.directory.resolve()
    results = replay_transfer(root) if args.transfer else evaluate(root, end=args.end)
    print(json.dumps(results, indent=2))

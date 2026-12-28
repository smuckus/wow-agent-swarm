"""Two generations of Frost rotations, then a matched comparison on a held-out enemy."""

import argparse
import fcntl
import random
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
from pathlib import Path

from wowswarm.evaluation.encounter_script import PHASES
from wowswarm.evaluation.frost_evolution import fitness, population, program
from wowswarm.evaluation.frost_trials import (
    PROGRAM,
    digest,
    live,
    read,
    require_isolation,
    score,
    summarize,
    validate,
    write,
)
from wowswarm.evaluation.rotation_trial import check
from wowswarm.evaluation.skill_review import compare_decisions, session

TRAIN = (2559, 1150)
TEST = 2248
ARMS = ("original", "winner", "random")


def run(root, profile, original, seed, *, flat=False):
    manifest = root / "manifest.json"
    settings = dict(seed=seed, original=digest(original), train=list(TRAIN), held_out=TEST)
    if flat:
        settings["map_id"] = 37
    if manifest.exists() and read(manifest) != settings:
        raise ValueError("Different experiment. Use a new output directory.")
    write(manifest, settings)
    rng = random.Random(seed)
    parents = []
    for generation in range(2):
        batch = root / f"generation-{generation}"
        genes = population(rng, parents)
        folders = []
        for i, g in enumerate(genes):
            directory = batch / str(i)
            directory.mkdir(exist_ok=True, parents=True)
            source = program(g)
            errors = check(profile, source, cycle=True)["errors"]
            if errors:
                raise ValueError(errors)
            path = directory / PROGRAM
            if path.exists() and path.read_text() != source:
                raise ValueError("Changed population. Use a fresh output directory.")
            path.write_text(source)
            write(directory / "genes.json", g)
            folders.append(directory)

        if generation == 0:
            unselected = folders.copy() * 2
        lanes = list(range(32))
        rng.shuffle(lanes)

        def play(slot, batch=batch, lanes=lanes, folders=folders):
            idx, opponent = divmod(slot, 2)
            return series(batch, lanes[slot], str(idx), folders[idx], TRAIN[opponent], flat=flat)

        with ThreadPoolExecutor(32) as pool:
            results = list(pool.map(play, range(32)))
        rows = []
        for i in range(16):
            scores = results[i * 2 : i * 2 + 2]
            rows.append(dict(index=i, scores=scores, fitness=fitness(scores)))
        rows.sort(key=lambda r: r["fitness"], reverse=True)
        write(batch / "ranking.json", rows)
        parents = [genes[row["index"]] for row in rows[:4]]
        winner = folders[rows[0]["index"]]
        print(time.ctime(), batch, [(r["index"], r["fitness"]) for r in rows[:4]], flush=True)

    test = root / "validation"
    test.mkdir(exist_ok=True)
    # Preassign the entire initial population, twice each, without ranking.
    rng.shuffle(unselected)
    order = list(permutations(ARMS)) * 5 + [ARMS, ARMS[::-1]]
    rng.shuffle(order)
    write(
        test / "design.json",
        dict(
            order=order,
            random_indices=[int(d.name) for d in unselected],
            winner=digest(winner),
            original=digest(original),
        ),
    )

    def pair(lane):
        programs = {"original": original, "winner": winner, "random": unselected[lane]}
        results = {}
        for arm in order[lane]:
            results[arm] = series(test, lane, arm, programs[arm], TEST, flat=flat)
        if any(r["site"] != results["original"]["site"] for r in results.values()):
            raise ValueError(f"Unmatched fields in lane {lane}")
        return results

    with ThreadPoolExecutor(32) as pool:
        results = list(pool.map(pair, range(32)))
    summary = {arm: summarize([pair[arm] for pair in results]) for arm in ARMS}
    write(
        test / "scores.json",
        dict(summary=summary, pairs=results, order=order, winner=digest(winner)),
    )
    print(summary, flush=True)


def series(batch, lane, arm, directory, enemy, *, flat=False):
    name = f"flat-{lane}" if flat else f"lane-{lane}"
    # A retry of one interrupted field can overlap a resumed batch. Never
    # summon two opponents in the same field, even for different arms.
    with (batch.parent / f"{name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        live(batch, name, arm, directory, enemy=enemy)
    report = validate(batch / "live" / f"{enemy}-{name}-{arm}", directory, enemy)
    if report.get("map_id", 0) != (37 if flat else 0):
        raise ValueError(f"Wrong map for {name}")
    first = report["rounds"][0]
    start = first["start"]
    if (
        start["power"],
        start["hp"],
        start["inventory_counts"].get("1645"),
        start["inventory_counts"].get("3927"),
    ) != (1938, 1110, 3, 2):
        raise ValueError(f"Unexpected starting resources in {name}")
    for row in report["rounds"]:
        if any(t["enemies"] > 1 for t in row.get("combat", {}).get("trace", [])):
            raise ValueError(f"Additional opponents in {name}")
        for phase in ("prepare", "recover"):
            if any(
                a.get("receipt", {}).get("reason") == "only_abovewater"
                for a in row.get(phase, {}).get("actions", [])
            ):
                raise ValueError(f"Underwater trial in {name}")
    source = (directory / PROGRAM).read_text()
    history = [session([], report)]
    commands = sum(len(compare_decisions(source, source, history, phase)) for phase in PHASES)
    last = report["rounds"][-1]
    end = last["prepare"]["end"]
    if "end" in last:
        end = last["end"]
    if "recover" in last:
        end = last["recover"]["end"]
    return dict(
        score(report),
        replayed=commands,
        lane=lane,
        enemy=enemy,
        site=report["site"],
        initial_drinks=3 - first["prepare"]["end"]["inventory_counts"].get("1645", 0),
        drinks=3 - end["inventory_counts"].get("1645", 0),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seed", type=int, default=217)
    parser.add_argument("--flat", action="store_true", help="Use empty terrain on map 37")
    args = parser.parse_args()
    require_isolation()
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(
            args.output,
            read(args.baseline / "Frost.json"),
            args.baseline / "baseline",
            args.seed,
            flat=args.flat,
        )

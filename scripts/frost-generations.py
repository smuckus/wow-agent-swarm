"""Run the preregistered paired experiment on an isolated realm, resumable between trials."""

import argparse
import time
from pathlib import Path

from wowswarm.evaluation.frost_trials import (
    digest,
    entry,
    paired,
    paths,
    promote,
    read,
    require_isolation,
    review,
    score,
    summarize,
    verify,
    write,
)


def initial(base):
    parent = base / "second" / "review"
    memory = []
    for label in ("third", "deltas"):
        root = base / label
        revision = root / "review"
        a, _ = verify(root, "parent", parent)
        b, _ = verify(root, "revision", revision)
        memory.append(
            entry(label, parent, revision, list(map(score, a)), list(map(score, b)), False)
        )
    return parent, paths(base / "deltas", "parent"), memory


def experiment(base, output):
    parent, history, memory = initial(base)
    original = parent
    for number in range(1, 11):
        root = output / f"g{number:02}"
        print(time.ctime(), "start", root.name, digest(parent)[:12], flush=True)

        def propose(root=root, parent=parent, history=history, number=number):
            for i in range(3):
                dest = root if i == 0 else root / f"attempt-{i + 1}"
                candidate = review(
                    dest, parent, history, memory, 27000 + number + 100 * i, output / "Frost.json"
                )
                if candidate is not None:
                    return candidate
            raise RuntimeError(f"No submission after three reviews in {root}")

        revision, before, after = paired(root, parent, propose, number)
        accepted = promote(before, after)
        result = entry(number, parent, revision, before, after, accepted)
        memory.append(result)
        write(root / "result.json", result)
        print(
            time.ctime(), "scored", number, result["before"], result["after"], accepted, flush=True
        )
        if accepted:
            parent = revision
        history = paths(root, "revision" if accepted else "parent")
    write(output / "selected.json", dict(program=digest(parent), trials=memory))
    root = output / "validation"
    _, before, after = paired(root, original, lambda: parent, 11)
    write(output / "validation.json", dict(original=summarize(before), selected=summarize(after)))
    print(time.ctime(), "validation", read(output / "validation.json"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "base", type=Path, help="Directory with second, third, and deltas experiments"
    )
    parser.add_argument("output", type=Path, help="Dedicated run directory containing Frost.json")
    args = parser.parse_args()
    require_isolation()
    experiment(args.base.resolve(), args.output.resolve())

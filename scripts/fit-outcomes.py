"""Build an optional frozen prior only from disposable trials and report held-out error."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from wowswarm.runtime.outcome_replay import compare, pack, unpack
from wowswarm.runtime.transitions import examples


def read(paths):
    for p in paths:
        with closing(sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] != 0x54524941:
                raise ValueError(f"{p.name} is not a disposable trial")
            yield from examples(db)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, nargs="+", required=True)
    parser.add_argument("--test", type=Path, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if any(a.samefile(b) for a in args.train for b in args.test):
        parser.error("Training and test records overlap")
    payload = pack(read(args.train))
    train = unpack(payload)
    metrics = compare(train, read(args.test), portable=True)
    if not metrics:
        parser.error("No held-out observations comparable to training examples")
    print(json.dumps(dict(training=len(train), held_out=metrics), indent=2))
    with args.output.open("x") as output:
        json.dump(payload, output)


if __name__ == "__main__":
    main()

"""Re-evaluate recorded foreground skills without loading any planner, skill code or client."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from wowswarm.runtime.skill_effects import STARTER_EFFECTS, Effect, measure


def replay(db, first, last, skills):
    query = """SELECT id, action, revision, args, before, details, status
             FROM transitions WHERE parent IS NULL AND action LIKE 'skill:%'
             AND id BETWEEN ? AND ? ORDER BY id"""
    for i, action, revision, args, before, details, status in db.execute(query, (first, last)):
        name = action.removeprefix("skill:")
        if skills and name not in skills:
            continue
        data = json.loads(details or "{}")
        contract = STARTER_EFFECTS.get(name, ())
        if "contract" in data:
            contract = tuple(Effect(**entry) for entry in data["contract"])
        start = json.loads(before)
        finish = data.get("after", {}) if status != "unknown" else {}
        observations = measure(contract, json.loads(args), start, finish, data.get("events", []))
        # Legacy traces retained a subset of receipts. Missing fields are
        # unknown. Never treat the historical planner's milestone as ground truth.
        if "contract" not in data:
            for row in observations:
                if (
                    row["kind"]
                    in {
                        "dialog",
                        "dialog_changed",
                        "read",
                        "tracking",
                        "looted",
                        "vendor",
                        "trainer",
                        "cast",
                        "trained",
                        "used",
                    }
                    and row["status"] == "unconfirmed"
                ):
                    row["status"] = "unknown"
        yield dict(
            id=i,
            skill=name,
            revision=revision,
            args=json.loads(args),
            status=status,
            effects=observations,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    parser.add_argument("--first", type=int, default=1)
    parser.add_argument("--last", type=int, default=2**63 - 1)
    parser.add_argument("--skill", action="append")
    args = parser.parse_args()
    with closing(sqlite3.connect(args.history.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for row in replay(db, args.first, args.last, args.skill):
            print(json.dumps(row))


if __name__ == "__main__":
    main()

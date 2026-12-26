"""Score recorded requests before revealing their result. Never execute a game action."""

import argparse
import json
import sqlite3
from collections import Counter, deque
from contextlib import closing
from pathlib import Path

from wowswarm.runtime.consequences import Horizon, context, effects
from wowswarm.runtime.prediction import Example, OutcomeModel
from wowswarm.runtime.transitions import Transitions


def replay(path, start, end):
    window = deque(maxlen=12)
    model = OutcomeModel()
    history = Horizon()
    counts = Counter()
    flags = Counter()
    scores = Counter()
    examples = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for ident, stamp, action, rev, args, state, inputs, labels, details in db.execute(
            """SELECT id,stamp,action,revision,args,before,inputs,labels,details FROM transitions
               WHERE parent IS NULL AND action LIKE 'skill:%' AND stamp<? ORDER BY id""",
            (end,),
        ):
            if not labels:
                window.clear()
                history.traces["skill"].clear()
                continue
            before = json.loads(state)
            req = json.loads(args)
            name = action.removeprefix("skill:")
            x = json.loads(inputs) | context(before, action, req)
            repeat = Transitions.repeat_counts(before, window)[
                name, rev, json.dumps(req, sort_keys=True)
            ]
            estimate = model.predict(action, x, rev)
            outcome = json.loads(labels)
            data = json.loads(details)
            after = data["after"]
            outcome.update(effects(before, after, data["events"]))
            if stamp >= start:
                counts[name] += 1
                if (
                    repeat >= 2
                    and before["character"]["alive"]
                    and not before["character"].get("in_combat")
                ):
                    flags[name] += 1
                    gained = any(
                        outcome.get(k)
                        for k in (
                            "work",
                            "xp",
                            "money",
                            "durability_gain",
                            "found",
                            "recovery",
                            "discovery",
                        )
                    )
                    scores["flag_with_gain"] += int(gained)
                    if len(examples) < 6:
                        examples.append(
                            dict(
                                id=ident,
                                action=name,
                                prior_returns=repeat,
                                expected_work=round(estimate.mean.get("work", 0), 3),
                                support=round(estimate.support.get("work", 0), 2),
                                observed_gain=gained,
                            )
                        )
                if estimate.support.get("work", 0) >= 1:
                    scores["n"] += 1
                    for k in ("work", "death"):
                        scores[k] += (estimate.mean.get(k, 0) - outcome.get(k, 0)) ** 2
            sample = Example(action, x, outcome, rev)
            model.learn(sample)
            history.observe("skill", before["journal_id"], ident, sample, before, after, stamp)
            window.appendleft((action, rev, args, state, json.dumps(outcome)))
    return dict(
        agent=path.parent.name,
        actions=counts,
        repeated=flags,
        observed_gains=scores["flag_with_gain"],
        supported=scores["n"],
        brier={k: round(scores[k] / scores["n"], 4) for k in ("work", "death")}
        if scores["n"]
        else {},
        examples=examples,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, nargs="+")
    parser.add_argument("--start", type=float, default=0)
    parser.add_argument("--end", type=float, default=float("inf"))
    args = parser.parse_args()
    for path in args.database:
        print(json.dumps(replay(path, args.start, args.end)), flush=True)

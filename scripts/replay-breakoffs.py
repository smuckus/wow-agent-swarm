"""Replay recorded fight decisions read-only, with only prior private evidence.

The comparison uses actual skill/child snapshots, not invented swing samples.
No assumption is made about outcomes on the unplayed branch.
"""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from wowswarm.evaluation.outcome_policy import PredictivePolicy
from wowswarm.evaluation.quest_skills import active_attackers
from wowswarm.evaluation.utility import Exchange
from wowswarm.runtime.consequences import effects
from wowswarm.runtime.prediction import Example, OutcomeModel, fraction, target_unit


def replay(db, start, end):
    model = OutcomeModel()
    policy = PredictivePolicy(SimpleNamespace(model=model, db=db), "active")
    previous = None
    for row, stamp, token, action, inputs, args, raw, labels, details, revision in db.execute(
        """SELECT id,stamp,token,action,inputs,args,before,labels,details,revision FROM transitions
           WHERE action IN ('skill:fight','skill:retreat') AND stamp<? AND labels IS NOT NULL
           ORDER BY stamp""",
        (end,),
    ):
        before, y, detail = json.loads(raw), json.loads(labels), json.loads(details)
        after = detail["after"]
        finish = stamp + y["seconds"]
        if finish > end:
            continue
        if action == "skill:fight":
            target = json.loads(args).get("target")
            exchange = Exchange()
            origin = stamp
            if previous:
                last, rev, started, switch = previous
                unit = target_unit(before, target)
                if (
                    unit
                    and last.current(before, [unit["guid"]], stamp)
                    and rev == revision
                    and before["character"].get("in_combat")
                ):
                    exchange = last
                    origin = started
                else:
                    previous = None
            checks = 0
            switch = previous[3] if previous else None
            previous = None
            checkpoints = [(stamp, before)]
            for when, state, duration, child in db.execute(
                """SELECT stamp,before,json_extract(labels,'$.seconds'),
                   json_extract(details,'$.after')
                   FROM transitions WHERE parent=? AND stamp<=? ORDER BY stamp""",
                (token, finish),
            ):
                checkpoints.append((when, json.loads(state)))
                if child and duration is not None and when + duration <= finish:
                    checkpoints.append((when + duration, json.loads(child)))
            checkpoints.sort(key=lambda x: x[0])
            checkpoints.append((finish, after))
            for when, snapshot in checkpoints:
                unit = target_unit(snapshot, target)
                if (
                    not snapshot["character"].get("alive")
                    or not unit
                    or unit not in active_attackers(snapshot)
                ):
                    continue
                checks += 1
                observations = exchange.observe(snapshot, unit["guid"], when)
                leave, options = policy.continuation(
                    snapshot, unit["guid"], "balanced", observations, None
                )
                if leave and not switch:
                    switch = dict(
                        at=round(when - origin, 1),
                        hp=fraction(snapshot["character"], "health"),
                        enemy=fraction(unit, "health"),
                        attackers=len(active_attackers(snapshot)),
                        risk=round(options[0]["projected_risk"], 3),
                    )
            if detail.get("reason") == "fight timed out" and after["character"].get("in_combat"):
                previous = (exchange, revision, origin, switch)
                y["censored"] = 1
            if switch:
                switch["lead"] = round(finish - origin - switch["at"], 1)
            # Classify *after* the decision. Never feed future receipts or
            # observed end state back into an earlier checkpoint.
            group = (
                "death"
                if y["death"]
                else "breakoff"
                if detail["reason"] == "Risk changed during combat. Break contact."
                else "gain"
                if y["xp"] or y["work"]
                else "other"
            )
            yield dict(
                row=row,
                started=int(origin - start),
                age=int(stamp - start),
                group=group,
                checks=checks,
                decision="retreat" if switch else "continue" if checks else "missing",
                switch=switch,
                final_hp=fraction(after["character"], "health"),
            )
        else:
            previous = None
        # Combat skills execute serially. Old traces have no clock-sampled
        # labels. Use direct outcomes only, never post-action followups.
        y.update(effects(before, after, detail["events"]))
        model.learn(Example(action, json.loads(inputs), y))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--seconds", type=int, required=True)
    args = parser.parse_args()
    root = args.run.resolve()
    start = json.loads((root / "window.json").read_text())["start"]
    counts = Counter()
    for agent in json.loads((root / "roster.json").read_text()):
        path = root / agent["name"] / "transitions.sqlite"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for result in replay(db, start, start + args.seconds):
                counts[result["group"], result["decision"]] += 1
                print(json.dumps(dict(agent=agent["name"], **result)))
    print(json.dumps({"counts": {"/".join(k): v for k, v in counts.items()}}))


if __name__ == "__main__":
    main()

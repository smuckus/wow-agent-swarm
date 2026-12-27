"""Agent-side preferences over consequences predicted by the private model."""

from __future__ import annotations

import json
import math
import random
import time
from dataclasses import asdict

from wowswarm.runtime.prediction import features


def _harm(est):
    return (
        2.4 * est.adjusted("death")
        + 1.5 * est.adjusted("delayed_death")
        + 0.35 * est.adjusted("interrupted")
    )


def _work(est):
    return (
        0.25 * est.adjusted("credit")
        + 0.35 * est.adjusted("work")
        + 0.25 * est.adjusted("delayed_credit")
        + 0.2 * est.adjusted("completed", 0.5)
        - 0.15 * min(1, est.adjusted("seconds") / 45)
    )


class PredictivePolicy:
    def __init__(self, history, mode, *, rng=None):
        if mode not in ("shadow", "active"):
            raise ValueError("Invalid predictive mode")
        self.history = history
        self.mode = mode
        self.rng = rng or random.Random()
        self.last = {}
        self.choices, self.changed = history.db.execute(
            "SELECT count(*),coalesce(sum(reference!=chosen),0) FROM decisions"
        ).fetchone()

    def summary(self):
        return dict(
            mode=self.mode,
            examples=self.history.total,
            decisions=self.choices,
            changed=self.changed,
            **self.last,
        )

    def _choose(self, scope, options, *, explore=False):
        # First entry is always the unmodified controller choice. Explore only
        # alternatives close in predicted utility, regardless of raw state.
        best = max(options, key=lambda x: x["value"])
        pool = [o for o in options if best["value"] - o["value"] <= 0.09]
        sampled = False
        if explore and len(pool) > 1 and self.rng.random() < 0.12:
            best = self.rng.choices(pool, weights=[1 / math.sqrt(1 + o["support"]) for o in pool])[
                0
            ]
            sampled = True
        reference = options[0]["name"]
        pick = best if self.mode == "active" else options[0]
        chosen = pick["name"]
        details = dict(
            mode=self.mode,
            proposal=best["name"],
            exploration=sampled,
            alternatives=options,
        )
        key = self.history.db.execute(
            "INSERT INTO decisions(stamp,scope,reference,chosen,details) VALUES(?,?,?,?,?)",
            (time.time(), scope, reference, chosen, json.dumps(details, default=str)),
        ).lastrowid
        self.choices += 1
        self.changed += int(reference != chosen)
        self.last = dict(
            scope=scope,
            reference=reference,
            chosen=chosen,
            support=round(pick["support"], 2),
            explored=sampled,
        )
        self.history.staged = None
        if pick["action"]:
            self.history.staged = (
                pick["action"],
                pick["bind"],
                pick["inputs"],
                key,
                time.monotonic(),
            )
        return pick

    def _option(self, action, bind, x, est, value, name, **kwargs):
        return dict(
            name=name,
            action=action,
            bind=bind,
            inputs=x,
            prediction=asdict(est),
            support=max(est.support.values(), default=0),
            value=value,
            **kwargs,
        )

    def recovery(self, snapshot, available):
        """Let the planner break ties, including a completely unseen opening."""
        x = features(snapshot)
        options = []
        for name in available:
            action = "skill:" + name
            est = self.history.model.predict(action, x)
            value = (
                est.adjusted("recovery", 0.5)
                - _harm(est)
                - est.adjusted("horizon_death")
                + 0.35 * est.adjusted("horizon_gain")
                - 0.15 * min(1, est.adjusted("seconds") / 90)
            )
            options.append(self._option(action, None, x, est, value, name))
        if self.mode != "active" or len({o["value"] for o in options}) < 2:
            return None
        return self._choose("recovery", options)["name"]

    def reclaim_value(self, snapshot, point):
        char = snapshot["character"]
        projected = dict(
            snapshot, character=dict(char, position=dict(zip("xyz", point, strict=True)))
        )
        est = self.history.model.predict(
            "action:reclaim_corpse", features(projected), location=(char["map_id"], *point)
        )
        return est.adjusted("recovery", 0.5) - _harm(est)

    def defense(self, snapshot, targets, starter, *, dispatch=True, stance="balanced"):
        # The planner's standing preference breaks cold ties. Re-evaluating
        # a running skill must never stage a dispatch or write a training row.
        options = []
        bindings = [*targets, None] if starter == "fight" else [None, *targets]
        for bind in bindings:
            name = "fight" if bind is not None else "retreat"
            x = features(snapshot, target=bind)
            key = "skill:" + name
            est = self.history.model.predict(key, x)
            value = (
                _work(est)
                - _harm(est) * (1 if stance == "balanced" else 1.5)
                + 0.5 * est.adjusted("cleared", 0.5)
                + 0.4 * est.adjusted("health", x.get("health_fraction", 0.5))
            )
            label = name if bind is None or bind == targets[0] else f"fight@{bind}"
            options.append(self._option(key, bind, x, est, value, label))
        if dispatch:
            pick = self._choose("defense", options)
        else:
            pick = max(options, key=lambda o: o["value"]) if self.mode == "active" else options[0]
        return ("fight", pick["bind"]) if pick["bind"] else ("retreat", targets[0])

    def approach(self, snapshot, action, target, stance):
        # Returning to the planner is a reservation value, never a fabricated
        # successful transition. Rejections cannot reinforce themselves.
        _, proceed = self._pull_estimate(snapshot, action, target, stance)
        defer = dict(name="defer", action=None, support=proceed["support"], value=0)
        if self._choose("approach", [proceed, defer])["name"] == "defer":
            return "Similar attempts predict high risk of interruption or death. Reassess"
        return None

    def avoid(self, snapshot, action, target, stance):
        return (
            self.mode == "active" and self._pull_estimate(snapshot, action, target, stance)[0] < 0
        )

    def _pull_estimate(self, snapshot, action, target, stance):
        key = "skill:" + action
        x = features(snapshot, target=target)
        est = self.history.model.predict(key, x)
        value = _work(est) - _harm(est) + (0.20 if stance == "cautious" else 0.36)
        return value, self._option(key, target, x, est, value, "proceed")

    def routes(self, scope, snapshot, candidates):
        # candidates are validated routes in reference order, retaining the
        # reference benefit (terrain coverage or escape) as an input to value.
        options = []
        char = snapshot["character"]
        for point, path, base, coverage in candidates:
            loc = (char["map_id"], *point)
            x = features(snapshot, route=path, coverage=coverage)
            est = self.history.model.predict("action:move_to", x, location=loc, route=path)
            value = (
                base
                - _harm(est)
                - 0.9 * est.adjusted("contact")
                + 0.18 * est.adjusted("arrived", 0.5)
                - 0.1 * min(1, est.adjusted("seconds") / 30)
            )
            if scope == "escape":
                value += 0.85 * est.adjusted("cleared", 0.5) + 0.35 * est.adjusted("health", 0.5)
            else:
                value += 0.25 * est.adjusted("discovery") + 0.4 * est.adjusted("found")
                # Continuations come from this agent's previous decisions.
                # Movement through a dead end can arrive without gaining ground.
                value += 0.32 * est.adjusted("horizon_gain")
                value -= 0.65 * est.adjusted("horizon_death")
                if est.support.get("horizon_yards", 0):
                    value += 0.10 * min(1, est.adjusted("horizon_yards") / 80)
            options.append(
                self._option(
                    "action:move_to",
                    loc,
                    x,
                    est,
                    value,
                    " / ".join(f"{a:.1f}" for a in point),
                    route=path,
                    base=base,
                )
            )
        return self._choose(scope, options, explore=scope == "search")["bind"][1:]

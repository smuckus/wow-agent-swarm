"""Agent-side preferences over consequences predicted by the private model."""

from __future__ import annotations

import json
import math
import random
import time
from dataclasses import asdict

from wowswarm.runtime.prediction import features

from .utility import projected_risk, uncertainty
from .utility import value as utility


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
        sampled = False
        if explore and len(options) > 1 and self.rng.random() < 0.12:
            # Bounded Gaussian posterior draws, once per dispatch, never per tick.
            for o in options:
                sigma = o["uncertainty"]
                o["draw"] = o["value"] + sigma * max(-1, min(1, self.rng.gauss(0, 1)))
            best = max(options, key=lambda o: o["draw"])
            sampled = True
        elif (
            scope == "defense"
            and best["action"] != options[0]["action"]
            and not any(o.get("projected_risk") for o in options)
            and best["value"] - options[0]["value"]
            <= math.hypot(best["uncertainty"], options[0]["uncertainty"])
        ):
            # Tiny differences alone cannot override the standing preference.
            best = options[0]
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
            uncertainty=uncertainty(est),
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
            value = utility(est)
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
        return utility(est)

    def _defenses(self, snapshot, targets, starter, stance, exchange, exit_known):
        options = []
        bindings = [*targets, None] if starter == "fight" else [None, *targets]
        for bind in bindings:
            name = "fight" if bind is not None else "retreat"
            x = features(snapshot, target=bind or targets[0])
            if exit_known is not None:
                x["exit_known"] = int(exit_known)
            if exchange and bind in (None, targets[0]):
                x.update({k: v for k, v in exchange.items() if k != "span"})
            key = "skill:" + name
            est = self.history.model.predict(key, x)
            value = utility(est, stance)
            risk = projected_risk(x, exchange.get("span", 0)) if bind and exchange else 0
            # Only charge incremental risk beyond losses already in the history.
            value -= 2.4 * max(0, risk - est.adjusted("death"))
            label = name if bind is None or bind == targets[0] else f"fight@{bind}"
            options.append(self._option(key, bind, x, est, value, label, projected_risk=risk))
        return options

    def continuation(self, snapshot, target, stance, exchange, exit_known):
        """Switch only on evidence beyond uncertainty. No draws or staged dispatch."""
        options = self._defenses(snapshot, [target], "fight", stance, exchange, exit_known)
        stay, leave = options
        margin = math.hypot(stay["uncertainty"], leave["uncertainty"])
        return self.mode == "active" and leave["value"] - stay["value"] > margin, options

    def defense(
        self,
        snapshot,
        targets,
        starter,
        *,
        dispatch=True,
        stance="balanced",
        exchange=None,
        exit_known=None,
    ):
        options = self._defenses(snapshot, targets, starter, stance, exchange, exit_known)
        if dispatch:
            pick = self._choose(
                "defense",
                options,
                explore=bool(any(o["support"] for o in options)) and not exchange,
            )
        else:
            pick = max(options, key=lambda o: o["value"]) if self.mode == "active" else options[0]
        return ("fight", pick["bind"]) if pick["bind"] else ("retreat", targets[0])

    def approach(self, snapshot, action, target, stance):
        # Returning to the planner is a reservation value, never a fabricated
        # successful transition. Rejections cannot reinforce themselves.
        _, proceed = self._pull_estimate(snapshot, action, target, stance)
        defer = dict(name="defer", action=None, support=proceed["support"], value=0)
        if self._choose("approach", [proceed, defer])["name"] == "defer":
            return "Similar attempts predict poor returns or survival. Reassess"
        return None

    def avoid(self, snapshot, action, target, stance):
        return (
            self.mode == "active" and self._pull_estimate(snapshot, action, target, stance)[0] < 0
        )

    def _pull_estimate(self, snapshot, action, target, stance):
        key = "skill:" + action
        x = features(snapshot, target=target)
        # An unobserved target carries no evidence about this particular pull.
        est = self.history.model.predict(key, x)
        value = (utility(est, stance) if x.get("target_visible") else 0) + (
            0.20 if stance == "cautious" else 0.36
        )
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
            value = base + utility(est)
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

"""Agent-side preferences over consequences predicted by the private model."""

from __future__ import annotations

import json
import math
import random
import time
from dataclasses import asdict

from wowswarm.runtime.commitment import forecast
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
        best = (
            self._preferred(options)
            if scope == "approach"
            else max(options, key=lambda x: x["value"])
        )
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
            value = utility(est, stance, reserve=bind is None)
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

    def _approaches(self, snapshot, action, target, stance, *, inputs=None):
        key = "skill:" + action
        x = inputs or features(snapshot, target=target)
        est = forecast(self.history.model, snapshot, target, x, key)
        proceed = self._option(key, target, x, est, utility(est, stance, reserve=True), "proceed")
        # Declining is a return to the planner, not an executed skill.
        options = [proceed, dict(name="defer", action=None, support=0, value=0, uncertainty=0)]
        if not x.get("target_visible"):
            proceed["value"] = 0
            return options
        if not x["combat"] and x.get("health_fraction", 1) < 1:
            state = features(snapshot)
            recovery = self.history.model.predict("skill:rest", state)
            if recovery.mean:
                options.append(
                    self._option(None, None, state, recovery, utility(recovery, stance), "rest")
                )
        return options

    @staticmethod
    def _preferred(options):
        proceed = options[0]
        best = max(options, key=lambda o: o["value"])
        # As for continuation, require evidence beyond sampling noise to
        # override the requested action. Don't assign a bonus to pulling.
        margin = math.hypot(best["uncertainty"], proceed["uncertainty"])
        return best if best["value"] - proceed["value"] > margin else proceed

    def approach(self, snapshot, action, target, stance):
        options = self._approaches(snapshot, action, target, stance)
        chosen = self._choose("approach", options)["name"]
        if chosen == "rest":
            return "Resting first has better predicted outcomes. Reassess before pulling."
        if chosen == "defer":
            return "Similar attempts predict poor returns or survival. Reassess"
        return None

    def avoid(self, snapshot, action, target, stance):
        if self.mode != "active":
            return False
        options = self._approaches(snapshot, action, target, stance)
        return self._preferred(options)["name"] != "proceed"

    def exposed(self, snapshot, target, stance):
        """Incidental exposure has no intended kill. Compare observed contacts
        only. No learned evidence means no change to the planned route."""
        if self.mode != "active":
            return False
        x = features(snapshot, target=target)
        est = forecast(self.history.model, snapshot, target, x, fallback=None)
        return utility(est, stance, reserve=True) < -uncertainty(est)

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

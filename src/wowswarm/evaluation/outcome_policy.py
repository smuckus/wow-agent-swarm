"""Agent-side preferences over consequences predicted by the private model."""

from __future__ import annotations

import json
import random
import time
from dataclasses import asdict

from wowswarm.runtime.commitment import forecast
from wowswarm.runtime.prediction import features
from wowswarm.runtime.route_risk import route_exposures

from . import starter_tactics
from .starter_tactics import uncertainty
from .starter_tactics import value as utility
from .utility import projected_risk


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
        retired, changed = getattr(history, "retired_choices", (0, 0))
        self.choices += retired
        self.changed += changed

    def summary(self):
        return dict(
            mode=self.mode,
            examples=self.history.total,
            decisions=self.choices,
            changed=self.changed,
            **self.last,
        )

    def _choose(self, scope, options, *, explore=False):
        best, sampled = starter_tactics.select(scope, options, self.rng, explore=explore)
        return self._record(scope, options, best, sampled)

    def commit_breakoff(self, options):
        self._record("continuation", options, options[1], False)

    def _record(self, scope, options, best, sampled):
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
        starter_tactics.score("recovery", snapshot, options)
        if self.mode != "active" or len({o["value"] for o in options}) < 2:
            return None
        return self._choose("recovery", options)["name"]

    def reclaim_value(self, snapshot, point):
        char = snapshot["character"]
        projected = dict(
            snapshot, character=dict(char, position=dict(zip("xyz", point, strict=True)))
        )
        x = features(projected)
        est = self.history.model.predict(
            "action:reclaim_corpse", x, location=(char["map_id"], *point)
        )
        option = self._option("action:reclaim_corpse", point, x, est, utility(est), "reclaim")
        starter_tactics.score("reclaim", snapshot, [option])
        return option["value"]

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
            risk = projected_risk(x, exchange.get("span", 0)) if bind and exchange else 0
            value = starter_tactics.contact_value(est, stance, risk, fleeing=bind is None)
            label = name if bind is None or bind == targets[0] else f"fight@{bind}"
            options.append(self._option(key, bind, x, est, value, label, projected_risk=risk))
        return options

    def continuation(self, snapshot, target, stance, exchange, exit_known):
        """Switch only on evidence beyond uncertainty. No draws or staged dispatch."""
        options = self._defenses(snapshot, [target], "fight", stance, exchange, exit_known)
        starter_tactics.score("continuation", snapshot, options)
        return self.mode == "active" and starter_tactics.preferred(options) is options[1], options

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
        starter_tactics.score("defense", snapshot, options)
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
        starter_tactics.score("approach", snapshot, options)
        return options

    _preferred = staticmethod(starter_tactics.preferred)

    def approach(self, snapshot, action, target, stance):
        options = self._approaches(snapshot, action, target, stance)
        chosen = self._choose("approach", options)["name"]
        if chosen == "rest":
            return "Resting first has better predicted outcomes. Reassess before pulling."
        if chosen == "defer":
            return "Similar attempts predict poor returns or survival. Reassess"
        return None

    def preview_approach(self, snapshot, action, target, stance):
        options = self._approaches(snapshot, action, target, stance)
        return self._preferred(options)["name"]

    def avoid(self, snapshot, action, target, stance):
        if self.mode != "active":
            return False
        return self.preview_approach(snapshot, action, target, stance) != "proceed"

    def route_exposure(self, snapshot, path, stance="balanced", intended=None):
        """Opportunity cost of incidental fights, in the same units as other work.

        Contact forecasts already include other attackers. Use the largest loss
        along the path rather than charging a pack's entire cost for every mob.
        """
        cost = 0.0
        threats = []
        for unit in route_exposures(snapshot, path):
            guid = unit["guid"]
            if guid == intended:
                continue
            threats.append(guid)
            cost = max(cost, self.incidental_cost(snapshot, guid, stance))
        return dict(cost=cost, threats=threats)

    def incidental_cost(self, snapshot, guid, stance):
        x = features(snapshot, target=guid)
        est = forecast(self.history.model, snapshot, guid, x, fallback=None)
        proceed = self._option(None, guid, x, est, utility(est, stance, reserve=True), "proceed")
        defer = dict(name="defer", value=0, uncertainty=0)
        starter_tactics.score("exposure", snapshot, [proceed, defer])
        # The forecast already accounts for sparse evidence. A second
        # uncertainty allowance would turn a predicted loss into a free route.
        return max(0.0, defer["value"] - proceed["value"])

    def routes(self, scope, snapshot, candidates, *, search_features=None):
        # candidates are validated routes in reference order, retaining the
        # reference benefit (terrain coverage or escape) as an input to value.
        options = []
        char = snapshot["character"]
        for point, path, base, coverage in candidates:
            loc = (char["map_id"], *point)
            x = features(snapshot, route=path, coverage=coverage)
            if search_features:
                x.update(search_features[point])
            est = self.history.model.predict("action:move_to", x, location=loc, route=path)
            value = base + utility(est)
            if scope == "search":
                value -= self.route_exposure(snapshot, path)["cost"]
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
        starter_tactics.score(scope, snapshot, options)
        return self._choose(scope, options, explore=scope == "search")["bind"][1:]

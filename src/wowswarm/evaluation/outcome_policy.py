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
        + 0.35 * est.adjusted("proof")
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
        # viable alternatives close in value during low-risk searches.
        best = max(options, key=lambda x: x["value"])
        pool = [o for o in options if best["value"] - o["value"] <= 0.09 and o.get("safe")]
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
            intention=self.history.intention(),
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

    def emergency_return(self, snapshot, deaths):
        """Escape a recurring death site when a return home is actually possible."""
        home = snapshot.get("home_travel") or {}
        destination = home.get("destination") or {}
        corpse = snapshot.get("corpse") or {}
        if (
            not snapshot["character"].get("ghost")
            or home.get("cooldown_ms") != 0
            or not destination.get("position")
            or corpse.get("result") != "found"
            or corpse.get("map") != snapshot["character"].get("map_id")
        ):
            return False

        def nearby(p):
            return math.hypot(corpse["x"] - p["x"], corpse["y"] - p["y"]) <= 100

        if destination.get("map_id") == corpse["map"] and nearby(destination["position"]):
            return False
        losses = sum(d["map"] == corpse["map"] and nearby(d) for d in deaths)
        if losses < 3:
            return False
        # A planner round-trip after resurrection can exceed an entire life.
        # Compare against the actual default reclaim risk. A neutral
        # fallback would make repeated lethal reclaims look harmless.
        x = features(snapshot, intention=self.history.intention())
        action = "skill:recover_and_hearth"
        est = self.history.model.predict(action, x)
        ordinary = self.history.model.predict("skill:recover_corpse", x)
        value = min(1, losses / 4) - _harm(est) - 0.5 * (1 - est.adjusted("completed", 1))
        pick = self._choose(
            "recovery",
            [
                self._option(None, None, x, ordinary, -_harm(ordinary), "standard_recovery"),
                self._option(
                    action, None, x, est, value, "recover_and_hearth", nearby_deaths=losses
                ),
            ],
        )
        return bool(pick["action"])

    def defense(self, snapshot, target, starter):
        options = []
        for name in (starter, "fight" if starter == "retreat" else "retreat"):
            bind = target if name == "fight" else None
            x = features(snapshot, target=bind, intention=self.history.intention())
            key = "skill:" + name
            est = self.history.model.predict(key, x)
            value = (
                _work(est)
                - _harm(est)
                + 0.5 * est.adjusted("cleared", 0.5)
                + 0.4 * est.adjusted("health", x.get("health_fraction", 0.5))
            )
            if name == starter:
                value += 0.16
            options.append(self._option(key, bind, x, est, value, name))
        return self._choose("defense", options)["name"]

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
        x = features(snapshot, target=target, intention=self.history.intention())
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
            x = features(
                snapshot, route=path, coverage=coverage, intention=self.history.intention()
            )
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
            safe = (
                x.get("health_fraction", 0) > 0.8
                and not x["combat"]
                and x["pull_pressure"] < 0.12
                and not x["attackers"]
                and _harm(est) < 0.12
            )
            options.append(
                self._option(
                    "action:move_to",
                    loc,
                    x,
                    est,
                    value,
                    " / ".join(f"{a:.1f}" for a in point),
                    safe=safe,
                    route=path,
                    base=base,
                )
            )
        return self._choose(scope, options, explore=scope == "search")["bind"][1:]

    def forecast(self, snapshot, action, args):
        target = args.get("target")
        x = features(snapshot, target=target, intention=self.history.intention())
        est = self.history.model.predict("skill:" + action, x)
        if est.support.get("seconds", 0) < 0.4:
            return None
        return {
            k: round(est.mean[k], 2)
            for k in ("seconds", "proof", "interrupted", "death", "completed")
            if est.support.get(k, 0) >= 0.4
        } | {"weight": round(est.support["seconds"], 1)}

"""Standing agent tactics. Only the strategic planner picks objectives."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from contextlib import contextmanager

from wowswarm.client.client import guard_route
from wowswarm.client.factions import combat_target_blocker
from wowswarm.runtime.encounters import EncounterContext, EncounterLearning

from .quest_skills import RADIUS, active_attackers, combat_target, coordinates, retreat_points

POLICIES = ("balanced", "cautious", "avoid_combat")
_BREATH_ESCAPE_SECONDS = 15
_RECENT_DROWNING_SECONDS = 3


def _fraction(unit, key):
    maximum = unit.get("max_" + key)
    if maximum and unit.get(key) is not None:
        return unit[key] / maximum
    return None


def _water_emergency(snapshot):
    if not (snapshot.get("character") or {}).get("alive"):
        return None
    breath = snapshot.get("breath")
    if breath is not None:
        remaining = breath.get("seconds_to_empty")
        if remaining is not None and remaining <= _BREATH_ESCAPE_SECONDS:
            return f"Breath will run out in {remaining:g} seconds"
        return None
    damage = snapshot.get("environmental_damage")
    if (
        damage
        and damage["damage_type"] == "drowning"
        and damage["damage"] > 0
        and damage["age_seconds"] <= _RECENT_DROWNING_SECONDS
    ):
        return "The server reported drowning damage"
    return None


def _distance(point, segment):
    start, end = segment
    delta = [b - a for a, b in zip(start, end, strict=True)]
    square = sum(d * d for d in delta)
    where = sum((p - a) * d for p, a, d in zip(point, start, delta, strict=True))
    t = min(1, max(0, where / square)) if square else 0
    return math.dist(point, [a + t * d for a, d in zip(start, delta, strict=True)])


def _hostiles(snapshot):
    return [
        u
        for u in snapshot.get("nearby", ())
        if u.get("alive")
        and u.get("type") == "creature"
        and u.get("position")
        and u.get("static_faction_reaction") == "hostile"
        and not combat_target_blocker(u)
    ]


def _exposures(snapshot, route):
    """Conservative proximity estimate from visible units, never a server aggro oracle."""
    level = snapshot["character"].get("level") or 1
    segments = list(zip(route[:-1], route[1:], strict=True))
    exposed = []
    for unit in _hostiles(snapshot):
        pos = coordinates(unit["position"])
        # Don't block a way out of an existing hazard.
        radius = (
            30 if unit.get("skull") else min(30, max(8, 20 + (unit.get("level") or level) - level))
        )
        if any(
            _distance(pos, edge) < min(radius, math.dist(pos, route[0]) - 0.1) for edge in segments
        ):
            exposed.append(unit)
    return exposed


class SurvivalPolicy:
    """A replaceable baseline. Only feasible alternatives participate in learning."""

    def __init__(self, player, history: EncounterLearning, publish, policy="balanced"):
        self.player = player
        self.history = history
        self.publish = publish
        self.trials = None
        self.policy = policy if policy in POLICIES else "balanced"
        self.last = {}
        self.safe = deque(maxlen=24)
        self._last_map = None
        self._route_view = {}
        self._fallback_until = 0.0
        self._deferred_targets: set[str] = set()
        self.pull_forecasts = {}
        self._local_cooldown = 0.0
        self._water_retry_at = 0.0

    def remember(self, snapshot):
        char = snapshot.get("character") or {}
        if self._last_map != char.get("map_id") or not char.get("alive"):
            self.safe.clear()
            self._last_map = char.get("map_id")
        if (
            not char.get("alive")
            or not char.get("position")
            or char.get("in_combat")
            or snapshot.get("breath")
            or _water_emergency(snapshot)
        ):
            return
        here = coordinates(char["position"])
        if any(math.dist(here, coordinates(u["position"])) < 24 for u in _hostiles(snapshot)):
            return
        if not self.safe or math.dist(here, self.safe[-1][1]) >= 6:
            self.safe.append((time.monotonic(), here))

    def observations(self, snapshot):
        if not (snapshot.get("character") or {}).get("alive"):
            return {"stance": self.policy}
        return {
            "stance": self.policy,
            "recent_safe_positions": [
                dict(zip("xyz", p, strict=True)) for p in self.exits(snapshot)[-5:]
            ],
            "route": dict(self._route_view),
        }

    def exits(self, snapshot):
        char = snapshot["character"]
        if char.get("map_id") != self._last_map or not char.get("position"):
            return []
        here = coordinates(char["position"])
        return [
            p
            for stamp, p in self.safe
            if 10 <= math.dist(here, p) <= 45 and time.monotonic() - stamp < 120
        ]

    def retreat_points(self, snapshot, options):
        here = coordinates(snapshot["character"]["position"])
        known = self.exits(snapshot)
        enemies = [
            coordinates(u["position"]) for u in active_attackers(snapshot) if u.get("position")
        ]

        def rank(point):
            nearest = min((math.dist(p, point) for p in enemies), default=0)
            return (
                len(_exposures(snapshot, [here, point])),
                -(nearest + (12 if point in known else 0)),
            )

        return sorted(known + options, key=rank)

    def _context(self, snapshot, phase, threats):
        char = snapshot["character"]
        levels = [u["level"] for u in threats if u.get("level")]
        return EncounterContext(
            phase,
            len(threats),
            max(levels) - char["level"] if levels and char.get("level") else None,
            _fraction(char, "health"),
            _fraction(char, char.get("power_type") or "mana"),
            "traversed" if self.exits(snapshot) else "unknown",
        )

    def _record(self, context, tactic, reason, *, target=None, route=None):
        basis = self.history.choose(context, tactic, target=target, route=route)
        if basis is None:
            return
        row = dict(
            phase=context.phase,
            tactic=tactic,
            basis=basis,
            reason=reason,
            target=target,
            threat_count=context.threat_count,
            level_delta=context.level_delta,
            exit_kind=context.exit_kind,
        )
        if row != self.last:
            self.last = row
            self.publish("tactic", **row)

    def _must_escape(self, context):
        return (
            self.policy == "avoid_combat"
            or context.threat_count > 1
            or (context.level_delta or 0) >= 2
            or (context.health_fraction is not None and context.health_fraction < 0.30)
        )

    def contact(self, snapshot, *, allow_exploration=True):
        char = snapshot.get("character") or {}
        attackers = active_attackers(snapshot)
        if not attackers or not char.get("alive"):
            return None
        ctx = self._context(snapshot, "contact", attackers)
        threshold = 0.60 if self.policy == "cautious" else 0.40
        emergency = self._must_escape(ctx)
        prefer_escape = emergency or (
            ctx.health_fraction is not None and ctx.health_fraction <= threshold
        )
        options = ["retreat"] if emergency else ["fight", "retreat"]
        default = "retreat" if prefer_escape else "fight"
        fallback = time.monotonic() < self._fallback_until
        if fallback:
            default = "retreat"
            options = [default]
        target = min(attackers, key=lambda u: u.get("distance", 999))["guid"]
        exits = ()
        if (
            self.history.models
            and self.history.use_experience
            and len(options) > 1
            and char.get("position")
            and not self.history.opening("contact")
        ):
            exits = self.retreat_points(snapshot, retreat_points(char["position"], attackers))

        def can_escape():
            if not char.get("position"):
                return False
            start = coordinates(char["position"])
            return any(
                not _exposures(snapshot, (start, point))
                for point in self.exits(snapshot) + retreat_points(char["position"], attackers)
            )

        tactic = self.history.recommend(
            ctx,
            options,
            default,
            can_escape=can_escape,
            forced_reason="failed_fight" if fallback else "forced_safety",
            allow_exploration=allow_exploration,
            snapshot=snapshot,
            target=target,
            exits=exits,
        )
        return tactic, ctx, target

    def disengage(self, snapshot, event=None):
        decision = self.contact(snapshot, allow_exploration=False)
        if decision is None:
            return False
        tactic, ctx, target = decision
        if tactic == "retreat":
            opening = self.history.opening("contact")
            if opening and opening["tactic"] == "fight" and not opening.get("superseded"):
                # Stop attribution at the interrupt, before the next dispatch.
                reason = "Break off the active fight"
                if opening.get("early_retreat"):
                    estimate = opening["reassessments"][-1]
                    reason = f"Projected {estimate['projected_health_left']:.0%} HP at finish"
                self._record(ctx, tactic, reason, target=target)
            return True
        if not self.history.opening("contact") or self.last.get("target") != target:
            self._record(ctx, tactic, "Continue the active fight", target=target)
        return False

    def _unsafe_approach(self, ctx):
        return self._must_escape(ctx) or (
            ctx.health_fraction is not None
            and ctx.health_fraction < (0.75 if self.policy == "cautious" else 0.50)
        )

    def _forecast(self, snapshot, threats):
        if self.history.models and self.history.use_experience and len(threats) == 1:
            ctx = self._context(snapshot, "contact", threats)
            return self.history.models.pull(ctx, snapshot, threats[0]["guid"])
        return None

    def _approach(self, snapshot, threats, target, route):
        ctx = self._context(snapshot, "approach", threats)
        too_risky = self._unsafe_approach(ctx)
        forecast = self._forecast(snapshot, threats)
        tactic = self.history.recommend(
            ctx,
            ["defer"] if too_risky else ["proceed", "defer"],
            "defer" if too_risky else "proceed",
            exposure={**forecast, "opponent": threats[0]["guid"]} if forecast else None,
        )
        names = ", ".join(
            f"{u.get('name') or 'unknown'} L{u.get('level') or '?'}" for u in threats[:3]
        )
        reason = f"{tactic.capitalize()} near {names} at current health"
        if not too_risky and forecast and forecast["avoid"]:
            reason += " (repeated unsafe exchanges with this enemy at similar strength)"
        self._record(ctx, tactic, reason, target=target, route=route)
        return reason if tactic == "defer" else None

    def check_target(self, snapshot, action, args):
        if (
            action not in ("fight", "engage")
            or not args.get("target")
            or active_attackers(snapshot)
        ):
            return None
        target = combat_target(snapshot, args["target"])
        if target is None or not target.get("position"):
            return None
        threats = self._target_threats(snapshot, target)
        reason = self._approach(snapshot, threats, target["guid"], None)
        if reason:
            self._deferred_targets.add(target["guid"])
        return reason

    def deferred_targets(self, snapshot):
        """Compare before planning and re-evaluate at dispatch. Never block defense."""
        self.pull_forecasts = {}
        if active_attackers(snapshot) or not snapshot["character"].get("alive"):
            self._deferred_targets.clear()
            return frozenset()
        self._deferred_targets = {
            u["guid"]
            for u in snapshot["nearby"]
            if u["guid"] in self._deferred_targets
            and u.get("alive")
            and u.get("position")
            and self._unsafe_approach(
                self._context(snapshot, "approach", self._target_threats(snapshot, u))
            )
        }
        if self.history.models and self.history.use_experience:
            forecasts = {}
            for unit in snapshot.get("nearby", ()):
                if (
                    unit.get("type") != "creature"
                    or not unit.get("alive")
                    or not unit.get("position")
                    or combat_target_blocker(unit)
                ):
                    continue
                guid = unit["guid"]
                # Isolate the prospective opponent. Pack size and low health
                # still have their own, unconditional dispatch guards.
                key = tuple(unit.get(k) for k in ("entry", "name", "level", "health", "max_health"))
                if key not in forecasts:
                    forecasts[key] = self._forecast(snapshot, [unit])
                self.pull_forecasts[guid] = forecasts[key]
            if self.pull_forecasts:
                self.publish(
                    "pull_forecasts",
                    candidates=self.pull_forecasts,
                    excluded_without_experience=sorted(self._deferred_targets),
                )
        return frozenset(self._deferred_targets).union(
            guid for guid, forecast in self.pull_forecasts.items() if forecast["avoid"]
        )

    @staticmethod
    def _target_threats(snapshot, target):
        point = coordinates(target["position"])
        return [target] + [
            u
            for u in _hostiles(snapshot)
            if u["guid"] != target["guid"] and math.dist(coordinates(u["position"]), point) < 14
        ]

    def route(self, route, *, escaping=False):
        snapshot = self.player.snapshot(radius=RADIUS)
        char = snapshot.get("character") or {}
        if not char.get("alive") or len(route) < 2:
            return None
        self.remember(snapshot)
        threats = _exposures(snapshot, route)
        distance = sum(math.dist(a, b) for a, b in zip(route[:-1], route[1:], strict=True))
        self._route_view = {
            "remaining_yards": round(distance, 1),
            "direct_yards": round(math.dist(route[0], route[-1]), 1),
            "exposed_to": [u["guid"] for u in threats],
        }
        if escaping:
            attackers = {u["guid"] for u in active_attackers(snapshot)}
            if any(u["guid"] not in attackers for u in threats):
                return "Escape detour exposes another hostile."

            return None
        if char.get("in_combat"):
            return None
        # Switchbacks and exits from buildings can be much longer than their
        # straight-line displacement. Only observed risk warrants a veto.
        if threats:
            return self._approach(snapshot, threats, None, route)
        return None

    @contextmanager
    def guarding(self, action):
        self._route_view = {}
        try:

            def record_leg(points):
                snapshot = self.player.snapshot(radius=RADIUS)
                self.history.record_retreat_leg(
                    {**snapshot, "control": self.observations(snapshot)}, points
                )

            with guard_route(
                lambda points: self.route(points, escaping=action == "retreat"),
                on_start=record_leg if action == "retreat" and self.history.models else None,
            ):
                yield
        finally:
            self._route_view = {}

    def recovery(self, snapshot, unsafe):
        threats = _hostiles(snapshot)
        ctx = self._context(snapshot, "recovery", threats)
        tactic = self.history.recommend(
            ctx, ["defer"] if unsafe else ["reclaim", "defer"], "defer" if unsafe else "reclaim"
        )
        self._record(
            ctx,
            tactic,
            "Reconsider the corpse" if tactic == "defer" else "Check for a safe reclaim position",
        )
        return tactic

    async def _leave_water(self, snapshot):
        find_escape = getattr(self.player, "find_dry_escape", None)
        reason = _water_emergency(snapshot)
        if find_escape is None or reason is None or time.monotonic() < self._water_retry_at:
            return None
        point = await find_escape()
        self._water_retry_at = time.monotonic() + 2
        if point is None:
            return None
        current = self.player.snapshot(radius=RADIUS)
        if not (current.get("character") or {}).get("alive"):
            return None
        if current["character"].get("map_id") != snapshot["character"].get("map_id"):
            return None
        # A fresh breath receipt may already show a stop or refill while routing.
        if (
            snapshot.get("breath") is not None or current.get("breath") is not None
        ) and not _water_emergency(current):
            return None
        args = dict(zip("xyz", point, strict=True))
        self.publish("local_tactic", action="leave_water", args=args, reason=reason)
        result = await self.player.move_to(*point)
        self.publish(
            "local_result",
            action="leave_water",
            status=result["result"],
            result=result.get("reason"),
        )
        return f"Local water escape {result['result']}: {result.get('reason') or reason}"

    async def defend(self, scheduler, library):
        snapshot = self.player.snapshot(radius=RADIUS)
        if escape := await self._leave_water(snapshot):
            return escape
        if time.monotonic() < self._local_cooldown:
            return None
        self.remember(snapshot)
        decision = self.contact(snapshot)
        if not decision:
            return None
        tactic, ctx, target = decision
        args = {"target": target} if tactic == "fight" else {}
        hp = snapshot["character"].get("health")
        reason = f"{ctx.threat_count} active attacker(s), health {hp}"
        self._record(ctx, tactic, reason, target=target)
        with self.guarding(tactic):
            if self.trials:
                result = await self.trials.run(
                    scheduler, tactic, args, allow_trial=not self._must_escape(ctx)
                )
            else:
                card = library.latest(tactic)
                if card.trial_status and card.trial_status != "accepted":
                    card = library.starter_card(tactic)
                self.publish("local_tactic", action=tactic, revision=card.ref.revision, args=args)
                result = await scheduler.run(card.ref, **args)
                self.publish(
                    "local_result", action=tactic, result=result.reason, status=result.status
                )
        if result.status != "done":
            if tactic == "fight":
                self._fallback_until = time.monotonic() + 4
            else:
                self._local_cooldown = time.monotonic() + 0.5
        return f"Local {tactic} {result.status}: {result.reason}"

    async def while_pending(self, task, scheduler, library):
        # Sample during admission as well as inference. Local defense must finish
        # before any strategic reply can dispatch.
        acted = None
        while not task.done():
            acted = await self.defend(scheduler, library) or acted
            if not task.done():
                await asyncio.wait((task,), timeout=0.2)
        return acted

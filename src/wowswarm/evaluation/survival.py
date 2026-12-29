"""Standing agent tactics. Only the strategic planner picks objectives."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from contextlib import contextmanager

from wowswarm.client.client import guard_route
from wowswarm.client.factions import combat_target_blocker
from wowswarm.runtime.encounters import EncounterContext, EncounterRecorder
from wowswarm.runtime.tactics import current, executing

from .quest_skills import RADIUS, active_attackers, combat_target, coordinates
from .utility import Exchange

POLICIES = ("balanced", "cautious", "avoid_combat")


def _fraction(unit, key):
    maximum = unit.get("max_" + key)
    if maximum and unit.get(key) is not None:
        return unit[key] / maximum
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
    """Starter reactions while the planner is busy. The recorder only observes."""

    def __init__(self, player, history: EncounterRecorder, publish, policy="balanced"):
        self.player = player
        self.history = history
        self.publish = publish
        self.trials = None
        self.library = None
        self.predictions = None
        self.policy = policy if policy in POLICIES else "balanced"
        self.last = {}
        self.traversed = deque(maxlen=24)
        self._last_map = None
        self._route_view = {}
        self._deferred_targets = {}
        self._local_cooldown = 0.0
        self._fighting = None
        self._exchange = Exchange()
        self._breakoff = None

    def remember(self, snapshot):
        char = snapshot.get("character") or {}
        if self._last_map != char.get("map_id") or not char.get("alive"):
            self.traversed.clear()
            self._last_map = char.get("map_id")
        if (
            not char.get("alive")
            or not char.get("position")
            or char.get("in_combat")
            or snapshot.get("breath")
        ):
            return
        here = coordinates(char["position"])
        if not self.traversed or math.dist(here, self.traversed[-1][1]) >= 6:
            self.traversed.append((time.monotonic(), here))

    def observations(self, snapshot):
        if not (snapshot.get("character") or {}).get("alive"):
            return {"stance": self.policy}
        return {
            "stance": self.policy,
            "recent_traversed_positions": [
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
            for stamp, p in self.traversed
            if 10 <= math.dist(here, p) <= 45 and time.monotonic() - stamp < 120
        ]

    def retreat_points(self, snapshot, options):
        return list(dict.fromkeys([*options, *self.exits(snapshot)]))

    def _context(self, snapshot, phase, threats):
        char = snapshot["character"]
        levels = [u["level"] for u in threats if u.get("level")]
        if any(u.get("skull") for u in threats) and char.get("level"):
            # A skull is positive evidence of an overleveled opponent.
            levels.append(char["level"] + 10)
        return EncounterContext(
            phase,
            len(threats),
            max(levels) - char["level"] if levels and char.get("level") else None,
            _fraction(char, "health"),
            _fraction(char, char.get("power_type") or "mana"),
            "traversed" if self.exits(snapshot) else "unknown",
        )

    def _record(self, snapshot, context, tactic, reason, *, target=None, route=None):
        basis = self.history.record_choice(context, tactic, target=target, route=route)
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
        if target:
            for u in snapshot.get("nearby", ()):
                if u.get("guid") == target and u.get("name"):
                    row["target_name"] = u["name"]
                    break
        if row != self.last:
            self.last = row
            self.publish("tactic", **row)

    @contextmanager
    def standing(self, name):
        """Automatic dispatch uses released rules. Pending edits only run inside trials."""
        if not self.library:
            yield
            return
        card = self.library.latest(name, released_only=True)
        program = self.library.authored_definition(card.ref) or {}
        with executing(name, card.ref.revision, program.get("tactics", {})):
            yield

    def contact(self, snapshot, *, dispatch=False):
        char = snapshot.get("character") or {}
        attackers = active_attackers(snapshot)
        if not attackers or not char.get("alive"):
            # The opening hit may precede the target acquiring us. Preserve
            # its HP delta until the first contact observation on this pull.
            if not self._fighting or not char.get("alive"):
                self._exchange = Exchange()
            self._breakoff = None
            return None
        ctx = self._context(snapshot, "contact", attackers)
        # Compare every attackable identity. During an existing fight, assess
        # its actual opponent instead of assuming we switched when a mob moved.
        targets = [
            u["guid"]
            for u in sorted(attackers, key=lambda u: u.get("distance", 999))
            if not combat_target_blocker(u)
        ]
        if not dispatch and self._fighting:
            current = combat_target(snapshot, self._fighting)
            if current and current["guid"] in targets:
                targets = [current["guid"]]
        if not targets:
            return "retreat", ctx, attackers[0]["guid"]
        target = targets[0]
        tactic = "retreat" if self.policy == "avoid_combat" else "fight"
        if self.predictions:
            now = time.monotonic()
            known = ctx.exit_kind == "traversed"
            exchange = None
            if not dispatch and self._fighting:
                exchange = self._exchange.observe(snapshot, target, now)
                leave, options = self.predictions.continuation(
                    snapshot, target, self.policy, exchange, known
                )
                if leave:
                    self._breakoff = (now, snapshot.get("journal_id"), target, options)
                    self.publish(
                        "continuation",
                        target=target,
                        chosen="retreat",
                        values=[o["value"] for o in options],
                        projected_risk=options[0]["projected_risk"],
                        exchange=exchange,
                        revision=options[0].get("scored_by"),
                    )
                return "retreat" if leave else "fight", ctx, target
            # Timeouts can re-enter defense without combat ever clearing.
            if (
                dispatch
                and not self._breakoff
                and (previous := self._exchange.current(snapshot, targets, now))
            ):
                targets.remove(previous)
                targets.insert(0, previous)
                exchange = self._exchange.observe(snapshot, previous, now)
            if dispatch and self._breakoff:
                stamp, journal, opponent, options = self._breakoff
                self._breakoff = None
                if (
                    journal == snapshot.get("journal_id")
                    and now - stamp < 3
                    and opponent in targets
                ):
                    # Finish the already selected breakoff exactly once. Re-scoring
                    # with the standing rules here could undo a revision's choice.
                    self.predictions.commit_breakoff(options)
                    return "retreat", ctx, opponent
            with self.standing("fight"):
                tactic, target = self.predictions.defense(
                    snapshot,
                    targets,
                    tactic,
                    dispatch=dispatch,
                    stance=self.policy,
                    exchange=exchange,
                    exit_known=known,
                )
        return tactic, ctx, target

    def disengage(self, snapshot, event=None):
        decision = self.contact(snapshot)
        if decision is None:
            return False
        tactic, ctx, target = decision
        if tactic == "retreat":
            opening = self.history.opening("contact")
            if opening and opening["tactic"] == "fight" and not opening.get("superseded"):
                # Stop attribution at the interrupt, before the next dispatch.
                reason = "Break off the active fight"
                self._record(snapshot, ctx, tactic, reason, target=target)
            return True
        if not self.history.opening("contact") or self.last.get("target") != target:
            self._record(snapshot, ctx, tactic, "Continue the active fight", target=target)
        return False

    def assess_pull(self, snapshot, action, guid):
        """Preview the same policy as dispatch, without committing an attempt."""
        if not self.predictions or self.predictions.mode != "active" or active_attackers(snapshot):
            return "proceed"
        if self.library and self.library.latest(action).trial_status == "pending":
            return "proceed"
        target = combat_target(snapshot, guid)
        if not target or not target.get("position"):
            return "proceed"
        with self.standing(action):
            return self.predictions.preview_approach(snapshot, action, target["guid"], self.policy)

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
        reason = (
            self.predictions.approach(snapshot, action, target["guid"], self.policy)
            if self.predictions
            else None
        )
        self._record(
            snapshot,
            self._context(snapshot, "approach", threats),
            "defer" if reason else "proceed",
            reason or "Proceed with the requested target",
            target=target["guid"],
        )
        if not reason and action == "fight" and self._fighting:
            self._exchange = Exchange()
            self._exchange.observe(snapshot, target["guid"], time.monotonic())
        if reason:
            owner = current.get()
            self._deferred_targets[action, target["guid"]] = (
                owner.revision if owner and owner.name == action else None
            )
        return reason

    def deferred_targets(self, snapshot):
        """Compare before planning and re-evaluate at dispatch. Never block defense."""
        if (
            not self.predictions
            or active_attackers(snapshot)
            or not snapshot["character"].get("alive")
        ):
            self._deferred_targets.clear()
            return {}
        visible = {u["guid"] for u in snapshot["nearby"] if u.get("alive") and u.get("position")}
        for (action, guid), revision in list(self._deferred_targets.items()):
            # A starter's previous refusal must never hide a candidate trial.
            with self.standing(action):
                owner = current.get()
                changed = owner and (
                    revision != (owner.revision if owner.revision.startswith("authored-") else None)
                    or self.library.latest(action).trial_status == "pending"
                )
                if (
                    changed
                    or guid not in visible
                    or not self.predictions.avoid(snapshot, action, guid, self.policy)
                ):
                    del self._deferred_targets[action, guid]
        result = {}
        for action, guid in self._deferred_targets:
            result.setdefault(action, set()).add(guid)
        return result

    @staticmethod
    def _target_threats(snapshot, target):
        point = coordinates(target["position"])
        return [target] + [
            u
            for u in _hostiles(snapshot)
            if u["guid"] != target["guid"] and math.dist(coordinates(u["position"]), point) < 14
        ]

    def route(self, route, *, escaping=False, target=None):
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
        if (
            threats
            and not escaping
            and not char.get("in_combat")
            and char.get("alive")
            and not char.get("ghost")
            and not active_attackers(snapshot)
        ):
            for threat in threats:
                if self.predictions and self.predictions.exposed(
                    snapshot, threat["guid"], self.policy
                ):
                    reason = "Predicted poor combat outcome along this route. Reassess."
                    self._record(
                        snapshot,
                        self._context(snapshot, "approach", threats),
                        "defer",
                        reason,
                        target=threat["guid"],
                        route=route,
                    )
                    return reason
            self._record(
                snapshot,
                self._context(snapshot, "approach", threats),
                "proceed",
                "Observed hostiles along the route",
                target=target,
                route=route,
            )
        return None

    @contextmanager
    def guarding(self, action, target=None):
        if action not in {"approach_known_target", "fight", "engage"}:
            target = None
        self._route_view = {}
        self._fighting = target if action == "fight" else None
        if not self._fighting:
            self._exchange = Exchange()
        self._breakoff = None
        try:
            with guard_route(
                lambda points: self.route(points, escaping=action == "retreat", target=target),
                on_start=self.history.record_retreat_leg if action == "retreat" else None,
            ):
                yield
        finally:
            self._route_view = {}
            self._fighting = None

    async def defend(self, scheduler, library):
        snapshot = self.player.snapshot(radius=RADIUS)
        # A fight ending in a selected breakoff has a pending next action.
        # Let contact revalidate it now, before normal planning can start
        # another skill and clear it. Failed retreats still back off.
        if not self._breakoff and time.monotonic() < self._local_cooldown:
            return None
        self.remember(snapshot)
        decision = self.contact(snapshot, dispatch=True)
        if not decision:
            return None
        tactic, ctx, target = decision
        args = {"target": target} if tactic == "fight" else {}
        hp = snapshot["character"].get("health")
        reason = f"{ctx.threat_count} active attacker(s), health {hp}"
        self._record(snapshot, ctx, tactic, reason, target=target)
        with self.guarding(tactic, target):
            if self.trials:
                result = await self.trials.run(scheduler, tactic, args)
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
            # Rate limit failed dispatches without prescribing the next tactic.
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

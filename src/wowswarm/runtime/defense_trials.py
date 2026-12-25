"""Measure approved local defense actions through the existing workspace trial protocol."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import uuid4

from .hypothesis import (
    TRIAL_EVENT_KINDS,
    _attackers,
    capture_sustained_escape,
    has_escape_outcome,
    observe_trial,
)
from .replay_protocol import SkillRef, SkillResult

if TYPE_CHECKING:
    from wowswarm.player import PlayerAPI

    from .episodes import LearningEpisodes
    from .library import SkillLibrary
    from .scheduler import ReactionScheduler

_RADIUS = 130
_PROBE_SECONDS = 0.25
_EXECUTION_FAILURES = {"skill_error", "skill_timeout", "skill_unavailable"}


def _target(snapshot: dict, guid: str, *, alive: bool = True) -> dict | None:
    return next(
        (
            unit
            for unit in snapshot.get("nearby", ())
            if unit["guid"].casefold() == guid.casefold()
            and unit.get("type") in {"creature", "player"}
            and (not alive or unit.get("alive"))
        ),
        None,
    )


def _eligible(snapshot: dict) -> bool:
    character = snapshot["character"]
    attackers = _attackers(snapshot)
    level, maximum = character.get("level"), character.get("max_health")
    return bool(
        character.get("alive")
        and len(attackers) == 1
        and attackers[0].get("type") == "creature"
        and level
        and attackers[0].get("level")
        and attackers[0]["level"] <= level + 1
        and maximum
        and character.get("health", 0) >= 0.30 * maximum
    )


class DefenseTrials:
    """Prefer shipped defense until a live situation has an eligible comparison."""

    def __init__(
        self,
        library: SkillLibrary,
        player: PlayerAPI,
        publish: Callable[..., None],
        episodes: LearningEpisodes,
    ):
        self.library = library
        self.player = player
        self.publish = publish
        self.episodes = episodes
        self._starter_next: set[str] = set()

    def _probe(self, ref: SkillRef, snapshot: dict, args: dict) -> tuple[dict | None, str]:
        definition = self.library.authored_definition(ref)
        hypothesis = definition.get("hypothesis") if definition else None
        if not hypothesis:
            return None, "missing_hypothesis"
        opening = observe_trial(snapshot, snapshot, args, [], 0, _target, status="opening")
        match = self.library.compare_trial(ref, hypothesis, args, opening)
        escape = hypothesis["evidence"]["kind"] == "sustained_escape"
        if (
            match["starter_attempt"] is None
            or match["starter_value"] is None
            or escape
            and not has_escape_outcome({"escape": match["starter_outcome"]})
            or hypothesis["metric"] != "completion"
            and not match["starter_evidence"]
        ):
            return hypothesis, "no_comparable_starter"
        return hypothesis, "matched_starter"

    @staticmethod
    def _valid_target(snapshot: dict, target: str) -> bool:
        return any(unit["guid"].casefold() == target.casefold() for unit in _attackers(snapshot))

    async def run(
        self, scheduler: ReactionScheduler, tactic: str, args: dict, *, allow_trial: bool = True
    ) -> SkillResult:
        """Dispatch one fight or retreat and preserve the next shipped fallback when needed."""
        if tactic == "fight":
            target = args.get("target")
            if set(args) != {"target"} or not isinstance(target, str) or not target:
                raise ValueError("local fight requires a single observed attacker GUID")
        elif tactic == "retreat":
            if args:
                raise ValueError("local retreat takes no inputs")
            target = None
        else:
            raise ValueError(f"{tactic} is not a local defense skill")

        before = self.player.snapshot(radius=_RADIUS)
        if not (before.get("character") or {}).get("alive") or (
            target is not None and not self._valid_target(before, target)
        ):
            return SkillResult("needs_replan", "The local defense target changed.")
        starter = self.library.starter_card(tactic)
        if starter is None:
            return SkillResult("needs_replan", "The shipped local defense skill is unavailable.")
        latest = self.library.latest(tactic)
        card = latest
        hypothesis = None
        observe_escape = tactic == "retreat"
        selection = "available"
        if tactic in self._starter_next:
            self._starter_next.remove(tactic)
            card, selection = starter, "starter_fallback"
        elif latest.trial_status == "pending":
            card, selection = starter, "emergency_starter"
            if allow_trial and _eligible(before) and len(latest.ref.revision) == 49:
                try:
                    async with asyncio.timeout(_PROBE_SECONDS):
                        pending_hypothesis, selection = await asyncio.to_thread(
                            self._probe, latest.ref, before, args
                        )
                    if pending_hypothesis:
                        observe_escape |= (
                            pending_hypothesis["evidence"]["kind"] == "sustained_escape"
                        )
                        if selection == "matched_starter":
                            hypothesis = pending_hypothesis
                except (KeyError, TimeoutError, ValueError, sqlite3.Error):
                    selection = "probe_unavailable"
                fresh = self.player.snapshot(radius=_RADIUS)
                if not (fresh.get("character") or {}).get("alive") or (
                    target is not None and not self._valid_target(fresh, target)
                ):
                    return SkillResult("needs_replan", "The local defense target changed.")
                if hypothesis and (
                    not _eligible(fresh)
                    or [unit["guid"] for unit in _attackers(before)]
                    != [unit["guid"] for unit in _attackers(fresh)]
                    or any(
                        before["character"].get(field) != fresh["character"].get(field)
                        for field in ("health", "position", "in_combat", "rage", "mana", "energy")
                    )
                ):
                    hypothesis, selection = None, "opening_changed"
                before = fresh
                if hypothesis:
                    try:
                        opened = self.library.start_workspace_trial(latest.ref)
                        pending = self.library.trial_status(latest.ref) == "pending"
                    except sqlite3.Error:
                        hypothesis, selection = None, "trial_unavailable"
                    else:
                        if pending:
                            card = latest
                            if opened:
                                self.publish(
                                    "skill_trial", **opened, inputs=args, source="local_defense"
                                )
                        else:
                            hypothesis, selection = None, "trial_replaced"

        attempt_id = f"local-{uuid4().hex}"
        ref = card.ref
        attempt = {
            "action": tactic,
            "revision": ref.revision,
            "args": args,
            "step_id": attempt_id,
            "source": "local_defense",
        }
        if hypothesis:
            self._starter_next.add(tactic)
        self.publish("local_tactic", **attempt, selection=selection)
        previous = self.episodes.active_attempt, self.episodes.before_active_attempt
        self.episodes.active_attempt, self.episodes.before_active_attempt = attempt, before
        trace = scheduler.trace
        cursor = trace[-1]["sequence"] if trace else 0
        started = time.monotonic()
        try:
            result = await scheduler.run(ref, **args)
            elapsed = time.monotonic() - started
            trace = [row for row in scheduler.trace if row["sequence"] > cursor]
            self.publish(
                "local_result",
                **attempt,
                status=result.status,
                result=result.reason,
                elapsed_seconds=round(elapsed, 3),
                trace=[
                    {
                        key: row[key]
                        for key in ("sequence", "kind", "skill", "revision", "reason")
                        if key in row
                    }
                    for row in trace[-16:]
                ],
            )
            interrupted = (
                any(
                    row["kind"] == "skill_interrupted" and row.get("revision") == ref.revision
                    for row in trace
                )
                or result.reason == "observation_gap"
            )
            try:
                await self._measure(
                    attempt,
                    before,
                    elapsed,
                    result,
                    hypothesis,
                    starter=ref == starter.ref,
                    observe_escape=observe_escape,
                    interrupted=interrupted,
                )
            except sqlite3.Error as exc:
                self.publish("local_observation_unavailable", **attempt, reason=str(exc))
        finally:
            self.episodes.active_attempt, self.episodes.before_active_attempt = previous
        return result

    async def _measure(
        self,
        attempt: dict,
        before: dict,
        elapsed: float,
        result: SkillResult,
        hypothesis: dict | None,
        *,
        starter: bool,
        observe_escape: bool,
        interrupted: bool,
    ) -> None:
        tactic, args = attempt["action"], attempt["args"]
        ref = SkillRef(tactic, attempt["revision"])
        after = self.player.snapshot(radius=_RADIUS)
        observation = None
        target_fell = False
        if after.get("character"):
            escape = None
            if not interrupted and (starter or hypothesis) and observe_escape:
                escape = await capture_sustained_escape(self.player, before, after)
            events = self.player.events(TRIAL_EVENT_KINDS, after=before.get("event_sequence", 0))
            observation = observe_trial(
                before, after, args, events, elapsed, _target, status=result.status, escape=escape
            )
            if hypothesis and tactic == "fight":
                target = _target(after, args["target"], alive=False)
                target_fell = bool(target and target.get("alive") is False) or any(
                    event["kind"] == "unit_changed"
                    and event.get("guid", "").casefold() == args["target"].casefold()
                    and event.get("health") == 0
                    and event.get("event_source", "").startswith("SMSG_")
                    for event in events
                )
            if escape:
                after = self.player.snapshot(radius=_RADIUS)
        measured = {
            **attempt,
            "status": result.status,
            "result": result.reason,
            "measurement": observation,
        }
        if after.get("character"):
            self.episodes.record_attempt(measured, after)
        failed = result.reason in _EXECUTION_FAILURES
        if starter and observation and not (interrupted or failed):
            await asyncio.to_thread(
                self.library.record_observation, ref, attempt["step_id"], args, observation
            )
            if result.status == "needs_replan":
                self.episodes.record_starter_failure(after, measured)
        if hypothesis:
            died = observation is not None and not observation["alive"]
            if interrupted and not died:
                self.publish("skill_trial", **attempt, skill=tactic, status="interrupted")
                return
            comparison = (
                await asyncio.to_thread(
                    self.library.compare_trial, ref, hypothesis, args, observation
                )
                if observation is not None
                else {"verdict": "observation_unavailable"}
            )
            if failed or died:
                comparison["verdict"] = "execution_failed"
            elif (
                comparison["verdict"] == "improved"
                and tactic == "fight"
                and hypothesis["evidence"]["kind"] != "sustained_escape"
                and not target_fell
            ):
                comparison["verdict"] = "fight_outcome_unverified"
            proof = (
                {"kind": "hypothesis_verified", **comparison}
                if comparison["verdict"] == "improved"
                else None
            )
            status = await asyncio.to_thread(
                self.library.assess_trial,
                ref,
                attempt["step_id"],
                died=died,
                proof=proof,
                failed=failed,
                assessment=comparison,
            )
            outcome = {
                **attempt,
                "skill": tactic,
                "status": status,
                "evidence": proof,
                "died": died,
                "comparison": comparison,
            }
            self.publish("skill_trial", **outcome)
            if status == "accepted" and proof:
                self._starter_next.discard(tactic)
                self.episodes.verified_progress(proof)
            elif status == "rejected":
                self.episodes.record_trial_failure(
                    after, {**outcome, "action_status": result.status, "result": result.reason}
                )

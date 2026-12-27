"""Schedule trusted async skills using live player observations."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from wowswarm.client.events import ObservationEvent, ObservationGap
from wowswarm.player import PlayerAPI

from .library import Outcome, SkillLibrary
from .planner import PlannerWakeups, WakeupCause
from .replay_capture import ReplayCapture
from .replay_protocol import WAITING_FOR_REWARD, SkillRef, SkillResult, Status
from .skill_effects import EVENTS, Effect, measure
from .tactics import Forecasts

type Action = Callable[..., Awaitable[Any]]
type Condition = Callable[[ObservationEvent, dict], bool]
type Precondition = Callable[[dict, ObservationEvent | None], bool]
REACTION_INTERRUPTED = "reaction_interrupted"


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    run: Callable[[SkillContext], Awaitable[SkillResult]]
    revision: str = "1"
    precondition: Precondition | None = None
    interruptible: bool = False
    restart_on_interrupt: bool = False
    timeout: float | None = None
    recheck_on: tuple[str, ...] | None = None
    expected_effects: tuple[str, ...] = ()
    can_resume_after_reaction_failure: Callable[[dict], bool] | None = None
    effects: tuple[Effect, ...] = ()
    stop: SkillStop | None = None
    before_dispatch: Callable[[dict], str | None] | None = None
    _library: SkillLibrary | None = field(default=None, repr=False, compare=False)
    _source_digest: str | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class Reaction:
    name: str
    kinds: tuple[str, ...]
    condition: Condition
    skill: Skill
    priority: int = 1
    cooldown: float = 0.0
    inputs: Mapping[str, Any] = field(default_factory=dict)
    bind_inputs: Callable[[ObservationEvent], dict[str, Any]] | None = None


@dataclass(frozen=True, slots=True)
class SkillStop:
    """Return control after an observation, without selecting a reaction skill."""

    kinds: tuple[str, ...]
    condition: Precondition
    reason: str


class SkillContext:
    """One attempt's handle to snapshots and scheduler-owned actions."""

    def __init__(self, scheduler: ReactionScheduler, invocation: _Invocation) -> None:
        self.cause = invocation.cause
        self.inputs = MappingProxyType(invocation.inputs)
        self.revision = invocation.skill.revision
        self.predict = Forecasts(scheduler._prediction_model, self.inputs).read
        self._scheduler = scheduler
        self._invocation = invocation
        self._owner: asyncio.Task | None = None
        self._delegating = False

    def _capture(self, operation: str, *values: Any) -> None:
        if self._invocation.capture is not None:
            self._invocation.capture.add(operation, *values)

    def snapshot(self, **options: Any) -> dict:
        snapshot = self._scheduler._skill_snapshot(**options)
        self._capture("snapshot", options, snapshot)
        return snapshot

    def log(self, message: str) -> None:
        self._check_owner()
        self._record("skill_log", message=message)
        self._capture("log", message)

    def _check_owner(self) -> None:
        if self._owner is None or self._owner is not asyncio.current_task() or self._delegating:
            raise RuntimeError("this skill attempt does not own player actions")

    def can_call(self, ref: SkillRef, **inputs: Any) -> bool:
        """Check a saved revision against current observations."""
        self._check_owner()
        try:
            skill, _ = self._scheduler._resolve(ref, inputs)
        except (KeyError, ValueError):
            eligible = False
        else:
            eligible = skill.precondition is None or skill.precondition(
                self._scheduler._player.snapshot(), self.cause
            )
        self._capture("can_call", ref, inputs, eligible)
        return eligible

    async def call(self, ref: SkillRef, **inputs: Any) -> SkillResult:
        """Give a saved child skill control until it returns or is interrupted."""
        self._check_owner()
        self._delegating = True
        self._capture("call", ref, inputs)
        try:
            result = await self._scheduler._call_child(self._invocation, ref, inputs)
            self._capture("return", result)
            return result
        except Exception as exc:
            self._capture("raise", type(exc).__name__, exc.args)
            raise
        finally:
            self._delegating = False

    async def watch_call(
        self,
        ref: SkillRef,
        condition: Precondition | None,
        kinds: Iterable[str] | None,
        inputs: dict[str, Any],
    ) -> tuple[SkillResult, bool, ObservationEvent | None]:
        """Watch observations while a child owns actions, then return control to the parent."""
        self._check_owner()
        self._delegating = True
        triggered = False
        cause = None

        def watch(snapshot, event):
            nonlocal triggered, cause
            if condition is not None and condition(snapshot, event):
                triggered, cause = True, event
            return triggered

        try:
            result = await self._scheduler._call_child(
                self._invocation,
                ref,
                inputs,
                watch=watch if condition is not None else None,
                watch_kinds=None if kinds is None else frozenset(kinds),
                validate=True,
            )
            return result, triggered, cause
        finally:
            self._delegating = False

    def _record(self, kind: str, **data: Any) -> int:
        return self._scheduler._record_skill(kind, self._invocation, **data)

    async def action(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self._check_owner()
        self._capture("action", name, args, kwargs)
        if name not in self._scheduler._actions:
            self._capture("raise", "ValueError", (f"action is unavailable: {name}",))
            raise ValueError(f"action is unavailable: {name}")
        request = self._record("action_requested", action=name)
        parent = self._scheduler._token(self._invocation)
        token = f"{parent}:{request}"
        self._scheduler._observe(
            "start",
            token,
            parent,
            "action:" + name,
            self._invocation.skill.revision,
            {"positional": args, **kwargs},
        )
        try:
            result = await self._scheduler._actions[name](*args, **kwargs)
        except asyncio.CancelledError:
            self._scheduler._observe("end", token, "action_interrupted")
            self._record("action_interrupted", action=name, request=request)
            raise
        except Exception as exc:
            self._capture("raise", type(exc).__name__, exc.args)
            self._scheduler._observe("end", token, "action_failed", str(exc))
            self._record("action_failed", action=name, request=request, reason=str(exc))
            raise
        kind = (
            "action_failed"
            if isinstance(result, dict) and result.get("result") == "failed"
            else "action_returned"
        )
        self._scheduler._observe(
            "end",
            token,
            kind,
            result.get("reason") if isinstance(result, dict) else None,
            result.get("result") if isinstance(result, dict) else None,
        )
        self._record(kind, action=name, request=request, result=deepcopy(result))
        self._capture("return", result)
        return result


@dataclass(slots=True)
class _Invocation:
    id: int
    skill: Skill
    priority: int
    cause: ObservationEvent | None
    attempt: int = 0
    inputs: dict[str, Any] = field(default_factory=dict)
    parent: _Invocation | None = None
    depth: int = 0
    started_at: float = 0.0
    finished: bool = False
    capture: ReplayCapture | None = None
    effect_start: dict | None = None


@dataclass(slots=True)
class _Running:
    invocation: _Invocation
    context: SkillContext
    task: asyncio.Task[SkillResult]


class ReactionScheduler:
    """Run a foreground skill with higher-priority, observation-driven reactions."""

    def __init__(
        self,
        player: PlayerAPI,
        actions: Mapping[str, Action],
        reactions: Iterable[Reaction] = (),
        *,
        library: SkillLibrary | None = None,
        wakeups: PlannerWakeups | None = None,
        stops: Mapping[str, SkillStop] | None = None,
        skill_observations: Callable[[dict], dict] | None = None,
        max_nesting: int = 8,
        max_pending: int = 256,
        trace_limit: int = 1024,
        transitions=None,
        prediction_model=None,
    ) -> None:
        if max_pending < 1 or trace_limit < 1 or max_nesting < 1:
            raise ValueError("queue, trace and nesting limits must be positive")
        self._player = player
        self._transitions = transitions
        self._prediction_model = prediction_model
        self._actions = dict(actions)
        self._library = library
        self._wakeups = wakeups
        self._stops = dict(stops or {})
        self._skill_observations = skill_observations
        self._max_nesting = max_nesting
        self._reactions = sorted(reactions, key=lambda reaction: -reaction.priority)
        names = {reaction.name for reaction in self._reactions}
        if len(names) != len(self._reactions):
            raise ValueError("reaction names must be unique")
        if any(reaction.priority <= 0 or reaction.cooldown < 0 for reaction in self._reactions):
            raise ValueError("reaction priority must be positive and cooldown non-negative")
        self._kinds = frozenset(kind for reaction in self._reactions for kind in reaction.kinds)
        self._temporary_reaction: Reaction | None = None
        self._max_pending = max_pending
        self._trace: deque[dict] = deque(maxlen=trace_limit)
        self._last_selected: dict[str, float] = {}
        self._next_invocation = 0
        self._sequence = 0
        self._run_id = uuid4().hex
        self._running = False

    @contextmanager
    def armed(self, reaction: Reaction) -> Iterator[None]:
        """Arm one trusted reaction for the surrounding work step, at most once."""
        if self._running or self._temporary_reaction is not None:
            raise RuntimeError("cannot arm a reaction while another is armed or running")
        if reaction.priority <= 0 or reaction.cooldown != 0:
            raise ValueError("a temporary reaction needs positive priority and no cooldown")
        if any(existing.name == reaction.name for existing in self._reactions):
            raise ValueError("temporary reaction name conflicts with a standing reaction")
        self._temporary_reaction = reaction
        try:
            yield
        finally:
            self._temporary_reaction = None

    @property
    def trace(self) -> list[dict]:
        return deepcopy(list(self._trace))

    def _skill_snapshot(self, **options):
        state = self._player.snapshot(**options)
        if self._skill_observations:
            return {**state, "control": self._skill_observations(state)}
        return state

    async def refresh_snapshot(self) -> dict:
        return await self._player.refresh_snapshot()

    @property
    def sequence(self):
        return self._sequence

    def foreground_effects(self, ref, after):
        """Only the last attempt of this step, excluding reactions and children."""
        for row in reversed(self._trace):
            if row["sequence"] <= after:
                break
            if (
                row.get("skill") == ref.name
                and row.get("revision") == ref.revision
                and row.get("parent_invocation") is None
                and row.get("cause_sequence") is None
                and row["kind"].startswith("skill_")
                and row["kind"] not in {"skill_metrics_failed", "skill_replay_unavailable"}
            ):
                return deepcopy(row.get("effects", []))
        return []

    def _record(self, kind: str, **data: Any) -> int:
        self._sequence += 1
        self._trace.append(
            {"kind": kind, "sequence": self._sequence, "monotonic": time.monotonic(), **data}
        )
        return self._sequence

    def _observe(self, method, *args, **kwargs):
        if self._transitions is None:
            return
        try:
            if method == "start":
                self._transitions.start(*args, self._player.snapshot(radius=None), **kwargs)
            else:
                return self._transitions.end(*args)
        except Exception:
            logging.getLogger(__name__).exception("Could not record transition %s", method)

    def _token(self, invocation):
        return f"{self._run_id}:{invocation.id}:{invocation.attempt}"

    def _new_invocation(
        self,
        skill: Skill,
        priority: int = 0,
        cause: ObservationEvent | None = None,
        *,
        inputs: dict[str, Any] | None = None,
        parent: _Invocation | None = None,
    ) -> _Invocation:
        self._next_invocation += 1
        return _Invocation(
            self._next_invocation,
            skill,
            priority,
            cause,
            inputs=inputs if inputs is not None else {},
            parent=parent,
            depth=parent.depth + 1 if parent is not None else 0,
        )

    def _record_skill(self, kind: str, invocation: _Invocation, **data: Any) -> int:
        return self._record(
            kind,
            invocation=invocation.id,
            attempt=invocation.attempt,
            skill=invocation.skill.name,
            revision=invocation.skill.revision,
            parent_invocation=invocation.parent.id if invocation.parent is not None else None,
            parent_attempt=invocation.parent.attempt if invocation.parent is not None else None,
            cause_sequence=invocation.cause.sequence if invocation.cause is not None else None,
            **data,
        )

    def _stop_reason(
        self, skill: Skill, event: ObservationEvent | None = None, *, snapshot: dict | None = None
    ) -> str | None:
        stop = skill.stop or self._stops.get(skill.name)
        if stop is None or (event is not None and event.kind not in stop.kinds):
            return None
        current = self._player.snapshot() if snapshot is None else snapshot
        return stop.reason if stop.condition(current, event) else None

    def _start(self, invocation: _Invocation) -> _Running | None:
        snapshot = self._player.snapshot()
        if self._stop_reason(invocation.skill, snapshot=snapshot):
            return None
        if invocation.skill.precondition and not invocation.skill.precondition(
            snapshot, invocation.cause
        ):
            self._record_skill(
                "skill_needs_replan",
                invocation,
                reason="precondition",
                state_version=snapshot["state_version"],
            )
            return None

        def record(kind: str, **data: Any) -> int:
            return self._record_skill(kind, invocation, **data)

        async def execute() -> SkillResult:
            context._owner = asyncio.current_task()
            try:
                async with asyncio.timeout(invocation.skill.timeout):
                    result = await invocation.skill.run(context)
                if context._owner is None:
                    raise asyncio.CancelledError
                if not isinstance(result, SkillResult):
                    raise TypeError("skills must return a SkillResult")
                outcomes: dict[Status, tuple[str, Outcome]] = {
                    "done": ("skill_completed", "success"),
                    "progress": ("skill_progress", "progress"),
                    WAITING_FOR_REWARD: ("skill_progress", "progress"),
                    "needs_replan": ("skill_needs_replan", "failure"),
                }
                kind, outcome = outcomes[result.status]
                observed = self._player.snapshot()
                self._finish_attempt(
                    invocation,
                    kind,
                    outcome,
                    reason=result.reason,
                    state_version=observed["state_version"],
                    event_sequence=observed["event_sequence"],
                )
                return result
            except TimeoutError:
                if context._owner is None:
                    raise asyncio.CancelledError from None
                self._finish_attempt(
                    invocation, "skill_timed_out", "failure", reason="skill_timeout"
                )
                return SkillResult("needs_replan", "skill_timeout")
            except Exception as exc:
                if context._owner is None:
                    raise asyncio.CancelledError from None
                self._finish_attempt(
                    invocation, "skill_failed", "failure", reason=str(exc), error=type(exc).__name__
                )
                return SkillResult("needs_replan", "skill_error")
            finally:
                context._owner = None

        context = SkillContext(self, invocation)
        invocation.attempt += 1
        invocation.started_at = time.monotonic()
        invocation.finished = False
        if invocation.skill.effects and self._transitions is None:
            invocation.effect_start = self._player.snapshot(radius=None)
        if invocation.skill._source_digest is not None:
            invocation.capture = ReplayCapture()
            invocation.capture.start(invocation.inputs, invocation.cause, snapshot)
        record(
            "skill_started" if invocation.attempt == 1 else "skill_resumed",
            inputs=dict(invocation.inputs),
            state_version=snapshot["state_version"],
            event_sequence=snapshot["event_sequence"],
        )
        self._observe(
            "start",
            self._token(invocation),
            self._token(invocation.parent) if invocation.parent else None,
            "skill:" + invocation.skill.name,
            invocation.skill.revision,
            invocation.inputs,
            contract=invocation.skill.effects,
        )
        return _Running(invocation, context, asyncio.create_task(execute()))

    def _finish_attempt(
        self,
        invocation: _Invocation,
        kind: str,
        outcome: Outcome,
        *,
        reason: str | None = None,
        **data: Any,
    ) -> None:
        if invocation.finished:
            return
        invocation.finished = True
        attempt_id = self._token(invocation)
        observations = self._observe("end", attempt_id, kind, reason)
        if before := invocation.effect_start:
            try:
                after = self._player.snapshot(radius=None)
                events = self._player.events(EVENTS, after=before["event_sequence"])
                observations = measure(
                    invocation.skill.effects, invocation.inputs, before, after, events
                )
            except Exception:
                logging.getLogger(__name__).exception("Could not measure skill effects")
        if observations:
            data["effects"] = observations
        self._record_skill(kind, invocation, attempt_id=attempt_id, reason=reason, **data)
        skill = invocation.skill
        if skill._library is not None:
            replay = None
            if invocation.capture is not None and kind in {"skill_failed", "skill_needs_replan"}:
                replay = invocation.capture.finish(
                    {"kind": kind, "reason": reason, "error": data.get("error")}
                )
                if replay is None:
                    self._record_skill(
                        "skill_replay_unavailable",
                        invocation,
                        attempt_id=attempt_id,
                        reason=invocation.capture.unavailable,
                    )
            try:
                skill._library.record_outcome(
                    SkillRef(skill.name, skill.revision),
                    attempt_id,
                    outcome,
                    reason=reason,
                    duration_seconds=time.monotonic() - invocation.started_at,
                    source_digest=skill._source_digest,
                    replay=replay,
                )
            except sqlite3.Error as exc:
                self._record_skill(
                    "skill_metrics_failed", invocation, attempt_id=attempt_id, reason=str(exc)
                )

    def _resolve(self, ref: SkillRef, inputs: Mapping[str, Any]) -> tuple[Skill, dict[str, Any]]:
        if self._library is None:
            raise KeyError("no skill library configured")
        return self._library.resolve(ref, inputs)

    async def _call_child(
        self,
        parent: _Invocation,
        ref: SkillRef,
        inputs: dict[str, Any],
        *,
        watch: Precondition | None = None,
        watch_kinds: frozenset[str] | None = None,
        validate: bool = False,
    ) -> SkillResult:
        try:
            if parent.depth >= self._max_nesting:
                raise ValueError("maximum skill nesting reached")
            if validate and self._library is not None:
                self._library.validate_inputs(ref, inputs)
            skill, arguments = self._resolve(ref, inputs)
        except (KeyError, ValueError) as exc:
            self._record_skill(
                "skill_call_rejected",
                parent,
                child=ref.name,
                child_revision=ref.revision,
                reason=str(exc),
            )
            return SkillResult("needs_replan", "child_unavailable")

        invocation = self._new_invocation(
            skill, parent.priority, parent.cause, inputs=arguments, parent=parent
        )
        snapshot = (
            self._skill_snapshot(radius=None) if watch is not None else self._player.snapshot()
        )
        if watch is not None and watch(snapshot, None):
            self._record_skill(
                "child_watch_matched",
                parent,
                child=ref.name,
                state_version=snapshot["state_version"],
                trigger_sequence=None,
            )
            return SkillResult("needs_replan", "child_watch_matched")
        if skill.before_dispatch and (reason := skill.before_dispatch(snapshot)):
            return SkillResult("needs_replan", reason)
        if reason := self._stop_reason(skill, snapshot=snapshot):
            return SkillResult("needs_replan", reason)
        cursor = snapshot["event_sequence"]
        child = self._start(invocation)
        if child is None:
            return SkillResult("needs_replan", "precondition")
        try:
            if (
                skill.precondition is None
                and watch is None
                and not skill.stop
                and skill.name not in self._stops
            ):
                await asyncio.wait((child.task,))
            else:
                interrupted = await self._watch_child(
                    child,
                    cursor,
                    watch=watch,
                    watch_kinds=watch_kinds,
                )
                if interrupted is not None:
                    return interrupted
            if child.task.cancelled():
                self._finish_attempt(
                    invocation, "skill_interrupted", "interrupted", reason="skill_cancelled"
                )
                return SkillResult("needs_replan", "skill_cancelled")
            return child.task.result()
        finally:
            if not child.task.done():
                await self._interrupt(child, "parent_stopped")

    async def _watch_child(
        self,
        child: _Running,
        cursor: int,
        *,
        watch: Precondition | None,
        watch_kinds: frozenset[str] | None,
    ) -> SkillResult | None:
        invocation = child.invocation
        precondition = invocation.skill.precondition
        child_kinds = invocation.skill.recheck_on
        kinds = child_kinds
        if watch is not None:
            kinds = watch_kinds
            if precondition is not None:
                kinds = (
                    None
                    if child_kinds is None or watch_kinds is None
                    else watch_kinds.union(child_kinds)
                )
        stop = invocation.skill.stop or self._stops.get(invocation.skill.name)
        if stop is not None:
            if watch is None and precondition is None:
                kinds = frozenset(stop.kinds)
            elif kinds is not None:
                kinds = kinds.union(stop.kinds)
        pending = None
        try:
            async with self._player.observe_events(
                kinds,
                after=cursor,
                max_pending=self._max_pending,
            ) as events:
                while not child.task.done():
                    pending = asyncio.create_task(anext(events))
                    await asyncio.wait((child.task, pending), return_when=asyncio.FIRST_COMPLETED)
                    if child.task.done():
                        return None
                    event = pending.result()
                    if reason := self._stop_reason(invocation.skill, event):
                        await self._interrupt(child, reason, trigger_sequence=event.sequence)
                        return SkillResult("needs_replan", reason)
                    if watch is not None and (watch_kinds is None or event.kind in watch_kinds):
                        full = self._skill_snapshot(radius=None)
                        if watch(full, event):
                            self._record_skill(
                                "child_watch_matched",
                                invocation,
                                trigger_sequence=event.sequence,
                                state_version=full["state_version"],
                            )
                            await self._interrupt(
                                child,
                                "child_watch_matched",
                                trigger_sequence=event.sequence,
                                state_version=full["state_version"],
                            )
                            return SkillResult("needs_replan", "child_watch_matched")
                    if precondition is not None and (
                        child_kinds is None or event.kind in child_kinds
                    ):
                        snapshot = self._player.snapshot()
                        if not precondition(snapshot, invocation.cause):
                            await self._interrupt(
                                child,
                                "precondition_invalidated",
                                trigger_sequence=event.sequence,
                                state_version=snapshot["state_version"],
                            )
                            return SkillResult("needs_replan", "precondition_invalidated")
        except ObservationGap as exc:
            self._record_skill("observation_stale", invocation, after=exc.after)
            await self._interrupt(child, "observation_gap")
            return SkillResult("needs_replan", "observation_gap")
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    def _select(self, event: ObservationEvent, current: _Invocation) -> tuple[Reaction, int] | None:
        snapshot = self._player.snapshot()
        now = asyncio.get_running_loop().time()
        selected = None
        reactions = self._reactions
        if self._temporary_reaction is not None:
            reactions = sorted(
                (*reactions, self._temporary_reaction), key=lambda reaction: -reaction.priority
            )
        for reaction in reactions:
            if event.kind not in reaction.kinds or not reaction.condition(event, snapshot):
                continue
            evidence = {
                "reaction": reaction.name,
                "cause_sequence": event.sequence,
                "state_version": snapshot["state_version"],
            }
            self._record("trigger_matched", **evidence)
            if selected is not None or reaction.priority <= current.priority:
                reason = "priority"
            elif not current.skill.interruptible:
                reason = "not_interruptible"
            elif now - self._last_selected.get(reaction.name, -float("inf")) < reaction.cooldown:
                reason = "cooldown"
            elif reaction.skill.precondition and not reaction.skill.precondition(snapshot, event):
                reason = "precondition"
            else:
                selected = reaction, snapshot["state_version"]
                continue
            self._record("reaction_suppressed", reason=reason, **evidence)
        return selected

    async def _interrupt(self, running: _Running, reason: str, **data: Any) -> None:
        # Cancel once and let the action finish its cancellation cleanup before
        # giving control to another attempt. A second cancellation would cut it off.
        running.context._owner = None
        running.task.cancel()
        settled = asyncio.gather(running.task, return_exceptions=True)
        cancelled = False
        while not settled.done():
            try:
                await asyncio.shield(settled)
            except asyncio.CancelledError:
                cancelled = True
        self._finish_attempt(
            running.invocation, "skill_interrupted", "interrupted", reason=reason, **data
        )
        if cancelled:
            raise asyncio.CancelledError

    def _resume(
        self,
        invocation: _Invocation,
        *,
        after_reaction_failure: bool = False,
    ) -> _Running | None:
        if not invocation.skill.restart_on_interrupt:
            self._record_skill("skill_needs_replan", invocation, reason="restart_not_enabled")
            return None
        if after_reaction_failure:
            guard = invocation.skill.can_resume_after_reaction_failure
            if guard is None or not guard(self._player.snapshot()):
                return None
        return self._start(invocation)

    async def run(self, foreground: Skill | SkillRef, /, **inputs: Any) -> SkillResult:
        """Run one unit of work. A preempted skill may restart from a fresh snapshot."""
        if self._running:
            raise RuntimeError("a foreground skill is already scheduled")
        self._running = True
        try:
            ref = SkillRef(foreground.name, foreground.revision)
            if isinstance(foreground, SkillRef):
                try:
                    foreground, inputs = self._resolve(ref, inputs)
                except (KeyError, ValueError) as exc:
                    self._record(
                        "skill_call_rejected",
                        skill=ref.name,
                        revision=ref.revision,
                        reason=str(exc),
                    )
                    result = SkillResult("needs_replan", "skill_unavailable")
                else:
                    result = await self._run(foreground, inputs)
            else:
                result = await self._run(foreground, inputs)
            wakeup_kinds = {
                "done": "skill_finished",
                "needs_replan": "skill_needs_replan",
                WAITING_FOR_REWARD: WAITING_FOR_REWARD,
            }
            if self._wakeups is not None and result.status in wakeup_kinds:
                self._wakeups.request(
                    WakeupCause(
                        wakeup_kinds[result.status],
                        result.reason,
                        {
                            "skill": ref.name,
                            "revision": ref.revision,
                            "trace_sequence": self._sequence,
                        },
                    )
                )
            return result
        finally:
            self._running = False

    async def _run(self, foreground: Skill, inputs: dict[str, Any]) -> SkillResult:
        active = None
        pending_event = None
        suspended: list[_Invocation] = []
        kinds = self._kinds
        possible_skills = [foreground, *(reaction.skill for reaction in self._reactions)]
        if self._temporary_reaction is not None:
            kinds = kinds.union(self._temporary_reaction.kinds)
            possible_skills.append(self._temporary_reaction.skill)
        for skill in possible_skills:
            if stop := skill.stop or self._stops.get(skill.name):
                kinds = kinds.union(stop.kinds)
        async with self._player.observe_events(kinds, max_pending=self._max_pending) as events:
            try:
                if foreground.before_dispatch and (
                    reason := foreground.before_dispatch(self._player.snapshot(radius=None))
                ):
                    return SkillResult("needs_replan", reason)
                if reason := self._stop_reason(foreground):
                    return SkillResult("needs_replan", reason)
                active = self._start(self._new_invocation(foreground, inputs=inputs))
                pending_event = asyncio.create_task(anext(events))
                while active is not None:
                    await asyncio.wait(
                        (active.task, pending_event), return_when=asyncio.FIRST_COMPLETED
                    )
                    if active.task.done():
                        invocation = active.invocation
                        cancelled = active.task.cancelled()
                        if cancelled:
                            self._finish_attempt(
                                invocation,
                                "skill_interrupted",
                                "interrupted",
                                reason="skill_cancelled",
                            )
                            result = SkillResult("needs_replan", "skill_cancelled")
                        else:
                            result = active.task.result()
                        active = None
                        if not suspended:
                            return result
                        self._record_skill(
                            "reaction_finished",
                            invocation,
                            status="interrupted" if cancelled else result.status,
                            reason=result.reason,
                        )
                        previous = suspended.pop()
                        if reason := self._stop_reason(previous.skill):
                            return SkillResult("needs_replan", reason)
                        reaction_failed = result.status != "done"
                        active = self._resume(previous, after_reaction_failure=reaction_failed)
                        if active is None:
                            reason = REACTION_INTERRUPTED if reaction_failed else "cannot_resume"
                            return SkillResult("needs_replan", reason)

                    if pending_event.done():
                        event = pending_event.result()
                        pending_event = asyncio.create_task(anext(events))
                        match = self._select(event, active.invocation)
                        if match is None:
                            if reason := self._stop_reason(active.invocation.skill, event):
                                await self._interrupt(
                                    active, reason, trigger_sequence=event.sequence
                                )
                                return SkillResult("needs_replan", reason)
                            continue
                        reaction, state_version = match
                        if reaction is self._temporary_reaction:
                            self._temporary_reaction = None
                        previous, active = active, None
                        bound = (
                            reaction.bind_inputs(event)
                            if reaction.bind_inputs
                            else dict(reaction.inputs)
                        )
                        invocation = self._new_invocation(
                            reaction.skill, reaction.priority, event, inputs=bound
                        )
                        self._record_skill(
                            "reaction_selected",
                            invocation,
                            reaction=reaction.name,
                            inputs=bound,
                            state_version=state_version,
                            preempts=previous.invocation.id,
                        )
                        await self._interrupt(
                            previous, "preempted", by=invocation.id, trigger_sequence=event.sequence
                        )
                        check = invocation.skill.before_dispatch
                        active = (
                            None
                            if check and check(self._player.snapshot(radius=None))
                            else self._start(invocation)
                        )
                        if active is None:
                            active = self._resume(previous.invocation, after_reaction_failure=True)
                            if active is None:
                                return SkillResult("needs_replan", REACTION_INTERRUPTED)
                        else:
                            suspended.append(previous.invocation)
                            if reaction.cooldown:
                                self._last_selected[reaction.name] = (
                                    asyncio.get_running_loop().time()
                                )
                return SkillResult("needs_replan", "precondition")
            except ObservationGap as exc:
                self._record("observation_stale", after=exc.after)
                return SkillResult("needs_replan", "observation_gap")
            finally:
                if pending_event is not None:
                    pending_event.cancel()
                try:
                    if active is not None and not active.task.done():
                        await self._interrupt(active, "scheduler_stopped")
                finally:
                    if pending_event is not None:
                        await asyncio.gather(pending_event, return_exceptions=True)

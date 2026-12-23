"""Durable work plans driven by current, player-visible evidence."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from wowswarm.client.client import ClientError

from .library import SkillRef
from .planner import PlannerWakeups, WakeupCause
from .replay_protocol import WAITING_FOR_REWARD
from .scheduler import ReactionScheduler, SkillResult, Status

type Decision = Literal["satisfied", "ready", "blocked", "unknown", "abandon"]


def _encode_input(value: Any) -> Any:
    if isinstance(value, SkillRef):
        return ["skill_ref", value.name, value.revision]
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("work plan input mappings require string keys")
        return {key: _encode_input(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return ["tuple", [_encode_input(item) for item in value]]
    if isinstance(value, list):
        return ["list", [_encode_input(item) for item in value]]
    return value


def _decode_input(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _decode_input(item) for key, item in value.items()}
    if isinstance(value, list):
        if value[0] == "skill_ref":
            return SkillRef(value[1], value[2])
        if value[0] == "tuple":
            return tuple(_decode_input(item) for item in value[1])
        return [_decode_input(item) for item in value[1]]
    return value


@dataclass(frozen=True, slots=True)
class StepCheck:
    decision: Decision
    reason: str

    def __post_init__(self) -> None:
        if self.decision not in {"satisfied", "ready", "blocked", "unknown", "abandon"}:
            raise ValueError(f"invalid step decision: {self.decision}")


@dataclass(frozen=True, slots=True)
class WorkStep:
    id: str
    skill: SkillRef
    check: str
    inputs: dict[str, Any] = field(default_factory=dict)
    max_attempts: int = 2
    fallback: str | None = None

    def __post_init__(self) -> None:
        if not self.id or not self.check or self.max_attempts < 1:
            raise ValueError("step ID, check and a positive attempt limit are required")


@dataclass(frozen=True, slots=True)
class WorkPlan:
    goal: str
    steps: tuple[WorkStep, ...]

    def __post_init__(self) -> None:
        if (
            not self.goal
            or not self.steps
            or len({step.id for step in self.steps}) != len(self.steps)
        ):
            raise ValueError("a goal and uniquely identified steps are required")


@dataclass(frozen=True, slots=True)
class PlanEvidence:
    step_id: str
    journal_id: str
    event_sequence: int
    state_version: int
    decision: Decision
    reason: str


@dataclass(frozen=True, slots=True)
class PlanState:
    character_guid: str
    plan: WorkPlan
    version: int = 0
    step_index: int = 0
    attempts: int = 0
    outcome_unknown: bool = False
    status: Status = "progress"
    reason: str | None = None
    evidence: PlanEvidence | None = None
    last_result: SkillResult | None = None

    @property
    def current_step(self) -> WorkStep | None:
        if self.step_index == len(self.plan.steps):
            return None
        return self.plan.steps[self.step_index]


class PlanBusyError(RuntimeError):
    """Another runner or plan writer owns this character's plan."""


class WorkPlanStore:
    """A checkpoint log for one character in one realm."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_path = self._path.with_name(self._path.name + ".lock")
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS work_plan_checkpoint (
                    version INTEGER PRIMARY KEY,
                    payload TEXT NOT NULL
                )
            """)

    @contextmanager
    def _claim(self) -> Iterator[None]:
        # Keep the dispatch lock separate from the checkpoint database so each
        # checkpoint can commit before a game action while ownership stays held.
        with closing(sqlite3.connect(self._lock_path, timeout=0)) as lock:
            try:
                lock.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    raise PlanBusyError("the work plan is already in use") from exc
                raise
            yield

    def install(
        self, character_guid: str, plan: WorkPlan, *, replace_after: int | None = None
    ) -> PlanState:
        """Install a plan, or replace a reconciled plan at a specific version."""
        if not character_guid:
            raise ValueError("a character GUID is required")
        with self._claim():
            current = self.load()
            if current is not None:
                if character_guid != current.character_guid:
                    raise ValueError("the plan store belongs to a different character")
                if replace_after is None and current.plan == plan:
                    return current
                if replace_after != current.version or current.outcome_unknown:
                    raise ValueError("the current checkpoint must be reconciled before replacement")
            elif replace_after is not None:
                raise ValueError("there is no plan to replace")
            return self._append(PlanState(character_guid, plan))

    def load(self) -> PlanState | None:
        with closing(sqlite3.connect(self._path)) as db:
            entry = db.execute(
                "SELECT version, payload FROM work_plan_checkpoint ORDER BY version DESC LIMIT 1"
            ).fetchone()
        if entry is None:
            return None
        version, payload = entry
        data = json.loads(payload)
        plan = data.pop("plan")
        steps = []
        for step in plan["steps"]:
            step["skill"] = SkillRef(**step["skill"])
            step["inputs"] = _decode_input(step["inputs"])
            steps.append(WorkStep(**step))
        if data["evidence"] is not None:
            data["evidence"] = PlanEvidence(**data["evidence"])
        if data["last_result"] is not None:
            data["last_result"] = SkillResult(**data["last_result"])
        return PlanState(version=version, plan=WorkPlan(plan["goal"], tuple(steps)), **data)

    def _append(self, state: PlanState) -> PlanState:
        data = asdict(state)
        del data["version"]
        for step, encoded in zip(state.plan.steps, data["plan"]["steps"], strict=True):
            encoded["inputs"] = _encode_input(step.inputs)
        payload = json.dumps(data, allow_nan=False)
        with closing(sqlite3.connect(self._path)) as db, db:
            cursor = db.execute("INSERT INTO work_plan_checkpoint (payload) VALUES (?)", (payload,))
            version = cursor.lastrowid
        assert version is not None
        return replace(state, version=version)


type Reconciler = Callable[[dict, WorkStep], StepCheck]


class WorkPlanRunner:
    """Reconcile and attempt at most one persisted step per call."""

    def __init__(
        self,
        store: WorkPlanStore,
        scheduler: ReactionScheduler,
        checks: Mapping[str, Reconciler],
        *,
        wakeups: PlannerWakeups | None = None,
        on_result: Callable[[WorkStep, SkillResult], None] | None = None,
    ) -> None:
        self._store = store
        self._scheduler = scheduler
        self._checks = dict(checks)
        self._wakeups = wakeups
        self._on_result = on_result
        self._last_wakeup: tuple | None = None

    async def advance(self) -> PlanState:
        with self._store._claim():
            state = self._store.load()
            if state is None:
                raise LookupError("no work plan is installed")
            result = await self._advance(state)
        if self._wakeups is not None:
            self._notify_planner(state, result)
        return result

    async def _advance(self, state: PlanState) -> PlanState:
        previous = state
        step = state.current_step
        if step is None:
            return state
        if step.check not in self._checks:
            return self._checkpoint(
                previous, replace(state, status="needs_replan", reason="check_unavailable")
            )

        state, decision = await self._observe(state, step)
        if decision != "ready":
            return self._checkpoint(previous, state)
        if previous.status == WAITING_FOR_REWARD:
            return self._checkpoint(
                previous, replace(state, status=WAITING_FOR_REWARD, reason=previous.reason)
            )
        if state.attempts >= step.max_attempts:
            return self._checkpoint(
                previous, replace(state, status="needs_replan", reason="attempt_limit")
            )

        # If the task or process dies after this commit, its replacement
        # must reconcile against the game before starting another attempt.
        state = self._save(
            state,
            attempts=state.attempts + 1,
            outcome_unknown=True,
            status="progress",
            reason="attempt_in_flight",
            last_result=None,
        )
        result = await self._scheduler.run(step.skill, **step.inputs)
        if self._on_result is not None:
            self._on_result(step, result)
        state, decision = await self._observe(replace(state, last_result=result), step)
        if decision == "ready":
            if result.status == WAITING_FOR_REWARD:
                state = replace(state, status=WAITING_FOR_REWARD, reason=result.reason)
            elif state.attempts >= step.max_attempts:
                state = replace(state, status="needs_replan", reason="attempt_limit")
            elif result.status == "needs_replan":
                state = replace(state, status="needs_replan", reason=result.reason)
        return self._store._append(state)

    def _checkpoint(self, previous: PlanState, state: PlanState) -> PlanState:
        # A repeated check of the same blocked step should not make an in-flight
        # planner reply stale solely because more observations have arrived.
        old, new = previous.evidence, state.evidence
        comparable = state
        if old is not None and new is not None:
            comparable = replace(
                state,
                evidence=replace(
                    new, event_sequence=old.event_sequence, state_version=old.state_version
                ),
            )
        if comparable == previous:
            return previous
        return self._store._append(state)

    def _notify_planner(self, previous: PlanState, result: PlanState) -> None:
        assert self._wakeups is not None
        if result.status == "progress":
            self._last_wakeup = None
            return
        if result.status == "done" and previous.status == "done":
            return
        signature = (
            result.plan,
            result.step_index,
            result.attempts,
            result.reason,
            result.outcome_unknown,
            result.status,
        )
        if signature == self._last_wakeup:
            return
        self._last_wakeup = signature
        step = result.current_step
        evidence = result.evidence
        kinds = {"done": "plan_finished", WAITING_FOR_REWARD: WAITING_FOR_REWARD}
        self._wakeups.request(
            WakeupCause(
                kinds.get(result.status, "step_blocked"),
                result.reason,
                {
                    "plan_version": result.version,
                    "step_id": step.id
                    if step is not None
                    else evidence.step_id
                    if evidence
                    else None,
                    "fallback": step.fallback if step is not None else None,
                    "outcome_unknown": result.outcome_unknown,
                    "journal_id": evidence.journal_id if evidence is not None else None,
                    "event_sequence": evidence.event_sequence if evidence is not None else None,
                },
            )
        )

    async def _observe(self, state: PlanState, step: WorkStep) -> tuple[PlanState, Decision]:
        try:
            snapshot = await self._scheduler.refresh_snapshot()
        except (ClientError, ConnectionError, TimeoutError):
            return replace(state, status="progress", reason="observation_unavailable"), "unknown"
        if snapshot["character"]["guid"] != state.character_guid:
            raise ValueError("the active character does not own this work plan")

        result = self._checks[step.check](snapshot, step)
        evidence = PlanEvidence(
            step.id,
            snapshot["journal_id"],
            snapshot["event_sequence"],
            snapshot["state_version"],
            result.decision,
            result.reason,
        )
        state = replace(state, reason=result.reason, evidence=evidence)
        if result.decision == "satisfied":
            next_step = state.step_index + 1
            state = replace(
                state,
                step_index=next_step,
                attempts=0,
                outcome_unknown=False,
                status="done" if next_step == len(state.plan.steps) else "progress",
            )
        elif result.decision == "ready":
            state = replace(state, outcome_unknown=False, status="progress")
        elif result.decision == "abandon":
            state = replace(state, outcome_unknown=False, status="needs_replan")
        else:
            state = replace(state, status="needs_replan")
        return state, result.decision

    def _save(self, state: PlanState, **changes: Any) -> PlanState:
        return self._store._append(replace(state, **changes))

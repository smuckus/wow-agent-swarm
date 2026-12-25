"""Coalesce decision-worthy events and run planner inference independently."""

from __future__ import annotations

import asyncio
import inspect
import math
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType

from wowswarm.client.events import ObservationEvent, ObservationGap, ObservationStream
from wowswarm.inference import InferenceError, InferenceUnavailable, ModelBackend, ModelReply
from wowswarm.inference.admission import InferenceAdmission, InferenceDeadline
from wowswarm.player import PlayerAPI

from .telemetry import AgentTelemetry


@dataclass(frozen=True, slots=True)
class WakeupCause:
    kind: str
    reason: str | None = None
    evidence: Mapping[str, str | int | bool | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", MappingProxyType(dict(self.evidence)))


@dataclass(frozen=True, slots=True)
class PlannerWakeup:
    id: int
    count: int
    causes: tuple[WakeupCause, ...]


@dataclass(frozen=True, slots=True)
class PlannerPrompt:
    messages: list[dict]
    input_tokens: int
    max_input_tokens: int
    max_output_tokens: int

    def __post_init__(self) -> None:
        if not 0 < self.input_tokens <= self.max_input_tokens or self.max_output_tokens < 1:
            raise ValueError("planner prompt exceeds its token budget")


type PlannerMessages = list[dict] | PlannerPrompt


class PlannerWakeups:
    """One planner call at a time, with one bounded accumulator for new reasons."""

    def __init__(
        self,
        backend: ModelBackend,
        messages: Callable[[PlannerWakeup], PlannerMessages | Awaitable[PlannerMessages]],
        on_reply: Callable[[PlannerWakeup, ModelReply], Awaitable[None]],
        *,
        player: PlayerAPI | None = None,
        observation_kinds: Iterable[str] = (),
        relevant: Callable[[ObservationEvent], bool] | None = None,
        coalesce_for: float = 0.2,
        min_interval: float = 30.0,
        retry_after: float = 30.0,
        max_causes: int = 16,
        max_pending_observations: int = 256,
        telemetry: AgentTelemetry | None = None,
        admission: InferenceAdmission | None = None,
        agent: str = "",
        on_admitted: Callable[[float], None] | None = None,
        decision_trigger: str | None = None,
    ) -> None:
        timings = (coalesce_for, min_interval, retry_after)
        if any(not math.isfinite(value) or value < 0 for value in timings) or retry_after == 0:
            raise ValueError("planner timings must be finite and retry_after must be positive")
        if max_causes < 1 or max_pending_observations < 1:
            raise ValueError("planner buffer limits must be positive")
        self._kinds = tuple(observation_kinds)
        if self._kinds and player is None:
            raise ValueError("a player is required for observation wakeups")
        self._backend = telemetry.wrap_backend(backend, kind="planner") if telemetry else backend
        self._messages = messages
        self._on_reply = on_reply
        self._player = player
        self._relevant = relevant
        self._coalesce_for = coalesce_for
        self._min_interval = min_interval
        self._retry_after = retry_after
        self._max_causes = max_causes
        self._max_pending_observations = max_pending_observations
        self._causes: dict[str, WakeupCause] = {}
        self._count = 0
        self._next_id = 0
        self._flush_at = 0.0
        self._eligible_at = 0.0
        self._ready = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._observer: asyncio.Task | None = None
        self._stream: ObservationStream | None = None
        self._trace: deque[dict] = deque(maxlen=256)
        self._admission = admission
        self._agent = agent
        self._on_admitted = on_admitted
        self._decision_trigger = decision_trigger

    @property
    def trace(self) -> list[dict]:
        return [record.copy() for record in self._trace]

    def request(self, cause: WakeupCause) -> None:
        """Submit evidence from the event loop without awaiting inference."""
        record = "planner_wakeup_coalesced" if self._count else "planner_wakeup_requested"
        if not self._count:
            self._flush_at = asyncio.get_running_loop().time() + self._coalesce_for
        self._count += 1
        self._remember(cause)
        self._trace.append({"kind": record, "cause": cause.kind, "count": self._count})
        # A single-step consumer needs the result of its foreground action first.
        # Keep notifications as evidence until that consumer requests a decision.
        if self._decision_trigger is None or cause.kind == self._decision_trigger:
            self._ready.set()

    def _remember(self, cause: WakeupCause) -> None:
        if cause.kind in self._causes:
            del self._causes[cause.kind]
        elif len(self._causes) >= self._max_causes:
            observation = next(
                (kind for kind in self._causes if kind.startswith("observation:")), None
            )
            if observation is None and cause.kind.startswith("observation:"):
                return
            replaceable = next((k for k in self._causes if k != self._decision_trigger), None)
            if replaceable is None:
                return
            del self._causes[observation or replaceable]
        self._causes[cause.kind] = cause

    async def __aenter__(self) -> PlannerWakeups:
        if self._worker is not None:
            raise RuntimeError("planner wakeups are already running")
        if self._player is not None and self._kinds:
            self._stream = self._player.observe_events(
                self._kinds, max_pending=self._max_pending_observations
            )
            self._observer = asyncio.create_task(self._observe(), name="planner-observations")
        self._worker = asyncio.create_task(self._run(), name="planner-wakeups")
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._stream is not None:
            self._stream.close()
        tasks = [task for task in (self._observer, self._worker) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._observer = self._worker = None
        self._stream = None

    async def restart_request_worker(self) -> None:
        """Cancel an overdue request without stopping the observation stream."""
        if self._worker is None:
            raise RuntimeError("planner wakeups are not running")
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)
        self._worker = asyncio.create_task(self._run(), name="planner-wakeups")

    async def _observe(self) -> None:
        assert self._player is not None and self._stream is not None
        while True:
            try:
                async with self._stream as stream:
                    async for event in stream:
                        if self._relevant is None or self._relevant(event):
                            self.request(
                                WakeupCause(
                                    f"observation:{event.kind}",
                                    evidence={
                                        "journal_id": event.journal_id,
                                        "event_sequence": event.sequence,
                                        "state_version": event.state_version,
                                    },
                                )
                            )
                return
            except ObservationGap as exc:
                self.request(WakeupCause("observation_gap", evidence={"after": exc.after}))
                self._stream = self._player.observe_events(
                    self._kinds, max_pending=self._max_pending_observations
                )
            except Exception as exc:
                self._trace.append({"kind": "planner_observation_failed", "reason": str(exc)})
                return

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            await self._ready.wait()
            delay = max(self._flush_at, self._eligible_at) - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            wakeup = None
            admission = (
                self._admission.lease(self._agent, planner=True)
                if self._admission
                else nullcontext()
            )
            try:
                async with admission as slot:
                    # Leave the accumulator open until the agent gets its slot.
                    self._next_id += 1
                    wakeup = PlannerWakeup(self._next_id, self._count, tuple(self._causes.values()))
                    self._count = 0
                    self._causes.clear()
                    self._ready.clear()
                    self._eligible_at = loop.time() + self._min_interval
                    if self._on_admitted is not None:
                        self._on_admitted(slot.queue_seconds if slot else 0)
                    assembled = self._messages(wakeup)
                    prompt = await assembled if inspect.isawaitable(assembled) else assembled
                    if slot:
                        reply = await slot.run(partial(self._complete, wakeup, prompt))
                    else:
                        reply = await self._complete(wakeup, prompt)
            except (InferenceUnavailable, TimeoutError) as exc:
                self._trace.append(
                    {
                        "kind": "planner_deadline"
                        if isinstance(exc, InferenceDeadline)
                        else "planner_unavailable",
                        "wakeup": self._next_id,
                        "reason": str(exc),
                    }
                )
                if wakeup is not None:
                    newer = tuple(self._causes.values())
                    self._causes.clear()
                    for cause in (*wakeup.causes, *newer):
                        self._remember(cause)
                    self._count += wakeup.count
                self._eligible_at = max(self._eligible_at, loop.time() + self._retry_after)
                self._ready.set()
                continue
            except Exception as exc:
                self._trace.append(
                    {"kind": "planner_failed", "wakeup": self._next_id, "reason": str(exc)}
                )
                continue

            try:
                await self._on_reply(wakeup, reply)
            except Exception as exc:
                self._trace.append(
                    {"kind": "planner_reply_failed", "wakeup": wakeup.id, "reason": str(exc)}
                )
            else:
                self._trace.append({"kind": "planner_finished", "wakeup": wakeup.id})

    async def _complete(self, wakeup: PlannerWakeup, prompt: PlannerMessages) -> ModelReply:
        record = {"kind": "planner_started", "wakeup": wakeup.id, "count": wakeup.count}
        if isinstance(prompt, list):
            self._trace.append(record)
            return await self._backend.complete(prompt)
        self._trace.append(
            {
                **record,
                "input_tokens": prompt.input_tokens,
                "max_input_tokens": prompt.max_input_tokens,
                "max_output_tokens": prompt.max_output_tokens,
            }
        )
        reply = await self._backend.complete(prompt.messages, max_tokens=prompt.max_output_tokens)
        for name, limit in (
            ("prompt_tokens", prompt.max_input_tokens),
            ("completion_tokens", prompt.max_output_tokens),
        ):
            tokens = reply.usage.get(name)
            if isinstance(tokens, int) and tokens > limit:
                raise InferenceError(f"planner backend reported {tokens} {name}, budget {limit}")
        return reply

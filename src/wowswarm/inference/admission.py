"""One bounded, planner-first admission queue for a fleet sharing inference."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal

from .backend import InferenceUnavailable, ModelBackend, ModelReply

type BackgroundLane = Literal["learning", "map_search", "social", "consultation"]
type AdmissionKey = tuple[str, bool, BackgroundLane | None]


class AdmissionQueueFull(InferenceUnavailable):
    """This request can retry once another request leaves the queue."""


class InferenceDeadline(InferenceUnavailable):
    """The admitted slot reached its wall-clock deadline."""


@dataclass(slots=True)
class AdmissionLease:
    queue_seconds: float
    deadline: float
    on_timeout: Callable[[], None]
    used: bool = False

    async def run[T](self, query: Callable[[], Awaitable[T]]) -> T:
        if self.used:
            raise RuntimeError("an admission slot serves one request")
        self.used = True
        limit = asyncio.timeout_at(self.deadline)
        try:
            async with limit:
                return await query()
        except TimeoutError as exc:
            if not limit.expired():
                raise
            self.on_timeout()
            raise InferenceDeadline("admitted inference exceeded its deadline") from exc


class InferenceAdmission:
    def __init__(
        self,
        *,
        slots: int = 2,
        agents: int = 10,
        background_wait: float = 120,
        planner_slots: int | None = None,
        planner_timeout: float = 20,
        background_timeout: float = 60,
        observe: Callable[..., None] | None = None,
    ) -> None:
        if planner_slots is None:
            planner_slots = slots
        timings = (background_wait, planner_timeout, background_timeout)
        if (
            slots < 1
            or agents < 1
            or not 1 <= planner_slots <= slots
            or any(not math.isfinite(value) or value <= 0 for value in timings)
        ):
            raise ValueError("admission limits must be positive and finite")
        self.slots = slots
        self.agents = agents
        self.planner_slots = planner_slots
        self.background_wait = background_wait
        self.planner_timeout = planner_timeout
        self.background_timeout = background_timeout
        self.observe = observe
        self._pending: dict[AdmissionKey, tuple[float, asyncio.Future]] = {}
        self._active: set[AdmissionKey] = set()

    def snapshot(self) -> dict[str, int]:
        return {
            "planner_queued": sum(planner for _, planner, _ in self._pending),
            "background_queued": sum(not planner for _, planner, _ in self._pending),
            "planner_active": sum(planner for _, planner, _ in self._active),
            "background_active": sum(not planner for _, planner, _ in self._active),
        }

    def _notify(self, event: str) -> None:
        if self.observe is not None:
            self.observe(event, **self.snapshot())

    def _drain(self) -> None:
        while len(self._active) < self.slots:
            eligible = [key for key in self._pending if key not in self._active]
            planner = (
                next((key for key in eligible if key[1]), None)
                if sum(role for _, role, _ in self._active) < self.planner_slots
                else None
            )
            background = None
            if not any(not planner for _, planner, _ in self._active):
                background = next((key for key in eligible if not key[1]), None)
            now = asyncio.get_running_loop().time()
            if background and (
                planner is None or now - self._pending[background][0] >= self.background_wait
            ):
                key = background
            else:
                key = planner
            if key is None:
                return
            queued, future = self._pending.pop(key)
            if not future.cancelled():
                self._active.add(key)
                timeout = self.planner_timeout if key[1] else self.background_timeout
                future.set_result(
                    AdmissionLease(
                        now - queued,
                        now + timeout,
                        lambda: self._notify("deadline"),
                    )
                )
                self._notify("admitted")

    def _release(self, key) -> None:
        self._active.remove(key)
        self._notify("released")
        self._drain()

    @asynccontextmanager
    async def lease(
        self,
        agent: str,
        *,
        planner: bool,
        lane: BackgroundLane = "learning",
    ):
        if lane not in ("learning", "map_search", "social", "consultation"):
            raise ValueError("unknown background inference lane")
        key = (agent, planner, None if planner else lane)
        if key in self._pending:
            self._notify("duplicate_request")
            raise AdmissionQueueFull("this agent already has a request waiting in this lane")
        if sum(other[1:] == key[1:] for other in self._pending) >= self.agents:
            self._notify("queue_full")
            raise AdmissionQueueFull("the fleet admission queue is full for this lane")
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._pending[key] = (loop.time(), future)
        self._notify("queued")
        self._drain()
        try:
            slot = await future
        except asyncio.CancelledError:
            pending = self._pending.pop(key, None)
            if pending is None and key in self._active:
                self._release(key)
            else:
                self._notify("withdrawn")
                self._drain()
            raise
        try:
            yield slot
        finally:
            self._release(key)


class BackgroundBackend:
    """Admit each reflection or authoring attempt separately, including retries."""

    def __init__(
        self,
        backend: ModelBackend,
        admission: InferenceAdmission,
        agent: str,
        role: str,
        record: Callable[..., None],
    ) -> None:
        self.backend = backend
        self.admission = admission
        self.agent = agent
        self.role = role
        self.record = record

    async def complete(self, messages: list[dict], *, max_tokens: int | None = None) -> ModelReply:
        options = {} if max_tokens is None else {"max_tokens": max_tokens}
        async with self.admission.lease(self.agent, planner=False) as slot:
            self.record("inference_admitted", role=self.role, queue_seconds=slot.queue_seconds)
            return await slot.run(lambda: self.backend.complete(messages, **options))


class ProcessSocialAdmission:
    """FIFO for process-isolated CPU planners sharing social and consultation inference.

    A ticket has no character identity or payload. Each live owner holds a
    kernel lock, so another worker can recover the queue after a crash.
    """

    def __init__(self, directory, timeout=155):
        self.directory = directory
        self.timeout = timeout

    @asynccontextmanager
    async def lease(self, agent, *, planner, lane):
        import fcntl
        import time
        import uuid

        if planner or lane not in ("social", "consultation"):
            raise ValueError("only social and consultation calls use this fleet gate")
        self.directory.mkdir(exist_ok=True)
        loop = asyncio.get_running_loop()
        start = loop.time()
        token = uuid.uuid4().hex
        scratch = self.directory / token
        with scratch.open("xb") as handle, (self.directory / "slot").open("a") as slot:
            fcntl.flock(handle, fcntl.LOCK_EX)
            ticket = self.directory / f"{time.monotonic_ns():020}-{token}.ticket"
            scratch.rename(ticket)
            try:
                while True:
                    first = min(self.directory.glob("*.ticket"))
                    try:
                        if first == ticket:
                            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        with first.open("rb") as older:
                            fcntl.flock(older, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            first.unlink(missing_ok=True)
                    except FileNotFoundError:
                        continue
                    except BlockingIOError:
                        await asyncio.sleep(0.2)
                now = loop.time()
                yield AdmissionLease(now - start, now + self.timeout, lambda: None)
            finally:
                ticket.unlink(missing_ok=True)

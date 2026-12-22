"""One bounded, planner-first admission queue for a fleet sharing inference."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .backend import InferenceUnavailable, ModelBackend, ModelReply


class AdmissionQueueFull(InferenceUnavailable):
    """This request can retry once another request leaves the queue."""


@dataclass(slots=True)
class AdmissionLease:
    queue_seconds: float
    request: asyncio.Task | None = None

    async def run[T](self, query: Callable[[], Awaitable[T]]) -> T:
        if self.request is not None:
            raise RuntimeError("an admission slot serves one request")

        async def serve() -> T:
            return await query()

        self.request = asyncio.create_task(serve())
        # HTTP work may still be running after its caller has disconnected.
        return await asyncio.shield(self.request)


class InferenceAdmission:
    def __init__(
        self, *, slots: int = 2, agents: int = 10, background_wait: float = 120,
        observe: Callable[..., None] | None = None,
    ) -> None:
        if slots < 1 or agents < 1 or background_wait <= 0:
            raise ValueError("admission limits must be positive")
        self.slots = slots
        self.agents = agents
        self.background_wait = background_wait
        self.observe = observe
        self._pending: dict[tuple[str, bool], tuple[float, asyncio.Future]] = {}
        self._active: set[tuple[str, bool]] = set()

    def snapshot(self) -> dict[str, int]:
        return {
            "planner_queued": sum(planner for _, planner in self._pending),
            "background_queued": sum(not planner for _, planner in self._pending),
            "planner_active": sum(planner for _, planner in self._active),
            "background_active": sum(not planner for _, planner in self._active),
        }

    def _notify(self, event: str) -> None:
        if self.observe is not None:
            self.observe(event, **self.snapshot())

    def _drain(self) -> None:
        while len(self._active) < self.slots:
            eligible = [key for key in self._pending if key not in self._active]
            planner = next((key for key in eligible if key[1]), None)
            background = None
            if not any(not key[1] for key in self._active):
                background = next((key for key in eligible if not key[1]), None)
            now = asyncio.get_running_loop().time()
            if background and (planner is None or now - self._pending[background][0]
                               >= self.background_wait):
                key = background
            else:
                key = planner
            if key is None:
                return
            queued, future = self._pending.pop(key)
            if not future.cancelled():
                self._active.add(key)
                future.set_result(AdmissionLease(now - queued))
                self._notify("admitted")

    def _release(self, key, request=None) -> None:
        if request is not None and not request.cancelled():
            request.exception()
        self._active.remove(key)
        self._notify("released")
        self._drain()

    @asynccontextmanager
    async def lease(self, agent: str, *, planner: bool):
        key = (agent, planner)
        if key in self._pending or sum(role == planner for _, role in self._pending) >= self.agents:
            raise AdmissionQueueFull("the fleet admission queue is full for this request")
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._pending[key] = (loop.time(), future)
        self._notify("queued")
        self._drain()
        try:
            slot = await future
        except asyncio.CancelledError:
            pending = self._pending.pop(key, None)
            if pending is None and key in self._active and not future.cancelled():
                self._release(key)
            else:
                self._notify("withdrawn")
                self._drain()
            raise
        try:
            yield slot
        finally:
            if slot.request is not None and not slot.request.done():
                slot.request.add_done_callback(lambda request: self._release(key, request))
            else:
                self._release(key, slot.request)


class BackgroundBackend:
    """Admit each reflection or authoring attempt separately, including retries."""

    def __init__(
        self, backend: ModelBackend, admission: InferenceAdmission, agent: str, role: str,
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

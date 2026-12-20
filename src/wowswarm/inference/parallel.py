"""Bounded admission to a shared, continuously batching inference endpoint."""

from __future__ import annotations

import asyncio

from .backend import InferenceUnavailable, ModelBackend, ModelReply


class ParallelBackend:
    """Share one endpoint across planner workers on the same event loop."""

    def __init__(
        self, backend: ModelBackend, *, max_in_flight: int = 5, max_queued: int = 5
    ) -> None:
        if max_in_flight < 1 or max_queued < 0:
            raise ValueError("in-flight limit must be positive and queue limit non-negative")
        self._backend = backend
        self._slots = asyncio.BoundedSemaphore(max_in_flight)
        self._capacity = max_in_flight + max_queued
        self._outstanding = 0
        self._in_flight = 0

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def queued(self) -> int:
        return self._outstanding - self._in_flight

    async def complete(self, messages: list[dict], *, max_tokens: int | None = None) -> ModelReply:
        if self._outstanding >= self._capacity:
            raise InferenceUnavailable("the shared inference queue is full")
        self._outstanding += 1
        try:
            await self._slots.acquire()
        except BaseException:
            self._outstanding -= 1
            raise

        self._in_flight += 1
        options = {} if max_tokens is None else {"max_tokens": max_tokens}

        async def serve() -> ModelReply:
            return await self._backend.complete(messages, **options)

        request = asyncio.create_task(serve())
        request.add_done_callback(self._retire)
        # A caller may leave while a threaded HTTP request is still running.
        # Hold its slot until the backend finishes serving it.
        return await asyncio.shield(request)

    def _retire(self, request: asyncio.Task[ModelReply]) -> None:
        self._in_flight -= 1
        self._outstanding -= 1
        self._slots.release()
        if not request.cancelled():
            request.exception()  # Consume an error if the caller already left.

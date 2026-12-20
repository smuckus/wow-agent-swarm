"""Bounded, ordered delivery of player-visible journal observations."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from wowswarm.client.journal import Journal


def player_visible(entry: dict) -> bool:
    if entry["kind"] in ("channel_joined", "channel_sent"):
        return False
    return entry["kind"] != "chat" or entry.get("chat_type") in ("say", "monster_say")


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class ObservationEvent:
    kind: str
    sequence: int
    state_version: int
    source: str
    t: float
    data: Mapping[str, Any]
    schema_version: int = 1
    journal_id: str | None = None

    @classmethod
    def from_entry(cls, entry: dict) -> ObservationEvent:
        data = {
            key: value
            for key, value in entry.items()
            if key not in {"kind", "sequence", "state_version", "event_source", "t", "journal_id"}
        }
        return cls(
            entry["kind"],
            entry["sequence"],
            entry["state_version"],
            entry["event_source"],
            entry["t"],
            _freeze(data),
            journal_id=entry.get("journal_id"),
        )


class ObservationGap(RuntimeError):
    """The stream cannot continue from the requested or last delivered cursor."""

    def __init__(self, after: int) -> None:
        self.after = after
        super().__init__(f"observations unavailable after sequence {after}")


class ObservationStream(AsyncIterator[ObservationEvent]):
    def __init__(
        self,
        journal: Journal,
        kinds: Iterable[str] | None,
        after: int | None,
        max_pending: int,
    ) -> None:
        if max_pending < 1:
            raise ValueError("max_pending must be positive")
        self._kinds = frozenset(kinds) if kinds is not None else None
        self._queue: asyncio.Queue[dict | None] = asyncio.Queue(max_pending)
        self._closed = False
        self._overflow = False
        self._after = journal.sequence if after is None else after
        if not 0 <= self._after <= journal.sequence:
            raise ValueError("after must be a sequence from this client")
        if self._after < journal.oldest_sequence - 1:
            raise ObservationGap(self._after)
        self._unsubscribe = journal.subscribe(self._enqueue)
        if after is not None:
            for entry in journal.query(after=after):
                self._enqueue(entry)

    def _enqueue(self, entry: dict) -> None:
        if self._closed or self._overflow or not player_visible(entry):
            return
        if self._kinds is not None and entry["kind"] not in self._kinds:
            return
        try:
            self._queue.put_nowait(entry)
        except asyncio.QueueFull:
            self._overflow = True
            self._unsubscribe()

    async def __anext__(self) -> ObservationEvent:
        if self._closed:
            raise StopAsyncIteration
        if self._queue.empty() and self._overflow:
            self.close()
            raise ObservationGap(self._after)
        entry = await self._queue.get()
        if self._closed or entry is None:
            raise StopAsyncIteration
        self._after = entry["sequence"]
        return ObservationEvent.from_entry(entry)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._unsubscribe()
        if self._queue.empty():
            self._queue.put_nowait(None)

    async def __aenter__(self) -> ObservationStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.close()


type Callback[Event] = Callable[[Event], None | Awaitable[None]]


async def invoke_callback[Event](callback: Callback[Event], event: Event) -> None:
    """Run plain callbacks in a thread; coroutine callbacks can use the live API."""
    if inspect.iscoroutinefunction(callback):
        await callback(event)
    else:
        result = await asyncio.to_thread(callback, event)
        if inspect.isawaitable(result):
            await result


class CallbackSubscription:
    """Owns a callback worker and exposes its terminal error through wait()."""

    def __init__(self, stream: ObservationStream, callback: Callback[ObservationEvent]) -> None:
        self._stream = stream
        self._task = asyncio.create_task(self._run(callback), name="observation-callback")

    async def _run(self, callback: Callback[ObservationEvent]) -> Exception | None:
        async with self._stream:
            try:
                async for event in self._stream:
                    await invoke_callback(callback, event)
            except Exception as exc:
                return exc
        return None

    async def wait(self) -> None:
        if error := await asyncio.shield(self._task):
            raise error

    async def __aenter__(self) -> CallbackSubscription:
        return self

    async def __aexit__(self, exc_type: object, *_exc: object) -> None:
        self._stream.close()
        if exc_type is None:
            await self.wait()
        else:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


@dataclass(frozen=True, slots=True)
class ConditionEvent:
    kind: str
    active: bool
    state_version: int
    cause: ObservationEvent

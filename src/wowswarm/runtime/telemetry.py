"""Bounded journal and live inference telemetry for an agent runtime."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from wowswarm.client.events import player_visible
from wowswarm.client.telemetry import publish, snapshot
from wowswarm.inference import ModelBackend
from wowswarm.inference.stream import InferenceStreamBackend

JOURNAL_LIMIT = 50
JOURNAL_KIND_LIMIT = 48
JOURNAL_TEXT_LIMIT = 240

_JOURNAL_EXCLUDED = {
    "action_returned",
    "action_sent",
    "appeared",
    "client_error",
    "connected",
    "cooldown_cleared",
    "cooldown_started",
    "dialog",
    "disappeared",
    "disconnected",
    "entity_moved",
    "move_finished",
    "move_sample",
    "move_started",
    "npc_text",
    "quest_info",
    "quest_log",
    "questgiver_status",
    "reconnected",
    "spellbook",
    "unit_changed",
    "unit_target_changed",
    "unparsed",
}
_JOURNAL_DETAIL_KEYS = (
    "action",
    "amount",
    "channel",
    "chat_type",
    "copper",
    "damage",
    "entry",
    "health",
    "item",
    "map",
    "message",
    "name",
    "quest_id",
    "reason",
    "result",
    "sender",
    "spell",
    "status",
    "subject",
    "target",
    "title",
    "type",
    "xp",
    "zone",
)


def _short_text(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


def _journal_text(event: dict) -> str:
    kind = event["kind"]
    if kind == "chat":
        sender = _short_text(event.get("sender") or "Unknown", 32)
        chat_type = _short_text(event.get("chat_type") or "chat", 16)
        channel = _short_text(event.get("channel") or "", 32)
        where = chat_type + (f" {channel}" if channel else "")
        message = _short_text(event.get("message") or "", JOURNAL_TEXT_LIMIT)
        return f"{sender} [{where}]: {message}"
    if kind == "said":
        return "Said: " + _short_text(event.get("message") or "", JOURNAL_TEXT_LIMIT)
    details = []
    for key in _JOURNAL_DETAIL_KEYS:
        value = event.get(key)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            text = _short_text(value, 64)
            if text:
                details.append(f"{key}={text}")
    text = kind.replace("_", " ")
    if details:
        text += ": " + ", ".join(details[:5])
    return text


class AgentTelemetry:
    """Collect player-visible journal entries and streamed model calls."""

    def __init__(self, *, journal_limit: int = JOURNAL_LIMIT) -> None:
        if type(journal_limit) is not int or journal_limit < 1:
            raise ValueError("journal_limit must be a positive integer")
        self._journal: deque[dict] = deque(maxlen=journal_limit)
        self._journal_sequence = 0
        self._inference: dict = {"active": None, "recent": []}
        self._learning: dict | None = None
        self._lock = threading.RLock()
        self._unsubscribe: Callable[[], None] | None = None

    @classmethod
    @contextlib.asynccontextmanager
    async def session(cls, client, dashboard_url: str | None):
        """Share one collector and publisher when a runtime uses a fixture client."""
        existing = getattr(client, "_agent_telemetry_session", None)
        if existing is not None:
            yield existing
            return
        telemetry = cls().attach(client)
        client._agent_telemetry_session = telemetry
        publisher = (
            asyncio.create_task(
                telemetry.publish_loop(client, dashboard_url), name="agent-telemetry"
            )
            if dashboard_url
            else None
        )
        try:
            yield telemetry
        finally:
            if publisher is not None:
                publisher.cancel()
                await asyncio.gather(publisher, return_exceptions=True)
            telemetry.detach()
            del client._agent_telemetry_session

    def attach(self, client) -> AgentTelemetry:
        """Subscribe to a client journal and seed the feed with retained events."""
        self.detach()
        journal = getattr(client, "journal", None)
        events = getattr(journal, "events", ())
        for event in list(events)[-(self._journal.maxlen or JOURNAL_LIMIT) * 2 :]:
            if isinstance(event, dict):
                self.observe_journal(event)
        subscribe = getattr(journal, "subscribe", None)
        if callable(subscribe):
            self._unsubscribe = subscribe(self.observe_journal)
        return self

    def detach(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            with contextlib.suppress(Exception):
                unsubscribe()

    def observe_journal(self, event: dict) -> None:
        """Summarize one client fact without retaining raw payloads."""
        kind = event.get("kind")
        observed = event.get("t")
        if (
            not isinstance(kind, str)
            or not kind
            or kind in _JOURNAL_EXCLUDED
            or type(observed) not in (int, float)
            or not math.isfinite(observed)
            or not player_visible(event)
        ):
            return
        with self._lock:
            self._journal_sequence += 1
            self._journal.append(
                {
                    "seq": self._journal_sequence,
                    "t": float(observed),
                    "kind": kind[:JOURNAL_KIND_LIMIT],
                    "text": _short_text(_journal_text(event), JOURNAL_TEXT_LIMIT),
                }
            )

    def set_inference(self, state: dict) -> None:
        """Retain the latest active/recent calls published by InferenceStreamBackend."""
        if not isinstance(state, dict):
            return
        active = state.get("active")
        recent = state.get("recent")
        with self._lock:
            outcomes = {
                call["id"]: call["action_result"]
                for call in self._inference["recent"]
                if "action_result" in call
            }
            calls = (
                [copy.deepcopy(call) for call in recent[-4:] if isinstance(call, dict)]
                if isinstance(recent, list)
                else []
            )
            for call in calls:
                if call.get("id") in outcomes:
                    call["action_result"] = outcomes[call["id"]]
            self._inference = {
                "active": copy.deepcopy(active) if isinstance(active, dict) else None,
                "recent": calls,
            }

    def record_action_result(self, call_id: int | None, status: str, reason: str = "") -> None:
        """Put an executed or rejected decision on its originating planner call."""
        if call_id is None:
            return
        with self._lock:
            for call in self._inference["recent"]:
                if call.get("id") == call_id:
                    call["action_result"] = {
                        "status": status[:32],
                        "reason": _short_text(reason, 300),
                    }
                    return

    def wrap_backend(
        self, backend: ModelBackend, *, kind: str = "planner"
    ) -> InferenceStreamBackend:
        """Attach live streaming observation to a runtime model backend."""
        with self._lock:
            self._inference = {"active": None, "recent": []}
        return InferenceStreamBackend(backend, kind=kind, on_update=self.set_inference)

    def journal(self) -> list[dict]:
        with self._lock:
            return [event.copy() for event in self._journal]

    def llm(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._inference)

    def set_learning(self, state: dict) -> None:
        """Publish a bounded learning report supplied by the agent's evaluator."""
        with self._lock:
            self._learning = copy.deepcopy(state)

    def fields(self) -> dict:
        with self._lock:
            fields = {"journal": self.journal(), "llm": self.llm()}
            if self._learning is not None:
                fields["learning"] = copy.deepcopy(self._learning)
            return fields

    def report(self, client) -> dict:
        """Return one character snapshot with this runtime's Agent-page fields."""
        return {**snapshot(client), **self.fields()}

    async def publish_loop(
        self,
        client,
        url: str,
        *,
        interval: float = 1.0,
    ) -> None:
        """Publish the newest state without queuing or blocking gameplay."""
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("telemetry interval must be positive")
        while not client.closed.is_set():
            started = time.monotonic()
            with contextlib.suppress(Exception):
                await publish(url, self.report(client))
            delay = max(0.0, interval - (time.monotonic() - started))
            close = getattr(client.closed, "wait", None)
            if callable(close):
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(close(), delay)
            else:
                await asyncio.sleep(delay)

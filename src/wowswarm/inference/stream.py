"""Bounded live inference observations published through an explicit callback."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import time
from collections.abc import Callable
from dataclasses import replace

from wowswarm.inference.backend import ModelBackend, ModelReply

MAX_ACTIVE_TEXT = 6000
MAX_RECENT_TEXT = 2500
MAX_ACTIVE_INPUT = 3000
MAX_RECENT_INPUT = 1800
MAX_RECENT_CALLS = 4
STREAM_UPDATE_INTERVAL_S = 0.1


def _clip_tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[-limit:]


def _clip_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = max(1, limit * 2 // 3)
    tail = max(1, limit - head - 1)
    return text[:head] + "…" + text[-tail:]


def _input_text(messages: list[dict]) -> str:
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        if content is not None:
            return str(content)
    return ""


def _uint(value) -> int:
    return int(value) if isinstance(value, int) and 0 <= value < 2**32 else 0


class InferenceStreamBackend:
    """Track active and recent model calls, publishing immutable snapshots."""

    def __init__(
        self,
        backend: ModelBackend,
        *,
        kind: str = "inference",
        on_update: Callable[[dict], None] | None = None,
    ) -> None:
        self.backend = backend
        self.kind = kind[:32] if isinstance(kind, str) and kind else "inference"
        self.on_update = on_update
        self._next_id = 1
        self._state: dict = {"active": None, "recent": []}

    def snapshot(self) -> dict:
        """Return a detached copy of the current active and recent calls."""
        return copy.deepcopy(self._state)

    def _publish(self) -> None:
        if self.on_update is None:
            return
        with contextlib.suppress(Exception):
            # Observability is best effort and must never break inference.
            self.on_update(self.snapshot())

    def _model(self) -> str:
        settings = getattr(self.backend, "settings", None)
        return str(getattr(settings, "model", "") or "")[:80]

    def _update_active(self, call_id: int, text: str, duration: float) -> None:
        state = self._state
        active = state.get("active")
        if isinstance(active, dict) and active.get("id") == call_id:
            active["text"] = text
            active["duration_seconds"] = duration
            active["updated_at"] = time.time()
            self._publish()

    def _finish(
        self,
        call_id: int,
        text: str,
        status: str,
        started: float,
        *,
        reply: ModelReply | None = None,
        error: str = "",
    ) -> None:
        state = self._state
        active = state.get("active")
        active = active if isinstance(active, dict) else {}
        usage = reply.usage if reply is not None and isinstance(reply.usage, dict) else {}
        completed_at = time.time()
        entry = {
            "id": call_id,
            "kind": str(active.get("kind", "inference"))[:32],
            "model": str((reply.model if reply is not None else None) or active.get("model") or "")[
                :80
            ],
            "status": status,
            "input": _clip_middle(str(active.get("input") or ""), MAX_RECENT_INPUT),
            "text": _clip_tail(text, MAX_RECENT_TEXT),
            "duration_seconds": round(max(0.0, time.monotonic() - started), 2),
            "prompt_tokens": _uint(usage.get("prompt_tokens")),
            "completion_tokens": _uint(usage.get("completion_tokens")),
            "finish_reason": str((reply.finish_reason if reply is not None else None) or "")[:32],
            "error": error[:300],
            "started_at": float(active.get("started_at") or completed_at),
            "updated_at": completed_at,
        }
        if isinstance(state.get("active"), dict) and state["active"].get("id") == call_id:
            state["active"] = None
        recent = state.setdefault("recent", [])
        if not isinstance(recent, list):
            recent = state["recent"] = []
        recent.append(entry)
        del recent[:-MAX_RECENT_CALLS]
        self._publish()

    async def complete(self, messages: list[dict], *, max_tokens: int | None = None) -> ModelReply:
        state = self._state
        call_id = self._next_id
        self._next_id += 1
        started = time.monotonic()
        now = time.time()
        active = {
            "id": call_id,
            "kind": self.kind,
            "model": self._model(),
            "status": "streaming",
            "input": _clip_middle(_input_text(messages), MAX_ACTIVE_INPUT),
            "text": "",
            "duration_seconds": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "finish_reason": "",
            "error": "",
            "started_at": now,
            "updated_at": now,
        }
        state["active"] = active
        self._publish()
        loop = asyncio.get_running_loop()
        last_push = 0.0

        def on_delta(text: str) -> None:
            nonlocal last_push
            current = time.monotonic()
            if current - last_push < STREAM_UPDATE_INTERVAL_S:
                return
            last_push = current
            clipped = _clip_tail(text, MAX_ACTIVE_TEXT)
            duration = round(current - started, 2)
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._update_active, call_id, clipped, duration)

        stream = getattr(self.backend, "complete_stream", None)
        options = {} if max_tokens is None else {"max_tokens": max_tokens}
        try:
            if callable(stream):
                reply = await stream(messages, on_delta, **options)
            else:
                reply = await self.backend.complete(messages, **options)
                self._update_active(
                    call_id,
                    _clip_tail(reply.content, MAX_ACTIVE_TEXT),
                    round(time.monotonic() - started, 2),
                )
        except (Exception, asyncio.CancelledError) as exc:
            self._finish(
                call_id,
                str(active.get("text", "")),
                "error",
                started,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        self._finish(call_id, reply.content, "completed", started, reply=reply)
        return replace(reply, call_id=call_id)

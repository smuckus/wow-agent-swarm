"""Bounded live inference observations for the character dashboard."""

from __future__ import annotations

import asyncio
import contextlib
import time

from wowswarm.agent.backend import ModelBackend, ModelReply

MAX_ACTIVE_TEXT = 6000
MAX_RECENT_TEXT = 2500
MAX_RECENT_CALLS = 4
STREAM_UPDATE_INTERVAL_S = 0.1


def _clip_tail(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[-limit:]


def _uint(value) -> int:
    return int(value) if isinstance(value, int) and 0 <= value < 2**32 else 0


class InferenceStreamBackend:
    """Expose one agent's model generation without changing controller behavior."""

    def __init__(self, backend: ModelBackend, client) -> None:
        self.backend = backend
        self.client = client
        self._next_id = 1
        self._fallback_state = {"active": None, "recent": []}
        state = self._state()
        state.setdefault("active", None)
        if not isinstance(state.get("recent"), list):
            state["recent"] = []

    @property
    def map_image(self) -> bool:
        return bool(getattr(self.backend, "map_image", False))

    def _state(self) -> dict:
        try:
            state = getattr(self.client, "inference_stream", None)
            if not isinstance(state, dict):
                state = {"active": None, "recent": []}
                self.client.inference_stream = state
            return state
        except (AttributeError, TypeError):
            return self._fallback_state

    def _kind(self) -> str:
        status = getattr(self.client, "agent_status", None)
        phase = status.get("phase") if isinstance(status, dict) else ""
        if phase == "long_term_reasoning":
            return "long_term_reasoning"
        if phase == "thinking":
            return "decision"
        return "inference"

    def _model(self) -> str:
        settings = getattr(self.backend, "settings", None)
        return str(getattr(settings, "model", "") or "")[:80]

    def _update_active(self, call_id: int, text: str, duration: float) -> None:
        state = self._state()
        active = state.get("active")
        if isinstance(active, dict) and active.get("id") == call_id:
            active["text"] = text
            active["duration_seconds"] = duration
            active["updated_at"] = time.time()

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
        state = self._state()
        active = state.get("active")
        active = active if isinstance(active, dict) else {}
        usage = reply.usage if reply is not None and isinstance(reply.usage, dict) else {}
        completed_at = time.time()
        entry = {
            "id": call_id,
            "kind": str(active.get("kind", "inference"))[:32],
            "model": str(
                (reply.model if reply is not None else None) or active.get("model") or ""
            )[:80],
            "status": status,
            "text": _clip_tail(text, MAX_RECENT_TEXT),
            "duration_seconds": round(max(0.0, time.monotonic() - started), 2),
            "prompt_tokens": _uint(usage.get("prompt_tokens")),
            "completion_tokens": _uint(usage.get("completion_tokens")),
            "finish_reason": str(
                (reply.finish_reason if reply is not None else None) or ""
            )[:32],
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

    async def complete(self, messages: list[dict]) -> ModelReply:
        state = self._state()
        call_id = self._next_id
        self._next_id += 1
        started = time.monotonic()
        now = time.time()
        active = {
            "id": call_id,
            "kind": self._kind(),
            "model": self._model(),
            "status": "streaming",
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
        try:
            if callable(stream):
                reply = await stream(messages, on_delta)
            else:
                reply = await self.backend.complete(messages)
                self._update_active(
                    call_id,
                    _clip_tail(reply.content, MAX_ACTIVE_TEXT),
                    round(time.monotonic() - started, 2),
                )
        except Exception as exc:
            self._finish(
                call_id,
                str(active.get("text", "")),
                "error",
                started,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        self._finish(call_id, reply.content, "completed", started, reply=reply)
        return reply

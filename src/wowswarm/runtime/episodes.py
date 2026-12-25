"""Capture learning evidence without asking a model to judge its own progress."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import Counter, deque
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import uuid4

from wowswarm.client.events import ObservationGap

_LOG = logging.getLogger(__name__)
_LIFE_EVENTS = ("unit_changed", "resurrected")
_IDLE_ACTIONS = {"wait", "wait_for_transport"}


class LearningEpisodes:
    def __init__(
        self,
        player,
        directory: Path,
        goal: str,
        *,
        idle_seconds: float = 600,
        recurring_only: bool = False,
    ):
        self.player = player
        self.directory = directory
        self.goal = goal
        self.idle_seconds = idle_seconds
        self._attempts: deque[tuple[str, dict]] = deque(maxlen=16)
        self._history: deque[dict] = deque(maxlen=16)
        self._started = time.monotonic()
        self._alive: bool | None = None
        self._character_guid = None
        self._reported_idle = False
        self._cycles: set[tuple[str, ...]] = set()
        self._starter_failures: Counter[tuple[str, str]] = Counter()
        self._starter_failure_limit = 2 if recurring_only else 1
        self._last_proof: dict | None = None
        self.active_attempt: dict | None = None
        self.before_active_attempt: dict | None = None
        self.encounter_summary: Callable[[dict], dict | None] | None = None

    def record_success(self, snapshot: dict, proof: dict) -> None:
        self._emit("verified_goal", snapshot, goal_proof=proof)

    def record_trial_failure(self, snapshot: dict, trial: dict) -> None:
        self._emit("trial_failed", snapshot, trial=trial)

    def record_starter_failure(self, snapshot: dict, attempt: dict) -> None:
        identity = (attempt["action"], attempt["revision"])
        if self._starter_failures[identity] < self._starter_failure_limit:
            self._starter_failures[identity] += 1
            self._emit("starter_failed", snapshot, failed_attempt=attempt)

    def verified_progress(self, evidence: dict) -> None:
        """Reset the streak after a caller independently checks a new observable milestone."""
        self._last_proof = evidence
        self._starter_failures.clear()
        self._reset_streak()

    def _reset_streak(self) -> None:
        self._started = time.monotonic()
        self._reported_idle = False
        self._attempts.clear()
        self._cycles.clear()

    def _observe_life(self, snapshot: dict) -> None:
        character = snapshot.get("character")
        alive = bool(character["alive"]) if character is not None else None
        self._character_guid = character.get("guid") if character else None
        if self._alive is True and alive is False:
            self._emit("death", snapshot)
        elif alive is True and self._alive is not True:
            self._reset_streak()
        self._alive = alive

    @asynccontextmanager
    async def watch(self):
        snapshot = self.player.snapshot()
        self._alive = None
        self._observe_life(snapshot)
        task = asyncio.create_task(self._watch(snapshot.get("event_sequence")))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _watch(self, cursor: int | None) -> None:
        while True:
            try:
                async with self.player.observe_events(_LIFE_EVENTS, after=cursor) as stream:
                    while True:
                        remaining = self.idle_seconds - (time.monotonic() - self._started)
                        timeout = (
                            min(5, max(0, remaining))
                            if self._alive and not self._reported_idle
                            else 5
                        )
                        try:
                            event = await asyncio.wait_for(anext(stream), timeout)
                        except TimeoutError:
                            if self._reported_idle or time.monotonic() < (
                                self._started + self.idle_seconds
                            ):
                                continue
                            snapshot = self.player.snapshot()
                            self._observe_life(snapshot)
                            if (
                                self._alive
                                and not self._reported_idle
                                and time.monotonic() - self._started >= self.idle_seconds
                            ):
                                self._reported_idle = True
                                self._emit("no_verified_progress", snapshot)
                        else:
                            cursor = event.sequence
                            if event.kind == "resurrected" or (
                                event.data.get("guid") == self._character_guid
                                and (event.data.get("health") == 0) == self._alive
                            ):
                                self._observe_life(self.player.snapshot())
            except ObservationGap:
                snapshot = self.player.snapshot()
                self._observe_life(snapshot)
                cursor = snapshot.get("event_sequence")
            except StopAsyncIteration:
                return

    def record_attempt(self, attempt: dict, snapshot: dict) -> None:
        self._observe_life(snapshot)
        self._history.append(attempt)
        if not self._alive:
            return
        signature = json.dumps([attempt["action"], attempt.get("args", {})], sort_keys=True)
        self._attempts.append((signature, attempt))
        attempts = list(self._attempts)
        for period in (1, 2, 3, 4):
            length = 3 if period == 1 else 2 * period
            if len(attempts) < length:
                continue
            window = attempts[-length:]
            pattern = tuple(key for key, _ in window[:period])
            if any(key != pattern[index % period] for index, (key, _) in enumerate(window)):
                continue
            if all(row["action"] in _IDLE_ACTIONS for _, row in window):
                continue
            comparable = [row.get("position") for _, row in window[period - 1 :: period]]
            positions = [position for position in comparable if position is not None]
            if len(positions) > 1 and any(
                math.dist(position, positions[0]) > 12 for position in positions[1:]
            ):
                continue
            cycle = min(pattern[index:] + pattern[:index] for index in range(period))
            if cycle not in self._cycles:
                self._cycles.add(cycle)
                self._emit("action_cycle", snapshot, cycle=[row for _, row in window])
            break

    def _emit(self, kind: str, snapshot: dict, **detail) -> None:
        if self.encounter_summary is not None:
            try:
                if summary := self.encounter_summary(snapshot):
                    detail["encounter"] = summary
            except (OSError, KeyError, TypeError, ValueError):
                _LOG.exception("Could not summarize encounter for %s episode", kind)
        episode = {
            "schema_version": 1,
            "kind": kind,
            "goal": self.goal,
            "recorded_at": time.time(),
            "seconds_since_verified_progress": round(time.monotonic() - self._started, 1),
            "last_verified_progress": self._last_proof,
            "attempts": list(self._history),
            "active_attempt": self.active_attempt,
            "observations_before_action": self.before_active_attempt,
            "observations": snapshot,
            "events": self.player.events(after=max(0, snapshot.get("event_sequence", 0) - 64)),
            **detail,
        }
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            destination = self.directory / f"{time.time_ns()}-{uuid4().hex}-{kind}.json"
            pending = destination.with_suffix(".tmp")
            pending.write_text(json.dumps(episode, default=str, allow_nan=False) + "\n")
            pending.replace(destination)
        except (OSError, TypeError, ValueError):
            _LOG.exception("Could not persist %s episode", kind)

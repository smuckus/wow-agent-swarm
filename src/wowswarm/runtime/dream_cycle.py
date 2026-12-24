"""Exclusive fleet sleep and dream session orchestration."""

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

HourReview = Callable[[str, int, int], Awaitable[None]]
Lifecycle = Callable[[], Awaitable[None]]
Warn = Callable[[tuple[str, ...], float | None], Awaitable[None]]


def sleep_notice(directory: Path, deadline: float | None) -> None:
    """Publish or clear a supervisor notice in one agent's state directory."""
    path = directory / "sleep-notice.json"
    if deadline is None:
        path.unlink(missing_ok=True)
    else:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"deadline": deadline}) + "\n")
        temporary.replace(path)


def upcoming_sleep(directory: Path) -> dict | None:
    try:
        value = json.loads((directory / "sleep-notice.json").read_text())
        deadline = value["deadline"]
        remaining = max(0, math.ceil(deadline - time.time()))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None
    return {
        "seconds_until_logout": remaining,
        "directive": "Find a safe spot out of combat for logout. "
        "Once safe, wait. Continue to respond to immediate danger.",
    }


def dream_proposals(directory: Path) -> list[dict]:
    """Read the most recent completed dream as tentative planning advice."""
    try:
        report = json.loads((directory / "dream-report.json").read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(report, dict) or report.get("status") != "complete":
        return []
    candidates = []
    for row in report.get("proposals", ()):
        if isinstance(row, dict) and row.get("kind") in ("lesson", "skill", "waypoint"):
            candidate = {
                key: row[key]
                for key in ("kind", "when", "change", "verify", "evidence", "waypoint")
                if key in row
            }
            if row["kind"] == "waypoint":
                point = row.get("waypoint")
                if (
                    not isinstance(point, dict)
                    or point.keys() != {"map_id", "x", "y"}
                    or type(point["map_id"]) is not int
                    or any(
                        type(point[axis]) not in (int, float) or not -1e5 <= point[axis] <= 1e5
                        for axis in ("x", "y")
                    )
                ):
                    continue
                key = json.dumps(point, sort_keys=True).encode()
                candidate["waypoint_id"] = "dream-" + hashlib.sha256(key).hexdigest()[:10]
            evidence_key = json.dumps(candidate, sort_keys=True).encode()
            candidate["advice_id"] = "advice-" + hashlib.sha256(evidence_key).hexdigest()[:10]
            candidates.append(candidate)
    return candidates[:4]


@dataclass(frozen=True)
class DreamFleet:
    """Fleet transitions owned by the supervisor.

    Sleep disconnects all agents and releases planner and learner inference resources.
    Finish unloads the dream reviewer. Wake reconnects the existing agent identities.
    """

    sleep: Lifecycle
    finish: Lifecycle
    wake: Lifecycle
    warn: Warn


class DreamCycle:
    def __init__(
        self,
        fleet: DreamFleet,
        review: HourReview,
        *,
        seconds: float = 3600,
        warning_seconds: float = 300,
    ):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Dream cycle needs a finite positive review deadline.")
        if not math.isfinite(warning_seconds) or warning_seconds < 0:
            raise ValueError("Dream cycle needs a finite nonnegative warning interval.")
        self.fleet = fleet
        self.review = review
        self.seconds = seconds
        self.warning_seconds = warning_seconds
        self._running = asyncio.Lock()

    async def run(self, agents: Iterable[str], hour_start: int) -> dict[str, str]:
        """Review one shared hour while the fleet is sleeping, then wake it."""
        async with self._running:
            results = {}
            agents = tuple(dict.fromkeys(agents))
            waking_required = False
            deadline = time.time() + self.warning_seconds
            try:
                if self.warning_seconds:
                    await self.fleet.warn(agents, deadline)
                    await asyncio.sleep(max(0, deadline - time.time()))
                waking_required = True
                await self.fleet.sleep()
                async with asyncio.timeout(self.seconds):
                    for agent in agents:
                        try:
                            await self.review(agent, hour_start, hour_start + 3600)
                            results[agent] = "reviewed"
                        except TimeoutError:
                            results[agent] = "timed_out"
                        except (OSError, ValueError, RuntimeError) as error:
                            results[agent] = f"failed: {error}"
            except TimeoutError:
                results["cycle"] = "timed_out"
            finally:
                try:
                    if waking_required:
                        await self.fleet.finish()
                finally:
                    try:
                        if self.warning_seconds:
                            await self.fleet.warn(agents, None)
                    finally:
                        if waking_required:
                            await self.fleet.wake()
            return results

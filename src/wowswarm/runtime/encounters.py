"""Private encounter evidence and an observation-only, CPU tactic comparison."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import uuid4

from wowswarm.client.events import ObservationEvent, ObservationGap

_LOG = logging.getLogger(__name__)
_ATTACK_EVENTS = {"attack_started", "melee", "spell_damage"}
_PROGRESS_FIELDS = {
    "area_discovered": ("area", "experience"),
    "crafted": ("recipe",),
    "quest_accepted": ("quest_id",),
    "quest_complete": ("quest_id",),
    "quest_kill": ("quest_id", "kill_count", "guid"),
    "quest_rewarded": ("quest_id", "experience_reward"),
    "spell_trained": ("spell",),
    "xp_gained": ("total_exp", "target"),
}
_WATCH_EVENTS = (
    _ATTACK_EVENTS
    | _PROGRESS_FIELDS.keys()
    | {
        "disconnected",
        "resurrected",
        "unit_changed",
    }
)
_MIN_SAMPLES = 4
_CONTACT_GRACE = 2.0
_INITIAL_CONTACT_WINDOW = 1.0
_EPISODE_ATTRIBUTION_SECONDS = 8.0
_HISTORY_PREVIEW = 6
_MAX_CHOICES = 32
_MAX_PROGRESS = 32


def _fraction_band(fraction: float | None) -> str:
    if fraction is None:
        return "unknown"
    if fraction <= 0:
        return "empty"
    if fraction <= 0.35:
        return "low"
    if fraction <= 0.65:
        return "medium"
    return "high"


@dataclass(frozen=True, slots=True)
class EncounterContext:
    phase: str
    threat_count: int
    level_delta: int | None
    health_fraction: float | None
    resource_fraction: float | None
    exit_kind: str

    def bucket(self) -> tuple:
        level = self.level_delta
        return (
            self.phase,
            min(self.threat_count, 3),
            None if level is None else (-2 if level < -1 else 2 if level > 1 else 0),
            _fraction_band(self.health_fraction),
            _fraction_band(self.resource_fraction),
            self.exit_kind,
        )


@dataclass(slots=True)
class _TacticOutcomes:
    opportunities: int = 0
    resolved: int = 0
    deaths: int = 0
    new_pulls: int = 0
    progress_observations: int = 0
    safe_progress: int = 0
    seconds: float = 0.0

    def add(
        self, survived: bool | None, pulled: bool | None, progress: bool | None, elapsed: float
    ):
        self.opportunities += 1
        if survived is not None:
            self.resolved += 1
            self.deaths += not survived
            self.new_pulls += bool(pulled)
        if progress is not None:
            self.progress_observations += 1
            self.safe_progress += progress
            self.seconds += elapsed

    @staticmethod
    def _posterior(hits: int, trials: int, prior: tuple[int, int]) -> tuple[float, float]:
        successes, failures = prior
        a, b = successes + hits, failures + trials - hits
        return a / (a + b), a * b / ((a + b) ** 2 * (a + b + 1))

    def estimate(self) -> tuple[float, float]:
        progress, progress_variance = self._posterior(
            self.safe_progress, self.progress_observations, (1, 3)
        )
        death, death_variance = self._posterior(self.deaths, self.resolved, (1, 3))
        pull, pull_variance = self._posterior(self.new_pulls, self.resolved, (1, 3))
        mean_seconds = (120 + self.seconds) / (4 + self.progress_observations)
        rate_scale = 30 / max(30, mean_seconds)
        # Give sustained useful work a positive value. Survival and new pulls have
        # separate penalties. Scale progress by exposure time to discourage waiting.
        utility = progress * rate_scale - death - 0.25 * pull
        variance = progress_variance * rate_scale**2 + death_variance + pull_variance / 16
        return utility, variance

    def summary(self) -> dict:
        utility, variance = self.estimate()
        return {
            **asdict(self),
            "evidence": (
                "untried"
                if not self.opportunities
                else "limited"
                if min(self.resolved, self.progress_observations) < _MIN_SAMPLES
                else "sampled"
            ),
            "seconds": round(self.seconds, 2),
            "safe_progress_per_minute": (
                round(60 * self.safe_progress / max(1, self.seconds), 3)
                if self.progress_observations
                else None
            ),
            "utility": round(utility, 3),
            "uncertainty": round(1.645 * math.sqrt(variance), 3),
        }


@dataclass(slots=True)
class _Encounter:
    started: float
    origin: dict
    began_dead: bool
    id: str = field(default_factory=lambda: uuid4().hex)
    choices: list[dict] = field(default_factory=list)
    first_contact_at: float | None = None
    last_attack_at: float | None = None
    attackers: dict[str, float] = field(default_factory=dict)
    deaths: list[dict] = field(default_factory=list)
    resurrections: list[float] = field(default_factory=list)
    clearance_at: float | None = None
    progress: list[dict] = field(default_factory=list)
    contact_state: dict | None = None
    first_attack: dict | None = None


class EncounterLearning:
    """Collect results of dispatched tactics with per-character storage.

    Selection compares the evidence for options already supplied by the controller.
    It never dispatches a tactic or constructs a path. Time arguments are
    monotonic seconds and exist to make recorded observations replayable in tests.
    """

    def __init__(
        self,
        directory: Path,
        *,
        use_experience: bool = True,
        learn: bool = True,
        clearance_seconds: float = 4,
        followup_seconds: float = 45,
        encounter_seconds: float = 240,
    ) -> None:
        self.path = directory / "encounters.sqlite"
        self.use_experience = use_experience
        self.learn = learn
        self.clearance_seconds = clearance_seconds
        self.followup_seconds = followup_seconds
        self.encounter_seconds = encounter_seconds
        self._active: _Encounter | None = None
        self._last_ended: tuple[_Encounter, float, str] | None = None
        self._character: dict = {}
        self._alive: bool | None = None
        self._journal_id: str | None = None
        self._event_cursor = 0
        self._tactics: dict[tuple, dict[str, _TacticOutcomes]] = {}
        self._recent: deque[dict] = deque(maxlen=_HISTORY_PREVIEW)
        self._completed = 0
        self._changed = 0
        self._last_comparison: dict | None = None
        self._pending: deque[dict] = deque()
        self._persist_ready = asyncio.Event()
        self._storage_lock = asyncio.Lock()
        self._loaded = False

    def recommend(self, context: EncounterContext, options: Sequence[str], default: str) -> str:
        """Use credible comparisons and try feasible alternatives after repeated failures."""
        if default not in options:
            raise ValueError("the default must be one of the offered tactics")
        stats = self._tactics.get(context.bucket(), {})
        baseline = stats.get(default)
        best = default
        best_advantage = 0.0
        if (
            self.use_experience
            and baseline
            and min(baseline.resolved, baseline.progress_observations) >= _MIN_SAMPLES
        ):
            reference, reference_variance = baseline.estimate()
            for option in options:
                candidate = stats.get(option)
                if (
                    option == default
                    or not candidate
                    or min(candidate.resolved, candidate.progress_observations) < _MIN_SAMPLES
                    or not candidate.safe_progress
                ):
                    continue
                value, variance = candidate.estimate()
                advantage = value - reference - 1.645 * math.sqrt(variance + reference_variance)
                if advantage > best_advantage:
                    best, best_advantage = option, advantage
        basis = "estimated_advantage" if best != default else "baseline"
        if best == default and self.use_experience and self.learn and baseline:
            trial = self._trial_option(context, options, default, baseline, stats)
            if trial is not None:
                best, basis = trial, "exploratory_trial"
        self._last_comparison = {
            "context": asdict(context),
            "default": default,
            "selected": best,
            "basis": basis,
            "options": {
                option: stats.get(option, _TacticOutcomes()).summary() for option in options
            },
        }
        return best

    def _trial_option(
        self,
        context: EncounterContext,
        options: Sequence[str],
        default: str,
        baseline: _TacticOutcomes,
        stats: dict[str, _TacticOutcomes],
    ) -> str | None:
        if baseline.deaths >= 0.6 * baseline.resolved:
            failures = baseline.deaths
        elif baseline.safe_progress == 0:
            # The fixed follow-up window is an observable cost even without a death.
            # Require more completed failures when the problem is lost time alone.
            failures = max(baseline.new_pulls, baseline.progress_observations - 2)
        else:
            return None
        bucket = context.bucket()
        trials = [
            row
            for row in (self._active.choices if self._active else ())
            if row["basis"] == "exploratory_trial"
            and EncounterContext(**row["context"]).bucket() == bucket
        ]
        if trials:
            tactic = trials[-1]["tactic"]
            return tactic if tactic in options else None
        for option in options:
            if option == default:
                continue
            evidence = stats.get(option, _TacticOutcomes())
            if (
                evidence.opportunities < _MIN_SAMPLES
                and failures >= _MIN_SAMPLES + 2 * evidence.opportunities
            ):
                return option
        return None

    def choose(
        self,
        context: EncounterContext,
        tactic: str,
        *,
        target: str | None = None,
        route: Sequence[Sequence[float]] | None = None,
        now: float | None = None,
    ) -> None:
        """Record a controller decision at dispatch, including the actual target and route."""
        now = time.monotonic() if now is None else now
        self._tick(now)
        active = self._active
        # A fresh approach after sustained clearance supplies a new starting risk.
        # An avoided or fatal encounter may need that approach before work resumes.
        if (
            active is not None
            and self._cleared(active, now)
            and context.phase == "approach"
            and not active.deaths
            and active.first_contact_at is not None
        ):
            self._finish(now, "next_approach")
        active = self._active or self._start(now)
        context_data = asdict(context)
        path = [list(point) for point in route] if route else None
        if active.choices:
            previous = active.choices[-1]
            if (
                previous["tactic"] == tactic
                and previous["target"] == target
                and EncounterContext(**previous["context"]).bucket() == context.bucket()
            ):
                return
        comparison = self._last_comparison
        basis = (
            comparison["basis"]
            if comparison
            and comparison["selected"] == tactic
            and comparison["context"] == context_data
            else "dispatched"
        )
        if len(active.choices) < _MAX_CHOICES:
            active.choices.append(
                {
                    "context": context_data,
                    "tactic": tactic,
                    "target": target,
                    "route": path,
                    "at": self._elapsed(active, now),
                    "basis": basis,
                    "known_attackers": list(active.attackers),
                    "preceding_deaths": len(active.deaths),
                }
            )
            if basis in {"estimated_advantage", "exploratory_trial"}:
                self._changed += 1
        self._tick(now)

    def observe(
        self,
        snapshot: Mapping,
        events: Iterable[Mapping | ObservationEvent] = (),
        *,
        now: float | None = None,
    ) -> None:
        now = time.monotonic() if now is None else now
        character = snapshot.get("character") or {}
        if character.get("guid") != self._character.get("guid") and self._character:
            self._finish(now, "character_changed", censored=True)
            self._last_ended = None
            self._alive = None
        self._character = dict(character)
        for event in events:
            self._feed(event, now)
        if not character:
            self._finish(now, "character_unavailable", censored=True)
            self._alive = None
            return
        if isinstance(character.get("alive"), bool):
            self._life(character["alive"], now)
        if self._alive and character.get("in_combat"):
            own = character.get("guid")
            attackers = (
                row["guid"]
                for row in snapshot.get("nearby", ())
                if row.get("guid") and row.get("alive") and row.get("target") == own
            )
            self._contact(now, attackers)
        self._tick(now)

    def record_progress(
        self, kind: str, *, evidence: dict | None = None, now: float | None = None
    ) -> None:
        """Record progress independently verified from a current player observation."""
        active = self._active
        if active is None or self._alive is not True:
            return
        now = time.monotonic() if now is None else now
        row = {"kind": kind, "evidence": evidence or {}, "at": self._elapsed(active, now)}
        if len(active.progress) < _MAX_PROGRESS:
            active.progress.append(row)
        elif self._cleared(active, now):
            # Preserve post-clearance evidence even when combat filled the evidence window.
            active.progress[-1] = row

    def _feed(self, event: Mapping | ObservationEvent, now: float) -> None:
        if isinstance(event, ObservationEvent):
            kind, data, sequence, journal_id = (
                event.kind,
                event.data,
                event.sequence,
                event.journal_id,
            )
        else:
            kind, data = event.get("kind"), event
            sequence, journal_id = event.get("sequence"), event.get("journal_id")
        if journal_id is not None and journal_id != self._journal_id:
            self._journal_id, self._event_cursor = journal_id, 0
        if sequence is not None:
            if sequence <= self._event_cursor:
                return
            self._event_cursor = sequence
        own = self._character.get("guid")
        if kind == "disconnected":
            self._finish(now, "disconnected", censored=True)
            self._alive = None
        elif kind == "resurrected":
            self._life(True, now)
        elif kind == "unit_changed" and own and data.get("guid") == own and data.get("health") == 0:
            # Ghosts can have health. Wait for an observed resurrection or a living snapshot.
            self._life(False, now)
        elif kind in _ATTACK_EVENTS and own and self._alive:
            attacker, target = data.get("attacker"), data.get("target")
            if (
                attacker
                and target
                and attacker != target
                and own in (attacker, target)
                and (kind == "attack_started" or (data.get("damage") or 0) > 0)
            ):
                active = self._contact(now, (attacker,) if target == own else ())
                active.last_attack_at = now
                if active.first_attack is None:
                    active.first_attack = {
                        "at": self._elapsed(active, now),
                        "kind": kind,
                        "attacker": attacker,
                        "target": target,
                        "sequence": sequence,
                    }
        elif kind in _PROGRESS_FIELDS and (kind != "xp_gained" or (data.get("total_exp") or 0) > 0):
            proof = {key: data[key] for key in _PROGRESS_FIELDS[kind] if key in data}
            if sequence is not None:
                proof["sequence"] = sequence
            self.record_progress(kind, evidence=proof, now=now)

    def _position(self) -> dict:
        return {
            "map_id": self._character.get("map_id"),
            "position": self._character.get("position"),
            "health": self._character.get("health"),
            "max_health": self._character.get("max_health"),
            "mana": self._character.get("mana"),
            "max_mana": self._character.get("max_mana"),
            "rage": self._character.get("rage"),
            "max_rage": self._character.get("max_rage"),
            "energy": self._character.get("energy"),
            "max_energy": self._character.get("max_energy"),
            "power_type": self._character.get("power_type"),
        }

    def _start(self, now: float) -> _Encounter:
        self._active = _Encounter(now, self._position(), self._alive is False)
        return self._active

    def _contact(self, now: float, attackers: Iterable[str]) -> _Encounter:
        active = self._active or self._start(now)
        if active.first_contact_at is None:
            active.first_contact_at = now
            active.contact_state = self._position()
        active.clearance_at = None
        for guid in attackers:
            active.attackers.setdefault(guid, now)
        return active

    def _life(self, alive: bool, now: float) -> None:
        if self._alive is True and not alive:
            active = self._active or self._start(now)
            active.deaths.append({"at": self._elapsed(active, now), **self._position()})
            active.clearance_at = None
        elif self._alive is False and alive and self._active is not None:
            self._active.resurrections.append(self._elapsed(self._active, now))
        self._alive = alive

    @staticmethod
    def _elapsed(active: _Encounter, now: float) -> float:
        return round(max(0, now - active.started), 3)

    def _cleared(self, active: _Encounter, now: float) -> bool:
        return (
            active.clearance_at is not None and now >= active.clearance_at + self.clearance_seconds
        )

    def _tick(self, now: float) -> None:
        active = self._active
        if active is None:
            return
        recent_attack = (
            active.last_attack_at is not None and now < active.last_attack_at + _CONTACT_GRACE
        )
        if self._alive and not self._character.get("in_combat") and not recent_attack:
            if active.clearance_at is None:
                active.clearance_at = now
            if self._cleared(active, now):
                returned = any(
                    row["at"] >= active.clearance_at - active.started + self.clearance_seconds
                    for row in active.progress
                )
                if returned or now >= active.clearance_at + self.clearance_seconds + (
                    self.followup_seconds
                ):
                    self._finish(now, "returned_to_work" if returned else "followup_elapsed")
                    return
        if now >= active.started + self.encounter_seconds:
            self._finish(now, "encounter_elapsed", censored=True)

    def _finish(self, now: float, reason: str, *, censored: bool = False) -> None:
        active, self._active = self._active, None
        if active is None:
            return
        self._last_ended = (active, now, reason)
        cleared = self._cleared(active, now)
        survival = self._alive is True and cleared
        contact = active.first_contact_at
        first_incoming = min(active.attackers.values(), default=now)
        initial_deadline = first_incoming + _INITIAL_CONTACT_WINDOW
        record = {
            "schema_version": 1,
            "id": active.id,
            "recorded_at": time.time(),
            "duration_seconds": self._elapsed(active, now),
            "origin": active.origin,
            "began_dead": active.began_dead,
            "choices": active.choices,
            "contact_at": self._elapsed(active, contact) if contact is not None else None,
            "contact_position_and_resources": active.contact_state,
            "first_observed_attack": active.first_attack,
            "initial_attackers": [
                g for g, seen in active.attackers.items() if seen <= initial_deadline
            ],
            "additional_attackers": {
                g: self._elapsed(active, seen)
                for g, seen in active.attackers.items()
                if seen > initial_deadline
            },
            "deaths": active.deaths,
            "resurrections": active.resurrections,
            "clearance_at": self._elapsed(active, active.clearance_at) if cleared else None,
            "returned_to_work": reason == "returned_to_work",
            "survival_known": survival or bool(active.deaths),
            "survived_clearance": survival,
            "progress": active.progress,
            "progress_known": not censored and reason != "next_approach",
            "outcome": reason,
            "learnable": self.learn,
        }
        self._include(record)
        self._pending.append(record)
        self._persist_ready.set()

    def _include(self, record: dict) -> None:
        self._completed += 1
        self._recent.append(
            {
                "choices": [row["tactic"] for row in record["choices"]][:8],
                "outcome": record["outcome"],
                "duration_seconds": record["duration_seconds"],
                "deaths": len(record["deaths"]),
                "resurrections": len(record["resurrections"]),
                "sustained_clearance": record["survived_clearance"],
                "returned_to_work": record["returned_to_work"],
                "additional_attackers": len(record["additional_attackers"]),
                "progress": list(dict.fromkeys(row["kind"] for row in record["progress"]))[:8],
            }
        )
        if not record["learnable"]:
            return
        used: set[tuple] = set()
        for choice in record["choices"]:
            context = EncounterContext(**choice["context"])
            bucket, tactic = context.bucket(), choice["tactic"]
            if (bucket, tactic) in used:
                continue
            used.add((bucket, tactic))
            at = choice["at"]
            died = len(record["deaths"]) > choice["preceding_deaths"]
            survived = False if died else (True if record["survived_clearance"] else None)
            new_pull = any(
                seen >= at and guid not in choice["known_attackers"]
                for guid, seen in record["additional_attackers"].items()
            )
            # Known death is a failed safe-progress outcome. Without complete follow-up,
            # absence of progress is inconclusive, while a verified gain is still evidence.
            progress = any(row["at"] >= at for row in record["progress"])
            safe_progress = (
                False
                if died
                else progress
                if (survived and (progress or record["progress_known"]))
                else None
            )
            stats = self._tactics.setdefault(bucket, {}).setdefault(tactic, _TacticOutcomes())
            stats.add(survived, new_pull, safe_progress, record["duration_seconds"] - at)

    def episode_summary(self, snapshot: Mapping, *, now: float | None = None) -> dict:
        """Attach current encounter evidence to an episode using the same player observation."""
        character = snapshot.get("character") or {}
        if not character.get("guid") or character["guid"] != self._character.get("guid"):
            return {}
        if self._journal_id is not None and snapshot.get("journal_id") != self._journal_id:
            return {}
        if character.get("map_id") != self._character.get("map_id"):
            return {}
        now = time.monotonic() if now is None else now
        active, outcome = self._active, None
        alive = character.get("alive")
        if active is None:
            if self._last_ended is None:
                return {}
            active, ended, outcome = self._last_ended
            if not 0 <= now - ended <= _EPISODE_ATTRIBUTION_SECONDS:
                return {}
            if alive is False and (
                not active.deaths
                or now - active.started - active.deaths[-1]["at"] > _EPISODE_ATTRIBUTION_SECONDS
                or (active.resurrections and active.resurrections[-1] >= active.deaths[-1]["at"])
            ):
                return {}
        incoming = set(active.attackers)
        incoming.update(
            row["guid"]
            for row in snapshot.get("nearby", ())
            if row.get("guid")
            and row.get("alive")
            and row.get("target") == character["guid"]
            and (row.get("in_combat") or character.get("in_combat"))
        )
        first_incoming = min(active.attackers.values(), default=now)
        choices = active.choices
        choices = [choices[0], *choices[-5:]] if len(choices) > 6 else choices
        return {
            "id": active.id,
            "contact_at": (
                self._elapsed(active, active.first_contact_at)
                if active.first_contact_at is not None
                else None
            ),
            "choices": [
                {key: row[key] for key in ("tactic", "target", "at", "basis")}
                | {"context": dict(row["context"])}
                for row in choices
            ],
            "attacker_count": len(incoming),
            "additional_attacker_count": sum(
                seen > first_incoming + _INITIAL_CONTACT_WINDOW
                for seen in active.attackers.values()
            ),
            "deaths": len(active.deaths) + (alive is False and self._alive is True),
            "resurrections": len(active.resurrections),
            "progress": [
                {"kind": row["kind"], "at": row["at"], "evidence": dict(row["evidence"])}
                for row in active.progress[-4:]
            ],
            **({"outcome": outcome} if outcome is not None else {}),
        }

    def summary(self) -> dict:
        active = self._active
        return {
            "learn": self.learn,
            "use_experience": self.use_experience,
            "completed": self._completed,
            "contexts": len(self._tactics),
            "changed_tactics": self._changed,
            "active": (
                {
                    "contact": active.first_contact_at is not None,
                    "death_count": len(active.deaths),
                    "attacker_count": len(active.attackers),
                    "last_choice": active.choices[-1]["tactic"] if active.choices else None,
                }
                if active is not None
                else None
            ),
            "last_comparison": self._last_comparison,
            "recent": list(self._recent),
        }

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.execute("CREATE TABLE IF NOT EXISTS encounters (id TEXT PRIMARY KEY, payload TEXT)")
        return conn

    def _read(self) -> list[dict]:
        with closing(self._open()) as conn:
            return [
                json.loads(row[0])
                for row in conn.execute("SELECT payload FROM encounters ORDER BY rowid")
            ]

    def _write(self, records: list[dict]) -> None:
        with closing(self._open()) as conn, conn:
            conn.executemany(
                "INSERT OR IGNORE INTO encounters (id, payload) VALUES (?, ?)",
                ((row["id"], json.dumps(row, allow_nan=False)) for row in records),
            )

    async def load(self) -> None:
        async with self._storage_lock:
            if self._loaded:
                return
            for record in await asyncio.to_thread(self._read):
                self._include(record)
            self._loaded = True

    async def flush(self) -> None:
        async with self._storage_lock:
            if not self._pending:
                return
            pending = list(self._pending)
            await asyncio.to_thread(self._write, pending)
            for _ in pending:
                self._pending.popleft()

    async def _persist(self) -> None:
        while True:
            await self._persist_ready.wait()
            self._persist_ready.clear()
            try:
                await self.flush()
            except (OSError, ValueError, sqlite3.Error):
                _LOG.exception("Could not persist private encounter history")
                await asyncio.sleep(5)
                self._persist_ready.set()

    @asynccontextmanager
    async def watch(self, player, *, snapshot: Callable[[], dict] | None = None):
        """Record while the player is live, even when no planner task is running."""
        try:
            await self.load()
        except (OSError, ValueError, sqlite3.Error):
            _LOG.exception("Could not read private encounter history")
        snapshot = snapshot or player.snapshot
        initial = snapshot()
        self._journal_id = initial.get("journal_id")
        self._event_cursor = initial.get("event_sequence", 0)
        self.observe(initial)
        watcher = asyncio.create_task(self._watch(player, snapshot), name="encounter-observations")
        writer = asyncio.create_task(self._persist(), name="encounter-persistence")
        try:
            yield
        finally:
            watcher.cancel()
            writer.cancel()
            for task in (watcher, writer):
                with suppress(asyncio.CancelledError):
                    await task
            self._finish(time.monotonic(), "session_ended", censored=True)
            try:
                await self.flush()
            except (OSError, ValueError, sqlite3.Error):
                _LOG.exception("Could not flush private encounter history")

    async def _watch(self, player, snapshot: Callable[[], dict]) -> None:
        while True:
            try:
                async with player.observe_events(
                    _WATCH_EVENTS, after=self._event_cursor, max_pending=512
                ) as stream:
                    resample_at = time.monotonic() + 1
                    while True:
                        try:
                            timeout = max(0.001, resample_at - time.monotonic())
                            event = await asyncio.wait_for(anext(stream), timeout)
                        except TimeoutError:
                            event = None
                        now = time.monotonic()
                        if event is not None:
                            self._feed(event, now)
                        if event is None or now >= resample_at:
                            fresh = snapshot()
                            backlog = ()
                            if self._alive is False and (fresh.get("character") or {}).get("alive"):
                                # Drain retained life updates before applying a newer snapshot
                                # so an old zero-health packet cannot create a second death.
                                backlog = player.events(_WATCH_EVENTS, after=self._event_cursor)
                            self.observe(fresh, backlog, now=now)
                            resample_at = now + (1 if self._active is not None else 5)
            except ObservationGap:
                self._finish(time.monotonic(), "observation_gap", censored=True)
                fresh = snapshot()
                self._event_cursor = fresh["event_sequence"]
                self.observe(fresh)
            except StopAsyncIteration:
                return

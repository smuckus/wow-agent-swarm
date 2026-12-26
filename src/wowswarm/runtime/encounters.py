"""Private encounter evidence and an observation-only, CPU tactic comparison."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager, closing, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import uuid4

from wowswarm.client.events import ObservationEvent, ObservationGap

from .tactic_learning import TacticHistory, attributed_choices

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
    "xp_gained": ("total_exp", "target", "exp_type"),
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
    retreat_legs: list[dict] = field(default_factory=list)
    clearance_state: dict | None = None
    ready_at: float | None = None


def record_hit(choice, own, event, elapsed):
    """Attribute exchanges with this opponent only, until control changes hands."""
    damage = event.get("damage") or 0
    enemy = choice.get("target")
    if not enemy or damage <= 0 or choice.get("superseded"):
        return
    if {event.get("target"), event.get("attacker")} == {own, enemy}:
        if elapsed - choice.get("last_exchange_at", choice.get("at", elapsed)) > 8:
            # A leash/reset can leave the same GUID in the encounter. Preserve
            # lifetime totals, but restart the clock and bar for rate estimates.
            choice["exchange"] = dict(
                at=elapsed,
                initial_health=choice.get("last_target_health"),
                hits_taken=0,
                hits_dealt=0,
                enemy_damage=0,
                damage_dealt=0,
            )
        choice["last_exchange_at"] = elapsed
        if segment := choice.get("exchange"):
            _add_damage(segment, own, event, elapsed, damage)
        _add_damage(choice, own, event, elapsed, damage)
    elif event.get("target") == enemy:
        choice["assisted"] = True


def _add_damage(choice, own, event, elapsed, damage):
    if event.get("target") == own:
        choice["hits_taken"] = choice.get("hits_taken", 0) + 1
        choice.setdefault("first_hit_at", elapsed)
        choice["last_hit_at"] = elapsed
        choice["enemy_damage"] = choice.get("enemy_damage", 0) + damage
    else:
        choice["hits_dealt"] = choice.get("hits_dealt", 0) + 1
        choice["damage_dealt"] = choice.get("damage_dealt", 0) + damage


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
        local_models: bool = False,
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
        self.history = TacticHistory()
        self.models = None
        if local_models:
            from .local_models import LocalModels

            self.models = LocalModels(directory if learn or use_experience else None)
        self._snapshot: Mapping = {}
        self._recent: deque[dict] = deque(maxlen=_HISTORY_PREVIEW)
        self._completed = 0
        self._changed = 0
        self._last_comparison: dict | None = None
        self._last_forecast: dict | None = None
        self._pending: deque[dict] = deque()
        self._persist_ready = asyncio.Event()
        self._storage_lock = asyncio.Lock()
        self._loaded = False

    def opening(self, phase: str):
        if active := self._active:
            return next(
                (
                    row
                    for row in active.choices
                    if row["context"]["phase"] == phase
                    and row["preceding_deaths"] == len(active.deaths)
                ),
                None,
            )
        return None

    def _reassess(self, opening, snapshot, target):
        from .combat_cost import ESCAPE_RESERVE, live_exchange

        if (
            not self.models
            or not self.use_experience
            or not snapshot
            or opening["tactic"] != "fight"
            or opening["target"] != target
        ):
            return False
        if opening.get("early_retreat"):
            return True
        if opening.get("superseded") or opening.get("target_changed"):
            return False
        enemy = next((u for u in snapshot.get("nearby", ()) if u.get("guid") == target), None)
        if not enemy:
            return False
        now = self._elapsed(self._active, time.monotonic())
        forecast = live_exchange(opening, snapshot["character"], enemy, now)
        if not forecast:
            return False
        hits = opening["hits_taken"]
        history = opening.setdefault("reassessments", [])
        prior = history[-1] if history else None
        if prior and prior["hits_taken"] == hits:
            return False
        # Require a second hit to confirm the trend. Do not let a critical
        # strike or repeated polls of one packet trigger an early retreat.
        warn = forecast["projected_health_left"] < ESCAPE_RESERVE
        leave = bool(warn and prior and prior["warning"] and prior["hits_taken"] == hits - 1)
        history.append(
            dict(
                at=now,
                hits_taken=hits,
                hits_dealt=opening["hits_dealt"],
                health=snapshot["character"]["health"],
                target_health=enemy["health"],
                warning=warn,
                without_experience="fight",
                **forecast,
            )
        )
        del history[:-24]
        return leave

    def recommend(
        self,
        context: EncounterContext,
        options: Sequence[str],
        default: str,
        *,
        forced_reason: str = "forced_safety",
        allow_exploration=True,
        snapshot=None,
        target=None,
        exits=(),
        exposure=None,
        can_escape=None,
    ) -> str:
        """Only select among controller-eligible options. A poll never consumes a trial."""
        if default not in options:
            raise ValueError("the default must be one of the offered tactics")
        if self.models and snapshot:
            self._snapshot = snapshot
        stats = self.history.estimates(context, options)
        best, basis = default, "baseline"
        opening = self.opening(context.phase)
        if (
            self.models
            and self.use_experience
            and snapshot
            and context.phase == "contact"
            and not opening
            and set(options) == {"fight", "retreat"}
        ):
            self.models.score(stats, context, snapshot, target, exits)
            if stats["retreat"]["route"].get("exposed_hostiles"):
                allow_exploration = False
        if exposure and "proceed" in stats:
            stats["proceed"]["forecast"] = exposure
        if len(options) == 1:
            basis = forced_reason
        elif context.phase == "contact" and opening is not None:
            basis = "continuation"
            # Keep an initial learned commitment stable during skill callbacks
            # while the emergency and health gates remain in effect.
            if (
                opening["basis"] == "estimated_advantage"
                and opening["tactic"] == "fight"
                and "fight" in options
                and (context.health_fraction or 0) > 0.4
            ):
                best = "fight"
            if opening["tactic"] == "fight" and best == "retreat":
                basis = "forced_safety"
            elif best == "fight" and self._reassess(opening, snapshot, target):
                if opening.get("early_retreat") or can_escape is None or can_escape():
                    opening["early_retreat"] = True
                    best, basis = (
                        "retreat",
                        "risk_avoidance" if not opening.get("superseded") else "continuation",
                    )
                    stats["fight"]["forecast"] = opening["reassessments"][-1]
                else:
                    opening["reassessments"][-1]["unsafe_exit"] = True
        elif self.use_experience and exposure and exposure["avoid"] and "defer" in options:
            best, basis = "defer", "risk_avoidance"
        elif self.use_experience:
            best, basis = self.history.select(
                context, stats, default, explore=self.learn and allow_exploration
            )
        self._last_comparison = {
            "context": asdict(context),
            "default": default,
            "selected": best,
            "basis": basis,
            "options": stats,
        }
        return best

    def choose(
        self,
        context: EncounterContext,
        tactic: str,
        *,
        target: str | None = None,
        route: Sequence[Sequence[float]] | None = None,
        now: float | None = None,
        assigned: bool = False,
    ) -> str | None:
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
                previous["preceding_deaths"] == len(active.deaths)
                and previous["tactic"] == tactic
                and previous["target"] == target
                and EncounterContext(**previous["context"]).bucket() == context.bucket()
            ):
                return None
        comparison = None if assigned else self._last_comparison
        basis = (
            comparison["basis"]
            if comparison
            and comparison["selected"] == tactic
            and comparison["context"] == context_data
            else "assigned"
        )
        if opening := self.opening(context.phase):
            if (
                context.phase == "contact"
                and opening["target"] != target
                and opening["tactic"] == tactic
            ):
                opening["target_changed"] = True
            if (
                context.phase == "contact"
                and opening["tactic"] != tactic
                and not opening.get("superseded")
            ):
                opening["superseded"] = True
                if context.health_fraction is not None and opening.get("max_health"):
                    opening["health_at_handoff"] = round(
                        context.health_fraction * opening["max_health"]
                    )
            if basis not in {"failed_fight", "forced_safety", "risk_avoidance"}:
                basis = "continuation"
        if len(active.choices) < _MAX_CHOICES:
            active.choices.append(
                {
                    "context": context_data,
                    "tactic": tactic,
                    "target": target,
                    "route": path,
                    "at": self._elapsed(active, now),
                    "basis": basis,
                    "offered": list(comparison["options"])
                    if comparison and basis != "assigned"
                    else [],
                    "damage_taken": 0,
                    "max_health": (self._snapshot.get("character") or self._character).get(
                        "max_health"
                    ),
                    "known_attackers": list(active.attackers),
                    "preceding_deaths": len(active.deaths),
                }
            )
            choice = active.choices[-1]
            if self.models and comparison and basis != "assigned":
                choice["without_experience"] = comparison["default"]
                choice["alternatives"] = {
                    name: {
                        key: row[key]
                        for key in (
                            "utility",
                            "uncertainty",
                            "progress_probability",
                            "death_probability",
                            "weight",
                            "escape_weight",
                            "forecast",
                        )
                        if key in row
                    }
                    for name, row in comparison["options"].items()
                }
            if self.models and context.phase == "contact" and not opening:
                choice.update(hits_taken=0, hits_dealt=0, enemy_damage=0, damage_dealt=0)
                choice["combat_features"] = self.models.combat.features(self._snapshot, target)
                if comparison and basis != "assigned":
                    self._last_forecast = choice["predictions"] = {
                        name: row["forecast"]
                        for name, row in comparison["options"].items()
                        if "forecast" in row
                    }
            if basis in {"estimated_advantage", "exploratory_trial", "risk_avoidance"}:
                self._changed += 1
            self._tick(now)
            return basis
        self._tick(now)
        return None

    def record_retreat_leg(self, snapshot, route):
        active = self._active
        if self.models and active and len(active.retreat_legs) < _MAX_CHOICES:
            active.retreat_legs.append(
                {
                    "at": self._elapsed(active, time.monotonic()),
                    "known_attackers": sorted(
                        set(active.attackers).union(
                            u["guid"]
                            for u in snapshot.get("nearby", ())
                            if u.get("guid")
                            and u.get("target") == snapshot["character"]["guid"]
                            and u.get("alive")
                        )
                    ),
                    "preceding_deaths": len(active.deaths),
                    "route_features": self.models.route.features(snapshot, route),
                    "route": [list(point) for point in route[:32]],
                }
            )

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
        if self.models:
            self._snapshot = snapshot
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
        if (
            self.models
            and (contact := self.opening("contact"))
            and not contact.get("superseded")
            and not contact.get("target_changed")
        ):
            if (
                kind == "unit_changed"
                and data.get("guid") == contact["target"]
                and data.get("health") is not None
            ):
                contact["last_target_health"] = data["health"]
            if kind in _ATTACK_EVENTS and own and self._alive:
                record_hit(contact, own, data, self._elapsed(self._active, now))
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
                if target == own and (damage := data.get("damage", 0)):
                    # Keep damage on the opening, even if a later poll logged a
                    # changed target. Stop charging contact when the tactic switches.
                    for phase in ("approach", "contact", "recovery"):
                        choice = self.opening(phase)
                        if choice and not choice.get("superseded"):
                            choice["damage_taken"] += damage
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
        active.clearance_at = active.ready_at = active.clearance_state = None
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
                if self.models:
                    active.clearance_state = self._position()
            if (
                self.models
                and active.ready_at is None
                and self.models.combat.is_ready(self._character)
            ):
                active.ready_at = self._elapsed(active, now)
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
            "schema_version": 2,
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
        if self.models:
            record.update(
                retreat_legs=active.retreat_legs,
                attacker_at={k: self._elapsed(active, v) for k, v in active.attackers.items()},
                combat_clearance_state=active.clearance_state if cleared else None,
                combat_ready_at=active.ready_at if cleared else None,
            )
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
        if self.models and self.use_experience:
            self.models.update(record)
        for choice, outcome in attributed_choices(record):
            self.history.add(EncounterContext(**choice["context"]), choice, outcome)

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
            "local_models": self.models is not None,
            "completed": self._completed,
            "contexts": len(self.history.contexts),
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
            "last_forecast": self._last_forecast,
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

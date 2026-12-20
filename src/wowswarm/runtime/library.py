"""Durable skill revisions and per-attempt outcomes for trusted local skills."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .replay_protocol import MAX_SOURCE_BYTES, SkillRef, bind_source

if TYPE_CHECKING:
    from .scheduler import Skill

type SkillFactory = Callable[[Mapping[str, Any]], Skill]
type Outcome = Literal["success", "failure", "interrupted", "progress"]


@dataclass(frozen=True, slots=True)
class SkillSource:
    """Source explicitly approved by the host for trusted live execution."""

    text: str

    def __post_init__(self) -> None:
        if len(self.text.encode()) > MAX_SOURCE_BYTES:
            raise ValueError("skill source exceeds the replay source limit")
        compile(self.text, "<saved skill>", "exec", dont_inherit=True)


@dataclass(frozen=True, slots=True)
class SkillReplay:
    ref: SkillRef
    attempt_id: str
    source: str
    entries: list


@dataclass(frozen=True, slots=True)
class SkillRevision:
    ref: SkillRef
    implementation: str
    defaults: dict[str, Any]
    expected_effects: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SkillMetrics:
    successes: int = 0
    failures: int = 0
    interruptions: int = 0
    progress: int = 0


@dataclass(frozen=True, slots=True)
class SkillOutcome:
    attempt_id: str
    outcome: Outcome
    reason: str | None
    finished_at: float
    duration_seconds: float


class SkillLibrary:
    """Save exact revisions and bind them to registered implementations."""

    def __init__(
        self, path: str | Path, implementations: Mapping[str, SkillFactory | SkillSource]
    ) -> None:
        self._path = Path(path).resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._implementations = dict(implementations)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_revision (
                    name TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    implementation TEXT NOT NULL,
                    defaults TEXT NOT NULL,
                    expected_effects TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (name, revision)
                )
            """)
            if "expected_effects" not in {
                column[1] for column in db.execute("PRAGMA table_info(skill_revision)")
            }:
                db.execute(
                    "ALTER TABLE skill_revision "
                    "ADD COLUMN expected_effects TEXT NOT NULL DEFAULT '[]'"
                )
            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_outcome (
                    id INTEGER PRIMARY KEY,
                    attempt_id TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK (outcome IN (
                        'success', 'failure', 'interrupted', 'progress'
                    )),
                    reason TEXT,
                    finished_at REAL NOT NULL,
                    duration_seconds REAL NOT NULL,
                    FOREIGN KEY (name, revision) REFERENCES skill_revision (name, revision)
                )
            """)
            db.execute(
                "CREATE INDEX IF NOT EXISTS skill_outcome_revision "
                "ON skill_outcome (name, revision, id)"
            )

            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_source (
                    name TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    source TEXT NOT NULL,
                    PRIMARY KEY (name, revision),
                    FOREIGN KEY (name, revision) REFERENCES skill_revision (name, revision)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_replay (
                    attempt_id TEXT PRIMARY KEY,
                    source_digest TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    FOREIGN KEY (attempt_id) REFERENCES skill_outcome (attempt_id)
                )
            """)

    def save(
        self,
        ref: SkillRef,
        implementation: str,
        *,
        defaults: Mapping[str, Any] | None = None,
        expected_effects: Iterable[str] = (),
    ) -> None:
        """Publish an immutable revision with its parameter defaults and expected effects."""
        if not ref.name or not ref.revision:
            raise ValueError("skill name and revision are required")
        if implementation not in self._implementations:
            raise KeyError(f"unknown skill implementation: {implementation}")
        if isinstance(expected_effects, str):
            raise ValueError("expected_effects must contain separate effect descriptions")
        effects = tuple(expected_effects)
        if any(not isinstance(effect, str) or not effect.strip() for effect in effects):
            raise ValueError("each expected effect must be a nonempty description")
        definition = (
            implementation,
            json.dumps(dict(defaults or {}), sort_keys=True, allow_nan=False),
            json.dumps(effects),
        )
        binding = self._implementations[implementation]
        source = binding.text if isinstance(binding, SkillSource) else None
        with closing(sqlite3.connect(self._path)) as db, db:
            inserted = db.execute(
                "INSERT INTO skill_revision "
                "(name, revision, implementation, defaults, expected_effects) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (name, revision) DO NOTHING",
                (ref.name, ref.revision, *definition),
            ).rowcount
            if inserted and source is not None:
                db.execute(
                    "INSERT INTO skill_source VALUES (?, ?, ?)", (ref.name, ref.revision, source)
                )
            if self._lookup(db, ref) != definition or self._source(db, ref) != source:
                raise ValueError(f"skill revision is already saved: {ref.name}@{ref.revision}")

    def describe(self, ref: SkillRef) -> SkillRevision:
        """Read revision metadata even when the implementation is unavailable."""
        with closing(sqlite3.connect(self._path)) as db:
            implementation, defaults, effects = self._lookup(db, ref)
        return SkillRevision(ref, implementation, json.loads(defaults), tuple(json.loads(effects)))

    def resolve(self, ref: SkillRef, inputs: Mapping[str, Any]) -> tuple[Skill, dict[str, Any]]:
        revision = self.describe(ref)
        if revision.implementation not in self._implementations:
            raise KeyError(f"skill implementation is unavailable: {revision.implementation}")
        arguments = {**revision.defaults, **inputs}
        binding = self._implementations[revision.implementation]
        with closing(sqlite3.connect(self._path)) as db:
            source = self._source(db, ref)
        digest = None
        if isinstance(binding, SkillSource):
            if source != binding.text:
                raise ValueError("approved source does not match the saved skill revision")
            from .scheduler import Skill

            namespace = bind_source(binding.text)
            skill = Skill(ref.name, namespace["run"], precondition=namespace.get("precondition"))
            digest = sha256(binding.text.encode()).hexdigest()
        else:
            if source is not None:
                raise ValueError("saved skill requires its approved source")
            skill = binding(arguments)
        return (
            replace(
                skill,
                name=ref.name,
                revision=ref.revision,
                expected_effects=revision.expected_effects,
                _library=self,
                _source_digest=digest,
            ),
            arguments,
        )

    def record_outcome(
        self,
        ref: SkillRef,
        attempt_id: str,
        outcome: Outcome,
        *,
        reason: str | None,
        duration_seconds: float,
        source_digest: str | None = None,
        replay: str | None = None,
    ) -> None:
        """Persist one terminal outcome per started attempt."""
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            inserted = db.execute(
                "INSERT INTO skill_outcome (attempt_id, name, revision, outcome, reason, "
                "finished_at, duration_seconds) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (attempt_id) DO NOTHING",
                (
                    attempt_id,
                    ref.name,
                    ref.revision,
                    outcome,
                    reason,
                    time.time(),
                    duration_seconds,
                ),
            ).rowcount
            if inserted and replay is not None and source_digest is not None:
                db.execute(
                    "INSERT INTO skill_replay VALUES (?, ?, ?)", (attempt_id, source_digest, replay)
                )

    def replay(self, attempt_id: str) -> SkillReplay:
        """Open a captured failed attempt and its exact saved source."""
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT o.name, o.revision, s.source, r.source_digest, r.evidence "
                "FROM skill_replay r JOIN skill_outcome o USING (attempt_id) "
                "JOIN skill_source s USING (name, revision) WHERE r.attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"no replay was captured for attempt {attempt_id}")
        name, revision, source, digest, evidence = row
        if sha256(source.encode()).hexdigest() != digest:
            raise ValueError("saved source does not match the recorded attempt")
        return SkillReplay(SkillRef(name, revision), attempt_id, source, json.loads(evidence))

    def metrics(self, ref: SkillRef) -> SkillMetrics:
        with closing(sqlite3.connect(self._path)) as db:
            self._lookup(db, ref)
            counts = dict(
                db.execute(
                    "SELECT outcome, count(*) FROM skill_outcome "
                    "WHERE name = ? AND revision = ? GROUP BY outcome",
                    (ref.name, ref.revision),
                )
            )
        return SkillMetrics(
            successes=counts.get("success", 0),
            failures=counts.get("failure", 0),
            interruptions=counts.get("interrupted", 0),
            progress=counts.get("progress", 0),
        )

    def history(self, ref: SkillRef, *, limit: int = 50) -> list[SkillOutcome]:
        """Read recent outcomes for a revision, newest first."""
        if limit < 1:
            raise ValueError("history limit must be positive")
        with closing(sqlite3.connect(self._path)) as db:
            self._lookup(db, ref)
            return [
                SkillOutcome(*row)
                for row in db.execute(
                    "SELECT attempt_id, outcome, reason, finished_at, duration_seconds "
                    "FROM skill_outcome WHERE name = ? AND revision = ? ORDER BY id DESC LIMIT ?",
                    (ref.name, ref.revision, limit),
                )
            ]

    @staticmethod
    def _source(db: sqlite3.Connection, ref: SkillRef) -> str | None:
        row = db.execute(
            "SELECT source FROM skill_source WHERE name = ? AND revision = ?",
            (ref.name, ref.revision),
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def _lookup(db: sqlite3.Connection, ref: SkillRef) -> tuple[str, str, str]:
        entry = db.execute(
            "SELECT implementation, defaults, expected_effects FROM skill_revision "
            "WHERE name = ? AND revision = ?",
            (ref.name, ref.revision),
        ).fetchone()
        if entry is None:
            raise KeyError(f"unknown skill revision: {ref.name}@{ref.revision}")
        return entry

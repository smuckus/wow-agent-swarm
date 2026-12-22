"""Durable skill revisions and per-attempt outcomes for trusted local skills."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .authoring import IMPLEMENTATION, bind_authored, child_calls, validate_definition
from .replay_protocol import MAX_SOURCE_BYTES, SkillRef, bind_source

if TYPE_CHECKING:
    from .scheduler import Skill

type SkillFactory = Callable[[Mapping[str, Any]], Skill]
type Outcome = Literal["success", "failure", "interrupted", "progress"]

MAX_SKILL_DESCRIPTION = 500
MAX_SKILL_SCHEMA_BYTES = 8192
MAX_SKILL_TAGS = 16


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
    description: str = ""
    input_schema: dict[str, Any] | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillMetrics:
    successes: int = 0
    failures: int = 0
    interruptions: int = 0
    progress: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "successes": self.successes,
            "failures": self.failures,
            "interruptions": self.interruptions,
            "progress": self.progress,
        }


@dataclass(frozen=True, slots=True)
class SkillCard:
    """Compact planner-facing metadata for the latest saved revision."""

    ref: SkillRef
    description: str
    inputs: dict[str, Any]
    defaults: dict[str, Any]
    expected_effects: tuple[str, ...]
    tags: tuple[str, ...]
    metrics: SkillMetrics

    def to_dict(self) -> dict[str, Any]:
        result = {
            "name": self.ref.name,
            "revision": self.ref.revision,
            "description": self.description,
            "inputs": self.inputs,
            "expected_effects": list(self.expected_effects),
            "metrics": self.metrics.as_dict(),
        }
        if self.defaults:
            result["defaults"] = self.defaults
        if self.tags:
            result["tags"] = list(self.tags)
        return result


def _validate_input_value(skill: str, name: str, spec: Mapping[str, Any], value: Any) -> None:
    expected = spec.get("type")
    types = expected if isinstance(expected, list) else [expected]
    checks = {
        "string": isinstance(value, str),
        "integer": type(value) is int,
        "number": type(value) is int or (type(value) is float and math.isfinite(value)),
        "boolean": isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, Mapping),
    }
    if not any(checks.get(kind, True) if isinstance(kind, str) else True for kind in types):
        raise ValueError(f"invalid {name} for {skill}: expected {expected}")
    if "enum" in spec and value not in spec["enum"]:
        raise ValueError(f"invalid {name} for {skill}: choose one of {list(spec['enum'])}")
    if isinstance(value, str):
        if "minLength" in spec and len(value) < int(spec["minLength"]):
            raise ValueError(f"{name} for {skill} is too short")
        if "maxLength" in spec and len(value) > int(spec["maxLength"]):
            raise ValueError(f"{name} for {skill} is too long")
    if type(value) in (int, float) and not isinstance(value, bool):
        if "minimum" in spec and value < spec["minimum"]:
            raise ValueError(f"{name} for {skill} is below its minimum")
        if "maximum" in spec and value > spec["maximum"]:
            raise ValueError(f"{name} for {skill} is above its maximum")
    if isinstance(value, list):
        if "minItems" in spec and len(value) < int(spec["minItems"]):
            raise ValueError(f"{name} for {skill} has too few items")
        if "maxItems" in spec and len(value) > int(spec["maxItems"]):
            raise ValueError(f"{name} for {skill} has too many items")
        if isinstance(spec.get("items"), Mapping):
            for item in value:
                _validate_input_value(skill, f"{name} item", spec["items"], item)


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
                    description TEXT NOT NULL DEFAULT '',
                    input_schema TEXT,
                    tags TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (name, revision)
                )
            """)
            columns = {column[1] for column in db.execute("PRAGMA table_info(skill_revision)")}
            for name, declaration in (
                ("expected_effects", "TEXT NOT NULL DEFAULT '[]'"),
                ("description", "TEXT NOT NULL DEFAULT ''"),
                ("input_schema", "TEXT"),
                ("tags", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE skill_revision ADD COLUMN {name} {declaration}")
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
        description: str = "",
        input_schema: Mapping[str, Any] | None = None,
        tags: Iterable[str] = (),
        _program: str | None = None,
    ) -> None:
        """Publish an immutable revision with planner-facing metadata."""
        if not ref.name or not ref.revision:
            raise ValueError("skill name and revision are required")
        if implementation == IMPLEMENTATION:
            if _program is None:
                raise ValueError("use publish_authored for a program")
        elif implementation not in self._implementations:
            raise KeyError(f"unknown skill implementation: {implementation}")
        if isinstance(expected_effects, str):
            raise ValueError("expected_effects must contain separate effect descriptions")
        if not isinstance(description, str) or len(description) > MAX_SKILL_DESCRIPTION:
            raise ValueError("skill description must be a bounded string")
        if input_schema is not None and not isinstance(input_schema, Mapping):
            raise ValueError("skill input_schema must be a mapping")
        schema = dict(input_schema) if input_schema is not None else None
        if schema is not None and any(
            not isinstance(name, str) or not isinstance(spec, Mapping)
            for name, spec in schema.items()
        ):
            raise ValueError("each skill input schema entry must be a named mapping")
        schema_text = (
            json.dumps(schema, sort_keys=True, allow_nan=False) if schema is not None else None
        )
        if schema_text is not None and len(schema_text.encode()) > MAX_SKILL_SCHEMA_BYTES:
            raise ValueError("skill input_schema is too large")
        if isinstance(tags, str):
            raise ValueError("tags must contain separate values")
        tag_values = tuple(tags)
        if any(not isinstance(tag, str) or not tag.strip() for tag in tag_values):
            raise ValueError("each skill tag must be a nonempty string")
        normalized_tags = tuple(dict.fromkeys(tag.strip() for tag in tag_values))
        if len(normalized_tags) > MAX_SKILL_TAGS or any(len(tag) > 32 for tag in normalized_tags):
            raise ValueError("skill tags are too numerous or too long")
        effects = tuple(expected_effects)
        if any(not isinstance(effect, str) or not effect.strip() for effect in effects):
            raise ValueError("each expected effect must be a nonempty description")
        definition = (
            implementation,
            json.dumps(dict(defaults or {}), sort_keys=True, allow_nan=False),
            json.dumps(effects),
            description.strip(),
            schema_text,
            json.dumps(normalized_tags),
        )
        binding = self._implementations.get(implementation)
        source = binding.text if isinstance(binding, SkillSource) else _program
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if _program is not None and (
                ref.name in self._implementations or db.execute(
                    "SELECT 1 FROM skill_revision WHERE name = ? AND implementation != ?",
                    (ref.name, IMPLEMENTATION),
                ).fetchone()
            ):
                raise ValueError(f"authored skills cannot replace a built-in skill: {ref.name}")
            inserted = db.execute(
                "INSERT INTO skill_revision "
                "(name, revision, implementation, defaults, expected_effects, description, "
                "input_schema, tags) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (name, revision) DO NOTHING",
                (ref.name, ref.revision, *definition),
            ).rowcount
            if inserted and source is not None:
                db.execute(
                    "INSERT INTO skill_source VALUES (?, ?, ?)", (ref.name, ref.revision, source)
                )
            if self._lookup(db, ref) != definition or self._source(db, ref) != source:
                raise ValueError(f"skill revision is already saved: {ref.name}@{ref.revision}")

    def publish_authored(self, definition: dict) -> SkillRef:
        """Validate a data-only skill and pin every child to an immutable revision."""
        program = validate_definition(definition)
        for child in child_calls(program["body"]):
            requested = child.get("revision", "latest")
            ref = (
                self.latest(child["skill"]).ref if requested == "latest"
                else SkillRef(child["skill"], requested)
            )
            target = self.describe(ref)
            if target.input_schema is not None:
                provided = set(child["inputs"])
                required = {
                    key for key, spec in target.input_schema.items() if spec.get("required")
                }
                if (
                    provided - target.input_schema.keys()
                    or required - provided - target.defaults.keys()
                ):
                    raise ValueError(f"authored call has invalid arguments for {ref.name}")
            child["revision"] = ref.revision
        source = json.dumps(program, sort_keys=True, allow_nan=False)
        ref = SkillRef(program["name"], "authored-" + sha256(source.encode()).hexdigest()[:16])
        self.save(
            ref, IMPLEMENTATION, description=program["description"],
            input_schema=program["input_schema"], tags=("authored",), _program=source,
        )
        return ref

    def authored_cards(self) -> list[SkillCard]:
        """Return the latest published revision of each agent-authored skill."""
        with closing(sqlite3.connect(self._path)) as db:
            revisions = db.execute(
                "SELECT name, revision FROM skill_revision r WHERE implementation = ? AND "
                "rowid = (SELECT MAX(rowid) FROM skill_revision WHERE name = r.name) ORDER BY name",
                (IMPLEMENTATION,),
            ).fetchall()
        return [self.card(SkillRef(*revision)) for revision in revisions]

    def describe(self, ref: SkillRef) -> SkillRevision:
        """Read revision metadata even when the implementation is unavailable."""
        with closing(sqlite3.connect(self._path)) as db:
            implementation, defaults, effects, description, schema, tags = self._lookup(db, ref)
        return SkillRevision(
            ref,
            implementation,
            json.loads(defaults),
            tuple(json.loads(effects)),
            description,
            json.loads(schema) if schema is not None else None,
            tuple(json.loads(tags)),
        )

    def card(self, ref: SkillRef) -> SkillCard:
        """Read full planner-facing metadata for one exact revision."""
        revision = self.describe(ref)
        return SkillCard(
            revision.ref,
            revision.description,
            revision.input_schema or {},
            revision.defaults,
            revision.expected_effects,
            revision.tags,
            self.metrics(ref),
        )

    def latest(self, name: str) -> SkillCard:
        """Return the newest saved revision of a skill."""
        if not isinstance(name, str) or not name:
            raise ValueError("skill name is required")
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT revision FROM skill_revision WHERE name = ? ORDER BY rowid DESC LIMIT 1",
                (name,),
            ).fetchone()
        if row is None:
            raise KeyError(f"unknown skill: {name}")
        return self.card(SkillRef(name, row[0]))

    def list_skills(self, *, limit: int = 50) -> list[SkillCard]:
        """List the newest revision of each saved skill."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("skill list limit must be between 1 and 100")
        return self._cards(limit=limit)

    def find_skills(
        self,
        query: str = "",
        *,
        tags: Iterable[str] = (),
        limit: int = 20,
        include_unmatched: bool = False,
    ) -> list[SkillCard]:
        """Return compact cards ranked by simple metadata text overlap."""
        if not isinstance(query, str):
            raise ValueError("skill query must be a string")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("skill search limit must be between 1 and 100")
        if isinstance(tags, str):
            raise ValueError("tags must contain separate values")
        required_tags = {tag.casefold() for tag in tags if isinstance(tag, str) and tag}
        cards = [
            card
            for card in self._cards()
            if not required_tags or required_tags <= {tag.casefold() for tag in card.tags}
        ]
        tokens = [
            token
            for token in re.findall(r"[a-z0-9]+", query.casefold())
            if token
            not in {
                "a",
                "an",
                "and",
                "at",
                "be",
                "for",
                "in",
                "is",
                "of",
                "on",
                "or",
                "the",
                "to",
                "with",
                "you",
                "your",
            }
        ]
        if not tokens:
            return cards[:limit]

        def score(card: SkillCard) -> int:
            haystack = " ".join(
                (
                    card.ref.name,
                    card.description,
                    " ".join(card.tags),
                    " ".join(card.expected_effects),
                    " ".join(card.inputs),
                )
            ).casefold()
            return sum(token in haystack for token in set(tokens))

        ranked = sorted(
            ((score(card), card) for card in cards),
            key=lambda entry: (-entry[0], entry[1].ref.name.casefold()),
        )
        matched = [card for value, card in ranked if value > 0]
        if matched and not include_unmatched:
            return matched[:limit]
        remaining = [card for _value, card in ranked if not matched or card not in matched]
        return [*matched, *remaining][:limit] if matched else cards[:limit]

    def validate_inputs(self, ref: SkillRef, inputs: Mapping[str, Any]) -> dict[str, Any]:
        """Validate planner inputs against the saved revision's metadata."""
        if not isinstance(inputs, Mapping):
            raise ValueError("skill inputs must be a mapping")
        revision = self.describe(ref)
        schema = revision.input_schema
        data = dict(inputs)
        if schema is None:
            return data
        unknown = sorted(set(data) - set(schema))
        if unknown:
            raise ValueError(f"unknown inputs for {ref.name}: {unknown}")
        merged = {**revision.defaults, **data}
        for name, spec in schema.items():
            if not isinstance(spec, Mapping):
                continue
            if spec.get("required") and name not in merged:
                raise ValueError(f"missing required input for {ref.name}: {name}")
            if name in merged:
                _validate_input_value(ref.name, name, spec, merged[name])
        return data

    def _cards(self, *, limit: int | None = None) -> list[SkillCard]:
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute(
                "SELECT r.name, r.revision FROM skill_revision r "
                "JOIN (SELECT name, MAX(rowid) AS newest FROM skill_revision GROUP BY name) latest "
                "ON r.rowid = latest.newest "
                "ORDER BY r.name COLLATE NOCASE"
            ).fetchall()
        if limit is not None:
            rows = rows[:limit]
        return [self.card(SkillRef(name, revision)) for name, revision in rows]

    def resolve(self, ref: SkillRef, inputs: Mapping[str, Any]) -> tuple[Skill, dict[str, Any]]:
        revision = self.describe(ref)
        if revision.implementation not in self._implementations and (
            revision.implementation != IMPLEMENTATION
        ):
            raise KeyError(f"skill implementation is unavailable: {revision.implementation}")
        arguments = {**revision.defaults, **inputs}
        binding = self._implementations.get(revision.implementation)
        with closing(sqlite3.connect(self._path)) as db:
            source = self._source(db, ref)
        digest = None
        if revision.implementation == IMPLEMENTATION:
            if source is None:
                raise ValueError("authored skill revision has no definition")
            self.validate_inputs(ref, inputs)
            skill = bind_authored(validate_definition(json.loads(source)))
        elif isinstance(binding, SkillSource):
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
    def _lookup(
        db: sqlite3.Connection, ref: SkillRef
    ) -> tuple[str, str, str, str, str | None, str]:
        entry = db.execute(
            "SELECT implementation, defaults, expected_effects, description, input_schema, tags "
            "FROM skill_revision "
            "WHERE name = ? AND revision = ?",
            (ref.name, ref.revision),
        ).fetchone()
        if entry is None:
            raise KeyError(f"unknown skill revision: {ref.name}@{ref.revision}")
        return entry

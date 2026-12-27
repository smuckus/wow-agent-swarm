"""Durable skill revisions and per-attempt outcomes for trusted local skills."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .authoring import IMPLEMENTATION, bind_authored, child_calls, validate_definition
from .hypothesis import assess_hypothesis, comparable, has_escape_outcome
from .replay_protocol import MAX_SOURCE_BYTES, SkillRef, bind_source
from .skill_effects import STARTER_EFFECTS, Effect, authored_effects
from .tactics import specialize

if TYPE_CHECKING:
    from .scheduler import Skill

type SkillFactory = Callable[[Mapping[str, Any]], Skill]
type Outcome = Literal["success", "failure", "interrupted", "progress"]

SANDBOX_ARTIFACT = "sandbox-artifact"
MAX_SKILL_DESCRIPTION = 500
MAX_SKILL_SCHEMA_BYTES = 8192
MAX_SKILL_TAGS = 16
WORKSPACE_TRIAL_DECISIONS = 20
WORKSPACE_TRIAL_SECONDS = 15 * 60
WAITING_WORKSPACE_LIMIT = 8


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
    guidance: dict[str, str] | None = None
    effects: tuple[Effect, ...] = ()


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
    guidance: dict[str, str] | None = None
    trial_status: str | None = None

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
        if self.guidance:
            result["guidance"] = self.guidance
        if self.trial_status:
            result["trial_status"] = self.trial_status
        return result


def _without_omitted_inputs(
    schema: Mapping[str, Any] | None,
    inputs: Mapping[str, Any],
) -> dict[str, Any]:
    data = dict(inputs)
    for name, value in inputs.items():
        spec = schema.get(name) if schema is not None else None
        if value is not None or not isinstance(spec, Mapping) or spec.get("required"):
            continue
        expected = spec.get("type")
        types = expected if isinstance(expected, list) else [expected]
        if "null" not in types and None not in spec.get("enum", ()):
            del data[name]
    return data


def validate_skill_inputs(
    skill: str,
    schema: Mapping[str, Any] | None,
    inputs: Mapping[str, Any],
    defaults: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate a skill call, treating optional non-nullable nulls as omitted."""
    if not isinstance(inputs, Mapping):
        raise ValueError("skill inputs must be a mapping")
    data = _without_omitted_inputs(schema, inputs)
    if schema is None:
        return data
    unknown = sorted(set(data) - set(schema))
    if unknown:
        raise ValueError(f"unknown inputs for {skill}: {unknown}")
    merged = {**defaults, **data}
    for name, spec in schema.items():
        if not isinstance(spec, Mapping):
            continue
        if spec.get("required") and name not in merged:
            raise ValueError(f"missing required input for {skill}: {name}")
        if name in merged:
            _validate_input_value(skill, name, spec, merged[name])
    return data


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
        "null": value is None,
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
        self,
        path: str | Path,
        implementations: Mapping[str, SkillFactory | SkillSource],
        *,
        hidden_names: Iterable[str] = (),
    ) -> None:
        self._path = Path(path).resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._implementations = dict(implementations)
        self._hidden_names = frozenset(hidden_names)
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
                CREATE TABLE IF NOT EXISTS skill_trial (
                    name TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    episode TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'accepted', 'rejected')),
                    PRIMARY KEY (name, revision),
                    FOREIGN KEY (name, revision) REFERENCES skill_revision (name, revision)
                )
            """)
            trial_columns = {row[1] for row in db.execute("PRAGMA table_info(skill_trial)")}
            for name, declaration in (
                ("published_at", "REAL"),
                ("planner_decisions", "INTEGER NOT NULL DEFAULT 0"),
                ("started_at", "REAL"),
                ("expiry", "TEXT"),
                ("baseline_revision", "TEXT"),
            ):
                if name not in trial_columns:
                    db.execute(f"ALTER TABLE skill_trial ADD COLUMN {name} {declaration}")
            for (episode,) in db.execute(
                "SELECT episode FROM skill_trial WHERE status='pending' AND published_at IS NULL"
            ).fetchall():
                output = Path(self._path).parent / "learning" / Path(episode).name
                try:
                    published = output.stat().st_mtime
                except OSError:
                    published = time.time()
                db.execute(
                    "UPDATE skill_trial SET published_at=? WHERE episode=?", (published, episode)
                )
            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_trial_attempt (
                    attempt_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    died INTEGER NOT NULL,
                    evidence TEXT,
                    FOREIGN KEY (name, revision) REFERENCES skill_trial (name, revision)
                )
            """)
            if "assessment" not in {
                row[1] for row in db.execute("PRAGMA table_info(skill_trial_attempt)")
            }:
                db.execute("ALTER TABLE skill_trial_attempt ADD COLUMN assessment TEXT")
            # Retire legacy fight promotions whose only proof was proximity.
            # Keep the authored source, attempts and original assessment for replay.
            db.execute("""
                UPDATE skill_trial SET status='rejected', expiry='insufficient_evidence'
                WHERE name='fight' AND status='accepted' AND EXISTS (
                    SELECT 1 FROM skill_trial_attempt a
                    WHERE a.name=skill_trial.name AND a.revision=skill_trial.revision
                    AND json_valid(a.evidence)
                    AND json_extract(a.evidence, '$.kind')='hypothesis_verified'
                    AND json_type(a.evidence, '$.candidate_evidence.distance') IS NOT NULL
                    AND json_type(a.evidence, '$.candidate_defeat') IS NULL
                )
            """)
            if "started_at" not in trial_columns:
                db.execute("""
                    UPDATE skill_trial SET started_at=published_at
                    WHERE status='pending' AND EXISTS (
                        SELECT 1 FROM skill_trial_attempt a
                        WHERE a.name=skill_trial.name AND a.revision=skill_trial.revision
                    )
                """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_observation (
                    id INTEGER PRIMARY KEY, attempt_id TEXT UNIQUE,
                    name TEXT NOT NULL, revision TEXT NOT NULL,
                    inputs TEXT NOT NULL, observation TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS skill_observation_skill
                ON skill_observation (name, revision, inputs, id)
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_trial_dependency (
                    child_name TEXT NOT NULL,
                    child_revision TEXT NOT NULL,
                    parent_name TEXT NOT NULL,
                    parent_revision TEXT NOT NULL,
                    PRIMARY KEY (child_name, child_revision),
                    FOREIGN KEY (child_name, child_revision)
                        REFERENCES skill_revision(name, revision),
                    FOREIGN KEY (parent_name, parent_revision)
                        REFERENCES skill_trial(name, revision)
                )
            """)
            db.execute("""
                CREATE VIEW IF NOT EXISTS visible_skill_revision AS
                SELECT r.rowid AS id, r.* FROM skill_revision r
                LEFT JOIN skill_trial t USING (name, revision)
                LEFT JOIN skill_trial_dependency d
                    ON (child_name, child_revision) = (r.name, r.revision)
                LEFT JOIN skill_trial b ON (b.name, b.revision) = (d.parent_name, d.parent_revision)
                WHERE t.status IS NOT 'rejected'
                    AND (d.child_name IS NULL OR b.status = 'accepted')
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS skill_replay (
                    attempt_id TEXT PRIMARY KEY,
                    source_digest TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    FOREIGN KEY (attempt_id) REFERENCES skill_outcome (attempt_id)
                )
            """)

    def save_artifact(self, ref: SkillRef, source: str, *, episode: str | None = None) -> None:
        """Keep an inert artifact in a private library for an external interpreter."""
        if not source or len(source.encode()) > MAX_SOURCE_BYTES:
            raise ValueError("Expected a bounded program")
        self.save(ref, SANDBOX_ARTIFACT, _program=source, _trial_episode=episode)

    def artifact(self, ref: SkillRef) -> str:
        with closing(sqlite3.connect(self._path)) as db:
            if self._lookup(db, ref)[0] == SANDBOX_ARTIFACT:
                source = self._source(db, ref)
                if source is not None:
                    return source
        raise ValueError("Expected a sandbox artifact")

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
        _trial_episode: str | None = None,
        _connection: sqlite3.Connection | None = None,
    ) -> None:
        """Publish an immutable revision with planner-facing metadata."""
        if not ref.name or not ref.revision:
            raise ValueError("skill name and revision are required")
        if implementation == IMPLEMENTATION:
            if _program is None:
                raise ValueError("use publish_authored for a program")
        elif implementation == SANDBOX_ARTIFACT:
            if not _program or implementation in self._implementations:
                raise ValueError("Use save_artifact in an isolated library")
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
        connection = (
            closing(sqlite3.connect(self._path))
            if _connection is None
            else (nullcontext(_connection))
        )
        with connection as db, db if _connection is None else nullcontext():
            if _connection is None:
                db.execute("BEGIN IMMEDIATE")
            if (
                _program is not None
                and implementation != SANDBOX_ARTIFACT
                and (
                    ref.name in self._implementations
                    or db.execute(
                        "SELECT 1 FROM skill_revision WHERE name = ? AND implementation != ?",
                        (ref.name, IMPLEMENTATION),
                    ).fetchone()
                )
                and (_connection is None or self.starter_card(ref.name) is None)
            ):
                raise ValueError(f"authored skills cannot replace a built-in skill: {ref.name}")
            if implementation == SANDBOX_ARTIFACT and (
                ref.name in self._implementations
                or db.execute(
                    "SELECT 1 FROM skill_revision WHERE name=? AND implementation!=?",
                    (ref.name, SANDBOX_ARTIFACT),
                ).fetchone()
            ):
                raise ValueError("A sandbox artifact cannot replace a scheduler skill")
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
            if inserted and _trial_episode is not None:
                db.execute(
                    "INSERT INTO skill_trial (name, revision, episode, published_at) "
                    "VALUES (?, ?, ?, ?)",
                    (ref.name, ref.revision, _trial_episode, time.time()),
                )
            if self._lookup(db, ref) != definition or self._source(db, ref) != source:
                raise ValueError(f"skill revision is already saved: {ref.name}@{ref.revision}")

    def built_in_names(self) -> frozenset[str]:
        """Names a model-authored workspace cannot shadow."""
        with closing(sqlite3.connect(self._path)) as db:
            saved = db.execute(
                "SELECT DISTINCT name FROM skill_revision WHERE implementation != ?",
                (IMPLEMENTATION,),
            )
            return frozenset(self._implementations) | frozenset(name for (name,) in saved)

    def starter_refs(self) -> dict[str, SkillRef]:
        """Return shipped planner-facing skills with a published input contract."""
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute(
                "SELECT name, revision, implementation FROM skill_revision "
                "WHERE implementation != ? AND input_schema IS NOT NULL ORDER BY rowid DESC",
                (IMPLEMENTATION,),
            ).fetchall()
        refs = {}
        for name, revision, implementation in rows:
            if implementation in self._implementations and name not in self._hidden_names:
                refs.setdefault(name, SkillRef(name, revision))
        return refs

    def starter_cards(self) -> dict[str, SkillCard]:
        return {name: self.card(ref) for name, ref in self.starter_refs().items()}

    def starter_card(self, name: str) -> SkillCard | None:
        if name in self._hidden_names:
            return None
        with closing(sqlite3.connect(self._path)) as db:
            revision = next(
                (
                    rev
                    for rev, implementation in db.execute(
                        "SELECT revision, implementation FROM skill_revision WHERE name = ? "
                        "AND implementation != ? AND input_schema IS NOT NULL ORDER BY rowid DESC",
                        (name, IMPLEMENTATION),
                    )
                    if implementation in self._implementations
                ),
                None,
            )
        return self.card(SkillRef(name, revision)) if revision is not None else None

    def prepare_authored(
        self,
        definition: dict,
        *,
        workspace: dict[SkillRef, dict] | None = None,
    ) -> dict:
        """Validate a program and pin its child revisions without publishing it."""
        name = definition.get("name") if isinstance(definition, dict) else None
        starter = self.starter_card(name) if isinstance(name, str) else None
        program = validate_definition(
            definition,
            inherited_inputs=starter.inputs if starter else None,
        )
        for child in child_calls(program["body"]):
            requested = child.get("revision", "latest")
            ref = SkillRef(child["skill"], requested)
            if workspace and ref in workspace:
                child_starter = self.starter_card(ref.name)
                schema = workspace[ref]["input_schema"]
                defaults = child_starter.defaults if child_starter else {}
            else:
                ref = (
                    self.latest(child["skill"]).ref
                    if requested == "latest"
                    else SkillRef(child["skill"], requested)
                )
                target = self.describe(ref)
                schema, defaults = target.input_schema, target.defaults
            if schema is not None:
                provided = set(child["inputs"])
                required = {key for key, spec in schema.items() if spec.get("required")}
                unknown = provided - schema.keys()
                missing = required - provided - defaults.keys()
                if unknown or missing:
                    problems = []
                    if unknown:
                        problems.append(f"unexpected {', '.join(sorted(unknown))}")
                    if missing:
                        problems.append(f"missing {', '.join(sorted(missing))}")
                    raise ValueError(
                        f"authored call has invalid arguments for {ref.name}: "
                        f"{'; '.join(problems)}. "
                        f"Allowed inputs: {', '.join(sorted(schema)) or 'none'}"
                    )
            child["revision"] = ref.revision
        return program

    def publish_authored(self, definition: dict, *, trial_episode: str | None = None) -> SkillRef:
        """Publish a validated program as an ordinary revision or a monitored trial."""
        return self._save_program(self.prepare_authored(definition), trial_episode)

    @staticmethod
    def program_ref(program: dict) -> SkillRef:
        source = json.dumps(program, sort_keys=True, allow_nan=False)
        return SkillRef(program["name"], "authored-" + sha256(source.encode()).hexdigest()[:16])

    def _save_program(
        self,
        program: dict,
        episode: str | None,
        *,
        db=None,
        revision: str | None = None,
    ) -> SkillRef:
        source = json.dumps(program, sort_keys=True, allow_nan=False)
        ref = SkillRef(program["name"], revision) if revision else self.program_ref(program)
        starter = self.starter_card(ref.name)
        self.save(
            ref,
            IMPLEMENTATION,
            description=program["description"],
            input_schema=program["input_schema"],
            defaults=starter.defaults if starter else None,
            expected_effects=starter.expected_effects if starter else (),
            tags=("authored", *(starter.tags if starter else ())),
            _program=source,
            _trial_episode=episode,
            _connection=db,
        )
        return ref

    def publish_workspace(
        self,
        programs: dict[SkillRef, dict],
        entry: SkillRef,
        *,
        episode: str,
    ) -> SkillRef:
        """Save every skill in one Git commit, with one entry point for its live trial."""
        if entry not in programs or any(ref.revision != entry.revision for ref in programs):
            raise ValueError("a workspace trial requires one commit and an entry skill")
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM skill_trial WHERE name=? AND revision=?",
                (entry.name, entry.revision),
            ).fetchone():
                if any(
                    self._source(db, ref) != json.dumps(program, sort_keys=True, allow_nan=False)
                    for ref, program in programs.items()
                ):
                    raise ValueError("workspace revision is already saved with different programs")
                return entry
            baseline = None
            if programs[entry].get("hypothesis"):
                starter = self.starter_card(entry.name)
                if starter is not None:
                    baseline = starter.ref.revision
                else:
                    row = db.execute(
                        """
                        SELECT r.revision FROM visible_skill_revision r
                        LEFT JOIN skill_trial t USING (name, revision)
                        WHERE r.name=? AND t.status IS NOT 'pending'
                        ORDER BY r.id DESC LIMIT 1
                        """,
                        (entry.name,),
                    ).fetchone()
                    if row:
                        baseline = row[0]
                if baseline is None:
                    raise ValueError(
                        "a comparative hypothesis needs an existing reference revision"
                    )
            self._save_program(programs[entry], episode, db=db, revision=entry.revision)
            if baseline is not None:
                db.execute(
                    "UPDATE skill_trial SET baseline_revision=? WHERE episode=?",
                    (baseline, episode),
                )
            for ref, program in programs.items():
                if ref == entry:
                    continue
                self._save_program(program, None, db=db, revision=ref.revision)
                db.execute(
                    "INSERT INTO skill_trial_dependency VALUES (?, ?, ?, ?)",
                    (ref.name, ref.revision, entry.name, entry.revision),
                )
            # An unseen opportunity must not reserve the publisher. Prefer the newest
            # unstarted candidate for each entry, and bound the dormant set per agent.
            db.execute(
                """
                UPDATE skill_trial SET status='rejected', expiry='superseded_untested'
                WHERE name=? AND revision<>? AND status='pending'
                  AND length(revision)=49 AND started_at IS NULL
            """,
                (entry.name, entry.revision),
            )
            db.execute(
                """
                UPDATE skill_trial SET status='rejected', expiry='superseded_untested'
                WHERE rowid IN (
                    SELECT rowid FROM skill_trial
                    WHERE status='pending' AND length(revision)=49 AND started_at IS NULL
                    ORDER BY published_at DESC, rowid DESC LIMIT -1 OFFSET ?
                )
            """,
                (WAITING_WORKSPACE_LIMIT,),
            )
        return entry

    def workspace_trial_pending(self) -> bool:
        with closing(sqlite3.connect(self._path)) as db:
            return (
                db.execute(
                    "SELECT 1 FROM skill_trial WHERE status = 'pending' AND length(revision) = 49",
                ).fetchone()
                is not None
            )

    def start_workspace_trial(self, ref: SkillRef) -> dict | None:
        """Open the window on the first validated planner dispatch of this entry."""
        with closing(sqlite3.connect(self._path)) as db, db:
            row = db.execute(
                """
                UPDATE skill_trial SET started_at=?, planner_decisions=0
                WHERE name=? AND revision=? AND status='pending'
                  AND length(revision)=49 AND started_at IS NULL
                RETURNING episode, started_at
            """,
                (time.time(), ref.name, ref.revision),
            ).fetchone()
        if row is None:
            return None
        return {
            "status": "started",
            "skill": ref.name,
            "revision": ref.revision,
            "episode": row[0],
            "started_at": row[1],
        }

    def advance_workspace_trial_windows(self, *, decision_completed: bool = False) -> list[dict]:
        """Advance only windows opened by actual opportunities."""
        expired = []
        now = time.time()
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""
                SELECT t.name, t.revision, episode, started_at, planner_decisions,
                       (SELECT count(*) FROM skill_trial_attempt a
                        WHERE a.name=t.name AND a.revision=t.revision)
                FROM skill_trial t WHERE status='pending' AND length(revision)=49
                  AND started_at IS NOT NULL
            """).fetchall()
            for name, revision, episode, started, previous_decisions, attempts in rows:
                decisions = previous_decisions + int(decision_completed)
                reason = (
                    "decision_limit"
                    if decisions >= WORKSPACE_TRIAL_DECISIONS
                    else "time_limit"
                    if now - started >= WORKSPACE_TRIAL_SECONDS
                    else None
                )
                if reason is None:
                    if decision_completed:
                        db.execute(
                            "UPDATE skill_trial SET planner_decisions=? WHERE episode=?",
                            (decisions, episode),
                        )
                    continue
                status = "expired_inconclusive" if attempts else "expired_untested"
                db.execute(
                    """
                    UPDATE skill_trial SET status='rejected', expiry=?, planner_decisions=?
                    WHERE episode=?
                """,
                    (status, decisions, episode),
                )
                expired.append(
                    {
                        "status": status,
                        "reason": reason,
                        "skill": name,
                        "revision": revision,
                        "episode": episode,
                        "attempts": attempts,
                        "planner_decisions": decisions,
                    }
                )
        return expired

    def accepted_workspace(self) -> str | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT revision FROM skill_trial WHERE status = 'accepted' "
                "AND length(revision) = 49 ORDER BY rowid DESC LIMIT 1",
            ).fetchone()
        return row[0].removeprefix("authored-") if row else None

    def selection_blocked(self, ref: SkillRef) -> bool:
        with closing(sqlite3.connect(self._path)) as db:
            return (
                db.execute(
                    "SELECT 1 FROM visible_skill_revision WHERE name = ? AND revision = ?",
                    (ref.name, ref.revision),
                ).fetchone()
                is None
            )

    def authored_definition(self, ref: SkillRef) -> dict | None:
        """Read the immutable program and pinned dependencies of an authored revision."""
        with closing(sqlite3.connect(self._path)) as db:
            if self._lookup(db, ref)[0] != IMPLEMENTATION:
                return None
            source = self._source(db, ref)
        return json.loads(source) if source else None

    def trial_status(self, ref: SkillRef) -> str | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT coalesce(expiry, status) FROM skill_trial "
                "WHERE name = ? AND revision = ? UNION ALL "
                "SELECT coalesce(expiry, status) FROM skill_trial_dependency d JOIN skill_trial t "
                "ON (t.name, t.revision) = (d.parent_name, d.parent_revision) "
                "WHERE d.child_name = ? AND d.child_revision = ?",
                (ref.name, ref.revision, ref.name, ref.revision),
            ).fetchone()
        return row[0] if row else None

    def trial_for_episode(self, episode: str) -> SkillRef | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT name, revision FROM skill_trial WHERE episode = ?", (episode,)
            ).fetchone()
        return SkillRef(*row) if row else None

    def reject_trial(self, ref: SkillRef) -> bool:
        """Close a pending trial while preserving its source and recorded attempts."""
        with closing(sqlite3.connect(self._path)) as db, db:
            return (
                db.execute(
                    "UPDATE skill_trial SET status = 'rejected' "
                    "WHERE name = ? AND revision = ? AND status = 'pending'",
                    (ref.name, ref.revision),
                ).rowcount
                == 1
            )

    def record_observation(
        self,
        ref: SkillRef,
        attempt_id: str,
        inputs: dict,
        observation: dict,
    ) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO skill_observation "
                "(attempt_id, name, revision, inputs, observation) VALUES (?, ?, ?, ?, ?)",
                (
                    attempt_id,
                    ref.name,
                    ref.revision,
                    json.dumps(inputs, sort_keys=True),
                    json.dumps(observation, allow_nan=False),
                ),
            )
            db.execute(
                "DELETE FROM skill_observation WHERE id IN (SELECT id FROM skill_observation "
                "WHERE name=? ORDER BY id DESC LIMIT -1 OFFSET 64)",
                (ref.name,),
            )
            db.execute(
                "DELETE FROM skill_observation WHERE id IN (SELECT id FROM skill_observation "
                "ORDER BY id DESC LIMIT -1 OFFSET 512)",
            )

    def compare_trial(self, ref: SkillRef, hypothesis: dict, inputs: dict, candidate: dict) -> dict:
        evidence = hypothesis["evidence"]
        escape = evidence["kind"] == "sustained_escape"
        combat = ref.name in {"cast", "engage", "fight", "retreat"} or escape
        target_input = (
            "target"
            if combat and "target" in inputs
            else evidence["input"]
            if evidence["kind"] == "target_nearby"
            else None
        )
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT baseline_revision FROM skill_trial WHERE name=? AND revision=?",
                (ref.name, ref.revision),
            ).fetchone()
            baseline_revision = row[0] if row else None
            samples = db.execute(
                "SELECT attempt_id, inputs, observation FROM skill_observation "
                "WHERE name=? AND revision=? ORDER BY id DESC",
                (ref.name, baseline_revision),
            ).fetchall()
        baseline = None
        baseline_attempt = None
        baseline_inputs = None
        for attempt_id, args, serialized in samples:
            observation = json.loads(serialized)
            sample_inputs = json.loads(args)
            if evidence.get("event") == "target_defeated" and not observation.get("defeat_known"):
                continue
            if not comparable(
                observation,
                candidate,
                target_input,
                starter_inputs=sample_inputs,
                candidate_inputs=inputs,
                combat=combat,
            ):
                continue
            if baseline is None or escape and has_escape_outcome(observation):
                baseline, baseline_attempt, baseline_inputs = observation, attempt_id, sample_inputs
            if not escape or has_escape_outcome(observation):
                break
        assessment = assess_hypothesis(
            hypothesis, inputs, candidate, baseline, baseline_inputs=baseline_inputs
        )
        if ref.name == "fight" and not escape:
            defeat = next(
                (
                    event
                    for event in candidate["events"]
                    if event["kind"] == "target_defeated"
                    and event["target"] == inputs.get("target")
                ),
                None,
            )
            assessment["candidate_defeat"] = defeat
            if assessment["verdict"] == "improved" and (
                not defeat or evidence["kind"] == "target_nearby"
            ):
                assessment["verdict"] = "fight_outcome_unverified"
        return {
            **assessment,
            "starter_revision": baseline_revision,
            "starter_attempt": baseline_attempt,
        }

    def latest_assessment(self, ref: SkillRef) -> dict | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT assessment FROM skill_trial_attempt WHERE name=? AND revision=? "
                "AND assessment IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                (ref.name, ref.revision),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def assess_trial(
        self,
        ref: SkillRef,
        attempt_id: str,
        *,
        died: bool,
        proof: dict | None,
        failed: bool = False,
        assessment: dict | None = None,
    ) -> str | None:
        """Assess a live attempt once using independently observed evidence."""
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status, expiry, baseline_revision FROM skill_trial "
                "WHERE name = ? AND revision = ?",
                (ref.name, ref.revision),
            ).fetchone()
            if row is None or row[0] != "pending":
                return (row[1] or row[0]) if row else None
            comparative = row[2] is not None or assessment is not None
            verdict = assessment.get("verdict") if assessment else None
            if comparative:
                failed = failed or verdict in {"not_improved", "regressed"}
                proof = proof if verdict == "improved" and not failed and not died else None
            inserted = db.execute(
                "INSERT OR IGNORE INTO skill_trial_attempt "
                "(attempt_id, name, revision, died, evidence, assessment) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    attempt_id,
                    ref.name,
                    ref.revision,
                    int(died),
                    json.dumps(proof) if proof else None,
                    json.dumps(assessment) if assessment else None,
                ),
            ).rowcount
            if not inserted:
                return "pending"
            count = db.execute(
                "SELECT count(*) FROM skill_trial_attempt WHERE name = ? AND revision = ?",
                (ref.name, ref.revision),
            ).fetchone()[0]
            status = (
                "rejected"
                if died or failed
                else "accepted"
                if proof
                else "rejected"
                if count >= 3
                else "pending"
            )
            expiry = (
                "insufficient_evidence"
                if comparative and count >= 3 and status == "rejected" and not (died or failed)
                else None
            )
            db.execute(
                "UPDATE skill_trial SET status = ?, expiry = ? WHERE name = ? AND revision = ?",
                (status, expiry, ref.name, ref.revision),
            )
        return expiry or status

    def authored_cards(self, *, recent: int | None = None) -> list[SkillCard]:
        """Return the latest authored revisions, optionally limited to recent publications."""
        if recent is not None and (type(recent) is not int or recent < 1):
            raise ValueError("recent must be a positive integer")
        order = "ORDER BY r.id DESC" if recent is not None else "ORDER BY name"
        with closing(sqlite3.connect(self._path)) as db:
            revisions = db.execute(
                "SELECT r.name, r.revision FROM visible_skill_revision r WHERE implementation = ? "
                "AND r.id = (SELECT MAX(s.id) FROM visible_skill_revision s "
                "WHERE s.name = r.name AND s.implementation = r.implementation) "
                f"{order}",
                (IMPLEMENTATION,),
            ).fetchall()
        visible = [row for row in revisions if row[0] not in self._hidden_names]
        return [self.card(SkillRef(*row)) for row in visible[:recent]]

    def describe(self, ref: SkillRef) -> SkillRevision:
        """Read revision metadata even when the implementation is unavailable."""
        with closing(sqlite3.connect(self._path)) as db:
            implementation, defaults, effects, description, schema, tags = self._lookup(db, ref)
            source = self._source(db, ref) if implementation == IMPLEMENTATION else None
        program = json.loads(source) if source else None
        return SkillRevision(
            ref,
            implementation,
            json.loads(defaults),
            tuple(json.loads(effects)),
            description,
            json.loads(schema) if schema is not None else None,
            tuple(json.loads(tags)),
            program.get("guidance") if program else None,
            authored_effects(program) if program else STARTER_EFFECTS.get(implementation, ()),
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
            revision.guidance,
            self.trial_status(ref)
            if revision.implementation in (IMPLEMENTATION, SANDBOX_ARTIFACT)
            else None,
        )

    def latest(self, name: str, *, released_only: bool = False) -> SkillCard:
        """Return the newest saved revision of a skill."""
        if not isinstance(name, str) or not name:
            raise ValueError("skill name is required")
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT r.revision FROM visible_skill_revision r "
                "LEFT JOIN skill_trial t USING (name, revision) WHERE r.name = ? "
                "AND (NOT ? OR t.status IS NOT 'pending') "
                "ORDER BY (r.implementation = ?) DESC, r.id DESC LIMIT 1",
                (name, released_only, IMPLEMENTATION),
            ).fetchone()
        if row is None:
            raise KeyError(f"unknown skill: {name}")
        return self.card(SkillRef(name, row[0]))

    def catalog(self) -> list[SkillCard]:
        """Read the latest revision of every skill for the dashboard catalog."""
        return self._cards(include_rejected=True)

    def list_skills(self, *, limit: int | None = 50) -> list[SkillCard]:
        """List the newest revision of each saved skill."""
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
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
        revision = self.describe(ref)
        return validate_skill_inputs(ref.name, revision.input_schema, inputs, revision.defaults)

    def _cards(
        self,
        *,
        limit: int | None = None,
        include_rejected: bool = False,
    ) -> list[SkillCard]:
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute(
                f"""
                WITH latest AS (
                    SELECT coalesce(MAX(CASE WHEN implementation = ? THEN id END),
                                    MAX(id)) AS newest
                    FROM {
                    (
                        "(SELECT rowid AS id, * FROM skill_revision)"
                        if include_rejected
                        else "visible_skill_revision"
                    )
                }
                    GROUP BY name
                )
                SELECT r.name, r.revision, r.description, r.input_schema, r.defaults,
                       r.expected_effects, r.tags, s.source,
                       coalesce(t.expiry, b.expiry, t.status, b.status),
                       sum(o.outcome = 'success'), sum(o.outcome = 'failure'),
                       sum(o.outcome = 'interrupted'), sum(o.outcome = 'progress')
                FROM latest JOIN skill_revision r ON r.rowid = latest.newest
                LEFT JOIN skill_source s ON s.name = r.name AND s.revision = r.revision
                    AND r.implementation = ?
                LEFT JOIN skill_trial t ON t.name = r.name AND t.revision = r.revision
                LEFT JOIN skill_trial_dependency d
                    ON (child_name, child_revision) = (r.name, r.revision)
                LEFT JOIN skill_trial b ON (b.name, b.revision) = (d.parent_name, d.parent_revision)
                LEFT JOIN skill_outcome o ON o.name = r.name AND o.revision = r.revision
                GROUP BY r.rowid ORDER BY r.name COLLATE NOCASE
                """,
                (IMPLEMENTATION, IMPLEMENTATION),
            )
            visible = [row for row in rows if row[0] not in self._hidden_names]
            return [
                SkillCard(
                    SkillRef(name, revision),
                    description,
                    json.loads(schema) if schema else {},
                    json.loads(defaults),
                    tuple(json.loads(effects)),
                    tuple(json.loads(tags)),
                    SkillMetrics(*(count or 0 for count in counts)),
                    json.loads(source).get("guidance") if source else None,
                    status,
                )
                for (
                    name,
                    revision,
                    description,
                    schema,
                    defaults,
                    effects,
                    tags,
                    source,
                    status,
                    *counts,
                ) in visible[:limit]
            ]

    def resolve(self, ref: SkillRef, inputs: Mapping[str, Any]) -> tuple[Skill, dict[str, Any]]:
        revision = self.describe(ref)
        if revision.implementation == SANDBOX_ARTIFACT:
            raise KeyError("Sandbox artifacts require their own interpreter")
        if revision.implementation not in self._implementations and (
            revision.implementation != IMPLEMENTATION
        ):
            raise KeyError(f"skill implementation is unavailable: {revision.implementation}")
        if revision.implementation == IMPLEMENTATION:
            inputs = validate_skill_inputs(
                ref.name,
                revision.input_schema,
                inputs,
                revision.defaults,
            )
        else:
            inputs = _without_omitted_inputs(revision.input_schema, inputs)
        arguments = {**revision.defaults, **inputs}
        binding = self._implementations.get(revision.implementation)
        with closing(sqlite3.connect(self._path)) as db:
            source = self._source(db, ref)
        digest = None
        if revision.implementation == IMPLEMENTATION:
            if source is None:
                raise ValueError("authored skill revision has no definition")
            program = validate_definition(
                json.loads(source), inherited_inputs=revision.input_schema
            )
            skill = bind_authored(program)
            # Fuse only exact forwards to a pinned, shipped implementation.
            if rules := program.get("tactics"):
                call = program["body"][0].get("call") or {}
                pin = call.get("revision")
                forwarded = {k: {"get": ["inputs", k]} for k in arguments}
                if pin and program["body"] == [
                    {"call": {"skill": ref.name, "inputs": forwarded, "revision": pin}}
                ]:
                    original = SkillRef(ref.name, pin)
                    if self.describe(original).implementation != IMPLEMENTATION:
                        self.validate_inputs(original, arguments)
                        starter, arguments = self.resolve(original, arguments)
                        skill = specialize(starter, ref, rules)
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
                effects=revision.effects,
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

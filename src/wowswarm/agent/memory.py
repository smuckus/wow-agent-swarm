"""Isolated, restart-safe memory for one agent (REQUIREMENTS.md R8-R11)."""

from __future__ import annotations

import ast
import json
import keyword
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

MEMORY_KINDS = frozenset(["episodic", "semantic", "procedural", "social"])


@dataclass(frozen=True)
class MemoryUpdate:
    kind: str
    text: str


@dataclass(frozen=True)
class SkillDraft:
    name: str
    description: str
    parameters: tuple[str, ...]
    source: str


_SKILL_NAME = re.compile(r"^[a-z][a-z0-9_]{2,63}$")


def validate_skill(skill: SkillDraft) -> SkillDraft:
    name = skill.name.strip()
    if not _SKILL_NAME.fullmatch(name):
        raise ValueError("skill name must be 3-64 lowercase letters, digits or underscores")
    description = skill.description.strip()
    if not description or len(description) > 1000:
        raise ValueError("skill description must contain 1-1000 characters")
    parameters = tuple(skill.parameters)
    if len(parameters) > 20 or len(set(parameters)) != len(parameters):
        raise ValueError("skill parameters must be unique and at most 20")
    for parameter in parameters:
        if (
            not parameter.isidentifier()
            or keyword.iskeyword(parameter)
            or parameter in ("g", "self")
        ):
            raise ValueError(f"invalid skill parameter: {parameter!r}")
    source = skill.source.strip()
    if "async def policy" not in source or len(source) > 100_000:
        raise ValueError("skill source must define async def policy and fit the source limit")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(f"skill source is not valid Python: {exc.msg}") from exc
    policies = [
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "policy"
    ]
    if len(policies) != 1:
        raise ValueError("skill source must define exactly one top-level async def policy")
    policy = policies[0]
    arguments = policy.args
    if (
        arguments.posonlyargs
        or arguments.kwonlyargs
        or arguments.vararg
        or arguments.kwarg
        or arguments.defaults
        or arguments.kw_defaults
    ):
        raise ValueError("skill policy must use plain positional parameters")
    actual = tuple(argument.arg for argument in arguments.args)
    expected = ("g", *parameters)
    if actual != expected:
        raise ValueError(
            f"skill policy signature is policy({', '.join(actual)}), expected "
            f"policy({', '.join(expected)})"
        )
    return SkillDraft(name, description, parameters, source + "\n")


class AgentMemory:
    """SQLite state in an agent-specific directory; no method enumerates other agents."""

    def __init__(self, directory: str | Path, *, agent_id: str) -> None:
        if not agent_id or Path(agent_id).name != agent_id:
            raise ValueError("agent_id must be one non-empty path component")
        self.directory = Path(directory) / agent_id
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "memory.sqlite3"
        self._connection = sqlite3.connect(self.path)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                turn INTEGER NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                turn INTEGER NOT NULL,
                summary TEXT NOT NULL,
                report TEXT NOT NULL,
                policy TEXT NOT NULL DEFAULT '',
                policy_fingerprint TEXT NOT NULL DEFAULT '',
                intent TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS skills (
                name TEXT PRIMARY KEY,
                description TEXT NOT NULL,
                parameters TEXT NOT NULL,
                source TEXT NOT NULL,
                created REAL NOT NULL,
                updated REAL NOT NULL,
                successes INTEGER NOT NULL DEFAULT 0,
                failures INTEGER NOT NULL DEFAULT 0,
                last_used REAL,
                last_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS long_term_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                updated REAL NOT NULL,
                turn INTEGER NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reflections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                turn INTEGER NOT NULL,
                summary TEXT NOT NULL,
                diagnosis TEXT NOT NULL DEFAULT '',
                next_test TEXT NOT NULL DEFAULT '',
                strategy TEXT NOT NULL,
                context_stats TEXT NOT NULL,
                model_turns INTEGER NOT NULL,
                strategy_updated INTEGER NOT NULL DEFAULT 0,
                duration_seconds REAL NOT NULL DEFAULT 0
            );
            """
        )
        columns = {row["name"] for row in self._connection.execute("PRAGMA table_info(episodes)")}
        if "policy" not in columns:
            self._connection.execute(
                "ALTER TABLE episodes ADD COLUMN policy TEXT NOT NULL DEFAULT ''"
            )
        if "policy_fingerprint" not in columns:
            self._connection.execute(
                "ALTER TABLE episodes ADD COLUMN policy_fingerprint TEXT NOT NULL DEFAULT ''"
            )
        if "intent" not in columns:
            self._connection.execute(
                "ALTER TABLE episodes ADD COLUMN intent TEXT NOT NULL DEFAULT ''"
            )
        reflection_columns = {
            row["name"] for row in self._connection.execute("PRAGMA table_info(reflections)")
        }
        if "diagnosis" not in reflection_columns:
            self._connection.execute(
                "ALTER TABLE reflections ADD COLUMN diagnosis TEXT NOT NULL DEFAULT ''"
            )
        if "next_test" not in reflection_columns:
            self._connection.execute(
                "ALTER TABLE reflections ADD COLUMN next_test TEXT NOT NULL DEFAULT ''"
            )
        if "strategy_updated" not in reflection_columns:
            self._connection.execute(
                "ALTER TABLE reflections ADD COLUMN strategy_updated INTEGER NOT NULL DEFAULT 0"
            )
        if "duration_seconds" not in reflection_columns:
            self._connection.execute(
                "ALTER TABLE reflections ADD COLUMN duration_seconds REAL NOT NULL DEFAULT 0"
            )
        self._connection.execute(
            "DELETE FROM memories WHERE id NOT IN ("
            "SELECT MAX(id) FROM memories GROUP BY kind, lower(trim(text))"
            ")"
        )
        self._connection.commit()

    def close(self) -> None:
        self._connection.close()

    def _get(self, key: str, default):
        row = self._connection.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def _set(self, key: str, value) -> None:
        self._connection.execute(
            "INSERT INTO state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    @property
    def goal(self) -> str:
        return self._get("goal", "")

    def ensure_goal(self, goal: str) -> None:
        if goal:
            self._set("goal", goal)
        self._connection.commit()

    @property
    def turn(self) -> int:
        return int(self._get("turn", 0))

    @property
    def strategy(self) -> dict:
        return self._get(
            "strategy",
            {"intent": "", "plan": [], "expectation": ""},
        )

    @property
    def work_plan(self) -> dict | None:
        """Persistent structured multi-step plan, distinct from one policy's short plan."""
        value = self._get("work_plan", None)
        return value if isinstance(value, dict) else None

    def save_work_plan(self, plan: dict) -> dict:
        """Store a validated work plan and stamp it with the current turn."""
        if not isinstance(plan, dict):
            raise ValueError("work plan must be an object")
        stored = dict(plan)
        stored["updated_turn"] = self.turn
        stored["updated_at"] = time.time()
        self._set("work_plan", stored)
        self._connection.commit()
        return stored

    def clear_work_plan(self) -> None:
        self._set("work_plan", None)
        self._connection.commit()

    def clear_strategy(self) -> None:
        self._set("strategy", {"intent": "", "plan": [], "expectation": ""})
        self._connection.commit()

    def save_strategy(
        self, *, intent: str, plan: list[str], expectation: str, cursor: float
    ) -> int:
        turn = self.turn + 1
        self._set(
            "strategy",
            {"intent": intent, "plan": plan, "expectation": expectation},
        )
        self._set("turn", turn)
        self._set("journal_cursor", cursor)
        self._set("last_model_error", None)
        self._connection.commit()
        return turn

    @property
    def journal_cursor(self) -> float:
        return float(self._get("journal_cursor", 0.0))

    @property
    def initial_position(self) -> dict | None:
        value = self._get("initial_position", None)
        return value if isinstance(value, dict) else None

    def remember_initial_position(self, position: dict) -> None:
        if self.initial_position is not None:
            return
        self._set("initial_position", position)
        self._connection.commit()

    @property
    def last_quest_giver(self) -> dict | None:
        value = self._get("last_quest_giver", None)
        return value if isinstance(value, dict) else None

    def remember_quest_giver(self, giver: dict) -> None:
        self._set("last_quest_giver", giver)
        self._connection.commit()

    def advance_journal_cursor(self, cursor: float) -> None:
        """Do not replay the same observation interval after a rejected model reply."""
        self._set("journal_cursor", max(self.journal_cursor, float(cursor)))
        self._connection.commit()

    def set_model_error(self, error: str | None) -> None:
        self._set("last_model_error", error)
        self._connection.commit()

    @property
    def last_model_error(self) -> str | None:
        return self._get("last_model_error", None)

    def add_memories(self, updates: list[MemoryUpdate]) -> list[int]:
        ids = []
        now = time.time()
        turn = self.turn
        for update in updates:
            if update.kind not in MEMORY_KINDS or not update.text.strip():
                continue
            text = update.text.strip()
            existing = self._connection.execute(
                "SELECT id FROM memories WHERE kind = ? AND lower(trim(text)) = lower(?)"
                " ORDER BY id DESC LIMIT 1",
                (update.kind, text),
            ).fetchone()
            if existing is not None:
                self._connection.execute(
                    "UPDATE memories SET created = ?, turn = ?, text = ? WHERE id = ?",
                    (now, turn, text, existing["id"]),
                )
                ids.append(int(existing["id"]))
                continue
            cursor = self._connection.execute(
                "INSERT INTO memories(created, turn, kind, text) VALUES(?, ?, ?, ?)",
                (now, turn, update.kind, text),
            )
            ids.append(cursor.lastrowid)
        self._connection.commit()
        return ids

    def recent_memories(self, limit: int = 40) -> list[dict]:
        rows = self._connection.execute(
            "SELECT id, created, turn, kind, text FROM memories "
            "ORDER BY created DESC, id DESC LIMIT ?",
            (max(0, limit),),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def add_long_term_memories(self, updates: list[MemoryUpdate]) -> list[int]:
        """Upsert distilled reflection lessons without duplicating exact entries."""
        ids = []
        now = time.time()
        turn = self.turn
        for update in updates:
            text = update.text.strip()
            if update.kind not in MEMORY_KINDS or not text:
                continue
            existing = self._connection.execute(
                "SELECT id FROM long_term_memories WHERE kind = ? AND text = ?",
                (update.kind, text),
            ).fetchone()
            if existing is not None:
                self._connection.execute(
                    "UPDATE long_term_memories SET updated = ?, turn = ? WHERE id = ?",
                    (now, turn, existing["id"]),
                )
                ids.append(int(existing["id"]))
                continue
            cursor = self._connection.execute(
                "INSERT INTO long_term_memories(created, updated, turn, kind, text) "
                "VALUES(?, ?, ?, ?, ?)",
                (now, now, turn, update.kind, text),
            )
            ids.append(cursor.lastrowid)
        self._connection.commit()
        return ids

    def long_term_memories(self, limit: int = 50) -> list[dict]:
        rows = self._connection.execute(
            "SELECT id, created, updated, turn, kind, text FROM long_term_memories "
            "ORDER BY updated DESC, id DESC LIMIT ?",
            (max(0, limit),),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def record_reflection(
        self,
        *,
        summary: str,
        diagnosis: str = "",
        next_test: str = "",
        context_stats: dict | None = None,
        model_turns: int = 1,
        strategy: dict | None = None,
        strategy_updated: bool | None = None,
        duration_seconds: float = 0.0,
    ) -> int:
        """Persist one long-term reasoning turn and optionally revise the strategy."""
        turn = self.turn + 1
        current = self.strategy
        if strategy is not None:
            plan = strategy.get("plan", current.get("plan", []))
            current = {
                "intent": str(strategy.get("intent", current.get("intent", "")))[:1000],
                "plan": [str(step)[:500] for step in plan][:20],
                "expectation": str(strategy.get("expectation", current.get("expectation", "")))[
                    :1000
                ],
            }
            self._set("strategy", current)
        self._set("turn", turn)
        updated_strategy = strategy is not None if strategy_updated is None else strategy_updated
        self._connection.execute(
            "INSERT INTO reflections("
            "created, turn, summary, diagnosis, next_test, strategy, context_stats, model_turns, "
            "strategy_updated, duration_seconds"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                time.time(),
                turn,
                summary.strip(),
                diagnosis.strip(),
                next_test.strip(),
                json.dumps(current, ensure_ascii=False),
                json.dumps(context_stats or {}, ensure_ascii=False),
                max(1, int(model_turns)),
                int(bool(updated_strategy)),
                max(0.0, float(duration_seconds)),
            ),
        )
        self._connection.commit()
        return turn

    def recent_reflections(self, limit: int = 5) -> list[dict]:
        rows = self._connection.execute(
            "SELECT id, created, turn, summary, diagnosis, next_test, strategy, "
            "context_stats, model_turns, strategy_updated, duration_seconds "
            "FROM reflections ORDER BY id DESC LIMIT ?",
            (max(0, limit),),
        ).fetchall()
        result = []
        for row in reversed(rows):
            result.append(
                {
                    **dict(row),
                    "strategy": json.loads(row["strategy"]),
                    "context_stats": json.loads(row["context_stats"]),
                    "strategy_updated": bool(row["strategy_updated"]),
                    "duration_seconds": float(row["duration_seconds"]),
                }
            )
        return result

    def record_episode(
        self,
        *,
        summary: dict,
        report: dict,
        policy: str = "",
        policy_fingerprint: str = "",
        intent: str = "",
    ) -> int:
        cursor = self._connection.execute(
            "INSERT INTO episodes("
            "created, turn, summary, report, policy, policy_fingerprint, intent"
            ") VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                time.time(),
                self.turn,
                json.dumps(summary, ensure_ascii=False),
                json.dumps(report, ensure_ascii=False),
                policy,
                policy_fingerprint,
                intent,
            ),
        )
        self._connection.commit()
        return cursor.lastrowid

    def recent_episodes(self, limit: int = 10) -> list[dict]:
        rows = self._connection.execute(
            "SELECT id, created, turn, summary, report, policy, policy_fingerprint, intent "
            "FROM episodes "
            "ORDER BY id DESC LIMIT ?",
            (max(0, limit),),
        ).fetchall()
        result = []
        for row in reversed(rows):
            result.append(
                {
                    **dict(row),
                    "summary": json.loads(row["summary"]),
                    "report": json.loads(row["report"]),
                }
            )
        return result

    def augment_latest_episode_progress(self, changes: list[str]) -> None:
        """Attach progress events that arrived just after the last policy returned."""
        row = self._connection.execute(
            "SELECT id, report FROM episodes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return
        report = json.loads(row["report"])
        progress = report.get("progress") if isinstance(report, dict) else None
        if not isinstance(progress, dict):
            return
        order = {"map": 0, "position": 1, "quest_log": 2, "xp": 3, "inventory": 4}
        existing = list(progress.get("changes") or [])
        combined = sorted(
            dict.fromkeys([*existing, *changes]),
            key=lambda change: order.get(change, 99),
        )
        if combined == existing:
            return
        progress["changes"] = combined
        progress["changed"] = bool(combined)
        self._connection.execute(
            "UPDATE episodes SET report=? WHERE id=?",
            (json.dumps(report, ensure_ascii=False), row["id"]),
        )
        self._connection.commit()

    def save_skill(self, skill: SkillDraft) -> None:
        skill = validate_skill(skill)
        now = time.time()
        self._connection.execute(
            "INSERT INTO skills(name, description, parameters, source, created, updated) "
            "VALUES(?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET description=excluded.description, "
            "parameters=excluded.parameters, source=excluded.source, updated=excluded.updated",
            (
                skill.name,
                skill.description,
                json.dumps(skill.parameters),
                skill.source,
                now,
                now,
            ),
        )
        self._connection.commit()

    def get_skill(self, name: str) -> dict | None:
        row = self._connection.execute("SELECT * FROM skills WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["parameters"] = json.loads(data["parameters"])
        return data

    def list_skills(self, limit: int = 50, *, include_source: bool = False) -> list[dict]:
        fields = (
            "name, description, parameters, created, updated, successes, failures, "
            "last_used, last_reason"
        )
        if include_source:
            fields += ", source"
        rows = self._connection.execute(
            f"SELECT {fields} FROM skills ORDER BY updated DESC, name LIMIT ?",
            (max(0, limit),),
        ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["parameters"] = json.loads(data["parameters"])
            result.append(data)
        return result

    def record_skill_result(self, name: str, *, reason: str, success: bool) -> None:
        column = "successes" if success else "failures"
        cursor = self._connection.execute(
            f"UPDATE skills SET {column}={column}+1, last_used=?, last_reason=? WHERE name=?",
            (time.time(), reason, name),
        )
        if cursor.rowcount != 1:
            raise KeyError(name)
        self._connection.commit()

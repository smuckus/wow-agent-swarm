"""Isolated, restart-safe memory for one agent (REQUIREMENTS.md R8-R11)."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

MEMORY_KINDS = frozenset(["episodic", "semantic", "procedural", "social"])


@dataclass(frozen=True)
class MemoryUpdate:
    kind: str
    text: str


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
                policy TEXT NOT NULL DEFAULT ''
            );
            """
        )
        columns = {row["name"] for row in self._connection.execute("PRAGMA table_info(episodes)")}
        if "policy" not in columns:
            self._connection.execute(
                "ALTER TABLE episodes ADD COLUMN policy TEXT NOT NULL DEFAULT ''"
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
            cursor = self._connection.execute(
                "INSERT INTO memories(created, turn, kind, text) VALUES(?, ?, ?, ?)",
                (now, turn, update.kind, update.text.strip()),
            )
            ids.append(cursor.lastrowid)
        self._connection.commit()
        return ids

    def recent_memories(self, limit: int = 40) -> list[dict]:
        rows = self._connection.execute(
            "SELECT id, created, turn, kind, text FROM memories ORDER BY id DESC LIMIT ?",
            (max(0, limit),),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def record_episode(self, *, summary: dict, report: dict, policy: str = "") -> int:
        cursor = self._connection.execute(
            "INSERT INTO episodes(created, turn, summary, report, policy) VALUES(?, ?, ?, ?, ?)",
            (
                time.time(),
                self.turn,
                json.dumps(summary, ensure_ascii=False),
                json.dumps(report, ensure_ascii=False),
                policy,
            ),
        )
        self._connection.commit()
        return cursor.lastrowid

    def recent_episodes(self, limit: int = 10) -> list[dict]:
        rows = self._connection.execute(
            "SELECT id, created, turn, summary, report, policy FROM episodes "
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

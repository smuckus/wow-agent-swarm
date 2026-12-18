"""Read-only search/get access to the version-locked 1.12.1 game manual.

The manual contains general controls, mechanics, costs, cooldowns, prerequisites
and limitations. It intentionally contains no live world state, specific travel
connections or schedules, spawn coordinates, prices, quest walkthroughs or
recommended routes. A client observation always takes precedence over the
manual when they disagree.
"""

from __future__ import annotations

import json
import math
import re
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

GAME_VERSION = "1.12.1"
INTERFACE_VERSION = 5875
DATA_PATH = Path(__file__).with_name("manual-1.12.1.json")
TOKEN_RE = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "should",
        "that",
        "the",
        "this",
        "to",
        "what",
        "when",
        "where",
        "why",
        "with",
    }
)


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(TOKEN_RE.findall(text.casefold()))


def _normalize(token: str) -> str:
    token = token.casefold()
    if len(token) > 4 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


@dataclass(frozen=True)
class ManualSource:
    id: str
    title: str
    version: str
    kind: str

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "version": self.version,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class ManualEntry:
    id: str
    title: str
    category: str
    tags: tuple[str, ...]
    summary: str
    body: tuple[str, ...]
    mechanics: dict[str, Any]
    limitations: tuple[str, ...]
    source_ids: tuple[str, ...]

    def as_dict(self, sources: dict[str, ManualSource]) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "tags": list(self.tags),
            "summary": self.summary,
            "body": list(self.body),
            "mechanics": deepcopy(self.mechanics),
            "limitations": list(self.limitations),
            "sources": [sources[source_id].as_dict() for source_id in self.source_ids],
        }

    def search_text(self) -> str:
        return " ".join((self.title, self.summary, *self.body, *self.limitations))


class GameManual:
    """Immutable game-mechanics reference with deterministic search/get methods."""

    def __init__(
        self,
        *,
        title: str,
        version: str,
        interface_version: int,
        sources: list[ManualSource],
        entries: list[ManualEntry],
    ) -> None:
        if version != GAME_VERSION or interface_version != INTERFACE_VERSION:
            raise ValueError("manual version does not match World of Warcraft 1.12.1 build 5875")
        if not entries:
            raise ValueError("manual contains no entries")
        self.title = title
        self.version = version
        self.interface_version = interface_version
        self.sources = tuple(sources)
        self._sources = {source.id: source for source in sources}
        self._entries = tuple(entries)
        self._by_id = {entry.id: entry for entry in entries}
        if len(self._by_id) != len(self._entries):
            raise ValueError("duplicate manual entry id")
        for entry in self._entries:
            missing = [source for source in entry.source_ids if source not in self._sources]
            if not entry.source_ids or missing:
                raise ValueError(f"manual entry {entry.id!r} has invalid sources: {missing}")
        self._field_tokens: dict[str, dict[str, frozenset[str]]] = {}
        document_frequency: dict[str, int] = {}
        for entry in self._entries:
            fields = {
                "title": frozenset(_normalize(token) for token in _tokens(entry.title)),
                "tags": frozenset(
                    _normalize(token) for tag in entry.tags for token in _tokens(tag)
                ),
                "summary": frozenset(_normalize(token) for token in _tokens(entry.summary)),
                "body": frozenset(
                    _normalize(token) for paragraph in entry.body for token in _tokens(paragraph)
                ),
                "limitations": frozenset(
                    _normalize(token) for line in entry.limitations for token in _tokens(line)
                ),
            }
            self._field_tokens[entry.id] = fields
            for token in frozenset().union(*fields.values()):
                document_frequency[token] = document_frequency.get(token, 0) + 1
        self._document_frequency = document_frequency

    @property
    def entry_ids(self) -> tuple[str, ...]:
        return tuple(entry.id for entry in self._entries)

    def categories(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for entry in self._entries:
            counts[entry.category] = counts.get(entry.category, 0) + 1
        return dict(sorted(counts.items()))

    def get(self, entry_id: str) -> dict:
        """Return one detached manual entry and its provenance metadata."""
        if not isinstance(entry_id, str) or not entry_id.strip():
            return {
                "found": False,
                "version": self.version,
                "interface_version": self.interface_version,
                "reason": "invalid_entry_id",
            }
        entry = self._by_id.get(entry_id.strip())
        if entry is None:
            return {
                "found": False,
                "version": self.version,
                "interface_version": self.interface_version,
                "reason": "unknown_entry",
                "entry_id": entry_id,
            }
        return {
            "found": True,
            "version": self.version,
            "interface_version": self.interface_version,
            "entry": entry.as_dict(self._sources),
        }

    def search(
        self,
        query: str = "",
        *,
        category: str | None = None,
        limit: int = 5,
    ) -> dict:
        """Search compact entry summaries; use get(id) for full mechanics."""
        if not isinstance(query, str):
            query = str(query)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError("manual search limit must be an integer from 1 to 20")
        wanted_category = category.casefold().strip() if isinstance(category, str) else None
        query_text = query.strip().casefold()
        query_tokens = tuple(
            dict.fromkeys(
                normalized
                for token in _tokens(query_text)
                if token not in STOPWORDS and (normalized := _normalize(token))
            )
        )
        ranked: list[tuple[float, str, ManualEntry]] = []
        for entry in self._entries:
            if wanted_category and wanted_category not in ("all", entry.category.casefold()):
                continue
            score = self._score(entry.id, query_tokens)
            if query_tokens and not score:
                continue
            ranked.append((score, entry.id, entry))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        matches = []
        for score, _entry_id, entry in ranked[:limit]:
            matches.append(
                {
                    "id": entry.id,
                    "title": entry.title,
                    "category": entry.category,
                    "summary": entry.summary,
                    "tags": list(entry.tags),
                    "score": round(score, 2),
                }
            )
        return {
            "version": self.version,
            "interface_version": self.interface_version,
            "query": query,
            "category": category,
            "categories": self.categories(),
            "matches": matches,
        }

    def _score(self, entry_id: str, query_tokens: tuple[str, ...]) -> float:
        if not query_tokens:
            return 0.0
        fields = self._field_tokens[entry_id]
        total_entries = len(self._entries)
        score = 0.0
        for token in query_tokens:
            frequency = self._document_frequency.get(token, 0)
            if not frequency:
                continue
            # Rare terms such as "hearthstone" carry more weight than common
            # words such as "cast" or "cooldown".
            weight = max(1.0, math.log((total_entries + 1) / (frequency + 0.5)) + 1.0)
            field_score = 0.0
            if token in fields["title"]:
                field_score += 10.0
            if token in fields["tags"]:
                field_score += 6.0
            if token in fields["summary"]:
                field_score += 2.0
            if token in fields["body"]:
                field_score += 1.0
            if token in fields["limitations"]:
                field_score += 0.5
            score += field_score * weight
        return score


def _load_payload(path: Path) -> GameManual:
    data = json.loads(path.read_text(encoding="utf-8"))
    sources = [
        ManualSource(
            id=str(source["id"]),
            title=str(source["title"]),
            version=str(source["version"]),
            kind=str(source["kind"]),
        )
        for source in data["sources"]
    ]
    entries = [
        ManualEntry(
            id=str(entry["id"]),
            title=str(entry["title"]),
            category=str(entry["category"]),
            tags=tuple(str(tag) for tag in entry.get("tags", [])),
            summary=str(entry["summary"]),
            body=tuple(str(paragraph) for paragraph in entry.get("body", [])),
            mechanics=deepcopy(entry.get("mechanics", {})),
            limitations=tuple(str(item) for item in entry.get("limitations", [])),
            source_ids=tuple(str(source_id) for source_id in entry.get("source_ids", [])),
        )
        for entry in data["entries"]
    ]
    return GameManual(
        title=str(data["title"]),
        version=str(data["version"]),
        interface_version=int(data["interface_version"]),
        sources=sources,
        entries=entries,
    )


@lru_cache(maxsize=1)
def load_manual() -> GameManual:
    return _load_payload(DATA_PATH)

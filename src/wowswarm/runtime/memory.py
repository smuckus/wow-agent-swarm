"""Durable, player-grounded memory and bounded retrieval for one character."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path

from wowswarm.client.events import player_visible

_LOG = logging.getLogger(__name__)
MEMORY_SECTIONS = {"world_memory": "world", "episode_memory": "episode", "social_memory": "social"}
_EVENTS = (
    "appeared",
    "identified",
    "quest_info",
    "vendor_stock",
    "trainer_offers",
    "quest_rewarded",
    "quest_complete",
    "loot_opened",
    "chat",
    "said",
    "mail_list",
    "mail_sent",
    "mail_read",
    "mail_arrived",
    "mail_changed",
    "party_invite",
    "party_invite_sent",
    "party_invite_declined",
    "party_joined",
    "party_updated",
    "party_left",
    "party_leader",
    "party_member_changed",
    "party_result",
)
_COMMITMENT_SOURCES = {"chat", "said", "mail_sent", "mail_read"}
_STOP_WORDS = {
    "a",
    "about",
    "after",
    "an",
    "and",
    "at",
    "be",
    "before",
    "by",
    "for",
    "from",
    "get",
    "have",
    "i",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "the",
    "to",
    "use",
    "was",
    "when",
    "while",
    "with",
    "you",
    "your",
}


def _pick(row, fields):
    return {key: row[key] for key in fields.split() if key in row and row[key] is not None}


def _words(text):
    return re.findall(r"[^\W_]+", text.casefold())


def _tokens(text):
    return list(
        dict.fromkeys(term for term in _words(text) if len(term) > 1 and term not in _STOP_WORDS)
    )[:18]


def _event_source(event):
    return {
        "kind": event["kind"],
        "journal_id": event["journal_id"],
        "sequence": event["sequence"],
        "observed_via": event.get("event_source", "client"),
    }


def _record(scope, kind, key, name, data, observed_at, source, confidence="observed"):
    return scope, kind, str(key), str(name), data, observed_at, source, confidence


def _unit_record(unit, where, observed, source):
    kind = unit.get("type")
    if kind not in {"creature", "gameobject", "player"} or not (
        unit.get("name") and unit.get("guid")
    ):
        return None
    data = {
        **where,
        **_pick(
            unit,
            "guid entry name position level class race npc_flags quest_marker "
            "alive static_faction_reaction gathering_requirements",
        ),
    }
    if kind == "creature":
        if unit.get("npc_flags"):
            kind = "npc"
        elif unit.get("static_faction_reaction") == "hostile":
            kind = "hazard"
    return _record(
        "social" if kind == "player" else "world",
        kind,
        unit["guid"],
        unit["name"],
        data,
        observed,
        source,
    )


def pending_quest_items(snapshot):
    for quest_id, state in snapshot.get("quest_log", {}).items():
        if state.get("complete") or state.get("failed"):
            continue
        quest = snapshot.get("quests", {}).get(quest_id, {})
        for objective in quest.get("objectives") or ():
            if objective.get("required_item_id") and (
                objective.get("required_item_count", 0) > objective.get("inventory_count", 0)
            ):
                yield quest, objective


class AgentMemory:
    """Keep observations and episode indexes together without sharing between agents."""

    def __init__(
        self,
        path: Path,
        character: str,
        episodes: Path,
        *,
        character_name: str | None = None,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.episodes = Path(episodes)
        self.reflections = self.episodes.parent / "learning"
        self.character = str(character)
        self.character_name = character_name
        self._episode_stamp = None
        with self._connect() as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS memory_owner (
                    id INTEGER PRIMARY KEY CHECK (id = 1), character TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memory (
                    scope TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
                    name TEXT NOT NULL, data TEXT NOT NULL, search TEXT NOT NULL,
                    first_seen REAL NOT NULL, observed_at REAL NOT NULL,
                    source TEXT NOT NULL, confidence TEXT NOT NULL,
                    PRIMARY KEY (scope, kind, key)
                );
                CREATE INDEX IF NOT EXISTS memory_recent ON memory(scope, observed_at DESC);
                CREATE TABLE IF NOT EXISTS episode_index (
                    name TEXT PRIMARY KEY, episode_mtime INTEGER NOT NULL,
                    reflection_mtime INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS journal_import (
                    path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, offset INTEGER NOT NULL,
                    owned_session INTEGER NOT NULL
                );
            """)
            db.execute(
                "INSERT OR IGNORE INTO memory_owner VALUES (1, ?)",
                (self.character,),
            )
            if db.execute("SELECT character FROM memory_owner").fetchone()[0] != self.character:
                raise ValueError("memory belongs to a different character")

    def _connect(self):
        return closing(sqlite3.connect(self.path))

    @staticmethod
    def _save(db, records):
        db.executemany(
            """
            INSERT INTO memory VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, kind, key) DO UPDATE SET
                name=excluded.name, data=excluded.data, search=excluded.search,
                first_seen=min(memory.first_seen, excluded.first_seen),
                observed_at=excluded.observed_at, source=excluded.source,
                confidence=excluded.confidence
            WHERE excluded.observed_at >= memory.observed_at
        """,
            (
                (
                    scope,
                    kind,
                    key,
                    name,
                    encoded,
                    f"{kind} {key} {name} {encoded}".casefold(),
                    observed,
                    observed,
                    json.dumps(source),
                    confidence,
                )
                for scope, kind, key, name, data, observed, source, confidence in records
                for encoded in [json.dumps(data, ensure_ascii=False, allow_nan=False)]
            ),
        )

    def import_sightings(self, sightings: dict) -> None:
        with self._connect() as db, db:
            self._save(
                db,
                (
                    _record(
                        "world",
                        "legacy_sighting",
                        name,
                        name,
                        row,
                        0,
                        {"kind": "legacy_sightings"},
                        "historical",
                    )
                    for name, row in sightings.items()
                    if isinstance(row, dict)
                ),
            )

    def observe_snapshot(self, snapshot: dict) -> None:
        character = snapshot.get("character")
        if not character or str(character.get("guid")) != self.character:
            return
        observed = time.time()
        source = {
            "kind": "snapshot",
            "journal_id": snapshot.get("journal_id"),
            "sequence": snapshot.get("event_sequence"),
        }
        map_id = character.get("map_id")
        location = character.get("location") or {}
        area = location.get("subzone") or location.get("zone") or ""
        where = {
            "map_id": map_id,
            "zone": location.get("zone"),
            "subzone": location.get("subzone"),
        }
        records = []
        if area:
            key = f"{map_id}:{location.get('area_id') or area}"
            data = {**where, "position": character.get("position")}
            records.append(_record("world", "location", key, area, data, observed, source))
        for unit in snapshot.get("nearby", ()):
            if record := _unit_record(unit, where, observed, source):
                records.append(record)
        for quest_id, quest in snapshot.get("quests", {}).items():
            if not quest.get("title"):
                continue
            data = {
                **_pick(quest, "title quest_level objective_text objectives details"),
                "observed_log": snapshot.get("quest_log", {}).get(quest_id),
            }
            records.append(
                _record(
                    "world",
                    "quest",
                    quest_id,
                    quest["title"],
                    data,
                    observed,
                    source,
                )
            )
        with self._connect() as db, db:
            self._save(db, records)

    def _event_records(self, event):
        if event.get("kind") not in _EVENTS or not player_visible(event):
            return
        if not isinstance(event.get("journal_id"), str) or type(event.get("sequence")) is not int:
            return
        kind, observed = event["kind"], event.get("t")
        if type(observed) not in (int, float):
            return
        source = _event_source(event)
        ref = f"{event['journal_id']}:{event['sequence']}"
        if kind in ("appeared", "identified"):
            if record := _unit_record(event, _pick(event, "map_id"), observed, source):
                yield record
        elif kind == "quest_info":
            if event.get("title") and event.get("quest_id") is not None:
                yield _record(
                    "world",
                    "quest",
                    event["quest_id"],
                    event["title"],
                    _pick(event, "title quest_level objective_text objectives details"),
                    observed,
                    source,
                )
        elif kind in ("vendor_stock", "trainer_offers"):
            vendor = kind == "vendor_stock"
            entity = event.get("vendor" if vendor else "trainer")
            if entity is None:
                return
            field = "items" if vendor else "offers"
            rows = event.get(field) or []
            data = {"entity": entity, field: rows, "list_observed": True}
            yield _record("world", kind, entity, str(entity), data, observed, source)
        elif kind in ("quest_rewarded", "quest_complete"):
            if event.get("quest_id") is not None:
                yield _record(
                    "world",
                    kind,
                    event["quest_id"],
                    str(event["quest_id"]),
                    _pick(event, "quest_id experience_reward money_reward"),
                    observed,
                    source,
                )
        elif kind == "loot_opened":
            loot_source = event.get("loot_source") or {}
            if (
                event.get("event_source") == "SMSG_LOOT_RESPONSE"
                and loot_source.get("name")
                and loot_source.get("entry")
                and loot_source.get("type") in {"creature", "gameobject"}
            ):
                for item in event.get("items", ()):
                    if item.get("item"):
                        key = f"{item['item']}:{loot_source['type']}:{loot_source['entry']}"
                        yield _record(
                            "world",
                            "loot_source",
                            key,
                            loot_source["name"],
                            {
                                "item": item["item"],
                                "loot_source": loot_source,
                                "observed_in_loot_window": True,
                            },
                            observed,
                            source,
                        )
        elif kind in ("chat", "said"):
            if kind == "chat" and event.get("chat_type") not in ("say", "whisper"):
                return
            data = {
                **_pick(event, "sender sender_guid recipient chat_type"),
                "direction": "heard" if kind == "chat" else "said",
                "message": str(event.get("message", ""))[:600],
            }
            yield _record(
                "social",
                kind,
                ref,
                event.get("sender") or event.get("sender_guid") or "self",
                data,
                observed,
                source,
            )
        elif kind == "mail_list":
            for letter in event.get("mails", []):
                if letter.get("id") is not None:
                    name = letter.get("sender_name") or letter.get("sender") or "Unknown sender"
                    yield _record(
                        "social",
                        "mail_received",
                        letter["id"],
                        name,
                        _pick(letter, "id sender sender_name subject item money"),
                        observed,
                        source,
                    )
        elif kind.startswith("mail_"):
            data = _pick(event, "recipient mail_id subject body operation")
            if "body" in data:
                data["body"] = str(data["body"])[:800]
            yield _record(
                "social",
                kind,
                ref,
                event.get("recipient") or str(event.get("mail_id", "mail")),
                data,
                observed,
                source,
            )
        else:
            data = _pick(
                event,
                "inviter name target guid leader members group_type zone status "
                "reason member operation result",
            )
            data["members"] = [
                row for row in data.get("members", ()) if str(row.get("guid")) != self.character
            ]
            # Keep transitions, rather than replacing party history with a current roster.
            name = (
                event.get("name")
                or event.get("inviter")
                or event.get("member")
                or kind.replace("_", " ")
            )
            yield _record("social", kind, ref, name, data, observed, source)

    def observe_events(self, events: list[dict]) -> None:
        with self._connect() as db, db:
            self._save(db, (row for event in events for row in self._event_records(event)))

    def import_journal(self, path: Path) -> None:
        """Backfill missed observations from this character's own durable client journal."""
        if not self.character_name or not path.is_file():
            return
        with path.open("rb") as stream, self._connect() as db, db:
            stat = path.stat()
            identity = stat.st_dev, stat.st_ino
            prior = db.execute(
                "SELECT device, inode, offset, owned_session FROM journal_import WHERE path = ?",
                (str(path),),
            ).fetchone()
            owned_session = False
            if prior and prior[:2] == identity and prior[2] <= stat.st_size:
                stream.seek(prior[2])
                owned_session = bool(prior[3])
            stop = stat.st_size
            while stream.tell() < stop:
                start = stream.tell()
                with db:
                    for _ in range(512):
                        position = stream.tell()
                        if position >= stop:
                            break
                        line = stream.readline(stop - position)
                        if not line.endswith(b"\n"):
                            stream.seek(position)
                            break
                        try:
                            event = json.loads(line)
                        except (UnicodeDecodeError, ValueError):
                            continue
                        if not isinstance(event, dict):
                            continue
                        kind = event.get("kind")
                        if kind == "entered_world":
                            owned_session = (
                                event.get("character") == self.character_name
                                and str(event.get("guid", self.character)) == self.character
                            )
                        elif kind in {"connected", "disconnected", "logged_out"}:
                            owned_session = False
                        elif owned_session:
                            self._save(db, self._event_records(event))
                    db.execute(
                        "INSERT OR REPLACE INTO journal_import VALUES (?, ?, ?, ?, ?)",
                        (str(path), *identity, stream.tell(), owned_session),
                    )
                if stream.tell() == start:
                    break

    @asynccontextmanager
    async def watch(
        self,
        player,
        journal: Path | None = None,
        *,
        on_events: Callable[[list[dict]], None] | None = None,
    ):
        """Project each live batch on the event loop before writing it in the worker."""
        cursor = 0

        async def collect():
            nonlocal cursor
            events = player.events(_EVENTS, after=cursor)
            if events:
                if on_events is not None:
                    on_events(events)
                await asyncio.to_thread(self.observe_events, events)
                cursor = max((row.get("sequence", cursor) for row in events), default=cursor)

        async def watch():
            if journal is not None:
                try:
                    await asyncio.to_thread(self.import_journal, journal)
                except (OSError, sqlite3.Error, ValueError):
                    _LOG.exception("Could not restore memory from the client journal")
            while True:
                try:
                    await collect()
                except (sqlite3.Error, ValueError):
                    _LOG.exception("Could not save memory observations")
                await asyncio.sleep(1)

        task = asyncio.create_task(watch(), name="structured-memory")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            try:
                await collect()
            except (sqlite3.Error, ValueError):
                _LOG.exception("Could not save final memory observations")

    def index_episodes(self) -> None:
        """Index new episode files and later reflection results by their stable IDs."""
        stamp = tuple(
            folder.stat().st_mtime_ns if folder.is_dir() else 0
            for folder in (self.episodes, self.reflections)
        )
        if stamp == self._episode_stamp:
            return
        with self._connect() as db, db:
            indexed = {
                name: (episode, reflection)
                for name, episode, reflection in db.execute(
                    "SELECT i.name, i.episode_mtime, i.reflection_mtime FROM episode_index i "
                    "JOIN memory m ON m.key = i.name AND m.scope = 'episode' "
                    "WHERE json_type(m.data, '$.conditions') IS NOT NULL"
                )
            }
            for path in self.episodes.glob("*.json"):
                try:
                    episode_mtime = path.stat().st_mtime_ns
                    output = self.reflections / path.name
                    reflection_mtime = output.stat().st_mtime_ns if output.is_file() else 0
                    if indexed.get(path.name) == (episode_mtime, reflection_mtime):
                        continue
                    episode = json.loads(path.read_text())
                    output_data = json.loads(output.read_text()) if reflection_mtime else {}
                    if "kind" not in episode or "goal" not in episode:
                        continue
                    snapshot = episode.get("observations") or {}
                    character = snapshot.get("character") or {}
                    if str(character.get("guid")) != self.character:
                        continue
                    active = episode.get("active_attempt")
                    attempts = [*episode.get("attempts", [])[-6:], *([active] if active else [])]
                    before = episode.get("observations_before_action") or snapshot
                    worn = [
                        _pick(item, "slot_name name broken durability")
                        for item in before.get("equipment", ())
                        if item and item.get("broken")
                    ]
                    data = {
                        "goal": str(episode["goal"])[:320],
                        "location": _pick(character.get("location") or {}, "zone subzone"),
                        "position": character.get("position"),
                        "conditions": {"broken_equipment": worn[:4]} if worn else {},
                        "actions": [
                            _pick(row, "action args result status revision") for row in attempts
                        ],
                        "evidence": [
                            _pick(
                                event,
                                "kind sequence event_source action result reason quest_id "
                                "attacker target health",
                            )
                            for event in episode.get("events", [])[-10:]
                            if isinstance(event, dict)
                            and event.get("kind")
                            and player_visible(event)
                        ],
                        **_pick(episode, "goal_proof trial"),
                    }
                    if reflection := output_data.get("reflection"):
                        data["reflection"] = _pick(
                            reflection,
                            "observation strategy event_sequences",
                        )
                    source = {
                        "kind": "episode",
                        "episode": path.name,
                        "journal_id": snapshot.get("journal_id"),
                        "sequence": snapshot.get("event_sequence"),
                    }
                    record = _record(
                        "episode",
                        episode["kind"],
                        path.name,
                        episode["goal"],
                        data,
                        episode.get("recorded_at", path.stat().st_mtime),
                        source,
                    )
                    self._save(db, [record])
                except (OSError, TypeError, ValueError):
                    continue
                db.execute(
                    "INSERT OR REPLACE INTO episode_index VALUES (?, ?, ?)",
                    (path.name, episode_mtime, reflection_mtime),
                )
        self._episode_stamp = stamp

    def remember_social(self, evidence: str, kind: str, note: str = "") -> dict:
        """Save an agent annotation tied to a quoted player-visible communication."""
        if kind not in ("note", "commitment") or not isinstance(note, str) or len(note) > 320:
            raise ValueError("invalid social annotation")
        if kind == "note" and not note.strip():
            raise ValueError("a conversation note requires text")
        with self._connect() as db, db:
            row = db.execute(
                "SELECT kind, name, data, source, observed_at FROM memory "
                "WHERE scope='social' AND key=? "
                "AND kind IN ('chat', 'said', 'mail_sent', 'mail_read')",
                (evidence,),
            ).fetchone()
            if row is None or row[0] not in _COMMITMENT_SOURCES:
                raise ValueError("choose a conversation or mail evidence ID from social_memory")
            _, name, encoded, source, quoted_at = row
            data = {**json.loads(encoded), "quoted_at": quoted_at}
            if not data.get("message") and not data.get("body"):
                raise ValueError("the evidence contains no conversation or mail text")
            if note:
                data["note"] = note.strip()
            self._save(
                db,
                [
                    _record(
                        "social",
                        kind,
                        evidence,
                        name,
                        data,
                        time.time(),
                        json.loads(source),
                        "agent_annotation",
                    )
                ],
            )
        return {"key": evidence, "name": name, "annotation": kind}

    def search(
        self, scope, text="", *, offset=0, limit=6, automatic=False, kinds=(), include_partial=False
    ):
        """Find bounded matches, ordered by overlap and then recency."""
        terms = _tokens(text) if automatic else re.findall(r"\S+", text.casefold())[:18]
        if automatic and not terms:
            return 0, []
        if offset < 0 or not 1 <= limit <= 24:
            raise ValueError("invalid memory page")
        if terms:
            clauses = ["(instr(haystack, ?) > 0)"] * len(terms)
            filters = (" OR " if automatic else " AND ").join(clauses)
            ranking = " + ".join(clauses)
        else:
            filters, ranking = "1", "0"
        where = f"scope = ? AND ({filters})"
        if kinds:
            where += f" AND kind IN ({', '.join('?' for _ in kinds)})"
        joined = """
            WITH records AS (
                SELECT m.*, m.search || ' ' || coalesce(n.search, '') || ' '
                        || coalesce(letter.search, '') || ' ' || coalesce(speaker.search, '')
                        AS haystack
                FROM memory m
                LEFT JOIN memory n ON n.scope='world' AND n.kind='npc'
                    AND m.kind IN ('vendor_stock', 'trainer_offers')
                    AND n.key = json_extract(m.data, '$.entity')
                LEFT JOIN memory letter ON letter.scope='social' AND letter.kind='mail_received'
                    AND m.kind IN ('mail_read', 'mail_changed')
                    AND letter.key = json_extract(m.data, '$.mail_id') || ''
                LEFT JOIN memory speaker ON speaker.scope='social' AND speaker.kind='player'
                    AND m.kind IN ('chat', 'note', 'commitment')
                    AND speaker.key = json_extract(m.data, '$.sender_guid')
            )
        """
        eligible = f"""{joined}, eligible AS (
            SELECT kind, key, name, data, first_seen, observed_at, source,
                   confidence, ({ranking}) AS relevance FROM records WHERE {where}
        )"""
        priority = (
            "WHERE relevance = (SELECT max(relevance) FROM eligible)"
            if automatic and not include_partial
            else ""
        )
        parameters = (*terms, scope, *terms, *kinds)
        with self._connect() as db:
            total = db.execute(
                f"{eligible} SELECT count(*) FROM eligible {priority}",
                parameters,
            ).fetchone()[0]
            if offset >= total:
                return total, []
            rows = db.execute(
                f"""{eligible} SELECT * FROM eligible {priority}
                    ORDER BY relevance DESC, observed_at DESC, kind, key LIMIT ? OFFSET ?""",
                (*parameters, limit, offset),
            ).fetchall()
            return total, [
                {
                    "kind": kind,
                    "key": key,
                    "name": name,
                    "data": self._enrich(db, kind, json.loads(data), terms),
                    "first_seen": first_seen,
                    "observed_at": observed,
                    "source": json.loads(source),
                    "confidence": confidence,
                }
                for kind, key, name, data, first_seen, observed, source, confidence, _score in rows
            ]

    def relevant_episode(self, task: str, situation: str) -> dict | None:
        """Select one recent episode using whole words from the current task and situation."""
        task_words = set(_tokens(task))
        situation_words = set(_tokens(situation))
        if not task_words and not situation_words:
            return None
        with self._connect() as db:
            rows = db.execute(
                "SELECT kind, key, name, data, source FROM memory WHERE scope='episode' "
                "ORDER BY observed_at DESC, key LIMIT 256"
            ).fetchall()
        # An overarching goal repeated across episodes does not distinguish situations.
        goal_words = [set(_words(row[2])) for row in rows]
        shared_goal_words = set.intersection(*goal_words) if len(rows) > 1 else set()
        best = None
        best_score = 0
        for (kind, key, _goal, encoded, source), past_goal in zip(rows, goal_words, strict=True):
            data = json.loads(encoded)
            history = json.dumps(
                _pick(data, "location conditions actions evidence"), ensure_ascii=False
            )
            grounded_words = set(_words(f"{kind} {history}"))
            proposal = data.get("reflection") or {}
            strategy = proposal.get("strategy")
            proposal_words = set(_words(strategy)) if isinstance(strategy, str) else set()
            task_matches = len(task_words & (grounded_words | (past_goal - shared_goal_words)))
            situation_matches = len(situation_words & grounded_words)
            proposal_matches = len(situation_words & proposal_words)
            # A proposal alone needs multiple situational anchors. Generic words such as
            # "combat" in an unrelated reflection should not earn automatic recall.
            if not (task_matches or situation_matches or proposal_matches > 1):
                continue
            score = 3 * situation_matches + 2 * task_matches + proposal_matches
            if score > best_score:
                best_score = score
                best = {"kind": kind, "key": key, "data": data, "source": json.loads(source)}
        return best

    def quest_item_sources(self, snapshot):
        pending = list(pending_quest_items(snapshot))
        if not pending:
            return []
        facts = []
        with self._connect() as db:
            for quest, objective in pending:
                item = objective["required_item_id"]
                rows = db.execute(
                    "SELECT data, source FROM memory WHERE scope='world' AND kind='loot_source' "
                    "AND key GLOB ? ORDER BY observed_at DESC LIMIT 2",
                    (f"{item}:*",),
                )
                facts.extend(
                    {
                        "quest": quest.get("title"),
                        "item_name": objective.get("item_name"),
                        **json.loads(data),
                        "evidence": json.loads(source),
                    }
                    for data, source in rows
                )
                if len(facts) >= 4:
                    break
        return facts[:4]

    @staticmethod
    def _enrich(db, kind, data, terms):
        if (
            kind in ("chat", "note", "commitment")
            and data.get("sender_guid")
            and not data.get("sender")
        ):
            row = db.execute(
                "SELECT name FROM memory WHERE scope='social' AND kind='player' AND key=?",
                (data["sender_guid"],),
            ).fetchone()
            if row:
                data["sender"] = row[0]
        if kind.startswith("mail_"):
            if kind in ("mail_read", "mail_changed") and "mail_id" in data:
                row = db.execute(
                    "SELECT data FROM memory WHERE scope='social' AND kind='mail_received' "
                    "AND key=?",
                    (str(data["mail_id"]),),
                ).fetchone()
                if row:
                    data = {**json.loads(row[0]), **data}
            if peer := data.get("recipient") or data.get("sender_name") or data.get("sender"):
                subject = str(data.get("subject", ""))
                subject = re.sub(r"^(?:(?:re|fwd?):\s*)+", "", subject, flags=re.IGNORECASE)
                data["thread"] = {"peer": str(peer), "subject": subject.strip().casefold()}
        elif kind in ("vendor_stock", "trainer_offers"):
            row = db.execute(
                "SELECT data FROM memory WHERE scope='world' AND kind='npc' AND key=?",
                (data["entity"],),
            ).fetchone()
            if row:
                data.update(_pick(json.loads(row[0]), "name position zone subzone"))
            field = "items" if kind == "vendor_stock" else "offers"
            data["observed_count"] = len(data[field])
            if terms:
                data[field] = sorted(
                    data[field],
                    key=lambda item: sum(
                        term in str(item.get("name") or "").casefold() for term in terms
                    ),
                    reverse=True,
                )
            data[field] = data[field][:8]
        return data

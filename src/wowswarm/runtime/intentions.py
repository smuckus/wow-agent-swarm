"""Persist one planner-selected intention and evaluate its declared evidence."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path

from wowswarm.client.events import player_visible

from .context import quest_labels

_SCALAR = {"type": ["string", "number", "boolean", "null"]}
_PATH = {
    "type": "array",
    "minItems": 1,
    "maxItems": 5,
    "items": {"type": "string", "minLength": 1, "maxLength": 96},
}
_PREDICATES = ("present", "absent", "equals", "at_least", "at_most")
_CHANGES = ("increase", "decrease", "change")
_PACKET_RECEIPTS = frozenset(
    {
        "area_discovered",
        "item_received",
        "quest_complete",
        "quest_item",
        "quest_kill",
        "spell_learned",
        "trade_completed",
    }
)
# These derived receipts are emitted only after the client verifies the outcome.
_CLIENT_RECEIPTS = {
    "crafted": "outputs",
    "home_bound": "binder",
    "item_bought": "count",
    "item_equipped": "item",
    "item_sold": "count",
    "items_repaired": "repaired_count",
    "quest_accepted": "quest_id",
    "quest_rewarded": "quest_id",
}
_RECEIPTS = sorted(_PACKET_RECEIPTS | _CLIENT_RECEIPTS.keys())
_RESERVED_RECEIPT_FIELDS = {"t", "kind", "journal_id", "sequence", "state_version", "event_source"}
_UNKNOWN = object()
_ABSENT = object()


def _object(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties if required is None else required),
        "additionalProperties": False,
    }


_PREDICATE_SCHEMA = _object(
    {
        "path": _PATH,
        "op": {"enum": list(_PREDICATES)},
        "value": _SCALAR,
    },
    ("path", "op"),
)
INTENTION_SCHEMA = _object(
    {
        "objective": {"type": "string", "minLength": 1, "maxLength": 160},
        "prerequisites": {"type": "array", "maxItems": 3, "items": _PREDICATE_SCHEMA},
        "progress": {
            "anyOf": [
                _object({"path": _PATH, "op": {"enum": list(_CHANGES)}}),
                _object(
                    {
                        "event": {"enum": _RECEIPTS},
                        "match": {
                            "type": "object",
                            "minProperties": 1,
                            "maxProperties": 3,
                            "additionalProperties": _SCALAR,
                        },
                    }
                ),
            ],
        },
        "reconsider_when": {"type": "array", "maxItems": 3, "items": _PREDICATE_SCHEMA},
        "fallback": {"type": "string", "minLength": 1, "maxLength": 160},
        "max_unproven_attempts": {"type": "integer", "minimum": 1, "maximum": 20},
    },
    ("objective", "prerequisites", "progress", "reconsider_when", "fallback"),
)


def _text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _scalar(value):
    return value is None or isinstance(value, bool) or _number(value) or _text(value, 96)


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _path(value):
    return (
        isinstance(value, list) and 1 <= len(value) <= 5 and all(_text(part, 96) for part in value)
    )


def _predicate(value):
    if not isinstance(value, dict) or not _path(value.get("path")):
        return False
    op = value.get("op")
    if op in ("present", "absent"):
        return value.keys() == {"path", "op"}
    if value.keys() != {"path", "op", "value"}:
        return False
    if op == "equals":
        return _scalar(value["value"])
    return op in ("at_least", "at_most") and _number(value["value"])


def _progress(value):
    if not isinstance(value, dict):
        return False
    if value.keys() == {"path", "op"}:
        return _path(value["path"]) and value["op"] in _CHANGES
    if value.keys() != {"event", "match"} or value["event"] not in _RECEIPTS:
        return False
    match = value["match"]
    return (
        isinstance(match, dict)
        and 1 <= len(match) <= 3
        and all(
            _text(key, 64) and key not in _RESERVED_RECEIPT_FIELDS and _scalar(expected)
            for key, expected in match.items()
        )
    )


def parse_intention(value) -> dict:
    """Validate a planner proposal, without taking any of its claims as facts."""
    properties = INTENTION_SCHEMA["properties"]
    if (
        not isinstance(value, dict)
        or not set(INTENTION_SCHEMA["required"]) <= value.keys() <= properties.keys()
        or not all(_text(value[key], 160) for key in ("objective", "fallback"))
        or not _progress(value["progress"])
        or not all(
            isinstance(value[key], list)
            and len(value[key]) <= 3
            and all(map(_predicate, value[key]))
            for key in ("prerequisites", "reconsider_when")
        )
        or "max_unproven_attempts" in value
        and (
            type(value["max_unproven_attempts"]) is not int
            or not 1 <= value["max_unproven_attempts"] <= 20
        )
    ):
        raise ValueError("invalid intention objective, conditions, progress or fallback")
    return json.loads(json.dumps(value, allow_nan=False))


def _equals(left, right):
    if _number(left) and _number(right):
        return left == right
    return type(left) is type(right) and left == right


def _named(row, key, identities):
    return any(
        str(row.get(field)).casefold() == key.casefold()
        for field in identities
        if row.get(field) is not None
    )


def _inventory_count(items, key):
    by_id = key.isascii() and key.isdecimal()
    identities = ("entry",) if by_id else ("name",)
    matching = [row for row in items if _named(row, key, identities)]
    if not by_id and any(not row.get("name") for row in items):
        # Undisclosed item names do not prove that an item is absent or its total count.
        if not matching or any(row.get("entry") is None for row in matching):
            return _UNKNOWN
        entries = {row["entry"] for row in matching}
        matching = [row for row in items if row.get("entry") in entries]
    if not matching:
        return _ABSENT
    if len({row.get("entry") for row in matching}) > 1:
        return _UNKNOWN
    return sum(row.get("count", 1) for row in matching)


def _lookup(snapshot, path):
    section, *rest = path
    if section not in snapshot or section in {"event_sequence", "journal_id", "state_version"}:
        return _UNKNOWN
    value = snapshot[section]
    if not rest:
        return _ABSENT if value is None else value
    if section == "inventory" and isinstance(value, (list, tuple)) and len(rest) == 1:
        return _inventory_count(value, rest[0])
    if section == "quest_log" and isinstance(value, Mapping):
        key, *rest = rest
        labels = quest_labels(snapshot)
        matches = [quest for quest, label in labels.items() if label.casefold() == key.casefold()]
        if key.isascii() and key.isdecimal():
            matches = [int(key)]
        if len(matches) > 1:
            return _UNKNOWN
        if not matches:
            if any(labels.get(quest) == f"Quest #{quest}" for quest in value):
                return _UNKNOWN
            return _ABSENT if not rest else _UNKNOWN
        if matches[0] not in value:
            return _ABSENT if not rest else _UNKNOWN
        value = value[matches[0]]
    elif section in ("recipes", "equipment", "nearby", "spellbook", "professions") and isinstance(
        value, (list, tuple)
    ):
        key, *rest = rest
        matches = [
            row
            for row in value
            if isinstance(row, Mapping)
            and _named(row, key, ("name", "id", "recipe", "guid", "slot_name", "spell"))
        ]
        if len(matches) > 1:
            return _UNKNOWN
        if not matches:
            # Nearby observations are range-limited. No match does not prove an entity is gone.
            return _ABSENT if not rest and section != "nearby" else _UNKNOWN
        value = matches[0]
    for part in rest:
        if isinstance(value, Mapping):
            value = value.get(part, _UNKNOWN)
        elif isinstance(value, (list, tuple)) and part.isascii() and part.isdecimal():
            index = int(part)
            value = value[index] if index < len(value) else _UNKNOWN
        else:
            return _UNKNOWN
    return value


def evaluate_condition(snapshot, predicate):
    observed = _lookup(snapshot, predicate["path"])
    op = predicate["op"]
    confirmed = None
    if observed is not _UNKNOWN:
        if op == "present":
            confirmed = observed is not _ABSENT and observed is not None
        elif op == "absent":
            confirmed = observed is _ABSENT or observed is None
        else:
            if observed is _ABSENT and _inventory_path(predicate["path"]):
                observed = 0
            if op == "equals":
                confirmed = None if observed is _ABSENT else _equals(observed, predicate["value"])
            elif _number(observed):
                target = predicate["value"]
                confirmed = observed >= target if op == "at_least" else observed <= target
    status = "uncertain" if confirmed is None else "confirmed" if confirmed else "contradicted"
    return {
        **predicate,
        "status": status,
        **({"observed": observed} if _scalar(observed) else {}),
    }


def _inventory_path(path):
    return path[0] == "inventory" and len(path) == 2


def _verified_receipt(event, progress):
    if event.get("kind") != progress["event"] or not player_visible(event):
        return False
    source = event.get("event_source", "")
    accepted = source.startswith("SMSG_") or (
        source == "client" and bool(event.get(_CLIENT_RECEIPTS.get(progress["event"], "")))
    )
    return accepted and all(
        field in event and _equals(event[field], expected)
        for field, expected in progress["match"].items()
    )


def _evidence(snapshot):
    return {"journal_id": snapshot["journal_id"], "sequence": snapshot["event_sequence"]}


def _conditions(spec, snapshot):
    prerequisites = [evaluate_condition(snapshot, row) for row in spec["prerequisites"]]
    stops = [evaluate_condition(snapshot, row) for row in spec["reconsider_when"]]
    return prerequisites, stops


def _supported(conditions):
    return all(row["status"] == "confirmed" for row in conditions)


def _track_state(state, snapshot, progress):
    current = _lookup(snapshot, progress["path"])
    if current is _ABSENT and _inventory_path(progress["path"]):
        current = 0
    numeric = progress["op"] != "change"
    if not numeric:
        if current is _ABSENT:
            current = None
        elif isinstance(current, (Mapping, list, tuple)):
            current = True
    if not (_number(current) if numeric else _scalar(current)):
        state.pop("baseline", None)
        return []
    previous = state.get("baseline", _UNKNOWN)
    state["baseline"] = current
    if previous is _UNKNOWN:
        return []
    if progress["op"] == "increase":
        changed = current > previous
    elif progress["op"] == "decrease":
        changed = current < previous
    else:
        changed = not _equals(previous, current)
    return [{**_evidence(snapshot), "before": previous, "observed": current}] if changed else []


def _track_receipts(state, snapshot, progress, events):
    if events is None:
        return []
    journal_id, sequence = snapshot["journal_id"], snapshot["event_sequence"]
    cursor_journal, after = state["receipt_cursor"]
    if journal_id != cursor_journal:
        after = 0
    receipts = {
        event["sequence"]: event
        for event in events
        if event.get("journal_id") == journal_id
        and type(event.get("sequence")) is int
        and after < event["sequence"] <= sequence
        and _verified_receipt(event, progress)
    }
    state["receipt_cursor"] = [journal_id, sequence]
    return [
        {
            "journal_id": journal_id,
            "sequence": number,
            "event": event["kind"],
            "observed": {field: event[field] for field in progress["match"]},
        }
        for number, event in sorted(receipts.items())
    ]


def transition_progress(progress, before, after, events):
    """Test one observed interval without advancing the durable intention cursor."""
    if before["journal_id"] != after["journal_id"] or not progress:
        return None
    if "event" in progress:
        state = {"receipt_cursor": [before["journal_id"], before["event_sequence"]]}
        return int(bool(_track_receipts(state, after, progress, events)))
    state = {}
    _track_state(state, before, progress)
    if "baseline" not in state:
        return None
    proof = _track_state(state, after, progress)
    return int(bool(proof)) if "baseline" in state else None


def _view(state, snapshot, prerequisites, stops):
    spec = state["spec"]
    reason = None
    if any(row["status"] == "contradicted" for row in prerequisites):
        status, reason = "reconsider", "prerequisite_contradicted"
    elif any(row["status"] == "confirmed" for row in stops):
        status, reason = "reconsider", "stopping_condition_observed"
    elif state["unproven_attempts"] >= spec.get("max_unproven_attempts", math.inf):
        status, reason = "reconsider", "attempts_without_verified_progress"
    elif not _supported(prerequisites) or ("path" in spec["progress"] and "baseline" not in state):
        status, reason = "investigate", "evidence_unavailable"
    else:
        status = "ready"
    return {
        **spec,
        "status": status,
        **({"reason": reason} if reason else {}),
        "prerequisites": prerequisites,
        "reconsider_when": stops,
        "progress": {
            **spec["progress"],
            "verified_count": state["verified_count"],
            **({"last_verified": state["last_verified"]} if state.get("last_verified") else {}),
        },
        "review_due": state["verified_count"] > state.get("reviewed_count", 0),
        "unproven_attempts": state["unproven_attempts"],
        "evidence": _evidence(snapshot),
    }


class IntentionStore:
    """Keep an agent's intention and evidence across actions, deaths and restarts."""

    def __init__(self, path: Path, character_guid: str):
        self.path = Path(path)
        self.character_guid = character_guid
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS intention "
                "(id INTEGER PRIMARY KEY CHECK (id = 1), owner TEXT NOT NULL, state TEXT)"
            )
            db.execute("INSERT OR IGNORE INTO intention VALUES (1, ?, NULL)", (character_guid,))
            if db.execute("SELECT owner FROM intention").fetchone()[0] != character_guid:
                raise ValueError("intention belongs to a different character")

    def _connect(self):
        return closing(sqlite3.connect(self.path))

    @staticmethod
    def _load(db):
        value = db.execute("SELECT state FROM intention WHERE id = 1").fetchone()[0]
        return json.loads(value) if value is not None else None

    @staticmethod
    def _save(db, state):
        db.execute(
            "UPDATE intention SET state = ? WHERE id = 1",
            (json.dumps(state, ensure_ascii=False, allow_nan=False),),
        )

    def _require_own_snapshot(self, snapshot):
        if (snapshot.get("character") or {}).get("guid") != self.character_guid:
            raise ValueError("intention cannot use observations from another character")

    def pending_receipts(self, journal_id: str) -> tuple[str, int] | None:
        with self._connect() as db:
            state = self._load(db)
        if state is None or "event" not in state["spec"]["progress"]:
            return None
        previous, cursor = state["receipt_cursor"]
        return state["spec"]["progress"]["event"], cursor if previous == journal_id else 0

    def replace(self, proposal: dict, snapshot: dict) -> dict:
        """Install a proposal on observed evidence. Retries preserve its measurements."""
        self._require_own_snapshot(snapshot)
        spec = parse_intention(proposal)
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            state = self._load(db)
            same_objective = state is not None and (
                state["spec"]["objective"].casefold() == spec["objective"].casefold()
            )
            if same_objective and state["spec"]["progress"] == spec["progress"]:
                state["spec"] = spec
            else:
                # Changing how to measure the same objective starts a fresh baseline,
                # but does not erase the unsuccessful attempts that triggered review.
                state = {
                    "spec": spec,
                    "verified_count": 0,
                    "unproven_attempts": state["unproven_attempts"] if same_objective else 0,
                    "receipt_cursor": [snapshot["journal_id"], snapshot["event_sequence"]],
                }
            # Only a planner proposal acknowledges observed progress. A restart,
            # inspection or unrelated action must not dismiss an outstanding review.
            state["reviewed_count"] = state["verified_count"]
            return self._update(db, state, snapshot, None)

    def clear(self):
        with self._connect() as db, db:
            db.execute("UPDATE intention SET state = NULL WHERE id = 1")

    def observe(self, snapshot: dict, events: Sequence[dict] | None = None) -> dict | None:
        return self._observe(snapshot, events)

    def record_attempt(
        self,
        snapshot: dict,
        events: Sequence[dict] | None = None,
        *,
        attempt_id: str | None = None,
        started_sequence: int | None = None,
    ) -> dict | None:
        """Record bounded activity without treating a skill's response as evidence."""
        return self._observe(snapshot, events, True, attempt_id, started_sequence)

    def _observe(self, snapshot, events, attempted=False, attempt_id=None, started_sequence=None):
        self._require_own_snapshot(snapshot)
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            state = self._load(db)
            if state is None:
                return None
            return self._update(
                db, state, snapshot, events, attempted, attempt_id, started_sequence
            )

    def _update(
        self, db, state, snapshot, events, attempted=False, attempt_id=None, started_sequence=None
    ):
        previous = state.get("view")
        if previous is not None:
            evidence = previous["evidence"]
            if (
                evidence["journal_id"] == snapshot["journal_id"]
                and evidence["sequence"] > snapshot["event_sequence"]
            ):
                return previous
        spec = state["spec"]
        prerequisites, stops = _conditions(spec, snapshot)
        progress = spec["progress"]
        verified = (
            _track_state(state, snapshot, progress)
            if "path" in progress
            else _track_receipts(state, snapshot, progress, events)
        )
        if verified and (
            _supported(prerequisites)
            or (previous is not None and _supported(previous["prerequisites"]))
        ):
            state["verified_count"] += len(verified)
            state["last_verified"] = verified[-1]
            state["unproven_attempts"] = 0
        recent_attempts = state.get("recent_attempts", [])
        if attempted and (attempt_id is None or attempt_id not in recent_attempts):
            receipt = state.get("last_verified", {})
            verified_this_attempt = (
                receipt.get("journal_id") == snapshot["journal_id"]
                and started_sequence is not None
                and receipt["sequence"] > started_sequence
            )
            if (
                not verified_this_attempt
                and not verified
                and previous
                and previous["status"] == "ready"
            ):
                state["unproven_attempts"] += 1
            if attempt_id is not None:
                state["recent_attempts"] = [*recent_attempts[-31:], attempt_id]
        state["view"] = _view(state, snapshot, prerequisites, stops)
        self._save(db, state)
        return state["view"]

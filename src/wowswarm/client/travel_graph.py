"""Client-grounded discovered travel knowledge and its evidence journal.

The graph starts empty for every character/agent. Connections are learned only
from observations and action outcomes received by this client: visible signs,
NPC directions, flight maps, transport sightings and rides, area-trigger
portals, road geometry and personal teleports. No server topology or hidden
route table is loaded here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wowswarm.client.gameplay import guid_text
from wowswarm.client.objects import Position

TRAVEL_GRAPH_VERSION = 1
TRAVEL_MODES = (
    "road",
    "flight",
    "boat",
    "zeppelin",
    "tram",
    "portal",
    "personal_teleport",
)

_PROPER_PHRASE = re.compile(r"\b[A-Z][A-Za-z'’-]*(?:\s+[A-Z][A-Za-z'’-]*){0,3}\b")
_COMMON_PHRASE_WORDS = {
    "a",
    "about",
    "an",
    "and",
    "are",
    "as",
    "at",
    "bah",
    "be",
    "been",
    "being",
    "but",
    "by",
    "can",
    "could",
    "did",
    "do",
    "does",
    "find",
    "for",
    "found",
    "from",
    "had",
    "has",
    "have",
    "he",
    "here",
    "how",
    "i",
    "if",
    "in",
    "is",
    "it",
    "its",
    "it's",
    "just",
    "keep",
    "located",
    "maybe",
    "must",
    "no",
    "not",
    "now",
    "of",
    "oh",
    "on",
    "or",
    "perhaps",
    "ride",
    "she",
    "should",
    "so",
    "sure",
    "take",
    "that",
    "the",
    "then",
    "there",
    "these",
    "they",
    "this",
    "those",
    "to",
    "unfortunately",
    "was",
    "we",
    "well",
    "were",
    "what",
    "when",
    "where",
    "who",
    "why",
    "will",
    "with",
    "would",
    "yes",
    "you",
    "you'll",
    "you've",
    "your",
}
_SIGN_NAME_REJECT_PREFIXES = (
    "alliance bell",
    "camp ",
    "christmas ",
    "doodad",
    "floating",
    "g_",
    "hanging",
    "hay bale",
    "human hero",
    "dwarf hero",
    "lights",
    "party table",
    "pvp",
    "standing",
    "stocking",
    "test",
    "wreath",
)


def _timestamp(now: float | None = None) -> float:
    return round(time.time() if now is None else float(now), 3)


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().casefold()).strip("-") or "unknown"


def _normalize_name(value: str | None) -> str:
    return " ".join(str(value or "").replace("_", " ").split()).casefold()


def _rounded_position(position: Any) -> dict[str, float] | None:
    if position is None:
        return None
    if isinstance(position, Position):
        return {"x": round(position.x, 2), "y": round(position.y, 2), "z": round(position.z, 2)}
    if isinstance(position, dict):
        if not all(axis in position for axis in ("x", "y", "z")):
            return None
        return {
            "x": round(float(position["x"]), 2),
            "y": round(float(position["y"]), 2),
            "z": round(float(position["z"]), 2),
        }
    if isinstance(position, (tuple, list)) and len(position) >= 2:
        return {
            "x": round(float(position[0]), 2),
            "y": round(float(position[1]), 2),
            "z": round(float(position[2]), 2) if len(position) >= 3 else 0.0,
        }
    return None


def travel_endpoint(
    *,
    kind: str = "place",
    name: str | None = None,
    map_id: int | None = None,
    position: Any = None,
    guid: int | str | None = None,
    **extra: Any,
) -> dict:
    """Build a normalized, partial or complete travel endpoint."""
    normalized_position = _rounded_position(position)
    payload: dict[str, Any] = {
        "kind": kind,
        "name": name or None,
        "map_id": int(map_id) if map_id is not None else None,
        "position": normalized_position,
    }
    if guid is not None:
        payload["guid"] = guid if isinstance(guid, str) else guid_text(int(guid))
    for key, value in extra.items():
        if value is not None:
            payload[key] = value
    if payload["name"] and payload["map_id"] is not None and normalized_position is not None:
        payload["known"] = "full"
    elif payload["name"]:
        payload["known"] = "name"
    elif payload["map_id"] is not None and normalized_position is not None:
        payload["known"] = "position"
    else:
        payload["known"] = "partial"
    return payload


def _merge_endpoint(current: dict | None, incoming: dict | None) -> dict | None:
    if incoming is None:
        return copy.deepcopy(current)
    result = copy.deepcopy(current or {})
    for key, value in incoming.items():
        if value is not None and (key not in result or result[key] is None or key == "known"):
            result[key] = copy.deepcopy(value)
    has_name = bool(result.get("name"))
    has_position = result.get("map_id") is not None and result.get("position") is not None
    result["known"] = (
        "full"
        if has_name and has_position
        else "name"
        if has_name
        else "position"
        if has_position
        else "partial"
    )
    return result


def _proper_phrases(text: str) -> list[str]:
    phrases = []
    for match in _PROPER_PHRASE.findall(text):
        phrase = " ".join(match.split())
        words = phrase.split()
        if not words or words[0].casefold() in _COMMON_PHRASE_WORDS:
            continue
        if len(words) == 1 and words[0].casefold().endswith("ly"):
            continue
        if re.search(r"[0-9_]", phrase):
            continue
        if phrase not in phrases:
            phrases.append(phrase)
    return phrases[:8]


def _travel_modes(text: str) -> list[str]:
    lowered = text.casefold()
    if re.search(r"\btram\b", lowered):
        return ["tram"]
    if re.search(r"\b(?:zeppelin|airship)\b", lowered):
        return ["zeppelin"]
    if re.search(r"\b(?:boat|ferry|ship)\b", lowered):
        return ["boat"]
    if re.search(r"\b(?:portal|instance entrance)\b", lowered):
        return ["portal"]
    if re.search(r"\b(?:gryphon|wyvern|taxi|flight ?master)\b", lowered):
        return ["flight"]
    if re.search(r"\b(?:road|path|trail|highway)\b", lowered):
        return ["road"]
    if re.search(r"\b(?:north|south|east|west)\s+of\b|\bgates?\b", lowered):
        return ["road"]
    return []


def _travel_label(text: str, mode: str) -> str | None:
    names = {
        "tram": r"(?:[A-Z][A-Za-z'’-]+\s+){0,2}[Tt]ram",
        "boat": r"(?:Boat|Ferry|Ship)(?:\s+to\s+[A-Z][A-Za-z'’-]+(?:\s+[A-Z][A-Za-z'’-]+){0,2})?",
        "zeppelin": r"(?:[A-Z][A-Za-z'’-]+\s+){0,2}[Zz]eppelin",
        "portal": (
            r"(?:Portal|Entrance)(?:\s+(?:to|of)\s+"
            r"[A-Z][A-Za-z'’-]+(?:\s+[A-Z][A-Za-z'’-]+){0,2})?"
        ),
        "flight": (
            r"(?:Gryphon|Wyvern|Flight)\s*(?:Master|to\s+"
            r"[A-Z][A-Za-z'’-]+(?:\s+[A-Z][A-Za-z'’-]+){0,2})?"
        ),
        "road": r"(?:[A-Z][A-Za-z'’-]+\s+){0,2}(?:Road|Path|Highway|Trail)",
    }
    pattern = names.get(mode)
    if pattern is None:
        return None
    match = re.search(rf"\b({pattern})\b", text)
    return " ".join(match.group(1).split()) if match else None


def _money_cost(text: str) -> int | None:
    match = re.search(
        r"(\d+)\s*(gold|silver|copper)(?:\s+(\d+)\s*(silver|copper))?(?:\s+(\d+)\s*(copper))?",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    multipliers = {"copper": 1, "silver": 100, "gold": 10_000}
    total = 0
    for amount_index, unit_index in ((1, 2), (3, 4), (5, 6)):
        amount = match.group(amount_index)
        unit = match.group(unit_index)
        if amount and unit:
            total += int(amount) * multipliers[unit.casefold()]
    return total or None


def _required_level(text: str) -> int | None:
    matches = re.findall(
        r"(?:requires?|must be)(?:\s+at\s+least)?\s+level\s+(\d+)|"
        r"level\s+(\d+)\s+(?:is\s+)?required",
        text,
        re.IGNORECASE,
    )
    for pair in matches:
        value = next((item for item in pair if item), None)
        if value:
            return int(value)
    return None


def parse_travel_clue(text: str) -> dict:
    """Extract generic mode, endpoint, cost and requirement clues from client text."""
    normalized = " ".join(str(text or "").split())
    modes = _travel_modes(normalized)
    destination_match = re.search(
        r"\b(?:to|towards?)\s+(?:the\s+)?([A-Z][A-Za-z'’-]+(?:\s+[A-Z][A-Za-z'’-]+){0,3})",
        normalized,
    )
    destination_name = " ".join(destination_match.group(1).split()) if destination_match else None
    if modes and not destination_name:
        for mode in modes:
            label = _travel_label(normalized, mode)
            if mode == "boat" and label and " to " in label.casefold():
                destination_name = label.split(" to ", 1)[1].strip()
                break
            if mode == "portal" and label and " to " in label.casefold():
                destination_name = label.split(" to ", 1)[1].strip()
                break
    if (
        not modes
        and destination_name
        and re.search(
            r"\b(?:travel|head|go|walk|ride|road|path|north|south|east|west)\b",
            normalized,
            re.IGNORECASE,
        )
    ):
        modes = ["road"]
    service_names = [
        label for mode in modes if (label := _travel_label(normalized, mode)) is not None
    ]
    phrases = _proper_phrases(normalized)
    excluded = {_normalize_name(name) for name in (*service_names, destination_name or "")}
    landmarks = [phrase for phrase in phrases if _normalize_name(phrase) not in excluded]
    level = _required_level(normalized)
    requirements: dict[str, Any] = {}
    if level is not None:
        requirements["level"] = level
    return {
        "modes": modes,
        "destination_name": destination_name,
        "service_name": service_names[0] if service_names else None,
        "landmarks": landmarks,
        "cost": _money_cost(normalized),
        "requirements": requirements,
        "directional": bool(modes),
    }


def _npc_text_strings(texts: list[dict] | None) -> list[str]:
    result = []
    for variant in texts or []:
        if not isinstance(variant, dict):
            continue
        for value in variant.get("texts") or []:
            text = str(value or "").strip()
            if text and text not in result:
                result.append(text)
    return result


def sign_name_candidate(name: str | None) -> bool:
    text = " ".join(str(name or "").split())
    if not text or len(text) > 60 or re.search(r"[0-9_]", text):
        return False
    if re.search(r"\b[A-Z]{3,}\b", text):
        return False
    lowered = text.casefold()
    return not lowered.startswith(_SIGN_NAME_REJECT_PREFIXES)


def _evidence_id(evidence: dict) -> str:
    encoded = json.dumps(
        {
            "event": evidence.get("event"),
            "source": evidence.get("source"),
            "details": evidence.get("details"),
        },
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha1(encoded).hexdigest()[:16]


def _merge_mapping(target: dict, incoming: dict | None) -> None:
    for key, value in (incoming or {}).items():
        if value is not None:
            target[key] = copy.deepcopy(value)


def _position_distance(left: dict | None, right: dict | None) -> float:
    if not left or not right:
        return math.inf
    return math.dist(
        (left.get("x", 0.0), left.get("y", 0.0), left.get("z", 0.0)),
        (right.get("x", 0.0), right.get("y", 0.0), right.get("z", 0.0)),
    )


def _transport_state_snapshot(state: Any) -> dict:
    if isinstance(state, dict):
        return state
    return {
        "map_id": state.map_id,
        "position": {"x": round(state.x, 2), "y": round(state.y, 2), "z": round(state.z, 2)},
        "node_index": state.node_index,
        "phase_ms": state.phase_ms,
    }


@dataclass
class TravelKnowledge:
    """Structured, evidence-bearing travel memory for one agent/character."""

    connections: dict[str, dict] = field(default_factory=dict)
    places: dict[str, dict] = field(default_factory=dict)
    path: Path | None = None
    _evidence_ids: dict[str, set[str]] = field(default_factory=dict, repr=False)
    _place_evidence_ids: dict[str, set[str]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.path is not None:
            self.path = Path(self.path).expanduser().resolve()
        for connection_id, connection in self.connections.items():
            self._evidence_ids[connection_id] = {
                str(item.get("id") or _evidence_id(item)) for item in connection.get("evidence", [])
            }
        for place_id, place in self.places.items():
            self._place_evidence_ids[place_id] = {
                str(item.get("id") or _evidence_id(item)) for item in place.get("evidence", [])
            }

    def observe_connection(
        self,
        connection_id: str,
        *,
        mode: str,
        source_endpoint: dict | None,
        destination_endpoint: dict | None,
        source: str,
        event: str,
        details: dict | None = None,
        directionality: str = "unknown",
        costs: dict | None = None,
        schedules: dict | None = None,
        requirements: dict | None = None,
        direction_hints: list[str] | None = None,
        service_name: str | None = None,
        confidence: float = 0.7,
        verified: bool = False,
        outcome: str | None = None,
        outcome_reason: str | None = None,
        now: float | None = None,
    ) -> tuple[dict, str | None]:
        if mode not in TRAVEL_MODES:
            raise ValueError(f"unsupported travel mode: {mode}")
        observed_at = _timestamp(now)
        evidence = {
            "event": event,
            "source": source,
            "observed_at": observed_at,
            "details": copy.deepcopy(details or {}),
        }
        evidence["id"] = _evidence_id(evidence)
        stored = self.connections.get(connection_id)
        seen = self._evidence_ids.get(connection_id)
        if stored is not None and seen is not None and evidence["id"] in seen:
            return copy.deepcopy(stored), None
        current = copy.deepcopy(stored)
        new = current is None
        if current is None:
            current = {
                "id": connection_id,
                "mode": mode,
                "source": None,
                "destination": None,
                "known_endpoints": {},
                "directionality": "unknown",
                "costs": {},
                "schedules": {},
                "requirements": {},
                "direction_hints": [],
                "service_name": None,
                "sources": [],
                "evidence": [],
                "outcomes": [],
                "confidence": 0.0,
                "status": "clue",
                "recency": {
                    "first_seen_at": observed_at,
                    "last_seen_at": observed_at,
                    "last_verified_at": None,
                    "observation_count": 0,
                },
            }
        seen = self._evidence_ids.setdefault(connection_id, set())
        if evidence["id"] in seen:
            return copy.deepcopy(current), None
        seen.add(evidence["id"])

        current["mode"] = mode
        current["source"] = _merge_endpoint(current.get("source"), source_endpoint)
        current["destination"] = _merge_endpoint(current.get("destination"), destination_endpoint)
        current["known_endpoints"] = {
            "source": (current.get("source") or {}).get("known", "missing"),
            "destination": (current.get("destination") or {}).get("known", "missing"),
        }
        if directionality != "unknown" and (
            current["directionality"] == "unknown" or directionality == "directed"
        ):
            current["directionality"] = directionality
        _merge_mapping(current["costs"], costs)
        _merge_mapping(current["schedules"], schedules)
        _merge_mapping(current["requirements"], requirements)
        if service_name:
            current["service_name"] = service_name
        for hint in direction_hints or []:
            if hint not in current["direction_hints"]:
                current["direction_hints"].append(hint)
        if source not in current["sources"]:
            current["sources"].append(source)
        current["evidence"].append(evidence)
        current["confidence"] = round(max(float(current["confidence"]), float(confidence)), 3)
        recency = current["recency"]
        recency["first_seen_at"] = min(float(recency["first_seen_at"]), observed_at)
        recency["last_seen_at"] = max(float(recency["last_seen_at"]), observed_at)
        recency["observation_count"] = int(recency["observation_count"]) + 1
        if verified:
            recency["last_verified_at"] = observed_at
            current["confidence"] = 1.0
            current["status"] = "verified"
        elif current["status"] != "verified":
            if outcome and outcome not in {"arrived", "traversed", "boarded", "used"}:
                current["status"] = "blocked"
            elif current["confidence"] >= 0.8:
                current["status"] = "observed"
            else:
                current["status"] = "clue"
        if outcome:
            item = {
                "at": observed_at,
                "result": outcome,
                "reason": outcome_reason,
                "event": event,
            }
            if not any(
                existing.get("result") == item["result"]
                and existing.get("reason") == item["reason"]
                and existing.get("event") == item["event"]
                for existing in current["outcomes"]
            ):
                current["outcomes"].append(item)
        self.connections[connection_id] = current
        if self.path is not None:
            self.save()
        event_kind = (
            "travel_connection_verified"
            if verified and current["status"] == "verified"
            else "travel_connection_learned"
            if new
            else "travel_connection_updated"
        )
        return copy.deepcopy(current), event_kind

    def observe_place(
        self,
        place_id: str,
        *,
        kind: str,
        name: str | None,
        map_id: int | None,
        position: Any,
        source: str,
        event: str,
        details: dict | None = None,
        area_id: int | None = None,
        confidence: float = 0.8,
        verified: bool = True,
        now: float | None = None,
    ) -> tuple[dict, bool]:
        observed_at = _timestamp(now)
        normalized_position = _rounded_position(position)
        evidence = {
            "event": event,
            "source": source,
            "observed_at": observed_at,
            "details": copy.deepcopy(details or {}),
        }
        evidence["id"] = _evidence_id(evidence)
        stored = self.places.get(place_id)
        seen = self._place_evidence_ids.get(place_id)
        if stored is not None and seen is not None and evidence["id"] in seen:
            return copy.deepcopy(stored), False
        current = copy.deepcopy(stored)
        new = current is None
        if current is None:
            current = {
                "id": place_id,
                "kind": kind,
                "name": name,
                "map_id": int(map_id) if map_id is not None else None,
                "area_id": area_id,
                "position": normalized_position,
                "sources": [],
                "evidence": [],
                "confidence": 0.0,
                "verified": False,
                "recency": {
                    "first_seen_at": observed_at,
                    "last_seen_at": observed_at,
                    "last_verified_at": None,
                    "observation_count": 0,
                },
            }
        seen = self._place_evidence_ids.setdefault(place_id, set())
        if evidence["id"] in seen:
            return copy.deepcopy(current), False
        seen.add(evidence["id"])
        if name and not current.get("name"):
            current["name"] = name
        if map_id is not None:
            current["map_id"] = int(map_id)
        if area_id is not None:
            current["area_id"] = area_id
        if normalized_position is not None:
            current["position"] = normalized_position
        if source not in current["sources"]:
            current["sources"].append(source)
        current["evidence"].append(evidence)
        current["confidence"] = round(max(float(current["confidence"]), float(confidence)), 3)
        current["verified"] = bool(current["verified"] or verified)
        recency = current["recency"]
        recency["first_seen_at"] = min(float(recency["first_seen_at"]), observed_at)
        recency["last_seen_at"] = max(float(recency["last_seen_at"]), observed_at)
        recency["observation_count"] = int(recency["observation_count"]) + 1
        if verified:
            recency["last_verified_at"] = observed_at
        self.places[place_id] = current
        if self.path is not None:
            self.save()
        return copy.deepcopy(current), new

    def resolve_named_endpoint(
        self,
        name: str,
        *,
        map_id: int,
        position: Any,
        event: str,
        source: str,
        details: dict | None = None,
        now: float | None = None,
    ) -> list[tuple[dict, str | None]]:
        target = _normalize_name(name)
        updated = []
        for connection_id, connection in list(self.connections.items()):
            destination = connection.get("destination")
            if not destination or _normalize_name(destination.get("name")) != target:
                continue
            if destination.get("position") is not None and destination.get("map_id") is not None:
                continue
            merged = copy.deepcopy(connection)
            merged["destination"] = _merge_endpoint(
                destination,
                travel_endpoint(
                    kind=destination.get("kind", "place"),
                    name=destination.get("name"),
                    map_id=map_id,
                    position=position,
                    guid=destination.get("guid"),
                ),
            )
            merged["known_endpoints"]["destination"] = "full"
            evidence = {
                "event": event,
                "source": source,
                "observed_at": _timestamp(now),
                "details": copy.deepcopy(details or {}),
            }
            evidence["id"] = _evidence_id(evidence)
            if evidence["id"] not in self._evidence_ids.setdefault(connection_id, set()):
                self._evidence_ids[connection_id].add(evidence["id"])
                merged["evidence"].append(evidence)
                if source not in merged["sources"]:
                    merged["sources"].append(source)
                merged["confidence"] = round(min(0.95, max(merged["confidence"], 0.9)), 3)
                merged["recency"]["last_seen_at"] = max(
                    merged["recency"]["last_seen_at"], evidence["observed_at"]
                )
                merged["recency"]["observation_count"] += 1
                if merged["status"] != "verified":
                    merged["status"] = "observed"
                self.connections[connection_id] = merged
                if self.path is not None:
                    self.save()
                updated.append((copy.deepcopy(merged), "travel_connection_updated"))
        return updated

    def named_destination_hint(
        self, mode: str, *, map_id: int, source_position: Any, radius: float = 200.0
    ) -> str | None:
        origin = _rounded_position(source_position)
        candidates = []
        for connection in self.connections.values():
            if connection.get("mode") != mode:
                continue
            source_ep = connection.get("source") or {}
            dest_ep = connection.get("destination") or {}
            if dest_ep.get("kind") == "service" or not dest_ep.get("name"):
                continue
            if dest_ep.get("position") is not None:
                continue
            if source_ep.get("map_id") != map_id:
                continue
            distance = _position_distance(source_ep.get("position"), origin)
            if distance <= radius:
                candidates.append((distance, dest_ep["name"]))
        return min(candidates)[1] if candidates else None

    def query(
        self,
        *,
        mode: str | None = None,
        verified_only: bool = False,
        include_partial: bool = True,
    ) -> dict:
        if mode is not None and mode not in TRAVEL_MODES:
            raise ValueError(f"unsupported travel mode: {mode}")
        rows = []
        for connection in self.connections.values():
            if mode is not None and connection["mode"] != mode:
                continue
            if verified_only and connection["status"] != "verified":
                continue
            if not include_partial and (
                (connection.get("source") or {}).get("known") != "full"
                or (connection.get("destination") or {}).get("known") != "full"
            ):
                continue
            rows.append(connection)
        rows.sort(key=lambda item: (item["mode"], item["id"]))
        places = sorted(self.places.values(), key=lambda item: (item["kind"], item["id"]))
        by_mode = {name: 0 for name in TRAVEL_MODES}
        verified_by_mode = {name: 0 for name in TRAVEL_MODES}
        for connection in rows:
            by_mode[connection["mode"]] = by_mode.get(connection["mode"], 0) + 1
            if connection["status"] == "verified":
                verified_by_mode[connection["mode"]] = (
                    verified_by_mode.get(connection["mode"], 0) + 1
                )
        return {
            "version": TRAVEL_GRAPH_VERSION,
            "connections": copy.deepcopy(rows),
            "places": copy.deepcopy(places),
            "summary": {
                "connections": len(rows),
                "places": len(places),
                "by_mode": by_mode,
                "verified_by_mode": verified_by_mode,
            },
        }

    def merge(self, other: TravelKnowledge) -> dict:
        updated = 0
        for connection_id, connection in other.connections.items():
            current = self.connections.get(connection_id)
            if current is None:
                self.connections[connection_id] = copy.deepcopy(connection)
                self._evidence_ids[connection_id] = {
                    str(item.get("id") or _evidence_id(item))
                    for item in connection.get("evidence", [])
                }
                updated += 1
                continue
            seen = self._evidence_ids.setdefault(connection_id, set())
            merged = copy.deepcopy(current)
            changed = False
            for key in ("source", "destination"):
                candidate = _merge_endpoint(merged.get(key), connection.get(key))
                if candidate != merged.get(key):
                    merged[key] = candidate
                    changed = True
            merged["known_endpoints"] = {
                "source": (merged.get("source") or {}).get("known", "missing"),
                "destination": (merged.get("destination") or {}).get("known", "missing"),
            }
            for key in ("costs", "schedules", "requirements"):
                before = copy.deepcopy(merged[key])
                _merge_mapping(merged[key], connection.get(key))
                changed = changed or before != merged[key]
            for evidence in connection.get("evidence", []):
                evidence_id = str(evidence.get("id") or _evidence_id(evidence))
                if evidence_id not in seen:
                    seen.add(evidence_id)
                    merged["evidence"].append(copy.deepcopy(evidence))
                    changed = True
            for source_name in connection.get("sources", []):
                if source_name not in merged["sources"]:
                    merged["sources"].append(source_name)
                    changed = True
            if float(connection.get("confidence", 0.0)) > float(merged["confidence"]):
                merged["confidence"] = connection["confidence"]
                changed = True
            if connection.get("status") == "verified" and merged.get("status") != "verified":
                merged["status"] = "verified"
                changed = True
            if changed:
                merged["recency"]["first_seen_at"] = min(
                    merged["recency"]["first_seen_at"],
                    connection["recency"]["first_seen_at"],
                )
                merged["recency"]["last_seen_at"] = max(
                    merged["recency"]["last_seen_at"],
                    connection["recency"]["last_seen_at"],
                )
                if connection["recency"].get("last_verified_at") is not None:
                    merged["recency"]["last_verified_at"] = max(
                        merged["recency"].get("last_verified_at") or 0.0,
                        connection["recency"]["last_verified_at"],
                    )
                self.connections[connection_id] = merged
                updated += 1
        self.places.update(copy.deepcopy(other.places))
        return {"merged_connections": updated, "connections": len(self.connections)}

    def to_dict(self) -> dict:
        return {
            "version": TRAVEL_GRAPH_VERSION,
            "connections": [
                copy.deepcopy(self.connections[key]) for key in sorted(self.connections)
            ],
            "places": [copy.deepcopy(self.places[key]) for key in sorted(self.places)],
        }

    @classmethod
    def from_dict(cls, data: dict, *, path: str | Path | None = None) -> TravelKnowledge:
        if not isinstance(data, dict) or data.get("version") != TRAVEL_GRAPH_VERSION:
            raise ValueError("unsupported travel graph data")
        connections = {}
        raw_connections = data.get("connections")
        if isinstance(raw_connections, list):
            for item in raw_connections:
                if isinstance(item, dict) and item.get("id"):
                    connections[str(item["id"])] = copy.deepcopy(item)
        elif isinstance(raw_connections, dict):
            connections = copy.deepcopy(raw_connections)
        places = {}
        raw_places = data.get("places")
        if isinstance(raw_places, list):
            for item in raw_places:
                if isinstance(item, dict) and item.get("id"):
                    places[str(item["id"])] = copy.deepcopy(item)
        elif isinstance(raw_places, dict):
            places = copy.deepcopy(raw_places)
        return cls(connections=connections, places=places, path=Path(path) if path else None)

    @classmethod
    def load(cls, path: str | Path) -> TravelKnowledge:
        resolved = Path(path).expanduser().resolve()
        return cls.from_dict(json.loads(resolved.read_text(encoding="utf-8")), path=resolved)

    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path).expanduser().resolve() if path is not None else self.path
        if target is None:
            raise ValueError("travel graph path is not configured")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        temporary.replace(target)
        self.path = target
        return target


class TravelKnowledgeMixin:
    """Connect client observations and outcomes to the travel graph."""

    def _init_travel_graph(self, path: str | Path | None = None) -> None:
        resolved = Path(path).expanduser().resolve() if path else None
        if resolved is not None and resolved.is_file():
            self.travel_knowledge = TravelKnowledge.load(resolved)
        else:
            self.travel_knowledge = TravelKnowledge(path=resolved)
        self.travel_knowledge_path = resolved
        self._travel_pending_item: dict | None = None
        self._travel_active_action: str | None = None

    def _reset_travel_runtime_context(self) -> None:
        self._travel_pending_item = None
        self._travel_active_action = None

    def _travel_record(
        self,
        connection_id: str,
        *,
        mode: str,
        source_endpoint: dict | None,
        destination_endpoint: dict | None,
        source: str,
        event: str,
        details: dict | None = None,
        **kwargs: Any,
    ) -> dict:
        connection, event_kind = self.travel_knowledge.observe_connection(
            connection_id,
            mode=mode,
            source_endpoint=source_endpoint,
            destination_endpoint=destination_endpoint,
            source=source,
            event=event,
            details=details,
            **kwargs,
        )
        if event_kind is not None:
            self.journal.record(event_kind, connection=copy.deepcopy(connection))
        return connection

    def _travel_record_place(
        self,
        place_id: str,
        *,
        kind: str,
        name: str | None,
        map_id: int | None,
        position: Any,
        source: str,
        event: str,
        details: dict | None = None,
        **kwargs: Any,
    ) -> dict:
        place, _new = self.travel_knowledge.observe_place(
            place_id,
            kind=kind,
            name=name,
            map_id=map_id,
            position=position,
            source=source,
            event=event,
            details=details,
            **kwargs,
        )
        return place

    def travel_graph(
        self,
        *,
        mode: str | None = None,
        verified_only: bool = False,
        include_partial: bool = True,
    ) -> dict:
        self._travel_capture_road_visibility()
        return self.travel_knowledge.query(
            mode=mode,
            verified_only=verified_only,
            include_partial=include_partial,
        )

    def travel_connection(self, connection_id: str) -> dict | None:
        self._travel_capture_road_visibility()
        connection = self.travel_knowledge.connections.get(connection_id)
        return copy.deepcopy(connection)

    def save_travel_knowledge(self, path: str | Path | None = None) -> dict:
        target = self.travel_knowledge.save(path)
        self.travel_knowledge_path = target
        return {"result": "saved", "path": str(target), **self.travel_knowledge.query()["summary"]}

    def load_travel_knowledge(self, source: str | Path | dict) -> dict:
        incoming = (
            TravelKnowledge.from_dict(source)
            if isinstance(source, dict)
            else TravelKnowledge.load(source)
        )
        merged = self.travel_knowledge.merge(incoming)
        if self.travel_knowledge.path is not None:
            self.travel_knowledge.save()
        return {"result": "loaded", **merged}

    def _travel_capture_road_visibility(self) -> None:
        nearby = getattr(self, "nearby_roads", None)
        if not callable(nearby) or self.map_id is None or self.position is None:
            return
        try:
            roads = nearby(60.0)
        except Exception:
            return
        if isinstance(roads, dict) and roads.get("available"):
            self._travel_on_road_visibility(roads)

    def _travel_on_road_visibility(self, roads: dict) -> None:
        map_id = roads.get("map")
        if map_id is None:
            return
        for segment in roads.get("segments") or []:
            segment_id = segment.get("id")
            points = segment.get("points") or []
            if segment_id is None or len(points) < 2:
                continue
            start = travel_endpoint(
                kind="road_point",
                map_id=map_id,
                position=points[0],
                segment=int(segment_id),
            )
            end = travel_endpoint(
                kind="road_point",
                map_id=map_id,
                position=points[-1],
                segment=int(segment_id),
            )
            self._travel_record(
                f"road:segment:{map_id}:{segment_id}",
                mode="road",
                source_endpoint=start,
                destination_endpoint=end,
                source="road_visibility",
                event="road_observed",
                details={
                    "segment": segment_id,
                    "length": segment.get("length"),
                },
                directionality="bidirectional",
                schedules={"length_yards": segment.get("length")},
                confidence=1.0,
            )
        for junction in roads.get("junctions") or []:
            if junction.get("id") is None:
                continue
            self._travel_record_place(
                f"road:junction:{map_id}:{junction['id']}",
                kind="road_junction",
                name=None,
                map_id=map_id,
                position={"x": junction.get("x"), "y": junction.get("y"), "z": 0.0},
                source="road_visibility",
                event="road_observed",
                details={"degree": junction.get("degree"), "bearings": junction.get("bearings")},
            )

    def _travel_on_road_outcome(
        self,
        *,
        action: str,
        result: str,
        map_id: int,
        start: dict,
        end: dict,
        road_distance: float,
        segments: int,
        **details: Any,
    ) -> None:
        if result not in {"arrived", "partial"} or road_distance <= 0.0:
            return
        start_x, start_y = round(float(start["x"])), round(float(start["y"]))
        end_x, end_y = round(float(end["x"])), round(float(end["y"]))
        self._travel_record(
            f"road:traversed:{map_id}:{start_x}:{start_y}->{end_x}:{end_y}",
            mode="road",
            source_endpoint=travel_endpoint(kind="road_point", map_id=map_id, position=start),
            destination_endpoint=travel_endpoint(kind="road_point", map_id=map_id, position=end),
            source="road_following",
            event="road_finished",
            details={
                "action": action,
                "result": result,
                "road_distance": round(float(road_distance), 1),
                "segments": int(segments),
                **details,
            },
            directionality="bidirectional",
            schedules={"length_yards": round(float(road_distance), 1)},
            confidence=1.0,
            verified=True,
            outcome=result,
        )

    def _travel_on_gameobject_template(self, entry: int, info: dict, name: str | None) -> None:
        if not name or info.get("type") != 5 or not sign_name_candidate(name):
            return
        for obj in self.objects.objects.values():
            if obj.kind != "gameobject" or obj.entry != entry or obj.position is None:
                continue
            parsed = parse_travel_clue(name)
            mode = parsed["modes"][0] if parsed["modes"] else "road"
            destination_name = parsed["destination_name"] or name
            if destination_name.casefold() == name.casefold() and mode == "road":
                destination_name = name
            source_endpoint = travel_endpoint(
                kind="position",
                map_id=self.map_id,
                position=self.position,
            )
            destination_endpoint = travel_endpoint(
                kind="service" if parsed["service_name"] == destination_name else "place",
                name=destination_name,
            )
            self._travel_record(
                f"{mode}:sign:{obj.guid}:{_slug(destination_name)}",
                mode=mode,
                source_endpoint=source_endpoint,
                destination_endpoint=destination_endpoint,
                source="world_sign",
                event="identified",
                details={
                    "guid": guid_text(obj.guid),
                    "entry": entry,
                    "name": name,
                    "sign_position": obj.position.rounded(),
                    "display_id": info.get("display_id"),
                },
                directionality="directed",
                service_name=parsed["service_name"],
                confidence=0.6,
            )

    def _travel_on_dialog(self, dialog: dict | None) -> None:
        if not dialog or dialog.get("kind") != "gossip":
            return
        guid = int(dialog.get("guid") or 0)
        npc = self.objects.get(guid) if guid else None
        npc_name = npc.name if npc is not None else None
        npc_endpoint = travel_endpoint(
            kind="npc",
            name=npc_name,
            map_id=self.map_id,
            position=npc.current_position() if npc is not None else self.position,
            guid=guid or None,
        )
        options = dialog.get("options") or []
        entries = []
        for option in options:
            entries.append(
                (
                    "npc_gossip_option",
                    option.get("message") or option.get("option_text"),
                    {"option_id": option.get("id")},
                )
            )
        if dialog.get("text"):
            entries.append(("npc_dialogue", dialog.get("text"), {"text_id": dialog.get("text_id")}))
        title_text_id = dialog.get("title_text_id")
        if title_text_id in getattr(self, "npc_texts", {}):
            for text in _npc_text_strings(self.npc_texts[title_text_id]):
                entries.append(("npc_dialogue", text, {"text_id": title_text_id}))
        self._travel_observe_npc_texts(
            guid, npc_name, npc_endpoint, entries, option_ids=bool(options)
        )

    def _travel_on_npc_text(self, text_id: int, texts: list[dict]) -> None:
        dialog = getattr(self, "dialog", None)
        if not dialog or dialog.get("kind") != "gossip":
            return
        if dialog.get("title_text_id") not in (None, text_id):
            return
        guid = int(dialog.get("guid") or 0)
        npc = self.objects.get(guid) if guid else None
        npc_name = npc.name if npc is not None else None
        npc_endpoint = travel_endpoint(
            kind="npc",
            name=npc_name,
            map_id=self.map_id,
            position=npc.current_position() if npc is not None else self.position,
            guid=guid or None,
        )
        entries = [
            ("npc_dialogue", text, {"text_id": text_id}) for text in _npc_text_strings(texts)
        ]
        self._travel_observe_npc_texts(guid, npc_name, npc_endpoint, entries)

    def _travel_observe_npc_texts(
        self,
        guid: int,
        npc_name: str | None,
        npc_endpoint: dict,
        entries: list[tuple[str, str | None, dict]],
        *,
        option_ids: bool = False,
    ) -> None:
        for source, raw_text, extra in entries:
            text = str(raw_text or "").replace("$B", " ").strip()
            parsed = parse_travel_clue(text)
            if not parsed["modes"]:
                continue
            for mode in parsed["modes"]:
                destination_name = parsed["destination_name"]
                destination_kind = "place"
                if not destination_name and parsed["service_name"]:
                    destination_name = parsed["service_name"]
                    destination_kind = "service"
                if not destination_name and parsed["landmarks"]:
                    destination_name = parsed["landmarks"][0]
                if not destination_name:
                    continue
                key_suffix = "service" if destination_kind == "service" else _slug(destination_name)
                self._travel_record(
                    f"{mode}:npc:{guid}:{key_suffix}",
                    mode=mode,
                    source_endpoint=npc_endpoint,
                    destination_endpoint=travel_endpoint(
                        kind=destination_kind, name=destination_name
                    ),
                    source=source,
                    event="dialog",
                    details={
                        "npc_guid": guid_text(guid) if guid else None,
                        "npc_name": npc_name,
                        "text": text[:500],
                        **extra,
                    },
                    directionality="directed",
                    costs={"money": parsed["cost"]} if parsed["cost"] is not None else None,
                    requirements=parsed["requirements"],
                    direction_hints=parsed["landmarks"],
                    service_name=parsed["service_name"],
                    confidence=0.65 if source == "npc_gossip_option" or option_ids else 0.7,
                )

    def _travel_on_readable_page(self, page: dict, source: dict | None = None) -> None:
        text = str(page.get("text") or "").replace("$B", " ").strip()
        parsed = parse_travel_clue(text)
        if not parsed["modes"]:
            return
        source = source or self.readable or {}
        origin = travel_endpoint(
            kind="readable",
            name=source.get("name"),
            map_id=self.map_id,
            position=self.position,
            guid=source.get("guid"),
        )
        for mode in parsed["modes"]:
            destination_name = parsed["destination_name"]
            destination_kind = "place"
            if not destination_name and parsed["service_name"]:
                destination_name = parsed["service_name"]
                destination_kind = "service"
            if not destination_name and parsed["landmarks"]:
                destination_name = parsed["landmarks"][0]
            if not destination_name:
                continue
            key_suffix = "service" if destination_kind == "service" else _slug(destination_name)
            self._travel_record(
                f"{mode}:readable:{source.get('guid') or page.get('page_id')}:{key_suffix}",
                mode=mode,
                source_endpoint=origin,
                destination_endpoint=travel_endpoint(kind=destination_kind, name=destination_name),
                source="readable_text",
                event="page_text",
                details={"page_id": page.get("page_id"), "text": text[:500]},
                directionality="directed",
                costs={"money": parsed["cost"]} if parsed["cost"] is not None else None,
                requirements=parsed["requirements"],
                direction_hints=parsed["landmarks"],
                service_name=parsed["service_name"],
                confidence=0.65,
            )

    def _travel_on_player_bound(self, home: dict | None) -> None:
        if not home or not home.get("position") or home.get("map_id") is None:
            return
        area = str(home.get("area") or "bound_home").replace("_", " ")
        area_id = home.get("area_id")
        map_id = int(home["map_id"])
        position = home["position"]
        place_id = f"area:{map_id}:{area_id or _slug(area)}"
        self._travel_record_place(
            place_id,
            kind="settlement",
            name=area.title(),
            map_id=map_id,
            position=position,
            source="player_bound",
            event="player_bound",
            details={"binder": home.get("binder"), "area": home.get("area")},
            area_id=area_id,
            confidence=1.0,
        )
        for connection, event_kind in self.travel_knowledge.resolve_named_endpoint(
            area,
            map_id=map_id,
            position=position,
            event="player_bound",
            source="bound_place",
            details={"area": home.get("area"), "area_id": area_id},
        ):
            self.journal.record(event_kind, connection=connection, resolved_place=place_id)

    def _travel_on_item_use(self, item_entry: int, spell: int) -> None:
        self._travel_pending_item = {
            "item_entry": int(item_entry),
            "spell": int(spell),
            "at": time.monotonic(),
        }

    def _travel_on_teleport(
        self,
        from_map: int | None,
        from_position: dict | None,
        to_map: int | None,
        to_position: dict | None,
    ) -> None:
        if from_map is None or from_position is None or to_map is None or to_position is None:
            return
        if self._transport is not None or self._travel_active_action in {"portal", "flight"}:
            self._travel_pending_item = None
            return
        home = self.home or {}
        home_position = _rounded_position(home.get("position"))
        if home.get("map_id") != to_map or _position_distance(home_position, to_position) > 5.0:
            return
        pending = self._travel_pending_item
        if pending is not None and time.monotonic() - pending["at"] > 30.0:
            pending = None
        requirements: dict[str, Any] = {"home_bound": True}
        schedules: dict[str, Any] = {}
        if pending is not None:
            requirements["item_entry"] = pending["item_entry"]
            requirements["spell"] = pending["spell"]
            schedules["cast_seconds_observed"] = round(time.monotonic() - pending["at"], 2)
        destination = travel_endpoint(
            kind="home",
            name=str(home.get("area") or "bound home").replace("_", " ").title(),
            map_id=to_map,
            position=to_position,
            area_id=home.get("area_id"),
            binder=home.get("binder"),
        )
        connection_id = (
            f"personal_teleport:home:{to_map}:{round(to_position['x'])}:{round(to_position['y'])}"
        )
        self._travel_record(
            connection_id,
            mode="personal_teleport",
            source_endpoint=travel_endpoint(
                kind="position", map_id=from_map, position=from_position
            ),
            destination_endpoint=destination,
            source="character_teleport",
            event="teleported",
            details={
                "from_map": from_map,
                "from_position": from_position,
                "to_map": to_map,
                "to_position": to_position,
                "matched_bound_home": True,
                "item_entry": pending["item_entry"] if pending else None,
                "spell": pending["spell"] if pending else None,
            },
            directionality="directed",
            schedules=schedules,
            requirements=requirements,
            confidence=1.0,
            verified=True,
            outcome="arrived",
        )
        self._travel_pending_item = None

    def _travel_on_flight_map(self, screen: dict) -> None:
        current_node = int(screen.get("current_node") or 0)
        known_by_node = {
            int(node["node"]): node for node in screen.get("known_nodes", []) if node.get("node")
        }
        for node in known_by_node.values():
            if not node.get("name") or not node.get("position"):
                continue
            self._travel_record_place(
                f"flight:node:{node['node']}",
                kind="flight_node",
                name=node["name"],
                map_id=node.get("map_id"),
                position=node.get("position"),
                source="flight_map",
                event="flight_map",
                details={"node": node["node"], "flightmaster": screen.get("flightmaster")},
                confidence=0.95,
            )
        current = known_by_node.get(current_node, {})
        source_endpoint = travel_endpoint(
            kind="flight_node",
            name=current.get("name"),
            map_id=current.get("map_id"),
            position=current.get("position"),
            node=current_node,
            guid=screen.get("flightmaster"),
        )
        for destination in screen.get("destinations", []):
            node = int(destination.get("node") or 0)
            if not node:
                continue
            self._travel_record(
                f"flight:{current_node}->{node}",
                mode="flight",
                source_endpoint=source_endpoint,
                destination_endpoint=travel_endpoint(
                    kind="flight_node",
                    name=destination.get("name"),
                    map_id=destination.get("map_id"),
                    position=destination.get("position"),
                    node=node,
                ),
                source="flight_map",
                event="flight_map",
                details={
                    "flightmaster": screen.get("flightmaster"),
                    "from_node": current_node,
                    "to_node": node,
                    "path": destination.get("path"),
                    "cost": destination.get("cost"),
                    "estimated_seconds": destination.get("estimated_seconds"),
                },
                directionality="directed",
                costs={"money": destination.get("cost")},
                schedules={"estimated_seconds": destination.get("estimated_seconds")},
                confidence=0.95,
            )

    def _travel_on_flight_result(self, result: dict) -> None:
        source_node = int(result.get("from_node") or 0)
        destination_node = int(result.get("to_node") or 0)
        if not source_node or not destination_node:
            return
        started = self.journal.query(["flight_started"])
        arrived = self.journal.query(["flight_arrived"])
        elapsed = None
        if started and arrived:
            elapsed = round(max(0.0, float(arrived[-1]["t"]) - float(started[-1]["t"])), 2)
        self._travel_record(
            f"flight:{source_node}->{destination_node}",
            mode="flight",
            source_endpoint=None,
            destination_endpoint=travel_endpoint(
                kind="flight_node",
                map_id=result.get(
                    "map_id",
                    result.get("position", {}).get("map") if result.get("position") else None,
                ),
                position=result.get("position"),
                node=destination_node,
            ),
            source="flight_outcome",
            event="flight_arrived",
            details={
                "flightmaster": result.get("flightmaster"),
                "from_node": source_node,
                "to_node": destination_node,
                "cost": result.get("cost"),
                "money_spent": result.get("money_spent"),
            },
            directionality="directed",
            costs={"money": result.get("cost")},
            schedules={"observed_seconds": elapsed} if elapsed is not None else None,
            confidence=1.0,
            verified=True,
            outcome="arrived",
        )

    def _travel_on_flight_failed(
        self,
        flightmaster: int,
        source_node: int,
        destination_node: int,
        reason: str,
    ) -> None:
        self._travel_record(
            f"flight:{source_node}->{destination_node}",
            mode="flight",
            source_endpoint=travel_endpoint(kind="flight_node", node=source_node),
            destination_endpoint=travel_endpoint(kind="flight_node", node=destination_node),
            source="flight_outcome",
            event="flight_failed",
            details={
                "flightmaster": guid_text(flightmaster),
                "from_node": source_node,
                "to_node": destination_node,
                "reason": reason,
            },
            directionality="directed",
            requirements={"failure_reason": reason},
            confidence=0.9,
            outcome="failed",
            outcome_reason=reason,
        )

    def _travel_on_transport_observed(self, payload: dict) -> None:
        if not payload.get("stopped"):
            return
        transport_type = str(payload.get("transport_type") or "")
        name = str(payload.get("name") or "")
        lowered = name.casefold()
        if transport_type == "elevator" or "tram" in lowered or "subway" in lowered:
            mode = "tram"
        elif "zeppelin" in lowered:
            mode = "zeppelin"
        else:
            mode = "boat"
        entry = int(payload.get("entry") or 0)
        origin = payload.get("transport_position") or payload.get("position")
        map_id = payload.get("map_id")
        if not entry or not origin or map_id is None:
            return
        source_endpoint = travel_endpoint(
            kind="transport_dock",
            name=f"{name or mode} dock",
            map_id=map_id,
            position=origin,
            transport_entry=entry,
            node=payload.get("node_index"),
        )
        connection_id = (
            f"{mode}:{entry}:{map_id}:{round(float(origin['x']))}:{round(float(origin['y']))}"
        )
        service_name = payload.get("service_name") or name or None
        self._travel_record(
            connection_id,
            mode=mode,
            source_endpoint=source_endpoint,
            destination_endpoint=None,
            source="transport_observation",
            event="transport_observed",
            details={
                "transport": payload.get("transport"),
                "entry": entry,
                "name": name,
                "map_id": map_id,
                "node_index": payload.get("node_index"),
                "period_ms": payload.get("period_ms"),
            },
            schedules={
                "period_ms": payload.get("period_ms"),
                "stopped": True,
                "node_index": payload.get("node_index"),
            },
            requirements={"boarding": "stopped_dock"},
            service_name=service_name,
            confidence=0.85,
        )
        if payload.get("transport"):
            self._travel_record_place(
                f"transport:dock:{mode}:{entry}:{map_id}:{round(float(origin['x']))}:{round(float(origin['y']))}",
                kind="transport_dock",
                name=name or None,
                map_id=map_id,
                position=origin,
                source="transport_observation",
                event="transport_observed",
                details={"entry": entry, "period_ms": payload.get("period_ms")},
                confidence=0.9,
            )

    def _travel_on_transport_departed(self, ride: dict, state: dict, schedule: Any) -> str | None:
        state = _transport_state_snapshot(state)
        next_stop = schedule.next_stop(state["phase_ms"])
        if not next_stop:
            return None
        entry = int(ride["entry"])
        name = str(ride.get("name") or "")
        lowered = name.casefold()
        if "subway" in lowered or "tram" in lowered:
            mode = "tram"
        elif "zeppelin" in lowered:
            mode = "zeppelin"
        else:
            mode = "boat"
        source_position = state["position"]
        departure_stop = next(
            (
                stop
                for stop in getattr(schedule, "stops", ())
                if stop.node_index == ride.get("last_stop_node")
            ),
            None,
        )
        if departure_stop is not None:
            origin = travel_endpoint(
                kind="transport_dock",
                name=f"{name or mode} departure dock",
                map_id=departure_stop.map_id,
                position={
                    "x": departure_stop.x,
                    "y": departure_stop.y,
                    "z": departure_stop.z,
                },
                transport_entry=entry,
                node=departure_stop.node_index,
            )
        else:
            origin = travel_endpoint(
                kind="transport_dock",
                name=f"{name or mode} departure dock",
                map_id=state["map_id"],
                position=source_position,
                transport_entry=entry,
                node=state["node_index"],
            )
        destination_map = next_stop["map_id"]
        destination = travel_endpoint(
            kind="transport_dock",
            map_id=destination_map,
            position=next_stop["position"],
            transport_entry=entry,
            node=next_stop["node_index"],
        )
        origin_map = int(origin["map_id"])
        origin_pos = origin["position"]
        hint = self.travel_knowledge.named_destination_hint(
            mode,
            map_id=origin_map,
            source_position=origin_pos,
        )
        if hint:
            destination = _merge_endpoint(destination, travel_endpoint(kind="place", name=hint))
        origin_x = round(float(origin_pos["x"]))
        origin_y = round(float(origin_pos["y"]))
        connection_id = f"{mode}:{entry}:{origin_map}:{origin_x}:{origin_y}"
        self._travel_record(
            connection_id,
            mode=mode,
            source_endpoint=origin,
            destination_endpoint=destination,
            source="transport_departure",
            event="transport_departed",
            details={
                "transport": guid_text(int(ride["guid"])),
                "entry": entry,
                "name": name,
                "from_map": origin_map,
                "to_map": destination_map,
                "from_node": origin.get("node"),
                "next_node": next_stop.get("node_index"),
                "period_ms": schedule.period_ms,
            },
            directionality="directed",
            schedules={
                "period_ms": schedule.period_ms,
                "next_arrive_ms": next_stop.get("arrive_ms"),
                "wait_ms": next_stop.get("wait_ms"),
            },
            requirements={"boarding": "stopped_dock"},
            service_name=name or None,
            confidence=0.95,
        )
        return connection_id

    def _travel_on_transport_stopped(
        self,
        connection_id: str | None,
        ride: dict,
        state: dict,
        elapsed_seconds: float | None,
    ) -> None:
        if not connection_id:
            return
        state = _transport_state_snapshot(state)
        position = state["position"]
        self._travel_record(
            connection_id,
            mode=self.travel_knowledge.connections.get(connection_id, {}).get("mode", "boat"),
            source_endpoint=None,
            destination_endpoint=travel_endpoint(
                kind="transport_dock",
                map_id=state["map_id"],
                position=position,
                transport_entry=int(ride["entry"]),
                node=state["node_index"],
            ),
            source="transport_arrival",
            event="transport_stopped",
            details={
                "transport": guid_text(int(ride["guid"])),
                "entry": int(ride["entry"]),
                "map_id": state["map_id"],
                "node_index": state["node_index"],
            },
            schedules={"observed_seconds": round(elapsed_seconds, 2)}
            if elapsed_seconds is not None
            else None,
            confidence=1.0,
            verified=True,
            outcome="arrived",
        )

    def _travel_on_nearby_area_triggers(self, triggers: list[dict]) -> None:
        for trigger in triggers:
            trigger_id = int(trigger.get("trigger") or 0)
            if not trigger_id or trigger.get("map_id") is None:
                continue
            self._travel_record(
                f"portal:{trigger_id}",
                mode="portal",
                source_endpoint=travel_endpoint(
                    kind="area_trigger",
                    map_id=trigger.get("map_id"),
                    position=trigger.get("position"),
                    trigger=trigger_id,
                ),
                destination_endpoint=None,
                source="area_trigger_geometry",
                event="portal_nearby",
                details={
                    "trigger": trigger_id,
                    "map_id": trigger.get("map_id"),
                    "inside": trigger.get("inside"),
                    "shape": trigger.get("shape"),
                },
                directionality="directed",
                requirements={"enter_volume": True},
                confidence=0.75,
            )

    def _travel_on_portal_result(
        self,
        trigger_id: int,
        *,
        result: dict,
        denied: bool = False,
    ) -> None:
        from_map = result.get("from_map")
        from_position = result.get("from_position") or self.position
        if denied:
            message = str(result.get("message") or "")
            parsed = parse_travel_clue(message)
            self._travel_record(
                f"portal:{trigger_id}",
                mode="portal",
                source_endpoint=travel_endpoint(
                    kind="area_trigger",
                    map_id=from_map,
                    position=from_position,
                    trigger=trigger_id,
                ),
                destination_endpoint=None,
                source="area_trigger_denial",
                event="area_trigger_denied",
                details={"trigger": trigger_id, "message": message},
                directionality="directed",
                requirements=parsed["requirements"] | {"server_message": message},
                confidence=0.9,
                outcome="denied",
                outcome_reason=result.get("reason"),
            )
            return
        to_map = result.get("to_map")
        to_position = result.get("position")
        self._travel_record(
            f"portal:{trigger_id}",
            mode="portal",
            source_endpoint=travel_endpoint(
                kind="area_trigger",
                map_id=from_map,
                position=from_position,
                trigger=trigger_id,
            ),
            destination_endpoint=travel_endpoint(
                kind="portal_destination", map_id=to_map, position=to_position
            ),
            source="area_trigger_outcome",
            event="portal_traversed",
            details={
                "trigger": trigger_id,
                "from_map": from_map,
                "to_map": to_map,
                "from_position": from_position,
                "to_position": to_position,
            },
            directionality="directed",
            confidence=1.0,
            verified=True,
            outcome="traversed",
        )

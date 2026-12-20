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
import heapq
import json
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wowswarm.client.gameplay import guid_text
from wowswarm.client.objects import UNIT_NPC_FLAG_FLIGHTMASTER, F, Position
from wowswarm.dashboard.areas import AreaLookup

TRAVEL_GRAPH_VERSION = 1
TRAVEL_MODES = (
    "road",
    "overland",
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


def _name_aliases(value: str | None) -> set[str]:
    normalized = _normalize_name(value).strip(" .,;:!?")
    if not normalized:
        return set()
    aliases = {normalized}
    if normalized.startswith("the "):
        aliases.add(normalized[4:])
    for part in normalized.split(","):
        part = part.strip()
        if part:
            aliases.add(part)
            if part.startswith("the "):
                aliases.add(part[4:])
    return aliases


def _names_match(candidate: str | None, wanted: str | None) -> bool:
    left = _name_aliases(candidate)
    right = _name_aliases(wanted)
    return bool(left and right and left & right)


def _endpoint_is_full(endpoint: dict | None) -> bool:
    return bool(
        endpoint and endpoint.get("map_id") is not None and endpoint.get("position") is not None
    )


def _travel_area_lookup(data_dir: str | Path | None) -> AreaLookup | None:
    if not data_dir:
        return None
    root = Path(data_dir).expanduser()
    for candidate in (
        root / "mangosd" / "extracted-data",
        root / "extracted-data",
        root,
    ):
        if (candidate / "5875" / "dbc" / "AreaTable.dbc").is_file():
            return AreaLookup(candidate)
    return None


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
    taxi_nodes: dict[int, dict] = field(default_factory=dict)
    path: Path | None = None
    _evidence_ids: dict[str, set[str]] = field(default_factory=dict, repr=False)
    _place_evidence_ids: dict[str, set[str]] = field(default_factory=dict, repr=False)
    _taxi_evidence_ids: dict[int, set[str]] = field(default_factory=dict, repr=False)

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
        for node_id, node in self.taxi_nodes.items():
            self._taxi_evidence_ids[int(node_id)] = {
                str(item.get("id") or _evidence_id(item)) for item in node.get("evidence", [])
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

    def observe_taxi_nodes(
        self,
        known_nodes: list[dict],
        *,
        current_node: int | None,
        source: str,
        event: str,
        details: dict | None = None,
        now: float | None = None,
    ) -> list[int]:
        """Record only taxi nodes actually reported as known by the server."""
        observed_at = _timestamp(now)
        evidence = {
            "event": event,
            "source": source,
            "observed_at": observed_at,
            "details": copy.deepcopy(details or {}),
        }
        evidence["id"] = _evidence_id(evidence)
        known_ids = []
        for raw in known_nodes:
            node_id = int(raw.get("node") or 0)
            if not node_id:
                continue
            known_ids.append(node_id)
            current = copy.deepcopy(self.taxi_nodes.get(node_id))
            if current is None:
                current = {
                    "node": node_id,
                    "known": True,
                    "name": raw.get("name") or None,
                    "map_id": raw.get("map_id"),
                    "position": _rounded_position(raw.get("position")),
                    "sources": [],
                    "evidence": [],
                    "first_seen_at": observed_at,
                    "last_seen_at": observed_at,
                }
            if raw.get("name") and not current.get("name"):
                current["name"] = raw["name"]
            if raw.get("map_id") is not None:
                current["map_id"] = int(raw["map_id"])
            if raw.get("position") is not None:
                current["position"] = _rounded_position(raw["position"])
            if source not in current["sources"]:
                current["sources"].append(source)
            seen = self._taxi_evidence_ids.setdefault(node_id, set())
            if evidence["id"] not in seen:
                seen.add(evidence["id"])
                current["evidence"].append(copy.deepcopy(evidence))
            current["last_seen_at"] = max(float(current["last_seen_at"]), observed_at)
            current["current"] = node_id == int(current_node or 0)
            self.taxi_nodes[node_id] = current
        if self.path is not None and known_ids:
            self.save()
        return sorted(set(known_ids))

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
        updated = []
        for connection_id, connection in list(self.connections.items()):
            destination = connection.get("destination")
            if not destination or not _names_match(destination.get("name"), name):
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
        taxi = [copy.deepcopy(self.taxi_nodes[node_id]) for node_id in sorted(self.taxi_nodes)]
        return {
            "version": TRAVEL_GRAPH_VERSION,
            "connections": copy.deepcopy(rows),
            "places": copy.deepcopy(places),
            "taxi": {"known_node_ids": sorted(self.taxi_nodes), "nodes": taxi},
            "summary": {
                "connections": len(rows),
                "places": len(places),
                "known_taxi_nodes": len(taxi),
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
        for node_id, node in other.taxi_nodes.items():
            current = copy.deepcopy(self.taxi_nodes.get(node_id))
            if current is None:
                self.taxi_nodes[node_id] = copy.deepcopy(node)
                self._taxi_evidence_ids[node_id] = {
                    str(item.get("id") or _evidence_id(item)) for item in node.get("evidence", [])
                }
                updated += 1
                continue
            seen = self._taxi_evidence_ids.setdefault(node_id, set())
            for evidence in node.get("evidence", []):
                evidence_id = str(evidence.get("id") or _evidence_id(evidence))
                if evidence_id not in seen:
                    seen.add(evidence_id)
                    current["evidence"].append(copy.deepcopy(evidence))
                    updated += 1
            for source_name in node.get("sources", []):
                if source_name not in current["sources"]:
                    current["sources"].append(source_name)
            current["first_seen_at"] = min(
                float(current["first_seen_at"]), float(node["first_seen_at"])
            )
            current["last_seen_at"] = max(
                float(current["last_seen_at"]), float(node["last_seen_at"])
            )
            for key in ("name", "map_id", "position"):
                if current.get(key) is None and node.get(key) is not None:
                    current[key] = copy.deepcopy(node[key])
            self.taxi_nodes[node_id] = current
        return {
            "merged_connections": updated,
            "connections": len(self.connections),
            "taxi_nodes": len(self.taxi_nodes),
        }

    def to_dict(self) -> dict:
        return {
            "version": TRAVEL_GRAPH_VERSION,
            "connections": [
                copy.deepcopy(self.connections[key]) for key in sorted(self.connections)
            ],
            "places": [copy.deepcopy(self.places[key]) for key in sorted(self.places)],
            "taxi_nodes": [copy.deepcopy(self.taxi_nodes[key]) for key in sorted(self.taxi_nodes)],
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
        taxi_nodes = {}
        raw_taxi_nodes = data.get("taxi_nodes") or []
        if isinstance(raw_taxi_nodes, list):
            for item in raw_taxi_nodes:
                if isinstance(item, dict) and item.get("node"):
                    taxi_nodes[int(item["node"])] = copy.deepcopy(item)
        elif isinstance(raw_taxi_nodes, dict):
            taxi_nodes = {int(key): copy.deepcopy(value) for key, value in raw_taxi_nodes.items()}
        return cls(
            connections=connections,
            places=places,
            taxi_nodes=taxi_nodes,
            path=Path(path) if path else None,
        )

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
        self._travel_gossip_pending: dict | None = None
        self.area_lookup = _travel_area_lookup(getattr(self.settings, "data_dir", None))
        self._travel_area_anchor: dict | None = None
        self._travel_area_previous: dict | None = None

    def _reset_travel_runtime_context(self) -> None:
        self._travel_pending_item = None
        self._travel_active_action = None
        self._travel_gossip_pending = None
        self._travel_reset_area_tracking()

    def _travel_reset_area_tracking(self) -> None:
        self._travel_area_anchor = None
        self._travel_area_previous = None

    def _travel_terrain_area(self, map_id: int | None, position: Any) -> dict | None:
        lookup = getattr(self, "area_lookup", None)
        if lookup is None or map_id is None or position is None:
            return None
        if isinstance(position, Position):
            point = {"x": position.x, "y": position.y, "z": position.z}
        elif isinstance(position, dict):
            point = position
        else:
            return None
        if point.get("x") is None or point.get("y") is None:
            return None
        flag = lookup.flag(int(map_id), float(point["x"]), float(point["y"]))
        area = lookup.by_flag.get((int(map_id), flag)) if flag is not None else None
        if area is None:
            return None
        zone = lookup.zone_of(area)
        return {
            "area_id": area.id,
            "area_name": area.name,
            "zone_id": zone.id if zone is not None else area.id,
            "zone_name": zone.name if zone is not None else area.name,
            "map_id": int(map_id),
            "position": _rounded_position(point),
        }

    def _travel_track_position(self) -> None:
        """Keep the last terrain area and its boundary position for overland edges."""
        current = self._travel_terrain_area(
            getattr(self, "map_id", None), getattr(self, "position", None)
        )
        if current is None:
            return
        anchor = self._travel_area_anchor
        if anchor is None:
            self._travel_area_anchor = current
            return
        if anchor["map_id"] != current["map_id"] or anchor["area_id"] != current["area_id"]:
            self._travel_area_previous = anchor
            self._travel_area_anchor = current
        else:
            self._travel_area_anchor = current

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

    def current_location(self) -> dict | None:
        """Resolve the current zone and subzone from local terrain area data."""
        lookup = getattr(self, "area_lookup", None)
        if lookup is None or self.map_id is None or self.position is None:
            return None
        return lookup.locate(self.map_id, self.position.rounded())

    def taxi_knowledge(self) -> dict:
        return copy.deepcopy(self.travel_knowledge.query()["taxi"])

    def _travel_ground_steps(
        self,
        *,
        origin_map: int,
        origin_position: dict,
        destination: dict,
        name: str | None = None,
    ) -> list[list[dict]]:
        """Build executable ground routes, preferring prebaked roads over open terrain."""
        if destination.get("map_id") != origin_map or destination.get("position") is None:
            return []
        target = destination["position"]
        origin = origin_position
        if _position_distance(origin, target) <= 2.0:
            return [[]]
        routes: list[list[dict]] = []
        road_book = getattr(self, "road_book", None)
        route = None
        if road_book is not None:
            route = road_book.route(
                origin_map,
                float(origin["x"]),
                float(origin["y"]),
                float(target["x"]),
                float(target["y"]),
            )
        if route is not None and route.get("found"):
            distance = float(route["distance"])
            routes.append(
                [
                    {
                        "mode": "road",
                        "map_id": origin_map,
                        "name": name,
                        "destination": copy.deepcopy(destination),
                        "distance": round(distance, 2),
                        "estimated_seconds": round(distance / 7.0, 1),
                        "cost": 0,
                    }
                ]
            )
        elif route is not None and road_book is not None:
            nearby = road_book.nearby(
                origin_map,
                float(origin["x"]),
                float(origin["y"]),
                600.0,
            )
            nearest = nearby.get("nearest") if isinstance(nearby, dict) else None
            if nearest is not None:
                road_route = road_book.route(
                    origin_map,
                    float(nearest["x"]),
                    float(nearest["y"]),
                    float(target["x"]),
                    float(target["y"]),
                )
                if road_route.get("found"):
                    access_distance = float(nearby.get("distance") or 0.0)
                    road_entry = {
                        "kind": "road_point",
                        "name": None,
                        "map_id": origin_map,
                        "position": {
                            "x": round(float(nearest["x"]), 2),
                            "y": round(float(nearest["y"]), 2),
                            "z": None,
                        },
                        "known": "position",
                    }
                    road_distance = float(road_route["distance"])
                    routes.append(
                        [
                            {
                                "mode": "overland",
                                "map_id": origin_map,
                                "name": "road access",
                                "destination": road_entry,
                                "distance": round(access_distance, 2),
                                "estimated_seconds": round(access_distance / 7.0, 1),
                                "cost": 0,
                            },
                            {
                                "mode": "road",
                                "map_id": origin_map,
                                "name": name,
                                "destination": copy.deepcopy(destination),
                                "distance": round(road_distance, 2),
                                "estimated_seconds": round(road_distance / 7.0, 1),
                                "cost": 0,
                            },
                        ]
                    )
        if getattr(self, "navigator", None) is not None and not routes:
            distance = _position_distance(origin, target)
            routes.append(
                [
                    {
                        "mode": "overland",
                        "map_id": origin_map,
                        "name": name,
                        "destination": copy.deepcopy(destination),
                        "distance": round(distance, 2),
                        "estimated_seconds": round(distance / 7.0, 1),
                        "cost": 0,
                    }
                ]
            )
        routes.sort(
            key=lambda steps: (
                round(sum(float(step.get("estimated_seconds") or 0.0) for step in steps), 1),
                0 if any(step["mode"] == "road" for step in steps) else 1,
            )
        )
        return routes

    def _travel_destination_matches(self, query: str) -> tuple[list[dict], list[dict]]:
        places = [
            place
            for place in self.travel_knowledge.places.values()
            if _names_match(place.get("name"), query)
        ]
        connections = [
            connection
            for connection in self.travel_knowledge.connections.values()
            if _names_match((connection.get("destination") or {}).get("name"), query)
        ]
        return places, connections

    def _travel_access_to(
        self,
        endpoint: dict,
        *,
        origin_map: int,
        origin_position: dict,
    ) -> list[list[dict]]:
        if not _endpoint_is_full(endpoint):
            return []
        if endpoint["map_id"] != origin_map:
            return []
        if _position_distance(endpoint["position"], origin_position) <= 15.0:
            return [[]]
        return self._travel_ground_steps(
            origin_map=origin_map,
            origin_position=origin_position,
            destination=endpoint,
            name=endpoint.get("name"),
        )

    def _travel_transfer_seconds(self, connection: dict) -> float:
        mode = connection.get("mode")
        schedules = connection.get("schedules") or {}
        if mode == "flight":
            return float(schedules.get("estimated_seconds") or 0.0)
        if mode in {"boat", "zeppelin", "tram"}:
            period = float(schedules.get("period_ms") or 0.0) / 1000.0
            observed = schedules.get("observed_seconds")
            if observed is not None:
                # Scheduled transports also require waiting for the next vehicle.
                return float(observed) + period * 0.5
            estimated = schedules.get("estimated_seconds")
            if estimated is not None:
                return float(estimated) + period * 0.5
            return period or 0.0
        if mode == "personal_teleport":
            return float(schedules.get("cast_seconds_observed") or 0.0)
        return 0.0

    def _travel_transfer_step(self, connection: dict, *, known_taxi: set[int]) -> dict | None:
        mode = connection.get("mode")
        if mode not in {"flight", "boat", "zeppelin", "tram", "portal", "personal_teleport"}:
            return None
        if connection.get("status") == "blocked":
            return None
        source = connection.get("source") or {}
        destination = connection.get("destination") or {}
        if not _endpoint_is_full(source) or not _endpoint_is_full(destination):
            return None
        if mode == "flight":
            source_node = int(source.get("node") or 0)
            destination_node = int(destination.get("node") or 0)
            if (
                not source_node
                or not destination_node
                or source_node not in known_taxi
                or destination_node not in known_taxi
            ):
                return None
        transport_entry = source.get("transport_entry") or next(
            (
                evidence.get("details", {}).get("entry")
                for evidence in reversed(connection.get("evidence", []))
                if evidence.get("details", {}).get("entry")
            ),
            None,
        )
        if mode in {"boat", "zeppelin", "tram"} and (
            not transport_entry
            or source.get("kind") != "transport_dock"
            or destination.get("kind") != "transport_dock"
        ):
            return None
        return {
            "mode": mode,
            "connection_id": connection["id"],
            "source": copy.deepcopy(source),
            "destination": copy.deepcopy(destination),
            "from_node": source.get("node"),
            "to_node": destination.get("node"),
            "cost": int((connection.get("costs") or {}).get("money") or 0),
            "estimated_seconds": round(self._travel_transfer_seconds(connection), 1),
            "service_name": connection.get("service_name"),
            "requirements": copy.deepcopy(connection.get("requirements") or {}),
            "flightmaster": next(
                (
                    evidence.get("details", {}).get("flightmaster")
                    for evidence in reversed(connection.get("evidence", []))
                    if evidence.get("details", {}).get("flightmaster")
                ),
                None,
            ),
            "transport_entry": transport_entry,
            "trigger": source.get("trigger"),
        }

    def _travel_near_flightmaster(self, endpoint: dict, position: dict) -> bool:
        if endpoint.get("kind") != "flight_node" or not endpoint.get("guid"):
            return False
        raw = endpoint["guid"]
        try:
            guid = (
                int(raw, 16) if isinstance(raw, str) and raw.lower().startswith("0x") else int(raw)
            )
        except (TypeError, ValueError):
            return False
        obj = self.objects.get(guid)
        return bool(
            obj is not None
            and obj.current_position() is not None
            and _position_distance(obj.current_position().rounded(), position) <= 15.0
        )

    def _travel_best_ground(
        self,
        *,
        origin_map: int,
        origin_position: dict,
        destination: dict,
        name: str | None = None,
    ) -> list[dict] | None:
        if destination.get("map_id") != origin_map or destination.get("position") is None:
            return None
        if _position_distance(origin_position, destination["position"]) <= 15.0:
            return []
        options = self._travel_ground_steps(
            origin_map=origin_map,
            origin_position=origin_position,
            destination=destination,
            name=name,
        )
        if not options:
            return None
        return min(
            options,
            key=lambda steps: sum(float(step.get("estimated_seconds") or 0.0) for step in steps),
        )

    @staticmethod
    def _travel_route_mode(steps: list[dict]) -> str:
        modes = [step["mode"] for step in steps if step["mode"] not in {"road", "overland"}]
        non_portal = [mode for mode in modes if mode != "portal"]
        if not modes:
            return "road" if any(step["mode"] == "road" for step in steps) else "overland"
        if non_portal and len(set(non_portal)) == 1:
            return non_portal[0]
        if len(set(modes)) == 1:
            return modes[0]
        return "mixed"

    def _travel_composed_route(
        self,
        *,
        origin_map: int,
        origin_position: dict,
        targets: list[dict],
        known_taxi: set[int],
        policy: str,
    ) -> dict | None:
        """Find the best route through any number of discovered transfer edges."""
        transfers = [
            step
            for connection in self.travel_knowledge.connections.values()
            if (step := self._travel_transfer_step(connection, known_taxi=known_taxi))
        ]
        if not transfers:
            return None

        def score(cost: int, seconds: float) -> tuple[float, float]:
            return (cost, seconds) if policy == "cheapest" else (seconds, cost)

        def state_key(map_id: int, position: dict) -> tuple[int, int, int]:
            return (
                int(map_id),
                round(float(position["x"]) * 10),
                round(float(position["y"]) * 10),
            )

        start_key = state_key(origin_map, origin_position)
        queue: list[
            tuple[
                tuple[float, float],
                int,
                tuple[int, int, int],
                int,
                dict,
                list[dict],
                int,
                float,
                set[int],
            ]
        ] = []
        sequence = 0
        best: dict[tuple[int, int, int], tuple[float, float]] = {start_key: score(0, 0.0)}
        heapq.heappush(
            queue,
            (
                score(0, 0.0),
                sequence,
                start_key,
                origin_map,
                copy.deepcopy(origin_position),
                [],
                0,
                0.0,
                set(),
            ),
        )
        goal: dict | None = None
        goal_score: tuple[float, float] | None = None

        while queue:
            current_score, _, key, map_id, position, steps, cost, seconds, used = heapq.heappop(
                queue
            )
            if current_score > best.get(key, (math.inf, math.inf)):
                continue
            if goal_score is not None and current_score >= goal_score:
                break

            for transfer in transfers:
                connection_id = transfer["connection_id"]
                source = transfer["source"]
                if source.get("map_id") != map_id:
                    continue
                ground = (
                    []
                    if self._travel_near_flightmaster(source, position)
                    else self._travel_best_ground(
                        origin_map=map_id,
                        origin_position=position,
                        destination=source,
                        name=source.get("name"),
                    )
                )
                if ground is None:
                    continue
                destination = transfer["destination"]
                new_steps = [*steps, *ground, copy.deepcopy(transfer)]
                ground_seconds = sum(float(step.get("estimated_seconds") or 0.0) for step in ground)
                new_cost = cost + int(transfer.get("cost") or 0)
                new_seconds = (
                    seconds + ground_seconds + float(transfer.get("estimated_seconds") or 0.0)
                )
                destination_key = state_key(destination["map_id"], destination["position"])
                new_score = score(new_cost, new_seconds)
                next_used = used | {connection_id}
                if new_score >= best.get(destination_key, (math.inf, math.inf)):
                    continue
                best[destination_key] = new_score
                sequence += 1
                heapq.heappush(
                    queue,
                    (
                        new_score,
                        sequence,
                        destination_key,
                        int(destination["map_id"]),
                        copy.deepcopy(destination["position"]),
                        new_steps,
                        new_cost,
                        new_seconds,
                        next_used,
                    ),
                )

            if not used:
                continue
            for target in targets:
                if target.get("map_id") != map_id:
                    continue
                ground = self._travel_best_ground(
                    origin_map=map_id,
                    origin_position=position,
                    destination=target,
                    name=target.get("name"),
                )
                if ground is None:
                    continue
                final_steps = [*steps, *ground]
                final_seconds = seconds + sum(
                    float(step.get("estimated_seconds") or 0.0) for step in ground
                )
                final_score = score(cost, final_seconds)
                if goal_score is None or final_score < goal_score:
                    goal_score = final_score
                    goal = {
                        "mode": self._travel_route_mode(final_steps),
                        "steps": final_steps,
                        "estimated_seconds": round(final_seconds, 1),
                        "cost": cost,
                        "target": copy.deepcopy(target),
                    }
        return goal

    def plan_travel(self, destination: str, *, policy: str = "fastest") -> dict:
        """Plan from this character's discovered knowledge to a named destination."""
        query = " ".join(str(destination or "").split())
        if not query:
            return {"result": "unknown_destination", "destination": destination}
        if policy not in {"fastest", "cheapest"}:
            return {"result": "failed", "reason": "invalid_policy", "policy": policy}
        places, matching_connections = self._travel_destination_matches(query)
        if self.map_id is None or self.position is None:
            return {"result": "failed", "reason": "not_in_world"}
        origin_map = int(self.map_id)
        origin_position = self.position.rounded()
        full_places = [
            place for place in places if place.get("map_id") is not None and place.get("position")
        ]
        full_destinations = [
            connection["destination"]
            for connection in matching_connections
            if _endpoint_is_full(connection.get("destination"))
        ]
        resolved_areas = []
        if not full_places and not full_destinations:
            resolver = getattr(getattr(self, "area_lookup", None), "coordinates_for_name", None)
            if callable(resolver):
                names = [query]
                normalized_names = {_normalize_name(query)}
                for connection in matching_connections:
                    destination_ep = connection.get("destination")
                    name = destination_ep.get("name") if isinstance(destination_ep, dict) else None
                    if not isinstance(name, str) or not name.strip():
                        continue
                    normalized = _normalize_name(name)
                    if normalized not in normalized_names:
                        normalized_names.add(normalized)
                        names.append(name)
                for name in names:
                    try:
                        located = resolver(name, map_id=origin_map)
                    except (TypeError, ValueError):
                        located = None
                    if not isinstance(located, dict):
                        continue
                    located_position = _rounded_position(located.get("position"))
                    located_map = located.get("map_id")
                    if located_position is None or located_map is None:
                        continue
                    area_id = located.get("area_id")
                    resolved_areas.append(
                        travel_endpoint(
                            kind="place",
                            name=located.get("name") or name,
                            map_id=located_map,
                            position=located_position,
                            area_id=area_id,
                            place_id=(
                                f"area:{located_map}:{area_id}" if area_id is not None else None
                            ),
                            coordinate_precision="map_pin_xy",
                        )
                    )
        if not places and not matching_connections and not resolved_areas:
            return {"result": "unknown_destination", "destination": query}
        if not full_places and not full_destinations and not resolved_areas:
            clues = []
            for connection in matching_connections:
                clues.append(
                    {
                        "id": connection["id"],
                        "mode": connection["mode"],
                        "status": connection["status"],
                        "known_endpoints": copy.deepcopy(connection["known_endpoints"]),
                    }
                )
            return {
                "result": "needs_location",
                "destination": query,
                "reason": "name_known_without_coordinates",
                "clues": clues,
            }

        targets: list[dict] = []
        for place in full_places:
            targets.append(
                travel_endpoint(
                    kind="place",
                    name=place.get("name"),
                    map_id=place.get("map_id"),
                    position=place.get("position"),
                    area_id=place.get("area_id"),
                    place_id=place.get("id"),
                )
            )
        targets.extend(copy.deepcopy(full_destinations))
        targets.extend(copy.deepcopy(resolved_areas))
        unique_targets = []
        seen_targets = set()
        for target in targets:
            key = (
                target.get("map_id"),
                round(float(target["position"]["x"]), 1),
                round(float(target["position"]["y"]), 1),
            )
            if key not in seen_targets:
                seen_targets.add(key)
                unique_targets.append(target)
        targets = unique_targets[:8]
        if any(
            target.get("map_id") == origin_map
            and _position_distance(target["position"], origin_position) <= 15.0
            for target in targets
        ):
            return {
                "result": "arrived",
                "destination": query,
                "position": origin_position,
                "map_id": origin_map,
            }

        routes: list[dict] = []
        for target in targets:
            for steps in self._travel_ground_steps(
                origin_map=origin_map,
                origin_position=origin_position,
                destination=target,
                name=query,
            ):
                if not steps:
                    continue
                mode = "road" if any(step["mode"] == "road" for step in steps) else "overland"
                routes.append(
                    {
                        "mode": mode,
                        "steps": steps,
                        "estimated_seconds": round(
                            sum(float(step.get("estimated_seconds") or 0.0) for step in steps),
                            1,
                        ),
                        "cost": 0,
                        "target": copy.deepcopy(target),
                    }
                )

        known_taxi = set(self.travel_knowledge.taxi_nodes)
        for connection in self.travel_knowledge.connections.values():
            source = connection.get("source") or {}
            destination_ep = connection.get("destination") or {}
            mode = connection.get("mode")
            destination_match = _names_match(destination_ep.get("name"), query) or any(
                destination_ep.get("map_id") == target.get("map_id")
                and _endpoint_is_full(destination_ep)
                and _position_distance(destination_ep.get("position"), target.get("position"))
                <= 25.0
                for target in targets
            )
            if not destination_match or not _endpoint_is_full(destination_ep):
                continue
            if mode == "flight":
                source_node = int(source.get("node") or 0)
                destination_node = int(destination_ep.get("node") or 0)
                if (
                    not source_node
                    or not destination_node
                    or source_node not in known_taxi
                    or destination_node not in known_taxi
                ):
                    continue
            elif mode not in {"boat", "zeppelin", "tram", "portal", "personal_teleport"}:
                continue
            if not _endpoint_is_full(source):
                continue
            validated = self._travel_transfer_step(connection, known_taxi=known_taxi)
            if validated is None:
                continue
            at_flightmaster = False
            if mode == "flight" and source.get("guid"):
                raw_guid = source["guid"]
                try:
                    guid = (
                        int(raw_guid, 16)
                        if isinstance(raw_guid, str) and raw_guid.lower().startswith("0x")
                        else int(raw_guid)
                    )
                except (TypeError, ValueError):
                    guid = None
                obj = self.objects.get(guid) if guid is not None else None
                if (
                    obj is not None
                    and obj.current_position() is not None
                    and self.position is not None
                    and obj.current_position().distance_to(self.position) <= 15.0
                ):
                    at_flightmaster = True
            accesses = (
                [[]]
                if at_flightmaster
                else self._travel_access_to(
                    source,
                    origin_map=origin_map,
                    origin_position=origin_position,
                )
            )
            if not accesses:
                continue
            for access in accesses:
                direct = mode in {"flight", "boat", "zeppelin", "tram", "portal"}
                transfer = copy.deepcopy(validated)
                steps = [*access, transfer]
                routes.append(
                    {
                        "mode": mode if direct else "mixed",
                        "steps": steps,
                        "estimated_seconds": round(
                            sum(float(step.get("estimated_seconds") or 0.0) for step in steps),
                            1,
                        ),
                        "cost": int(transfer["cost"]),
                        "target": copy.deepcopy(destination_ep),
                    }
                )

        composed = self._travel_composed_route(
            origin_map=origin_map,
            origin_position=origin_position,
            targets=targets,
            known_taxi=known_taxi,
            policy=policy,
        )
        if composed is not None:

            def route_signature(route: dict) -> tuple:
                return tuple(
                    step.get("connection_id")
                    or json.dumps(
                        [
                            step["mode"],
                            step.get("map_id"),
                            (step.get("destination") or {}).get("position"),
                        ],
                        sort_keys=True,
                    )
                    for step in route.get("steps", [])
                )

            signatures = {route_signature(route) for route in routes}
            if route_signature(composed) not in signatures:
                routes.append(composed)

        if not routes:
            return {
                "result": "needs_route",
                "destination": query,
                "reason": "location_known_without_navigable_route",
                "targets": copy.deepcopy(targets),
            }
        if policy == "cheapest":
            routes.sort(
                key=lambda route: (
                    int(route["cost"]),
                    float(route["estimated_seconds"]),
                    0 if route["mode"] == "road" else 1,
                )
            )
        else:
            routes.sort(
                key=lambda route: (
                    float(route["estimated_seconds"]),
                    int(route["cost"]),
                    0 if route["mode"] == "road" else 1,
                )
            )
        return {
            "result": "routes",
            "destination": query,
            "policy": policy,
            "routes": routes,
        }

    async def _travel_resolve_step_z(self, step: dict) -> float:
        destination = step.get("destination") or {}
        position = destination.get("position") or {}
        if (
            position.get("z") is not None
            and destination.get("coordinate_precision") != "map_pin_xy"
        ):
            return float(position["z"])
        reference = float(self.position.z) if self.position is not None else 0.0
        navigator = getattr(self, "navigator", None)
        map_id = step.get("map_id")
        if navigator is not None and map_id is not None:
            try:
                found = await navigator.anearest(
                    int(map_id),
                    (float(position["x"]), float(position["y"]), reference),
                    search=(5.0, 5.0, 300.0),
                )
            except Exception:
                found = None
            if found is not None:
                return float(found[2])
        return reference

    async def _travel_execute_flight(self, step: dict) -> dict:
        flightmaster = step.get("flightmaster")
        source_node = int(step.get("from_node") or 0)
        destination_node = int(step.get("to_node") or 0)
        if not source_node or not destination_node:
            return self._failure(
                "travel_to", "flight_nodes_unknown", connection=step.get("connection_id")
            )
        if flightmaster is None:
            source_position = step.get("source", {}).get("position") or {}
            candidates = []
            for obj in self.objects.objects.values():
                if obj.kind != "creature" or obj.current_position() is None:
                    continue
                flags = int(obj.fields.get(F.UNIT_NPC_FLAGS, 0))
                if not flags & UNIT_NPC_FLAG_FLIGHTMASTER:
                    continue
                distance = _position_distance(obj.current_position().rounded(), source_position)
                candidates.append((distance, obj.guid))
            if candidates:
                flightmaster = guid_text(min(candidates)[1])
        guid = flightmaster
        if isinstance(guid, str):
            try:
                guid = int(guid, 16) if guid.lower().startswith("0x") else int(guid)
            except ValueError:
                guid = None
        if not isinstance(guid, int):
            return self._failure(
                "travel_to", "flightmaster_unknown", connection=step.get("connection_id")
            )
        opened = await self.flight_map(guid)
        if opened.get("result") != "opened":
            return opened
        if int(opened.get("current_node") or 0) != source_node:
            return self._failure(
                "travel_to",
                "wrong_flight_source",
                expected=source_node,
                actual=opened.get("current_node"),
            )
        if not any(row.get("node") == destination_node for row in opened.get("destinations", [])):
            return self._failure(
                "travel_to",
                "flight_route_not_available",
                source_node=source_node,
                destination_node=destination_node,
            )
        return await self.fly_to(guid, destination_node)

    async def _travel_execute_transport(self, step: dict) -> dict:
        entry = int(step.get("transport_entry") or 0)
        source = step.get("source") or {}
        destination = step.get("destination") or {}
        if not entry or source.get("map_id") is None or destination.get("map_id") is None:
            return self._failure(
                "travel_to", "transport_details_unknown", connection=step.get("connection_id")
            )
        stopped = await self.wait_for_transport_stop(
            entry,
            map_id=int(source["map_id"]),
            timeout=300.0,
        )
        if stopped.get("result") != "stopped":
            return stopped
        position = stopped.get("position") or {}
        if position:
            moved = await self.move_to(position["x"], position["y"], position["z"])
            if moved.get("result") != "arrived":
                return moved
        guid = int(str(stopped["transport"]), 16)
        boarded = await self.board_transport(guid)
        if boarded.get("result") != "boarded":
            return boarded
        target_map = int(destination["map_id"])
        target_node = destination.get("node")

        def arrived() -> bool:
            summary = self.transport_ride_summary()
            if summary is None or summary.get("map_id") != target_map or not summary.get("stopped"):
                return False
            return target_node is None or summary.get("node_index") == target_node

        if not await self.wait_until(arrived, timeout=300.0):
            return self._failure(
                "travel_to", "transport_arrival_timeout", connection=step.get("connection_id")
            )
        left = await self.leave_transport()
        if left.get("result") != "left":
            return left
        return {
            "result": "arrived",
            **{key: value for key, value in left.items() if key != "result"},
        }

    async def travel_to(self, destination: str, *, policy: str = "fastest") -> dict:
        """Execute the best discovered route and verify each step's client state."""
        plan = self.plan_travel(destination, policy=policy)
        if plan.get("result") == "arrived":
            return plan
        if plan.get("result") != "routes":
            return plan
        route = plan["routes"][0]
        outcomes = []
        for step in route["steps"]:
            mode = step["mode"]
            if mode in {"road", "overland"}:
                target = step["destination"]
                position = target["position"]
                z = await self._travel_resolve_step_z(step)
                if mode == "road":
                    outcome = await self.travel_road_to(
                        float(position["x"]),
                        float(position["y"]),
                        None if target.get("coordinate_precision") == "map_pin_xy" else z,
                    )
                else:
                    outcome = await self.move_to(float(position["x"]), float(position["y"]), z)
                ground_ok = outcome.get("result") == "arrived" or (
                    mode == "overland"
                    and outcome.get("result") == "partial"
                    and self.position is not None
                    and _position_distance(self.position.rounded(), position) <= 3.0
                )
                if not ground_ok:
                    return {
                        "result": "failed",
                        "reason": outcome.get("reason", "ground_route_failed"),
                        "failed_step": copy.deepcopy(step),
                        "outcome": copy.deepcopy(outcome),
                        "completed_steps": outcomes,
                        "plan": plan,
                    }
            elif mode == "flight":
                outcome = await self._travel_execute_flight(step)
            elif mode in {"boat", "zeppelin", "tram"}:
                outcome = await self._travel_execute_transport(step)
            elif mode == "portal" and step.get("trigger"):
                outcome = await self.enter_area_trigger(int(step["trigger"]))
            else:
                return {
                    "result": "failed",
                    "reason": "mode_execution_not_supported",
                    "failed_step": copy.deepcopy(step),
                    "completed_steps": outcomes,
                    "plan": plan,
                }
            outcomes.append(copy.deepcopy(outcome))
            if outcome.get("result") not in {"arrived", "traversed", "left"}:
                return {
                    "result": "failed",
                    "reason": outcome.get("reason", "travel_step_failed"),
                    "failed_step": copy.deepcopy(step),
                    "outcome": copy.deepcopy(outcome),
                    "completed_steps": outcomes,
                    "plan": plan,
                }
        return {
            "result": "arrived",
            "destination": destination,
            "mode": route["mode"],
            "position": self.position.rounded() if self.position is not None else None,
            "map_id": self.map_id,
            "cost": int(route.get("cost") or 0),
            "steps": outcomes,
            "plan": plan,
        }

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

    def _travel_on_area_discovered(self, area_id: int) -> None:
        """Learn an exact area location from the server's exploration notification."""
        if self.map_id is None or self.position is None:
            return
        self._travel_track_position()
        map_id = int(self.map_id)
        position = self.position.rounded()
        lookup = getattr(self, "area_lookup", None)
        area = lookup.areas.get(int(area_id)) if lookup is not None else None
        zone = lookup.zone_of(area) if lookup is not None and area is not None else None
        name = area.name if area is not None and area.name else f"Area {area_id}"
        place_id = f"area:{map_id}:{int(area_id)}"
        self._travel_record_place(
            place_id,
            kind="area",
            name=name,
            map_id=map_id,
            position=position,
            source="area_discovery",
            event="area_discovered",
            details={
                "area_id": int(area_id),
                "parent_id": area.parent if area is not None else None,
                "zone_id": zone.id if zone is not None else None,
                "zone_name": zone.name if zone is not None else None,
                "flag": area.flag if area is not None else None,
            },
            area_id=int(area_id),
            confidence=1.0,
            verified=True,
        )

        names = [name]
        if zone is not None and zone.name and not _names_match(zone.name, name):
            names.append(zone.name)
        for resolved_name in names:
            for connection, event_kind in self.travel_knowledge.resolve_named_endpoint(
                resolved_name,
                map_id=map_id,
                position=position,
                event="area_discovered",
                source="area_discovery",
                details={"area_id": int(area_id), "area_name": name},
            ):
                self.journal.record(event_kind, connection=connection, resolved_place=place_id)

        previous = self._travel_area_previous
        moving_by_teleport = self._travel_active_action in {"portal", "flight"}
        aboard_transport = getattr(self, "_transport", None) is not None
        if (
            previous is None
            or moving_by_teleport
            or aboard_transport
            or previous.get("map_id") != map_id
            or previous.get("area_id") == int(area_id)
            or previous.get("position") is None
        ):
            return
        source_name = previous.get("area_name") or previous.get("zone_name")
        source_endpoint = travel_endpoint(
            kind="area",
            name=source_name,
            map_id=map_id,
            position=previous["position"],
            area_id=previous.get("area_id"),
        )
        destination_endpoint = travel_endpoint(
            kind="area",
            name=name,
            map_id=map_id,
            position=position,
            area_id=int(area_id),
        )
        self._travel_record(
            f"overland:{map_id}:{previous.get('area_id')}->{int(area_id)}",
            mode="overland",
            source_endpoint=source_endpoint,
            destination_endpoint=destination_endpoint,
            source="area_discovery",
            event="area_entered",
            details={
                "from_area_id": previous.get("area_id"),
                "from_area_name": source_name,
                "to_area_id": int(area_id),
                "to_area_name": name,
                "distance": round(_position_distance(previous["position"], position), 2),
            },
            directionality="bidirectional",
            confidence=1.0,
            verified=True,
            outcome="arrived",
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

    def _travel_on_gossip_poi(self, message: Any, selected: dict | None = None) -> None:
        """Record an NPC's exact map pin and enrich the selected gossip clue."""
        if self.map_id is None:
            return
        map_id = int(self.map_id)
        position = {
            "x": round(float(message.position.x), 2),
            "y": round(float(message.position.y), 2),
            "z": 0.0,
        }
        pin_name = str(getattr(message, "location_name", "") or "").strip()
        selected = selected or {}
        option_text = str(selected.get("message") or "").strip()
        name = pin_name or option_text
        if not name:
            return
        details = {
            "flags": int(getattr(message, "flags", 0) or 0),
            "icon": int(getattr(message, "icon", 0) or 0),
            "data": int(getattr(message, "data", 0) or 0),
            "location_name": pin_name,
            "option_id": selected.get("option"),
            "option_text": option_text or None,
            "coordinate_precision": "map_pin_xy",
        }
        self._travel_record_place(
            f"poi:{map_id}:{_slug(name)}:{round(position['x'])}:{round(position['y'])}",
            kind="poi",
            name=name,
            map_id=map_id,
            position=position,
            source="npc_gossip_poi",
            event="gossip_poi",
            details=details,
            confidence=1.0,
            verified=True,
        )
        if not selected:
            return

        parsed = parse_travel_clue(option_text)
        if not parsed["modes"]:
            parsed = parse_travel_clue(pin_name)
        if not parsed["modes"]:
            return
        guid = int(selected.get("guid") or 0)
        npc = self.objects.get(guid) if guid else None
        npc_name = npc.name if npc is not None else None
        source_endpoint = travel_endpoint(
            kind="npc",
            name=npc_name,
            map_id=map_id,
            position=npc.current_position() if npc is not None else self.position,
            guid=guid or None,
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
                destination_name = name
                destination_kind = "place"
            key_suffix = "service" if destination_kind == "service" else _slug(destination_name)
            self._travel_record(
                f"{mode}:npc:{guid}:{key_suffix}",
                mode=mode,
                source_endpoint=source_endpoint,
                destination_endpoint=travel_endpoint(
                    kind=destination_kind,
                    name=destination_name,
                    map_id=map_id,
                    position=position,
                    coordinate_precision="map_pin_xy",
                    poi_name=pin_name or None,
                ),
                source="npc_gossip_poi",
                event="gossip_poi",
                details={"npc_guid": guid_text(guid) if guid else None, **details},
                directionality="directed",
                requirements=parsed["requirements"],
                service_name=parsed["service_name"],
                confidence=0.95,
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
        self._travel_reset_area_tracking()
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
        self.travel_knowledge.observe_taxi_nodes(
            list(known_by_node.values()),
            current_node=current_node,
            source="flight_map",
            event="flight_map",
            details={"flightmaster": screen.get("flightmaster")},
        )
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

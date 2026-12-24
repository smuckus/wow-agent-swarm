"""Validate agent-authored trial criteria and compare independent live observations."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

EVENT_FIELDS = {
    "area_discovered": ("area",),
    "crafted": ("recipe", "name"),
    "item_bought": ("entry",),
    "item_equipped": ("entry", "slot_name"),
    "item_received": ("item",),
    "item_sold": ("entry",),
    "items_repaired": ("item",),
    "quest_complete": ("quest_id",),
    "quest_kill": ("quest_id",),
    "quest_rewarded": ("quest_id",),
    "spell_damage": ("spell", "target"),
    "spell_learned": ("spell",),
}
METRICS = ("completion", "elapsed_seconds", "displacement_yards", "health_lost")


def validate_hypothesis(value: Any, inputs: dict) -> None:
    if not isinstance(value, dict) or value.keys() != {
        "claim",
        "evidence",
        "metric",
        "minimum_improvement",
    }:
        raise ValueError("hypothesis requires claim, evidence, metric, and minimum_improvement")
    claim, evidence = value["claim"], value["evidence"]
    metric, margin = value["metric"], value["minimum_improvement"]
    if not isinstance(claim, str) or not 1 <= len(claim.strip()) <= 240:
        raise ValueError("hypothesis.claim must be a short description")
    if metric not in METRICS or type(margin) not in (int, float) or not 0 < margin <= 10000:
        raise ValueError("hypothesis requires a supported metric and positive improvement")
    if metric == "completion" and margin != 1:
        raise ValueError("completion improvement must be 1")
    if not isinstance(evidence, dict):
        raise ValueError("hypothesis.evidence must be an object")
    if evidence.get("kind") == "target_nearby":
        if evidence.keys() != {"kind", "input", "within_yards"}:
            raise ValueError("target_nearby requires input and within_yards")
        distance = evidence["within_yards"]
        if type(distance) not in (int, float) or not 0 < distance <= 130:
            raise ValueError("within_yards must be greater than zero and at most 130")
    elif evidence.get("kind") == "event":
        if evidence.keys() != {"kind", "input", "event", "field"}:
            raise ValueError("event evidence requires event, field, and input")
        event, field = evidence["event"], evidence["field"]
        if not isinstance(event, str) or field not in EVENT_FIELDS.get(event, ()):
            raise ValueError("event evidence must match a supported field to a skill input")
    else:
        raise ValueError("evidence.kind must be target_nearby or event")
    name = evidence["input"]
    if not isinstance(name, str) or name not in inputs:
        raise ValueError("hypothesis.evidence.input must name a public input")
    if evidence["kind"] == "target_nearby":
        types = inputs[name].get("type")
        if types != "string" and not (isinstance(types, list) and "string" in types):
            raise ValueError("target_nearby requires a string input")


def snapshot_proves_nearby(evidence: dict, inputs: dict, snapshot: dict) -> bool:
    """Allow a read-only sandbox branch when its stated evidence is already observable."""
    if evidence["kind"] != "target_nearby":
        return False
    value = inputs.get(evidence["input"])
    if not isinstance(value, str):
        return False
    return any(
        value.casefold() in ((row.get("name") or "").casefold(), row["guid"].casefold())
        and row.get("alive", True)
        and row.get("distance", math.inf) <= evidence["within_yards"]
        for row in snapshot.get("nearby", ())
    )


def _position(character: dict) -> list[float] | None:
    point = character.get("position")
    return [point[axis] for axis in "xyz"] if point else None


def observe_trial(
    before: dict,
    after: dict,
    inputs: dict,
    events: list[dict],
    elapsed: float,
    find_target: Callable[[dict, str], dict | None],
    *,
    status: str,
) -> dict:
    """Record measurements from the client and runtime, outside the authored program."""
    start, end = before["character"], after["character"]
    first, last = _position(start), _position(end)
    targets = {}

    for name, value in inputs.items():
        if not isinstance(value, str):
            continue
        for state, snapshot in (("before", before), ("after", after)):
            target = find_target(snapshot, value)
            if target is not None:
                targets.setdefault(name, {})[state] = {
                    key: target[key] for key in ("guid", "name", "distance") if key in target
                }

    return {
        "map": start.get("map_id"),
        "end_map": end.get("map_id"),
        "level": start.get("level"),
        "origin": first,
        "in_combat": bool(start.get("in_combat")),
        "start_health": start.get("health", 0) / max(1, start.get("max_health", 1)),
        "start_rage": start.get("rage", 0),
        "start_mana": start.get("mana", 0),
        "alive": bool(start["alive"] and end["alive"]),
        "status": status,
        "metrics": {
            "elapsed_seconds": round(elapsed, 3),
            "displacement_yards": round(math.dist(first, last), 2)
            if first and last and start.get("map_id") == end.get("map_id")
            else None,
            "health_lost": max(0, start.get("health", 0) - end.get("health", 0)),
        },
        "targets": targets,
        "events": [
            {
                key: event[key]
                for key in ("kind", "sequence", *EVENT_FIELDS[event["kind"]])
                if key in event
            }
            for event in events
            if event["kind"] in EVENT_FIELDS
            and (event["kind"] != "spell_damage" or event.get("attacker") == start.get("guid"))
        ],
    }


def comparable(starter: dict, candidate: dict, target_input: str | None = None) -> bool:
    if not all(starter[key] == candidate[key] for key in ("map", "level", "in_combat")):
        return False
    if (
        not starter["origin"]
        or not candidate["origin"]
        or math.dist(starter["origin"], candidate["origin"]) > 6
        or abs(starter["start_health"] - candidate["start_health"]) > 0.1
        or abs(starter["start_rage"] - candidate["start_rage"]) > 30
        or abs(starter["start_mana"] - candidate["start_mana"]) > 30
    ):
        return False
    if target_input is None:
        return True
    first = starter["targets"].get(target_input, {}).get("before")
    second = candidate["targets"].get(target_input, {}).get("before")
    if first is None or second is None:
        return first is None and second is None
    return first["guid"] == second["guid"] and abs(first["distance"] - second["distance"]) <= 6


def _proof(observation: dict, evidence: dict, inputs: dict) -> dict | None:
    if not observation["alive"]:
        return None
    name = evidence["input"]
    if evidence["kind"] == "target_nearby":
        target = observation["targets"].get(name, {}).get("after")
        return target if target and target["distance"] <= evidence["within_yards"] else None

    def matches(row):
        actual = row.get(evidence["field"])
        expected = inputs.get(name)
        return (
            row["kind"] == evidence["event"]
            and actual is not None
            and expected is not None
            and str(actual).casefold() == str(expected).casefold()
        )

    return next((row for row in observation["events"] if matches(row)), None)


def assess_hypothesis(
    hypothesis: dict,
    inputs: dict,
    candidate: dict,
    baseline: dict | None,
) -> dict:
    """Decide against the declared evidence and metric, independently of claimed success."""
    evidence = hypothesis["evidence"]
    metric = hypothesis["metric"]
    candidate_proof = _proof(candidate, evidence, inputs)
    result = {
        "claim": hypothesis["claim"],
        "metric": metric,
        "minimum_improvement": hypothesis["minimum_improvement"],
        "candidate_evidence": candidate_proof,
        "starter_evidence": None,
        "candidate_value": int(candidate_proof is not None)
        if metric == "completion"
        else candidate["metrics"][metric],
        "starter_value": None,
        "improvement": None,
    }
    if baseline is None:
        return {**result, "verdict": "no_comparable_starter"}
    starter_proof = _proof(baseline, evidence, inputs)
    result["starter_evidence"] = starter_proof
    result["starter_value"] = (
        int(starter_proof is not None) if metric == "completion" else baseline["metrics"][metric]
    )
    if candidate_proof is None:
        return {**result, "verdict": "missing_candidate_evidence"}
    if metric != "completion" and starter_proof is None:
        return {**result, "verdict": "missing_starter_evidence"}
    first, second = result["starter_value"], result["candidate_value"]
    if first is None or second is None:
        return {**result, "verdict": "metric_unavailable"}
    improvement = round(second - first if metric == "completion" else first - second, 3)
    improved = improvement >= hypothesis["minimum_improvement"]
    return {
        **result,
        "improvement": improvement,
        "verdict": "improved" if improved else "not_improved",
    }

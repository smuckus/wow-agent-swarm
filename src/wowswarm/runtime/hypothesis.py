"""Validate agent-authored trial criteria and compare independent live observations."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from wowswarm.client.client import ClientError
from wowswarm.client.events import ObservationGap
from wowswarm.client.objects import UNIT_FLAG_IN_COMBAT

if TYPE_CHECKING:
    from wowswarm.player import PlayerAPI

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
    "target_defeated": ("target",),
}
METRICS = ("completion", "elapsed_seconds", "displacement_yards", "health_lost")
ESCAPE_WINDOW_SECONDS = 5.0
_ESCAPE_EVENTS = (
    "attack_started",
    "disconnected",
    "melee",
    "spell_damage",
    "teleported",
    "unit_changed",
    "unit_target_changed",
)
# target_defeated is derived by the witness, never an event supplied by a skill.
TRIAL_EVENT_KINDS = tuple(
    dict.fromkeys(
        [
            *(kind for kind in EVENT_FIELDS if kind != "target_defeated"),
            *_ESCAPE_EVENTS,
            "xp_gained",
        ]
    )
)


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
    elif evidence.get("kind") == "sustained_escape":
        if evidence.keys() != {"kind"}:
            raise ValueError("sustained_escape requires only kind")
        return
    else:
        raise ValueError("evidence.kind must be sustained_escape, target_nearby, or event")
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


def _attackers(snapshot: dict) -> list[dict]:
    character = snapshot["character"]
    guid = character.get("guid")
    return [
        unit
        for unit in snapshot.get("nearby", ())
        if guid
        and unit.get("type") in {"creature", "player"}
        and unit.get("alive")
        and unit.get("target") == guid
        and (character.get("in_combat") or unit.get("in_combat"))
    ]


def _escape_state(before: dict, snapshot: dict) -> str | None:
    start, character = before["character"], snapshot.get("character")
    if (
        character is None
        or character.get("guid") != start.get("guid")
        or character.get("map_id") != start.get("map_id")
        or snapshot.get("journal_id") != before.get("journal_id")
        or "in_combat" not in character
    ):
        return "unavailable"
    if not character.get("alive"):
        return "died"
    if character["in_combat"] or _attackers(snapshot):
        return "in_combat"
    return None


def _player_death(event: dict, guid: str | None) -> bool:
    return (
        guid is not None
        and event["kind"] == "unit_changed"
        and event.get("event_source", "").startswith("SMSG_")
        and event.get("guid") == guid
        and event.get("health") == 0
    )


async def capture_sustained_escape(player: PlayerAPI, before: dict, after: dict) -> dict | None:
    """Observe a real disengagement, stopping promptly on any renewed danger."""
    if _escape_state(before, before) != "in_combat":
        return None

    opened_at = time.monotonic()

    def result(outcome: str, end_sequence: int | None = None) -> dict:
        return {
            "outcome": outcome,
            "clear_seconds": (
                round(time.monotonic() - opened_at, 3) if outcome == "sustained" else None
            ),
            "required_seconds": ESCAPE_WINDOW_SECONDS,
            "journal_id": after.get("journal_id"),
            "started_after_sequence": after.get("event_sequence"),
            "end_sequence": end_sequence,
        }

    if outcome := _escape_state(before, after):
        return result(outcome)

    guid = before["character"].get("guid")
    cursor = after.get("event_sequence", 0)

    def event_outcome(event: dict) -> str | None:
        if event["kind"] in {"disconnected", "teleported"}:
            return "unavailable"
        if not event.get("event_source", "").startswith("SMSG_"):
            return None
        if _player_death(event, guid):
            return "died"
        if (
            event["kind"] == "unit_changed"
            and event.get("guid") == guid
            and event.get("flags", 0) & UNIT_FLAG_IN_COMBAT
            or event["kind"] in {"attack_started", "melee", "spell_damage"}
            and event.get("target") == guid
            and event.get("attacker") != guid
            or event["kind"] == "unit_target_changed"
            and event.get("target") == guid
            and _escape_state(before, player.snapshot()) == "in_combat"
        ):
            return "reengaged"
        return None

    async def confirm_clear():
        await asyncio.sleep(ESCAPE_WINDOW_SECONDS)
        async with asyncio.timeout(2):
            return await player.refresh_snapshot()

    try:
        async with player.observe_events(_ESCAPE_EVENTS, after=cursor) as stream:

            async def watch():
                async for event in stream:
                    packet = {**event.data, "kind": event.kind, "event_source": event.source}
                    if outcome := event_outcome(packet):
                        return outcome, event.sequence
                return "unavailable", None

            breach = asyncio.create_task(watch())
            confirmation = asyncio.create_task(confirm_clear())
            try:
                await asyncio.wait((breach, confirmation), return_when=asyncio.FIRST_COMPLETED)
                if breach.done():
                    return result(*breach.result())
                final = confirmation.result()
                if outcome := _escape_state(before, final):
                    return result(outcome, final.get("event_sequence"))
                # Consume packets that arrived with the final server round trip.
                for event in player.events(_ESCAPE_EVENTS, after=cursor):
                    if outcome := event_outcome(event):
                        return result(outcome, event["sequence"])
                return result("sustained", final.get("event_sequence"))
            finally:
                breach.cancel()
                confirmation.cancel()
                await asyncio.gather(breach, confirmation, return_exceptions=True)
    except (ClientError, ObservationGap, TimeoutError):
        return result("unavailable")


def _target_record(unit: dict) -> dict:
    return {
        key: unit[key]
        for key in ("guid", "name", "type", "entry", "level", "distance")
        if key in unit
    }


def _combat_context(snapshot: dict) -> dict:
    start = snapshot["character"]
    attackers = _attackers(snapshot)
    engaged = {unit["guid"] for unit in attackers}
    return {
        "area": (start.get("location") or {}).get("area_id"),
        "class": start.get("class"),
        "max_health": start.get("max_health"),
        "energy": start.get("energy", 0),
        "gear": [
            [item["entry"], bool(item.get("broken"))] if item else None
            for item in snapshot.get("equipment", ())
        ],
        "attackers": [_target_record(unit) for unit in attackers],
        "nearby_hostiles": [
            _target_record(unit)
            for unit in snapshot.get("nearby", ())
            if unit.get("static_faction_reaction") == "hostile"
            and unit.get("alive")
            and unit.get("distance", math.inf) <= 25
            and unit["guid"] not in engaged
        ],
    }


def _defeat_witness(before: dict, after: dict, target: dict, events: list[dict]) -> dict | None:
    """Require the exact opponent and the character's own kill credit or participation."""
    guid = target["guid"]
    own = before["character"]["guid"]
    if before.get("journal_id") != after.get("journal_id") or not any(
        u.get("guid") == guid and u.get("alive") and u.get("type") == "creature"
        for u in before.get("nearby", ())
    ):
        return None
    contributed = False
    for row in events:
        if not row.get("event_source", "").startswith("SMSG_"):
            continue
        if row["kind"] in {"melee", "spell_damage"}:
            if (
                row.get("attacker") == own
                and row.get("target") == guid
                and row.get("damage", 0) > 0
            ):
                contributed = True
        elif row["kind"] == "xp_gained" and row.get("exp_type") == "kill":
            victim = row.get("target")
            if victim == guid or type(victim) is int and f"0x{victim:016X}" == guid:
                return {"kind": "target_defeated", "target": guid, "sequence": row.get("sequence")}
        elif (
            row["kind"] == "unit_changed"
            and row.get("guid") == guid
            and row.get("health") == 0
            and contributed
        ):
            return {"kind": "target_defeated", "target": guid, "sequence": row.get("sequence")}
    return None


def observe_trial(
    before: dict,
    after: dict,
    inputs: dict,
    events: list[dict],
    elapsed: float,
    find_target: Callable[[dict, str], dict | None],
    *,
    status: str,
    escape: dict | None = None,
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
                targets.setdefault(name, {})[state] = _target_record(target)

    # Keep an inconclusive disappearance distinct from an observed live opponent.
    target = targets.get("target", {}).get("before")
    defeat = _defeat_witness(before, after, target, events) if target else None
    live_target = bool(
        target
        and any(u.get("guid") == target["guid"] and u.get("alive") for u in after.get("nearby", ()))
    )
    return {
        "defeat_known": bool(defeat or live_target),
        "map": start.get("map_id"),
        "end_map": end.get("map_id"),
        "level": start.get("level"),
        "origin": first,
        "in_combat": bool(start.get("in_combat")),
        "start_health": start.get("health", 0) / max(1, start.get("max_health", 1)),
        "start_rage": start.get("rage", 0),
        "start_mana": start.get("mana", 0),
        "start_alive": bool(start["alive"]),
        "alive": bool(
            start["alive"]
            and end["alive"]
            and (escape or {}).get("outcome") != "died"
            and not any(_player_death(event, start.get("guid")) for event in events)
        ),
        "combat_context": _combat_context(before),
        "escape": escape,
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
            and event["kind"] != "target_defeated"
            and (event["kind"] != "spell_damage" or event.get("attacker") == start.get("guid"))
        ]
        + ([defeat] if defeat else []),
    }


def _entity_key(unit: dict) -> tuple:
    if unit.get("type") == "creature" and unit.get("entry") and unit.get("level"):
        return "creature", unit["entry"], unit["level"]
    return "guid", unit["guid"], 0


def _same_entities(first: list[dict], second: list[dict]) -> bool:
    def positions(units):
        return sorted((_entity_key(unit), unit.get("distance", math.inf)) for unit in units)

    return len(first) == len(second) and all(
        identity == other and abs(distance - other_distance) <= 6
        for (identity, distance), (other, other_distance) in zip(
            positions(first), positions(second), strict=True
        )
    )


def comparable(
    starter: dict,
    candidate: dict,
    target_input: str | None = None,
    *,
    starter_inputs: dict | None = None,
    candidate_inputs: dict | None = None,
    combat: bool = False,
) -> bool:
    if not all(starter[key] == candidate[key] for key in ("map", "level", "in_combat")):
        return False
    if (
        not starter.get("start_alive", True)
        or not candidate.get("start_alive", True)
        or not starter["origin"]
        or not candidate["origin"]
        or math.dist(starter["origin"], candidate["origin"]) > (12 if combat else 6)
        or abs(starter["start_health"] - candidate["start_health"]) > 0.1
        or abs(starter["start_rage"] - candidate["start_rage"]) > 30
        or abs(starter["start_mana"] - candidate["start_mana"]) > 30
    ):
        return False
    if combat:
        first = starter.get("combat_context")
        second = candidate.get("combat_context")
        if first is None or second is None:
            return False
        if (
            any(first[key] != second[key] for key in ("area", "class", "max_health", "gear"))
            or abs(first["energy"] - second["energy"]) > 20
            or starter["in_combat"]
            and (not first["attackers"] or not second["attackers"])
            or not _same_entities(first["attackers"], second["attackers"])
            or not _same_entities(first["nearby_hostiles"], second["nearby_hostiles"])
        ):
            return False

    starter_inputs = starter_inputs or {}
    candidate_inputs = candidate_inputs or {}
    if starter_inputs.keys() != candidate_inputs.keys():
        return False
    differing = {key for key in starter_inputs if starter_inputs[key] != candidate_inputs[key]}
    if target_input is None:
        return not differing
    first = starter["targets"].get(target_input, {}).get("before")
    second = candidate["targets"].get(target_input, {}).get("before")
    if differing:
        if differing != {target_input} or not combat or first is None or second is None:
            return False
        # Only relax exact creature bindings. Every other input still has to match.
        if any(
            not isinstance(value, str) or value.casefold() != target["guid"].casefold()
            for value, target in (
                (starter_inputs[target_input], first),
                (candidate_inputs[target_input], second),
            )
        ):
            return False
    if first is None or second is None:
        return first is None and second is None
    if not combat:
        return first["guid"] == second["guid"] and abs(first["distance"] - second["distance"]) <= 6
    return _same_entities([first], [second])


def _proof(observation: dict, evidence: dict, inputs: dict) -> dict | None:
    if not observation["alive"]:
        return None
    if evidence["kind"] == "sustained_escape":
        escape = observation.get("escape") or {}
        return escape if escape.get("outcome") == "sustained" else None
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


def has_escape_outcome(observation: dict) -> bool:
    return (observation.get("escape") or {}).get("outcome") in {
        "sustained",
        "in_combat",
        "reengaged",
        "died",
    }


def assess_hypothesis(
    hypothesis: dict,
    inputs: dict,
    candidate: dict,
    baseline: dict | None,
    *,
    baseline_inputs: dict | None = None,
) -> dict:
    """Decide against the declared evidence and metric, independently of claimed success."""
    evidence = hypothesis["evidence"]
    metric = hypothesis["metric"]
    candidate_proof = _proof(candidate, evidence, inputs)
    escape = evidence["kind"] == "sustained_escape"

    def value(observation: dict, proof: dict | None):
        if escape and not has_escape_outcome(observation):
            return None
        return int(proof is not None) if metric == "completion" else observation["metrics"][metric]

    result = {
        "claim": hypothesis["claim"],
        "metric": metric,
        "minimum_improvement": hypothesis["minimum_improvement"],
        "candidate_evidence": candidate_proof,
        "starter_evidence": None,
        "candidate_value": value(candidate, candidate_proof),
        "starter_value": None,
        "improvement": None,
    }
    if escape:
        result["candidate_outcome"] = candidate.get("escape")
        result["starter_outcome"] = baseline.get("escape") if baseline else None
    if baseline is None:
        return {**result, "verdict": "no_comparable_starter"}
    starter_proof = _proof(
        baseline, evidence, inputs if baseline_inputs is None else baseline_inputs
    )
    result["starter_evidence"] = starter_proof
    result["starter_value"] = value(baseline, starter_proof)
    if escape:
        if not has_escape_outcome(candidate):
            return {**result, "verdict": "missing_candidate_evidence"}
        if not has_escape_outcome(baseline):
            return {**result, "verdict": "missing_starter_evidence"}
        if candidate_proof is None and starter_proof is not None:
            return {
                **result,
                "improvement": -1 if metric == "completion" else None,
                "verdict": "regressed",
            }
    elif candidate_proof is None:
        return {**result, "verdict": "missing_candidate_evidence"}
    if metric != "completion" and (starter_proof is None or candidate_proof is None):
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

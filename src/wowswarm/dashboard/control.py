"""Compact control observations shared by the telemetry sender and dashboard."""

from __future__ import annotations

import math


def _fields(value, strings=(), counts=(), flags=()):
    if not isinstance(value, dict):
        return {}
    return {
        **{
            key: " ".join(value[key].split())[:limit]
            for key, limit in strings
            if isinstance(value.get(key), str)
        },
        **{
            key: value[key]
            for key in counts
            if type(value.get(key)) is int and 0 <= value[key] <= 10**12
        },
        **{key: value[key] for key in flags if type(value.get(key)) is bool},
    }


def _proof(value):
    proof = _fields(value, (("event", 64), ("kind", 64)), ("sequence",))
    if not isinstance(value, dict):
        return proof
    if isinstance(path := value.get("path"), str):
        proof["path"] = path[:120]
    elif isinstance(path, list):
        proof["path"] = ".".join(str(part)[:28] for part in path[:5] if type(part) in (str, int))[
            :120
        ]
    for key in ("observed", "value"):
        observed = value.get(key)
        if isinstance(observed, str):
            proof[key] = observed[:120]
        elif type(observed) in (int, float, bool) and abs(observed) <= 10**12:
            proof[key] = observed
    return proof


def _intention(value):
    intention = _fields(
        value,
        (("objective", 320), ("status", 32), ("reason", 72), ("fallback", 240)),
        ("unproven_attempts", "max_unproven_attempts"),
        ("review_due",),
    )
    if not intention.get("objective"):
        return None
    progress = value.get("progress")
    if isinstance(progress, dict):
        intention["progress"] = {
            **_proof(progress),
            **_fields(progress, counts=("verified_count",)),
            "last_verified": _proof(progress.get("last_verified")),
        }
    for key in ("prerequisites", "reconsider_when"):
        if isinstance(rows := value.get(key), list):
            intention[key] = [
                {
                    **_proof(row),
                    **_fields(row, (("status", 24), ("op", 28))),
                }
                for row in rows[:4]
                if isinstance(row, dict)
            ]
    return intention


def _encounters(value):
    counters = _fields(value, counts=("completed",))
    if not isinstance(value, dict):
        return counters
    active = _fields(
        value.get("active"),
        (("last_choice", 64),),
        ("death_count", "attacker_count"),
        ("contact",),
    )
    if active:
        counters["active"] = active
    if isinstance(rows := value.get("recent"), list):
        counters["recent"] = []
        for row in rows[-4:]:
            if not isinstance(row, dict):
                continue
            outcome = _fields(
                row,
                (("outcome", 48),),
                ("deaths", "resurrections", "additional_attackers"),
                ("sustained_clearance", "returned_to_work"),
            )
            if isinstance(kinds := row.get("progress"), list):
                outcome["progress"] = [kind[:48] for kind in kinds[:4] if isinstance(kind, str)]
            seconds = row.get("duration_seconds")
            if type(seconds) in (int, float) and 0 <= seconds <= 10**6:
                outcome["duration_seconds"] = math.floor(seconds + 0.5)
            if outcome:
                counters["recent"].append(outcome)
    return counters


def control_summary(value) -> dict:
    if not isinstance(value, dict) or not value:
        return {}
    summary = _fields(value, (("policy", 96),))
    decision = _fields(
        value.get("last_decision"),
        (
            ("phase", 32),
            ("tactic", 64),
            ("target_name", 80),
            ("reason", 240),
            ("basis", 48),
            ("status", 48),
        ),
    )
    if decision:
        summary["last_decision"] = decision
    if prediction := _fields(
        value.get("prediction"),
        (("mode", 12), ("scope", 24), ("reference", 80), ("chosen", 80)),
        ("examples", "decisions", "changed"),
        ("explored",),
    ):
        summary["prediction"] = prediction
    if encounters := _encounters(value.get("encounters")):
        summary["encounters"] = encounters
    effects = value.get("last_skill_effects")
    if isinstance(effects, dict) and isinstance(effects.get("observations"), list):
        rows = [
            _fields(
                row, (("kind", 36), ("status", 16), ("slot", 32)), ("durability_gain", "sequence")
            )
            for row in effects["observations"][:3]
            if isinstance(row, dict) and row.get("status") in ("verified", "unconfirmed", "unknown")
        ]
        if rows:
            summary["last_skill_effects"] = {
                **_fields(effects, (("action", 64), ("revision", 64))),
                "observations": rows,
            }
    if intentions := _intention(value.get("intention")):
        summary["intention"] = intentions
    if metrics := _fields(
        value.get("metrics"), counts=("local_actions", "superseded", "planner_calls")
    ):
        summary["metrics"] = metrics
    return summary

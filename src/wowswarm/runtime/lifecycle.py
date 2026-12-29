"""Compact Agent-page observations from durable runtime state."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from wowswarm.dashboard.control import control_summary

_TIMELINE_EVENTS = {
    "step": "act",
    "reaction_armed": "act",
    "reaction_outcome": "act",
    "corpse_recovery": "act",
    "geometry_recovery": "act",
    "restart_recovered": "observe",
    "state_inspection": "observe",
    "invalid_action": "plan",
    "skill_stalled": "plan",
    "goal_satisfied": "observe",
    "skill_trial": "trial",
}
_STARTS = {"skill_started", "skill_resumed"}
_ENDS = {
    "skill_completed",
    "skill_progress",
    "skill_needs_replan",
    "skill_failed",
    "skill_timed_out",
    "skill_interrupted",
}


def _text(value, limit=220):
    return " ".join(str(value or "").split())[:limit]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _arguments(inputs, *, checkpoint=False):
    if not isinstance(inputs, dict):
        return ""
    public = [(name, value) for name, value in inputs.items() if not name.startswith("_")]
    parts = []
    for name, value in public[:6]:
        if checkpoint and isinstance(value, list):
            if len(value) == 2 and value[0] in ("tuple", "list"):
                value = value[1]
            elif len(value) == 3 and value[0] == "skill_ref":
                value = f"{value[1]}@{value[2]}"
        if isinstance(value, str) and not value.isdecimal():
            label = " ".join(value.split())
        else:
            label = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        parts.append(f"{_clip(name, 28)}={_clip(label, 54)}")
    if len(public) > len(parts):
        parts.append(f"+{len(public) - len(parts)} more")
    return _clip(" · ".join(parts), 400)


def _read_json(path):
    try:
        with path.open("rb") as stream:
            return json.loads(stream.read(2 * 1024 * 1024))
    except (OSError, ValueError):
        return {}


def _recent_audit(path):
    try:
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, 2) - 192 * 1024)
            stream.seek(offset)
            if offset:
                stream.readline()
            lines = stream.read(192 * 1024).splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _query(path, sql, args=()):
    if not path.is_file():
        return []
    try:
        uri = f"{path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
            return db.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def _plan(directory):
    latest = _query(
        directory / "work.sqlite",
        "SELECT version, payload FROM work_plan_checkpoint ORDER BY version DESC LIMIT 1",
    )
    if not latest:
        return {}
    version, raw = latest[0]
    try:
        payload = json.loads(raw)
        plan = payload["plan"]
        steps = plan["steps"]
        index = payload["step_index"]
        step = steps[index] if index < len(steps) else {}
        skill = step.get("skill") or {}
        last = payload.get("last_result") or {}
        evidence = payload.get("evidence") or {}
        return {
            "goal": _text(plan["goal"], 360),
            "version": version,
            "step": _text(step.get("id"), 90),
            "skill": _text(skill.get("name"), 96),
            "revision": _text(skill.get("revision"), 128),
            "status": _text(payload.get("status"), 48),
            "outcome_unknown": payload["outcome_unknown"],
            "attempts": payload["attempts"],
            "reason": _text(last.get("reason") or payload.get("reason")),
            "evidence": _text(evidence.get("reason")),
            "arguments": _arguments(step.get("inputs"), checkpoint=True),
        }
    except (KeyError, TypeError, ValueError):
        return {}


def _decision(records):
    for row in reversed(records):
        if row.get("kind") != "planner":
            continue
        try:
            choice = json.loads(row["response"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(choice, dict):
            continue
        skill = choice.get("action") or choice.get("skill")
        if isinstance(skill, dict):
            skill = skill.get("name")
        inputs = choice.get("inputs", choice.get("args"))
        if inputs is None:
            inputs = {
                key: value
                for key, value in choice.items()
                if key not in {"action", "skill", "revision", "reason", "reasoning", "reaction"}
            }
        if isinstance(inputs, dict) and choice.get("reaction"):
            inputs = {**inputs, "reaction": choice["reaction"]}
        return {
            "time": row["t"],
            "action": _text(skill, 96),
            "reason": _text(choice.get("reason"), 420),
            "arguments": _arguments(inputs),
        }
    return {}


def _local_plan(records):
    """Publish the winning proposal separately from the current skill and survival policy."""
    for i in range(len(records) - 1, -1, -1):
        row = records[i]
        if row.get("kind") == "planner":
            break
        if row.get("kind") != "local_plan":
            continue
        result = {"time": row.get("t"), "elapsed_ms": row.get("elapsed_ms")}
        progress = records[i - 1] if i else {}
        if progress.get("kind") == "local_progress":
            result["seconds_without_progress"] = progress.get("seconds_without_progress")
            blockers = progress.get("blockers") or []
            reasons = [b.get("reason") for b in blockers if isinstance(b, dict)]
            result["blocker"] = next(
                (r for r in reasons if r not in {"action_failed", "no_xp_or_quest_progress"}), ""
            )
        options = row.get("options")
        if not isinstance(options, list):
            return {}
        result["options"] = len(options)
        if options:
            try:
                best = options[0]
                steps = best["steps"]
                result.update(
                    action=_text(steps[0]["action"], 96),
                    subject=_text(best.get("subject"), 96),
                    target=_text(steps[0].get("target"), 96),
                    effect=_text(best["goal"]["kind"], 48),
                    sequence=" → ".join(_text(step["action"], 48) for step in steps[:3]),
                )
            except (KeyError, IndexError, TypeError, AttributeError):
                return {}
        return result
    return {}


def _timeline(records):
    timeline = []
    for row in records:
        kind = row.get("kind")
        if phase := _TIMELINE_EVENTS.get(kind):
            timeline.append(
                {
                    "time": row["t"],
                    "phase": phase,
                    "status": _text(row.get("status"), 32),
                    "kind": kind,
                    "title": _text(
                        row.get("action") or row.get("skill") or row.get("section"), 100
                    ),
                    "detail": _text(row.get("result") or row.get("reason") or row.get("status")),
                }
            )
    return timeline[-8:]


def _active_skills(trace):
    active = {}
    for row in trace:
        event = row["kind"]
        if event in _STARTS:
            active[row["invocation"]] = {
                "id": row["invocation"],
                "parent": row.get("parent_invocation"),
                "skill": _text(row["skill"], 96),
                "revision": _text(row["revision"], 128),
                "arguments": _arguments(row.get("inputs")),
            }
        elif event in _ENDS:
            active.pop(row["invocation"], None)
    return list(active.values())[:9]


def _file_version(path):
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


@lru_cache(maxsize=512)
def _episode_summary(path, episode_version, result_version):
    # Keep only small display fields. Raw recordings can be megabytes each.
    directory = path.parent.parent
    entry = _read_json(path)
    if not isinstance(entry, dict) or not entry.get("kind"):
        return None
    result = _read_json(directory / "learning" / path.name)
    reflection = result.get("reflection") or {}
    observation = entry.get("observations") or {}
    character = observation.get("character") or {}
    location = character.get("location") or {}
    prior = entry.get("active_attempt") or (entry.get("attempts") or [{}])[-1]
    return bool(result.get("commit")), {
        "id": path.name[:120],
        "time": entry.get("recorded_at", 0),
        "kind": _text(entry["kind"], 48),
        "status": _text(result.get("status", "captured"), 48),
        "observation": _text(reflection.get("observation"), 260),
        "strategy": _text(reflection.get("strategy"), 260),
        "action": _text(prior.get("action"), 96),
        "place": _text(location.get("subzone") or location.get("zone"), 100),
        "skill": _text(result.get("skill"), 96),
        "revision": _text(result.get("revision"), 128),
        "error": _text(result.get("error"), 240),
        "evidence": [
            seq for seq in (reflection.get("event_sequences") or [])[:8] if type(seq) is int
        ],
    }


def _learning(directory):
    activity = _read_json(directory / "learning-activity.json")
    episodes = []
    for path in sorted((directory / "episodes").glob("*.json"), reverse=True)[:20]:
        result_path = directory / "learning" / path.name
        summary = _episode_summary(path, _file_version(path), _file_version(result_path))
        if not summary:
            continue
        committed, fields = summary
        trial = fields["status"]
        # Trial and worker state can change independently of either file.
        if committed:
            state = _query(
                directory / "skills.sqlite",
                "SELECT coalesce(expiry, status) FROM skill_trial WHERE episode = ?",
                (path.name,),
            )
            if state:
                trial = state[0][0]
        if activity.get("episode") == path.name:
            trial = activity.get("stage") or trial
        episodes.append(
            {**fields, "evidence": list(fields["evidence"]), "status": _text(trial, 48)}
        )
    return episodes


def _world_facts(path):
    rows = _query(
        path,
        """
        WITH facts AS (
            SELECT m.*, coalesce(related.name, m.name) AS label,
                   row_number() OVER (
                       PARTITION BY m.kind, m.name ORDER BY m.observed_at DESC, m.key
                   ) AS duplicate
            FROM memory m
            LEFT JOIN memory related ON related.scope = 'world' AND related.key = m.key AND (
                (m.kind IN ('vendor_stock', 'trainer_offers') AND related.kind = 'npc')
                OR (m.kind IN ('quest_complete', 'quest_rewarded') AND related.kind = 'quest')
            )
            WHERE m.scope = 'world'
        )
        SELECT kind, label, data, source, confidence, observed_at FROM facts
        WHERE duplicate = 1 OR kind = 'loot_source'
        ORDER BY CASE kind WHEN 'loot_source' THEN 0
            WHEN 'quest_rewarded' THEN 1 WHEN 'vendor_stock' THEN 1
            WHEN 'trainer_offers' THEN 1 WHEN 'quest_complete' THEN 1
            WHEN 'legacy_sighting' THEN 3 ELSE 2 END,
            observed_at DESC, kind, key
        LIMIT 40
    """,
    )
    if not rows:
        return []
    item_names = dict(
        _query(
            path,
            """
        SELECT DISTINCT json_extract(objective.value, '$.required_item_id'),
                        json_extract(objective.value, '$.item_name')
        FROM memory, json_each(memory.data, '$.objectives') AS objective
        WHERE scope = 'world' AND kind = 'quest'
          AND json_extract(objective.value, '$.item_name') IS NOT NULL
    """,
        )
    )
    facts = []
    for kind, name, raw, provenance, confidence, when in rows:
        try:
            data, source = json.loads(raw), json.loads(provenance)
        except ValueError:
            continue
        detail = ""
        if kind == "loot_source":
            item = data.get("item")
            name = item_names.get(item) or f"Item #{item}"
            mob = (data.get("loot_source") or {}).get("name", "unknown source")
            detail = f"Seen in loot from {mob}."
        elif kind in {"vendor_stock", "trainer_offers"}:
            offers = data.get("items" if kind == "vendor_stock" else "offers", ())
            names = [offer["name"] for offer in offers if offer.get("name")]
            detail = " · ".join([f"{len(offers)} observed", *names[:4]])
        elif kind == "quest":
            detail = data.get("objective_text") or ""
        elif kind == "quest_rewarded" and data.get("experience_reward"):
            detail = f"{data['experience_reward']} XP awarded"
        else:
            parts = dict.fromkeys(filter(None, (data.get("subzone"), data.get("zone"))))
            if level := data.get("level"):
                parts[f"Level {level}"] = None
            detail = " · ".join(parts)
        facts.append(
            {
                "kind": _text(kind, 32),
                "name": _text(name, 90),
                "detail": _text(detail, 150),
                "confidence": _text(confidence, 24),
                "time": when,
                "source": _text(source.get("observed_via") or source.get("kind"), 40),
                **({"sequence": source["sequence"]} if type(source.get("sequence")) is int else {}),
            }
        )
    return facts


def agent_lifecycle(directory: Path, trace: Sequence[dict] = ()) -> dict:
    """Read the current checkpoint, observed activity, and recorded learning summaries."""
    records = _recent_audit(directory / "decisions.jsonl")
    return {
        "plan": _plan(directory),
        "decision": _decision(records),
        "local_plan": _local_plan(records),
        "active_skills": _active_skills(trace),
        "control": control_summary(_read_json(directory / "control.json")),
        "timeline": _timeline(records),
        "search_map": _read_json(directory / "search-map.json"),
        "episodes": _learning(directory),
        "world_facts": _world_facts(directory / "memory.sqlite"),
        "memory": dict(
            _query(
                directory / "memory.sqlite",
                "SELECT scope, count(*) FROM memory GROUP BY scope",
            )
        ),
    }

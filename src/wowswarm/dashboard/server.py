"""Bounded HTTP ingestion and static UI, using only the Python standard library.

One event loop owns the store. No database, SOAP credentials, disk writes, or
per-character tasks. Reports and skill catalogs have separate size limits.
Idle entries expire after 120s.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import json
import math
import os
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from zipfile import BadZipFile

from wowswarm.dashboard import shared_model
from wowswarm.dashboard.areas import AreaLookup
from wowswarm.dashboard.consultation_overlay import ConsultationOverlay
from wowswarm.dashboard.control import control_summary
from wowswarm.dashboard.live import LiveStream
from wowswarm.dashboard.player_map import compose_player_map
from wowswarm.dashboard.search_preview import (
    MAX_SEARCH_PREVIEW_BODY,
    MAX_SEARCH_PREVIEWS,
    validate_preview,
)
from wowswarm.dashboard.vision_overlay import VisionOverlay

MAX_BODY = 32768
MAX_SKILL_BODY = 512 * 1024
MAX_SKILL_CATALOG_CACHE = 16 * 1024 * 1024
SKILL_PAGE = 12
MAX_ART = 4 << 20  # a 1002x668 zone JPEG is ~250 KiB
MAX_ICON = 128 << 10
MAX_ICON_MANIFEST = 4 << 20
MAX_ICON_MANIFEST_ENTRIES = 50000
MAX_CHARACTERS = 1000
MAX_VIEWER_BODY = 4096
MAX_VIEWER_RESPONSE = 16384
VIEWER_TIMEOUT = 2.0
# 19 equipment slots, a 16-slot backpack, four <=64-slot bags, and the bag items.
MAX_INVENTORY_ITEMS = 320
MAX_INVENTORY_SLOTS = 64
MAX_INVENTORY_BAGS = 5
MAX_JOURNAL_EVENTS = 50
MAX_JOURNAL_TEXT = 240
MAX_LLM_INPUT = 4000
MAX_LLM_TEXT = 6000
MAX_LLM_RECENT = 4
MAX_LLM_HISTORY = 320
MAX_LLM_HISTORY_TOTAL = 4096
LLM_HISTORY_PAGE = 20
LLM_FAILURES = {"needs_replan", "rejected", "failed", "interrupted", "blocked"}
EQUIPMENT_SLOT_COUNT = 19
STALE_AFTER = 5
EXPIRE_AFTER = 120
ITEM_QUALITIES = frozenset(
    {"", "poor", "normal", "uncommon", "rare", "epic", "legendary", "artifact"}
)
LLM_CALL_KEYS = {
    "id",
    "kind",
    "model",
    "status",
    "input",
    "text",
    "duration_seconds",
    "prompt_tokens",
    "completion_tokens",
    "finish_reason",
    "error",
    "started_at",
    "updated_at",
    "action_result",
}
LLM_REQUIRED_KEYS = LLM_CALL_KEYS - {"input", "action_result"}


def _valid_icon_filename(value) -> bool:
    return (
        isinstance(value, str)
        and 5 <= len(value) <= 128
        and value.endswith((".png", ".webp"))
        and ".." not in value
        and not value.startswith(".")
        and all(
            character.isascii() and (character.isalnum() or character in "._-")
            for character in value
        )
    )


def validate_inventory(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"items", "equipment", "bags"}:
        raise ValueError("invalid inventory")
    raw_items = value["items"]
    if not isinstance(raw_items, dict) or len(raw_items) > MAX_INVENTORY_ITEMS:
        raise ValueError("invalid inventory items")

    items = {}
    for key, info in raw_items.items():
        if (
            not isinstance(key, str)
            or not key.isascii()
            or not key.isdigit()
            or key.startswith("0")
            or len(key) > 10
        ):
            raise ValueError("invalid inventory item entry")
        entry = int(key)
        if not 0 < entry < 2**32:
            raise ValueError("invalid inventory item entry")
        if not isinstance(info, dict) or set(info) != {
            "name",
            "quality",
            "category",
            "subtype",
            "display_id",
            "item_level",
            "required_level",
        }:
            raise ValueError("invalid inventory item metadata")
        if (
            not isinstance(info["name"], str)
            or len(info["name"]) > 64
            or not isinstance(info["category"], str)
            or len(info["category"]) > 24
            or not isinstance(info["subtype"], str)
            or len(info["subtype"]) > 40
            or not isinstance(info["quality"], str)
            or info["quality"] not in ITEM_QUALITIES
        ):
            raise ValueError("invalid inventory item metadata")
        for field in ("display_id", "item_level", "required_level"):
            if type(info[field]) is not int or not 0 <= info[field] < 2**32:
                raise ValueError("invalid inventory item metadata")
        items[str(entry)] = copy.deepcopy(info)

    def normalize_slot(item):
        if item is None:
            return None
        if not isinstance(item, dict) or set(item) != {"entry", "count"}:
            raise ValueError("invalid inventory slot")
        entry, count = item["entry"], item["count"]
        if type(entry) is not int or str(entry) not in items:
            raise ValueError("invalid inventory slot entry")
        if type(count) is not int or not 1 <= count < 2**32:
            raise ValueError("invalid inventory stack count")
        return {"entry": entry, "count": count}

    equipment = value["equipment"]
    if not isinstance(equipment, list) or len(equipment) != EQUIPMENT_SLOT_COUNT:
        raise ValueError("invalid equipment")
    normalized_equipment = [normalize_slot(item) for item in equipment]

    bags = value["bags"]
    if not isinstance(bags, list) or len(bags) > MAX_INVENTORY_BAGS:
        raise ValueError("invalid bags")
    normalized_bags = []
    for bag in bags:
        if not isinstance(bag, dict) or set(bag) != {"name", "bag_entry", "slots"}:
            raise ValueError("invalid bag")
        if not isinstance(bag["name"], str) or not 1 <= len(bag["name"]) <= 64:
            raise ValueError("invalid bag name")
        bag_entry = bag["bag_entry"]
        if (
            type(bag_entry) is not int
            or not 0 <= bag_entry < 2**32
            or (bag_entry and str(bag_entry) not in items)
        ):
            raise ValueError("invalid bag entry")
        if not isinstance(bag["slots"], list) or len(bag["slots"]) > MAX_INVENTORY_SLOTS:
            raise ValueError("invalid bag slots")
        normalized_bags.append(
            {
                "name": bag["name"],
                "bag_entry": bag_entry,
                "slots": [normalize_slot(item) for item in bag["slots"]],
            }
        )
    return {"items": items, "equipment": normalized_equipment, "bags": normalized_bags}


def validate_journal(value) -> list[dict] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_JOURNAL_EVENTS:
        raise ValueError("invalid journal stream")
    normalized = []
    for event in value:
        if not isinstance(event, dict) or set(event) != {"seq", "t", "kind", "text"}:
            raise ValueError("invalid journal event")
        sequence = event["seq"]
        observed = event["t"]
        kind = event["kind"]
        text = event["text"]
        if type(sequence) is not int or not 0 < sequence < 2**64:
            raise ValueError("invalid journal sequence")
        if type(observed) not in (int, float) or not math.isfinite(observed) or observed < 0:
            raise ValueError("invalid journal timestamp")
        if not isinstance(kind, str) or not 1 <= len(kind) <= 48:
            raise ValueError("invalid journal kind")
        if not isinstance(text, str) or len(text) > MAX_JOURNAL_TEXT:
            raise ValueError("invalid journal text")
        normalized.append({"seq": sequence, "t": float(observed), "kind": kind, "text": text})
    return normalized


def _validate_llm_call(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not LLM_REQUIRED_KEYS <= set(value) <= LLM_CALL_KEYS:
        raise ValueError("invalid LLM call")
    if type(value["id"]) is not int or not 0 < value["id"] < 2**32:
        raise ValueError("invalid LLM call ID")
    if not isinstance(value["kind"], str) or not 1 <= len(value["kind"]) <= 32:
        raise ValueError("invalid LLM call kind")
    if not isinstance(value["model"], str) or len(value["model"]) > 80:
        raise ValueError("invalid LLM model")
    if value["status"] not in ("streaming", "completed", "error"):
        raise ValueError("invalid LLM status")
    input_text = value.get("input", "")
    if not isinstance(input_text, str) or len(input_text) > MAX_LLM_INPUT:
        raise ValueError("invalid LLM input")
    if not isinstance(value["text"], str) or len(value["text"]) > MAX_LLM_TEXT:
        raise ValueError("invalid LLM text")
    duration = value["duration_seconds"]
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
        raise ValueError("invalid LLM duration")
    for key in ("prompt_tokens", "completion_tokens"):
        if type(value[key]) is not int or not 0 <= value[key] < 2**32:
            raise ValueError(f"invalid LLM {key}")
    if not isinstance(value["finish_reason"], str) or len(value["finish_reason"]) > 32:
        raise ValueError("invalid LLM finish reason")
    if not isinstance(value["error"], str) or len(value["error"]) > 300:
        raise ValueError("invalid LLM error")
    for key in ("started_at", "updated_at"):
        observed = value[key]
        if type(observed) not in (int, float) or not math.isfinite(observed) or observed < 0:
            raise ValueError(f"invalid LLM {key}")
    if "action_result" in value:
        result = value["action_result"]
        if not isinstance(result, dict) or not (
            {"status", "reason"} <= result.keys() <= {"status", "reason", "revision", "reaction"}
        ):
            raise ValueError("invalid LLM action result")
        if "reaction" in result:
            reaction = result["reaction"]
            if (
                not isinstance(reaction, dict)
                or reaction.keys() != {"skill", "status", "reason"}
                or any(
                    not isinstance(reaction[key], str) or len(reaction[key]) > limit
                    for key, limit in (("skill", 128), ("status", 32), ("reason", 300))
                )
            ):
                raise ValueError("invalid LLM reaction result")
        if any(
            not isinstance(result[key], str) or len(result[key]) > limit
            for key, limit in (("status", 32), ("reason", 300), ("revision", 128))
            if key in result
        ):
            raise ValueError("invalid LLM action result")
    return {**value, "input": input_text, "duration_seconds": float(duration)}


def validate_llm(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"active", "recent"}:
        raise ValueError("invalid LLM feed")
    active = value["active"]
    recent = value["recent"]
    if active is not None and not isinstance(active, dict):
        raise ValueError("invalid active LLM call")
    if not isinstance(recent, list) or len(recent) > MAX_LLM_RECENT:
        raise ValueError("invalid recent LLM calls")
    return {
        "active": _validate_llm_call(active),
        "recent": [_validate_llm_call(call) for call in recent],
    }


def validate_learning(value) -> dict | None:
    if value is None:
        return None

    def valid_text(text, maximum: int) -> bool:
        return isinstance(text, str) and 1 <= len(text) <= maximum

    if (
        not isinstance(value, dict)
        or set(value) != {"role", "quest", "status", "lesson"}
        or value["role"] not in ("training", "fresh", "experienced")
        or value["status"] not in ("running", "rewarded", "incomplete")
        or not valid_text(value["quest"], 160)
    ):
        raise ValueError("invalid learning report")
    lesson = value["lesson"]
    if lesson is not None:
        if (
            not isinstance(lesson, dict)
            or set(lesson) != {"source", "when", "strategy", "evidence"}
            or not valid_text(lesson["source"], 160)
            or not valid_text(lesson["when"], 160)
            or not valid_text(lesson["strategy"], 320)
        ):
            raise ValueError("invalid learning lesson")
        evidence = lesson["evidence"]
        if (
            not isinstance(evidence, list)
            or not 1 <= len(evidence) <= 4
            or any(
                not isinstance(row, dict)
                or set(row) != {"step", "summary"}
                or type(row["step"]) is not int
                or not 1 <= row["step"] <= 65535
                or not valid_text(row["summary"], 240)
                for row in evidence
            )
        ):
            raise ValueError("invalid learning evidence")
    return copy.deepcopy(value)


def validate_skill_catalog(report: object) -> tuple[str, int, list[dict]]:
    def text(value, limit):
        return isinstance(value, str) and len(value) <= limit

    if (
        not isinstance(report, dict)
        or report.keys() != {"guid", "total", "cards"}
        or not text(report["guid"], 20)
        or not report["guid"].isascii()
        or not report["guid"].isdigit()
        or not 0 < int(report["guid"]) < 2**64
        or not isinstance(report["cards"], list)
        or type(report["total"]) is not int
        or report["total"] < len(report["cards"])
    ):
        raise ValueError("invalid skill catalog")

    def finite(value):
        return type(value) in (int, float) and abs(value) <= 10**9

    cards = report["cards"]
    keys = {"name", "revision", "description", "tags", "inputs", "metrics"}
    for card in cards:
        if (
            not isinstance(card, dict)
            or not keys
            <= card.keys()
            <= keys
            | {
                "guidance",
                "trial_status",
                "active_revision",
                "starter_revision",
                "hypothesis",
                "comparison",
            }
            or any(
                key in card and not text(card[key], 128)
                for key in ("active_revision", "starter_revision")
            )
            or any(
                not text(card[key], limit)
                for key, limit in (
                    ("name", 128),
                    ("revision", 128),
                    ("description", 500),
                )
            )
            or not isinstance(card["tags"], list)
            or any(not text(tag, 32) for tag in card["tags"])
            or not isinstance(card["inputs"], list)
            or any(not text(name, 128) for name in card["inputs"])
            or card.get("trial_status")
            not in (
                None,
                "pending",
                "accepted",
                "rejected",
                "expired_untested",
                "expired_inconclusive",
                "superseded_untested",
            )
            or not isinstance(card["metrics"], dict)
            or card["metrics"].keys() != {"successes", "failures", "interruptions", "progress"}
            or any(type(count) is not int or count < 0 for count in card["metrics"].values())
        ):
            raise ValueError("invalid skill card")
        guidance = card.get("guidance")
        if guidance is not None and (
            not isinstance(guidance, dict)
            or guidance.keys() != {"episode_observation", "when_to_use", "how_to_use"}
            or any(not text(value, 160) for value in guidance.values())
        ):
            raise ValueError("invalid skill guidance")
        hypothesis = card.get("hypothesis")
        if hypothesis is not None and (
            not isinstance(hypothesis, dict)
            or hypothesis.keys() != {"claim", "metric", "minimum_improvement"}
            or not text(hypothesis["claim"], 240)
            or not text(hypothesis["metric"], 32)
            or not finite(hypothesis["minimum_improvement"])
        ):
            raise ValueError("invalid skill hypothesis")
        comparison = card.get("comparison")
        if comparison is not None and (
            not isinstance(comparison, dict)
            or comparison.keys() != {"starter_value", "candidate_value", "improvement", "verdict"}
            or not text(comparison["verdict"], 64)
            or any(
                comparison[key] is not None and not finite(comparison[key])
                for key in ("starter_value", "candidate_value", "improvement")
            )
        ):
            raise ValueError("invalid skill comparison")
    return str(int(report["guid"])), report["total"], cards


def validate_character_history(value) -> dict:
    if not isinstance(value, dict) or value.get("scope") not in {
        "journal",
        "retained",
        "catching_up",
    }:
        return {}

    def number(value, limit, *, signed=False):
        return type(value) in (int, float) and (-limit if signed else 0) <= value <= limit

    counts = value.get("counts")
    counts = counts if isinstance(counts, dict) else {}
    route = value.get("route")
    visits = value.get("visits")
    return {
        "scope": value["scope"],
        "counts": {
            key: counts[key]
            for key in (
                "deaths",
                "quest_rewards",
                "resurrections",
                "corpse_releases",
                "xp_events",
                "area_discoveries",
            )
            if type(counts.get(key)) is int and 0 <= counts[key] <= 10**9
        },
        "distance_yards": value["distance_yards"]
        if number(value.get("distance_yards"), 10**10)
        else None,
        "route": [
            row
            for row in (route[-160:] if isinstance(route, list) else [])
            if isinstance(row, list)
            and len(row) == 5
            and type(row[0]) is int
            and number(row[0], 100000)
            and all(number(axis, 50000, signed=True) for axis in row[1:3])
            and number(row[3], 10**12)
            and type(row[4]) is int
            and number(row[4], 10**9)
        ],
        "visits": [
            {
                "time": row["time"],
                "zone": row["zone"][:100],
                "subzone": (row.get("subzone") or "")[:100],
            }
            for row in (visits[-30:] if isinstance(visits, list) else [])
            if isinstance(row, dict)
            and number(row.get("time"), 10**12)
            and isinstance(row.get("zone"), str)
            and (row.get("subzone") is None or isinstance(row["subzone"], str))
        ],
    }


def validate_lifecycle(value) -> dict:
    if not isinstance(value, dict):
        raise ValueError("expected a lifecycle object")

    def record(data, fields, numeric=()):
        if not isinstance(data, dict):
            return {}
        result = {key: data[key][:420] for key in fields.split() if isinstance(data.get(key), str)}
        for key in numeric:
            number = data.get(key)
            if type(number) in (int, float) and 0 <= number <= 10**12:
                result[key] = number
        return result

    def rows(key, limit, fields, numeric=()):
        data = value.get(key)
        if not isinstance(data, list):
            return []
        return [record(row, fields, numeric) for row in data[:limit] if isinstance(row, dict)]

    def search_chart(data):
        if not isinstance(data, dict):
            return {}
        chart = record(data, "zone", ("cell_yards",))
        if isinstance(lines := data.get("rows"), list):
            chart["rows"] = [
                line[:32]
                for line in lines[:20]
                if isinstance(line, str) and line and set(line) <= set("@G.+=?")
            ]
        return chart

    def search_report(data):
        if not isinstance(data, dict):
            return {}
        local = search_chart(data.get("local_map"))
        if not local.get("rows"):
            return {}
        item = record(data, "quest clue origin")
        if data.get("next_waypoint_source") == "local":
            item["source"] = "local"
        item.update(local_map=local, world_map=search_chart(data.get("world_map")))
        if isinstance(view := data.get("view"), dict):
            origin = view.get("origin")
            coordinates = [view.get("north_top"), view.get("west_left")]
            if (
                isinstance(origin, list)
                and len(origin) == 2
                and all(
                    type(axis) in (int, float) and abs(axis) <= 50000
                    for axis in [*origin, *coordinates]
                )
                and all(
                    type(view.get(field)) is int and 0 <= view[field] <= 100000
                    for field in ("map", "zone")
                )
            ):
                item["view"] = {
                    key: view[key]
                    for key in (
                        "origin",
                        "map",
                        "zone",
                        "north_top",
                        "west_left",
                    )
                }
        if isinstance(guesses := data.get("guesses"), list):
            item["guesses"] = []
            for guess in guesses[:8]:
                if not isinstance(guess, dict):
                    continue
                is_local = guess.get("source") == "local"
                cell = guess.get("cell")
                cell_limit = 4000 if is_local else 100
                if (
                    not isinstance(cell, list)
                    or len(cell) != 2
                    or any(type(axis) is not int or abs(axis) > cell_limit for axis in cell)
                ):
                    continue
                point = record(guess, "target status result")
                offset_limit = 100000 if is_local else 1000
                for axis in ("north", "west"):
                    offset = guess.get(axis)
                    if type(offset) is int and abs(offset) <= offset_limit:
                        point[axis] = offset
                if is_local:
                    point["source"] = "local"
                    for flag in ("waypoint_reached", "target_seen"):
                        if type(guess.get(flag)) is bool:
                            point[flag] = guess[flag]
                if {"north", "west"} <= point.keys():
                    item["guesses"].append({**point, "cell": cell})
        return item

    plan = record(
        value.get("plan"),
        "goal step skill revision status reason evidence arguments",
        ("version", "attempts"),
    )
    if plan and isinstance(value["plan"].get("outcome_unknown"), bool):
        plan["outcome_unknown"] = value["plan"]["outcome_unknown"]
    episodes = rows(
        "episodes",
        20,
        "id kind status observation strategy action place skill revision error",
        ("time",),
    )
    if episodes:
        source = [row for row in value["episodes"][:20] if isinstance(row, dict)]
        for row, detail in zip(episodes, source, strict=True):
            evidence = detail.get("evidence")
            if isinstance(evidence, list):
                row["evidence"] = [seq for seq in evidence[:8] if type(seq) is int and seq >= 0]
    return {
        "plan": plan,
        "subgoal": record(
            value.get("subgoal"),
            "evidence subject status reason method",
            ("attempts", "limit", "yards", "followups", "maximum"),
        ),
        "correspondence": record(
            value.get("correspondence"),
            "phase peer question answer channel direction delay_label",
            ("sent", "received", "expires"),
        ),
        "local_plan": record(
            value.get("local_plan"),
            "action subject target effect sequence blocker",
            ("time", "elapsed_ms", "options", "seconds_without_progress"),
        ),
        "decision": record(value.get("decision"), "action reason arguments", ("time",)),
        "active_skills": rows("active_skills", 9, "skill revision arguments", ("id", "parent")),
        "control": control_summary(value.get("control")),
        "timeline": rows("timeline", 8, "kind phase title detail status", ("time",)),
        "episodes": episodes,
        "memory": record(value.get("memory"), "", ("world", "episode", "social")),
        "world_facts": rows(
            "world_facts",
            40,
            "kind name detail confidence source",
            ("time", "sequence"),
        ),
        "search_map": search_report(value.get("search_map")),
        "character_history": validate_character_history(value.get("character_history")),
    }


def validate_ranking(value):
    """Scores are signed utilities. A fourth row can show an exploratory pick."""
    if not isinstance(value, dict) or value.get("source") not in ("planner", "combat"):
        return
    rows = value.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 4:
        return
    clean = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            return
        name, detail = row.get("action"), row.get("detail", "")
        score, rank = row.get("score"), row.get("rank")
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(detail, str)
            or type(score) not in (int, float)
            or not -1e12 <= score <= 1e12
            or type(rank) is not int
            or not i <= rank <= 10000
            or (i <= 3 and rank != i)
            or type(row.get("selected")) is not bool
            or (i == 4 and not row["selected"])
        ):
            return
        clean.append(
            dict(
                action=name[:96],
                detail=detail[:80],
                rank=rank,
                score=score,
                selected=row["selected"],
            )
        )
    if sum(row["selected"] for row in clean) == 1:
        return dict(source=value["source"], rows=clean)


def validate(report: object) -> dict:
    if not isinstance(report, dict):
        raise ValueError("expected an object")
    guid = report.get("guid")
    if not isinstance(guid, str) or not guid.isascii() or not guid.isdigit():
        raise ValueError("guid must be a decimal string")
    if not 0 < int(guid) < 2**64:
        raise ValueError("guid out of range")
    for key in ("name", "race", "class", "gender"):
        if not isinstance(report.get(key), str) or not 1 <= len(report[key]) <= 32:
            raise ValueError(f"invalid {key}")
    for key in ("level", "map", "xp", "next_level_xp"):
        value = report.get(key)
        if value is not None and (type(value) is not int or not 0 <= value < 2**32):
            raise ValueError(f"invalid {key}")
    observed = report.get("observed_at")
    if type(observed) not in (int, float) or not math.isfinite(observed):
        raise ValueError("invalid observed_at")
    position = report.get("position")
    if position is not None:
        if not isinstance(position, dict) or set(position) != {"x", "y", "z", "o"}:
            raise ValueError("invalid position")
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in position.values()):
            raise ValueError("invalid coordinate")
    stats = report.get("stats", {})
    if not isinstance(stats, dict) or len(stats) > 16:
        raise ValueError("invalid stats")
    if any(len(k) > 32 or type(v) is not int or not 0 <= v < 2**32 for k, v in stats.items()):
        raise ValueError("invalid stat")
    quests = report.get("quests")
    if not isinstance(quests, list) or len(quests) > 20:
        raise ValueError("invalid quest log")
    normalized_quests = []
    for quest in quests:
        if not isinstance(quest, dict):
            raise ValueError("invalid quest")
        for key in ("quest_id", "slot", "timer"):
            if type(quest.get(key)) is not int or not 0 <= quest[key] < 2**32:
                raise ValueError(f"invalid quest {key}")
        if quest["slot"] >= 20 or quest["quest_id"] == 0:
            raise ValueError("invalid quest slot or ID")
        counts = quest.get("counts")
        if not isinstance(counts, list) or len(counts) != 4:
            raise ValueError("invalid quest counters")
        if any(type(v) is not int or not 0 <= v <= 63 for v in counts):
            raise ValueError("invalid quest counter")
        if any(type(quest.get(k)) is not bool for k in ("complete", "failed")):
            raise ValueError("invalid quest state")
        title = quest.get("title", "")
        if not isinstance(title, str) or len(title) > 512:
            raise ValueError("invalid quest title")
        objective_text = quest.get("objective_text", "")
        if not isinstance(objective_text, str) or len(objective_text) > 240:
            raise ValueError("invalid quest objective text")
        objective_lines = quest.get("objective_lines", [])
        if (
            not isinstance(objective_lines, list)
            or len(objective_lines) > 4
            or any(not isinstance(line, str) or len(line) > 120 for line in objective_lines)
        ):
            raise ValueError("invalid quest objective lines")
        objectives = quest.get("objectives", [])
        if not isinstance(objectives, list) or len(objectives) > 4:
            raise ValueError("invalid quest objectives")
        normalized_objectives = []
        for objective in objectives:
            if not isinstance(objective, dict) or set(objective) != {
                "creature_id",
                "kill_count",
                "required_item_id",
                "required_item_count",
                "label",
            }:
                raise ValueError("invalid quest objective")
            for key in ("creature_id", "kill_count", "required_item_id", "required_item_count"):
                if type(objective[key]) is not int or not 0 <= objective[key] < 2**32:
                    raise ValueError("invalid quest objective")
            label = objective["label"]
            if not isinstance(label, str) or len(label) > 48:
                raise ValueError("invalid quest objective label")
            normalized_objectives.append(copy.deepcopy(objective))
        normalized_quests.append(
            {k: quest[k] for k in ("quest_id", "slot", "timer", "counts", "complete", "failed")}
            | {
                "title": title,
                "objective_text": objective_text,
                "objective_lines": list(objective_lines),
                "objectives": normalized_objectives,
            }
        )
    data = {
        k: report.get(k)
        for k in (
            "name",
            "race",
            "class",
            "gender",
            "level",
            "map",
            "xp",
            "next_level_xp",
            "observed_at",
            "position",
        )
    } | {
        "guid": str(int(guid)),
        "stats": stats,
        "quests": normalized_quests,
        "inventory": validate_inventory(report.get("inventory")),
        "journal": validate_journal(report.get("journal")),
        "llm": validate_llm(report.get("llm")),
    }
    if ranking := validate_ranking(report.get("ranking")):
        data["ranking"] = ranking
    flags = report.get("explored_area_flags")
    if flags is not None:
        if (
            not isinstance(flags, list)
            or len(flags) > 2048
            or any(type(flag) is not int or not 0 <= flag < 2048 for flag in flags)
        ):
            raise ValueError("invalid exploration flags")
        data["explored_area_flags"] = sorted(set(flags))
    if (learning := validate_learning(report.get("learning"))) is not None:
        data["learning"] = learning
    return data


class Store:
    def __init__(self, areas: AreaLookup | None = None):
        self.areas = areas
        self.entries: dict[str, tuple[float, float, dict]] = {}
        self.skill_catalogs: dict[str, tuple[int, int, list[dict]]] = {}
        self.agent_lifecycle: dict[str, dict] = {}
        self.search_previews: dict[str, tuple[dict, bytes]] = {}
        self.llm_history: dict[tuple[str, float, int], dict] = {}
        self.llm_calls_by_agent: dict[str, dict[tuple[str, float, int], None]] = {}

    def prune(self, now: float) -> None:
        for guid, (seen, _, _) in list(self.entries.items()):
            if now - seen >= EXPIRE_AFTER:
                del self.entries[guid]
                self.skill_catalogs.pop(guid, None)
                self.agent_lifecycle.pop(guid, None)
                self.search_previews.pop(guid, None)

    def put(self, report: object) -> None:
        data = validate(report)
        data["location"] = self.areas.locate(data["map"], data["position"]) if self.areas else None
        now = time.monotonic()
        received = time.time()
        self.prune(now)
        if data["guid"] not in self.entries and len(self.entries) >= MAX_CHARACTERS:
            raise OverflowError("character limit reached")
        self.entries[data["guid"]] = (now, received, data)
        for call in (data.get("llm") or {}).get("recent", []):
            if call is None:
                continue
            guid = data["guid"]
            key = (guid, call["started_at"], call["id"])
            previous = self.llm_history.get(key)
            if previous is not None and previous["updated_at"] > call["updated_at"]:
                continue
            # An outcome can arrive after generation finished without changing updated_at.
            self.llm_history[key] = {**(previous or {}), **call}
            agent_calls = self.llm_calls_by_agent.setdefault(guid, {})
            agent_calls[key] = None
            if len(agent_calls) > MAX_LLM_HISTORY:
                self._remove_llm_call(next(iter(agent_calls)))
            if len(self.llm_history) > MAX_LLM_HISTORY_TOTAL:
                self._remove_llm_call(next(iter(self.llm_history)))

    def put_lifecycle(self, guid: str, lifecycle: dict) -> None:
        if self.read(guid) is None:
            return
        latest = validate_lifecycle(lifecycle)
        previous = self.agent_lifecycle.get(guid, {})
        for key, identity in (("plan", "version"), ("decision", "time")):
            record, old = latest[key], previous.get(key, {})
            if identity in record and record[identity] == old.get(identity):
                if "arguments" not in record and "arguments" in old:
                    record["arguments"] = old["arguments"]
                if key == "plan" and record.get("outcome_unknown") and not latest["active_skills"]:
                    latest["active_skills"] = previous.get("active_skills", [])
        # Keep one validated answer with this character, even between camera
        # visits. Its live timer and the next pending question are independent.
        exchange = latest["correspondence"]
        last = previous.get("last_conversation", {})
        if (
            exchange.get("question")
            and exchange.get("answer")
            and exchange.get("received", 0) >= last.get("received", 0)
        ):
            last = exchange
        if last:
            latest["last_conversation"] = last
        self.agent_lifecycle[guid] = latest

    def put_search_preview(self, guid: str, value: object) -> None:
        if self.read(guid) is None:
            return
        preview, image = validate_preview(value)
        preview["received_at"] = time.time()
        self.search_previews.pop(guid, None)
        self.search_previews[guid] = (preview, image)
        if len(self.search_previews) > MAX_SEARCH_PREVIEWS:
            del self.search_previews[next(iter(self.search_previews))]

    def put_skill_catalog(self, raw: bytes) -> None:
        guid, total, cards = validate_skill_catalog(json.loads(raw))
        if self.read(guid) is None:
            raise ValueError("skill catalog requires a character report")
        self.skill_catalogs.pop(guid, None)
        self.skill_catalogs[guid] = (len(raw), total, cards)
        size = sum(entry[0] for entry in self.skill_catalogs.values())
        while size > MAX_SKILL_CATALOG_CACHE:
            size -= self.skill_catalogs.pop(next(iter(self.skill_catalogs)))[0]

    def read_skills(self, guid: str, search: str, authored_only: bool, offset: int) -> dict:
        self.prune(time.monotonic())
        _, total, cards = self.skill_catalogs.get(guid, (0, 0, []))
        terms = search.casefold().split()
        matches = []
        for card in cards:
            if authored_only and "authored" not in card["tags"]:
                continue
            searchable = " ".join(
                (
                    card["name"],
                    card["revision"],
                    card["description"],
                    *card["tags"],
                    *card["inputs"],
                    *(card.get("guidance") or {}).values(),
                )
            ).casefold()
            if all(term in searchable for term in terms):
                matches.append(card)
        max_offset = max(0, (len(matches) - 1) // SKILL_PAGE * SKILL_PAGE)
        offset = min(offset, max_offset)
        return {
            "cards": matches[offset : offset + SKILL_PAGE],
            "offset": offset,
            "page_size": SKILL_PAGE,
            "matches": len(matches),
            "total": total,
            "reported": len(cards),
        }

    def _remove_llm_call(self, key: tuple[str, float, int]) -> None:
        del self.llm_history[key]
        calls = self.llm_calls_by_agent[key[0]]
        del calls[key]
        if not calls:
            del self.llm_calls_by_agent[key[0]]

    def read_llm_history(
        self, guid: str, *, search: str, outcome: str, before: tuple[float, int] | None
    ) -> dict:
        terms = search.casefold().split()
        keys = self.llm_calls_by_agent.get(guid, {})
        found = []
        for key in sorted(keys, reverse=True):
            if before is not None and key[1:] >= before:
                continue
            call = self.llm_history[key]
            result = call.get("action_result") or {}
            status = result.get("status")
            if call["status"] == "error" or status in LLM_FAILURES:
                category = "failed"
            elif status == "done":
                category = "successful"
            elif status in {"running", "progress"}:
                category = "pending"
            else:
                category = "all"
            if outcome != "all" and outcome != category:
                continue
            searchable = " ".join(
                (
                    call["text"],
                    call["input"],
                    call["model"],
                    call["error"],
                    status or "",
                    result.get("reason", ""),
                )
            ).casefold()
            if any(term not in searchable for term in terms):
                continue
            found.append(call)
            if len(found) > LLM_HISTORY_PAGE:
                break
        page = found[:LLM_HISTORY_PAGE]
        next_before = None
        if len(found) > len(page):
            last = page[-1]
            next_before = f"{last['started_at']},{last['id']}"
        return {"calls": page, "next_before": next_before}

    def read(self, guid: str | None = None) -> list[dict] | dict | None:
        now = time.monotonic()
        self.prune(now)
        rows = []
        for key, (seen, received, data) in self.entries.items():
            if guid is not None and key != guid:
                continue
            age = round(now - seen, 1)
            row = data | {"age_seconds": age, "stale": age >= STALE_AFTER, "received_at": received}
            if guid is not None:
                if guid in self.skill_catalogs:
                    row["skill_count"] = self.skill_catalogs[guid][1]
                if guid in self.agent_lifecycle:
                    row["lifecycle"] = self.agent_lifecycle[guid]
                if guid in self.search_previews:
                    row["search_preview"] = self.search_previews[guid][0]
                return row
            rows.append(
                {
                    k: v
                    for k, v in row.items()
                    if k
                    not in (
                        "quests",
                        "stats",
                        "inventory",
                        "journal",
                        "llm",
                        "learning",
                        "explored_area_flags",
                    )
                }
            )
        return None if guid is not None else sorted(rows, key=lambda r: r["name"].lower())


class Dashboard:
    def __init__(self):
        data_dir = os.environ.get("WOWSWARM_DASHBOARD_DATA_DIR")
        self.store = Store(AreaLookup(Path(data_dir)) if data_dir else None)
        # Zone art composed by scripts/extract-zone-art.py from the user's own client.
        art_dir = os.environ.get("WOWSWARM_DASHBOARD_ART_DIR")
        if not art_dir and data_dir:
            art_dir = str(Path(data_dir) / "zone-art")
        self.art_dir = Path(art_dir) if art_dir else None
        self.dream_dir = Path(data_dir) / "dreams" if data_dir else None
        self.viewer_url = os.environ.get("WOWSWARM_VIEWER_URL") or None
        self.viewer_token = os.environ.get("WOWSWARM_VIEWER_TOKEN") or ""
        live_url = os.environ.get("WOWSWARM_LIVE_URL")
        self.live = LiveStream(live_url) if live_url else None
        icon_dir = os.environ.get("WOWSWARM_DASHBOARD_ICON_DIR")
        if not icon_dir and data_dir:
            icon_dir = str(Path(data_dir) / "item-icons")
        self.icon_dir = Path(icon_dir) if icon_dir else None
        self.icon_manifest = self._load_icon_manifest()
        self.ability_icons = self._load_icon_manifest(abilities=True)
        self.vision = VisionOverlay()
        self.consultations = ConsultationOverlay()
        self.activity_path = Path(data_dir) / "inference/current.json" if data_dir else None
        self.active = 0
        root = Path(__file__).parent
        self.assets = {
            "/": ("text/html; charset=utf-8", (root / "index.html").read_bytes()),
            "/map.js": ("text/javascript; charset=utf-8", (root / "map.js").read_bytes()),
            "/app.js": ("text/javascript; charset=utf-8", (root / "app.js").read_bytes()),
            "/camera.js": ("text/javascript; charset=utf-8", (root / "camera.js").read_bytes()),
            "/live.js": ("text/javascript; charset=utf-8", (root / "live.js").read_bytes()),
            "/zonemap.js": ("text/javascript; charset=utf-8", (root / "zonemap.js").read_bytes()),
            "/style.css": ("text/css; charset=utf-8", (root / "style.css").read_bytes()),
            "/quest-progress.js": (
                "text/javascript; charset=utf-8",
                (root / "quest-progress.js").read_bytes(),
            ),
            "/vision-overlay.css": (
                "text/css; charset=utf-8",
                (root / "vision-overlay.css").read_bytes(),
            ),
            "/vision-overlay.js": (
                "text/javascript; charset=utf-8",
                (root / "vision-overlay.js").read_bytes(),
            ),
            "/stream-overlay": (
                "text/html; charset=utf-8",
                (root / "stream-overlay.html").read_bytes(),
            ),
            "/stream-overlay.css": (
                "text/css; charset=utf-8",
                (root / "stream-overlay.css").read_bytes(),
            ),
            "/stream-search-map.js": (
                "text/javascript; charset=utf-8",
                (root / "stream-search-map.js").read_bytes(),
            ),
            "/stream-overlay.js": (
                "text/javascript; charset=utf-8",
                (root / "stream-overlay.js").read_bytes(),
            ),
        }
        for name in ("kalimdor", "eastern-kingdoms"):
            self.assets[f"/maps/{name}.svg"] = (
                "image/svg+xml",
                (root / "maps" / f"{name}.svg").read_bytes(),
            )

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if self.active >= 32:
            writer.close()
            return
        self.active += 1
        cache = "no-store"
        try:
            async with asyncio.timeout(3):
                try:
                    result = await self.route(reader)
                    if len(result) == 4:
                        status, mime, body, cache = result
                    else:
                        status, mime, body = result
                        cache = "no-store"
                except (
                    ValueError,
                    KeyError,
                    UnicodeError,
                    RecursionError,
                    asyncio.LimitOverrunError,
                ):
                    status, mime, body = 400, "text/plain", b"Invalid request"
                except OverflowError:
                    status, mime, body = 503, "text/plain", b"Character limit reached"
                writer.write(
                    (
                        f"HTTP/1.1 {status} Response\r\nContent-Type: {mime}\r\n"
                        f"Content-Length: {len(body)}\r\nConnection: close\r\n"
                        f"Cache-Control: {cache}\r\nX-Content-Type-Options: nosniff\r\n"
                        "Content-Security-Policy: default-src 'self'; "
                        "media-src 'self' blob:; frame-ancestors 'none'\r\n\r\n"
                    ).encode()
                    + body
                )
                await writer.drain()
        except (TimeoutError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.active -= 1
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def route(self, reader):
        raw = await reader.readuntil(b"\r\n\r\n")
        lines = raw.decode("ascii").split("\r\n")
        method, target, version = lines[0].split()
        path, _, query = target.partition("?")
        if version != "HTTP/1.1":
            raise ValueError("unsupported HTTP version")
        headers = {}
        for line in lines[1:-2]:
            key, value = line.split(":", 1)
            key = key.lower()
            if key in headers:
                raise ValueError("duplicate header")
            headers[key] = value.strip()
        if "transfer-encoding" in headers:
            raise ValueError("chunked requests are unsupported")
        if method == "POST" and path == "/api/viewer/attach":
            return await self._viewer_attach(reader, headers)
        if method == "POST" and path == "/api/viewer/camera":
            return await self._viewer_camera(reader, headers)
        limits = {
            "/api/vision-player": MAX_BODY,
            "/api/consultation": MAX_BODY,
            "/api/telemetry": MAX_BODY,
            "/api/skill-catalog": MAX_SKILL_BODY,
            "/api/agent-lifecycle": MAX_BODY,
            "/api/search-preview": MAX_SEARCH_PREVIEW_BODY,
        }
        if method == "POST" and path in limits:
            # Only clients publish; browser cross-origin ingestion is unnecessary.
            if "origin" in headers:
                return 403, "text/plain", b"Browser ingestion is disabled"
            size = int(headers.get("content-length", "0"))
            limit = limits[path]
            if not 0 < size <= limit:
                if 0 < size <= 1 << 20:
                    # Consume a bounded oversized request before closing so the
                    # client can read the 413 instead of racing a TCP reset.
                    with contextlib.suppress(TimeoutError, OSError, asyncio.IncompleteReadError):
                        await asyncio.wait_for(reader.readexactly(size), 0.5)
                return 413, "text/plain", b"Report exceeds its size limit or is empty"
            if headers.get("content-type") != "application/json":
                return 415, "text/plain", b"Expected application/json"
            body = await reader.readexactly(size)
            if path == "/api/vision-player":
                self.vision.put(json.loads(body))
            elif path == "/api/consultation":
                self.consultations.put(json.loads(body))
            elif path == "/api/skill-catalog":
                self.store.put_skill_catalog(body)
            elif path == "/api/agent-lifecycle":
                report = json.loads(body)
                if not isinstance(report, dict) or not isinstance(guid := report.get("guid"), str):
                    raise ValueError("expected an agent lifecycle report")
                self.store.put_lifecycle(guid, report.get("lifecycle"))
            elif path == "/api/search-preview":
                report = json.loads(body)
                if not isinstance(report, dict) or not isinstance(guid := report.get("guid"), str):
                    raise ValueError("expected a character map search preview")
                self.store.put_search_preview(guid, report.get("preview"))
            else:
                self.store.put(json.loads(body))
            return 204, "text/plain", b""
        if method == "GET":
            if path in self.assets:
                mime, body = self.assets[path]
                return 200, mime, body
            if path == "/healthz":
                return 200, "text/plain", b"ok"
            if path == "/api/vision-player":
                return 200, "application/json", json.dumps(self.vision.read()).encode()
            if path == "/api/shared-model":
                return (
                    200,
                    "application/json",
                    json.dumps(shared_model.current(self.activity_path)).encode(),
                )
            if path == "/api/consultation":
                return 200, "application/json", json.dumps(self.consultations.read()).encode()
            if path == "/api/viewer":
                return await self._viewer_status()
            if path == "/api/dreaming":
                report = self.dream_asset("trial.json", 128 * 1024)
                return 200, "application/json", report if report is not None else b"null"
            if path.startswith("/api/dreaming/maps/"):
                name = path.removeprefix("/api/dreaming/maps/")
                stem, dot, suffix = name.partition(".")
                parts = stem.split("-")
                if (
                    dot
                    and suffix == "png"
                    and len(parts) == 3
                    and all(
                        value.isascii() and value.isdigit() and len(value) <= 12
                        for value in parts[:2]
                    )
                    and parts[2] in ("zone", "local")
                ):
                    data = self.dream_asset(name, 2 * 1024 * 1024)
                    if data and data.startswith(b"\x89PNG\r\n\x1a\n"):
                        return 200, "image/png", data, "private, max-age=60"
                return 404, "text/plain", b"Dream map unavailable"
            if self.live and path.startswith("/live/"):
                return await self.live.read(
                    target.removeprefix("/live/"), headers.get("sec-fetch-site")
                )
            if path == "/api/characters":
                return 200, "application/json", json.dumps(self.store.read()).encode()
            if path.startswith("/api/zones/") and self.store.areas:
                parts = path.removeprefix("/api/zones/").split("/")
                if len(parts) != 2 or not all(p.isascii() and p.isdigit() for p in parts):
                    raise ValueError("invalid zone path")
                data = self.store.areas.zone_map(int(parts[0]), int(parts[1]))
                if data is not None:
                    name = f"{int(parts[0])}-{int(parts[1])}.jpg"
                    art = f"/zone-art/{name}" if self.zone_art(name) is not None else None
                    return 200, "application/json", json.dumps(data | {"art": art}).encode()
            if path == "/api/continents":
                frames = self.store.areas.frames if self.store.areas else {}
                continents = [
                    {
                        "map": frame.map,
                        "bounds": {
                            "left": frame.left,
                            "right": frame.right,
                            "top": frame.top,
                            "bottom": frame.bottom,
                        },
                        "art": f"/zone-art/{frame.map}-0.jpg",
                    }
                    for (_, area), frame in sorted(frames.items())
                    if area == 0 and self.zone_art(f"{frame.map}-0.jpg") is not None
                ]
                return 200, "application/json", json.dumps(continents).encode()
            if path.startswith("/api/ability-icons/"):
                label = unquote(path.removeprefix("/api/ability-icons/"))
                if icon := self._read_icon(self.ability_icons.get(label)):
                    mime, body = icon
                    return 200, mime, body, "private, max-age=86400"
            if path.startswith("/api/item-icons/"):
                raw = path.removeprefix("/api/item-icons/")
                if raw.isascii() and raw.isdigit() and len(raw) <= 10:
                    icon = self.item_icon(str(int(raw)))
                    if icon is not None:
                        mime, body = icon
                        return 200, mime, body, "private, max-age=86400"
            if path.startswith("/zone-art/"):
                art = self.zone_art(path.removeprefix("/zone-art/"))
                if art is not None:
                    return 200, "image/jpeg", art
            if path.startswith("/api/characters/") and path.endswith("/player-map"):
                guid = path.removeprefix("/api/characters/").removesuffix("/player-map")
                row = self.store.read(guid)
                if row and self.art_dir and "explored_area_flags" in row:
                    zone = (row.get("location") or {}).get("zone_id")
                    if zone is not None:
                        bundle = self.art_dir / f"{row['map']}-{zone}.player-map.zip"
                        art = await asyncio.to_thread(
                            self.player_map_art,
                            bundle,
                            tuple(row["explored_area_flags"]),
                        )
                        if art is not None:
                            return 200, "image/jpeg", art
                return 404, "text/plain", b"Player map unavailable"
            if path.startswith("/api/characters/") and path.endswith("/skills"):
                guid = path.removeprefix("/api/characters/").removesuffix("/skills")
                options = parse_qs(query, max_num_fields=3)
                search = options.get("q", [""])[0]
                kind = options.get("kind", ["all"])[0]
                offset = int(options.get("offset", ["0"])[0])
                if len(search) > 160 or kind not in ("all", "authored") or offset < 0:
                    raise ValueError("invalid skill filter")
                result = self.store.read_skills(guid, search, kind == "authored", offset)
                return 200, "application/json", json.dumps(result).encode()
            if path.startswith("/api/characters/") and path.endswith("/submitted-map"):
                guid = path.removeprefix("/api/characters/").removesuffix("/submitted-map")
                self.store.prune(time.monotonic())
                entry = self.store.search_previews.get(guid)
                if entry is not None and query == f"id={entry[0]['id']}":
                    return 200, "image/jpeg", entry[1]
                return 404, "text/plain", b"Map image unavailable"
            if path.startswith("/api/characters/") and path.endswith("/llm-history"):
                guid = path.removeprefix("/api/characters/").removesuffix("/llm-history")
                options = parse_qs(query, max_num_fields=3)
                search = options.get("q", [""])[0]
                outcome = options.get("outcome", ["all"])[0]
                cursor = options.get("before", [""])[0]
                if len(search) > 160 or outcome not in {"all", "failed", "successful", "pending"}:
                    raise ValueError("invalid LLM history filter")
                before = None
                if cursor:
                    timestamp, call_id = cursor.split(",", 1)
                    before = float(timestamp), int(call_id)
                    if not math.isfinite(before[0]) or not 0 < before[1] < 2**32:
                        raise ValueError("invalid LLM history cursor")
                result = self.store.read_llm_history(
                    guid, search=search, outcome=outcome, before=before
                )
                return 200, "application/json", json.dumps(result).encode()
            if path.startswith("/api/characters/"):
                data = self.store.read(path.removeprefix("/api/characters/"))
                if data is not None:
                    return 200, "application/json", json.dumps(data).encode()
        return 404, "text/plain", b"Not found"

    async def _viewer_upstream(
        self, method: str, payload: dict | None = None, *, camera: bool = False
    ) -> tuple[int, bytes]:
        if not self.viewer_url:
            raise OSError("viewer URL is not configured")
        endpoint = urlsplit(self.viewer_url)
        if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
            raise OSError("viewer URL must be an http:// host without credentials")
        path = (endpoint.path.rstrip("/") + "/api/view") or "/api/view"
        if camera:
            path += "/camera"
        body = (
            b""
            if payload is None
            else json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
        )
        headers = [
            f"Host: {endpoint.netloc}",
            "Accept: application/json",
            "Connection: close",
        ]
        if method == "POST":
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(body)}")
        if self.viewer_token:
            headers.append(f"Authorization: Bearer {self.viewer_token}")
        async with asyncio.timeout(VIEWER_TIMEOUT):
            reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port or 80)
            try:
                writer.write(
                    (f"{method} {path} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n").encode()
                    + body
                )
                await writer.drain()
                status_line = await reader.readline()
                parts = status_line.decode("ascii").split()
                if len(parts) < 2 or parts[0] != "HTTP/1.1" or not parts[1].isdigit():
                    raise OSError("invalid viewer response status")
                status = int(parts[1])
                response_headers = {}
                while True:
                    line = await reader.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    key, sep, value = line.decode("ascii").partition(":")
                    if not sep:
                        raise OSError("invalid viewer response header")
                    response_headers[key.lower()] = value.strip()
                length_text = response_headers.get("content-length")
                if length_text is None or not length_text.isdigit():
                    raise OSError("viewer response has no content length")
                length = int(length_text)
                if length > MAX_VIEWER_RESPONSE:
                    raise OSError("viewer response is too large")
                return status, await reader.readexactly(length)
            finally:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    async def _viewer_camera(
        self, reader: asyncio.StreamReader, headers: dict[str, str]
    ) -> tuple[int, str, bytes]:
        def error(status: int, text: str) -> tuple[int, str, bytes]:
            return status, "application/json", json.dumps({"error": text}).encode()

        host = headers.get("host", "")
        authority = urlsplit("//" + host)
        if (
            authority.hostname not in {"127.0.0.1", "localhost", "::1"}
            or authority.netloc != host
            or authority.username is not None
        ):
            return error(403, "Camera controls require the local dashboard")
        origin = urlsplit(headers.get("origin", ""))
        if (
            headers.get("sec-fetch-site") not in (None, "same-origin")
            or headers.get("origin")
            and (origin.scheme not in ("http", "https") or origin.netloc != host)
        ):
            return error(403, "Cross-origin camera request rejected")
        if not self.viewer_url or not self.viewer_token:
            return error(503, "Camera control requires a configured viewer token")
        if headers.get("content-type") != "application/json":
            return error(415, "Expected application/json")
        length = headers.get("content-length", "")
        if not length.isascii() or not length.isdigit() or len(length) > 4:
            return error(400, "Invalid content length")
        if not 0 < int(length) <= MAX_VIEWER_BODY:
            return error(413, "Camera request is empty or too large")
        payload = json.loads(await reader.readexactly(int(length)))
        if not isinstance(payload, dict) or set(payload) != {"guid", "sequence", "action"}:
            return error(400, "Expected guid, sequence, and camera action")
        try:
            status, body = await self._viewer_upstream("POST", payload, camera=True)
        except (OSError, ValueError, TimeoutError):
            return error(503, "Viewer bridge is unavailable")
        if status in (202, 400, 409, 503):
            return status, "application/json", body
        return error(502, "Viewer bridge rejected the camera request")

    async def _viewer_status(self) -> tuple[int, str, bytes]:
        status, mime, body = await self._viewer_bridge_status()
        if self.live:
            body = json.dumps(json.loads(body) | {"live_stream": True}).encode()
        return status, mime, body

    async def _viewer_bridge_status(self) -> tuple[int, str, bytes]:
        if not self.viewer_url:
            body = json.dumps({"configured": False, "reachable": False}).encode()
            return 200, "application/json", body
        try:
            status, body = await self._viewer_upstream("GET")
            if status != 200:
                raise OSError("viewer status failed")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("invalid viewer status")
            data = {**data, "configured": True, "reachable": True}
        except (OSError, TimeoutError, ValueError, UnicodeError):
            data = {"configured": True, "reachable": False}
        return 200, "application/json", json.dumps(data).encode()

    async def _viewer_attach(
        self, reader: asyncio.StreamReader, headers: dict[str, str]
    ) -> tuple[int, str, bytes]:
        def error(status: int, text: str) -> tuple[int, str, bytes]:
            return status, "application/json", json.dumps({"error": text}).encode()

        if not self.viewer_url:
            return error(503, "viewer is not configured")
        fetch_site = headers.get("sec-fetch-site")
        if fetch_site is not None and fetch_site != "same-origin":
            return error(403, "Cross-origin viewer request rejected")
        origin = headers.get("origin")
        if origin:
            parsed_origin = urlsplit(origin)
            # A reverse proxy can rewrite Host after the browser checks the origin.
            if (
                parsed_origin.scheme not in ("http", "https")
                or not parsed_origin.netloc
                or (
                    fetch_site is None
                    and parsed_origin.netloc.lower() != headers.get("host", "").lower()
                )
            ):
                return error(403, "Cross-origin viewer request rejected")
        if headers.get("content-type") != "application/json":
            return 415, "text/plain", b"Expected application/json"
        length_text = headers.get("content-length", "")
        if not length_text.isdigit():
            return error(400, "invalid content length")
        length = int(length_text)
        if not 0 < length <= MAX_VIEWER_BODY:
            return error(413, "viewer request is empty or too large")
        payload = json.loads(await reader.readexactly(length))
        if not isinstance(payload, dict) or not payload or set(payload) - {"guid", "agent"}:
            return error(400, "expected a JSON object with guid or agent")

        guid = None
        raw_guid = payload.get("guid")
        if raw_guid is not None:
            if isinstance(raw_guid, bool) or not isinstance(raw_guid, (str, int)):
                return error(400, "guid must be a positive unsigned 64-bit integer")
            raw_guid = str(raw_guid)
            if not raw_guid.isascii() or not raw_guid.isdigit() or not 1 <= int(raw_guid) < 2**64:
                return error(400, "guid must be a positive unsigned 64-bit integer")
            guid = str(int(raw_guid))

        raw_agent = payload.get("agent")
        if raw_agent is not None and not isinstance(raw_agent, str):
            return error(400, "agent must be a string")
        if guid is None and raw_agent is None:
            return error(400, "expected a non-empty guid or agent")
        if guid is not None:
            character = self.store.read(guid)
            if character is None:
                return error(404, "character is not reporting")
        else:
            rows = self.store.read()
            matches = [
                row
                for row in rows or []
                if isinstance(row.get("name"), str) and row["name"].lower() == raw_agent.lower()
            ]
            if not matches:
                return error(404, "character is not reporting")
            character = self.store.read(matches[0]["guid"])
            if character is None:
                return error(404, "character is not reporting")
            guid = character["guid"]
        if raw_agent is not None and raw_agent.lower() != character["name"].lower():
            return error(400, "agent name and guid do not match")
        if character["stale"]:
            return error(409, "character is not currently reporting")

        try:
            status, body = await self._viewer_upstream(
                "POST", {"agent": character["name"], "guid": character["guid"]}
            )
        except (OSError, TimeoutError):
            return error(503, "viewer bridge is unavailable")
        if status not in (200, 202):
            try:
                data = json.loads(body)
                text = data.get("error") if isinstance(data, dict) else None
            except (ValueError, UnicodeError):
                text = None
            if status in (400, 404, 409, 413, 415, 503) and isinstance(text, str):
                return error(status, text[:500])
            return error(502, "viewer bridge rejected the request")
        return status, "application/json", body

    @staticmethod
    @lru_cache(maxsize=32)
    def player_map_art(bundle: Path, flags: tuple[int, ...]) -> bytes | None:
        try:
            image = compose_player_map(bundle, set(flags))
        except (OSError, BadZipFile, KeyError, ValueError):
            return None
        output = io.BytesIO()
        image.convert("RGB").save(output, "JPEG", quality=87)
        return output.getvalue()

    def dream_asset(self, name: str, limit: int) -> bytes | None:
        """Read an explicitly exported experiment asset from the read-only mount."""
        if self.dream_dir is None:
            return None
        try:
            with (self.dream_dir / name).open("rb") as file:
                data = file.read(limit + 1)
        except OSError:
            return None
        return data if len(data) <= limit else None

    def zone_art(self, name: str) -> bytes | None:
        """Read <map>-<zone>.jpg from the private art folder; nothing else is reachable."""
        stem, dot, suffix = name.partition(".")
        ids = stem.split("-")
        if self.art_dir is None or suffix != "jpg" or not dot or len(ids) != 2:
            return None
        if not all(part.isascii() and part.isdigit() and len(part) <= 10 for part in ids):
            return None
        try:
            with (self.art_dir / f"{int(ids[0])}-{int(ids[1])}.jpg").open("rb") as file:
                data = file.read(MAX_ART + 1)
        except OSError:
            return None
        return data if len(data) <= MAX_ART and data.startswith(b"\xff\xd8") else None

    def _load_icon_manifest(self, *, abilities=False) -> dict[str, str]:
        if self.icon_dir is None:
            return {}
        try:
            manifest = "abilities.json" if abilities else "manifest.json"
            with (self.icon_dir / manifest).open("rb") as file:
                raw = file.read(MAX_ICON_MANIFEST + 1)
        except OSError:
            return {}
        if len(raw) > MAX_ICON_MANIFEST:
            return {}
        try:
            data = json.loads(raw)
        except (UnicodeError, ValueError):
            return {}
        if not isinstance(data, dict) or len(data) > MAX_ICON_MANIFEST_ENTRIES:
            return {}
        icons = {}
        for key, name in data.items():
            if not _valid_icon_filename(name):
                continue
            if abilities:
                if 0 < len(key) <= 96:
                    icons[key] = name
            elif key.isascii() and key.isdigit() and len(key) <= 10 and int(key) < 2**32:
                icons[str(int(key))] = name
        return icons

    def item_icon(self, display_id: str) -> tuple[str, bytes] | None:
        return self._read_icon(self.icon_manifest.get(display_id))

    def _read_icon(self, name: str | None) -> tuple[str, bytes] | None:
        if self.icon_dir is None or name is None:
            return None
        try:
            with (self.icon_dir / name).open("rb") as file:
                data = file.read(MAX_ICON + 1)
        except OSError:
            return None
        if len(data) > MAX_ICON:
            return None
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png", data
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp", data
        return None


async def serve():
    app = Dashboard()
    server = await asyncio.start_server(app.handle, "0.0.0.0", 8091, limit=8192)
    async with server:
        await server.serve_forever()


def main():
    asyncio.run(serve())

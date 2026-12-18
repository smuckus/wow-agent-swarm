"""Bounded HTTP ingestion and static UI, using only the Python standard library.

One event loop owns the store. No database, SOAP credentials, disk writes, or
per-character tasks. Clients send at most 32 KiB; idle entries expire after 120s.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import math
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from wowswarm.dashboard.areas import AreaLookup

MAX_BODY = 32768
MAX_ART = 4 << 20  # a 1002x668 zone JPEG is ~250 KiB
MAX_ICON = 128 << 10
MAX_ICON_MANIFEST = 4 << 20
MAX_ICON_MANIFEST_ENTRIES = 50000
MAX_CHARACTERS = 1000
MAX_ACTIVITY_PER_CHARACTER = 100
MAX_POLICY_PREVIEW = 6000
MAX_VIEWER_BODY = 4096
MAX_VIEWER_RESPONSE = 16384
VIEWER_TIMEOUT = 2.0
# 19 equipment slots, a 16-slot backpack, four <=64-slot bags, and the bag items.
MAX_INVENTORY_ITEMS = 320
MAX_INVENTORY_SLOTS = 64
MAX_INVENTORY_BAGS = 5
EQUIPMENT_SLOT_COUNT = 19
MAX_REASONING = 8
MAX_REASONING_SUMMARY = 600
MAX_REASONING_DIAGNOSIS = 400
MAX_REASONING_NEXT_TEST = 400
MAX_INFERENCE_ACTIVE_TEXT = 6000
MAX_INFERENCE_RECENT_TEXT = 2500
MAX_INFERENCE_RECENT = 4
STALE_AFTER = 5
EXPIRE_AFTER = 120
ITEM_QUALITIES = frozenset(
    {"", "poor", "normal", "uncommon", "rare", "epic", "legendary", "artifact"}
)
AGENT_PHASES = frozenset(
    {
        "starting",
        "thinking",
        "long_term_reasoning",
        "running_policy",
        "paused_game",
        "paused_inference",
        "finished",
        "stopped",
    }
)


def _bounded_string(value, name: str, maximum: int, *, empty: bool = True) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value):
        raise ValueError(f"invalid agent {name}")
    return value


def validate_agent_activity(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {
        "policy_preview",
        "running_policy",
        "reasoning",
    } != {
        "goal",
        "turn",
        "phase",
        "updated_at",
        "strategy",
        "decision",
        "last_report",
        "messages",
    }:
        raise ValueError("invalid agent activity")
    turn = value["turn"]
    updated_at = value["updated_at"]
    if type(turn) is not int or not 0 <= turn < 2**31:
        raise ValueError("invalid agent turn")
    if type(updated_at) not in (int, float) or not math.isfinite(updated_at) or updated_at <= 0:
        raise ValueError("invalid agent updated_at")
    if not isinstance(value["phase"], str) or value["phase"] not in AGENT_PHASES:
        raise ValueError("invalid agent phase")

    policy_fields = value.keys() & {"policy_preview", "running_policy"}
    policy = None
    if policy_fields:
        if len(policy_fields) != 1:
            raise ValueError("invalid policy preview")
        policy = value[next(iter(policy_fields))]
        if (
            not isinstance(policy, dict)
            or set(policy) != {"source", "truncated"}
            or type(policy["truncated"]) is not bool
        ):
            raise ValueError("invalid policy preview")
        _bounded_string(policy["source"], "policy source", MAX_POLICY_PREVIEW, empty=False)

    strategy = value["strategy"]
    if not isinstance(strategy, dict) or set(strategy) != {"intent", "plan", "expectation"}:
        raise ValueError("invalid agent strategy")
    plan = strategy["plan"]
    if not isinstance(plan, list) or len(plan) > 10:
        raise ValueError("invalid agent plan")

    decision = value["decision"]
    if decision is not None:
        if not isinstance(decision, dict) or set(decision) != {
            "action",
            "intent",
            "summary",
            "skill",
        }:
            raise ValueError("invalid agent decision")
        _bounded_string(decision["action"], "decision action", 32, empty=False)
        _bounded_string(decision["intent"], "decision intent", 500)
        _bounded_string(decision["summary"], "decision summary", 500)
        _bounded_string(decision["skill"], "decision skill", 64)

    report = value["last_report"]
    if report is not None:
        if not isinstance(report, dict) or set(report) != {
            "reason",
            "detail",
            "duration",
            "result",
            "logs",
            "failed_actions",
        }:
            raise ValueError("invalid agent report")
        _bounded_string(report["reason"], "report reason", 64, empty=False)
        _bounded_string(report["detail"], "report detail", 500)
        _bounded_string(report["result"], "report result", 1000)
        duration = report["duration"]
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
            raise ValueError("invalid agent report duration")
        logs = report["logs"]
        if not isinstance(logs, list) or len(logs) > 8:
            raise ValueError("invalid agent report logs")
        for line in logs:
            _bounded_string(line, "report log", 500)
        failures = report["failed_actions"]
        if not isinstance(failures, list) or len(failures) > 8:
            raise ValueError("invalid agent failures")
        for failure in failures:
            if not isinstance(failure, dict) or set(failure) != {"action", "reason"}:
                raise ValueError("invalid agent failure")
            _bounded_string(failure["action"], "failure action", 64)
            _bounded_string(failure["reason"], "failure reason", 200)

    messages = value["messages"]
    if not isinstance(messages, list) or len(messages) > 12:
        raise ValueError("invalid agent messages")
    for message in messages:
        if not isinstance(message, dict) or set(message) != {
            "kind",
            "from",
            "to",
            "subject",
            "text",
        }:
            raise ValueError("invalid agent message")
        if message["kind"] not in ("say", "mail"):
            raise ValueError("invalid agent message kind")
        _bounded_string(message["from"], "message sender", 128)
        _bounded_string(message["to"], "message recipient", 128)
        _bounded_string(message["subject"], "message subject", 200)
        _bounded_string(message["text"], "message text", 300)

    reasoning = value.get("reasoning", [])
    if not isinstance(reasoning, list) or len(reasoning) > MAX_REASONING:
        raise ValueError("invalid agent reasoning")
    for entry in reasoning:
        if not isinstance(entry, dict) or set(entry) != {
            "turn",
            "t",
            "summary",
            "diagnosis",
            "next_test",
            "memory_updates",
            "strategy_updated",
            "model_turns",
            "duration_seconds",
        }:
            raise ValueError("invalid agent reasoning entry")
        if type(entry["turn"]) is not int or not 0 <= entry["turn"] < 2**31:
            raise ValueError("invalid agent reasoning turn")
        if (
            type(entry["t"]) not in (int, float)
            or not math.isfinite(entry["t"])
            or entry["t"] < 0
        ):
            raise ValueError("invalid agent reasoning time")
        _bounded_string(entry["summary"], "reasoning summary", MAX_REASONING_SUMMARY)
        _bounded_string(entry["diagnosis"], "reasoning diagnosis", MAX_REASONING_DIAGNOSIS)
        _bounded_string(entry["next_test"], "reasoning next test", MAX_REASONING_NEXT_TEST)
        if type(entry["memory_updates"]) is not int or not 0 <= entry["memory_updates"] <= 100:
            raise ValueError("invalid agent reasoning memory updates")
        if type(entry["strategy_updated"]) is not bool:
            raise ValueError("invalid agent reasoning strategy flag")
        if type(entry["model_turns"]) is not int or not 1 <= entry["model_turns"] <= 8:
            raise ValueError("invalid agent reasoning model turns")
        if (
            type(entry["duration_seconds"]) not in (int, float)
            or not math.isfinite(entry["duration_seconds"])
            or entry["duration_seconds"] < 0
        ):
            raise ValueError("invalid agent reasoning duration")

    return {
        "goal": _bounded_string(value["goal"], "goal", 500, empty=False),
        "turn": turn,
        "phase": value["phase"],
        "updated_at": updated_at,
        "strategy": {
            "intent": _bounded_string(strategy["intent"], "strategy intent", 500),
            "plan": [_bounded_string(step, "plan step", 500) for step in plan],
            "expectation": _bounded_string(strategy["expectation"], "strategy expectation", 500),
        },
        "decision": copy.deepcopy(decision),
        "last_report": copy.deepcopy(report),
        "messages": copy.deepcopy(messages),
        "reasoning": copy.deepcopy(reasoning),
        **({"policy_preview": policy.copy()} if policy is not None else {}),
    }


def validate_inference(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"active", "recent"}:
        raise ValueError("invalid inference stream")

    def validate_entry(entry, maximum_text: int) -> dict:
        if not isinstance(entry, dict) or set(entry) != {
            "id",
            "kind",
            "model",
            "status",
            "text",
            "duration_seconds",
            "prompt_tokens",
            "completion_tokens",
            "finish_reason",
            "error",
            "started_at",
            "updated_at",
        }:
            raise ValueError("invalid inference entry")
        if type(entry["id"]) is not int or not 0 < entry["id"] < 2**32:
            raise ValueError("invalid inference id")
        for key, maximum in (("kind", 32), ("model", 80), ("finish_reason", 32), ("error", 300)):
            if not isinstance(entry[key], str) or len(entry[key]) > maximum:
                raise ValueError(f"invalid inference {key}")
        if entry["status"] not in ("streaming", "completed", "error"):
            raise ValueError("invalid inference status")
        if not isinstance(entry["text"], str) or len(entry["text"]) > maximum_text:
            raise ValueError("invalid inference text")
        for key in ("prompt_tokens", "completion_tokens"):
            if type(entry[key]) is not int or not 0 <= entry[key] < 2**32:
                raise ValueError(f"invalid inference {key}")
        for key in ("duration_seconds", "started_at", "updated_at"):
            if (
                type(entry[key]) not in (int, float)
                or not math.isfinite(entry[key])
                or entry[key] < 0
            ):
                raise ValueError(f"invalid inference {key}")
        return copy.deepcopy(entry)

    active = value["active"]
    if active is not None:
        active = validate_entry(active, MAX_INFERENCE_ACTIVE_TEXT)
        if active["status"] != "streaming":
            raise ValueError("invalid active inference status")
    recent = value["recent"]
    if not isinstance(recent, list) or len(recent) > MAX_INFERENCE_RECENT:
        raise ValueError("invalid recent inferences")
    return {
        "active": active,
        "recent": [validate_entry(entry, MAX_INFERENCE_RECENT_TEXT) for entry in recent],
    }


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


def _clip_feed(text: str) -> str:
    return text[:500]


def _overlap(old: list[dict], new: list[dict]) -> int:
    for size in range(min(len(old), len(new)), 0, -1):
        if old[-size:] == new[:size]:
            return size
    return 0


def _activity_changes(previous: dict | None, current: dict) -> list[tuple[str, str]]:
    agent = current.get("agent")
    if agent is None:
        return []
    old = previous.get("agent") if previous else None
    changes: list[tuple[str, str]] = []
    if old is None or old["goal"] != agent["goal"]:
        changes.append(("goal", _clip_feed(f"Goal: {agent['goal']}")))

    strategy = agent["strategy"]
    strategy_changed = old is None or (
        old["strategy"]["intent"],
        old["strategy"]["plan"],
        old["strategy"]["expectation"],
    ) != (strategy["intent"], strategy["plan"], strategy["expectation"])
    if strategy_changed and (strategy["intent"] or strategy["plan"] or strategy["expectation"]):
        text = strategy["intent"] or "Plan updated"
        if strategy["plan"]:
            text += " · " + " → ".join(strategy["plan"])
        if strategy["expectation"]:
            text += f" · expects: {strategy['expectation']}"
        changes.append(("plan", _clip_feed(text)))

    if old is not None and old["phase"] != agent["phase"]:
        text = agent["phase"].replace("_", " ")
        if strategy["intent"]:
            text += f": {strategy['intent']}"
        changes.append(("status", _clip_feed(text)))

    reasoning = agent.get("reasoning") or []
    old_reasoning = (old or {}).get("reasoning") or []
    if old is None:
        new_reasoning = reasoning[-2:]
    else:
        overlap = _overlap(old_reasoning, reasoning)
        new_reasoning = (
            reasoning[overlap:]
            if overlap
            else ([] if old_reasoning == reasoning else reasoning[-2:])
        )
    for entry in new_reasoning[-4:]:
        text = f"Turn {entry['turn']}: {entry['summary']}"
        if entry["diagnosis"]:
            text += f" · diagnosis: {entry['diagnosis']}"
        if entry["next_test"]:
            text += f" · next test: {entry['next_test']}"
        details = []
        if entry["memory_updates"]:
            count = entry["memory_updates"]
            details.append(f"{count} {'memory' if count == 1 else 'memories'}")
        if entry["strategy_updated"]:
            details.append("strategy revised")
        if details:
            text += f" ({', '.join(details)})"
        changes.append(("reasoning", _clip_feed(text)))

    decision = agent["decision"]
    if decision is not None and (old is None or old["decision"] != decision):
        text = decision["action"]
        if decision["skill"]:
            text += f" using {decision['skill']}"
        if decision["intent"]:
            text += f": {decision['intent']}"
        if decision["summary"]:
            text += f" — {decision['summary']}"
        changes.append(("decision", _clip_feed(text)))

    report = agent["last_report"]
    if report is not None and (old is None or old["last_report"] != report):
        text = f"{report['reason']} in {report['duration']:.2f}s"
        if report["detail"]:
            text += f": {report['detail']}"
        if report["result"]:
            text += f" → {report['result']}"
        if report["failed_actions"]:
            text += " · failures: " + ", ".join(
                f"{item['action']} ({item['reason']})" for item in report["failed_actions"][-3:]
            )
        changes.append(("policy", _clip_feed(text)))

    messages = agent["messages"]
    if old is None:
        new_messages = messages[-3:]
    else:
        overlap = _overlap(old["messages"], messages)
        new_messages = (
            messages[overlap:]
            if overlap
            else ([] if old["messages"] == messages else messages[-3:])
        )
    for message in new_messages[-6:]:
        if message["kind"] == "say":
            text = f"{message['from'] or 'someone'} said: {message['text']}"
        elif message["to"]:
            text = f"mail to {message['to']}: {message['subject']} — {message['text']}"
        else:
            sender = message["from"] or "someone"
            text = f"mail from {sender}: {message['subject']} — {message['text']}"
        changes.append((message["kind"], _clip_feed(text)))
    return changes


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
        "inference": validate_inference(report.get("inference")),
    }
    data["agent"] = validate_agent_activity(report.get("agent"))
    return data


class Store:
    def __init__(self, areas: AreaLookup | None = None):
        self.areas = areas
        self.entries: dict[str, tuple[float, float, dict]] = {}
        self.activity_history: dict[str, list[dict]] = {}
        self._next_feed_id = 1

    def prune(self, now: float) -> None:
        for guid, (seen, _, _) in list(self.entries.items()):
            if now - seen >= EXPIRE_AFTER:
                del self.entries[guid]
                self.activity_history.pop(guid, None)

    def put(self, report: object) -> None:
        data = validate(report)
        data["location"] = self.areas.locate(data["map"], data["position"]) if self.areas else None
        now = time.monotonic()
        received = time.time()
        self.prune(now)
        if data["guid"] not in self.entries and len(self.entries) >= MAX_CHARACTERS:
            raise OverflowError("character limit reached")
        previous = self.entries.get(data["guid"])
        for kind, text in _activity_changes(previous[2] if previous else None, data):
            history = self.activity_history.setdefault(data["guid"], [])
            history.append(
                {
                    "id": self._next_feed_id,
                    "received_at": received,
                    "guid": data["guid"],
                    "name": data["name"],
                    "kind": kind,
                    "text": text,
                }
            )
            self._next_feed_id += 1
        history = self.activity_history.get(data["guid"])
        if history is not None and len(history) > MAX_ACTIVITY_PER_CHARACTER:
            del history[:-MAX_ACTIVITY_PER_CHARACTER]
        self.entries[data["guid"]] = (now, received, data)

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
                row["activity_history"] = copy.deepcopy(self.activity_history.get(guid, []))
                return row
            rows.append(
                {
                    k: v
                    for k, v in row.items()
                    if k not in ("quests", "stats", "agent", "inventory", "inference")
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
        self.viewer_url = os.environ.get("WOWSWARM_VIEWER_URL") or None
        self.viewer_token = os.environ.get("WOWSWARM_VIEWER_TOKEN") or ""
        icon_dir = os.environ.get("WOWSWARM_DASHBOARD_ICON_DIR")
        if not icon_dir and data_dir:
            icon_dir = str(Path(data_dir) / "item-icons")
        self.icon_dir = Path(icon_dir) if icon_dir else None
        self.icon_manifest = self._load_icon_manifest()
        self.active = 0
        root = Path(__file__).parent
        self.assets = {
            "/": ("text/html; charset=utf-8", (root / "index.html").read_bytes()),
            "/map.js": ("text/javascript; charset=utf-8", (root / "map.js").read_bytes()),
            "/app.js": ("text/javascript; charset=utf-8", (root / "app.js").read_bytes()),
            "/zonemap.js": ("text/javascript; charset=utf-8", (root / "zonemap.js").read_bytes()),
            "/style.css": ("text/css; charset=utf-8", (root / "style.css").read_bytes()),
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
                        "frame-ancestors 'none'\r\n\r\n"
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
        method, path, version = lines[0].split()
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
        if method == "POST" and path == "/api/telemetry":
            # Only clients publish; browser cross-origin ingestion is unnecessary.
            if "origin" in headers:
                return 403, "text/plain", b"Browser ingestion is disabled"
            size = int(headers.get("content-length", "0"))
            if not 0 < size <= MAX_BODY:
                if 0 < size <= 1 << 20:
                    # Consume a bounded oversized request before closing so the
                    # client can read the 413 instead of racing a TCP reset.
                    with contextlib.suppress(
                        TimeoutError, OSError, asyncio.IncompleteReadError
                    ):
                        await asyncio.wait_for(reader.readexactly(size), 0.5)
                return 413, "text/plain", b"Report exceeds 32 KiB or is empty"
            if headers.get("content-type") != "application/json":
                return 415, "text/plain", b"Expected application/json"
            self.store.put(json.loads(await reader.readexactly(size)))
            return 204, "text/plain", b""
        if method == "GET":
            if path in self.assets:
                mime, body = self.assets[path]
                return 200, mime, body
            if path == "/healthz":
                return 200, "text/plain", b"ok"
            if path == "/api/viewer":
                return await self._viewer_status()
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
            if path.startswith("/api/characters/"):
                data = self.store.read(path.removeprefix("/api/characters/"))
                if data is not None:
                    return 200, "application/json", json.dumps(data).encode()
        return 404, "text/plain", b"Not found"

    async def _viewer_upstream(
        self, method: str, payload: dict | None = None
    ) -> tuple[int, bytes]:
        if not self.viewer_url:
            raise OSError("viewer URL is not configured")
        endpoint = urlsplit(self.viewer_url)
        if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
            raise OSError("viewer URL must be an http:// host without credentials")
        path = (endpoint.path.rstrip("/") + "/api/view") or "/api/view"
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
            reader, writer = await asyncio.open_connection(
                endpoint.hostname, endpoint.port or 80
            )
            try:
                writer.write(
                    (
                        f"{method} {path} HTTP/1.1\r\n"
                        + "\r\n".join(headers)
                        + "\r\n\r\n"
                    ).encode()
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

    async def _viewer_status(self) -> tuple[int, str, bytes]:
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
        origin = headers.get("origin")
        if origin:
            parsed_origin = urlsplit(origin)
            if (
                parsed_origin.scheme not in ("http", "https")
                or parsed_origin.netloc.lower() != headers.get("host", "").lower()
            ):
                return 403, "text/plain", b"Cross-origin viewer request rejected"
        if headers.get("content-type") != "application/json":
            return 415, "text/plain", b"Expected application/json"
        length_text = headers.get("content-length", "")
        if not length_text.isdigit():
            return error(400, "invalid content length")
        length = int(length_text)
        if not 0 < length <= MAX_VIEWER_BODY:
            return error(413, "viewer request is empty or too large")
        payload = json.loads(await reader.readexactly(length))
        if (
            not isinstance(payload, dict)
            or not payload
            or set(payload) - {"guid", "agent"}
        ):
            return error(400, "expected a JSON object with guid or agent")

        guid = None
        raw_guid = payload.get("guid")
        if raw_guid is not None:
            if isinstance(raw_guid, bool) or not isinstance(raw_guid, (str, int)):
                return error(400, "guid must be a positive unsigned 64-bit integer")
            raw_guid = str(raw_guid)
            if (
                not raw_guid.isascii()
                or not raw_guid.isdigit()
                or not 1 <= int(raw_guid) < 2**64
            ):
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
                if isinstance(row.get("name"), str)
                and row["name"].lower() == raw_agent.lower()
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

    def _load_icon_manifest(self) -> dict[str, str]:
        if self.icon_dir is None:
            return {}
        try:
            with (self.icon_dir / "manifest.json").open("rb") as file:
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
            if (
                isinstance(key, str)
                and key.isascii()
                and key.isdigit()
                and len(key) <= 10
                and 0 <= int(key) < 2**32
                and _valid_icon_filename(name)
            ):
                icons[str(int(key))] = name
        return icons

    def item_icon(self, display_id: str) -> tuple[str, bytes] | None:
        name = self.icon_manifest.get(display_id)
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

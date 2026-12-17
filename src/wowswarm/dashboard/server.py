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

from wowswarm.dashboard.areas import AreaLookup

MAX_BODY = 32768
MAX_ART = 4 << 20  # a 1002x668 zone JPEG is ~250 KiB
MAX_CHARACTERS = 1000
MAX_ACTIVITY_PER_CHARACTER = 100
MAX_POLICY_PREVIEW = 6000
STALE_AFTER = 5
EXPIRE_AFTER = 120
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
    if not isinstance(value, dict) or value.keys() - {"policy_preview", "running_policy"} != {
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
        **({"policy_preview": policy.copy()} if policy is not None else {}),
    }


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
        normalized_quests.append(
            {k: quest[k] for k in ("quest_id", "slot", "timer", "counts", "complete", "failed")}
            | {"title": title}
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
    } | {"guid": str(int(guid)), "stats": stats, "quests": normalized_quests}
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
            rows.append({k: v for k, v in row.items() if k not in ("quests", "stats", "agent")})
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
        try:
            async with asyncio.timeout(3):
                try:
                    status, mime, body = await self.route(reader)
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
                        "Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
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
        if method == "POST" and path == "/api/telemetry":
            # Only clients publish; browser cross-origin ingestion is unnecessary.
            if "origin" in headers:
                return 403, "text/plain", b"Browser ingestion is disabled"
            size = int(headers.get("content-length", "0"))
            if not 0 < size <= MAX_BODY:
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
            if path.startswith("/zone-art/"):
                art = self.zone_art(path.removeprefix("/zone-art/"))
                if art is not None:
                    return 200, "image/jpeg", art
            if path.startswith("/api/characters/"):
                data = self.store.read(path.removeprefix("/api/characters/"))
                if data is not None:
                    return 200, "application/json", json.dumps(data).encode()
        return 404, "text/plain", b"Not found"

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


async def serve():
    app = Dashboard()
    server = await asyncio.start_server(app.handle, "0.0.0.0", 8091, limit=8192)
    async with server:
        await server.serve_forever()


def main():
    asyncio.run(serve())

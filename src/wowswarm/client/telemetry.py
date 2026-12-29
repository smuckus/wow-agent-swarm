"""Best-effort observation reports; never query the game or queue old snapshots."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from urllib.parse import urlsplit

from wowswarm.client.objects import F
from wowswarm.client.quests import observed_quest_counts, quest_objectives_satisfied


def snapshot(client) -> dict:
    character = client.character
    me = client.objects.get(client.guid)
    fields = me.fields if me else {}
    quests = []
    inventory = client.inventory
    # Reuse the client's already-observed quest log. This sends no game requests.
    for entry in client.quest_log.values():
        quest = dict(entry)
        known = client.quests.get(quest["quest_id"], {})
        if isinstance(known.get("title"), str):
            quest["title"] = known["title"][:512]
        if isinstance(known.get("objective_text"), str):
            quest["objective_text"] = known["objective_text"][:240]
        lines = known.get("objective_texts")
        if isinstance(lines, list):
            normalized_lines = [line[:120] if isinstance(line, str) else "" for line in lines[:4]]
            if any(normalized_lines):
                quest["objective_lines"] = normalized_lines
        objectives = known.get("objectives")
        if isinstance(objectives, list):
            normalized_objectives = []
            creature_names = getattr(client, "_creature_names", {})
            item_info = getattr(client, "_item_info", {})
            for objective in objectives[:4]:
                if not isinstance(objective, dict):
                    continue
                creature_id = int(objective.get("creature_id") or 0)
                kill_count = int(objective.get("kill_count") or 0)
                item_id = int(objective.get("required_item_id") or 0)
                item_count = int(objective.get("required_item_count") or 0)
                label = creature_names.get(creature_id, "") if creature_id else ""
                if creature_id and not label:
                    label = next(
                        (
                            obj.name
                            for obj in client.objects.objects.values()
                            if obj.kind == "creature" and obj.entry == creature_id and obj.name
                        ),
                        "",
                    )
                if item_id and not label:
                    label = item_info.get(item_id, {}).get("name", "")
                normalized_objectives.append(
                    {
                        "creature_id": creature_id,
                        "kill_count": kill_count,
                        "required_item_id": item_id,
                        "required_item_count": item_count,
                        "label": str(label)[:48],
                    }
                )
            if normalized_objectives:
                quest["objectives"] = normalized_objectives
        quest["counts"] = observed_quest_counts(quest, known, inventory)
        if quest_objectives_satisfied(quest, known, inventory):
            quest["complete"] = True
        quests.append(quest)
    stats = me.unit_stats() if me else {}
    if me:
        stats["money"] = client.money
        wear = [
            item["durability"] / item["max_durability"]
            for item in client.equipment
            if item and item["max_durability"] > 0
        ]
        if wear:
            stats["equipment_durability_pct"] = round(100 * sum(wear) / len(wear))
    data = {
        "guid": str(client.guid),
        "name": character.name,
        "race": character.race.name.lower(),
        "class": character.class_type.name.lower(),
        "gender": character.gender.name.lower(),
        "level": fields.get(F.UNIT_LEVEL, character.level),
        "observed_at": time.time(),
        "map": client.map_id,
        "explored_area_flags": getattr(client, "explored_area_flags", None),
        "position": client.position.rounded() if client.position else None,
        "stats": stats,
        "xp": fields.get(F.PLAYER_XP),
        "next_level_xp": fields.get(F.PLAYER_NEXT_LEVEL_XP),
        "quests": quests,
        "inventory": client.inventory_view,
    }
    return data


def _encode(report: dict) -> bytes:
    return json.dumps(report, allow_nan=False, separators=(",", ":")).encode()


def _compact_inventory(inventory: dict) -> dict:
    items = {}
    for entry, info in inventory.get("items", {}).items():
        if isinstance(info, dict):
            items[entry] = {
                **info,
                "name": str(info.get("name", ""))[:32],
                "category": str(info.get("category", ""))[:16],
                "subtype": str(info.get("subtype", ""))[:24],
            }
        else:
            items[entry] = info
    return {**inventory, "items": items}


def _compact_quests(quests: list[dict]) -> list[dict]:
    compact = []
    for quest in quests:
        if not isinstance(quest, dict):
            compact.append(quest)
            continue
        item = dict(quest)
        if isinstance(item.get("objective_text"), str):
            item["objective_text"] = item["objective_text"][:120]
        if isinstance(item.get("objective_lines"), list):
            item["objective_lines"] = [str(line)[:64] for line in item["objective_lines"][:4]]
        if isinstance(item.get("objectives"), list):
            item["objectives"] = [
                {**objective, "label": str(objective.get("label", ""))[:24]}
                if isinstance(objective, dict)
                else objective
                for objective in item["objectives"][:4]
            ]
        compact.append(item)
    return compact


def _strip_quest_details(quests: list[dict]) -> list[dict]:
    return [
        {
            key: value
            for key, value in quest.items()
            if key not in ("objective_text", "objective_lines", "objectives")
        }
        if isinstance(quest, dict)
        else quest
        for quest in quests
    ]


def _clip_tail(text: object, limit: int) -> str:
    value = text if isinstance(text, str) else ""
    return value if len(value) <= limit else value[-limit:]


def _clip_middle(text: object, limit: int) -> str:
    value = text if isinstance(text, str) else ""
    if len(value) <= limit:
        return value
    head = max(1, limit * 2 // 3)
    tail = max(1, limit - head - 1)
    return value[:head] + "…" + value[-tail:]


def _compact_journal(events: list[dict], *, limit: int, text_limit: int) -> list[dict]:
    return [
        {**event, "text": _clip_tail(event.get("text"), text_limit)}
        for event in events[-limit:]
        if isinstance(event, dict)
    ]


def _compact_llm(
    llm: dict,
    *,
    active_text: int,
    recent_limit: int,
    recent_text: int,
    input_limit: int,
) -> dict:
    def call(value, text_limit: int) -> dict | None:
        if not isinstance(value, dict):
            return None
        result = {**value, "text": _clip_tail(value.get("text"), text_limit)}
        if isinstance(value.get("input"), str):
            result["input"] = _clip_middle(value["input"], input_limit)
        return result

    recent = llm.get("recent")
    selected = recent[-recent_limit:] if isinstance(recent, list) and recent_limit > 0 else []
    return {
        "active": call(llm.get("active"), active_text),
        "recent": [
            clipped
            for item in selected
            if isinstance(item, dict) and (clipped := call(item, recent_text)) is not None
        ],
    }


async def publish(url: str, report: dict) -> None:
    """One bounded HTTP exchange. No report queue, retries, or lingering writes."""
    endpoint = urlsplit(url)
    if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
        raise ValueError("telemetry URL must be an http:// host without credentials")
    outgoing = dict(report)
    body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("inventory"), dict):
        outgoing["inventory"] = _compact_inventory(outgoing["inventory"])
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("quests"), list):
        outgoing["quests"] = _compact_quests(outgoing["quests"])
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("journal"), list):
        outgoing["journal"] = _compact_journal(outgoing["journal"], limit=20, text_limit=120)
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("llm"), dict):
        outgoing["llm"] = _compact_llm(
            outgoing["llm"],
            active_text=1600,
            recent_limit=3,
            recent_text=700,
            input_limit=1200,
        )
        body = _encode(outgoing)
    if len(body) > 32768 and outgoing.get("inventory") is not None:
        outgoing["inventory"] = None
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("quests"), list):
        outgoing["quests"] = _strip_quest_details(outgoing["quests"])
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("journal"), list):
        outgoing["journal"] = _compact_journal(outgoing["journal"], limit=10, text_limit=80)
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("llm"), dict):
        outgoing["llm"] = _compact_llm(
            outgoing["llm"],
            active_text=600,
            recent_limit=1,
            recent_text=300,
            input_limit=400,
        )
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("journal"), list):
        outgoing["journal"] = None
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(outgoing.get("llm"), dict):
        outgoing["llm"] = _compact_llm(
            outgoing["llm"],
            active_text=200,
            recent_limit=0,
            recent_text=0,
            input_limit=200,
        )
        body = _encode(outgoing)
    if len(body) > 32768:
        raise ValueError("telemetry report exceeds 32 KiB")
    await _post(endpoint, "/api/telemetry", body)


def encode_skill_catalog(guid: str, cards: list[dict]) -> bytes:
    """Fit the published catalog to its own bounded telemetry message."""
    head = _encode({"guid": guid, "total": len(cards)})[:-1] + b',"cards":['
    encoded = []
    size = len(head) + 2
    for card in cards:
        row = _encode(card)
        if size + len(row) + bool(encoded) > 512 * 1024:
            break
        encoded.append(row)
        size += len(row) + (len(encoded) > 1)
    return head + b",".join(encoded) + b"]}"


async def publish_skill_catalog(url: str, body: bytes) -> None:
    endpoint = urlsplit(url)
    if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
        raise ValueError("telemetry URL must be an http:// host without credentials")
    await _post(endpoint, "/api/skill-catalog", body)


async def publish_lifecycle(url: str, guid: str, lifecycle: dict) -> None:
    endpoint = urlsplit(url)
    if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
        raise ValueError("telemetry URL must be an http:// host without credentials")
    outgoing = dict(lifecycle)
    body = _encode({"guid": guid, "lifecycle": outgoing})
    # Keep the active plan and counters when optional histories approach the cap.
    for key, limit in (("episodes", 10), ("world_facts", 16), ("episodes", 5), ("world_facts", 4)):
        if len(body) <= 32768:
            break
        if isinstance(outgoing.get(key), list):
            outgoing[key] = outgoing[key][:limit]
            body = _encode({"guid": guid, "lifecycle": outgoing})
    if len(body) > 32768:
        raise ValueError("lifecycle report exceeds 32 KiB")
    await _post(endpoint, "/api/agent-lifecycle", body)


async def publish_search_preview(url: str, guid: str, preview: dict) -> None:
    endpoint = urlsplit(url)
    if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
        raise ValueError("telemetry URL must be an http:// host without credentials")
    await _post(endpoint, "/api/search-preview", _encode({"guid": guid, "preview": preview}))


async def _post(endpoint, path: str, body: bytes) -> None:
    async with asyncio.timeout(0.5):
        reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port or 80)
        try:
            writer.write(
                (
                    f"POST {path} HTTP/1.1\r\n"
                    f"Host: {endpoint.hostname}\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                ).encode()
                + body
            )
            await writer.drain()
            status = await reader.readline()
            if not status.startswith(b"HTTP/1.1 204 "):
                raise OSError("dashboard rejected telemetry")
        finally:
            writer.close()
            await writer.wait_closed()


async def report_loop(client, url: str) -> None:
    while not client.closed.is_set():
        started = time.monotonic()
        # Drop failures and try the newest state next tick; never queue reports
        # or spam the gameplay journal when the dashboard is unavailable.
        with contextlib.suppress(OSError, TimeoutError, ValueError):
            await publish(url, snapshot(client))
        await asyncio.sleep(max(0, 1.0 - (time.monotonic() - started)))

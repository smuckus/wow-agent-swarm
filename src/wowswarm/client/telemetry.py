"""Best-effort observation reports; never query the game or queue old snapshots."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import time
from urllib.parse import urlsplit

from wowswarm.client.objects import F


def snapshot(client) -> dict:
    character = client.character
    me = client.objects.get(client.guid)
    fields = me.fields if me else {}
    quests = []
    # Reuse the client's already-observed quest log. This sends no game requests.
    for entry in client.quest_log.values():
        quest = dict(entry)
        known = client.quests.get(quest["quest_id"], {})
        if isinstance(known.get("title"), str):
            quest["title"] = known["title"][:512]
        quests.append(quest)
    data = {
        "guid": str(client.guid),
        "name": character.name,
        "race": character.race.name.lower(),
        "class": character.class_type.name.lower(),
        "gender": character.gender.name.lower(),
        "level": fields.get(F.UNIT_LEVEL, character.level),
        "observed_at": time.time(),
        "map": client.map_id,
        "position": client.position.rounded() if client.position else None,
        "stats": me.unit_stats() if me else {},
        "xp": fields.get(F.PLAYER_XP),
        "next_level_xp": fields.get(F.PLAYER_NEXT_LEVEL_XP),
        "quests": quests,
        "inventory": client.inventory_view,
    }
    if isinstance(getattr(client, "agent_status", None), dict):
        data["agent"] = copy.deepcopy(client.agent_status)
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


async def publish(url: str, report: dict) -> None:
    """One bounded HTTP exchange. No report queue, retries, or lingering writes."""
    endpoint = urlsplit(url)
    if endpoint.scheme != "http" or not endpoint.hostname or endpoint.username:
        raise ValueError("telemetry URL must be an http:// host without credentials")
    outgoing = dict(report)
    body = _encode(outgoing)
    agent = outgoing.get("agent")
    if len(body) > 32768 and isinstance(agent, dict) and "policy_preview" in agent:
        # Keep character telemetry flowing when the source preview cannot fit.
        agent = {key: value for key, value in agent.items() if key != "policy_preview"}
        outgoing["agent"] = agent
        body = _encode(outgoing)
    if len(body) > 32768 and isinstance(agent, dict) and agent.get("reasoning"):
        # Keep the newest reasoning entries if the full bounded journal is still too large.
        for limit in (3, 1, 0):
            trimmed = dict(agent)
            trimmed["reasoning"] = agent["reasoning"][-limit:] if limit else []
            outgoing["agent"] = trimmed
            body = _encode(outgoing)
            if len(body) <= 32768:
                break
    if len(body) > 32768 and isinstance(outgoing.get("inventory"), dict):
        outgoing["inventory"] = _compact_inventory(outgoing["inventory"])
        body = _encode(outgoing)
    if len(body) > 32768 and outgoing.get("inventory") is not None:
        outgoing["inventory"] = None
        body = _encode(outgoing)
    if len(body) > 32768:
        raise ValueError("telemetry report exceeds 32 KiB")
    async with asyncio.timeout(0.5):
        reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port or 80)
        try:
            writer.write(
                (
                    "POST /api/telemetry HTTP/1.1\r\n"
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

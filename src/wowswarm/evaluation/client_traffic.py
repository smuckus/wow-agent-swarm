"""Compare isolated VMaNGOS session logs without publishing raw packet payloads."""

import math
import struct
from collections import Counter
from statistics import median

import wow_world_messages.vanilla as wm

from wowswarm.client import packets

_HEADER = struct.Struct("<3sHH40x")
_RECORD = struct.Struct("<BIII")
_STATUS = 0x183


def messages(data: bytes):
    """Read a VMaNGOS SniffFile. PKT 2.1 uses different opcode widths by direction."""
    if len(data) < _HEADER.size or _HEADER.unpack_from(data) != (b"PKT", 0x201, 5875):
        raise ValueError("Expected PKT 2.1 from client build 5875")
    offset = _HEADER.size
    while offset < len(data):
        if len(data) - offset < _RECORD.size:
            raise ValueError("Truncated packet header")
        direction, _, received, size = _RECORD.unpack_from(data, offset)
        offset += _RECORD.size
        width = 4 if direction == 0 else 2
        if direction not in (0, 255) or size < width or size > len(data) - offset:
            raise ValueError("Invalid packet record")
        opcode = int.from_bytes(data[offset : offset + width], "little")
        yield direction == 0, opcode, received, data[offset + width : offset + size]
        offset += size


def summarize(data: bytes, entry: int) -> dict:
    """Bucket by server teleport, excluding unrelated payloads and player identities."""
    phases = []
    for client, op, _, body in messages(data):
        if not client and op == packets.MSG_MOVE_TELEPORT_ACK:
            phases.append({"requests": Counter(), "status_queries": 0, "target_status": []})
        if not phases:
            continue
        phase = phases[-1]
        if client:
            cls = wm.client_opcodes.get(op)
            phase["requests"][cls.__name__ if cls else f"0x{op:03x}"] += 1
        if (client and op == packets.CMSG_QUESTGIVER_STATUS_QUERY) or (
            not client and op == _STATUS
        ):
            if len(body) != (8 if client else 12):
                raise ValueError("Unexpected questgiver status layout")
            guid = int.from_bytes(body[:8], "little")
            if (guid >> 24) & 0xFFFFFF == entry:
                if client:
                    phase["status_queries"] += 1
                else:
                    status = wm.QuestGiverStatus(int.from_bytes(body[8:], "little"))
                    phase["target_status"].append(status.name.lower())
    return {"entry": entry, "phases": phases}


def compare(headless, native, entry):
    left, right = summarize(headless, entry), summarize(native, entry)
    if not left["phases"] or len(left["phases"]) != len(right["phases"]):
        raise ValueError("Expected matching server teleport boundaries")
    changes = []
    for a, b in zip(left["phases"], right["phases"], strict=True):
        changes.append(
            {
                "extra_native": b["requests"] - a["requests"],
                "extra_headless": a["requests"] - b["requests"],
            }
        )
    return {"headless": left, "native": right, "request_deltas": changes}


_STOP_TURN = 0x0BE
_GROUND = struct.Struct("<IIffffI")


def runs(data: bytes) -> list[dict]:
    """Decode forward runs and intervening stationary turns on the test course."""
    legs = []
    active = None
    for client, op, received, body in messages(data):
        if not client or op not in (
            packets.MSG_MOVE_START_FORWARD,
            packets.MSG_MOVE_HEARTBEAT,
            packets.MSG_MOVE_STOP,
            packets.MSG_MOVE_SET_FACING,
            _STOP_TURN,
        ):
            continue
        if len(body) != _GROUND.size:
            raise ValueError("Expected ordinary ground movement")
        _, stamp, x, y, z, facing, _ = _GROUND.unpack(body)
        if op == packets.MSG_MOVE_START_FORWARD:
            if active is not None:
                raise ValueError("Overlapping movement legs")
            active = {"start": [x, y, z], "server_intervals_ms": [], "client_intervals_ms": []}
            first = previous = stamp
            last_received = received
        elif op in (_STOP_TURN, packets.MSG_MOVE_SET_FACING):
            if active is None and legs:
                legs[-1]["turn"] = facing
        elif active is not None and op == packets.MSG_MOVE_HEARTBEAT:
            active["server_intervals_ms"].append((received - last_received) % 2**32)
            active["client_intervals_ms"].append((stamp - previous) % 2**32)
            previous, last_received = stamp, received
        elif active is not None:
            active.update(stop=[x, y, z], ms=(stamp - first) % 2**32)
            legs.append(active)
            active = None
    if active is not None:
        raise ValueError("Unfinished movement leg")
    return legs


def _course(data):
    legs = runs(data)
    if not legs:
        raise ValueError("No forward movement")
    gaps = [ms for leg in legs for ms in leg["server_intervals_ms"]]
    sent, received = Counter(), Counter()
    queries = {"before": [], "during": []}
    unique_givers = set()
    statuses = []
    templates = []
    phase = "before"
    for client, op, _, body in messages(data):
        table = wm.client_opcodes if client else wm.server_opcodes
        cls = table.get(op)
        name = cls.__name__ if cls else f"0x{op:03x}"
        (sent if client else received)[name] += 1
        if client and op == packets.MSG_MOVE_START_FORWARD:
            phase = "during"
        if client and op == packets.CMSG_QUESTGIVER_STATUS_QUERY:
            unique_givers.add(int.from_bytes(body, "little"))
            queries[phase].append((int.from_bytes(body, "little") >> 24) & 0xFFFFFF)
        if not client and op == _STATUS:
            guid, status = struct.unpack("<QI", body)
            statuses.append([(guid >> 24) & 0xFFFFFF, wm.QuestGiverStatus(status).name.lower()])
        if client and op == packets.CMSG_CREATURE_QUERY:
            templates.append(int.from_bytes(body[:4], "little"))
    return {
        "runs": legs,
        "forward_ms": sum(leg["ms"] for leg in legs),
        "yards": sum(math.dist(leg["start"][:2], leg["stop"][:2]) for leg in legs),
        "median_arrival_interval_ms": median(gaps) if gaps else None,
        "unique_givers": len(unique_givers),
        "statuses": statuses,
        "creature_templates": templates,
        "sent": sent,
        "received": received,
        "queried_entries": queries,
    }


def compare_movement(headless: bytes, native: bytes) -> dict:
    left, right = _course(headless), _course(native)
    pairs = list(zip(left["runs"], right["runs"], strict=True))
    return {
        "headless": left,
        "native": right,
        "max_stop_error_yd": max(math.dist(a["stop"], b["stop"]) for a, b in pairs),
        "max_start_xy_error_yd": max(math.dist(a["start"][:2], b["start"][:2]) for a, b in pairs),
    }

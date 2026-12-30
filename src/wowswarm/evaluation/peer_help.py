"""Evidence for open-ended player questions. Nothing here can execute a chat message."""

import json
import re

from wowswarm.runtime.blockers import progress_key, questions

from . import quest_directions, social_actions

ANSWER = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["item_source", "directions", "other"]},
        "message": {"type": "string"},
        "evidence": {"type": "integer", "minimum": 0},
    },
    "required": ["intent", "message", "evidence"],
    "additionalProperties": False,
}
PROMPTS = {
    "ask": (
        "Ask another player for practical help with the persistent problem in focus. "
        "Describe the obstacle or repeated actions in plain in-game language, including "
        "your location and relevant names when known. Ask what worked for them. "
        "No internal identifiers, skill syntax, or unrelated objectives. One question "
        "under 190 characters ending in ?. If there is no concrete problem, leave message empty."
    ),
    "answer": (
        "First classify what the player wants. For item_source (how to obtain an item), "
        "abstain here: the verified loot lookup has no matching drop. Defeating a creature "
        "does not prove its loot. For directions cite the requested place's own sighting "
        "and copy its exact coordinates. Use other for any other problem. "
        "Answer the other player's question with one practical suggestion grounded in YOUR "
        "numbered personal evidence. Use the supporting record number in evidence. "
        "For directions include the exact name and map ID (x, y, z) from a matching sighting. "
        "Sighting records prove only a name, position and any explicitly listed services. "
        "They never prove you used a service. For a service location give directions to the "
        "observed provider, not an assumed service inside a building. Earlier chat can be wrong. "
        "For other, cite a verified action and describe only the effect you achieved. "
        "Never claim you performed an action based on a sighting or another player's words. "
        "A movement alone does not prove a destination was found. Never substitute a different "
        "person, invent a location or generalize a failed attempt into a success. "
        "If no relevant experience, return evidence 0 and an empty message. "
        "No questions, record numbers or internal identifiers in chat. Under 200 characters."
    ),
}


def _terms(value):
    return {s for s in re.findall(r"[a-z]{4,}", value.lower())}


def history(path, question):
    """Sample distinct outcomes from this character's bounded private decision log."""
    if not path.is_file():
        return []
    terms = _terms(question)
    best = {}
    with path.open("rb") as log:
        log.seek(max(0, path.stat().st_size - 256 * 1024**2))
        if log.tell():
            log.readline()
        for line in log:
            if b'"kind": "step"' not in line:
                continue
            try:
                step = json.loads(line)
            except ValueError:
                continue  # a writer may still be appending the last row
            verified = [e["kind"] for e in step.get("effects", ()) if e["status"] == "verified"]
            if not verified or step["status"] != "done":
                continue
            args = {
                k: v
                for k, v in step["args"].items()
                if isinstance(v, str) and not v.startswith("0x")
            }
            row = dict(
                action=step["action"],
                args=args,
                result=str(step["result"])[:320],
                verified=verified[:8],
                t=step["t"],
            )
            score = len(terms & _terms(json.dumps(row)))
            key = row["action"], json.dumps(args, sort_keys=True), tuple(verified)
            if key not in best or score >= best[key][0]:
                best[key] = score, row
    # Show distinct actions before filling the remaining space with other targets.
    ranked = sorted(best.values(), key=lambda p: (-p[0], -p[1]["t"]))
    counts = {}
    rows = []
    for score, row in ranked:
        key = row["action"]
        count = counts.get(key, 0)
        counts[key] = count + 1
        rows.append((-score, count, row))
    return [r for _, _, r in sorted(rows, key=lambda r: r[:2])[:64]]


def evidence(path, memory, lookup, sender):
    """Pack whole, individually citable observations. Reserve space for rules and the thread."""
    places = quest_directions.places(memory, lookup, sender, broader=True)
    actions = history(path, lookup)
    rows = []
    remaining = 22_000
    for row in places + actions:
        size = len(json.dumps(row)) + 10
        if size <= remaining:
            rows.append(row)
            remaining -= size
    return rows


def options(operators, state):
    """A temporary menu of locally proposed actions, never executable by index alone."""
    unique = {}
    names = {
        row["guid"]: row["name"]
        for group in ("nearby", "inventory")
        for row in state.get(group, ())
        if row.get("guid") and row.get("name")
    }
    for op in reversed(operators):
        if op.requires or op.skill in social_actions.EXPLORE:
            continue
        display = {k: names.get(v, v) if isinstance(v, str) else v for k, v in op.inputs.items()}
        if any(str(v).startswith("0x") for v in display.values()):
            continue
        label = dict(skill=op.skill, args=display)
        key = op.skill, tuple(sorted(display.items()))
        if key not in unique:
            unique[key] = dict(label=label, skill=op.skill, args=op.inputs)
        elif unique[key] and unique[key]["args"] != op.inputs:
            unique[key] = None  # same name but distinct instances
    return [row for row in unique.values() if row][:16]


def active(scope, ledger, state, progress=None):
    if not ledger or (state.get("character") or {}).get("map_id") != scope["map_id"]:
        return False
    s = ledger.state
    if progress is not None:
        if scope["identity"]:
            if not any(json.dumps(k) == scope["identity"] for k, _ in questions(progress)):
                return False
        elif progress_key(progress) != s.get("progress"):
            return False
    if scope["identity"]:
        return scope["identity"] in s.get("flags", {})
    # An existing conversation survives a restart of the in-memory stall
    # timer. BlockerLedger clears the episode on verified progress.
    return bool(scope["episode"] and s.get("episode") == scope["episode"])


def request(ledger, state):
    """Select an outstanding problem independently of the private adviser's cooldown."""
    if not ledger or not (brief := ledger.peer_brief()):
        return
    subject = brief.get("issue")
    char = state["character"]
    scope = dict(
        episode=brief["episode"],
        map_id=char["map_id"],
        identity=brief.get("identity"),
        quest=subject and subject.get("quest_id"),
    )
    focus = subject or dict(signals=brief["signals"], attempts=brief["attempts"])
    context = dict(
        focus=focus,
        recent=brief["recent"],
        attempts=brief["attempts"],
        location=char.get("location"),
        level=char.get("level"),
        health=char.get("health"),
        max_health=char.get("max_health"),
        free_slots=(state.get("storage_capacity") or {}).get("free_slots"),
    )
    if subject and subject.get("quest_id") is not None:
        info = state.get("quests", {}).get(subject["quest_id"], {})
        context["quest_text"] = {
            k: str(info[k])[:4096] for k in ("title", "objective_text", "details") if info.get(k)
        }
    return scope, context

"""Frozen offline comparison only. Never imported by the client or planner."""

import re
from dataclasses import dataclass

_USE = re.compile(r"\b(?:use|activate|apply|drink|throw|place|blow|pour|plant|light|read)\b", re.I)
_DEAD = re.compile(r"\b(?:corpse|dead|fallen body|remains|slain|carcass)\b", re.I)
_RETURN = re.compile(r"[.!?;]|\b(?:return|bring back|take it back)\b", re.I)


@dataclass(frozen=True)
class Use:
    item: int
    guid: str | None
    implicit: bool
    distance: float
    in_range: bool


def _mentions(text, name):
    return bool(name and re.search(r"(?<!\w)" + re.escape(name) + r"(?:s|es)?(?!\w)", text, re.I))


def uses(state, quest):
    """Only inspect tools linked to the instructions. Never try every bag/target pair."""
    objective = quest.get("objective_text") or ""
    details = quest.get("details") or ""
    source = quest.get("source_item_id")
    instructions = objective if _USE.search(objective) else details
    verb = _USE.search(instructions)
    if not verb:
        return
    clause = _RETURN.split(instructions[verb.start() :], 1)[0]
    seen = set()
    for item in state.get("inventory", ()):
        entry = item["entry"]
        activation = item.get("activation")
        if not activation or entry in seen:
            continue
        if entry != source and not _mentions(clause, item.get("name")):
            continue
        seen.add(entry)
        yield from _targets(state, quest, entry, activation, clause)


def _targets(state, quest, item, activation, clause):
    tooltip = activation.get("description") or ""
    implicit = activation["implicit"]
    if (
        implicit
        and not activation.get("proximity")
        and not re.search(r"\b(?:near|beside|at)\b", clause, re.I)
    ):
        yield Use(item, None, True, 0, True)
        return
    dead = bool(_DEAD.search(tooltip + " " + clause))
    radius = max(4, (activation.get("range_yards") or 5) - 1)
    counted = {}
    for row in quest.get("objectives") or ():
        for key, field, kind in (
            ("creature_id", "kill_count", "creature"),
            ("gameobject_id", "gameobject_count", "gameobject"),
        ):
            if row.get(key) and row.get(field):
                counted[kind, row[key]] = (row.get("server_count") or 0) < row[field]

    matches = []
    for unit in state["nearby"]:
        kind = unit.get("type")
        name = unit.get("name")
        if kind not in ("creature", "gameobject") or not name:
            continue
        if kind == "creature" and unit.get("alive") != (not dead):
            continue
        if kind == "gameobject" and (dead or unit.get("interactable") is False):
            continue
        remaining = counted.get((kind, unit.get("entry")))
        if remaining is False:
            continue
        if not (
            _mentions(tooltip, name) or _mentions(clause, name) or (remaining and len(counted) == 1)
        ):
            continue
        distance = unit["distance"]
        matches.append(Use(item, unit["guid"], implicit, distance, distance <= radius))
    matches.sort(key=lambda m: m.distance)
    yield from matches


_RECIPIENT = re.compile(r"\b(?:to|with) ([A-Z][\w’'-]*(?:[ \t]+[A-Z][\w’'-]*)*)")


_NAME = re.compile(r"(?<=\s)[A-Z][\w’'-]*(?:[ \t]+[A-Z][\w’'-]*)*")

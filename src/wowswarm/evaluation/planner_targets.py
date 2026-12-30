"""Resolve planner targets and retain only rejections supported by current observations."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from wowswarm.client.factions import combat_target_blocker
from wowswarm.reference.matching import numeric_reference, ranked_name_matches

from .quest_skills import is_loot_target

ENTITY_ACTIONS = frozenset({"approach_known_target", "talk", "loot", "fight", "engage"})
OPTIONAL_ENTITY_ACTIONS = frozenset({"use", "cast"})


def _name(value: str) -> str:
    return " ".join(value.casefold().split())


def entity_targets(action, snapshot, choices):
    allowed = {_name(choice) for choice in choices if isinstance(choice, str)}
    for unit in snapshot["nearby"]:
        kind = unit.get("type")
        alive = unit.get("alive", kind == "gameobject")
        name = _name(unit.get("name") or "")
        if action in {"fight", "engage", "cast"}:
            eligible = alive and kind in {"creature", "player"}
            if action in {"fight", "engage"} and combat_target_blocker(unit):
                continue
        elif action == "use":
            eligible = True
        elif action == "loot":
            eligible = is_loot_target(unit)
        elif action == "talk":
            eligible = alive and kind == "creature" and unit.get("npc_flags") != 0
        else:
            eligible = alive and kind in {"creature", "gameobject", "player"}
        if eligible and (action in {"fight", "engage", "cast", "use", "loot"} or name in allowed):
            yield unit


def target_options(action, snapshot, choices):
    units = (
        list(entity_targets(action, snapshot, choices))
        if action in ENTITY_ACTIONS | OPTIONAL_ENTITY_ACTIONS
        else []
    )
    options = {unit["guid"]: (unit.get("name") or unit["guid"],) for unit in units}
    if action == "approach_known_target":
        # A corpse can be approached for an item interaction. Keep it
        # addressable only by exact identity so living names stay unambiguous.
        for unit in snapshot["nearby"]:
            if unit.get("type") == "creature" and unit.get("alive") is False:
                options[unit["guid"]] = (unit["guid"],)
    entity_names = {_name(aliases[0]) for aliases in options.values()}
    options.update(
        (choice, (choice,))
        for choice in choices
        if isinstance(choice, str) and _name(choice) not in entity_names
    )
    return options


def target_schema_options(options):
    counts = {}
    for (alias,) in options.values():
        counts[_name(alias)] = counts.get(_name(alias), 0) + 1
    return [
        alias if counts[_name(alias)] == 1 else identity for identity, (alias,) in options.items()
    ]


@dataclass(frozen=True)
class TargetMatch:
    identities: tuple[str, ...]

    @property
    def target(self):
        return self.identities[0] if len(self.identities) == 1 else None


def resolve_target(value, options):
    text = _name(value)
    if text.startswith("0x") or (number := numeric_reference(text)) is not None:
        return TargetMatch(
            tuple(
                identity
                for identity in options
                if identity.casefold() == text
                or (
                    not text.startswith("0x")
                    and identity.startswith("0x")
                    and int(identity, 16) == number
                )
            )
        )
    identities = tuple(options)
    matches = ranked_name_matches(value, options.values())
    return TargetMatch(tuple(sorted(identities[index] for index in matches)))


@dataclass(frozen=True)
class RejectedTarget:
    action: str
    field: str
    selector: str
    map_id: int
    identities: tuple[str, ...]
    feedback: str


class RejectedTargets:
    def __init__(self, path: Path | None = None):
        self._path = path
        self._rows: dict[tuple, RejectedTarget] = {}
        if path is not None and path.exists():
            for record in json.loads(path.read_text()):
                record["identities"] = tuple(record["identities"])
                row = RejectedTarget(**record)
                self._rows[self._key(row)] = row

    @staticmethod
    def _key(row):
        return (row.action, row.field, row.map_id, row.identities or _name(row.selector))

    def _save(self):
        if self._path is not None:
            pending = self._path.with_suffix(".tmp")
            pending.write_text(json.dumps([asdict(row) for row in self._rows.values()]))
            pending.replace(self._path)

    def remember(self, action, field, selector, map_id, match, feedback):
        row = RejectedTarget(action, field, selector, map_id, match.identities, feedback)
        key = self._key(row)
        previous = self._rows.pop(key, None)
        self._rows[key] = row
        if len(self._rows) > 16:
            del self._rows[next(iter(self._rows))]
        if previous != row:
            self._save()
        return previous is not None

    def active(self, snapshot, observed_inputs):
        original_size = len(self._rows)
        current = []
        for key, row in tuple(self._rows.items()):
            field, choices = observed_inputs.get(row.action, (row.field, ()))
            options = target_options(row.action, snapshot, choices if field == row.field else ())
            match = resolve_target(row.selector, options)
            if (
                row.map_id != snapshot["character"]["map_id"]
                or match.target is not None
                or match.identities != row.identities
            ):
                del self._rows[key]
            else:
                current.append(row)
        if len(current) < original_size:
            self._save()
        return current

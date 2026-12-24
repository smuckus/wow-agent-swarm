"""Short references to specific player-observed creatures."""

import json
import re
from pathlib import Path

from wowswarm.client.factions import combat_target_blocker

from .quest_skills import active_attackers

MOB_TAG_ACTIONS = frozenset({"fight", "engage"})


def is_mob_tag(value: str) -> bool:
    return re.fullmatch(r"M[0-9]+", value.strip(), re.IGNORECASE | re.ASCII) is not None


def _living_creature(unit: dict) -> bool:
    return unit.get("type") == "creature" and unit.get("alive") is True


class MobLabels:
    """Offer stable tags for one runtime and never reuse a tag after restart."""

    def __init__(self, sequence_path: Path) -> None:
        self._sequence_path = sequence_path
        self._sequence = int(sequence_path.read_text()) if sequence_path.exists() else 0
        self._labels: dict[str, str] = {}
        self._offered: dict[str, str] = {}

    def offer(self, snapshot: dict) -> list[dict]:
        attackers = {unit["guid"] for unit in active_attackers(snapshot)}
        candidates = sorted(
            (
                unit
                for unit in snapshot["nearby"]
                if _living_creature(unit)
                and unit.get("name")
                and unit.get("position")
                and not combat_target_blocker(unit)
            ),
            key=lambda unit: (unit["guid"] not in attackers, unit["distance"]),
        )[:12]
        before = self._sequence
        self._offered = {}
        rows = []
        for unit in candidates:
            guid = unit["guid"]
            if guid not in self._labels:
                self._sequence += 1
                self._labels[guid] = f"M{self._sequence}"
            label = self._labels[guid]
            self._offered[label] = guid
            rows.append(
                {
                    "tag": label,
                    "name": unit["name"],
                    "yards": unit["distance"],
                    "level": unit.get("level"),
                    "reaction": unit.get("static_faction_reaction"),
                    "attacking_you": guid in attackers,
                }
            )
        if self._sequence != before:
            pending = self._sequence_path.with_suffix(".tmp")
            pending.write_text(str(self._sequence))
            pending.replace(self._sequence_path)
        return rows

    def retain_prompt_tags(self, messages: list[dict]) -> None:
        """Drop tags whose rows did not fit in the submitted prompt."""
        context = json.loads(messages[-1]["content"])
        tags = {row["tag"] for row in context.get("task_observations", {}).get("mob_targets", ())}
        self._offered = {tag: guid for tag, guid in self._offered.items() if tag in tags}

    def resolve(self, tag: str, snapshot: dict) -> str | None:
        guid = self._offered.get(tag.strip().upper())
        if guid and any(
            unit.get("guid") == guid and _living_creature(unit) and not combat_target_blocker(unit)
            for unit in snapshot["nearby"]
        ):
            return guid
        return None

    def tag_for(self, guid: str) -> str | None:
        tag = self._labels.get(guid)
        return tag if tag in self._offered else None

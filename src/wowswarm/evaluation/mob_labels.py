"""Short references to specific player-observed creatures and containers."""

import json
import re
from pathlib import Path

from wowswarm.client.factions import combat_target_blocker

from .quest_skills import active_attackers, is_loot_target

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
        self._loot: dict[str, str] = {}

    def _label(self, unit: dict) -> str:
        guid = unit["guid"]
        if guid not in self._labels:
            self._sequence += 1
            prefix = "C" if unit.get("type") == "gameobject" else "M"
            self._labels[guid] = f"{prefix}{self._sequence}"
        return self._labels[guid]

    def _persist_sequence(self, before: int) -> None:
        if self._sequence != before:
            pending = self._sequence_path.with_suffix(".tmp")
            pending.write_text(str(self._sequence))
            pending.replace(self._sequence_path)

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
            label = self._label(unit)
            self._offered[label] = guid
            rows.append(
                {
                    "tag": label,
                    "name": unit["name"],
                    "yards": unit["distance"],
                    "level": unit.get("level"),
                    "reaction": unit.get("static_faction_reaction"),
                    "attacking_you": guid in attackers,
                    **({"claim": unit["claim"]} if unit.get("claim") else {}),
                    **({"skull": True} if unit.get("skull") else {}),
                }
            )
        self._persist_sequence(before)
        return rows

    def offer_loot(self, snapshot: dict) -> list[dict]:
        """Keep the creature's tag on its corpse. Show containers as a different kind."""
        candidates = sorted(
            (u for u in snapshot["nearby"] if u.get("name") and is_loot_target(u)),
            key=lambda u: (u.get("type") == "gameobject", u["distance"]),
        )
        before = self._sequence
        self._loot = {}
        rows = []
        for unit in candidates[:12]:
            kind = "container" if unit.get("type") == "gameobject" else "corpse"
            target = f"{self._label(unit)} ({kind}, {unit['name']})"
            self._loot[target] = unit["guid"]
            rows.append({"target": target, "yards": unit["distance"]})
        self._persist_sequence(before)
        return rows

    def resolve_loot(self, value: str, snapshot: dict) -> str | None:
        """Resolve only this prompt's exact loot reference, then recheck eligibility."""
        key = value.strip().casefold()
        for target, guid in self._loot.items():
            if key not in (target.casefold(), target.split()[0].casefold()):
                continue
            if any(u.get("guid") == guid and is_loot_target(u) for u in snapshot["nearby"]):
                return guid
        return None

    def retain_prompt_tags(self, messages: list[dict]) -> list[str]:
        """Drop tags whose rows did not fit in the submitted prompt."""
        context = json.loads(messages[-1]["content"])
        task = context.get("task_observations", {})
        tags = {row["tag"] for row in task.get("mob_targets", ())}
        loot = {row["target"] for row in task.get("loot_targets", ())}
        # A ranked action can fit even when its duplicate target row is trimmed.
        # Only retain references actually offered in the current snapshot.
        for option in task.get("action_consequences", ()):
            choice = option.get("choice", {})
            if choice.get("action") == "fight":
                tags.add(choice.get("target"))
            if choice.get("action") == "loot":
                loot.add(choice.get("target"))
        self._offered = {tag: guid for tag, guid in self._offered.items() if tag in tags}
        self._loot = {target: guid for target, guid in self._loot.items() if target in loot}
        return list(self._loot)

    def resolve(self, tag: str, snapshot: dict) -> str | None:
        guid = self._offered.get(tag.strip().upper())
        if guid and any(
            unit.get("guid") == guid and _living_creature(unit) and not combat_target_blocker(unit)
            for unit in snapshot["nearby"]
        ):
            return guid
        return None

    def eligible_tags(self, deferred=()):
        return [tag for tag, guid in self._offered.items() if guid not in deferred]

    def tag_for(self, guid: str) -> str | None:
        tag = self._labels.get(guid)
        return tag if tag in self._offered else None

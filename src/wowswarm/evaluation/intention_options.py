"""Compile human-readable evidence choices from this client's observations."""

from __future__ import annotations

from wowswarm.runtime.context import quest_labels
from wowswarm.runtime.intentions import INTENTION_SCHEMA, evaluate_condition, parse_intention


def gear_proofs(snapshot, slots=None):
    for item in snapshot.get("equipment", ()):
        if not item or not (slot := item.get("slot_name")) or not (guid := item.get("guid")):
            continue
        if slots is not None and slot not in slots:
            continue
        yield f"replace {slot}", ["equipment", slot, "guid"], "change"
        if item.get("durability") is not None and item["durability"] < (
            item.get("max_durability") or 0
        ):
            # A different item in the same slot is not a repair.
            yield f"repair {slot}", ["equipment", str(guid), "durability"], "increase"


class IntentionOptions:
    """Freeze selectors per planner call so names cannot rebind during inference."""

    def __init__(self, snapshot: dict, *, grounded=False):
        self.grounded = grounded
        self.conditions = {}
        self.proofs = {}
        self._condition("in combat", ["character", "in_combat"], value=True)
        self._condition("dead", ["character", "alive"], value=False)
        self._condition("dialog open", ["dialog"])
        if not snapshot.get("dialog"):
            self._proof("dialog opened", ["dialog"], "change")
        self._proof("level increased", ["character", "level"])
        self._proof("XP gained", ["character", "xp"])
        self._proof("area changed", ["character", "location", "area_id"], "change")
        self._proof("zone changed", ["character", "location", "zone_id"], "change")
        self._proof("money increased", ["character", "money"])
        for label, path, op in gear_proofs(snapshot):
            self._proof(label, path, op)
        labels = quest_labels(snapshot)
        active = snapshot.get("quest_log", {})
        dialog = snapshot.get("dialog") or {}
        offered = [
            row.get("quest_id")
            for row in [dialog, *(dialog.get("quests") or dialog.get("quest_items") or [])]
        ]
        for quest in dict.fromkeys([*offered, *active]):
            if quest not in labels:
                continue
            label = labels[quest]
            path = ["quest_log", str(quest)]
            self._condition("accepted " + label, path)
            self._condition("completed " + label, [*path, "complete"], value=True)
            for event, verb in (
                ("quest_accepted", "accept"),
                ("quest_kill", "credit"),
                ("quest_complete", "complete"),
                ("quest_rewarded", "reward"),
            ):
                if (verb == "accept") == (quest not in active):
                    self._receipt(f"{verb} {label}", event, quest_id=quest)
        for recipe in snapshot.get("recipes", [])[:20]:
            if recipe.get("recipe") and recipe.get("name"):
                self._condition(
                    "can craft " + recipe["name"],
                    ["recipes", str(recipe["recipe"]), "can_craft"],
                    value=True,
                )
                self._receipt("craft " + recipe["name"], "crafted", recipe=recipe["recipe"])
        items = [*snapshot.get("inventory", [])]
        for recipe in snapshot.get("recipes", [])[:20]:
            items.extend(recipe.get("missing_reagents", []))
            items.extend(recipe.get("outputs", []))
        for item in items[:80]:
            entry = item.get("entry") or item.get("item")
            if entry and item.get("name"):
                path = ["inventory", str(entry)]
                self._condition("carry " + item["name"], path)
                self._proof("more " + item["name"], path)
        for u in snapshot.get("nearby", [])[:25]:
            if u.get("name") and u.get("guid"):
                self._condition("visible " + u["name"], ["nearby", u["name"]])

        self.status = {
            name: evaluate_condition(snapshot, condition)["status"]
            for name, condition in self.conditions.items()
        }

    def _condition(self, label, path, **extra):
        self.conditions[label] = dict(path=path, op="equals" if extra else "present", **extra)

    def _proof(self, label, path, op="increase"):
        self.proofs[label] = {"path": path, "op": op}

    def _receipt(self, label, event, **match):
        self.proofs[label] = {"event": event, "match": match}

    def schema(self):
        def conditions(*statuses):
            names = [name for name, state in self.status.items() if state in statuses]
            if not names:
                return {"type": "array", "maxItems": 0}
            return {"type": "array", "maxItems": 3, "items": {"type": "string", "enum": names}}

        schema = {
            **INTENTION_SCHEMA,
            "properties": {
                **INTENTION_SCHEMA["properties"],
                "prerequisites": conditions("confirmed"),
                "reconsider_when": conditions("contradicted", "uncertain"),
                "progress": {"type": "string", "enum": list(self.proofs)},
            },
        }

        if self.grounded:
            del schema["properties"]["objective"]
            schema["required"] = [k for k in schema["required"] if k != "objective"]
        return schema

    def resolve(self, raw):
        if not isinstance(raw, dict):
            raise ValueError("Expected an intention object")
        try:
            return parse_intention(
                {
                    "max_unproven_attempts": 6,
                    **raw,
                    **({"objective": raw["progress"]} if self.grounded else {}),
                    "prerequisites": [self.conditions[name] for name in raw["prerequisites"]],
                    "progress": self.proofs[raw["progress"]],
                    "reconsider_when": [self.conditions[name] for name in raw["reconsider_when"]],
                }
            )
        except (TypeError, KeyError) as exc:
            raise ValueError("Choose intention evidence from this turn's observations") from exc

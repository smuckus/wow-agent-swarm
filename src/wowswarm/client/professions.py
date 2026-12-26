"""Profession skills, learned recipes and gathering nodes.

Profession metadata comes from the local 1.12.1 DBC files (SkillLine.dbc,
SkillLineAbility.dbc, Spell.dbc and Lock.dbc).  The server remains the source of
truth for learned spells, skill values, resource-node availability and the
outcome of every crafting or gathering action.
"""

from __future__ import annotations

import asyncio
import math
import os
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text, reason_name
from wowswarm.client.objects import F
from wowswarm.client.perception import TRACK_RANGE, interaction_blocker
from wowswarm.client.spells import SpellInfo, load_spell_catalog

SKILL_INFO_START = int(F.PLAYER_SKILL_INFO_0_SKILL_0)
MAX_SKILL_SLOTS = 127
SKILL_CATEGORY_PROFESSION = 11
SECONDARY_PROFESSION_SKILL_IDS = frozenset({129, 185, 356})  # First Aid, Cooking, Fishing
ENCHANTING_SKILL_ID = 333
SKINNING_SKILL_ID = 393
FISHING_SKILL_ID = 356
HERBALISM_TRACKING_SPELL = 2383  # Find Herbs
MINING_TRACKING_SPELL = 2580  # Find Minerals
TRACKING_SPELLS = {
    182: HERBALISM_TRACKING_SPELL,
    186: MINING_TRACKING_SPELL,
}
TRACKING_RESOURCE_KEYS = {182: "herbs", 186: "minerals"}
HERBALISM_TRACKING_MASK = 1 << 1  # Find Herbs has resource misc value 2.
MINING_TRACKING_MASK = 1 << 2  # Find Minerals has resource misc value 3.
DISENCHANT_SPELL = 13262
FISHING_EFFECT = 50
FISHING_NODE_TYPE = 17
SKINNING_EFFECT = 95
LOCK_KEY_SKILL = 2
LOCKTYPE_HERBALISM = 2
LOCKTYPE_MINING = 3
OPEN_LOCK_EFFECT = 33
CREATE_ITEM_EFFECT = 24
GATHERING_LOCK_TYPES = {LOCKTYPE_HERBALISM, LOCKTYPE_MINING}


@dataclass(frozen=True)
class SkillLineInfo:
    id: int
    name: str
    category_id: int


@dataclass(frozen=True)
class SkillAbilityInfo:
    skill_id: int
    spell_id: int
    required_skill: int
    max_skill: int
    min_skill: int
    learn_on_get_skill: int


@dataclass(frozen=True)
class LockCase:
    type: int
    index: int
    required_skill: int


@dataclass(frozen=True)
class LockInfo:
    id: int
    cases: tuple[LockCase, ...]


@dataclass(frozen=True)
class RecipeInfo:
    spell_id: int
    skill_id: int
    name: str
    outputs: tuple[tuple[int, int], ...]
    reagents: tuple[tuple[int, int], ...]
    required_skill: int
    max_skill: int
    min_skill: int


@dataclass(frozen=True)
class ProfessionCatalog:
    skills: dict[int, SkillLineInfo]
    abilities_by_spell: dict[int, tuple[SkillAbilityInfo, ...]]
    recipes: dict[int, RecipeInfo]
    locks: dict[int, LockInfo]
    spells: dict[int, SpellInfo]

    def recipe(self, spell_id: int) -> RecipeInfo | None:
        return self.recipes.get(spell_id)

    def skill(self, skill_id: int) -> SkillLineInfo | None:
        return self.skills.get(skill_id)


EMPTY_CATALOG = ProfessionCatalog({}, {}, {}, {}, {})


def _read_string(strings: bytes, offset: int) -> str:
    if offset <= 0 or offset >= len(strings):
        return ""
    end = strings.find(b"\0", offset)
    if end < 0:
        return ""
    return strings[offset:end].decode("utf-8", "replace")


def _read_dbc(path: Path, minimum_fields: int) -> tuple[list[tuple[int, ...]], bytes]:
    data = path.read_bytes()
    magic, count, fields, size, string_size = struct.unpack_from("<4s4I", data)
    strings_start = 20 + count * size
    if (
        magic != b"WDBC"
        or fields < minimum_fields
        or size != fields * 4
        or strings_start + string_size != len(data)
    ):
        raise ValueError(f"expected a 1.12.1 DBC: {path.name}")
    rows = [struct.unpack_from(f"<{fields}I", data, 20 + index * size) for index in range(count)]
    return rows, data[strings_start:]


def _signed16(value: int) -> int:
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


def _dbc_path(filename: str, data_dir: str | None) -> Path | None:
    root_text = data_dir or os.environ.get("WOWSWARM_DATA_DIR")
    if not root_text:
        return None
    root = Path(root_text)
    for relative in (
        Path("mangosd/extracted-data/5875/dbc"),
        Path("extracted-data/5875/dbc"),
        Path("5875/dbc"),
    ):
        candidate = root / relative / filename
        if candidate.is_file():
            return candidate
    return None


def read_profession_catalog(
    spell_catalog: dict[int, SpellInfo],
    skill_line_path: Path,
    skill_ability_path: Path,
    lock_path: Path,
) -> ProfessionCatalog:
    skill_rows, skill_strings = _read_dbc(skill_line_path, 22)
    skills = {
        int(row[0]): SkillLineInfo(
            id=int(row[0]),
            name=_read_string(skill_strings, int(row[3])),
            category_id=int(row[1]),
        )
        for row in skill_rows
    }

    ability_rows, _ = _read_dbc(skill_ability_path, 15)
    abilities_by_spell: dict[int, list[SkillAbilityInfo]] = {}
    for row in ability_rows:
        ability = SkillAbilityInfo(
            skill_id=int(row[1]),
            spell_id=int(row[2]),
            required_skill=int(row[7]),
            max_skill=int(row[10]),
            min_skill=int(row[11]),
            learn_on_get_skill=int(row[9]),
        )
        if ability.skill_id:
            abilities_by_spell.setdefault(ability.spell_id, []).append(ability)

    lock_rows, _ = _read_dbc(lock_path, 33)
    locks = {}
    for row in lock_rows:
        cases = tuple(
            LockCase(
                type=int(row[1 + index]),
                index=int(row[9 + index]),
                required_skill=int(row[17 + index]),
            )
            for index in range(8)
            if int(row[1 + index])
        )
        locks[int(row[0])] = LockInfo(id=int(row[0]), cases=cases)

    recipes: dict[int, RecipeInfo] = {}
    normalized_abilities = {
        spell_id: tuple(sorted(entries, key=lambda item: item.skill_id))
        for spell_id, entries in abilities_by_spell.items()
    }
    for spell_id, spell in spell_catalog.items():
        if not spell.outputs or not spell.reagents:
            continue
        for ability in normalized_abilities.get(spell_id, ()):
            if ability.skill_id not in skills:
                continue
            recipes[spell_id] = RecipeInfo(
                spell_id=spell_id,
                skill_id=ability.skill_id,
                name=spell.name,
                outputs=spell.outputs,
                reagents=spell.reagents,
                required_skill=ability.required_skill,
                max_skill=ability.max_skill,
                min_skill=ability.min_skill,
            )
            break

    return ProfessionCatalog(
        skills=skills,
        abilities_by_spell=normalized_abilities,
        recipes=recipes,
        locks=locks,
        spells=spell_catalog,
    )


@lru_cache(maxsize=8)
def _cached_profession_catalog(
    skill_path: str,
    ability_path: str,
    lock_path: str,
    data_dir: str,
    _mtimes: tuple[int, int, int],
) -> ProfessionCatalog:
    return read_profession_catalog(
        load_spell_catalog(data_dir),
        Path(skill_path),
        Path(ability_path),
        Path(lock_path),
    )


def load_profession_catalog(data_dir: str | None = None) -> ProfessionCatalog:
    paths = [
        _dbc_path(name, data_dir) for name in ("SkillLine.dbc", "SkillLineAbility.dbc", "Lock.dbc")
    ]
    if any(path is None for path in paths):
        return EMPTY_CATALOG
    resolved = [path.resolve() for path in paths]
    try:
        mtimes = tuple(path.stat().st_mtime_ns for path in resolved)
    except OSError:
        return EMPTY_CATALOG
    catalog_data_dir = str(Path(data_dir).resolve()) if data_dir else ""
    try:
        return _cached_profession_catalog(
            *(str(path) for path in resolved),
            catalog_data_dir,
            mtimes,
        )
    except (OSError, ValueError, struct.error):
        return EMPTY_CATALOG


def _skill_rows(fields: dict[int, int], catalog: ProfessionCatalog) -> list[dict]:
    rows = []
    for slot in range(MAX_SKILL_SLOTS):
        base = SKILL_INFO_START + slot * 3
        raw_skill = fields.get(base, 0)
        if not raw_skill:
            continue
        skill_id = raw_skill & 0xFFFF
        if not skill_id:
            continue
        value_pair = fields.get(base + 1, 0)
        bonus_pair = fields.get(base + 2, 0)
        info = catalog.skills.get(skill_id)
        rows.append(
            {
                "id": skill_id,
                "name": info.name if info else "",
                "category_id": info.category_id if info else None,
                "step": (raw_skill >> 16) & 0xFFFF,
                "value": value_pair & 0xFFFF,
                "max": (value_pair >> 16) & 0xFFFF,
                "temporary_bonus": _signed16(bonus_pair),
                "permanent_bonus": _signed16(bonus_pair >> 16),
            }
        )
    return rows


class ProfessionMixin:
    def _init_professions(self) -> None:
        self._last_professions: list[dict] = []
        self._fishing_ready: set[int] = set()

    def _reset_profession_observations(self) -> None:
        self._last_professions = []
        self._fishing_ready = set()

    def _profession_catalog(self) -> ProfessionCatalog:
        return load_profession_catalog(self.settings.data_dir)

    def skills(self) -> list[dict]:
        me = self.me
        if me is None:
            return []
        return _skill_rows(me.fields, self._profession_catalog())

    def professions(self) -> list[dict]:
        return [
            row
            for row in self.skills()
            if row.get("category_id") == SKILL_CATEGORY_PROFESSION
            or row.get("id") in SECONDARY_PROFESSION_SKILL_IDS
        ]

    def tracked_resources(self) -> dict:
        """The client-observed minimap tracking mask from the player update field."""
        me = self.me
        mask = int(me.fields.get(int(F.PLAYER_TRACK_RESOURCES), 0)) if me else 0
        return {
            "mask": mask,
            "herbs": bool(mask & HERBALISM_TRACKING_MASK),
            "minerals": bool(mask & MINING_TRACKING_MASK),
        }

    def _gathering_requirements(self, info: dict | None) -> list[dict]:
        if not info or int(info.get("type") or info.get("info_type") or 0) != 3:
            return []
        raw_data = info.get("raw_data") or []
        if not raw_data or not raw_data[0]:
            return []
        lock = self._profession_catalog().locks.get(int(raw_data[0]))
        if lock is None:
            return []
        skill_ids = {LOCKTYPE_HERBALISM: 182, LOCKTYPE_MINING: 186}
        return [
            {"skill_id": skill_ids[case.index], "required_skill": case.required_skill}
            for case in lock.cases
            if case.index in skill_ids and case.type == LOCK_KEY_SKILL
        ]

    def tracked_nodes(self, radius: float = 100.0) -> list[dict]:
        """Known gathering nodes surfaced by the active tracking resource bit."""
        resources = self.tracked_resources()
        if self.position is None or not (resources["herbs"] or resources["minerals"]):
            return []
        catalog = self._profession_catalog()
        nodes = []
        # Tracking gives minimap contacts independently of visual line of sight.
        for obj in self.objects.wire_objects():
            if obj.gameobject_type != 3 or interaction_blocker(obj) or obj.position is None:
                continue
            if self.position.distance_to(obj.position) > min(radius, TRACK_RANGE):
                continue
            info = self._gameobject_info.get(obj.entry)
            if not info or int(info.get("type") or info.get("info_type") or 0) != 3:
                continue
            raw_data = info.get("raw_data") or []
            lock = catalog.locks.get(int(raw_data[0])) if raw_data else None
            if lock is None:
                continue
            for case in lock.cases:
                if case.type != LOCK_KEY_SKILL:
                    continue
                resource = None
                if case.index == LOCKTYPE_HERBALISM and resources["herbs"]:
                    resource = "herbs"
                elif case.index == LOCKTYPE_MINING and resources["minerals"]:
                    resource = "minerals"
                if resource is None:
                    continue
                observation = obj.describe(self.position)
                observation["tracked_resource"] = resource
                observation["in_sight"] = self.objects.get(obj.guid) is obj
                if not observation["in_sight"]:
                    # Only a minimap pin, with no usable object handle or hidden elevation.
                    p = obj.position
                    observation = {
                        "in_sight": False,
                        "tracked_resource": resource,
                        "name": self._gameobject_names.get(obj.entry) or obj.name,
                        "position": {"x": round(p.x), "y": round(p.y)},
                        "distance": round(math.hypot(p.x - self.position.x, p.y - self.position.y)),
                    }
                observation["required_skill"] = case.required_skill
                nodes.append(observation)
                break
        nodes.sort(key=lambda row: row.get("distance", math.inf))
        return nodes

    def _refresh_professions(self) -> None:
        current = self.professions()
        if current == self._last_professions:
            return
        previous = {row["id"]: row for row in self._last_professions}
        changed = [row for row in current if previous.get(row["id"]) != row]
        self._last_professions = current
        if current or changed:
            self.journal.record("professions", professions=current, changed=changed)

    def _skill_value(self, skill_id: int | None) -> int:
        if skill_id is None:
            return 0
        return next((row["value"] for row in self.skills() if row["id"] == skill_id), 0)

    def _item_counts(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for obj in self.objects.objects.values():
            if obj.kind != "item":
                continue
            counts[obj.entry] = counts.get(obj.entry, 0) + (
                int(obj.fields.get(int(F.ITEM_STACK_COUNT), 0)) or 1
            )
        return counts

    def _recipe_view(self, info: RecipeInfo, catalog: ProfessionCatalog) -> dict:
        skill = catalog.skill(info.skill_id)
        skill_value = self._skill_value(info.skill_id)
        counts = self._item_counts()
        missing = [
            {
                "item": item,
                "required": count,
                "owned": counts.get(item, 0),
                "missing": max(0, count - counts.get(item, 0)),
                "name": self._item_info.get(item, {}).get("name"),
            }
            for item, count in info.reagents
            if counts.get(item, 0) < count
        ]
        if skill_value == 0:
            difficulty = "unavailable"
        elif skill_value < info.min_skill:
            difficulty = "orange"
        elif skill_value < (info.min_skill + info.max_skill) // 2:
            difficulty = "yellow"
        elif skill_value < info.max_skill:
            difficulty = "green"
        else:
            difficulty = "gray"
        skill_ok = skill_value >= max(1, info.required_skill)
        return {
            "recipe": info.spell_id,
            "name": info.name,
            "skill_id": info.skill_id,
            "skill": skill.name if skill else "",
            "skill_value": skill_value,
            "required_skill": info.required_skill,
            "difficulty": difficulty,
            "outputs": [
                {"item": item, "count": count, "name": self._item_info.get(item, {}).get("name")}
                for item, count in info.outputs
            ],
            "reagents": [
                {"item": item, "count": count, "name": self._item_info.get(item, {}).get("name")}
                for item, count in info.reagents
            ],
            "missing_reagents": missing,
            "can_craft": skill_ok and not missing,
        }

    def recipes(self) -> list[dict]:
        catalog = self._profession_catalog()
        return [
            self._recipe_view(info, catalog)
            for recipe_id in sorted(self.spells)
            if (info := catalog.recipes.get(recipe_id)) is not None
        ]

    async def observe_recipes(self) -> list[dict]:
        """Resolve reagent and output names for the character's known recipes."""
        recipes = self.recipes()
        missing = {
            item["item"]
            for recipe in recipes
            for items in (recipe["reagents"], recipe["outputs"])
            for item in items
            if item["name"] is None
        }
        if not missing or self.conn is None:
            return recipes
        for entry in sorted(missing):
            self._query("item", entry, packets.CMSG_ITEM_QUERY_SINGLE, packets.item_query(entry, 0))
        await self.conn.drain()
        await self.wait_until(lambda: missing <= self._item_info.keys(), timeout=2.0)
        return self.recipes()

    def recipe(self, recipe_id: int) -> dict | None:
        if recipe_id not in self.spells:
            return None
        catalog = self._profession_catalog()
        info = catalog.recipes.get(recipe_id)
        return self._recipe_view(info, catalog) if info is not None else None

    async def track(self, skill_id: int) -> dict:
        """Activate the learned minimap tracking ability for Herbalism or Mining."""
        spell_id = TRACKING_SPELLS.get(skill_id)
        if spell_id is None:
            return self._failure("track", "tracking_not_available", skill=skill_id)
        if spell_id not in self.spells:
            return self._failure("track", "tracking_not_known", skill=skill_id, spell=spell_id)
        result = await self.cast(spell_id)
        if result["result"] != "launched":
            return result
        resource_key = TRACKING_RESOURCE_KEYS[skill_id]
        if not await self.wait_until(lambda: self.tracked_resources()[resource_key], timeout=2.0):
            return self._failure(
                "track",
                "tracking_not_applied",
                skill=skill_id,
                spell=spell_id,
                tracked_resources=self.tracked_resources(),
            )
        catalog = self._profession_catalog()
        skill = catalog.skill(skill_id)
        response = {
            "result": "tracking",
            "skill_id": skill_id,
            "skill": skill.name if skill else "",
            "spell": spell_id,
            "tracked_resources": self.tracked_resources(),
        }
        self.journal.record("tracking_activated", **response)
        return response

    async def craft(self, recipe_id: int) -> dict:
        """Craft a known profession recipe through the normal player cast action."""
        async with self._actions:
            if isinstance(recipe_id, bool) or not isinstance(recipe_id, int) or recipe_id <= 0:
                return self._failure("craft", "invalid_recipe")
            if recipe_id not in self.spells:
                return self._failure("craft", "recipe_not_known", recipe=recipe_id)
            catalog = self._profession_catalog()
            info = catalog.recipes.get(recipe_id)
            if info is None:
                return self._failure("craft", "not_a_recipe", recipe=recipe_id)
            view = self._recipe_view(info, catalog)
            details = {"recipe": recipe_id, "name": info.name}
            if view["skill_value"] <= 0:
                return self._failure("craft", "missing_profession", **details)
            if view["skill_value"] < max(1, info.required_skill):
                return self._failure("craft", "skill_too_low", **details)
            if view["missing_reagents"]:
                return self._failure(
                    "craft",
                    "missing_reagents",
                    **details,
                    missing=view["missing_reagents"],
                )

            before_counts = self._item_counts()
            before_skill = view["skill_value"]
            reply = await self._game_request(
                "craft",
                packets.CMSG_CAST_SPELL,
                packets.cast_spell(recipe_id),
                lambda p: (
                    (
                        p.name == "SMSG_CAST_RESULT"
                        and p.message.spell == recipe_id
                        and p.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        p.name == "SMSG_SPELL_FAILURE"
                        and p.message.guid == self.guid
                        and p.message.spell == recipe_id
                    )
                    or (
                        p.name == "SMSG_SPELL_GO"
                        and p.message.caster == self.guid
                        and p.message.spell == recipe_id
                    )
                ),
                timeout=30.0,
                **details,
            )
            if reply is None:
                return self._failure("craft", "timeout", **details)
            if reply.name != "SMSG_SPELL_GO":
                reason = reason_name(
                    getattr(reply.message, "reason", getattr(reply.message, "result", "failed"))
                )
                return self._failure("craft", reason, **details)

            expected_consumed = {
                item: before_counts.get(item, 0) - count for item, count in info.reagents
            }
            expected_outputs = {
                item: before_counts.get(item, 0)
                + sum(count for output, count in info.outputs if output == item)
                for item, _count in info.outputs
            }

            def updated() -> bool:
                counts = self._item_counts()
                return all(
                    counts.get(item, 0) <= target for item, target in expected_consumed.items()
                ) and all(
                    counts.get(item, 0) >= target for item, target in expected_outputs.items()
                )

            if not await self.wait_until(updated, timeout=5.0):
                return self._failure("craft", "inventory_not_updated", **details)
            after_skill = self._skill_value(info.skill_id)
            if view["difficulty"] == "orange" and after_skill == before_skill:
                await self.wait_until(
                    lambda: self._skill_value(info.skill_id) != before_skill,
                    timeout=0.5,
                )
                after_skill = self._skill_value(info.skill_id)
            skill = catalog.skill(info.skill_id)
            skill_max = next(
                (row["max"] for row in self.skills() if row["id"] == info.skill_id),
                0,
            )
            result = {
                "result": "crafted",
                "recipe": recipe_id,
                "name": info.name,
                "outputs": view["outputs"],
                "consumed": [
                    {
                        "item": item,
                        "count": count,
                        "name": self._item_info.get(item, {}).get("name"),
                    }
                    for item, count in info.reagents
                ],
                "skill": {
                    "id": info.skill_id,
                    "name": skill.name if skill else "",
                    "before": before_skill,
                    "after": after_skill,
                    "max": skill_max,
                },
                "skill_up": after_skill > before_skill,
            }
            self.journal.record("crafted", **result)
            return result

    def _gathering_plan(self, obj, catalog: ProfessionCatalog) -> tuple[int, int, int] | None:
        info = self._gameobject_info.get(obj.entry) if hasattr(self, "_gameobject_info") else None
        if not info or info.get("type") != 3:
            return None
        raw_data = info.get("raw_data") or []
        lock_id = int(raw_data[0]) if raw_data else 0
        lock = catalog.locks.get(lock_id)
        if lock is None:
            return None
        for case in lock.cases:
            if case.type != LOCK_KEY_SKILL or case.index not in GATHERING_LOCK_TYPES:
                continue
            for spell_id in sorted(self.spells):
                spell = catalog.spells.get(spell_id)
                if spell is None or OPEN_LOCK_EFFECT not in spell.effects:
                    continue
                effects = [
                    (effect, spell.effect_misc[index])
                    for index, effect in enumerate(spell.effects)
                    if len(spell.effect_misc) > index
                ]
                if any(
                    effect == OPEN_LOCK_EFFECT and misc == case.index for effect, misc in effects
                ):
                    ability = next(
                        (
                            item
                            for item in catalog.abilities_by_spell.get(spell_id, ())
                            if item.skill_id
                        ),
                        None,
                    )
                    if (
                        ability is not None
                        and self._skill_value(ability.skill_id) >= case.required_skill
                    ):
                        return spell_id, ability.skill_id, case.required_skill
        return None

    async def gather(self, node: int) -> dict:
        """Open a gatherable herb or mineral node with the matching known spell."""
        async with self._actions:
            if self.conn is None:
                return self._failure("gather", "not_connected", node=guid_text(node))
            obj = self.objects.get(node)
            if obj is None or obj.kind != "gameobject":
                return self._failure("gather", "node_not_visible", node=guid_text(node))
            if reason := interaction_blocker(obj):
                return self._failure("gather", reason)
            info = await self._ensure_gameobject_info(obj.entry, node)
            if self.objects.get(node) is not obj:
                return self._failure("gather", "node_not_visible")
            if reason := interaction_blocker(obj):
                return self._failure("gather", reason)
            if info is None:
                return self._failure("gather", "unknown_gameobject", node=guid_text(node))
            catalog = self._profession_catalog()
            plan = self._gathering_plan(obj, catalog)
            if plan is None:
                raw_data = info.get("raw_data") or []
                lock_id = int(raw_data[0]) if raw_data else 0
                lock = catalog.locks.get(lock_id)
                has_profession = False
                if lock is not None:
                    for case in lock.cases:
                        if case.type != LOCK_KEY_SKILL or case.index not in GATHERING_LOCK_TYPES:
                            continue
                        for spell_id in self.spells:
                            spell = catalog.spells.get(spell_id)
                            if spell is None:
                                continue
                            if any(
                                effect == OPEN_LOCK_EFFECT
                                and len(spell.effect_misc) > index
                                and spell.effect_misc[index] == case.index
                                for index, effect in enumerate(spell.effects)
                            ):
                                has_profession = True
                reason = "skill_too_low" if has_profession else "profession_missing"
                return self._failure("gather", reason, node=guid_text(node))
            spell_id, skill_id, required_skill = plan
            position = obj.current_position()
            if self.position is None or position is None:
                return self._failure("gather", "no_position", node=guid_text(node))
            if self.position.distance_to(position) > 6.0:
                return self._failure("gather", "node_out_of_range", node=guid_text(node))
            heading = (
                math.atan2(position.y - self.position.y, position.x - self.position.x) % math.tau
            )
            orientation_error = abs(
                (heading - self.position.orientation + math.pi) % math.tau - math.pi
            )
            if orientation_error > 0.1:
                turned = await self.turn(heading)
                if turned["result"] != "turned":
                    return turned
                # Movement runs on a separate server queue from spell casts.
                await asyncio.sleep(0.2)
            if self.objects.get(node) is not obj or interaction_blocker(obj):
                return self._failure("gather", "node_not_visible", node=guid_text(node))
            self.loot_window = None
            reply = await self._game_request(
                "gather",
                packets.CMSG_CAST_SPELL,
                packets.cast_spell_gameobject(spell_id, node),
                lambda p: (
                    (
                        p.name == "SMSG_CAST_RESULT"
                        and p.message.spell == spell_id
                        and p.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        p.name == "SMSG_SPELL_FAILURE"
                        and p.message.guid == self.guid
                        and p.message.spell == spell_id
                    )
                    or (p.name == "SMSG_LOOT_RESPONSE" and int(p.message.guid) == node)
                ),
                node=guid_text(node),
                spell=spell_id,
                skill=skill_id,
            )
            if reply is None:
                return self._failure("gather", "timeout", node=guid_text(node))
            if reply.name != "SMSG_LOOT_RESPONSE":
                reason = reason_name(
                    getattr(reply.message, "reason", getattr(reply.message, "result", "failed"))
                )
                return self._failure("gather", reason, node=guid_text(node))
            if getattr(reply.message, "loot_error", None) is not None:
                return self._failure(
                    "gather", self._loot_reason(reply.message.loot_error), node=guid_text(node)
                )
            window = self.loot_window or {"guid": node, "gold": 0, "items": []}
            skill = catalog.skill(skill_id)
            result = {
                "result": "opened",
                "node": guid_text(node),
                "name": obj.name,
                "spell": spell_id,
                "skill_id": skill_id,
                "skill": skill.name if skill else "",
                "required_skill": required_skill,
                "gold": int(window.get("gold") or 0),
                "items": [dict(item) for item in window.get("items", [])],
            }
            self.journal.record("gather_opened", **result)
            return result

    def _known_skill_spell(
        self, catalog: ProfessionCatalog, skill_id: int, effect: int
    ) -> int | None:
        for spell_id in sorted(self.spells):
            spell = catalog.spells.get(spell_id)
            if spell is None or effect not in spell.effects:
                continue
            if any(
                item.skill_id == skill_id for item in catalog.abilities_by_spell.get(spell_id, ())
            ):
                return spell_id
        return None

    async def skin(self, corpse: int) -> dict:
        """Skin a fully looted, visible beast corpse and open its loot window."""
        async with self._actions:
            if self.conn is None:
                return self._failure("skin", "not_connected", corpse=guid_text(corpse))
            obj = self.objects.get(corpse)
            if obj is None or obj.kind not in ("creature", "player"):
                return self._failure("skin", "corpse_not_visible", corpse=guid_text(corpse))
            if obj.fields.get(F.UNIT_HEALTH, 1) > 0:
                return self._failure("skin", "target_alive", corpse=guid_text(corpse))
            position = obj.current_position()
            if self.position is None or position is None:
                return self._failure("skin", "no_position", corpse=guid_text(corpse))
            if self.position.distance_to(position) > 6.0:
                return self._failure("skin", "corpse_out_of_range", corpse=guid_text(corpse))
            catalog = self._profession_catalog()
            spell_id = self._known_skill_spell(catalog, SKINNING_SKILL_ID, SKINNING_EFFECT)
            if spell_id is None:
                return self._failure("skin", "profession_missing", corpse=guid_text(corpse))

            self.loot_window = None
            reply = await self._game_request(
                "skin",
                packets.CMSG_CAST_SPELL,
                packets.cast_spell(spell_id, corpse),
                lambda packet: (
                    (
                        packet.name == "SMSG_CAST_RESULT"
                        and packet.message.spell == spell_id
                        and packet.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        packet.name == "SMSG_SPELL_FAILURE"
                        and packet.message.guid == self.guid
                        and packet.message.spell == spell_id
                    )
                    or (packet.name == "SMSG_LOOT_RESPONSE" and int(packet.message.guid) == corpse)
                ),
                corpse=guid_text(corpse),
                spell=spell_id,
            )
            if reply is None:
                return self._failure("skin", "timeout", corpse=guid_text(corpse))
            if reply.name != "SMSG_LOOT_RESPONSE":
                reason = reason_name(
                    getattr(reply.message, "reason", getattr(reply.message, "result", "failed"))
                )
                return self._failure("skin", reason, corpse=guid_text(corpse))
            if getattr(reply.message, "loot_error", None) is not None:
                return self._failure(
                    "skin", self._loot_reason(reply.message.loot_error), corpse=guid_text(corpse)
                )
            window = self.loot_window or {"guid": corpse, "gold": 0, "items": []}
            result = {
                "result": "opened",
                "corpse": guid_text(corpse),
                "name": obj.name,
                "spell": spell_id,
                "skill_id": SKINNING_SKILL_ID,
                "skill": catalog.skill(SKINNING_SKILL_ID).name
                if catalog.skill(SKINNING_SKILL_ID)
                else "Skinning",
                "gold": int(window.get("gold") or 0),
                "items": [dict(item) for item in window.get("items", [])],
            }
            self.journal.record("skinning_opened", **result)
            return result

    async def disenchant(self, item: int) -> dict:
        """Disenchant a carried uncommon-or-better item."""
        async with self._actions:
            if self.conn is None:
                return self._failure("disenchant", "not_connected", item=guid_text(item))
            obj = self.objects.get(item)
            if obj is None or obj.kind != "item" or self._item_position(item) is None:
                return self._failure("disenchant", "item_not_in_inventory", item=guid_text(item))
            if DISENCHANT_SPELL not in self.spells:
                return self._failure("disenchant", "profession_missing", item=guid_text(item))

            self.loot_window = None
            reply = await self._game_request(
                "disenchant",
                packets.CMSG_CAST_SPELL,
                packets.cast_spell_item(DISENCHANT_SPELL, item),
                lambda packet: (
                    (
                        packet.name == "SMSG_CAST_RESULT"
                        and packet.message.spell == DISENCHANT_SPELL
                        and packet.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        packet.name == "SMSG_SPELL_FAILURE"
                        and packet.message.guid == self.guid
                        and packet.message.spell == DISENCHANT_SPELL
                    )
                    or (packet.name == "SMSG_LOOT_RESPONSE" and int(packet.message.guid) == item)
                ),
                item=guid_text(item),
                spell=DISENCHANT_SPELL,
            )
            if reply is None:
                return self._failure("disenchant", "timeout", item=guid_text(item))
            if reply.name != "SMSG_LOOT_RESPONSE":
                reason = reason_name(
                    getattr(reply.message, "reason", getattr(reply.message, "result", "failed"))
                )
                return self._failure("disenchant", reason, item=guid_text(item))
            if getattr(reply.message, "loot_error", None) is not None:
                return self._failure(
                    "disenchant",
                    self._loot_reason(reply.message.loot_error),
                    item=guid_text(item),
                )
            window = self.loot_window or {"guid": item, "gold": 0, "items": []}
            catalog = self._profession_catalog()
            result = {
                "result": "opened",
                "item": guid_text(item),
                "spell": DISENCHANT_SPELL,
                "skill_id": ENCHANTING_SKILL_ID,
                "skill": catalog.skill(ENCHANTING_SKILL_ID).name
                if catalog.skill(ENCHANTING_SKILL_ID)
                else "Enchanting",
                "gold": int(window.get("gold") or 0),
                "items": [dict(item) for item in window.get("items", [])],
            }
            self.journal.record("disenchant_opened", **result)
            return result

    def _on_SMSG_GAMEOBJECT_CUSTOM_ANIM(self, message) -> None:
        guid = int(message.guid)
        self._fishing_ready.add(guid)
        self.journal.record(
            "gameobject_custom_anim",
            object=guid_text(guid),
            animation_id=int(message.animation_id),
        )

    def _on_SMSG_FISH_ESCAPED(self, message) -> None:
        del message
        self.journal.record("fish_escaped")

    def _on_SMSG_FISH_NOT_HOOKED(self, message) -> None:
        del message
        self.journal.record("fish_not_hooked")

    async def fish(self, *, timeout: float = 60.0) -> dict:
        """Cast Fishing, wait for the bobber splash and loot the resulting catch."""
        async with self._actions:
            if self.conn is None or self.position is None:
                return self._failure("fish", "not_connected")
            catalog = self._profession_catalog()
            spell_id = self._known_skill_spell(catalog, FISHING_SKILL_ID, FISHING_EFFECT)
            if spell_id is None:
                return self._failure("fish", "profession_missing")
            existing_bobbers = {
                guid
                for guid, obj in self.objects.objects.items()
                if obj.kind == "gameobject" and obj.gameobject_type == FISHING_NODE_TYPE
            }
            self._fishing_ready.clear()
            self.loot_window = None
            reply = await self._game_request(
                "fish",
                packets.CMSG_CAST_SPELL,
                packets.cast_spell(spell_id),
                lambda packet: (
                    (
                        packet.name == "SMSG_CAST_RESULT"
                        and packet.message.spell == spell_id
                        and packet.message.result == wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        packet.name == "SMSG_CAST_RESULT"
                        and packet.message.spell == spell_id
                        and packet.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        packet.name == "SMSG_SPELL_FAILURE"
                        and packet.message.guid == self.guid
                        and packet.message.spell == spell_id
                    )
                    or (
                        packet.name == "SMSG_SPELL_GO"
                        and packet.message.caster == self.guid
                        and packet.message.spell == spell_id
                    )
                ),
                spell=spell_id,
            )
            if reply is None:
                return self._failure("fish", "timeout", spell=spell_id)
            if (
                reply.name == "SMSG_CAST_RESULT"
                and reply.message.result != wm.SimpleSpellCastResult.SUCCESS
            ) or reply.name == "SMSG_SPELL_FAILURE":
                reason = reason_name(
                    getattr(reply.message, "reason", getattr(reply.message, "result", "failed"))
                )
                return self._failure("fish", reason, spell=spell_id)

            def current_bobber() -> int | None:
                return next(
                    (
                        guid
                        for guid, obj in self.objects.objects.items()
                        if obj.kind == "gameobject"
                        and obj.gameobject_type == FISHING_NODE_TYPE
                        and guid not in existing_bobbers
                    ),
                    None,
                )

            if not await self.wait_until(lambda: current_bobber() is not None, timeout=15.0):
                return self._failure("fish", "no_bobber", spell=spell_id)
            bobber = current_bobber()
            assert bobber is not None
            if not await self.wait_until(lambda: bobber in self._fishing_ready, timeout=timeout):
                return self._failure("fish", "bobber_timeout", spell=spell_id)
            self._fishing_ready.discard(bobber)
            caught = await self._game_request(
                "fish",
                packets.CMSG_GAMEOBJ_USE,
                packets.guid_body(bobber),
                lambda packet: (
                    (packet.name == "SMSG_LOOT_RESPONSE" and int(packet.message.guid) == bobber)
                    or packet.name in ("SMSG_FISH_ESCAPED", "SMSG_FISH_NOT_HOOKED")
                    or (
                        packet.name == "SMSG_CAST_RESULT"
                        and packet.message.spell == spell_id
                        and packet.message.result != wm.SimpleSpellCastResult.SUCCESS
                    )
                    or (
                        packet.name == "SMSG_SPELL_FAILURE"
                        and packet.message.guid == self.guid
                        and packet.message.spell == spell_id
                    )
                ),
                bobber=guid_text(bobber),
                spell=spell_id,
            )
            if caught is None:
                return self._failure("fish", "timeout", spell=spell_id)
            if caught.name == "SMSG_FISH_ESCAPED":
                return self._failure("fish", "fish_escaped", spell=spell_id)
            if caught.name == "SMSG_FISH_NOT_HOOKED":
                return self._failure("fish", "fish_not_hooked", spell=spell_id)
            if caught.name != "SMSG_LOOT_RESPONSE":
                reason = reason_name(
                    getattr(caught.message, "reason", getattr(caught.message, "result", "failed"))
                )
                return self._failure("fish", reason, spell=spell_id)
            if getattr(caught.message, "loot_error", None) is not None:
                return self._failure(
                    "fish", self._loot_reason(caught.message.loot_error), spell=spell_id
                )
            window = self.loot_window or {"guid": bobber, "gold": 0, "items": []}
            skill = catalog.skill(FISHING_SKILL_ID)
            result = {
                "result": "opened",
                "bobber": guid_text(bobber),
                "spell": spell_id,
                "skill_id": FISHING_SKILL_ID,
                "skill": skill.name if skill else "Fishing",
                "gold": int(window.get("gold") or 0),
                "items": [dict(item) for item in window.get("items", [])],
            }
            self.journal.record("fishing_opened", **result)
            return result

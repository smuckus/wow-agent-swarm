"""Static client talent trees and the normal talent-learning action."""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text, reason_name
from wowswarm.client.objects import F
from wowswarm.client.spells import SpellInfo, read_spell_catalog


@dataclass(frozen=True)
class TalentInfo:
    id: int
    tab: int
    row: int
    column: int
    ranks: tuple[int, ...]
    depends_on: int
    depends_on_rank: int
    depends_on_spell: int


@dataclass(frozen=True)
class TalentTabInfo:
    id: int
    name: str
    internal_name: str
    class_mask: int
    order: int


@dataclass(frozen=True)
class TalentCatalog:
    tabs: dict[int, TalentTabInfo]
    talents: dict[int, TalentInfo]
    spells: dict[int, SpellInfo]


EMPTY_TALENT_CATALOG = TalentCatalog({}, {}, {})


def _read_string(strings: bytes, offset: int) -> str:
    if offset <= 0 or offset >= len(strings):
        return ""
    end = strings.find(b"\0", offset)
    if end == -1:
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
        raise ValueError(f"expected a valid {path.name}")
    rows = [struct.unpack_from(f"<{fields}I", data, 20 + index * size) for index in range(count)]
    return rows, data[strings_start:]


def read_talent_catalog(talent_path: Path, tab_path: Path, spell_path: Path) -> TalentCatalog:
    tab_rows, tab_strings = _read_dbc(tab_path, 15)
    talent_rows, _ = _read_dbc(talent_path, 21)
    tabs = {
        int(row[0]): TalentTabInfo(
            id=int(row[0]),
            name=_read_string(tab_strings, int(row[1])),
            internal_name=_read_string(tab_strings, int(row[14])),
            class_mask=int(row[12]),
            order=int(row[13]),
        )
        for row in tab_rows
        if row[0]
    }
    talents = {}
    for row in talent_rows:
        ranks = tuple(int(spell) for spell in row[4:9] if spell)
        if not row[0] or not ranks:
            continue
        talents[int(row[0])] = TalentInfo(
            id=int(row[0]),
            tab=int(row[1]),
            row=int(row[2]),
            column=int(row[3]),
            ranks=ranks,
            depends_on=int(row[13]),
            depends_on_rank=int(row[16]),
            depends_on_spell=int(row[20]),
        )
    return TalentCatalog(tabs=tabs, talents=talents, spells=read_spell_catalog(spell_path))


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


@lru_cache(maxsize=8)
def _cached_talent_catalog(
    talent_path: str,
    tab_path: str,
    spell_path: str,
    talent_mtime: int,
    tab_mtime: int,
    spell_mtime: int,
) -> TalentCatalog:
    del talent_mtime, tab_mtime, spell_mtime
    try:
        return read_talent_catalog(Path(talent_path), Path(tab_path), Path(spell_path))
    except (OSError, ValueError, struct.error):
        return EMPTY_TALENT_CATALOG


def load_talent_catalog(data_dir: str | None = None) -> TalentCatalog:
    paths = [
        _dbc_path(filename, data_dir) for filename in ("Talent.dbc", "TalentTab.dbc", "Spell.dbc")
    ]
    if any(path is None for path in paths):
        return EMPTY_TALENT_CATALOG
    resolved = [path.resolve() for path in paths]
    try:
        mtimes = tuple(path.stat().st_mtime_ns for path in resolved)
    except OSError:
        return EMPTY_TALENT_CATALOG
    return _cached_talent_catalog(
        *(str(path) for path in resolved),
        *mtimes,
    )


def _class_id(client) -> int:
    character = getattr(client, "character", None)
    class_type = getattr(character, "class_type", None)
    if class_type is None:
        return 0
    return int(getattr(class_type, "value", class_type))


def _class_name(class_id: int) -> str:
    try:
        return wm.Class(class_id).name.lower()
    except ValueError:
        return ""


class TalentMixin:
    @property
    def free_talent_points(self) -> int:
        me = self.me
        return int(me.fields.get(F.PLAYER_CHARACTER_POINTS1, 0)) if me is not None else 0

    @staticmethod
    def _talent_rank(info: TalentInfo, spellbook: set[int]) -> int:
        return max(
            (index + 1 for index, spell in enumerate(info.ranks) if spell in spellbook),
            default=0,
        )

    def _class_talents(self, catalog: TalentCatalog, class_id: int):
        if not class_id:
            return [], {}
        class_bit = 1 << (class_id - 1)
        tabs = sorted(
            (tab for tab in catalog.tabs.values() if tab.class_mask & class_bit),
            key=lambda tab: (tab.order, tab.id),
        )
        talent_ids = {tab.id for tab in tabs}
        talents = {
            talent_id: info for talent_id, info in catalog.talents.items() if info.tab in talent_ids
        }
        return tabs, talents

    def _talent_counts(self) -> dict[str, int]:
        catalog = load_talent_catalog(self.settings.data_dir)
        class_id = _class_id(self)
        _, talents = self._class_talents(catalog, class_id)
        spent = sum(self._talent_rank(info, self.spells) for info in talents.values())
        available = self.free_talent_points
        return {
            "available_points": available,
            "spent_points": spent,
            "total_points": available + spent,
        }

    def talent_points(self) -> dict[str, int]:
        return self._talent_counts()

    def _blocked_reasons(
        self,
        info: TalentInfo,
        requested_rank: int,
        catalog: TalentCatalog,
        class_id: int,
        tab_spent: int,
    ) -> list[str]:
        tab = catalog.tabs.get(info.tab)
        if class_id <= 0 or tab is None or not tab.class_mask & (1 << (class_id - 1)):
            return ["wrong_class"]
        current = self._talent_rank(info, self.spells)
        max_rank = len(info.ranks)
        if isinstance(requested_rank, bool) or not isinstance(requested_rank, int):
            return ["invalid_rank"]
        if not 1 <= requested_rank <= max_rank:
            return ["invalid_rank"]
        if requested_rank <= current:
            return ["already_known"]
        if requested_rank != current + 1:
            return ["rank_not_sequential"]
        reasons = []
        if self.free_talent_points < requested_rank - current:
            reasons.append("no_talent_points")
        required_tree = info.row * 5
        if required_tree and tab_spent < required_tree:
            reasons.append("not_enough_points_in_tree")
        if info.depends_on:
            dependency = catalog.talents.get(info.depends_on)
            required_rank = info.depends_on_rank + 1
            if dependency is None or self._talent_rank(dependency, self.spells) < required_rank:
                reasons.append("missing_prerequisite_talent")
        if info.depends_on_spell and info.depends_on_spell not in self.spells:
            reasons.append("missing_prerequisite_spell")
        return reasons

    def talents(self) -> dict:
        catalog = load_talent_catalog(self.settings.data_dir)
        class_id = _class_id(self)
        tabs, talents = self._class_talents(catalog, class_id)
        counts = self._talent_counts()
        result = {
            "class": _class_name(class_id),
            **counts,
            "tabs": [],
        }
        for tab in tabs:
            tab_talents = sorted(
                (info for info in talents.values() if info.tab == tab.id),
                key=lambda info: (info.row, info.column, info.id),
            )
            tab_spent = sum(self._talent_rank(info, self.spells) for info in tab_talents)
            rows = []
            for info in tab_talents:
                current = self._talent_rank(info, self.spells)
                max_rank = len(info.ranks)
                next_rank = current + 1 if current < max_rank else None
                blocked = (
                    self._blocked_reasons(info, next_rank, catalog, class_id, tab_spent)
                    if next_rank is not None
                    else ["max_rank"]
                )
                ranks = []
                for index, spell_id in enumerate(info.ranks):
                    spell = catalog.spells.get(spell_id)
                    ranks.append(
                        {
                            "rank": index + 1,
                            "spell": spell_id,
                            "name": spell.name if spell else "",
                            "description": spell.description if spell else "",
                            "passive": spell.passive if spell else None,
                        }
                    )
                name = next((rank["name"] for rank in ranks if rank["name"]), f"Talent {info.id}")
                rows.append(
                    {
                        "id": info.id,
                        "name": name,
                        "tab": info.tab,
                        "row": info.row,
                        "column": info.column,
                        "max_rank": max_rank,
                        "current_rank": current,
                        "spent_points": current,
                        "next_rank": next_rank,
                        "can_learn": next_rank is not None and not blocked,
                        "blocked_reasons": blocked,
                        "prerequisite_talent": info.depends_on,
                        "prerequisite_rank": info.depends_on_rank + 1 if info.depends_on else 0,
                        "prerequisite_spell": info.depends_on_spell,
                        "required_points_in_tree": info.row * 5,
                        "ranks": ranks,
                    }
                )
            result["tabs"].append(
                {
                    "id": tab.id,
                    "name": tab.name,
                    "order": tab.order,
                    "spent_points": tab_spent,
                    "talents": rows,
                }
            )
        return result

    async def learn_talent(self, talent: int, rank: int | None = None) -> dict:
        async with self._actions:
            action = "learn_talent"
            catalog = load_talent_catalog(self.settings.data_dir)
            if not catalog.talents:
                return self._failure(action, "talent_data_unavailable", talent=talent)
            info = catalog.talents.get(talent)
            if info is None:
                return self._failure(action, "unknown_talent", talent=talent)
            class_id = _class_id(self)
            tabs, _ = self._class_talents(catalog, class_id)
            tab = next((candidate for candidate in tabs if candidate.id == info.tab), None)
            if tab is None:
                return self._failure(action, "wrong_class", talent=talent)
            current = self._talent_rank(info, self.spells)
            max_rank = len(info.ranks)
            target_rank = current + 1 if rank is None else rank
            if isinstance(target_rank, bool) or not isinstance(target_rank, int):
                return self._failure(action, "invalid_rank", talent=talent, rank=target_rank)
            if not 1 <= target_rank <= max_rank:
                return self._failure(action, "invalid_rank", talent=talent, rank=target_rank)
            if target_rank <= current:
                return self._failure(action, "already_known", talent=talent, rank=target_rank)
            if target_rank != current + 1:
                return self._failure(
                    action,
                    "rank_not_sequential",
                    talent=talent,
                    rank=target_rank,
                )
            tab_spent = sum(
                self._talent_rank(candidate, self.spells)
                for candidate in catalog.talents.values()
                if candidate.tab == tab.id
            )
            blocked = self._blocked_reasons(info, target_rank, catalog, class_id, tab_spent)
            if blocked:
                return self._failure(
                    action,
                    blocked[0],
                    talent=talent,
                    rank=target_rank,
                    blocked_reasons=blocked,
                )
            if self.conn is None:
                return self._failure(action, "not_connected", talent=talent)
            spell_id = info.ranks[current]
            points_before = self.free_talent_points
            reply = await self._game_request(
                action,
                packets.CMSG_LEARN_TALENT,
                packets.learn_talent(talent, current),
                lambda p: p.name == "SMSG_LEARNED_SPELL" and p.message.id == spell_id,
                talent=talent,
                rank=target_rank,
                spell=spell_id,
            )
            if reply is None:
                return self._failure(action, "timeout", talent=talent, rank=target_rank)
            await self.wait_until(lambda: self.free_talent_points < points_before, timeout=2.0)
            spell = catalog.spells.get(spell_id)
            result = {
                "result": "learned",
                "talent": talent,
                "name": spell.name if spell else "",
                "rank": target_rank,
                "max_rank": max_rank,
                "spell": spell_id,
                "effect": spell.description if spell else "",
                "available_points": self.free_talent_points,
            }
            self.journal.record(
                "talent_learned",
                **{key: value for key, value in result.items() if key != "result"},
            )
            return result

    async def confirm_talent_respec(self, trainer: int) -> dict:
        """Confirm the class-trainer respec prompt and wait for points to return."""
        async with self._actions:
            action = "confirm_talent_respec"
            if error := self._trainer_error(trainer):
                return self._failure(action, error, trainer=guid_text(trainer))
            dialog = getattr(self, "dialog", None)
            if (
                not isinstance(dialog, dict)
                or dialog.get("kind") != "talent_wipe_confirm"
                or dialog.get("guid") != trainer
            ):
                return self._failure(
                    action,
                    "no_talent_respec_confirmation",
                    trainer=guid_text(trainer),
                )
            catalog = load_talent_catalog(self.settings.data_dir)
            class_id = _class_id(self)
            _, talents = self._class_talents(catalog, class_id)
            learned = {
                spell for info in talents.values() for spell in info.ranks if spell in self.spells
            }
            spent = self._talent_counts()["spent_points"]
            if not spent or not learned:
                return self._failure(
                    action,
                    "no_talent_points_spent",
                    trainer=guid_text(trainer),
                )
            cost = int(dialog.get("cost") or 0)
            if self.money < cost:
                return self._failure(
                    action,
                    "not_enough_money",
                    trainer=guid_text(trainer),
                    cost=cost,
                    money=self.money,
                )
            if self.conn is None:
                return self._failure(action, "not_connected", trainer=guid_text(trainer))
            points_before = self.free_talent_points
            expected_points = points_before + spent

            def confirmed_or_failed(packet) -> bool:
                return (
                    packet.name == "SMSG_BUY_FAILED" or self.free_talent_points >= expected_points
                )

            reply = await self._game_request(
                action,
                packets.MSG_TALENT_WIPE_CONFIRM,
                packets.guid_body(trainer),
                confirmed_or_failed,
                trainer=guid_text(trainer),
                cost=cost,
            )
            if reply is None:
                return self._failure(action, "timeout", trainer=guid_text(trainer))
            if reply.name == "SMSG_BUY_FAILED":
                return self._failure(
                    action,
                    reason_name(reply.message.result),
                    trainer=guid_text(trainer),
                    cost=cost,
                )
            self.spells.difference_update(learned)
            self.dialog = None
            self.journal.record("dialog_closed")
            result = {
                "result": "reset",
                "trainer": guid_text(trainer),
                "cost": cost,
                "spells": sorted(learned),
                "available_points": self.free_talent_points,
                "spent_points": 0,
            }
            self.journal.record(
                "talent_reset",
                **{key: value for key, value in result.items() if key != "result"},
            )
            return result

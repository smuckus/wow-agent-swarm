"""Quest UI and log, built exclusively from this character's server messages."""

from __future__ import annotations

import copy
import enum
import struct
import time
from dataclasses import asdict, dataclass, field, is_dataclass

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import reason_name
from wowswarm.client.objects import WorldObject
from wowswarm.reference.matching import AmbiguousReference, numeric_reference, resolve_id

QUEST_LOG_START = int(wm.UpdateMaskValue.PLAYER_QUEST_LOG_1_1)
QUEST_LOG_SLOTS = 20
QUEST_LOG_STRIDE = 3
DIALOG_KINDS = {
    "SMSG_GOSSIP_MESSAGE": "gossip",
    "MSG_TALENT_WIPE_CONFIRM_Server": "talent_wipe_confirm",
    "SMSG_QUESTGIVER_QUEST_LIST": "quest_list",
    "SMSG_QUESTGIVER_QUEST_DETAILS": "quest_details",
    "SMSG_QUESTGIVER_REQUEST_ITEMS": "request_items",
    "SMSG_QUESTGIVER_OFFER_REWARD": "offer_reward",
}

DIALOG_SERVICE_KINDS = {
    "SMSG_TRAINER_LIST": "trainer_list",
    "SMSG_LIST_INVENTORY": "vendor_stock",
    "SMSG_SHOW_BANK": "bank",
}

QUESTGIVER_MARKERS = {
    "available": "yellow_exclamation",
    "incomplete": "gray_question_mark",
    "reward_rep": "blue_question_mark",
    "reward_old": "yellow_question_mark",
    "reward2": "yellow_question_mark",
    "chat": "chat_bubble",
    "unavailable": "none",
}


def questgiver_marker(status: str) -> str:
    return QUESTGIVER_MARKERS.get(status, "none")


def observed_quest_level(quest: dict) -> int | None:
    """Return a positive level from quest details or a questgiver's listing."""
    level = quest.get("quest_level", quest.get("level"))
    return level if type(level) is int and level > 0 else None


def observed_quest_counts(status: dict, info: dict, inventory: list[dict]) -> list[int]:
    """Combine server kill counters with owned stacks for item objectives."""
    counts = [int(count or 0) for count in (status.get("counts") or [])[:4]]
    while len(counts) < 4:
        counts.append(0)
    objectives = info.get("objectives")
    if not isinstance(objectives, list):
        return counts
    for index, objective in enumerate(objectives[:4]):
        if not isinstance(objective, dict):
            continue
        item_required = int(objective.get("required_item_count") or 0)
        item_id = int(objective.get("required_item_id") or 0)
        # Receiving the quest's supplied item does not complete its delivery.
        if not item_required or not item_id or item_id == info.get("source_item_id"):
            continue
        owned = sum(
            int(item.get("count") or 0)
            for item in inventory
            if int(item.get("entry") or 0) == item_id
        )
        if not (objective.get("kill_count") or objective.get("gameobject_count")):
            counts[index] = min(owned, item_required)
    return counts


def quest_objectives_satisfied(status: dict, info: dict, inventory: list[dict]) -> bool:
    """Whether every kill and item requirement in a known quest is satisfied."""
    objectives = info.get("objectives")
    if not isinstance(objectives, list):
        return False
    if status.get("failed"):
        return False
    counts = status.get("counts") or []
    has_requirement = False
    for index, objective in enumerate(objectives[:4]):
        if not isinstance(objective, dict):
            continue
        # The item and unit/object columns are independent even at the same
        # index. Only unit/object progress uses the packed six-bit counters.
        required = objective.get("kill_count") or objective.get("gameobject_count") or 0
        if required:
            has_requirement = True
            if index >= len(counts) or (counts[index] or 0) < required:
                return False
        item_required = objective.get("required_item_count") or 0
        if item_required:
            item = objective.get("required_item_id")
            if not item or item == info.get("source_item_id"):
                return False
            has_requirement = True
            if sum(r.get("count", 0) for r in inventory if r.get("entry") == item) < item_required:
                return False
    return has_requirement


def ready_for_turn_in(state: dict, quest: int) -> bool:
    """Client evidence to seek a recipient. Only a server receipt confirms the reward."""
    status = state["quest_log"][quest]
    return not status.get("failed") and bool(
        status.get("complete")
        or quest_objectives_satisfied(
            status, state["quests"].get(quest, {}), state.get("inventory", [])
        )
    )


def observation(value):
    """Plain journal/API values, including generated message dataclasses and enums."""
    if is_dataclass(value):
        return observation(asdict(value))
    if isinstance(value, enum.Enum):
        return value.name.lower()
    if isinstance(value, dict):
        return {k: observation(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [observation(v) for v in value]
    return value


@dataclass
class QuestDialog:
    """Details and reward packets have different text, emote and reward layouts."""

    guid: int
    quest_id: int
    title: str
    text: str
    objectives: str = ""
    auto_finish: bool = False
    choice_item_rewards: list = field(default_factory=list)
    item_rewards: list = field(default_factory=list)
    money_reward: int = 0
    reward_spell: int = 0
    flags: int = 0
    emotes: list = field(default_factory=list)

    @classmethod
    async def read(cls, reader, *, offer: bool):
        guid = await wm.read_int(reader, 8)
        quest = await wm.read_int(reader, 4)
        title = await wm.read_cstring(reader)
        text = await wm.read_cstring(reader)
        objectives = "" if offer else await wm.read_cstring(reader)
        auto = await wm.read_bool(reader, 4)
        emotes = []
        if offer:
            count = await wm.read_int(reader, 4)
            emotes = [await wm.NpcTextUpdateEmote.read(reader) for _ in range(count)]
        choices = await read_reward_items(reader)
        rewards = await read_reward_items(reader)
        money = await wm.read_int(reader, 4)
        if money >= 0x80000000:
            money -= 0x100000000
        flags = await wm.read_int(reader, 4) if offer else 0
        spell = await wm.read_int(reader, 4)
        if not offer:
            count = await wm.read_int(reader, 4)
            emotes = [await wm.QuestDetailsEmote.read(reader) for _ in range(count)]
        if not reader.at_eof():
            raise ValueError("trailing quest dialog bytes")
        return cls(
            guid,
            quest,
            title,
            text,
            objectives,
            auto,
            choices,
            rewards,
            money,
            spell,
            flags,
            emotes,
        )


async def read_reward_items(reader):
    count = await wm.read_int(reader, 4)
    if count > 6:
        raise ValueError("too many quest rewards")
    # Quest details include display IDs, unlike the generated QuestItemReward reader.
    return [await wm.QuestItemRequirement.read(reader) for _ in range(count)]


async def read_xp_gain(reader):
    target = await wm.read_int(reader, 8)
    total = await wm.read_int(reader, 4)
    kind = wm.ExperienceAwardType(await wm.read_int(reader, 1))
    base, bonus = None, None
    if kind == wm.ExperienceAwardType.KILL:
        base = await wm.read_int(reader, 4)
        bonus = await wm.read_float(reader)
    if not reader.at_eof():
        raise ValueError("trailing XP bytes")
    return wm.SMSG_LOG_XPGAIN(target, total, kind, base, bonus)


async def read_quest_info(reader):
    # The two faction IDs on this wire are u32, not the library's u16 Faction.
    header = [await wm.read_int(reader, 4) for _ in range(15)]
    for index in (2, 3, 6, 8, 10):
        if header[index] >= 0x80000000:
            header[index] -= 0x100000000
    rewards = [await wm.QuestItemReward.read(reader) for _ in range(4)]
    choices = [await wm.QuestItemReward.read(reader) for _ in range(6)]
    map_id = await wm.read_int(reader, 4)
    position = await wm.Vector2d.read(reader)
    point = await wm.read_int(reader, 4)
    texts = [await wm.read_cstring(reader) for _ in range(4)]
    objectives = [await wm.QuestObjective.read(reader) for _ in range(4)]
    objective_texts = [await wm.read_cstring(reader) for _ in range(4)]
    if not reader.at_eof():
        raise ValueError("trailing quest info bytes")
    return wm.SMSG_QUEST_QUERY_RESPONSE(
        *header, rewards, choices, map_id, position, point, *texts, objectives, objective_texts
    )


class QuestMixin:
    def _init_quests(self):
        self.quests: dict[int, dict] = {}
        self.dialog: dict | None = None
        self.npc_texts: dict[int, list] = {}
        self._questgiver_level: int | None = None
        self._last_quest_log: dict = {}
        self._quest_query_pending: set[int] = set()

    def _reset_quest_observations(self) -> None:
        self.quests.clear()
        self.dialog = None
        self.npc_texts.clear()
        for obj in self.objects.wire_objects():
            obj.questgiver_status = None
        self._questgiver_level = None
        self._last_quest_log = {}
        self._quest_query_pending.clear()

    @property
    def quest_log(self) -> dict[int, dict]:
        me = self.objects.get(self.guid)
        if me is None:
            return {}
        log = {}
        for slot in range(QUEST_LOG_SLOTS):
            base = QUEST_LOG_START + QUEST_LOG_STRIDE * slot
            quest = me.fields.get(base, 0)
            if not quest:
                continue
            packed = me.fields.get(base + 1, 0)
            state = packed >> 24
            log[quest] = {
                "slot": slot,
                "quest_id": quest,
                "complete": bool(state & 1),
                "failed": bool(state & 2),
                "counts": [(packed >> (6 * i)) & 63 for i in range(4)],
                "timer": me.fields.get(base + 2, 0),
            }
        return log

    def _refresh_quest_log(self):
        log = self.quest_log
        changed = log != self._last_quest_log
        if changed:
            self._last_quest_log = log
            self.journal.record("quest_log", quests=list(log.values()))
        me = self.objects.get(self.guid)
        level = me.fields.get(wm.UpdateMaskValue.UNIT_LEVEL) if me is not None else None
        if changed or level != self._questgiver_level:
            self._questgiver_level = level
            for obj in self.objects.wire_objects():
                self._observe_questgiver(obj)
        self._quest_query_pending.intersection_update(log)
        send = getattr(self.conn, "send", None)
        if send is None:
            return
        for quest_id in log:
            known = self.quests.get(quest_id)
            if isinstance(known, dict) and isinstance(known.get("objectives"), list):
                continue
            if quest_id in self._quest_query_pending:
                continue
            self._quest_query_pending.add(quest_id)
            send(packets.CMSG_QUEST_QUERY, struct.pack("<I", quest_id))

    @property
    def questgiver_statuses(self) -> dict[int, str]:
        """The overhead marker view. Hidden spawns retain private status only."""
        return {
            obj.guid: obj.questgiver_status
            for obj in self.objects.objects.values()
            if obj.questgiver_status is not None
        }

    def _observe_questgiver(self, obj: WorldObject) -> None:
        if obj.kind != "creature":
            return
        obj.questgiver_status = None
        if self.conn is not None and self.perception.questgiver(obj):
            self.conn.send(packets.CMSG_QUESTGIVER_STATUS_QUERY, packets.guid_body(obj.guid))

    def _questgiver_error(self, guid):
        return self.perception.interaction_error(guid, ("creature", "gameobject"))

    @staticmethod
    def _dialog_guid(m):
        return getattr(m, "guid", getattr(m, "npc", getattr(m, "wiping_npc", None)))

    def _is_dialog_reply(self, p, guid):
        return p.name in DIALOG_KINDS and self._dialog_guid(p.message) == guid

    def _is_quest_failure(self, p, quest=None):
        return p.name in (
            "SMSG_QUESTGIVER_QUEST_INVALID",
            "SMSG_QUESTLOG_FULL",
            "SMSG_INVENTORY_CHANGE_FAILURE",
        ) or (p.name == "SMSG_QUESTGIVER_QUEST_FAILED" and p.message.quest_id == quest)

    def _quest_failure(self, action, p):
        if p is None:
            return self._failure(action, "timeout")
        if p.name == "SMSG_QUESTLOG_FULL":
            reason = "quest_log_full"
        elif p.name == "SMSG_INVENTORY_CHANGE_FAILURE":
            reason = reason_name(p.message.result)
        else:
            reason = reason_name(
                getattr(p.message, "reason", getattr(p.message, "msg", "server_rejected"))
            )
        return self._failure(action, reason)

    async def _dialog_action(self, action, opcode, guid, body, quest=None, *, service=False):
        error = self._questgiver_error(guid)
        if error:
            return self._failure(action, error)
        p = await self._game_request(
            action,
            opcode,
            body,
            lambda p: (
                (
                    self._is_dialog_reply(p, guid)
                    and (quest is None or getattr(p.message, "quest_id", None) == quest)
                )
                or service
                and p.name in DIALOG_SERVICE_KINDS
                and getattr(p.message, "vendor", self._dialog_guid(p.message)) == guid
                or self._is_quest_failure(p, quest)
            ),
        )
        if p is None or self._is_quest_failure(p, quest):
            return self._quest_failure(action, p)
        if p.name in DIALOG_SERVICE_KINDS:
            if self.dialog and self.dialog.get("guid") == guid:
                self.dialog = None
                self.journal.record("dialog_closed")
            kind = DIALOG_SERVICE_KINDS[p.name]
            if kind == "trainer_list":
                return {**self._observe_trainer_list(p.message), "kind": kind}
            if kind == "vendor_stock":
                return {**await self._observe_vendor_stock(p.message), "kind": kind}
            return {"result": "opened", "kind": kind}
        opened = self._dialog_data(DIALOG_KINDS[p.name], p.message)
        if p.name == "SMSG_GOSSIP_MESSAGE":
            text_id = p.message.title_text_id
            if text_id not in self.npc_texts:
                text = await self._game_request(
                    "npc_text",
                    packets.CMSG_NPC_TEXT_QUERY,
                    struct.pack("<IQ", text_id, guid),
                    lambda p: p.name == "SMSG_NPC_TEXT_UPDATE" and p.message.text_id == text_id,
                )
                if text is None:
                    return self._failure(action, "npc_text_timeout")
            if self.dialog and self.dialog.get("guid") == guid:
                self.dialog["texts"] = copy.deepcopy(self.npc_texts[text_id])
            opened["texts"] = copy.deepcopy(self.npc_texts[text_id])
        return {"result": "opened", **opened}

    async def talk_to(self, guid: int) -> dict:
        async with self._actions:
            obj = self.objects.get(guid)
            opcode = (
                packets.CMSG_GAMEOBJ_USE
                if obj and obj.kind == "gameobject"
                else (packets.CMSG_GOSSIP_HELLO)
            )
            return await self._dialog_action("talk_to", opcode, guid, packets.guid_body(guid))

    async def select_gossip(self, guid: int, option: int, code: str | None = None) -> dict:
        async with self._actions:
            if (
                not self.dialog
                or self.dialog.get("guid") != guid
                or not any(o["id"] == option for o in self.dialog.get("options", []))
            ):
                return self._failure("select_gossip", "no_such_option")
            selected = next(o for o in self.dialog["options"] if o["id"] == option)
            self._travel_gossip_pending = {
                "guid": guid,
                "option": option,
                "message": selected.get("message"),
                "selected_at": time.monotonic(),
            }
            try:
                result = await self._dialog_action(
                    "select_gossip",
                    packets.CMSG_GOSSIP_SELECT_OPTION,
                    guid,
                    packets.gossip_option(guid, option, code),
                    service=True,
                )
                if directions := (self._travel_gossip_pending or {}).get("directions"):
                    result["directions"] = directions
                return result
            finally:
                self._travel_gossip_pending = None

    async def quest_details(self, guid: int, quest: int) -> dict:
        async with self._actions:
            if quest not in self.quests and quest not in self.quest_log:
                return self._failure("quest_details", "unknown_quest")
            return await self._dialog_action(
                "quest_details",
                packets.CMSG_QUESTGIVER_QUERY_QUEST,
                guid,
                packets.quest_at(guid, quest),
                quest,
            )

    async def quest_info(self, quest: int) -> dict:
        async with self._actions:
            if quest not in self.quests and quest not in self.quest_log:
                return self._failure("quest_info", "unknown_quest")
            p = await self._game_request(
                "quest_info",
                packets.CMSG_QUEST_QUERY,
                struct.pack("<I", quest),
                lambda p: p.name == "SMSG_QUEST_QUERY_RESPONSE" and p.message.quest_id == quest,
            )
            return (
                {"result": "read", **copy.deepcopy(self.quests[quest])}
                if p
                else (self._failure("quest_info", "timeout"))
            )

    async def quest_status(self, guid: int) -> dict:
        async with self._actions:
            if error := self._questgiver_error(guid):
                return self._failure("quest_status", error)
            p = await self._game_request(
                "quest_status",
                packets.CMSG_QUESTGIVER_STATUS_QUERY,
                packets.guid_body(guid),
                lambda p: p.name == "SMSG_QUESTGIVER_STATUS" and p.message.guid == guid,
            )
            if p is None:
                return self._failure("quest_status", "timeout")
            if error := self._questgiver_error(guid):
                return self._failure("quest_status", error)
            status = reason_name(p.message.status)
            return {"result": "read", "status": status, "marker": questgiver_marker(status)}

    async def accept_quest(self, guid: int, quest: int) -> dict:
        async with self._actions:
            if error := self._questgiver_error(guid):
                return self._failure("accept_quest", error)
            if quest in self.quest_log:
                return self._failure("accept_quest", "already_in_log")
            if quest not in self.quests:
                return self._failure("accept_quest", "unknown_quest")
            p = await self._game_request(
                "accept_quest",
                packets.CMSG_QUESTGIVER_ACCEPT_QUEST,
                packets.quest_at(guid, quest),
                lambda p: quest in self.quest_log or self._is_quest_failure(p, quest),
            )
            if p is None or self._is_quest_failure(p, quest):
                return self._quest_failure("accept_quest", p)
            giver = self.objects.get(guid)
            anchor = (
                {
                    "map_id": self.map_id,
                    "giver_name": giver.name,
                    "giver_position": giver.position.rounded(),
                }
                if giver and giver.position and giver.name and self.map_id is not None
                else {}
            )
            self.journal.record("quest_accepted", quest_id=quest, guid=guid, **anchor)
            return {"result": "accepted", "quest_id": quest}

    async def complete_quest(self, guid: int, quest: int) -> dict:
        """Start turn-in and advance past a completed required-items screen."""
        async with self._actions:
            if quest not in self.quest_log:
                return self._failure("complete_quest", "not_in_log")
            turn_in = await self._dialog_action(
                "complete_quest",
                packets.CMSG_QUESTGIVER_COMPLETE_QUEST,
                guid,
                packets.quest_at(guid, quest),
                quest,
            )
            if (
                turn_in.get("kind") != "request_items"
                or turn_in.get("completable") != "completeable"
            ):
                if turn_in.get("reason") == "timeout":
                    turn_in["reward_phase"] = "request"
                return turn_in
            turn_in = await self._dialog_action(
                "request_reward",
                packets.CMSG_QUESTGIVER_REQUEST_REWARD,
                guid,
                packets.quest_at(guid, quest),
                quest,
            )
            if turn_in.get("reason") == "timeout":
                turn_in["reward_phase"] = "request"
            return turn_in

    async def request_reward(self, guid: int, quest: int) -> dict:
        async with self._actions:
            if quest not in self.quest_log:
                return self._failure("request_reward", "not_in_log")
            return await self._dialog_action(
                "request_reward",
                packets.CMSG_QUESTGIVER_REQUEST_REWARD,
                guid,
                packets.quest_at(guid, quest),
                quest,
            )

    def _reward_choices(self, dialog: dict) -> list[dict]:
        return [
            {**row, "choice_index": index, "name": self._item_info.get(row["item"], {}).get("name")}
            for index, row in enumerate(dialog.get("choice_item_rewards", ()))
        ]

    def quest_dialog_snapshot(self) -> dict | None:
        dialog = copy.deepcopy(self.dialog)
        if dialog and dialog.get("kind") == "offer_reward":
            dialog["choice_item_rewards"] = self._reward_choices(dialog)
        return dialog

    async def choose_reward(self, guid: int, quest: int, choice: int | str = 0) -> dict:
        """Select a reward by slot, item ID, name, or the displayed slot and name."""
        async with self._actions:
            if error := self._questgiver_error(guid):
                return self._failure("choose_reward", error)
            d = self.dialog or {}
            if (
                d.get("kind") != "offer_reward"
                or d.get("guid") != guid
                or d.get("quest_id") != quest
            ):
                return self._failure("choose_reward", "no_reward_offer")
            choices = self._reward_choices(d)
            number = numeric_reference(choice)
            if number is not None and 0 <= number < max(1, len(choices)):
                slot = number
            else:
                named = number is None and isinstance(choice, str)
                if named and any(not row["name"] for row in choices):
                    await self.wait_until(
                        lambda: (
                            self.dialog is not d
                            or all(row["name"] for row in self._reward_choices(d))
                        ),
                        timeout=2.0,
                    )
                    if self.dialog is not d:
                        return self._failure("choose_reward", "reward_offer_changed")
                    choices = self._reward_choices(d)
                    if any(not row["name"] for row in choices):
                        return self._failure(
                            "choose_reward", "reward_names_unavailable", choices=choices
                        )
                if named:
                    try:
                        slot = resolve_id(
                            choice,
                            field="reward",
                            choices=lambda: (
                                (row["choice_index"], (row["name"],)) for row in choices
                            ),
                        )
                    except AmbiguousReference:
                        return self._failure("choose_reward", "ambiguous_reward", choices=choices)
                    except ValueError:
                        return self._failure("choose_reward", "no_such_choice", choices=choices)
                else:
                    matches = [row["choice_index"] for row in choices if number == row["item"]]
                    if len(matches) != 1:
                        reason = "ambiguous_reward" if matches else "no_such_choice"
                        return self._failure("choose_reward", reason, choices=choices)
                    slot = matches[0]
            p = await self._game_request(
                "choose_reward",
                packets.CMSG_QUESTGIVER_CHOOSE_REWARD,
                packets.quest_reward(guid, quest, slot),
                lambda p: (
                    (p.name == "SMSG_QUESTGIVER_QUEST_COMPLETE" and p.message.quest_id == quest)
                    or self._is_quest_failure(p, quest)
                ),
            )
            if p is None or self._is_quest_failure(p, quest):
                failure = self._quest_failure("choose_reward", p)
                if p is None:
                    failure["reward_phase"] = "claim"
                    if self.dialog is d:
                        self.dialog = None
                return failure
            return {"result": "rewarded", **observation(p.message)}

    async def abandon_quest(self, quest: int) -> dict:
        async with self._actions:
            if quest not in self.quest_log:
                return self._failure("abandon_quest", "not_in_log")
            slot = self.quest_log[quest]["slot"]
            p = await self._game_request(
                "abandon_quest",
                packets.CMSG_QUESTLOG_REMOVE_QUEST,
                bytes([slot]),
                lambda p: quest not in self.quest_log or self._is_quest_failure(p, quest),
            )
            if p is None or self._is_quest_failure(p, quest):
                return self._quest_failure("abandon_quest", p)
            self.journal.record("quest_abandoned", quest_id=quest)
            return {"result": "abandoned", "quest_id": quest}

    @staticmethod
    def _dialog_data(kind, m):
        data = observation(m)
        data["guid"] = data.pop("npc", data.get("guid"))
        if kind == "gossip":
            data["options"] = data.pop("gossips")
        elif kind == "talent_wipe_confirm":
            data["guid"] = data.pop("wiping_npc")
            data["cost"] = data.pop("cost_in_copper")
        return {"kind": kind, **data}

    def _set_dialog(self, kind, m):
        self.dialog = self._dialog_data(kind, m)
        data = {key: value for key, value in self.dialog.items() if key != "kind"}
        quest = data.get("quest_id")
        if quest:
            cached = self.quests.setdefault(quest, {})
            if kind == "offer_reward":
                for reward in data.get("choice_item_rewards", ()):
                    item = reward["item"]
                    if item not in self._item_info:
                        self._query(
                            "item",
                            item,
                            packets.CMSG_ITEM_QUERY_SINGLE,
                            packets.item_query(item, 0),
                        )
                source = self.objects.get(data["guid"])
                if source and source.name:
                    cached["last_reward_offer_source"] = source.name
            # Dialog packets can carry prose under the same key as query counters.
            # Keep the structured objectives used to derive quest completion.
            if isinstance(cached.get("objectives"), list) and not isinstance(
                data.get("objectives"), list
            ):
                data.pop("objectives", None)
            cached.update(data)
        for q in data.get("quests", data.get("quest_items", [])):
            self.quests.setdefault(q["quest_id"], {}).update(q)
        source = self.objects.get(data["guid"]) if kind == "quest_details" else None
        self.journal.record(
            "dialog",
            dialog=copy.deepcopy(self.dialog),
            **(
                {"source": {"name": source.name, "map_id": self.map_id}}
                if source and source.name and self.map_id is not None
                else {}
            ),
        )
        self._travel_on_dialog(copy.deepcopy(self.dialog))

    def _on_SMSG_GOSSIP_MESSAGE(self, m):
        self._set_dialog("gossip", m)

    def _on_SMSG_GOSSIP_POI(self, m):
        selected = copy.deepcopy(self._travel_gossip_pending)
        position = {"x": round(float(m.position.x), 2), "y": round(float(m.position.y), 2)}
        if self._travel_gossip_pending is not None:
            self._travel_gossip_pending.setdefault("directions", []).append(
                {"name": m.location_name or selected.get("message"), "position": position}
            )
        self.journal.record(
            "gossip_poi",
            flags=int(m.flags),
            position=position,
            icon=int(m.icon),
            data=int(m.data),
            location_name=m.location_name,
            selected_option=selected.get("option") if selected else None,
        )
        self._travel_on_gossip_poi(m, selected)

    def _on_MSG_TALENT_WIPE_CONFIRM_Server(self, m):
        self._set_dialog("talent_wipe_confirm", m)

    def _on_SMSG_NPC_TEXT_UPDATE(self, m):
        self.npc_texts[m.text_id] = observation(m.texts)
        self.journal.record("npc_text", text_id=m.text_id, texts=observation(m.texts))
        self._travel_on_npc_text(int(m.text_id), self.npc_texts[m.text_id])

    def _on_SMSG_QUESTGIVER_QUEST_LIST(self, m):
        self._set_dialog("quest_list", m)

    def _on_SMSG_QUESTGIVER_QUEST_DETAILS(self, m):
        self._set_dialog("quest_details", m)

    def _on_SMSG_QUESTGIVER_REQUEST_ITEMS(self, m):
        self._set_dialog("request_items", m)

    def _on_SMSG_QUESTGIVER_OFFER_REWARD(self, m):
        self._set_dialog("offer_reward", m)

    def _on_SMSG_GOSSIP_COMPLETE(self, m):
        self.dialog = None
        self.journal.record("dialog_closed")

    def _on_SMSG_QUEST_QUERY_RESPONSE(self, m):
        self._quest_query_pending.discard(m.quest_id)
        info = observation(m)
        self.quests.setdefault(m.quest_id, {}).update(info)
        self.journal.record("quest_info", **info)
        for requirement in info.get("objectives") or ():
            creature = requirement.get("creature_id", 0)
            if creature & 0x80000000:
                entry = creature & 0x7FFFFFFF
                if entry and entry not in self._gameobject_names:
                    self._query(
                        "gameobject",
                        entry,
                        packets.CMSG_GAMEOBJECT_QUERY,
                        packets.gameobject_query(entry, 0),
                    )
            elif creature and creature not in self._creature_names:
                self._query(
                    "creature",
                    creature,
                    packets.CMSG_CREATURE_QUERY,
                    packets.creature_query(creature, 0),
                )
            item = requirement.get("required_item_id")
            if item and item not in self._item_info:
                self._query(
                    "item", item, packets.CMSG_ITEM_QUERY_SINGLE, packets.item_query(item, 0)
                )

    def _on_SMSG_QUESTGIVER_STATUS(self, m):
        obj = self.objects.raw(m.guid)
        if obj is None:
            return
        if self.perception.online and not self.perception.questgiver(obj):
            return
        obj.questgiver_status = reason_name(m.status)
        if self.objects.get(m.guid) is obj:
            self.journal.record("questgiver_status", guid=m.guid, status=obj.questgiver_status)

    def _on_SMSG_QUESTGIVER_QUEST_COMPLETE(self, m):
        self.dialog = None
        reward = observation(m)
        if title := self.quests.get(m.quest_id, {}).get("title"):
            reward["title"] = title
        self.journal.record("quest_rewarded", **reward)

    def _on_SMSG_LOG_XPGAIN(self, m):
        self.journal.record("xp_gained", **observation(m))

    def _on_SMSG_QUESTUPDATE_COMPLETE(self, m):
        self.journal.record("quest_complete", quest_id=m.quest_id)

    def _on_SMSG_QUESTUPDATE_ADD_KILL(self, m):
        self.journal.record("quest_kill", **observation(m))

    def _on_SMSG_QUESTUPDATE_ADD_ITEM(self, m):
        self.journal.record("quest_item", **observation(m))

    def _on_SMSG_QUESTGIVER_QUEST_INVALID(self, m):
        self._failure("quest", reason_name(m.msg))

    def _on_SMSG_QUESTGIVER_QUEST_FAILED(self, m):
        self._failure("quest", reason_name(m.reason), quest_id=m.quest_id)

    def _on_SMSG_QUESTLOG_FULL(self, m):
        self._failure("quest", "quest_log_full")

    def _on_SMSG_QUESTUPDATE_FAILED(self, m):
        self.journal.record("quest_failed", quest_id=m.quest_id)

    def _on_SMSG_QUESTUPDATE_FAILEDTIMER(self, m):
        self.journal.record("quest_failed", quest_id=m.quest_id, reason="timer_expired")

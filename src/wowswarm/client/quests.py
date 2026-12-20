"""Quest UI and log, built exclusively from this character's server messages."""

from __future__ import annotations

import copy
import enum
import re
import struct
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, is_dataclass

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import reason_name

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


_SPEAK_TAIL = (
    r"(?=\s+(?i:inside|in|at|near|outside|by|on|beside|within|between|"
    r"when|after|before|once|if|and|then|to|from|for)\b|[.,;:]|$)"
)
_LOCATION_TAIL = r"(?=\s+(?i:when|after|before|once|if|and|then|to|from|for)\b|,|[.;:]|$)"

_SPEAK_WITH = re.compile(
    r"\b(?i:(?:speak with|speak to|talk to|return to|report to|seek out|find|locate|"
    r"look for|meet)|(?:deliver|take|bring)\s+[^.,;:]+?\s+to)\s+"
    r"(?:(?i:the\s+)?[A-Za-z]+\s+(?i:known as|named)\s+)?"
    r"([A-Z][A-Za-z'\" -]+?)" + _SPEAK_TAIL
)

_BRING_RECIPIENT = re.compile(
    r"^\s*(?i:bring|deliver|take)\s+"
    r"([A-Z][A-Za-z' -]+?)"
    r"(?:\s+(?i:in|at|near|outside(?:\s+of)?|of)\s+[A-Z][A-Za-z' -]+?)?"
    r"\s+(?i:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|a|an|the)\s+"
)

_NPC_NEEDS_YOU = re.compile(
    r"^\s*([A-Z][A-Za-z'\" .-]+?)"
    r"(?:\s+(?i:of|in|at|near|outside(?:\s+of)?)\s+"
    r"(?i:the\s+)?"
    r"(?:(?i:town|city|village|outpost|camp|settlement)\s+(?i:of)\s+)?"
    r"([A-Z][A-Za-z'\" .-]+?))?"
    r"\s+(?:(?i:needs|wants|asks)\s+you\b|(?i:requires)\b)"
)

_RETURN_TO = re.compile(r"\breturn to\s+([A-Z][A-Za-z'\" .-]+?)" + _SPEAK_TAIL)

_RETURN_WITH_OBJECT = re.compile(r"\breturn\b[^.,;:]*?\bto\s+([A-Z][A-Za-z'\" .-]+?)" + _SPEAK_TAIL)

_QUEST_LOCATION = re.compile(r"\b(?:to|at|near)\s+([A-Z][A-Za-z'\" .-]+?)" + _LOCATION_TAIL)

_TO_THE_LOCATION = re.compile(r"\bto\s+(?i:the)\s+([A-Z][A-Za-z'\" .-]+?)" + _LOCATION_TAIL)

_TRAVEL_LOCATION = re.compile(
    r"\b(?:past|through|towards?|across|beyond|around|into|via)\s+"
    r"(?:(?i:the)\s+)?([A-Z][A-Za-z'\" .-]+?)" + _LOCATION_TAIL
)

_IN_LOCATION = re.compile(r"\b(?i:in|at|near)\s+([A-Z][A-Za-z'\" .-]+?)" + _LOCATION_TAIL)

_NESTED_LOCATION = re.compile(r"\s(?i:in|at|near)\s+[A-Z]")


def _normalize_quest_text(value: object) -> str:
    text = str(value or "").replace("$B", " ").replace("$b", " ")
    return re.sub(r"\s+", " ", text).strip()


def quest_target_summary(
    info: dict,
    creature_names: Mapping[int, str] | None = None,
    item_names: Mapping[int, str] | None = None,
    gameobject_names: Mapping[int, str] | None = None,
) -> dict:
    """Extract actionable targets only from quest data this client received."""
    text = _normalize_quest_text(info.get("objective_text", ""))
    details = _normalize_quest_text(info.get("details", ""))
    names = creature_names or {}
    item_labels = item_names or {}
    object_labels = gameobject_names or {}
    objective_lines = [
        normalized
        for line in info.get("objective_texts", [])
        if (normalized := _normalize_quest_text(line))
    ]
    text_parts = [part for part in [text, *objective_lines] if part]
    location_parts = [part for part in [text, details, *objective_lines] if part]
    objectives = info.get("objectives", [])
    kill_targets = []
    item_targets = []
    gameobject_targets = []
    for index, objective in enumerate(objectives):
        if not isinstance(objective, dict):
            continue
        creature_id = int(objective.get("creature_id") or 0)
        gameobject_id = int(objective.get("gameobject_id") or 0)
        if not gameobject_id and creature_id & 0x80000000:
            gameobject_id = creature_id & 0x7FFFFFFF
            creature_id = 0
        if creature_id:
            target = {
                "index": index,
                "creature_id": creature_id,
                "count": int(objective.get("kill_count") or 0),
            }
            label = objective.get("label") or names.get(creature_id)
            if isinstance(label, str) and label.strip():
                target["name"] = label.strip()[:48]
            kill_targets.append(target)
        elif gameobject_id:
            target = {
                "index": index,
                "gameobject_id": gameobject_id,
                "count": int(objective.get("kill_count") or 0),
            }
            label = objective.get("label") or object_labels.get(gameobject_id)
            if isinstance(label, str) and label.strip():
                target["name"] = label.strip()[:48]
            gameobject_targets.append(target)
        if objective.get("required_item_id"):
            item_id = int(objective["required_item_id"])
            target = {
                "index": index,
                "item_id": item_id,
                "count": int(objective.get("required_item_count") or 0),
            }
            label = objective.get("label") or item_labels.get(item_id)
            if isinstance(label, str) and label.strip():
                target["name"] = label.strip()[:48]
            item_targets.append(target)
    speak_with = []
    return_targets = []
    npc_locations = []
    location_targets = []
    for part in text_parts:
        speak_with.extend(match.strip() for match in _SPEAK_WITH.findall(part))
        match = _BRING_RECIPIENT.match(part)
        if match:
            speak_with.append(match.group(1).strip())
        match = _NPC_NEEDS_YOU.match(part)
        if match:
            speak_with.append(match.group(1).strip())
            if match.group(2):
                npc_locations.append(match.group(2).strip())
        return_targets.extend(match.strip() for match in _RETURN_TO.findall(part))
        return_targets.extend(match.strip() for match in _RETURN_WITH_OBJECT.findall(part))
        speak_with.extend(match.strip() for match in _RETURN_WITH_OBJECT.findall(part))
    for part in location_parts:
        location_targets.extend(match.strip() for match in _IN_LOCATION.findall(part))
        for pattern in (_QUEST_LOCATION, _TO_THE_LOCATION, _TRAVEL_LOCATION):
            for name in pattern.findall(part):
                cleaned = name.strip()
                if cleaned and not _NESTED_LOCATION.search(cleaned):
                    location_targets.append(cleaned)
    return_targets = list(dict.fromkeys(return_targets))
    location_targets = [
        name
        for name in dict.fromkeys(location_targets)
        if name.casefold() not in {target.casefold() for target in return_targets}
    ]
    if gameobject_targets:
        if return_targets:
            speak_with = return_targets
        else:
            object_names = {
                str(target.get("name", "")).casefold()
                for target in gameobject_targets
                if target.get("name")
            }
            object_names.update(name.casefold() for name in location_targets)
            speak_with = [name for name in speak_with if name.casefold() not in object_names]
        if location_targets:
            for target in gameobject_targets:
                if not target.get("name"):
                    target["text_name"] = location_targets[0]
    speak_with = list(dict.fromkeys(speak_with))
    speak_with_locations = list(dict.fromkeys(npc_locations))
    for name in speak_with:
        pattern = re.compile(
            rf"\b(?i:{re.escape(name)})\s+(?i:in|at|near)\s+"
            r"([A-Z][A-Za-z'\" .-]+?)" + _LOCATION_TAIL
        )
        for part in text_parts:
            speak_with_locations.extend(match.strip() for match in pattern.findall(part))
    speak_with_locations = list(dict.fromkeys(speak_with_locations))
    lowered_text = text.strip().casefold()
    if not speak_with:
        speak_with_role = ""
    elif kill_targets or gameobject_targets:
        speak_with_role = "turn_in"
    elif item_targets:
        deliver_now = lowered_text.startswith(("deliver ", "take "))
        speak_with_role = "objective" if deliver_now and return_targets else "turn_in"
    elif "then return" in lowered_text or "before returning" in lowered_text:
        speak_with_role = "turn_in"
    elif lowered_text.startswith(
        (
            "seek ",
            "find ",
            "locate ",
            "look for ",
            "speak with ",
            "speak to ",
            "talk to ",
            "meet ",
            "report to ",
        )
    ):
        speak_with_role = "objective"
    else:
        speak_with_role = "turn_in"
    return {
        "objective_text": text,
        "objective_lines": objective_lines,
        "speak_with": speak_with,
        "speak_with_role": speak_with_role,
        "kill_creature_ids": list(dict.fromkeys(item["creature_id"] for item in kill_targets)),
        "kill_targets": kill_targets,
        "required_item_ids": list(dict.fromkeys(item["item_id"] for item in item_targets)),
        "item_targets": item_targets,
        "gameobject_ids": list(dict.fromkeys(item["gameobject_id"] for item in gameobject_targets)),
        "gameobject_targets": gameobject_targets,
        "location_targets": location_targets,
        "speak_with_locations": speak_with_locations,
    }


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
        if not item_required or not item_id:
            continue
        owned = sum(
            int(item.get("count") or 0)
            for item in inventory
            if int(item.get("entry") or 0) == item_id
        )
        counts[index] = max(counts[index], min(owned, item_required))
    return counts


def quest_objectives_satisfied(status: dict, info: dict, inventory: list[dict]) -> bool:
    """Whether every kill and item requirement in a known quest is satisfied."""
    objectives = info.get("objectives")
    if not isinstance(objectives, list):
        return False
    counts = observed_quest_counts(status, info, inventory)
    has_requirement = False
    for index, objective in enumerate(objectives[:4]):
        if not isinstance(objective, dict):
            continue
        kill_required = int(objective.get("kill_count") or 0)
        if kill_required > 0:
            has_requirement = True
            if counts[index] < kill_required:
                return False
        item_required = int(objective.get("required_item_count") or 0)
        if item_required > 0:
            has_requirement = True
            if counts[index] < item_required:
                return False
    return has_requirement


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
        self.questgiver_statuses: dict[int, str] = {}
        self._last_quest_log: dict = {}
        self._quest_query_pending: set[int] = set()

    def _reset_quest_observations(self) -> None:
        self.quests.clear()
        self.dialog = None
        self.npc_texts.clear()
        self.questgiver_statuses.clear()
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
        if log != self._last_quest_log:
            self._last_quest_log = log
            self.journal.record("quest_log", quests=list(log.values()))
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

    def _questgiver_error(self, guid):
        obj = self.objects.get(guid)
        if obj is None or obj.kind not in ("creature", "gameobject"):
            return "not_visible"
        return None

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

    async def _dialog_action(self, action, opcode, guid, body, quest=None):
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
                or self._is_quest_failure(p, quest)
            ),
        )
        if p is None or self._is_quest_failure(p, quest):
            return self._quest_failure(action, p)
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
                return await self._dialog_action(
                    "select_gossip",
                    packets.CMSG_GOSSIP_SELECT_OPTION,
                    guid,
                    packets.gossip_option(guid, option, code),
                )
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
            status = self.questgiver_statuses[guid]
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
            self.journal.record("quest_accepted", quest_id=quest, guid=guid)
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
                return turn_in
            return await self._dialog_action(
                "complete_quest",
                packets.CMSG_QUESTGIVER_REQUEST_REWARD,
                guid,
                packets.quest_at(guid, quest),
                quest,
            )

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

    async def choose_reward(self, guid: int, quest: int, choice: int = 0) -> dict:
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
            if not 0 <= choice < max(1, len(d["choice_item_rewards"])):
                return self._failure("choose_reward", "no_such_choice")
            p = await self._game_request(
                "choose_reward",
                packets.CMSG_QUESTGIVER_CHOOSE_REWARD,
                packets.quest_reward(guid, quest, choice),
                lambda p: (
                    (p.name == "SMSG_QUESTGIVER_QUEST_COMPLETE" and p.message.quest_id == quest)
                    or self._is_quest_failure(p, quest)
                ),
            )
            if p is None or self._is_quest_failure(p, quest):
                return self._quest_failure("choose_reward", p)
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
            # Dialog packets can carry prose under the same key as query counters.
            # Keep the structured objectives used to derive quest completion.
            if isinstance(cached.get("objectives"), list) and not isinstance(
                data.get("objectives"), list
            ):
                data.pop("objectives", None)
            cached.update(data)
        for q in data.get("quests", data.get("quest_items", [])):
            self.quests.setdefault(q["quest_id"], {}).update(q)
        self.journal.record("dialog", dialog=copy.deepcopy(self.dialog))
        self._travel_on_dialog(copy.deepcopy(self.dialog))

    def _on_SMSG_GOSSIP_MESSAGE(self, m):
        self._set_dialog("gossip", m)

    def _on_SMSG_GOSSIP_POI(self, m):
        selected = copy.deepcopy(self._travel_gossip_pending)
        self.journal.record(
            "gossip_poi",
            flags=int(m.flags),
            position={"x": round(float(m.position.x), 2), "y": round(float(m.position.y), 2)},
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
        self.quests.setdefault(m.quest_id, {}).update(observation(m))
        self.journal.record("quest_info", **observation(m))

    def _on_SMSG_QUESTGIVER_STATUS(self, m):
        status = reason_name(m.status)
        self.questgiver_statuses[m.guid] = status
        self.journal.record("questgiver_status", guid=m.guid, status=status)

    def _on_SMSG_QUESTGIVER_QUEST_COMPLETE(self, m):
        self.dialog = None
        self.journal.record("quest_rewarded", **observation(m))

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

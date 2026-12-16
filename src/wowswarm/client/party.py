"""In-person parties and visibility-filtered party observations.

The server sends party state beyond what a character can see. This client
enforces R5a before anything reaches its journal or policy snapshot: invitations
need a visible inviter within /say range, and party stats plus raid targets are
kept only for units currently present in the client's object set.
"""

from __future__ import annotations

import asyncio
import copy
import enum
import struct
from dataclasses import dataclass

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text, reason_name

SAY_RANGE = 25.0

PARTY_STAT_FIELDS = (
    "status",
    "current_health",
    "max_health",
    "power",
    "current_power",
    "max_power",
    "level",
    "area",
    "position_x",
    "position_y",
    "auras",
    "negative_auras",
    "pet",
    "pet_name",
    "pet_display_id",
    "pet_current_health",
    "pet_max_health",
    "pet_power_type",
    "pet_current_power",
    "pet_max_power",
    "pet_auras",
)

VISIBLE_MEMBER_FIELDS = (
    "position",
    "distance",
    "level",
    "health",
    "max_health",
    "mana",
    "rage",
    "energy",
)

# GroupUpdateFlags in the 1.12 protocol. The generated wow_world_messages
# reader uses later/incorrect field widths for zone, position and aura masks.
GROUP_UPDATE_FLAG_STATUS = 1 << 0
GROUP_UPDATE_FLAG_CUR_HP = 1 << 1
GROUP_UPDATE_FLAG_MAX_HP = 1 << 2
GROUP_UPDATE_FLAG_POWER_TYPE = 1 << 3
GROUP_UPDATE_FLAG_CUR_POWER = 1 << 4
GROUP_UPDATE_FLAG_MAX_POWER = 1 << 5
GROUP_UPDATE_FLAG_LEVEL = 1 << 6
GROUP_UPDATE_FLAG_ZONE = 1 << 7
GROUP_UPDATE_FLAG_POSITION = 1 << 8
GROUP_UPDATE_FLAG_AURAS = 1 << 9
GROUP_UPDATE_FLAG_AURAS_NEGATIVE = 1 << 10
GROUP_UPDATE_FLAG_PET_GUID = 1 << 11
GROUP_UPDATE_FLAG_PET_NAME = 1 << 12
GROUP_UPDATE_FLAG_PET_MODEL_ID = 1 << 13
GROUP_UPDATE_FLAG_PET_CUR_HP = 1 << 14
GROUP_UPDATE_FLAG_PET_MAX_HP = 1 << 15
GROUP_UPDATE_FLAG_PET_POWER_TYPE = 1 << 16
GROUP_UPDATE_FLAG_PET_CUR_POWER = 1 << 17
GROUP_UPDATE_FLAG_PET_MAX_POWER = 1 << 18
GROUP_UPDATE_FLAG_PET_AURAS = 1 << 19
GROUP_UPDATE_FLAG_PET_AURAS_NEGATIVE = 1 << 20


@dataclass
class PartyMemberStats:
    guid: int
    mask: int
    values: dict


async def _read_aura_mask(reader, bits: int):
    mask = await wm.read_int(reader, bits // 8)
    spells = []
    for index in range(bits):
        if mask & (1 << index):
            spells.append(await wm.read_int(reader, 2))
    return {"mask": mask, "spells": spells}


async def read_party_member_stats(reader) -> PartyMemberStats:
    """Read the 1.12.1 party stats layout used by VMaNGOS.

    ``wow_world_messages`` reads zone as u32, positions as u16, and aura masks as
    a newer variable layout. In this protocol zone is u16, position is two signed
    u16 values, positive aura masks are u32, and negative/pet masks are u16.
    """
    guid = await wm.read_packed_guid(reader)
    mask = await wm.read_int(reader, 4)
    values = {}

    if mask & GROUP_UPDATE_FLAG_STATUS:
        values["status"] = await wm.read_int(reader, 1)
    if mask & GROUP_UPDATE_FLAG_CUR_HP:
        values["current_health"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_MAX_HP:
        values["max_health"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_POWER_TYPE:
        values["power"] = await wm.read_int(reader, 1)
    if mask & GROUP_UPDATE_FLAG_CUR_POWER:
        values["current_power"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_MAX_POWER:
        values["max_power"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_LEVEL:
        values["level"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_ZONE:
        area = await wm.read_int(reader, 2)
        try:
            values["area"] = wm.Area(area)
        except ValueError:
            values["area"] = area
    if mask & GROUP_UPDATE_FLAG_POSITION:
        values["position_x"], values["position_y"] = struct.unpack(
            "<hh", await reader.readexactly(4)
        )
    if mask & GROUP_UPDATE_FLAG_AURAS:
        values["auras"] = await _read_aura_mask(reader, 32)
    if mask & GROUP_UPDATE_FLAG_AURAS_NEGATIVE:
        values["negative_auras"] = await _read_aura_mask(reader, 16)
    if mask & GROUP_UPDATE_FLAG_PET_GUID:
        values["pet"] = await wm.read_int(reader, 8)
    if mask & GROUP_UPDATE_FLAG_PET_NAME:
        values["pet_name"] = await wm.read_cstring(reader)
    if mask & GROUP_UPDATE_FLAG_PET_MODEL_ID:
        values["pet_display_id"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_PET_CUR_HP:
        values["pet_current_health"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_PET_MAX_HP:
        values["pet_max_health"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_PET_POWER_TYPE:
        values["pet_power_type"] = await wm.read_int(reader, 1)
    if mask & GROUP_UPDATE_FLAG_PET_CUR_POWER:
        values["pet_current_power"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_PET_MAX_POWER:
        values["pet_max_power"] = await wm.read_int(reader, 2)
    if mask & GROUP_UPDATE_FLAG_PET_AURAS:
        values["pet_auras"] = await _read_aura_mask(reader, 32)
    if mask & GROUP_UPDATE_FLAG_PET_AURAS_NEGATIVE:
        values["pet_negative_auras"] = await _read_aura_mask(reader, 16)
    if not reader.at_eof():
        raise ValueError("trailing party member stats bytes")
    return PartyMemberStats(guid, mask, values)


def _value(value):
    if isinstance(value, enum.Enum):
        return value.name.lower()
    if isinstance(value, (list, tuple)):
        return [_value(item) for item in value]
    return value


class PartyMixin:
    def _init_party(self) -> None:
        self._group: dict | None = None
        self._party_invitation: dict | None = None
        self._party_member_stats: dict[int, dict] = {}
        self._visible_raid_targets: dict[int, int] = {}
        # Packet-level counters let tests prove that a broadcast arrived and was
        # filtered. They are deliberately not exposed through the policy API.
        self._discarded_party_member_updates = 0
        self._discarded_raid_targets = 0
        self._party_actions = asyncio.Lock()

    def _reset_party_observations(self) -> None:
        self._group = None
        self._party_invitation = None
        self._party_member_stats.clear()
        self._visible_raid_targets.clear()

    # --------------------------------------------------------------- visibility

    def _party_player_in_say_range(self, guid: int):
        obj = self.objects.get(guid)
        if obj is None:
            return None, "not_visible"
        if obj.kind != "player":
            return None, "not_player"
        if self.position is None:
            return None, "no_position"
        position = obj.current_position()
        if position is None:
            return None, "no_position"
        if self.position.distance_to(position) > SAY_RANGE:
            return None, "out_of_say_range"
        if not obj.name:
            return None, "not_identified"
        return obj, None

    def _party_player_named_nearby(self, name: str):
        if self.position is None:
            return None
        for obj in self.objects.objects.values():
            if obj.kind != "player" or obj.name != name:
                continue
            position = obj.current_position()
            if position is not None and self.position.distance_to(position) <= SAY_RANGE:
                return obj
        return None

    def _visible_player(self, guid: int) -> bool:
        obj = self.objects.get(guid)
        return obj is not None and obj.kind == "player"

    def _visible_unit(self, guid: int) -> bool:
        obj = self.objects.get(guid)
        return obj is not None and obj.is_unit

    # --------------------------------------------------------------- policy data

    @property
    def party(self) -> dict:
        """Group membership plus party details for currently visible players."""
        snapshot: dict = {
            "group_type": None,
            "leader": None,
            "members": [],
            "invitation": copy.deepcopy(self._party_invitation),
        }
        group = self._group
        if group is None:
            return snapshot

        snapshot["group_type"] = group["group_type"]
        snapshot["leader"] = guid_text(group["leader"])
        for raw in group["members"]:
            guid = raw["guid"]
            member = {
                "guid": guid_text(guid),
                "name": raw["name"],
                "online": raw["online"],
                "flags": raw["flags"],
                "leader": guid == group["leader"],
                "self": guid == self.guid,
                "visible": self._visible_player(guid),
            }
            obj = self.objects.get(guid)
            if member["visible"] and obj is not None:
                described = obj.describe(self.position)
                for key in VISIBLE_MEMBER_FIELDS:
                    if key in described:
                        member[key] = described[key]
                stats = self._party_member_stats.get(guid, {})
                if "zone" in stats:
                    member["zone"] = stats["zone"]
            snapshot["members"].append(member)
        return snapshot

    @property
    def raid_targets(self) -> list[dict]:
        """Raid icons on units this client can currently see."""
        targets = []
        for guid, icon in self._visible_raid_targets.items():
            obj = self.objects.get(guid)
            if obj is None or not obj.is_unit:
                continue
            item = {"guid": guid_text(guid), "icon": icon}
            if obj.name:
                item["name"] = obj.name
            targets.append(item)
        targets.sort(key=lambda item: (item["icon"], item["guid"]))
        return targets

    # ------------------------------------------------------------------ actions

    async def invite(self, guid: int) -> dict:
        """Invite a player this client sees within /say range.

        Callers provide a unit GUID from their own observation. ``GameAPI.invite``
        additionally requires the detached unit object and resolves its GUID here.
        """
        async with self._party_actions:
            obj, error = self._party_player_in_say_range(guid)
            if error is not None:
                return self._failure("invite", error, target=guid_text(guid))
            assert obj is not None and obj.name is not None
            p = await self._game_request(
                "invite",
                packets.CMSG_GROUP_INVITE,
                packets.cstring(obj.name),
                lambda p: (
                    p.name == "SMSG_PARTY_COMMAND_RESULT"
                    and p.message.operation == wm.PartyOperation.INVITE
                    and p.message.member == obj.name
                ),
            )
            if p is None:
                return self._failure("invite", "timeout", target=guid_text(guid))
            if p.message.result != wm.PartyResult.SUCCESS:
                return self._failure(
                    "invite",
                    reason_name(p.message.result),
                    target=guid_text(guid),
                )
            self.journal.record("party_invite_sent", target=guid_text(guid), name=obj.name)
            return {"result": "invited", "target": guid_text(guid), "name": obj.name}

    async def accept_invite(self) -> dict:
        async with self._party_actions:
            if self._party_invitation is None:
                return self._failure("accept_invite", "no_invitation")
            p = await self._game_request(
                "accept_invite",
                packets.CMSG_GROUP_ACCEPT,
                b"",
                lambda p: p.name == "SMSG_GROUP_LIST",
            )
            if p is None:
                return self._failure("accept_invite", "timeout")
            self._party_invitation = None
            return {"result": "joined"}

    async def decline_invite(self) -> dict:
        async with self._party_actions:
            if self._party_invitation is None:
                return self._failure("decline_invite", "no_invitation")
            assert self.conn is not None
            self.journal.record(
                "action_sent",
                action="decline_invite",
                inviter=self._party_invitation["inviter"],
            )
            self.conn.send(packets.CMSG_GROUP_DECLINE)
            await self.conn.drain()
            self._party_invitation = None
            return {"result": "declined"}

    # The one unavoidable protocol bypass: an unsolicited invitation carries a
    # name and no GUID, so this trusted client can only exercise the server's
    # remote-invite path directly. It is not part of GameAPI or its dispatcher.
    async def _send_group_invite_to_name(self, name: str) -> None:
        assert self.conn is not None
        self.conn.send(packets.CMSG_GROUP_INVITE, packets.cstring(name))
        await self.conn.drain()

    # ------------------------------------------------------------ server packets

    def _on_SMSG_GROUP_INVITE(self, m) -> None:
        inviter = self._party_player_named_nearby(m.name)
        if inviter is None:
            # The packet itself is filtered out, including from the journal: an
            # agent never learns that a remote invitation happened (R5a).
            if self.conn is not None and self._group is None:
                self.conn.send(packets.CMSG_GROUP_DECLINE)
            return
        distance = self.position.distance_to(inviter.current_position())
        self._party_invitation = {
            "inviter": guid_text(inviter.guid),
            "name": inviter.name,
            "distance": round(distance, 1),
        }
        self.journal.record("party_invite", **self._party_invitation)

    def _on_SMSG_GROUP_DECLINE(self, m) -> None:
        self.journal.record("party_invite_declined", name=m.name)

    def _on_SMSG_GROUP_LIST(self, m) -> None:
        first = self._group is None
        # Vanilla's group list contains everyone except the receiving player.
        # The receiver still knows that it is in this group, so add only our own
        # already-known identity before presenting the complete party roster.
        members = []
        if self.guid is not None and all(member.guid != self.guid for member in m.members):
            members.append(
                {
                    "guid": self.guid,
                    "name": self.character.name if self.character is not None else "",
                    "online": True,
                    "flags": 0,
                }
            )
        members.extend(
            {
                "guid": member.guid,
                "name": member.name,
                "online": bool(member.is_online),
                "flags": member.flags,
            }
            for member in m.members
        )
        self._group = {
            "group_type": _value(m.group_type),
            "leader": m.leader,
            "members": members,
        }
        self._party_invitation = None
        # Do not retain a previous member's packet-supplied zone after they leave.
        active = {member["guid"] for member in members}
        for guid in list(self._party_member_stats):
            if guid not in active:
                self._party_member_stats.pop(guid, None)
        public = {
            "group_type": self._group["group_type"],
            "leader": guid_text(m.leader),
            "members": [{**member, "guid": guid_text(member["guid"])} for member in members],
        }
        self.journal.record("party_joined" if first else "party_updated", **public)

    def _on_SMSG_GROUP_SET_LEADER(self, m) -> None:
        if self._group is None:
            return
        member = next((item for item in self._group["members"] if item["name"] == m.name), None)
        if member is not None:
            self._group["leader"] = member["guid"]
        self.journal.record("party_leader", name=m.name)

    def _leave_party(self, kind: str, **data) -> None:
        if self._group is None:
            return
        self._group = None
        self._party_member_stats.clear()
        self.journal.record(kind, **data)

    def _on_SMSG_GROUP_DESTROYED(self, m) -> None:
        self._leave_party("party_left", reason="destroyed")

    def _on_SMSG_GROUP_UNINVITE(self, m) -> None:
        self._leave_party("party_left", reason="removed")

    def _on_SMSG_PARTY_COMMAND_RESULT(self, m) -> None:
        self.journal.record(
            "party_result",
            operation=_value(m.operation),
            member=m.member,
            result=_value(m.result),
        )

    def _party_stats_observation(self, guid: int, m) -> dict:
        if isinstance(m, PartyMemberStats):
            data = {
                ("zone" if name == "area" else name): _value(value)
                for name, value in m.values.items()
            }
            return {"guid": guid_text(guid), **data}
        data = {}
        for name in PARTY_STAT_FIELDS:
            value = getattr(m, name, None)
            if value is None:
                continue
            if name == "area":
                data["zone"] = _value(value)
            else:
                data[name] = _value(value)
        return {"guid": guid_text(guid), **data}

    def _on_party_member_stats(self, guid: int, m) -> None:
        if not (guid == self.guid or self._visible_player(guid)):
            self._discarded_party_member_updates += 1
            return
        observation = self._party_stats_observation(guid, m)
        self._party_member_stats.setdefault(guid, {}).update(observation)
        self.journal.record("party_member_changed", **observation)

    def _on_SMSG_PARTY_MEMBER_STATS(self, m) -> None:
        self._on_party_member_stats(m.guid, m)

    def _on_SMSG_PARTY_MEMBER_STATS_FULL(self, m) -> None:
        self._on_party_member_stats(getattr(m, "guid", getattr(m, "player", 0)), m)

    def _on_MSG_RAID_TARGET_UPDATE_Server(self, m) -> None:
        if m.update_type == wm.RaidTargetUpdateType.FULL:
            visible = {}
            for update in m.raid_targets or []:
                icon = update.index.value
                if not update.guid or icon == 0:
                    continue
                if not self._visible_unit(update.guid):
                    self._discarded_raid_targets += 1
                    continue
                visible[update.guid] = icon
            self._visible_raid_targets = visible
            if visible:
                self.journal.record("raid_targets", targets=self.raid_targets)
            return

        update = m.raid_target
        if update is None:
            return
        if not update.guid or not self._visible_unit(update.guid):
            self._discarded_raid_targets += 1
            return
        icon = update.index.value
        if update.guid == 0 or icon == 0:
            self._visible_raid_targets.pop(update.guid, None)
        else:
            for guid, current in list(self._visible_raid_targets.items()):
                if current == icon and guid != update.guid:
                    self._visible_raid_targets.pop(guid)
            self._visible_raid_targets[update.guid] = icon
        self.journal.record("raid_target", targets=self.raid_targets)

    def _forget_party_observation(self, guid: int) -> None:
        self._party_member_stats.pop(guid, None)
        self._visible_raid_targets.pop(guid, None)

    def _clear_visible_party_observations(self) -> None:
        self._party_member_stats.clear()
        self._visible_raid_targets.clear()

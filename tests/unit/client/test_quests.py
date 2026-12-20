import asyncio
import struct
from dataclasses import dataclass

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import Position, WorldObject
from wowswarm.client.quests import (
    QUEST_LOG_START,
    observed_quest_counts,
    quest_objectives_satisfied,
    quest_target_summary,
    questgiver_marker,
)
from wowswarm.client.world import parse_body
from wowswarm.config import ServerSettings


def test_quest_log_decodes_all_four_counters_and_state_and_timer_only_for_self():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    fields = {
        QUEST_LOG_START: 783,
        QUEST_LOG_START + 1: 3 | (7 << 6) | (11 << 12) | (15 << 18) | (1 << 24),
        QUEST_LOG_START + 2: 12345,
        QUEST_LOG_START + 19 * 3: 7,
        QUEST_LOG_START + 19 * 3 + 1: 2 << 24,
    }
    client.objects.objects[1] = WorldObject(1, "player", fields)
    client.objects.objects[2] = WorldObject(2, "player", {QUEST_LOG_START: 999})
    assert set(client.quest_log) == {783, 7}
    assert client.quest_log[783] == {
        "quest_id": 783,
        "slot": 0,
        "counts": [3, 7, 11, 15],
        "complete": True,
        "failed": False,
        "timer": 12345,
    }
    assert client.quest_log[7]["failed"] and client.quest_log[7]["slot"] == 19
    client._refresh_quest_log()
    client._refresh_quest_log()
    assert len(client.journal.query(["quest_log"])) == 1
    client.objects.get(1).fields[QUEST_LOG_START] = 0
    client._refresh_quest_log()
    assert len(client.journal.query(["quest_log"])) == 2


def test_quest_log_queries_missing_active_quest_templates_once():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    sent = []

    class Connection:
        @staticmethod
        def send(opcode, body):
            sent.append((opcode, body))

    client.conn = Connection()
    client.objects.objects[1] = WorldObject(1, "player", {QUEST_LOG_START: 783})

    client._refresh_quest_log()
    client._refresh_quest_log()
    assert sent == [(packets.CMSG_QUEST_QUERY, struct.pack("<I", 783))]
    assert client._quest_query_pending == {783}

    @dataclass
    class Response:
        quest_id: int = 783
        title: str = "A Threat Within"
        objective_text: str = "Speak with Marshal McBride."
        objective_texts: list = None
        objectives: list = None

        def __post_init__(self):
            if self.objective_texts is None:
                self.objective_texts = ["", "", "", ""]
            if self.objectives is None:
                self.objectives = [
                    {
                        "creature_id": 0,
                        "kill_count": 0,
                        "required_item_id": 0,
                        "required_item_count": 0,
                    }
                ] * 4

    client._on_SMSG_QUEST_QUERY_RESPONSE(Response())
    assert not client._quest_query_pending
    assert client.quests[783]["title"] == "A Threat Within"
    client._refresh_quest_log()
    assert len(sent) == 1


def test_observed_item_counts_survive_reconnect_from_inventory():
    info = {
        "objective_text": (
            "Bring Executor Arren 12 Scarlet Armbands from Scarlet Converts and Scarlet Initiates."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 3266,
                "required_item_count": 12,
            }
        ],
    }
    status = {"counts": [0, 0, 0, 0]}
    assert observed_quest_counts(status, info, [{"entry": 3266, "count": 5}]) == [5, 0, 0, 0]
    assert not quest_objectives_satisfied(status, info, [{"entry": 3266, "count": 11}])
    assert quest_objectives_satisfied(status, info, [{"entry": 3266, "count": 12}])


def test_bring_recipient_before_item_count_is_the_turn_in_target():
    summary = quest_target_summary(
        {
            "objective_text": (
                "Bring Executor Arren 12 Scarlet Armbands from Scarlet Converts and "
                "Scarlet Initiates."
            ),
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 3266,
                    "required_item_count": 12,
                }
            ],
        }
    )
    assert summary["speak_with"] == ["Executor Arren"]
    assert summary["speak_with_role"] == "turn_in"

    located = quest_target_summary(
        {
            "objective_text": (
                "Bring Zenn Foulhoof outside of Dolanaar 3 Nightsaber Fangs and "
                "3 Strigid Owl Feathers."
            ),
            "objectives": [],
        }
    )
    assert located["speak_with"] == ["Zenn Foulhoof"]


def test_delivery_target_and_named_location_are_distinguished():
    delivered = quest_target_summary(
        {
            "objective_text": (
                "Deliver the Scarlet Crusade Documents to Executor Zygand in Brill."
            ),
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 2885,
                    "required_item_count": 1,
                }
            ],
        }
    )
    assert delivered["speak_with"] == ["Executor Zygand"]
    assert delivered["speak_with_role"] == "turn_in"
    assert delivered["location_targets"] == ["Brill"]
    assert delivered["speak_with_locations"] == ["Brill"]

    returned = quest_target_summary(
        {
            "objective_text": (
                "Kill Meven Korgal, the messenger, at the Crusader camp, then return any "
                "information you find to Executor Arren."
            ),
            "objectives": [
                {
                    "creature_id": 0,
                    "kill_count": 0,
                    "required_item_id": 2885,
                    "required_item_count": 1,
                }
            ],
        }
    )
    assert returned["speak_with"] == ["Executor Arren"]
    assert returned["speak_with_role"] == "turn_in"
    assert returned["location_targets"] == []
    assert returned["speak_with_locations"] == []


def test_npc_needs_you_strips_location_and_reads_quest_travel_area():
    summary = quest_target_summary(
        {
            "objective_text": ("Executor Zygand of Brill wants you to kill 10 Scarlet Warriors."),
            "details": (
                "Prove to me you are capable of serving The Dark Lady by travelling west "
                "to the tower past the Solliden Farmstead and slay 10 Scarlet Warriors."
            ),
            "objectives": [
                {
                    "creature_id": 1535,
                    "kill_count": 10,
                    "required_item_id": 0,
                    "required_item_count": 0,
                }
            ],
        }
    )
    assert summary["speak_with"] == ["Executor Zygand"]
    assert summary["speak_with_locations"] == ["Brill"]
    assert summary["speak_with_role"] == "turn_in"
    assert summary["location_targets"] == ["Solliden Farmstead"]


def test_questgiver_status_marks_available_yellow_exclamation_on_nearby_objects():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.position = Position(0, 0, 0)
    client.objects.objects[2] = WorldObject(
        2, "creature", position=Position(5, 0, 0), name="Deputy Willem"
    )
    client._on_SMSG_QUESTGIVER_STATUS(
        wm.SMSG_QUESTGIVER_STATUS(guid=2, status=wm.QuestGiverStatus.AVAILABLE)
    )

    assert client.nearby(10)[0]["quest_status"] == "available"
    assert client.nearby(10)[0]["quest_marker"] == "yellow_exclamation"
    client._reset_quest_observations()
    assert "quest_status" not in client.nearby(10)[0]


@pytest.mark.parametrize(
    ("status", "marker"),
    [
        ("available", "yellow_exclamation"),
        ("incomplete", "gray_question_mark"),
        ("reward_rep", "blue_question_mark"),
        ("reward_old", "yellow_question_mark"),
        ("Chat", "chat_bubble"),
        ("none", "none"),
    ],
)
def test_questgiver_marker_matches_vanilla_client_markers(status, marker):
    assert questgiver_marker(status.lower()) == marker


def reward_item(item, count, display):
    return struct.pack("<III", item, count, display)


@pytest.mark.parametrize("offer", [False, True])
def test_quest_dialog_rewards_keep_display_ids_and_correct_trailing_fields(offer):
    body = struct.pack("<QI", 123, 7) + b"Title\0Body\0"
    if not offer:
        body += b"Objectives\0"
    body += struct.pack("<I", 1)
    if offer:
        body += struct.pack("<III", 1, 10, 20)  # emote count, delay, emote
    body += struct.pack("<I", 2) + reward_item(100, 1, 200) + reward_item(101, 2, 201)
    body += struct.pack("<I", 1) + reward_item(102, 3, 202)
    body += struct.pack("<I", 25)
    if offer:
        body += struct.pack("<I", 0x20)  # flags, not a spell ID
    body += struct.pack("<I", 133)
    if not offer:
        body += struct.pack("<III", 1, 20, 10)  # emote count, emote, delay
    opcode = 0x18D if offer else 0x188
    p = asyncio.run(parse_body(opcode, body))
    assert p.error is None
    m = p.message
    assert (m.guid, m.quest_id, m.money_reward, m.reward_spell) == (123, 7, 25, 133)
    assert [i.item_display_id for i in m.choice_item_rewards] == [200, 201]
    assert m.item_rewards[0].item == 102 and m.item_rewards[0].item_count == 3
    assert m.flags == (0x20 if offer else 0)
    assert asyncio.run(parse_body(opcode, body[:-1])).error
    client = HeadlessClient(ServerSettings(), "test", "test")
    objectives = [{"creature_id": 6, "kill_count": 10}]
    client.quests[7] = {"objectives": objectives}
    client._set_dialog("offer_reward" if offer else "quest_details", m)
    assert client.dialog["objectives"] == ("" if offer else "Objectives")
    assert client.quests[7]["objectives"] == objectives


def test_quest_reward_completion_clears_the_cached_reward_dialog():
    @dataclass
    class QuestComplete:
        quest_id: int
        unknown: int = 3
        experience_reward: int = 450
        money_reward: int = 0
        item_rewards: list = None

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.dialog = {
        "kind": "offer_reward",
        "guid": 123,
        "quest_id": 21,
        "choice_item_rewards": [],
    }
    client._on_SMSG_QUESTGIVER_QUEST_COMPLETE(QuestComplete(quest_id=21, item_rewards=[]))
    assert client.dialog is None


def test_complete_quest_handles_a_completed_item_handoff_but_stops_if_incomplete():
    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        client.guid = 1
        client.objects.objects[1] = WorldObject(1, "player", {QUEST_LOG_START: 7})
        opcodes = []
        screens = [
            {"result": "opened", "kind": "request_items", "completable": "completeable"},
            {"result": "opened", "kind": "offer_reward"},
        ]

        async def dialog_action(action, opcode, guid, body, quest=None):
            del action, guid, body, quest
            opcodes.append(opcode)
            return screens.pop(0)

        client._dialog_action = dialog_action
        result = await client.complete_quest(2, 7)
        assert result["kind"] == "offer_reward"
        assert opcodes == [
            packets.CMSG_QUESTGIVER_COMPLETE_QUEST,
            packets.CMSG_QUESTGIVER_REQUEST_REWARD,
        ]

        opcodes.clear()
        screens.append(
            {"result": "opened", "kind": "request_items", "completable": "not_completable"}
        )
        result = await client.complete_quest(2, 7)
        assert result["completable"] == "not_completable"
        assert opcodes == [packets.CMSG_QUESTGIVER_COMPLETE_QUEST]

    asyncio.run(scenario())


def test_quest_and_gossip_requests_round_trip_with_protocol_readers():
    async def scenario():
        examples = [
            (
                wm.CMSG_QUESTGIVER_ACCEPT_QUEST,
                packets.quest_at(123, 783),
                {"guid": 123, "quest_id": 783},
            ),
            (
                wm.CMSG_QUESTGIVER_CHOOSE_REWARD,
                packets.quest_reward(123, 783, 2),
                {"guid": 123, "quest_id": 783, "reward": 2},
            ),
            (
                wm.CMSG_GOSSIP_SELECT_OPTION,
                packets.gossip_option(123, 5, "héllo"),
                {"guid": 123, "gossip_list_id": 5, "code": "héllo"},
            ),
        ]
        for cls, body, fields in examples:
            reader = asyncio.StreamReader()
            reader.feed_data(body)
            reader.feed_eof()
            message = await cls.read(reader, len(body))
            for key, value in fields.items():
                assert getattr(message, key) == value
            assert reader.at_eof()

    asyncio.run(scenario())


def test_unknown_quest_ids_are_not_sent_as_database_queries():
    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        assert (await client.quest_info(999))["reason"] == "unknown_quest"
        assert (await client.quest_details(1, 999))["reason"] == "unknown_quest"
        assert (await client.choose_reward(1, 999))["reason"] == "not_visible"

    asyncio.run(scenario())


@pytest.mark.parametrize("kill", [False, True])
def test_xp_gain_reads_extra_fields_for_kills_only(kill):
    body = struct.pack("<QIB", 123 if kill else 0, 50, 0 if kill else 1)
    if kill:
        body += struct.pack("<If", 40, 1.0)
    p = asyncio.run(parse_body(0x1D0, body))
    assert p.error is None
    assert p.message.total_exp == 50
    assert p.message.experience_without_rested == (40 if kill else None)


def test_quest_info_uses_32_bit_factions_and_preserves_text_and_objectives():
    header = [7, 2, 1, 12, 0, 123456, 42, 654321, 0, 0, 25, 0, 0, 0, 0]
    body = struct.pack("<15I", *header) + bytes(10 * 8)
    body += struct.pack("<IffI", 0, 0.0, 0.0, 0)
    body += b"Title\0Kill kobolds\0Details\0End\0"
    body += struct.pack("<16I", 6, 10, 0, 0, *([0] * 12))
    body += b"Kobold\0\0\0\0"
    p = asyncio.run(parse_body(0x05D, body))
    assert p.error is None
    m = p.message
    assert m.reputation_objective_faction == 123456
    assert m.required_opposite_faction == 654321
    assert m.title == "Title" and m.objective_text == "Kill kobolds"
    assert m.objectives[0].creature_id == 6 and m.objectives[0].kill_count == 10
    assert asyncio.run(parse_body(0x05D, body[:-1])).error


def test_dialog_results_are_correlated_and_survive_a_following_close_packet():
    from wowswarm.client.quests import QuestDialog
    from wowswarm.client.world import Packet

    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        client.objects.objects[2] = WorldObject(2, "creature")
        client.quests[7] = {"title": "Known quest"}
        actual = Packet(0x188, b"", QuestDialog(2, 7, "Known quest", "Details"))
        unrelated = Packet(0x188, b"", QuestDialog(2, 8, "Other quest", "Other details"))

        async def reply(action, opcode, body, predicate):
            assert not predicate(unrelated)
            assert predicate(actual)
            # A close can be dispatched before the requesting coroutine resumes.
            client.dialog = None
            return actual

        client._game_request = reply
        result = await client.quest_details(2, 7)
        assert result["result"] == "opened" and result["quest_id"] == 7
        assert result["text"] == "Details" and client.dialog is None

    asyncio.run(scenario())

import asyncio
import struct
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.talents import load_talent_catalog, read_talent_catalog
from wowswarm.config import ServerSettings

TRAINER = 0xF13000039D01385F


def pack_dbc(fields, rows, strings):
    return (
        struct.pack("<4s4I", b"WDBC", len(rows), fields, fields * 4, len(strings))
        + b"".join(struct.pack(f"<{fields}I", *row) for row in rows)
        + strings
    )


def string_table(values):
    strings = bytearray(b"\0")
    offsets = {}
    for value in values:
        offsets[value] = len(strings)
        strings.extend(value.encode() + b"\0")
    return bytes(strings), offsets


def write_talent_data(root):
    dbc = root / "mangosd/extracted-data/5875/dbc"
    dbc.mkdir(parents=True)
    spell_strings, spell_offsets = string_table(
        [
            "Improved Heroic Strike",
            "Rank 1",
            "Improves Heroic Strike.",
            "Improves Heroic Strike more.",
            "Improves Heroic Strike most.",
            "Deep Wounds",
            "Causes bleeding.",
            "Prerequisite Talent",
            "Requires one point.",
        ]
    )
    spell_rows = []
    for spell_id, name, description, passive in (
        (12282, "Improved Heroic Strike", "Improves Heroic Strike.", True),
        (12663, "Improved Heroic Strike", "Improves Heroic Strike more.", True),
        (12664, "Improved Heroic Strike", "Improves Heroic Strike most.", True),
        (12834, "Deep Wounds", "Causes bleeding.", True),
        (12900, "Prerequisite Talent", "Requires one point.", True),
    ):
        row = [0] * 139
        row[0] = spell_id
        row[6] = 0x40 if passive else 0
        row[120] = spell_offsets[name]
        row[129] = spell_offsets["Rank 1"]
        row[138] = spell_offsets[description]
        spell_rows.append(row)
    (dbc / "Spell.dbc").write_bytes(pack_dbc(139, spell_rows, spell_strings))

    tab_strings, tab_offsets = string_table(["Arms", "WarriorArms", "Balance", "DruidBalance"])
    tab_rows = []
    for tab_id, name, internal, mask in (
        (161, "Arms", "WarriorArms", 1),
        (164, "Balance", "DruidBalance", 1024),
    ):
        row = [0] * 15
        row[0] = tab_id
        row[1] = tab_offsets[name]
        row[12] = mask
        row[13] = 0
        row[14] = tab_offsets[internal]
        tab_rows.append(row)
    (dbc / "TalentTab.dbc").write_bytes(pack_dbc(15, tab_rows, tab_strings))

    talent_rows = []
    for talent_id, tab, tier, column, ranks, depends, depends_rank, depends_spell in (
        (124, 161, 0, 0, [12282, 12663, 12664, 0, 0], 0, 0, 0),
        (128, 161, 1, 0, [12834, 0, 0, 0, 0], 124, 1, 0),
        (129, 161, 0, 1, [12900, 0, 0, 0, 0], 124, 0, 12282),
        (200, 164, 0, 0, [12834, 0, 0, 0, 0], 0, 0, 0),
    ):
        row = [0] * 21
        row[0] = talent_id
        row[1] = tab
        row[2] = tier
        row[3] = column
        row[4:9] = ranks
        row[13] = depends
        row[16] = depends_rank
        row[20] = depends_spell
        talent_rows.append(row)
    (dbc / "Talent.dbc").write_bytes(pack_dbc(21, talent_rows, b"\0"))
    return dbc


def talent_client(tmp_path, *, free=1, spells=()):
    write_talent_data(tmp_path)
    client = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.character = SimpleNamespace(class_type=wm.Class.WARRIOR)
    client.objects.objects[1] = WorldObject(1, "player", {F.PLAYER_CHARACTER_POINTS1: free})
    client.spells = set(spells)
    client.conn = object()
    return client


def add_trainer(client):
    client.objects.objects[TRAINER] = WorldObject(
        TRAINER,
        "creature",
        {F.UNIT_NPC_FLAGS: 0x10, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(2, 0, 0),
    )


def test_talent_dbc_catalog_parses_tabs_ranks_and_prerequisites(tmp_path):
    dbc = write_talent_data(tmp_path)
    catalog = read_talent_catalog(dbc / "Talent.dbc", dbc / "TalentTab.dbc", dbc / "Spell.dbc")
    assert catalog.tabs[161].name == "Arms" and catalog.tabs[161].class_mask == 1
    assert catalog.tabs[164].name == "Balance" and catalog.tabs[164].class_mask == 1024
    assert catalog.talents[124].ranks == (12282, 12663, 12664)
    assert catalog.talents[128].depends_on == 124
    assert catalog.talents[128].depends_on_rank == 1
    assert catalog.talents[129].depends_on_spell == 12282
    assert catalog.spells[12664].name == "Improved Heroic Strike"
    assert load_talent_catalog(str(tmp_path)).talents[124].ranks == (12282, 12663, 12664)


def test_talent_tree_reports_points_current_ranks_effects_and_blockers(tmp_path):
    client = talent_client(tmp_path, free=2, spells={12282})
    assert client.talent_points() == {
        "available_points": 2,
        "spent_points": 1,
        "total_points": 3,
    }

    tree = client.talents()
    assert tree["class"] == "warrior"
    assert tree["available_points"] == 2 and tree["spent_points"] == 1
    assert [tab["name"] for tab in tree["tabs"]] == ["Arms"]
    arms = tree["tabs"][0]
    assert arms["spent_points"] == 1
    talents = {talent["id"]: talent for talent in arms["talents"]}
    assert talents[124]["name"] == "Improved Heroic Strike"
    assert talents[124]["current_rank"] == 1 and talents[124]["next_rank"] == 2
    assert talents[124]["can_learn"] is True and talents[124]["blocked_reasons"] == []
    assert talents[124]["ranks"][1] == {
        "rank": 2,
        "spell": 12663,
        "name": "Improved Heroic Strike",
        "description": "Improves Heroic Strike more.",
        "passive": True,
    }
    assert talents[128]["required_points_in_tree"] == 5
    assert talents[128]["prerequisite_talent"] == 124
    assert talents[128]["prerequisite_rank"] == 2
    assert "not_enough_points_in_tree" in talents[128]["blocked_reasons"]
    assert "missing_prerequisite_talent" in talents[128]["blocked_reasons"]
    assert talents[129]["prerequisite_spell"] == 12282


def test_learn_talent_packet_round_trips_and_waits_for_learned_spell(tmp_path):
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.learn_talent(124, 0))
        reader.feed_eof()
        learned = await wm.CMSG_LEARN_TALENT.read(reader, 0)
        assert (learned.talent.value, learned.requested_rank) == (124, 0)
        assert reader.at_eof()

        client = talent_client(tmp_path)
        sent = []

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            client.spells.add(12282)
            client.objects.get(1).fields[F.PLAYER_CHARACTER_POINTS1] = 0
            packet = SimpleNamespace(name="SMSG_LEARNED_SPELL", message=SimpleNamespace(id=12282))
            assert predicate(packet)
            assert not predicate(
                SimpleNamespace(name="SMSG_LEARNED_SPELL", message=SimpleNamespace(id=12663))
            )
            return packet

        client._request = request
        result = await client.learn_talent(124)
        assert sent == [(packets.CMSG_LEARN_TALENT, packets.learn_talent(124, 0))]
        assert result == {
            "result": "learned",
            "talent": 124,
            "name": "Improved Heroic Strike",
            "rank": 1,
            "max_rank": 3,
            "spell": 12282,
            "effect": "Improves Heroic Strike.",
            "available_points": 0,
        }
        assert client.journal.query(["talent_learned"])[-1]["spell"] == 12282

    asyncio.run(scenario())


def test_learn_talent_rejects_invalid_talents_ranks_and_prerequisites(tmp_path):
    async def scenario():
        client = talent_client(tmp_path)
        requests = []

        async def request(*args):
            requests.append(args)
            raise AssertionError("no request should be sent")

        client._request = request
        assert (await client.learn_talent(999))["reason"] == "unknown_talent"
        assert (await client.learn_talent(200))["reason"] == "wrong_class"
        assert (await client.learn_talent(129))["reason"] == "missing_prerequisite_talent"
        assert (await client.learn_talent(124, rank=2))["reason"] == "rank_not_sequential"
        assert (await client.learn_talent(124, rank=99))["reason"] == "invalid_rank"
        assert (await client.learn_talent(124, rank=True))["reason"] == "invalid_rank"

        client.objects.get(1).fields[F.PLAYER_CHARACTER_POINTS1] = 0
        no_points = await client.learn_talent(124)
        assert no_points["reason"] == "no_talent_points"
        assert no_points["blocked_reasons"] == ["no_talent_points"]

        client.spells.add(12282)
        assert (await client.learn_talent(124, rank=1))["reason"] == "already_known"
        assert requests == []

    asyncio.run(scenario())


def test_select_gossip_surfaces_a_talent_wipe_confirmation_with_its_cost(tmp_path):
    async def scenario():
        client = talent_client(tmp_path)
        add_trainer(client)
        client.dialog = {"kind": "gossip", "guid": TRAINER, "options": [{"id": 3}]}

        async def request(opcode, body, predicate, timeout):
            assert opcode == packets.CMSG_GOSSIP_SELECT_OPTION
            message = wm.MSG_TALENT_WIPE_CONFIRM_Server(wiping_npc=TRAINER, cost_in_copper=10000)
            client._on_MSG_TALENT_WIPE_CONFIRM_Server(message)
            packet = SimpleNamespace(name="MSG_TALENT_WIPE_CONFIRM_Server", message=message)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.select_gossip(TRAINER, 3)
        assert result == {
            "result": "opened",
            "kind": "talent_wipe_confirm",
            "guid": TRAINER,
            "cost": 10000,
        }
        assert client.dialog == {
            "kind": "talent_wipe_confirm",
            "guid": TRAINER,
            "cost": 10000,
        }

    asyncio.run(scenario())


def test_confirm_talent_respec_waits_for_returned_points_and_clears_talents(tmp_path):
    async def scenario():
        client = talent_client(tmp_path, free=0, spells={12282})
        add_trainer(client)
        client.dialog = {"kind": "talent_wipe_confirm", "guid": TRAINER, "cost": 10000}
        client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 10000
        sent = []

        async def request(opcode, body, predicate, timeout):
            sent.append((opcode, body))
            client.objects.get(1).fields[F.PLAYER_CHARACTER_POINTS1] = 1
            client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 0
            packet = SimpleNamespace(name="SMSG_UPDATE_OBJECT", message=None)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.confirm_talent_respec(TRAINER)
        assert sent == [(packets.MSG_TALENT_WIPE_CONFIRM, packets.guid_body(TRAINER))]
        assert result == {
            "result": "reset",
            "trainer": "0xF13000039D01385F",
            "cost": 10000,
            "spells": [12282],
            "available_points": 1,
            "spent_points": 0,
        }
        assert client.spells == set() and client.dialog is None
        assert client.talent_points() == {
            "available_points": 1,
            "spent_points": 0,
            "total_points": 1,
        }
        assert client.journal.query(["talent_reset"])[-1]["spells"] == [12282]

    asyncio.run(scenario())


def test_confirm_talent_respec_rejects_missing_dialog_funds_or_spent_talents(tmp_path):
    async def scenario():
        client = talent_client(tmp_path, free=0, spells={12282})
        add_trainer(client)
        requests = []

        async def request(*args):
            requests.append(args)
            raise AssertionError("no request should be sent")

        client._request = request
        assert (await client.confirm_talent_respec(TRAINER))["reason"] == (
            "no_talent_respec_confirmation"
        )

        client.dialog = {"kind": "talent_wipe_confirm", "guid": TRAINER, "cost": 10000}
        client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 9999
        assert (await client.confirm_talent_respec(TRAINER))["reason"] == "not_enough_money"

        client.objects.get(1).fields[F.PLAYER_FIELD_COINAGE] = 10000
        client.spells = set()
        assert (await client.confirm_talent_respec(TRAINER))["reason"] == "no_talent_points_spent"

        client.spells = {12282}
        client.objects.get(TRAINER).fields[F.UNIT_NPC_FLAGS] = 4
        assert (await client.confirm_talent_respec(TRAINER))["reason"] == "trainer_not_visible"
        assert requests == []

    asyncio.run(scenario())

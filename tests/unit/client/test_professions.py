import asyncio
import struct
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import GAMEOBJECT_TYPE_ID, F, Position, WorldObject
from wowswarm.client.professions import load_profession_catalog, read_profession_catalog
from wowswarm.client.spells import load_spell_catalog
from wowswarm.config import ServerSettings

NODE = 0xF110000000000042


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


def write_profession_data(root):
    dbc = root / "mangosd/extracted-data/5875/dbc"
    dbc.mkdir(parents=True)

    spell_strings, spell_offsets = string_table(
        ["Herb Gathering", "Alchemy", "Minor Healing Potion"]
    )
    spell_rows = []
    for spell_id, name, effects, misc, reagents, outputs in (
        (2366, "Herb Gathering", (33, 118, 0), (2, 182, 0), ((), ()), ()),
        (2259, "Alchemy", (47, 118, 0), (0, 171, 0), ((), ()), ()),
        (
            2330,
            "Minor Healing Potion",
            (24, 0, 0),
            (0, 0, 0),
            ((2447, 765, 3371), (1, 1, 1)),
            ((118, 1),),
        ),
    ):
        row = [0] * 173
        row[0] = spell_id
        row[120] = spell_offsets[name]
        row[61:64] = effects
        row[106:109] = misc
        reagent_ids, reagent_counts = reagents
        row[42 : 42 + len(reagent_ids)] = reagent_ids
        row[50 : 50 + len(reagent_counts)] = reagent_counts
        for item, count in outputs:
            row[103] = item
            row[67] = count
        spell_rows.append(row)
    (dbc / "Spell.dbc").write_bytes(pack_dbc(173, spell_rows, spell_strings))

    skill_strings, skill_offsets = string_table(["Alchemy", "Herbalism"])
    skill_rows = []
    for skill_id, name in ((171, "Alchemy"), (182, "Herbalism")):
        row = [0] * 22
        row[0] = skill_id
        row[1] = 11
        row[3] = skill_offsets[name]
        skill_rows.append(row)
    (dbc / "SkillLine.dbc").write_bytes(pack_dbc(22, skill_rows, skill_strings))

    ability_rows = []
    for row_id, skill_id, spell_id, required, has_difficulty, maximum, minimum, learn in (
        (1377, 171, 2330, 1, True, 95, 55, 1),
        (1418, 182, 2366, 1, False, 0, 0, 0),
    ):
        row = [0] * 15
        row[0] = row_id
        row[1] = skill_id
        row[2] = spell_id
        row[7] = required
        row[9] = learn
        if has_difficulty:
            row[10] = maximum
            row[11] = minimum
        ability_rows.append(row)
    (dbc / "SkillLineAbility.dbc").write_bytes(pack_dbc(15, ability_rows, b"\0"))

    lock = [0] * 33
    lock[0] = 29
    lock[1] = 2  # LOCK_KEY_SKILL
    lock[9] = 2  # Herbalism
    lock[17] = 0
    (dbc / "Lock.dbc").write_bytes(pack_dbc(33, [lock], b"\0"))
    return dbc


def profession_client(tmp_path, *, reagents=True, spells=None, spells_known=(2259, 2330, 2366)):
    write_profession_data(tmp_path)
    client = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.conn = object()
    client.spells = set(spells if spells is not None else spells_known)
    skill_base = int(F.PLAYER_SKILL_INFO_0_SKILL_0)
    fields = {
        skill_base: (1 << 16) | 171,
        skill_base + 1: (75 << 16) | 1,
        skill_base + 3: (1 << 16) | 182,
        skill_base + 4: (75 << 16) | 1,
    }
    client.objects.objects[1] = WorldObject(1, "player", fields)
    if reagents:
        for guid, entry, count in ((10, 2447, 1), (11, 765, 1), (12, 3371, 1)):
            client.objects.objects[guid] = WorldObject(
                guid,
                "item",
                {F.OBJECT_ENTRY: entry, int(F.ITEM_STACK_COUNT): count},
            )
    client._item_info = {
        2447: {"name": "Peacebloom"},
        765: {"name": "Silverleaf"},
        3371: {"name": "Empty Vial"},
        118: {"name": "Minor Healing Potion"},
    }
    return client


def test_profession_dbc_catalog_builds_recipes_and_gather_locks(tmp_path):
    dbc = write_profession_data(tmp_path)
    spells = load_spell_catalog(str(tmp_path))
    catalog = read_profession_catalog(
        spells,
        dbc / "SkillLine.dbc",
        dbc / "SkillLineAbility.dbc",
        dbc / "Lock.dbc",
    )

    assert catalog.skills[171].name == "Alchemy"
    assert catalog.skills[182].name == "Herbalism"
    recipe = catalog.recipe(2330)
    assert recipe.name == "Minor Healing Potion"
    assert recipe.skill_id == 171
    assert recipe.outputs == ((118, 1),)
    assert recipe.reagents == ((2447, 1), (765, 1), (3371, 1))
    assert (recipe.required_skill, recipe.min_skill, recipe.max_skill) == (1, 55, 95)
    assert catalog.locks[29].cases[0].type == 2
    assert catalog.locks[29].cases[0].index == 2
    assert spells[2366].effect_misc[:2] == (2, 182)
    assert load_profession_catalog(str(tmp_path)).recipe(2330) == recipe


def test_skill_fields_and_known_recipes_are_exposed_without_server_queries(tmp_path):
    client = profession_client(tmp_path)
    assert client.professions() == [
        {
            "id": 171,
            "name": "Alchemy",
            "category_id": 11,
            "step": 1,
            "value": 1,
            "max": 75,
            "temporary_bonus": 0,
            "permanent_bonus": 0,
        },
        {
            "id": 182,
            "name": "Herbalism",
            "category_id": 11,
            "step": 1,
            "value": 1,
            "max": 75,
            "temporary_bonus": 0,
            "permanent_bonus": 0,
        },
    ]
    recipes = client.recipes()
    assert len(recipes) == 1
    recipe = recipes[0]
    assert recipe["recipe"] == 2330
    assert recipe["name"] == "Minor Healing Potion"
    assert recipe["difficulty"] == "orange"
    assert recipe["can_craft"] is True
    assert recipe["outputs"] == [{"item": 118, "count": 1, "name": "Minor Healing Potion"}]
    assert [item["name"] for item in recipe["reagents"]] == [
        "Peacebloom",
        "Silverleaf",
        "Empty Vial",
    ]
    assert client.recipe(2330) == recipe
    assert client.recipe(9999) is None


def test_craft_consumes_reagents_creates_output_and_observes_skill_up(tmp_path):
    async def scenario():
        client = profession_client(tmp_path)
        skill_base = int(F.PLAYER_SKILL_INFO_0_SKILL_0)
        requests = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            requests.append((opcode, body))
            assert opcode == packets.CMSG_CAST_SPELL
            assert body == packets.cast_spell(2330)
            for guid in (10, 11, 12):
                client.objects.objects.pop(guid)
            client.objects.objects[20] = WorldObject(
                20,
                "item",
                {F.OBJECT_ENTRY: 118, int(F.ITEM_STACK_COUNT): 1},
            )
            client.objects.objects[1].fields[skill_base + 1] = (75 << 16) | 2
            client._refresh_professions()
            message = SimpleNamespace(caster=1, spell=2330, hits=[], misses=[])
            client._on_SMSG_SPELL_GO(message)
            packet = SimpleNamespace(name="SMSG_SPELL_GO", message=message)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.craft(2330)

        assert result["result"] == "crafted"
        assert result["recipe"] == 2330
        assert result["name"] == "Minor Healing Potion"
        assert result["skill_up"] is True
        assert result["skill"]["before"] == 1 and result["skill"]["after"] == 2
        assert result["skill"]["max"] == 75
        assert client._item_counts() == {118: 1}
        assert requests == [(packets.CMSG_CAST_SPELL, packets.cast_spell(2330))]
        assert client.journal.query(["crafted"])[-1]["recipe"] == 2330
        assert client.journal.query(["professions"])[-1]["changed"][0]["value"] == 2

        second = await client.craft(2330)
        assert second["result"] == "failed"
        assert second["reason"] == "missing_reagents"
        assert len(requests) == 1

    asyncio.run(scenario())


def test_gather_uses_the_matching_known_open_lock_spell_and_returns_loot(tmp_path):
    async def scenario():
        client = profession_client(tmp_path)
        client.objects.objects[NODE] = WorldObject(
            NODE,
            "gameobject",
            {F.OBJECT_ENTRY: 1618, GAMEOBJECT_TYPE_ID: 3},
            position=Position(1, 0, 0),
            name="Peacebloom",
        )
        client._observe_gameobject_template(
            1618,
            SimpleNamespace(
                name1="Peacebloom",
                info_type=3,
                display_id=1,
                raw_data=[29, 1415] + [0] * 22,
            ),
        )
        requests = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            requests.append((opcode, body))
            assert opcode == packets.CMSG_CAST_SPELL
            assert body == packets.cast_spell_gameobject(2366, NODE)
            client.loot_window = {
                "guid": NODE,
                "gold": 0,
                "items": [
                    {
                        "slot": 0,
                        "item": 2447,
                        "count": 1,
                        "display_id": 118,
                        "random_property": 0,
                        "slot_type": 0,
                    }
                ],
            }
            packet = SimpleNamespace(
                name="SMSG_LOOT_RESPONSE",
                message=SimpleNamespace(guid=NODE, loot_error=None),
            )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.gather(NODE)

        assert result["result"] == "opened"
        assert result["node"] == f"0x{NODE:016X}"
        assert result["name"] == "Peacebloom"
        assert result["spell"] == 2366 and result["skill"] == "Herbalism"
        assert result["items"][0]["item"] == 2447
        assert requests == [(packets.CMSG_CAST_SPELL, packets.cast_spell_gameobject(2366, NODE))]
        assert client.journal.query(["gather_opened"])[-1]["spell"] == 2366

        client.spells.clear()
        missing = await client.gather(NODE)
        assert missing == {
            "result": "failed",
            "reason": "profession_missing",
            "node": f"0x{NODE:016X}",
        }

    asyncio.run(scenario())


def test_gameobject_cast_packet_matches_the_vanilla_target_reader():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.cast_spell_gameobject(2366, NODE))
        reader.feed_eof()
        message = await wm.CMSG_CAST_SPELL.read(reader, 0)
        assert message.spell == 2366
        assert message.targets.gameobject == NODE
        assert reader.at_eof()

    asyncio.run(scenario())

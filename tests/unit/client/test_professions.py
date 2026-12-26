import asyncio
import math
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
MINERAL_NODE = 0xF110000000000046
CORPSE = 0xF130000000000043
BOBBER = 0xF110000000000044
DISENCHANTED_ITEM = 0x4000000000000045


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
        [
            "Herb Gathering",
            "Find Herbs",
            "Alchemy",
            "Minor Healing Potion",
            "Skinning",
            "Fishing",
            "Disenchant",
        ]
    )
    spell_rows = []
    for spell_id, name, effects, misc, reagents, outputs in (
        (2366, "Herb Gathering", (33, 118, 0), (2, 182, 0), ((), ()), ()),
        (2383, "Find Herbs", (6, 0, 0), (2, 0, 0), ((), ()), ()),
        (2259, "Alchemy", (47, 118, 0), (0, 171, 0), ((), ()), ()),
        (
            2330,
            "Minor Healing Potion",
            (24, 0, 0),
            (0, 0, 0),
            ((2447, 765, 3371), (1, 1, 1)),
            ((118, 1),),
        ),
        (8613, "Skinning", (95, 118, 0), (0, 393, 0), ((), ()), ()),
        (7620, "Fishing", (50, 118, 0), (35591, 356, 0), ((), ()), ()),
        (13262, "Disenchant", (99, 0, 0), (0, 0, 0), ((), ()), ()),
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

    skill_strings, skill_offsets = string_table(
        ["Alchemy", "Herbalism", "Enchanting", "Fishing", "Skinning"]
    )
    skill_rows = []
    for skill_id, name in (
        (171, "Alchemy"),
        (182, "Herbalism"),
        (333, "Enchanting"),
        (356, "Fishing"),
        (393, "Skinning"),
    ):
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
        (1419, 333, 13262, 1, False, 0, 0, 0),
        (1420, 356, 7620, 1, False, 0, 0, 0),
        (1421, 393, 8613, 1, False, 0, 0, 0),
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
    mineral_lock = [0] * 33
    mineral_lock[0] = 30
    mineral_lock[1] = 2  # LOCK_KEY_SKILL
    mineral_lock[9] = 3  # Mining
    mineral_lock[17] = 1
    (dbc / "Lock.dbc").write_bytes(pack_dbc(33, [lock, mineral_lock], b"\0"))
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


def test_observe_recipes_resolves_only_uncached_recipe_items(tmp_path):
    client = profession_client(tmp_path, reagents=False)
    metadata = dict(client._item_info)
    client._item_info = {765: metadata[765]}
    requests = []

    async def drain():
        client._item_info.update({entry: metadata[entry] for entry, _ in requests})

    client.conn = SimpleNamespace(drain=drain)
    client._query = lambda kind, entry, opcode, body: requests.append((entry, opcode))

    [recipe] = asyncio.run(client.observe_recipes())

    assert requests == [(entry, packets.CMSG_ITEM_QUERY_SINGLE) for entry in (118, 2447, 3371)]
    assert [item["name"] for item in recipe["missing_reagents"]] == [
        "Peacebloom",
        "Silverleaf",
        "Empty Vial",
    ]
    assert recipe["outputs"][0]["name"] == "Minor Healing Potion"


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
        timeouts = []

        async def request(opcode, body, predicate, timeout):
            timeouts.append(timeout)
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
        assert timeouts == [30.0]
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


def test_gather_turns_toward_the_node_before_casting(tmp_path):
    async def scenario():
        client = profession_client(tmp_path, reagents=False, spells_known=(2366,))

        class Connection:
            def __init__(self):
                self.sent = []

            def send(self, opcode, body):
                self.sent.append((opcode, body))

            async def drain(self):
                return None

        client.conn = Connection()
        client.objects.objects[NODE] = WorldObject(
            NODE,
            "gameobject",
            {F.OBJECT_ENTRY: 1618, GAMEOBJECT_TYPE_ID: 3},
            position=Position(0, 1, 0),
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

        async def request(opcode, body, predicate, timeout):
            del opcode, body, predicate, timeout
            assert math.isclose(client.position.orientation, math.pi / 2, abs_tol=1e-6)
            client.loot_window = {"guid": NODE, "gold": 0, "items": []}
            return SimpleNamespace(
                name="SMSG_LOOT_RESPONSE",
                message=SimpleNamespace(guid=NODE, loot_error=None),
            )

        client._request = request
        result = await client.gather(NODE)
        assert result["result"] == "opened"
        assert [opcode for opcode, _body in client.conn.sent] == [packets.MSG_MOVE_SET_FACING]
        assert client.journal.query(["turned"])[-1]["heading"] == round(math.pi / 2, 4)

    asyncio.run(scenario())


def test_track_casts_the_gathering_tracking_aura(tmp_path):
    async def scenario():
        client = profession_client(tmp_path, reagents=False, spells_known=(2259, 2330, 2366, 2383))
        requests = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            requests.append((opcode, body))
            assert opcode == packets.CMSG_CAST_SPELL
            assert body == packets.cast_spell(2383)
            message = SimpleNamespace(caster=1, spell=2383, hits=[], misses=[])
            client._on_SMSG_SPELL_GO(message)
            # The server also updates the tracking resource bit after casting.
            client.objects.objects[1].fields[int(F.PLAYER_TRACK_RESOURCES)] = 2
            packet = SimpleNamespace(name="SMSG_SPELL_GO", message=message)
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.track(182)
        assert result == {
            "result": "tracking",
            "skill_id": 182,
            "skill": "Herbalism",
            "spell": 2383,
            "tracked_resources": {"mask": 2, "herbs": True, "minerals": False},
        }
        assert requests == [(packets.CMSG_CAST_SPELL, packets.cast_spell(2383))]
        event = client.journal.query(["tracking_activated"])[-1]
        assert {
            key: event[key] for key in ("result", "skill_id", "skill", "spell", "tracked_resources")
        } == result

        unavailable = await client.track(333)
        assert unavailable == {
            "result": "failed",
            "reason": "tracking_not_available",
            "skill": 333,
        }
        client.spells.discard(2383)
        missing = await client.track(182)
        assert missing == {
            "result": "failed",
            "reason": "tracking_not_known",
            "skill": 182,
            "spell": 2383,
        }

    asyncio.run(scenario())


def test_tracked_nodes_intersect_active_bits_with_node_lock_types(tmp_path):
    client = profession_client(tmp_path, reagents=False, spells_known=(2383, 2580))
    client.objects.objects[NODE] = WorldObject(
        NODE,
        "gameobject",
        {F.OBJECT_ENTRY: 1618, GAMEOBJECT_TYPE_ID: 3},
        position=Position(2, 0, 0),
        name="Peacebloom",
    )
    client.objects.objects[MINERAL_NODE] = WorldObject(
        MINERAL_NODE,
        "gameobject",
        {F.OBJECT_ENTRY: 1731, GAMEOBJECT_TYPE_ID: 3},
        position=Position(3, 0, 0),
        name="Copper Vein",
    )
    for entry, name, lock_id in (
        (1618, "Peacebloom", 29),
        (1731, "Copper Vein", 30),
    ):
        client._observe_gameobject_template(
            entry,
            SimpleNamespace(
                name1=name,
                info_type=3,
                display_id=1,
                raw_data=[lock_id] + [0] * 23,
            ),
        )

    assert client.tracked_nodes() == []
    player_fields = client.objects.objects[1].fields
    player_fields[int(F.PLAYER_TRACK_RESOURCES)] = 2
    herbs = client.tracked_nodes()
    assert [(node["name"], node["tracked_resource"]) for node in herbs] == [("Peacebloom", "herbs")]
    player_fields[int(F.PLAYER_TRACK_RESOURCES)] = 4
    minerals = client.tracked_nodes()
    assert [(node["name"], node["tracked_resource"]) for node in minerals] == [
        ("Copper Vein", "minerals")
    ]
    player_fields[int(F.PLAYER_TRACK_RESOURCES)] = 6
    assert [node["name"] for node in client.tracked_nodes()] == [
        "Peacebloom",
        "Copper Vein",
    ]


def test_skin_targets_the_corpse_and_returns_its_loot(tmp_path):
    async def scenario():
        client = profession_client(tmp_path, reagents=False, spells_known=(8613,))
        skill_base = int(F.PLAYER_SKILL_INFO_0_SKILL_0)
        client.objects.objects[1].fields[skill_base + 6] = (1 << 16) | 393
        client.objects.objects[CORPSE] = WorldObject(
            CORPSE,
            "creature",
            {F.UNIT_HEALTH: 0},
            position=Position(1, 0, 0),
            name="Mangy Wolf",
        )
        requests = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            requests.append((opcode, body))
            assert opcode == packets.CMSG_CAST_SPELL
            assert body == packets.cast_spell(8613, CORPSE)
            client.loot_window = {
                "guid": CORPSE,
                "gold": 0,
                "items": [{"slot": 0, "item": 2934, "count": 1}],
            }
            packet = SimpleNamespace(
                name="SMSG_LOOT_RESPONSE",
                message=SimpleNamespace(guid=CORPSE, loot_error=None),
            )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.skin(CORPSE)
        assert result["result"] == "opened" and result["spell"] == 8613
        assert result["skill_id"] == 393 and result["skill"] == "Skinning"
        assert result["items"] == [{"slot": 0, "item": 2934, "count": 1}]
        assert requests == [(packets.CMSG_CAST_SPELL, packets.cast_spell(8613, CORPSE))]
        assert client.journal.query(["skinning_opened"])[-1]["corpse"] == f"0x{CORPSE:016X}"

        client.spells.clear()
        missing = await client.skin(CORPSE)
        assert missing["reason"] == "profession_missing"

    asyncio.run(scenario())


def test_disenchant_targets_the_item_and_returns_enchanting_materials(tmp_path):
    async def scenario():
        client = profession_client(tmp_path, reagents=False, spells_known=(13262,))
        client.objects.objects[DISENCHANTED_ITEM] = WorldObject(
            DISENCHANTED_ITEM, "item", {F.OBJECT_ENTRY: 2572}
        )
        inventory_field = int(F.PLAYER_FIELD_INV_HEAD)
        client.objects.objects[1].fields[inventory_field] = DISENCHANTED_ITEM & 0xFFFFFFFF
        client.objects.objects[1].fields[inventory_field + 1] = DISENCHANTED_ITEM >> 32
        requests = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            requests.append((opcode, body))
            assert opcode == packets.CMSG_CAST_SPELL
            assert body == packets.cast_spell_item(13262, DISENCHANTED_ITEM)
            client.loot_window = {
                "guid": DISENCHANTED_ITEM,
                "gold": 0,
                "items": [{"slot": 0, "item": 10940, "count": 1}],
            }
            packet = SimpleNamespace(
                name="SMSG_LOOT_RESPONSE",
                message=SimpleNamespace(guid=DISENCHANTED_ITEM, loot_error=None),
            )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.disenchant(DISENCHANTED_ITEM)
        assert result["result"] == "opened" and result["spell"] == 13262
        assert result["skill"] == "Enchanting"
        assert result["items"][0]["item"] == 10940
        assert requests == [
            (packets.CMSG_CAST_SPELL, packets.cast_spell_item(13262, DISENCHANTED_ITEM))
        ]
        assert client.journal.query(["disenchant_opened"])[-1]["item"] == (
            f"0x{DISENCHANTED_ITEM:016X}"
        )

    asyncio.run(scenario())


def test_fish_waits_for_the_bobber_splash_and_returns_the_catch(tmp_path):
    async def scenario():
        client = profession_client(tmp_path, reagents=False, spells_known=(7620,))
        requests = []

        async def request(opcode, body, predicate, timeout):
            del timeout
            requests.append((opcode, body))
            if len(requests) == 1:
                assert opcode == packets.CMSG_CAST_SPELL
                assert body == packets.cast_spell(7620)
                client.objects.objects[BOBBER] = WorldObject(
                    BOBBER,
                    "gameobject",
                    {F.OBJECT_ENTRY: 35591, GAMEOBJECT_TYPE_ID: 17},
                    position=Position(1, 0, 0),
                )
                client._on_SMSG_GAMEOBJECT_CUSTOM_ANIM(SimpleNamespace(guid=BOBBER, animation_id=0))
                packet = SimpleNamespace(
                    name="SMSG_SPELL_GO",
                    message=SimpleNamespace(caster=1, spell=7620, hits=[], misses=[]),
                )
            else:
                assert opcode == packets.CMSG_GAMEOBJ_USE
                assert body == packets.guid_body(BOBBER)
                client.loot_window = {
                    "guid": BOBBER,
                    "gold": 0,
                    "items": [{"slot": 0, "item": 6291, "count": 1}],
                }
                packet = SimpleNamespace(
                    name="SMSG_LOOT_RESPONSE",
                    message=SimpleNamespace(guid=BOBBER, loot_error=None),
                )
            assert predicate(packet)
            return packet

        client._request = request
        result = await client.fish(timeout=5.0)
        assert result["result"] == "opened" and result["spell"] == 7620
        assert result["skill"] == "Fishing"
        assert result["items"][0]["item"] == 6291
        assert client.journal.query(["fishing_opened"])[-1]["bobber"] == f"0x{BOBBER:016X}"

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


def test_item_cast_packet_matches_the_vanilla_target_reader():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(packets.cast_spell_item(13262, DISENCHANTED_ITEM))
        reader.feed_eof()
        message = await wm.CMSG_CAST_SPELL.read(reader, 0)
        assert message.spell == 13262
        assert message.targets.item == DISENCHANTED_ITEM
        assert reader.at_eof()

    asyncio.run(scenario())


def test_resource_tracking_without_sight_is_only_a_map_pin(tmp_path):
    client = profession_client(tmp_path, reagents=False, spells_known=(2383,))
    client.map_id = 0
    client.perception.online = True
    client._observe_gameobject_template(
        1618,
        SimpleNamespace(name1="Peacebloom", info_type=3, display_id=1, raw_data=[29] + [0] * 23),
    )
    client._gameobject_names[1618] = "Peacebloom"
    node = WorldObject(
        NODE,
        "gameobject",
        {F.OBJECT_ENTRY: 1618, GAMEOBJECT_TYPE_ID: 3},
        position=Position(45.2, 2.9, 8),
    )
    client.objects.store(node)
    client.navigator = SimpleNamespace(sight=lambda *args: [True] * len(args[-1]))
    asyncio.run(client.perception.refresh())
    assert not client.observe(NODE) and not client.tracked_nodes()
    client.me.fields[F.PLAYER_TRACK_RESOURCES] = 2
    client.navigator = SimpleNamespace(sight=lambda *args: [False] * len(args[-1]))
    asyncio.run(client.perception.refresh())
    (pin,) = client.tracked_nodes()
    assert pin["position"] == {"x": 45, "y": 3} and not pin["in_sight"]
    assert not pin.keys() & {"guid", "entry", "flags"}
    assert not client.observe(NODE)
    client.navigator = SimpleNamespace(sight=lambda *args: [True] * len(args[-1]))
    asyncio.run(client.perception.refresh())
    assert client.tracked_nodes()[0]["guid"] == client.observe(NODE)["guid"]
    client.me.fields[F.PLAYER_TRACK_RESOURCES] = 0
    asyncio.run(client.perception.refresh())
    assert not client.observe(NODE) and not client.tracked_nodes()

import struct
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client.client import HeadlessClient
from wowswarm.client.items import PLAYER_INVENTORY_FIELD
from wowswarm.client.objects import PLAYER_FLAGS_GHOST, F, Position, WorldObject
from wowswarm.client.quests import QUEST_LOG_START
from wowswarm.config import ServerSettings
from wowswarm.player import PlayerAPI


def test_player_snapshot_and_events_are_detached_from_client_state():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(2, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player", position=Position(1, 0, 0))
    client.objects.objects[2] = WorldObject(2, "creature", position=Position(5, 0, 0))
    client.objects.objects[3] = WorldObject(3, "creature", position=Position(15, 0, 0))
    pants = 0x4000000000000011
    client.objects.objects[1].fields[PLAYER_INVENTORY_FIELD + 6 * 2] = pants & 0xFFFFFFFF
    client.objects.objects[1].fields[PLAYER_INVENTORY_FIELD + 6 * 2 + 1] = pants >> 32
    client.objects.objects[1].fields[F.PLAYER_CHARACTER_POINTS1] = 2
    client.objects.objects[pants] = WorldObject(pants, "item", {F.OBJECT_ENTRY: 39})
    client.quests[783] = {"objectives": ["Talk to Marshal McBride"]}
    client.dialog = {"quests": [{"quest_id": 783}]}
    client.home = {"area": "goldshire", "position": {"x": 1, "y": 2, "z": 3}}
    client.auction_house = {"guid": 2, "house": "stormwind"}
    client.flight = {"guid": 2, "current_node": 2, "destinations": []}
    event = client.journal.record("dialog", dialog=client.dialog)
    client.journal.record("quest_accepted", quest_id=783)

    player = PlayerAPI(client)
    snapshot = player.snapshot(radius=5)
    assert snapshot["character"]["position"] == client.position.rounded()
    assert [int(unit["guid"], 16) for unit in snapshot["nearby"]] == [2]
    assert snapshot["equipment"][6]["guid"] == "0x4000000000000011"
    assert snapshot["home"]["area"] == "goldshire"
    assert snapshot["auction"] == {"guid": 2, "house": "stormwind"}
    assert snapshot["flight"]["current_node"] == 2
    assert snapshot["talent_points"] == {
        "available_points": 2,
        "spent_points": 0,
        "total_points": 2,
    }
    events = player.events(("dialog",), since=event["t"], until=event["t"])
    assert len(events) == 1

    snapshot["quests"][783]["objectives"].clear()
    snapshot["dialog"]["quests"].clear()
    events[0]["dialog"]["quests"].clear()
    snapshot["home"]["area"] = "changed"
    snapshot["auction"]["house"] = "changed"
    snapshot["flight"]["current_node"] = 99
    assert player.snapshot()["quests"][783]["objectives"] == ["Talk to Marshal McBride"]
    assert player.snapshot()["dialog"]["quests"] == [{"quest_id": 783}]
    assert player.snapshot()["home"]["area"] == "goldshire"
    assert player.snapshot()["auction"]["house"] == "stormwind"
    assert player.snapshot()["flight"]["current_node"] == 2
    assert player.events(("dialog",))[0]["dialog"]["quests"] == [{"quest_id": 783}]


def test_snapshot_reports_only_observed_power_maxima_and_current_power_type():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(1, "player", {F.UNIT_HEALTH: 100})
    player = PlayerAPI(client)
    initial = player.snapshot()["character"]
    assert {"max_mana", "max_rage", "max_energy", "power_type"}.isdisjoint(initial)
    identity = wm.Race.NIGHT_ELF.value | wm.Class.DRUID.value << 8 | wm.Power.ENERGY.value << 24
    values = {
        F.UNIT_BYTES_0: identity,
        F.UNIT_POWER4: 40,
        F.UNIT_MAXPOWER1: 220,
        F.UNIT_MAXPOWER2: 1000,
        F.UNIT_MAXPOWER4: 100,
    }
    update = SimpleNamespace(
        update_type=wm.UpdateType.VALUES, guid1=1, mask1=SimpleNamespace(fields=values)
    )
    client._on_SMSG_UPDATE_OBJECT(SimpleNamespace(objects=[update]))
    observed = player.snapshot()["character"]
    assert observed["power_type"] == "energy"
    assert observed["energy"] == 40
    assert observed["max_energy"] == 100
    assert observed["max_mana"] == 220
    assert observed["max_rage"] == 1000


def test_quest_snapshot_labels_only_observed_ids_and_keeps_progress_sources_separate():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        {QUEST_LOG_START: 790, QUEST_LOG_START + 1: 2 | (1 << 6)},
        position=client.position,
    )
    item = 0x4000000000000030
    client.objects.objects[item] = WorldObject(
        item,
        "item",
        {
            F.OBJECT_ENTRY: 117,
            F.ITEM_STACK_COUNT: 4,
        },
    )
    client.me.fields[PLAYER_INVENTORY_FIELD + 23 * 2] = item & 0xFFFFFFFF
    client.me.fields[PLAYER_INVENTORY_FIELD + 23 * 2 + 1] = item >> 32
    client._creature_names[42] = "Observed creature"
    client._gameobject_names[24] = "Observed container"
    client._item_info[117] = {"name": "Observed item"}
    client.quests[790] = {
        "objectives": [
            {"creature_id": 42, "kill_count": 3},
            {"creature_id": 0x80000018, "kill_count": 2, "required_item_id": 117},
        ]
    }

    snapshot = PlayerAPI(client).snapshot()
    creature, gameobject = snapshot["quests"][790]["objectives"]
    assert creature["target_name"] == "Observed creature"
    assert creature["server_count"] == 2
    assert gameobject["gameobject_id"] == 24
    assert gameobject["gameobject_count"] == 2
    assert gameobject["target_name"] == "Observed container"
    assert gameobject["item_name"] == "Observed item"
    assert gameobject["inventory_count"] == 4
    assert gameobject["server_count"] == 1
    assert snapshot["quest_log"][790]["complete"] is False
    assert "gameobject_id" not in client.quests[790]["objectives"][1]


def test_player_snapshot_resolves_the_current_subzone_on_every_read():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(-9807, 106, 7)
    client.objects.objects[1] = WorldObject(1, "player", position=client.position)
    client.area_lookup = SimpleNamespace(
        locate=lambda map_id, position: {
            "zone": "Elwynn Forest",
            "zone_id": 12,
            "subzone": "Fargodeep Mine" if position["x"] < -9800 else None,
            "area_id": 57 if position["x"] < -9800 else 12,
            "source": "terrain",
        }
    )
    player = PlayerAPI(client)

    assert player.snapshot()["character"]["location"]["subzone"] == "Fargodeep Mine"
    client.position = Position(-9700, 106, 7)
    assert player.snapshot()["character"]["location"]["subzone"] is None
    client.position = Position(-9807, 106, 7)
    assert player.snapshot()["character"]["location"]["subzone"] == "Fargodeep Mine"


def test_player_snapshot_exposes_the_corpse_marker_without_low_level_trigger_apis():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(
        1, "player", {F.UNIT_HEALTH: 1, F.PLAYER_FLAGS: PLAYER_FLAGS_GHOST}
    )
    client.map_id = 0
    client.position = Position(0, 0, 0)
    client.corpse = {
        "result": "found",
        "map": 0,
        "x": 3.0,
        "y": 4.0,
        "z": 0.0,
        "corpse_map": 0,
    }
    player = PlayerAPI(client)

    snapshot = player.snapshot()
    assert snapshot["character"]["health"] == 1
    assert snapshot["character"]["ghost"] is True
    assert snapshot["character"]["alive"] is False
    assert snapshot["corpse"]["distance_yards"] == 5.0
    assert not any(
        hasattr(player, name)
        for name in (
            "nearby_area_triggers",
            "enter_area_trigger",
            "corpse_query",
            "request_reward",
        )
    )


def test_player_api_exposes_local_speech_only():
    client = HeadlessClient(ServerSettings(), "test", "test")
    for chat_type in ("say", "monster_say", "party", "whisper", "guild", "channel"):
        client.journal.record("chat", chat_type=chat_type)
    client.journal.record("party_invite", name="Ally")

    player = PlayerAPI(client)
    assert [event["chat_type"] for event in player.events(("chat",))] == ["say", "monster_say"]
    assert [event["kind"] for event in player.events()] == ["chat", "chat", "party_invite"]


def test_player_spellbook_reads_static_client_metadata_from_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("WOWSWARM_SPELL_DBC", raising=False)
    path = tmp_path / "mangosd/extracted-data/5875/dbc/Spell.dbc"
    path.parent.mkdir(parents=True)
    strings = bytearray(b"\0")

    def string_offset(text):
        offset = len(strings)
        strings.extend(text.encode() + b"\0")
        return offset

    row = [0] * 139
    row[0] = 78
    row[120] = string_offset("Heroic Strike")
    row[129] = string_offset("Rank 1")
    row[138] = string_offset("A strong attack.")
    row[31] = 1
    row[32] = 15
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", 1, 139, 139 * 4, len(strings))
        + struct.pack("<139I", *row)
        + strings
    )

    client = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    client.spells = {999, 78}
    player = PlayerAPI(client)

    assert player.spellbook() == [
        {
            "id": 78,
            "name": "Heroic Strike",
            "rank": "Rank 1",
            "description": "A strong attack.",
            "passive": False,
            "power_type": "rage",
            "power_cost": 15,
            "power_cost_percent": 0,
            "cooldown": {"remaining_ms": 0, "source": None},
            "ready": False,
        },
        {
            "id": 999,
            "name": "",
            "rank": "",
            "description": "",
            "passive": None,
            "power_type": "",
            "power_cost": 0,
            "power_cost_percent": 0,
            "cooldown": {"remaining_ms": 0, "source": None},
            "ready": False,
        },
    ]
    assert player.snapshot()["spellbook"] == player.spellbook()


def test_player_spellbook_scales_rage_cost_for_ready_check(tmp_path, monkeypatch):
    monkeypatch.delenv("WOWSWARM_SPELL_DBC", raising=False)
    path = tmp_path / "mangosd/extracted-data/5875/dbc/Spell.dbc"
    path.parent.mkdir(parents=True)
    strings = bytearray(b"\0")

    def string_offset(text):
        offset = len(strings)
        strings.extend(text.encode() + b"\0")
        return offset

    row = [0] * 139
    row[0] = 78
    row[120] = string_offset("Heroic Strike")
    row[129] = string_offset("Rank 1")
    row[31] = 1
    row[32] = 150
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", 1, 139, 139 * 4, len(strings))
        + struct.pack("<139I", *row)
        + strings
    )

    client = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    client.guid = 1
    client.spells = {78}
    client.objects.objects[1] = WorldObject(1, "player", {F.UNIT_POWER2: 150})
    player = PlayerAPI(client)
    spell = player.spellbook()[0]
    assert spell["power_cost"] == 150
    assert spell["ready"] is True

    client.objects.objects[1].fields[F.UNIT_POWER2] = 140
    assert player.spellbook()[0]["ready"] is False


def test_recreated_self_keeps_login_identity_before_name_query():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 7
    client._player_names[7] = "Ada"
    player = PlayerAPI(client)
    for kind in (wm.UpdateType.CREATE_OBJECT, wm.UpdateType.CREATE_OBJECT2):
        update = SimpleNamespace(
            update_type=kind,
            object_type=wm.ObjectType.PLAYER,
            guid3=7,
            movement2=None,
            mask2=SimpleNamespace(fields={F.UNIT_HEALTH: 100}),
        )
        client._on_SMSG_UPDATE_OBJECT(SimpleNamespace(objects=[update]))
        assert player.snapshot()["character"]["name"] == "Ada"

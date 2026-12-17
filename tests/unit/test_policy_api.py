import asyncio

from wowswarm.client.client import HeadlessClient
from wowswarm.config import ServerSettings
from wowswarm.policy import GameAPI


def test_journal_filters_other_chat_and_returns_detached_data():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.journal.record("chat", chat_type="whisper", message="private")
    client.journal.record("chat", chat_type="say", message="hello")
    g = GameAPI(client)
    events = g.journal()
    assert [e["message"] for e in events] == ["hello"]
    events[0]["message"] = "changed"
    assert g.journal()[0]["message"] == "hello"
    assert not hasattr(g, "connect") and not hasattr(g, "sync")
    assert not hasattr(g, "whisper")


def test_quest_observations_are_detached_and_logs_are_journaled():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.quests[7] = {"title": "Known"}
    g = GameAPI(client)
    g.quests[7]["title"] = "changed"
    assert client.quests[7]["title"] == "Known"
    g.log("waiting")
    assert g.journal(["policy_log"])[0]["message"] == "waiting"


def test_quest_targets_snapshot_is_client_derived_and_detached():
    from wowswarm.client.objects import WorldObject
    from wowswarm.client.quests import QUEST_LOG_START

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(1, "player", fields={QUEST_LOG_START: 783})
    client.quests[783] = {
        "objective_text": "Speak with Marshal McBride.",
        "objective_texts": ["", "", "", ""],
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 0,
                "required_item_count": 0,
            }
        ],
    }
    g = GameAPI(client)
    targets = g.quest_targets
    assert targets[783]["speak_with"] == ["Marshal McBride"]
    assert g.quests[783]["speak_with"] == ["Marshal McBride"]
    targets[783]["speak_with"].clear()
    g.quests[783]["speak_with"].clear()
    assert g.quest_targets[783]["speak_with"] == ["Marshal McBride"]


def test_quest_log_derives_completion_from_kill_counts_and_inventory():
    from wowswarm.client.objects import F, WorldObject
    from wowswarm.client.quests import QUEST_LOG_START

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        fields={
            QUEST_LOG_START: 7,
            QUEST_LOG_START + 1: 10,
            QUEST_LOG_START + 2: 0,
        },
    )
    client.quests[7] = {
        "objectives": [
            {
                "creature_id": 6,
                "kill_count": 10,
                "required_item_id": 0,
                "required_item_count": 0,
            }
        ]
    }
    g = GameAPI(client)
    assert client.quest_log[7]["complete"] is False
    assert g.quest_log[7]["complete"] is True

    client.objects.objects[1].fields[QUEST_LOG_START] = 179
    client.objects.objects[1].fields[QUEST_LOG_START + 1] = 0
    client.quests[179] = {
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 750,
                "required_item_count": 8,
            }
        ]
    }
    client.objects.objects[2] = WorldObject(
        2, "item", fields={F.OBJECT_ENTRY: 750, F.ITEM_STACK_COUNT: 8}
    )
    assert g.quest_log[179]["complete"] is True


def test_me_uses_current_position_and_returns_a_detached_snapshot():
    from wowswarm.client.objects import F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        fields={F.PLAYER_XP: 120, F.PLAYER_NEXT_LEVEL_XP: 400, F.UNIT_HEALTH: 0},
    )
    client.position = Position(1, 2, 3)
    g = GameAPI(client)
    assert g.me["position"]["x"] == 1
    assert g.me["xp"] == 120 and g.me["next_level_xp"] == 400
    assert g.me["dead"] is True
    g.me["position"]["x"] = 99
    assert client.position.x == 1


def test_me_enriches_client_known_spells_from_local_dbc(tmp_path, monkeypatch):
    import struct

    from wowswarm.client.objects import WorldObject

    strings = (
        b"\0Heroic Strike\0Rank 1\0A strong attack.\0Dodge\0Passive\0Gives a chance to dodge.\0"
    )

    def offset(text: str) -> int:
        return strings.index(text.encode()) if text else 0

    def row(spell_id: int, attributes: int, name: str, rank: str, description: str) -> bytes:
        values = [0] * 173
        values[0] = spell_id
        values[6] = attributes
        values[120] = offset(name)
        values[129] = offset(rank)
        values[138] = offset(description)
        return struct.pack("<173I", *values)

    rows = b"".join(
        [
            row(78, 0, "Heroic Strike", "Rank 1", "A strong attack."),
            row(81, 0x40, "Dodge", "Passive", "Gives a chance to dodge."),
        ]
    )
    path = tmp_path / "Spell.dbc"
    path.write_bytes(struct.pack("<4s4I", b"WDBC", 2, 173, 692, len(strings)) + rows + strings)
    monkeypatch.setenv("WOWSWARM_SPELL_DBC", str(path))

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(1, "player")
    client.spells = {78, 81, 999}
    g = GameAPI(client)

    spellbook = {entry["id"]: entry for entry in g.me["spellbook"]}
    assert spellbook[78]["name"] == "Heroic Strike"
    assert spellbook[78]["rank"] == "Rank 1"
    assert spellbook[78]["description"] == "A strong attack."
    assert spellbook[78]["passive"] is False
    assert spellbook[81]["passive"] is True
    assert spellbook[999] == {
        "id": 999,
        "name": "",
        "rank": "",
        "description": "",
        "passive": None,
    }


def test_dispatch_rejects_private_and_non_api_methods():
    import asyncio

    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        g = GameAPI(client)
        for method in ["_client", "connect", "dispatch", "__class__", "settings", "sync"]:
            assert (await g.dispatch(method))["reason"] == "unknown_method"
        assert await g.dispatch("me") is None
        assert (await g.dispatch("me", [1]))["reason"] == "invalid_arguments"
        await g.dispatch("log", ["a policy message"])
        assert (await g.dispatch("journal", [["policy_log"]]))[0]["message"] == "a policy message"

    asyncio.run(scenario())


def test_dispatch_preserves_action_failures_and_does_not_return_client_references():
    import asyncio

    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        g = GameAPI(client)
        result = await g.dispatch("attack", [999])
        assert result["result"] == "failed" and result["reason"] == "not_visible"
        assert g.journal(["action_failed"])[-1]["reason"] == "not_visible"
        client.loot_window = {"guid": 1, "items": [{"slot": 0}]}
        snapshot = await g.dispatch("loot_window")
        snapshot["items"].clear()
        assert client.loot_window["items"] == [{"slot": 0}]

    asyncio.run(scenario())


def test_move_to_forwards_the_attack_sensitive_route_option():
    import asyncio

    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        calls = []

        async def move_to(x, y, z, *, pathfind=True, stop_on_attack=False):
            calls.append((x, y, z, pathfind, stop_on_attack))
            return {"result": "interrupted"}

        client.move_to = move_to
        g = GameAPI(client)
        result = await g.move_to(10, 20, 30, stop_on_attack=True)
        assert result == {"result": "interrupted"}
        assert calls == [(10, 20, 30, True, True)]

    asyncio.run(scenario())


def test_policy_actions_accept_observed_guid_shapes_without_changing_visibility_checks():
    import asyncio

    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        calls = []

        async def talk_to(guid):
            calls.append(guid)
            return {"result": "opened"}

        client.talk_to = talk_to
        g = GameAPI(client)
        unit = {"guid": "0x0000000000000002", "type": "creature"}
        assert (await g.talk_to(unit)) == {"result": "opened"}
        assert (await g.dispatch("talk_to", ["0x0000000000000003"])) == {"result": "opened"}
        assert (await g.talk_to(4)) == {"result": "opened"}
        assert calls == [2, 3, 4]

        async def send_mail(mailbox, recipient, subject, body):
            calls.append(mailbox)
            return {"result": "sent"}

        client.send_mail = send_mail
        box = {"guid": "0x0000000000000005", "type": "gameobject", "gameobject_type": 19}
        assert (await g.send_mail(box, "Near", "Subject", "Body")) == {"result": "sent"}
        assert calls[-1] == 5

    asyncio.run(scenario())


def test_nearby_and_nearest_filter_only_detached_client_observations():
    from wowswarm.client.objects import F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.position = Position(0, 0, 0)
    client.objects.objects[2] = WorldObject(
        2, "creature", {F.UNIT_NPC_FLAGS: 2}, position=Position(5, 0, 0), name="Giver"
    )
    client.objects.objects[3] = WorldObject(
        3, "creature", {F.UNIT_NPC_FLAGS: 0}, position=Position(6, 0, 0), name="Guard"
    )
    client.objects.objects[4] = WorldObject(
        4,
        "creature",
        {F.UNIT_NPC_FLAGS: 3},
        position=Position(7, 0, 0),
        name="GiverShopkeeper",
    )
    g = GameAPI(client)
    assert [unit["name"] for unit in g.nearby(npc_flags=2)] == [
        "Giver",
        "GiverShopkeeper",
    ]
    assert g.nearest(npc_flags=2)["name"] == "Giver"
    assert g.nearest(name="Guard")["name"] == "Guard"
    assert g.nearest(name=["GiverShopkeeper", "Guard"])["name"] == "Guard"
    assert [unit["name"] for unit in g.nearby(name=["Giver", "Guard"])] == [
        "Giver",
        "Guard",
    ]
    snapshot = g.nearby(npc_flags=2)
    snapshot[0]["name"] = "changed"
    assert g.nearest(npc_flags=2)["name"] == "Giver"


def test_observe_refreshes_the_same_target_as_it_becomes_lootable():
    from wowswarm.client.objects import UNIT_DYNFLAG_LOOTABLE, F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.position = Position(0, 0, 0)
    target = WorldObject(2, "creature", {F.UNIT_HEALTH: 7}, position=Position(5, 0, 0))
    client.objects.objects[2] = target
    g = GameAPI(client)
    snapshot = g.nearest(type="creature", alive=True)
    assert snapshot["alive"] and not snapshot["lootable"]

    target.fields.update({F.UNIT_HEALTH: 0, F.UNIT_DYNAMIC_FLAGS: UNIT_DYNFLAG_LOOTABLE})
    refreshed = g.observe(snapshot)
    assert snapshot["alive"]
    assert not refreshed["alive"] and refreshed["lootable"]
    assert g.nearest(alive=True) is None
    assert g.nearest(lootable=True) == refreshed

    del client.objects.objects[2]
    assert g.observe(snapshot) is None


def test_spatial_observations_recover_sightings_and_discovery_from_the_local_client(tmp_path):
    from wowswarm.client.objects import F, Position, WorldObject

    path = tmp_path / "journal.jsonl"
    first = HeadlessClient(ServerSettings(), "test", "test", journal_path=path)
    first.journal.record("entered_world", map=0, position={"x": 0, "y": 0, "z": 0})
    first.journal.record(
        "appeared",
        guid="0x02",
        type="creature",
        entry=257,
        position={"x": 20, "y": 0, "z": 1},
    )
    first.journal.record("identified", guid="0x02", type="creature", name="Kobold Worker")
    first.journal.record("move_finished", position={"x": 0, "y": 20, "z": 0})
    first.journal.close()

    client = HeadlessClient(ServerSettings(), "test", "test", journal_path=path)
    client.map_id = 0
    client.position = Position(0, 0, 0)
    client.guid = 1
    first_flag = F.PLAYER_EXPLORED_ZONES_1
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        fields={first_flag: 1 << 3, first_flag + 1: 1 << 2},
    )
    g = GameAPI(client)
    assert g.nearest(name="Kobold Worker") is None
    sighting = g.sightings(entry=[257])[0]
    assert sighting["name"] == "Kobold Worker"
    assert sighting["position"] == {"x": 20, "y": 0, "z": 1}
    assert sighting["bearing"] == "north" and sighting["yards"] == 20
    assert g.spatial["recent_waypoints"][0]["bearing"] == "west"
    assert g.spatial["explored_area_flags"] == [3, 34]

    client.map_id = 1
    client.journal.record("teleported", map=1, position={"x": 100, "y": 0, "z": 0})
    assert g.sightings(name="Kobold Worker") == []
    assert [point["map"] for point in g.spatial["recent_waypoints"]] == [1]
    client.journal.close()


def test_quest_list_offers_are_exposed_under_the_stable_quests_key():
    client = HeadlessClient(ServerSettings(), "test", "test")
    offers = [{"quest_id": 234, "title": "Coldridge Valley Mail Delivery", "level": 4}]

    async def talk_to(guid):
        return {
            "result": "opened",
            "kind": "quest_list",
            "guid": guid,
            "title": "Greetings",
            "quest_items": offers,
        }

    client.talk_to = talk_to
    client.dialog = {"kind": "quest_list", "guid": 4, "quest_items": offers}
    g = GameAPI(client)

    opened = asyncio.run(g.talk_to(4))
    assert opened["quests"] == offers and opened["quest_items"] == offers
    assert g.dialog["quests"] == offers and g.dialog["quest_items"] == offers
    opened["quests"][0]["title"] = "changed"
    assert offers[0]["title"] == "Coldridge Valley Mail Delivery"

    client.dialog = {
        "kind": "quest_details",
        "guid": 4,
        "quest_id": 783,
        "title": "A Threat Within",
    }
    assert g.dialog["quests"] == [{"quest_id": 783, "title": "A Threat Within"}]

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
        2, "item", fields={F.OBJECT_ENTRY: 750, F.ITEM_STACK_COUNT: 5}
    )
    assert g.quest_log[179]["counts"][0] == 5
    assert g.quest_log[179]["complete"] is False
    client.objects.objects[2].fields[F.ITEM_STACK_COUNT] = 8
    assert g.quest_log[179]["counts"][0] == 8
    assert g.quest_log[179]["complete"] is True


def test_delivery_quest_inventory_does_not_mark_the_quest_complete():
    from wowswarm.client.objects import F, WorldObject
    from wowswarm.client.quests import QUEST_LOG_START

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        fields={
            QUEST_LOG_START: 54,
            QUEST_LOG_START + 1: 0,
            QUEST_LOG_START + 2: 0,
        },
    )
    client.quests[54] = {
        "quest_id": 54,
        "quest_method": 2,
        "title": "Report to Goldshire",
        "objective_text": (
            "Take Marshal McBride's Documents to Marshal Dughan in Goldshire."
        ),
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 745,
                "required_item_count": 1,
            }
        ],
    }
    client.objects.objects[2] = WorldObject(
        2, "item", fields={F.OBJECT_ENTRY: 745, F.ITEM_STACK_COUNT: 1}
    )
    g = GameAPI(client)
    assert g.quest_log[54]["complete"] is False
    assert g.quest_log[54]["counts"][0] == 0
    progress = g.quest_log[54]["objective_progress"]
    assert progress[0]["current"] == 0
    assert progress[0]["complete"] is False


def test_quest_targets_expose_live_objective_progress_for_skills():
    from wowswarm.client.objects import WorldObject
    from wowswarm.client.quests import QUEST_LOG_START

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client._creature_names[2031] = "Young Nightsaber"
    client._creature_names[1984] = "Young Thistle Boar"
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        fields={
            QUEST_LOG_START: 456,
            QUEST_LOG_START + 1: 7 | (3 << 6),
            QUEST_LOG_START + 2: 0,
        },
    )
    client.quests[456] = {
        "quest_id": 456,
        "quest_method": 2,
        "title": "The Balance of Nature",
        "objective_text": "Kill 7 Young Nightsabers and 4 Young Thistle Boars.",
        "objectives": [
            {
                "creature_id": 2031,
                "kill_count": 7,
                "required_item_id": 0,
                "required_item_count": 0,
            },
            {
                "creature_id": 1984,
                "kill_count": 4,
                "required_item_id": 0,
                "required_item_count": 0,
            },
        ],
    }
    g = GameAPI(client)
    progress = g.quest_targets[456]["objective_progress"]
    assert progress[0]["label"] == "Young Nightsaber"
    assert progress[0]["current"] == 7 and progress[0]["complete"] is True
    assert progress[1]["label"] == "Young Thistle Boar"
    assert progress[1]["remaining"] == 1 and progress[1]["complete"] is False
    assert g.quest_log[456]["objective_progress"][1]["remaining"] == 1

    client.objects.objects[1].fields[QUEST_LOG_START + 1] = 7 | (4 << 6)
    updated = g.quest_targets[456]["objective_progress"]
    assert updated[1]["current"] == 4
    assert updated[1]["remaining"] == 0 and updated[1]["complete"] is True
    assert g.quests[456]["objective_progress"][1]["complete"] is True
    assert g.quest_log[456]["objective_progress"][1]["complete"] is True


def test_quest_targets_expose_quest_text_direction_hints():
    from wowswarm.client.objects import WorldObject
    from wowswarm.client.quests import QUEST_LOG_START

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        fields={
            QUEST_LOG_START: 233,
            QUEST_LOG_START + 1: 0,
            QUEST_LOG_START + 2: 0,
            QUEST_LOG_START + 3: 182,
        },
    )
    client.quests[233] = {
        "quest_id": 233,
        "quest_method": 2,
        "title": "Coldridge Valley Mail Delivery",
        "objective_text": "Deliver the stack of letters to Talin Keeneye.",
        "details": "You can find Talin Keeneye to the west down the road.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 2187,
                "required_item_count": 1,
            }
        ],
    }
    g = GameAPI(client)
    assert g.quest_targets[233]["direction_hints"] == ["west"]
    assert g.quests[233]["direction_hints"] == ["west"]
    assert g.quest_log[233]["direction_hints"] == ["west"]
    client.quests[182] = {
        "quest_id": 182,
        "quest_method": 2,
        "title": "The Troll Cave",
        "objective_text": "Grelin Whitebeard would like you to kill 14 Frostmane Troll Whelps.",
        "details": "The trolls are mostly in the southern cave.",
        "objectives": [
            {
                "creature_id": 706,
                "kill_count": 14,
                "required_item_id": 0,
                "required_item_count": 0,
            }
        ],
    }
    assert g.quest_targets[182]["direction_hints"] == ["south"]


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

    def row(
        spell_id: int,
        attributes: int,
        name: str,
        rank: str,
        description: str,
        *,
        power_type: int = 0,
        power_cost: int = 0,
    ) -> bytes:
        values = [0] * 173
        values[0] = spell_id
        values[6] = attributes
        values[31] = power_type
        values[32] = power_cost
        values[120] = offset(name)
        values[129] = offset(rank)
        values[138] = offset(description)
        return struct.pack("<173I", *values)

    rows = b"".join(
        [
            row(
                78,
                0,
                "Heroic Strike",
                "Rank 1",
                "A strong attack.",
                power_type=1,
                power_cost=150,
            ),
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
    assert spellbook[78]["power_type"] == "rage"
    assert spellbook[78]["power_cost"] == 150
    assert spellbook[81]["passive"] is True
    assert spellbook[999] == {
        "id": 999,
        "name": "",
        "rank": "",
        "description": "",
        "passive": None,
        "power_type": "",
        "power_cost": 0,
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

        async def move_to(
            x, y, z, *, pathfind=True, stop_on_attack=False, max_yards=None
        ):
            calls.append((x, y, z, pathfind, stop_on_attack, max_yards))
            return {"result": "interrupted"}

        client.move_to = move_to
        g = GameAPI(client)
        result = await g.move_to(10, 20, 30, stop_on_attack=True)
        assert result == {"result": "interrupted"}
        assert calls == [(10, 20, 30, True, True, 120.0)]
        invalid = await g.move_to(10, 20, 30, max_yards=0)
        assert invalid["reason"] == "invalid_max_yards"
        assert len(calls) == 1

    asyncio.run(scenario())


def test_move_to_blocks_a_recent_death_destination_before_the_client_moves():
    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        calls = []

        async def move_to(*args, **kwargs):
            calls.append((args, kwargs))
            return {"result": "arrived"}

        client.move_to = move_to
        g = GameAPI(
            client,
            movement_guard=lambda x, y, z: {
                "reason": "recent_death_zone",
                "recent_death_position": [10.0, 20.0, 30.0],
                "destination_distance_yards": 2.0,
            },
        )

        result = await g.move_to(10, 20, 30)

        assert result["result"] == "failed"
        assert result["reason"] == "recent_death_zone"
        assert result["recent_death_position"] == [10.0, 20.0, 30.0]
        assert calls == []
        assert client.journal.query(["action_failed"])[-1]["reason"] == "recent_death_zone"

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
    client.objects.objects[5] = WorldObject(
        5,
        "creature",
        {F.UNIT_NPC_FLAGS: 0},
        position=Position(8, 0, 0),
        name="Kobold Worker",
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
    assert g.nearest(name="Kobold")["name"] == "Kobold Worker"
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


def test_policy_nearby_marks_units_observed_attacking_self():
    from wowswarm.client.objects import F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[2] = WorldObject(
        2,
        "creature",
        fields={F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(5, 0, 0),
        name="Observed Attacker",
    )
    client.objects.objects[3] = WorldObject(
        3,
        "creature",
        fields={F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(6, 0, 0),
        name="Unobserved Unit",
    )
    client.journal.record(
        "melee",
        attacker="0x0000000000000002",
        target="0x0000000000000001",
        damage=3,
    )
    client.journal.record(
        "melee",
        attacker="0x0000000000000003",
        target="0x0000000000000009",
        damage=3,
    )
    g = GameAPI(client)
    by_name = {unit["name"]: unit for unit in g.nearby()}
    assert by_name["Observed Attacker"]["recent_attacker"] is True
    assert by_name["Unobserved Unit"]["recent_attacker"] is False
    assert [unit["name"] for unit in g.nearby(recent_attacker=True)] == [
        "Observed Attacker"
    ]
    assert g.nearest(name="Observed Attacker")["recent_attacker"] is True
    assert g.observe(by_name["Observed Attacker"])["recent_attacker"] is True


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
        npc_flags=0,
        faction_template=32,
        level=7,
        position={"x": 20, "y": 0, "z": 1},
    )
    first.journal.record(
        "appeared",
        guid="0x03",
        type="gameobject",
        entry=1572,
        position={"x": 5, "y": 0, "z": 1},
    )
    first.journal.record(
        "appeared",
        guid="0x04",
        type="creature",
        entry=78,
        npc_flags=4,
        position={"x": -30, "y": 0, "z": 1},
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
    assert sighting["npc_flags"] == 0 and sighting["faction_template"] == 32
    assert sighting["level"] == 7
    assert g.sightings(name="Kobold", radius=25)[0]["name"] == "Kobold Worker"
    assert g.sightings(name="Kobold", radius=5) == []
    assert g.sightings(radius=-1)["reason"] == "invalid_radius"
    vendors = g.sightings(is_vendor=True)
    assert [item["entry"] for item in vendors] == [78]
    assert vendors[0]["is_vendor"] is True
    non_vendors = g.sightings(type="creature", is_vendor=False)
    assert [item["entry"] for item in non_vendors] == [257]
    creatures = g.sightings(type="creature")
    assert [item["entry"] for item in creatures] == [257, 78]
    assert g.spatial["recent_waypoints"][0]["bearing"] == "west"
    assert g.spatial["explored_area_flags"] == [3, 34]

    client.map_id = 1
    client.journal.record("teleported", map=1, position={"x": 100, "y": 0, "z": 0})
    assert g.sightings(name="Kobold Worker") == []
    assert [point["map"] for point in g.spatial["recent_waypoints"]] == [1]
    client.journal.close()


def test_spatial_observations_learn_vendor_status_from_later_unit_updates():
    from wowswarm.client.objects import F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.map_id = 0
    client.position = Position(0, 0, 0)
    client.guid = 1
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        fields={
            F.PLAYER_FIELD_INV_HEAD: 0,
        },
        position=Position(0, 0, 0),
    )
    client.journal.record("entered_world", map=0, position={"x": 0, "y": 0, "z": 0})
    client.journal.record(
        "appeared",
        guid="0x02",
        type="creature",
        entry=78,
        npc_flags=0,
        position={"x": 12, "y": 0, "z": 0},
    )
    client.journal.record(
        "unit_changed",
        guid="0x02",
        npc_flags=16388,
        level=7,
        faction_template=12,
    )

    g = GameAPI(client)
    vendors = g.sightings(is_vendor=True)
    assert len(vendors) == 1
    assert vendors[0]["entry"] == 78
    assert vendors[0]["npc_flags"] == 16388
    assert vendors[0]["is_vendor"] is True
    assert vendors[0]["can_repair"] is True
    assert vendors[0]["level"] == 7
    assert vendors[0]["faction_template"] == 12
    assert g.sightings(is_vendor=False) == []
    assert [item["entry"] for item in g.sightings(can_repair=True)] == [78]
    assert g.sightings(can_repair=False) == []


def test_visible_repairers_follow_server_repair_npc_flags():
    from wowswarm.client.objects import F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.map_id = 0
    client.position = Position(0, 0, 0)
    client.guid = 1
    client.objects.objects[1] = WorldObject(1, "player")
    client.objects.objects[2] = WorldObject(
        2,
        "creature",
        {F.UNIT_NPC_FLAGS: 16388, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(3, 0, 0),
        name="Smith",
    )
    client.objects.objects[3] = WorldObject(
        3,
        "creature",
        {F.UNIT_NPC_FLAGS: 4, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(2, 0, 0),
        name="Trader",
    )
    client.objects.objects[4] = WorldObject(
        4,
        "creature",
        {F.UNIT_NPC_FLAGS: 16384, F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(4, 0, 0),
        name="Repairer",
    )

    g = GameAPI(client)
    assert {unit["name"] for unit in g.visible_vendors} == {"Smith", "Trader"}
    assert {unit["name"] for unit in g.visible_repairers} == {"Smith", "Repairer"}
    assert {unit["name"] for unit in g.nearby(can_repair=True)} == {"Smith", "Repairer"}
    assert g.nearest(can_repair=True)["name"] == "Smith"


def test_move_to_accepts_observed_target_and_position_observations():
    from wowswarm.client.objects import Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.objects.objects[1] = WorldObject(1, "player")
    calls = []

    async def move_to(x, y, z, stop_on_attack=False, max_yards=None):
        calls.append((x, y, z, stop_on_attack, max_yards))
        client.position = Position(x, y, z)
        return {"result": "arrived", "position": client.position.rounded()}

    client.move_to = move_to
    g = GameAPI(client)
    target = {
        "guid": "0xF130000000000002",
        "name": "Rockjaw Trogg",
        "position": {"x": -6428.6, "y": 381.6, "z": 389.3},
    }
    assert asyncio.run(g.move_to(target))["result"] == "arrived"
    assert asyncio.run(g.move_to({"x": 4, "y": 5, "z": 6}))["result"] == "arrived"
    assert calls == [
        (-6428.6, 381.6, 389.3, False, 120.0),
        (4.0, 5.0, 6.0, False, 120.0),
    ]
    missing = asyncio.run(g.move_to(None))
    assert missing["result"] == "failed"
    assert missing["reason"] == "invalid_destination"


def test_cast_resolves_exact_observed_spell_names_and_spellbook_entries(monkeypatch):
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.spells = {585, 2050, 2098}
    calls = []

    async def cast(spell, guid=None):
        calls.append((spell, guid))
        return {"result": "launched", "spell": spell}

    client.cast = cast
    monkeypatch.setattr(
        "wowswarm.policy.api.describe_spells",
        lambda ids: [
            {
                "id": spell_id,
                "name": name,
                "description": description,
                "passive": False,
            }
            for spell_id, name, description in (
                (585, "Smite", "Smite an enemy for Holy damage."),
                (2050, "Lesser Heal", "Heal your target."),
                (2098, "Eviscerate", "Finishing move."),
            )
            if spell_id in ids
        ],
    )
    g = GameAPI(client)
    target = {"guid": "0xF130000000000002"}
    assert asyncio.run(g.cast("smite", target))["spell"] == 585
    assert asyncio.run(g.cast({"id": 2050}))["spell"] == 2050
    assert calls == [(585, 0xF130000000000002), (2050, None)]

    unknown = asyncio.run(g.cast("Holy Light"))
    assert unknown["result"] == "failed" and unknown["reason"] == "not_in_spellbook"
    assert len(calls) == 2

    monkeypatch.setattr(
        "wowswarm.policy.api.describe_spells",
        lambda ids: [
            {"id": spell_id, "name": "Duplicate", "description": "", "passive": False}
            for spell_id in ids
        ],
    )
    ambiguous = asyncio.run(g.cast("Duplicate"))
    assert ambiguous["reason"] == "ambiguous_spell_name"


def test_me_exposes_recent_visible_attackers_from_the_client_journal():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.journal.record(
        "attack_started",
        attacker="0x0000000000000002",
        target="0x0000000000000001",
    )
    client.nearby = lambda radius=50: [
        {
            "guid": "0x0000000000000002",
            "name": "Frostmane Troll Whelp",
            "distance": 4.0,
            "alive": True,
        }
    ]
    g = GameAPI(client)
    attackers = g._recent_attackers()
    assert attackers == [
        {
            "guid": "0x0000000000000002",
            "name": "Frostmane Troll Whelp",
            "distance": 4.0,
            "alive": True,
            "recent_attacker": True,
        }
    ]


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


def test_inventory_details_summarizes_equipment_items_and_bag_capacity():
    from wowswarm.client.objects import F, Position, WorldObject
    from wowswarm.client.quests import QUEST_LOG_START
    from wowswarm.policy.api import SNAPSHOTS

    def set_guid(fields, field, guid):
        fields[field] = guid & 0xFFFFFFFF
        fields[field + 1] = guid >> 32

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    me = WorldObject(1, "player")
    client.objects.objects[1] = me
    backpack = 0x4000000000000010
    bag = 0x4000000000000011
    nested = 0x4000000000000012
    equipment = 0x4000000000000013
    set_guid(me.fields, 486 + 24 * 2, backpack)
    set_guid(me.fields, 486 + 19 * 2, bag)
    set_guid(me.fields, 486 + 0 * 2, equipment)
    client.objects.objects[backpack] = WorldObject(
        backpack, "item", {F.OBJECT_ENTRY: 117, F.ITEM_STACK_COUNT: 3}
    )
    bag_obj = WorldObject(bag, "container", {F.OBJECT_ENTRY: 4500})
    bag_obj.fields[int(F.CONTAINER_NUM_SLOTS)] = 4
    set_guid(bag_obj.fields, int(F.CONTAINER_SLOT_1) + 2 * 2, nested)
    client.objects.objects[bag] = bag_obj
    client.objects.objects[nested] = WorldObject(
        nested, "item", {F.OBJECT_ENTRY: 159, F.ITEM_STACK_COUNT: 5}
    )
    client.objects.objects[equipment] = WorldObject(
        equipment,
        "item",
        {F.OBJECT_ENTRY: 25, F.ITEM_DURABILITY: 0, F.ITEM_MAXDURABILITY: 20},
    )
    client._item_info = {
        25: {
            "name": "Worn Shortsword",
            "quality": "normal",
            "category": "Weapon",
            "subtype": "Sword",
            "display_id": 1,
            "item_level": 2,
            "required_level": 1,
            "sell_price": 15,
        },
        117: {
            "name": "Tough Jerky",
            "quality": "normal",
            "category": "Consumable",
            "subtype": "Cheese Or Bread",
            "display_id": 2,
            "item_level": 5,
            "required_level": 1,
            "sell_price": 25,
        },
        159: {
            "name": "Linen Bag",
            "quality": "normal",
            "category": "Bag",
            "subtype": "",
            "display_id": 3,
            "item_level": 5,
            "required_level": 1,
            "sell_price": 0,
        },
    }

    g = GameAPI(client)
    assert "inventory_details" in SNAPSHOTS
    assert asyncio.run(g.dispatch("inventory_details")) == g.inventory_details
    details = g.inventory_details
    assert details["equipment"] == [
        {
            "slot": 0,
            "guid": "0x4000000000000013",
            "entry": 25,
            "count": 1,
            "name": "Worn Shortsword",
            "quality": "normal",
            "category": "Weapon",
            "subtype": "Sword",
            "item_level": 2,
            "required_level": 1,
            "sell_price_copper": 15,
            "durability": 0,
            "max_durability": 20,
            "broken": True,
        }
    ]
    assert details["items"] == [
        {
            "entry": 117,
            "count": 3,
            "name": "Tough Jerky",
            "quality": "normal",
            "category": "Consumable",
            "subtype": "Cheese Or Bread",
            "item_level": 5,
            "required_level": 1,
            "sell_price_copper": 25,
            "durability": 0,
            "max_durability": 0,
            "broken": False,
            "guid": "0x4000000000000010",
            "guids": ["0x4000000000000010"],
            "required_by_active_quest": False,
        },
        {
            "entry": 159,
            "count": 5,
            "name": "Linen Bag",
            "quality": "normal",
            "category": "Bag",
            "subtype": "",
            "item_level": 5,
            "required_level": 1,
            "sell_price_copper": 0,
            "durability": 0,
            "max_durability": 0,
            "broken": False,
            "guid": "0x4000000000000012",
            "guids": ["0x4000000000000012"],
            "required_by_active_quest": False,
        },
    ]
    assert details["bags"] == {"used_slots": 2, "total_slots": 20, "free_slots": 18}
    details["items"][0]["name"] = "changed"
    assert g.inventory_details["items"][0]["name"] == "Tough Jerky"

    me.fields[QUEST_LOG_START] = 900
    me.fields[QUEST_LOG_START + 1] = 0
    me.fields[QUEST_LOG_START + 2] = 0
    client.quests[900] = {
        "quest_id": 900,
        "quest_method": 2,
        "title": "Gather Jerky",
        "objective_text": "Collect Tough Jerky.",
        "objectives": [
            {
                "creature_id": 0,
                "kill_count": 0,
                "required_item_id": 117,
                "required_item_count": 3,
            }
        ],
    }
    required = {
        item["entry"]: item["required_by_active_quest"]
        for item in g.inventory_details["items"]
    }
    assert required == {117: True, 159: False}


def test_inventory_details_includes_guids_for_backpack_bag_containers():
    from wowswarm.client.objects import F, Position, WorldObject

    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(0, 0, 0)
    me = WorldObject(1, "player")
    client.objects.objects[1] = me
    pouch_guid = 0x4000000000000014
    field = int(F.PLAYER_FIELD_INV_HEAD) + 25 * 2
    me.fields[field] = pouch_guid & 0xFFFFFFFF
    me.fields[field + 1] = pouch_guid >> 32
    client.objects.objects[pouch_guid] = WorldObject(
        pouch_guid, "container", {F.OBJECT_ENTRY: 828}
    )

    details = GameAPI(client).inventory_details
    pouch = next(item for item in details["items"] if item["entry"] == 828)
    assert pouch["guid"] == "0x4000000000000014"
    assert pouch["guids"] == ["0x4000000000000014"]


def test_work_plan_snapshot_is_read_only_and_detached():
    from wowswarm.policy.api import SNAPSHOTS

    client = HeadlessClient(ServerSettings(), "test", "test")
    stored = {
        "phase": "travel",
        "objective": "Reach Goldshire",
        "current_step": 0,
        "steps": [{"text": "Follow the southern road", "done_when": "Goldshire discovered"}],
    }
    g = GameAPI(client, work_plan=lambda: stored)
    assert "work_plan" in SNAPSHOTS
    assert asyncio.run(g.dispatch("work_plan")) == stored
    snapshot = g.work_plan
    snapshot["phase"] = "reassess"
    snapshot["steps"][0]["text"] = "changed"
    assert g.work_plan["phase"] == "travel"
    assert g.work_plan["steps"][0]["text"] == "Follow the southern road"
    assert stored["phase"] == "travel"
    assert GameAPI(client).work_plan is None


def test_decision_brief_snapshot_is_read_only_detached_and_dispatched():
    from wowswarm.policy.api import SNAPSHOTS

    client = HeadlessClient(ServerSettings(), "test", "test")
    stored = {
        "preferred_heading": "south",
        "suggested_search_waypoint": {"x": -9490.0, "y": 40.0, "z": 55.0},
        "required_next": ["Explore south"],
    }
    g = GameAPI(client, decision_brief=lambda: stored)
    assert "decision_brief" in SNAPSHOTS
    assert asyncio.run(g.dispatch("decision_brief")) == stored
    snapshot = g.decision_brief
    snapshot["preferred_heading"] = "north"
    snapshot["required_next"].append("changed")
    assert g.decision_brief["preferred_heading"] == "south"
    assert g.decision_brief["required_next"] == ["Explore south"]
    assert stored["preferred_heading"] == "south"
    assert GameAPI(client).decision_brief is None


def test_explore_uses_terrain_heights_headings_and_discoveries():
    import math

    from wowswarm.client.objects import F, Position, WorldObject
    from wowswarm.navigation import Path
    from wowswarm.policy.api import METHODS

    class FakeNavigator:
        def __init__(self, *, block_north=False):
            self.block_north = block_north
            self.height_calls = []
            self.path_calls = []

        async def aheight(self, map_id, point, search=10.0):
            self.height_calls.append((map_id, point, search))
            return 10.0

        async def apath(self, map_id, start, end, step=2.0):
            self.path_calls.append((map_id, start, end, step))
            dx, dy = end[0] - start[0], end[1] - start[1]
            if self.block_north and dx > 0 and abs(dy) < 1:
                return Path("no_path", reason="blocked test ray")
            distance = math.hypot(dx, dy)
            steps = max(1, int(distance // 12))
            points = [start]
            for index in range(1, steps + 1):
                ratio = index / steps
                points.append(
                    (start[0] + dx * ratio, start[1] + dy * ratio, end[2])
                )
            return Path("complete", points=points, length=distance)

    def make_client(*, block_north=False, discover_after_first_move=False):
        client = HeadlessClient(ServerSettings(), "test", "test")
        client.guid = 1
        client.map_id = 0
        client.position = Position(0, 0, 0)
        me = WorldObject(1, "player", fields={F.PLAYER_EXPLORED_ZONES_1: 0})
        client.objects.objects[1] = me
        navigator = FakeNavigator(block_north=block_north)
        client.navigator = navigator
        moves = []

        async def move_to(x, y, z, pathfind=True, stop_on_attack=False, max_yards=None):
            moves.append((round(x, 1), round(y, 1), round(z, 1), stop_on_attack))
            client.position = Position(x, y, z)
            if discover_after_first_move and len(moves) == 1:
                me.fields[F.PLAYER_EXPLORED_ZONES_1] = 1 << 3
            return {"result": "arrived", "position": client.position.rounded()}

        client.move_to = move_to
        return client, navigator, moves

    client, navigator, moves = make_client()
    g = GameAPI(client)
    assert "explore" in METHODS
    result = asyncio.run(g.explore("north", 60))
    assert result["result"] == "arrived" and result["heading"] == "north"
    assert result["moved_yards"] == 60.0
    assert result["position"]["x"] == 60.0
    assert len(moves) == 3
    assert navigator.height_calls[0][2] == 1000.0
    assert navigator.path_calls[0][1] == (0, 0, 0)
    assert navigator.path_calls[0][2] == (60.0, 0.0, 10.0)
    assert all(move[2] == 10.0 for move in moves)
    assert all(move[3] is False for move in moves)

    stop_client, _, stop_moves = make_client()
    stopped = asyncio.run(GameAPI(stop_client).explore("north", 60, stop_on_attack=True))
    assert stopped["result"] == "arrived"
    assert stop_moves and all(move[3] is True for move in stop_moves)

    blocked_client, blocked_nav, blocked_moves = make_client(block_north=True)
    blocked = asyncio.run(GameAPI(blocked_client).explore("north", 60))
    assert blocked["result"] == "arrived"
    assert blocked["requested_heading"] == "north"
    assert blocked["heading"] == "northwest"
    assert len(blocked_nav.path_calls) == 5
    assert blocked_moves

    discovery_client, _, discovery_moves = make_client(discover_after_first_move=True)
    discovered = asyncio.run(GameAPI(discovery_client).explore("north", 60))
    assert discovered["result"] == "discovered"
    assert discovered["new_area_flags"] == [3]
    assert len(discovery_moves) == 1

    no_nav = HeadlessClient(ServerSettings(), "test", "test")
    no_nav.navigator = None
    failed = asyncio.run(GameAPI(no_nav).explore("north", 60))
    assert failed["result"] == "failed" and failed["reason"] == "no_navigation_service"
    assert asyncio.run(GameAPI(client).explore("sideways", 60))["reason"] == (
        "invalid_bearing_or_distance"
    )
    assert asyncio.run(GameAPI(client).explore("north", 60, stop_on_attack="yes"))[
        "reason"
    ] == "invalid_stop_on_attack"

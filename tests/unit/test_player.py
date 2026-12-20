import asyncio
import struct
from types import SimpleNamespace

from wowswarm.client.client import HeadlessClient
from wowswarm.client.items import PLAYER_INVENTORY_FIELD
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.config import ServerSettings
from wowswarm.player import PlayerAPI, character_alive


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


def test_player_snapshot_resolves_observed_objective_creature_names():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(0, 0, 0)
    client._creature_names[6] = "Kobold Vermin"
    client._item_info[3265] = {"name": "Scavenger Paw"}
    client._gameobject_names[178090] = "Marla's Grave"
    client.quests[783] = {
        "title": "A Threat Within",
        "objectives": [
            {"creature_id": 6, "kill_count": 5},
            {"required_item_id": 3265, "required_item_count": 6},
            {"creature_id": 0x8002B7AA, "kill_count": 1},
        ],
    }
    snapshot = PlayerAPI(client).snapshot()
    assert snapshot["creature_names"][6] == "Kobold Vermin"
    assert snapshot["item_names"][3265] == "Scavenger Paw"
    assert snapshot["gameobject_names"][178090] == "Marla's Grave"
    assert snapshot["quests"][783]["objectives"][0]["label"] == "Kobold Vermin"
    assert snapshot["quests"][783]["objectives"][1]["label"] == "Scavenger Paw"
    assert snapshot["quests"][783]["objectives"][2]["creature_id"] == 0
    assert snapshot["quests"][783]["objectives"][2]["gameobject_id"] == 178090
    assert snapshot["quests"][783]["objectives"][2]["label"] == "Marla's Grave"
    assert "label" not in client.quests[783]["objectives"][0]
    assert "label" not in client.quests[783]["objectives"][1]
    assert client.quests[783]["objectives"][2]["creature_id"] == 0x8002B7AA


def test_player_snapshot_keeps_gameobjects_out_of_creature_names():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(0, 0, 0)
    client.objects.objects[2] = WorldObject(
        2,
        "creature",
        {F.OBJECT_ENTRY: 1525},
        Position(2, 0, 0),
        name="Rotting Dead",
    )
    client.objects.objects[3] = WorldObject(
        3,
        "gameobject",
        {F.OBJECT_ENTRY: 175566},
        Position(3, 0, 0),
        name="Gloom Weed",
    )

    snapshot = PlayerAPI(client).snapshot(radius=10)

    assert snapshot["creature_names"] == {1525: "Rotting Dead"}
    assert snapshot["gameobject_names"] == {175566: "Gloom Weed"}


def test_player_recover_releases_spirit_walks_to_corpse_and_reclaims():
    async def scenario():
        state = {"alive": False, "ghost": False, "corpse_distance": 50.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            corpse = None
            if state["ghost"]:
                corpse = {
                    "result": "found",
                    "map": 0,
                    "x": 50.0,
                    "y": 0.0,
                    "z": 0.0,
                    "distance_yards": state["corpse_distance"],
                }
            return {
                "character": {
                    "alive": state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                },
                "corpse": corpse,
                "nearby": [],
            }

        async def release_spirit():
            state["ghost"] = True
            calls.append("release_spirit")
            return {"result": "sent"}

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["corpse_distance"] = 2.0
            return {"result": "arrived"}

        async def reclaim_corpse():
            calls.append("reclaim_corpse")
            state["alive"] = True
            state["ghost"] = False
            return {"result": "resurrected", "source": "corpse"}

        async def spirit_heal(_guid):
            raise AssertionError("a reachable corpse should be reclaimed first")

        player.snapshot = snapshot
        player.release_spirit = release_spirit
        player.move_to = move_to
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover()
        assert result == {"result": "resurrected", "source": "corpse"}
        assert calls == ["release_spirit", ("move_to", 50.0, 0.0, 0.0), "reclaim_corpse"]

    asyncio.run(scenario())


def test_player_recover_uses_spirit_healer_when_corpse_is_unavailable():
    async def scenario():
        state = {"alive": False, "ghost": True}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "alive": state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                },
                "corpse": None,
                "nearby": [{"guid": "0x20", "npc_flags": 0x20}],
            }

        async def release_spirit():
            raise AssertionError("an existing ghost should not release again")

        async def move_to(*_args, **_kwargs):
            raise AssertionError("there is no corpse to walk to")

        async def reclaim_corpse():
            raise AssertionError("there is no corpse to reclaim")

        async def spirit_heal(guid):
            calls.append(guid)
            state["alive"] = True
            state["ghost"] = False
            return {"result": "resurrected", "source": "spirit_healer"}

        player.snapshot = snapshot
        player.release_spirit = release_spirit
        player.move_to = move_to
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover()
        assert result == {"result": "resurrected", "source": "spirit_healer"}
        assert calls == [32]

    asyncio.run(scenario())


def test_player_recover_treats_a_ghost_with_health_as_dead():
    async def scenario():
        state = {"alive": True, "dead": True, "ghost": True}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "alive": state["alive"],
                    "dead": state["dead"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                },
                "corpse": None,
                "nearby": [{"guid": "0x20", "npc_flags": 0x20}],
            }

        async def release_spirit():
            raise AssertionError("an existing ghost should not release again")

        async def spirit_heal(guid):
            calls.append(guid)
            state.update(alive=True, dead=False, ghost=False)
            return {"result": "resurrected", "source": "spirit_healer"}

        player.snapshot = snapshot
        player.release_spirit = release_spirit
        player.move_to = lambda *_args, **_kwargs: None
        player.reclaim_corpse = lambda: None
        player.spirit_heal = spirit_heal

        assert not character_alive(snapshot()["character"])
        result = await player.recover()
        assert result == {"result": "resurrected", "source": "spirit_healer"}
        assert calls == [32]
        assert character_alive(snapshot()["character"])

    asyncio.run(scenario())


def test_player_recover_uses_safe_spirit_healer_for_a_far_corpse():
    async def scenario():
        state = {"alive": False, "ghost": True, "x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            distance = abs(30.0 - state["x"])
            return {
                "character": {
                    "alive": state["alive"],
                    "dead": not state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": {
                    "result": "found",
                    "map": 0,
                    "x": 600.0,
                    "y": 0.0,
                    "z": 0.0,
                    "distance_yards": abs(600.0 - state["x"]),
                },
                "nearby": (
                    [
                        {
                            "guid": "0x20",
                            "npc_flags": 0x20,
                            "position": {"x": 30.0, "y": 0.0, "z": 0.0},
                            "distance": distance,
                        }
                    ]
                    if distance <= 50.0
                    else []
                ),
            }

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["x"] = x
            return {"result": "arrived"}

        async def spirit_heal(guid):
            calls.append(("spirit_heal", guid))
            state.update(alive=True, ghost=False)
            return {"result": "resurrected", "source": "spirit_healer"}

        async def reclaim_corpse():
            raise AssertionError("a far corpse in a hostile area should use the safe point")

        player.snapshot = snapshot
        player.move_to = move_to
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover(safe_position={"x": 0.0, "y": 0.0, "z": 0.0})
        assert result == {"result": "resurrected", "source": "spirit_healer"}
        assert calls == [
            ("move_to", 30.0, 0.0, 0.0),
            ("spirit_heal", 32),
        ]

    asyncio.run(scenario())


def test_player_recover_finds_local_spirit_healer_beyond_default_radius():
    async def scenario():
        state = {"alive": False, "ghost": True, "x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(*, radius=50.0):
            nearby = []
            if radius >= 100:
                nearby.append(
                    {
                        "guid": "0x20",
                        "npc_flags": 0x20,
                        "position": {"x": 50.5, "y": 0.0, "z": 0.0},
                        "distance": abs(50.5 - state["x"]),
                    }
                )
            return {
                "character": {
                    "alive": state["alive"],
                    "dead": not state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": None,
                "nearby": nearby,
            }

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["x"] = x
            return {"result": "arrived"}

        async def spirit_heal(guid):
            calls.append(("spirit_heal", guid))
            state.update(alive=True, ghost=False)
            return {"result": "resurrected", "source": "spirit_healer"}

        player.snapshot = snapshot
        player.move_to = move_to
        player.reclaim_corpse = lambda: None
        player.spirit_heal = spirit_heal

        result = await player.recover(safe_position={"x": 2000.0, "y": 0.0, "z": 0.0})
        assert result == {"result": "resurrected", "source": "spirit_healer"}
        assert calls == [("move_to", 50.5, 0.0, 0.0), ("spirit_heal", 32)]

    asyncio.run(scenario())


def test_player_recover_reclaims_a_nearby_corpse_before_a_far_safe_point():
    async def scenario():
        state = {"alive": False, "ghost": True, "x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "alive": state["alive"],
                    "dead": not state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": {
                    "result": "found",
                    "map": 0,
                    "x": 50.0,
                    "y": 0.0,
                    "z": 0.0,
                    "distance_yards": abs(50.0 - state["x"]),
                },
                "nearby": [],
            }

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["x"] = x
            return {"result": "arrived"}

        async def reclaim_corpse():
            calls.append("reclaim_corpse")
            state.update(alive=True, ghost=False)
            return {"result": "resurrected", "source": "corpse"}

        async def spirit_heal(_guid):
            raise AssertionError("a nearby corpse should be reclaimed before using a healer")

        player.snapshot = snapshot
        player.move_to = move_to
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover(safe_position={"x": 2000.0, "y": 0.0, "z": 0.0})
        assert result == {"result": "resurrected", "source": "corpse"}
        assert calls == [("move_to", 50.0, 0.0, 0.0), "reclaim_corpse"]

    asyncio.run(scenario())


def test_player_recover_walks_to_a_distant_corpse_before_a_safe_healer():
    async def scenario():
        state = {"alive": False, "ghost": True, "x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "alive": state["alive"],
                    "dead": not state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": {
                    "result": "found",
                    "map": 0,
                    "x": 150.0,
                    "y": 0.0,
                    "z": 0.0,
                    "distance_yards": 150.0 - state["x"],
                },
                "nearby": [
                    {
                        "guid": "0x20",
                        "npc_flags": 0x20,
                        "position": {"x": 10.0, "y": 0.0, "z": 0.0},
                        "distance": abs(10.0 - state["x"]),
                    }
                ],
            }

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["x"] = x
            return {"result": "arrived"}

        async def reclaim_corpse():
            calls.append("reclaim_corpse")
            state.update(alive=True, ghost=False)
            return {"result": "resurrected", "source": "corpse"}

        async def spirit_heal(_guid):
            raise AssertionError("a reachable corpse run should avoid Spirit Healer penalties")

        player.snapshot = snapshot
        player.move_to = move_to
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover(safe_position={"x": 2000.0, "y": 0.0, "z": 0.0})
        assert result == {"result": "resurrected", "source": "corpse"}
        assert calls == [("move_to", 150.0, 0.0, 0.0), "reclaim_corpse"]

    asyncio.run(scenario())


def test_player_recover_walks_to_a_visible_healer_when_the_corpse_is_unavailable():
    async def scenario():
        state = {"alive": False, "ghost": True, "x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(*, radius=50.0):
            return {
                "character": {
                    "alive": state["alive"],
                    "dead": not state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": None,
                "nearby": [
                    {
                        "guid": "0x20",
                        "npc_flags": 0x20,
                        "position": {"x": 50.0, "y": 0.0, "z": 0.0},
                        "distance": abs(50.0 - state["x"]),
                    }
                ]
                if radius >= 100
                else [],
            }

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["x"] = x
            return {"result": "arrived"}

        async def spirit_heal(guid):
            calls.append(("spirit_heal", guid))
            state.update(alive=True, ghost=False)
            return {"result": "resurrected", "source": "spirit_healer"}

        player.snapshot = snapshot
        player.move_to = move_to
        player.reclaim_corpse = lambda: None
        player.spirit_heal = spirit_heal

        result = await player.recover()
        assert result == {"result": "resurrected", "source": "spirit_healer"}
        assert calls == [("move_to", 50.0, 0.0, 0.0), ("spirit_heal", 32)]

    asyncio.run(scenario())


def test_player_recover_reclaims_corpse_after_the_last_allowed_leg():
    async def scenario():
        state = {"alive": False, "ghost": True, "x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "alive": state["alive"],
                    "ghost": state["ghost"],
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": {
                    "result": "found",
                    "map": 0,
                    "x": 100.0,
                    "y": 0.0,
                    "z": 0.0,
                    "distance_yards": 100.0 - state["x"],
                },
                "nearby": [],
            }

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["x"] = x
            return {"result": "arrived"}

        async def reclaim_corpse():
            calls.append("reclaim_corpse")
            state.update(alive=True, ghost=False)
            return {"result": "resurrected", "source": "corpse"}

        async def spirit_heal(_guid):
            raise AssertionError("the corpse is reachable")

        player.snapshot = snapshot
        player.move_to = move_to
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover(path_segments=1)
        assert result == {"result": "resurrected", "source": "corpse"}
        assert calls == [("move_to", 100.0, 0.0, 0.0), "reclaim_corpse"]

    asyncio.run(scenario())


def test_player_recover_returns_server_delay_when_reclaiming_a_nearby_corpse():
    async def scenario():
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "alive": False,
                    "ghost": True,
                    "map_id": 0,
                    "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                },
                "corpse": {
                    "result": "found",
                    "map": 0,
                    "x": 0.0,
                    "y": 0.0,
                    "z": 0.0,
                    "distance_yards": 0.0,
                },
                "nearby": [],
            }

        async def reclaim_corpse():
            calls.append("reclaim_corpse")
            return {"result": "delayed", "retry_after": 82.0}

        async def spirit_heal(_guid):
            raise AssertionError("the corpse is already within reclaim range")

        player.snapshot = snapshot
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover()
        assert result == {"result": "delayed", "retry_after": 82.0}
        assert calls == ["reclaim_corpse"]

    asyncio.run(scenario())


def test_player_recover_returns_server_delay_after_walking_to_corpse():
    async def scenario():
        state = {"x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "alive": False,
                    "ghost": True,
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": {
                    "result": "found",
                    "map": 0,
                    "x": 50.0,
                    "y": 0.0,
                    "z": 0.0,
                    "distance_yards": 50.0 - state["x"],
                },
                "nearby": [],
            }

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", x, y, z))
            state["x"] = x
            return {"result": "arrived"}

        async def reclaim_corpse():
            calls.append("reclaim_corpse")
            return {"result": "delayed", "retry_after": 40.0}

        async def spirit_heal(_guid):
            raise AssertionError("the delayed corpse reclaim is still the recovery path")

        player.snapshot = snapshot
        player.move_to = move_to
        player.reclaim_corpse = reclaim_corpse
        player.spirit_heal = spirit_heal

        result = await player.recover()
        assert result == {"result": "delayed", "retry_after": 40.0}
        assert calls == [("move_to", 50.0, 0.0, 0.0), "reclaim_corpse"]

    asyncio.run(scenario())


def test_player_escape_attackers_runs_away_from_an_attacker():
    async def scenario():
        state = {"alive": True, "in_combat": True, "x": 0.0, "y": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            nearby = []
            if state["in_combat"]:
                nearby.append(
                    {
                        "guid": "0xF1",
                        "type": "creature",
                        "alive": True,
                        "target": "0x1",
                        "position": {"x": 10.0, "y": 0.0, "z": 0.0},
                        "distance": abs(10.0 - state["x"]),
                    }
                )
            return {
                "character": {
                    "guid": "0x1",
                    "alive": state["alive"],
                    "dead": not state["alive"],
                    "ghost": False,
                    "in_combat": state["in_combat"],
                    "position": {"x": state["x"], "y": state["y"], "z": 0.0},
                },
                "nearby": nearby,
            }

        async def move_to(x, y, z, **kwargs):
            calls.append((x, y, z, kwargs))
            state["x"] = x
            state["y"] = y
            state["in_combat"] = False
            return {"result": "arrived"}

        player.snapshot = snapshot
        player.move_to = move_to

        result = await player.escape_attackers()

        assert result == {"result": "escaped"}
        assert len(calls) == 1
        x, y, z, kwargs = calls[0]
        assert abs(x + 45.0) < 0.01
        assert abs(y) < 0.01
        assert z == 0.0
        assert kwargs == {"max_yards": 45.0}

    asyncio.run(scenario())


def test_player_escape_attackers_does_nothing_when_safe():
    async def scenario():
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "guid": "0x1",
                    "alive": True,
                    "dead": False,
                    "ghost": False,
                    "in_combat": False,
                    "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                },
                "nearby": [
                    {
                        "guid": "0xF1",
                        "type": "creature",
                        "alive": True,
                        "target": "0x2",
                        "position": {"x": 10.0, "y": 0.0, "z": 0.0},
                    }
                ],
            }

        async def move_to(*_args, **_kwargs):
            raise AssertionError("no movement should occur out of combat")

        player.snapshot = snapshot
        player.move_to = move_to

        assert await player.escape_attackers() == {"result": "safe"}

    asyncio.run(scenario())


def test_player_escape_attackers_proactively_clears_nearby_mobs():
    async def scenario():
        state = {"x": 0.0, "y": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "guid": "0x1",
                    "alive": True,
                    "dead": False,
                    "ghost": False,
                    "in_combat": False,
                    "level": 6,
                    "position": {"x": state["x"], "y": state["y"], "z": 0.0},
                },
                "nearby": [
                    {
                        "guid": "0xF1",
                        "type": "creature",
                        "alive": True,
                        "level": 6,
                        "npc_flags": 0,
                        "target": None,
                        "position": {"x": 10.0, "y": 0.0, "z": 0.0},
                        "distance": abs(10.0 - state["x"]),
                    },
                    {
                        "guid": "0xF2",
                        "type": "creature",
                        "alive": True,
                        "level": 60,
                        "npc_flags": 0,
                        "target": None,
                        "position": {"x": -5.0, "y": 0.0, "z": 0.0},
                        "distance": abs(-5.0 - state["x"]),
                    },
                ],
            }

        async def move_to(x, y, z, **kwargs):
            calls.append((x, y, z, kwargs))
            state["x"] = x
            state["y"] = y
            return {"result": "arrived"}

        player.snapshot = snapshot
        player.move_to = move_to

        result = await player.escape_attackers(proactive=True)

        assert result == {"result": "escaped"}
        assert len(calls) == 2
        assert abs(calls[0][0] + 45.0) < 0.01
        assert abs(calls[1][0] + 90.0) < 0.01
        assert calls[0][3] == {"max_yards": 45.0}

    asyncio.run(scenario())


def test_player_recover_escapes_nearby_mobs_after_corpse_reclaim():
    async def scenario():
        state = {"alive": False, "ghost": True, "x": 0.0}
        calls = []
        player = PlayerAPI.__new__(PlayerAPI)

        def snapshot(**_options):
            return {
                "character": {
                    "guid": "0x1",
                    "alive": state["alive"],
                    "dead": not state["alive"],
                    "ghost": state["ghost"],
                    "in_combat": False,
                    "level": 6,
                    "map_id": 0,
                    "position": {"x": state["x"], "y": 0.0, "z": 0.0},
                },
                "corpse": (
                    {
                        "result": "found",
                        "map": 0,
                        "x": 0.0,
                        "y": 0.0,
                        "z": 0.0,
                        "distance_yards": abs(state["x"]),
                    }
                    if state["ghost"]
                    else None
                ),
                "nearby": (
                    [
                        {
                            "guid": "0xF1",
                            "type": "creature",
                            "alive": True,
                            "level": 6,
                            "npc_flags": 0,
                            "target": None,
                            "position": {"x": 10.0, "y": 0.0, "z": 0.0},
                            "distance": abs(10.0 - state["x"]),
                        }
                    ]
                    if state["alive"]
                    else []
                ),
            }

        async def reclaim_corpse():
            calls.append("reclaim_corpse")
            state.update(alive=True, ghost=False)
            return {"result": "resurrected", "source": "corpse"}

        async def move_to(x, y, z, **_kwargs):
            calls.append(("move_to", round(x, 2), y, z))
            state["x"] = x
            return {"result": "arrived"}

        player.snapshot = snapshot
        player.reclaim_corpse = reclaim_corpse
        player.move_to = move_to

        result = await player.recover()

        assert result == {"result": "resurrected", "source": "corpse"}
        assert calls[0] == "reclaim_corpse"
        assert len(calls) == 3
        assert calls[1][1] == -45.0
        assert calls[2][1] == -90.0

    asyncio.run(scenario())


def test_player_snapshot_exposes_the_corpse_marker_without_low_level_trigger_apis():
    client = HeadlessClient(ServerSettings(), "test", "test")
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

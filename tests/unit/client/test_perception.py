"""Regression tests for the boundary between streamed objects and player observations."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.factions import combat_target_blocker
from wowswarm.client.objects import (
    GAMEOBJECT_DYN_FLAGS,
    GAMEOBJECT_FLAGS,
    GAMEOBJECT_TYPE_ID,
    GO_DYNFLAG_LO_ACTIVATE,
    GO_FLAG_INTERACT_COND,
    UNIT_NPC_FLAG_QUESTGIVER,
    F,
    Position,
    WorldObject,
)
from wowswarm.client.perception import (
    AURAS_VISIBLE,
    IMMUNE_TO_PLAYER,
    NOT_SELECTABLE,
    TAPPED,
    TAPPED_BY_PLAYER,
    interaction_blocker,
    loot_target,
    slot_blocker,
)
from wowswarm.client.quests import QUEST_LOG_START
from wowswarm.config import ServerSettings
from wowswarm.evaluation.mob_labels import MobLabels
from wowswarm.navigation import NavigationError, Navigator
from wowswarm.player import PlayerAPI


@pytest.fixture
def client(tmp_path):
    c = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    c.guid = 1
    c.map_id = 0
    c.position = Position(0, 0, 0)
    c.objects.store(
        WorldObject(1, "player", {F.UNIT_LEVEL: 2, F.UNIT_FACTIONTEMPLATE: 1}, position=c.position)
    )
    c._creature_names[99] = "Wolf"
    c.perception.online = True
    c.navigator = SimpleNamespace(sight=lambda m, eye, targets: [True] * len(targets))
    return c


def wolf(guid=2, **kwargs):
    return WorldObject(
        guid,
        "creature",
        {F.OBJECT_ENTRY: 99, F.UNIT_HEALTH: 100, F.UNIT_LEVEL: 12},
        position=Position(7, 0, 0),
        **kwargs,
    )


def test_only_publish_clear_sightings_and_invalidate_stale_tags(client, tmp_path):
    first, other = wolf(), wolf(3)
    client.objects.store(first)
    client.objects.store(other)
    assert not client.observe(2)

    def snapshot():
        return {"nearby": client.nearby(100), "character": {"guid": "0x0000000000000001"}}

    labels = MobLabels(tmp_path / "sequence")
    asyncio.run(client.perception.refresh())
    tag = labels.offer(snapshot())[0]["tag"]
    assert labels.resolve(tag, snapshot()) == client.observe(2)["guid"]
    client.navigator.sight = lambda *args: [False, True] + [True] * 5
    asyncio.run(client.perception.refresh())
    assert not client.observe(2) and client.observe(3)
    assert labels.resolve(tag, snapshot()) is None
    assert (asyncio.run(client.attack(2)))["reason"] == "not_visible"
    client._forget(2)
    assert len(client.journal.query(["disappeared"])) == 1

    def fail(*args):
        raise NavigationError("offline")

    client.navigator.sight = fail
    for _ in range(2):
        asyncio.run(client.perception.refresh())
    assert not client.observe(3)
    assert len(client.journal.query(["sight_unavailable"])) == 1
    client.navigator.sight = lambda *args: [True] * len(args[-1])
    asyncio.run(client.perception.refresh())
    assert client.observe(3) and not client.observe(2)


def test_out_of_range_helpers_and_late_sight_reply(client):
    helper = wolf()
    helper.fields[F.UNIT_FLAGS] = IMMUNE_TO_PLAYER | NOT_SELECTABLE
    far = wolf(3)
    far.position = Position(131, 0, 0)
    for obj in (helper, far, wolf(4)):
        client.objects.store(obj)

    async def scenario():
        # Simulate DESTROY arriving while geometry is in flight.
        loop = asyncio.get_running_loop()

        def reply(m, eye, targets):
            assert len(targets) == 6
            loop.call_soon_threadsafe(client._forget, 4)
            return [True] * len(targets)

        client.navigator.sight = reply
        await client.perception.refresh()

    asyncio.run(scenario())
    assert not client.nearby(150)
    assert not client.journal.query(["appeared", "identified", "disappeared"])


def test_movement_during_sight_retries_without_emptying_the_next_decision(client):
    async def scenario():
        player = PlayerAPI(client)
        client.objects.store(wolf())
        await client.perception.refresh()
        client.objects.store(wolf(3))
        calls = []
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        retrying = asyncio.Event()
        release, finish = threading.Event(), threading.Event()

        def sight(map_id, eye, targets):
            calls.append(eye[0])
            if len(calls) == 1:
                loop.call_soon_threadsafe(started.set)
                assert release.wait(2)
                # This stale answer would hide the visible wolf and reveal another.
                return [False, True] + [True] * (len(targets) - 2)
            loop.call_soon_threadsafe(retrying.set)
            assert finish.wait(2)
            return [True, False] + [True] * (len(targets) - 2)

        client.navigator.sight = sight
        background = asyncio.create_task(client.perception.refresh())
        try:
            await asyncio.wait_for(started.wait(), 2)
            client.position = Position(3.5, 0, 0)
            planning = asyncio.create_task(player.ensure_current_sight())
            release.set()
            await asyncio.wait_for(retrying.wait(), 2)
            assert not planning.done()
            assert client.observe(2) and not client.observe(3)
        finally:
            release.set()
            finish.set()
        await background
        assert await planning
        assert calls == [0, 3.5]
        assert client.observe(2) and not client.observe(3)
        assert len(client.journal.query(["appeared"])) == 1
        assert not client.journal.query(["disappeared"])

        # A real occlusion from a current viewpoint must still remove the unit.
        client.navigator.sight = lambda m, eye, targets: [False] * len(targets)
        await client.perception.refresh()
        assert not client.observe(2)
        assert len(client.journal.query(["disappeared"])) == 1

    asyncio.run(scenario())


def test_continuous_movement_bounds_retries_and_defers_planning(client):
    async def scenario():
        player = PlayerAPI(client)
        client.objects.store(wolf())
        await client.perception.refresh()
        loop = asyncio.get_running_loop()
        calls = []

        def moving(map_id, eye, targets):
            calls.append(eye[0])
            loop.call_soon_threadsafe(setattr, client, "position", Position(eye[0] + 4, 0, 0))
            return [False] * len(targets)

        client.navigator.sight = moving
        client.position = Position(4, 0, 0)
        assert not await asyncio.wait_for(player.ensure_current_sight(), 2)
        assert calls == [4, 8]
        assert client.observe(2)
        client.navigator.sight = lambda m, eye, targets: [True] * len(targets)
        assert await player.ensure_current_sight()

    asyncio.run(scenario())


def test_moving_target_requires_a_ray_to_its_new_position(client):
    async def scenario():
        mob = wolf()
        client.objects.store(mob)
        await client.perception.refresh()
        loop = asyncio.get_running_loop()
        checked = []

        def sight(map_id, eye, targets):
            checked.append(targets[0][0])
            if len(checked) == 1:
                loop.call_soon_threadsafe(setattr, mob, "position", Position(11, 0, 0))
                return [False] * len(targets)
            return [True] * len(targets)

        client.navigator.sight = sight
        await client.perception.refresh()
        assert checked == [7, 11]
        assert client.observe(2)["position"]["x"] == 11
        assert not client.journal.query(["disappeared"])

    asyncio.run(scenario())


def test_previous_map_cannot_reveal_a_contact_even_at_identical_coordinates(client):
    async def scenario():
        client.objects.store(wolf())
        loop = asyncio.get_running_loop()
        maps = []

        def sight(map_id, eye, targets):
            maps.append(map_id)
            if map_id == 0:
                loop.call_soon_threadsafe(setattr, client, "map_id", 1)
            return [map_id == 0] * len(targets)

        client.navigator.sight = sight
        assert await PlayerAPI(client).ensure_current_sight()
        assert maps == [0, 1]
        assert not client.observe(2)
        assert not client.journal.query(["appeared", "disappeared"])

    asyncio.run(scenario())


def test_conditional_reactivation_requires_a_new_sighting(client):
    obj = WorldObject(
        2,
        "gameobject",
        {GAMEOBJECT_FLAGS: GO_FLAG_INTERACT_COND, GAMEOBJECT_DYN_FLAGS: GO_DYNFLAG_LO_ACTIVATE},
        position=Position(1, 2, 3),
    )
    client.objects.store(obj)
    asyncio.run(client.perception.refresh())
    assert client.observe(2)
    for dynamic in (0, GO_DYNFLAG_LO_ACTIVATE):
        client.objects.update_values(2, SimpleNamespace(fields={GAMEOBJECT_DYN_FLAGS: dynamic}))
        assert not client.observe(2)
    asyncio.run(client.perception.refresh())
    assert client.observe(2)


def test_detect_magic_debuff_skull_and_tap_changes(client):
    obj = wolf()
    obj.fields.update({F.UNIT_AURA: 100, F.UNIT_AURA + 32: 200, F.UNIT_DYNAMIC_FLAGS: TAPPED})
    client.objects.store(obj)
    asyncio.run(client.perception.refresh())
    row = client.observe(2)
    assert row["level"] is None and row["skull"] and row["claim"] == "other"
    assert [a["spell"] for a in row["auras"]] == [200]
    assert [e["spell"] for e in client.journal.query(["aura_observed"])] == [200]
    obj.fields.update(
        {F.UNIT_FLAGS: AURAS_VISIBLE, F.UNIT_DYNAMIC_FLAGS: TAPPED | TAPPED_BY_PLAYER}
    )
    client._observe_auras(obj)
    assert [a["spell"] for a in client.auras(2)] == [100, 200]
    assert client.observe(2)["claim"] == "ours"
    obj.fields[F.UNIT_FLAGS] = 0
    client._observe_auras(obj)
    assert [a["spell"] for a in client.auras(2)] == [200]
    assert not client.journal.query(["aura_removed"])
    obj.fields[F.UNIT_FACTIONTEMPLATE] = 1
    client._observe_auras(obj)
    assert client.observe(2)["level"] == 12
    assert [a["spell"] for a in client.auras(2)] == [100, 200]


@pytest.mark.parametrize("flag", [0x2, 0x80, IMMUNE_TO_PLAYER, 0x10000, 0x100000, NOT_SELECTABLE])
def test_unit_flags_prevent_combat_even_with_hostile_reaction(flag):
    assert combat_target_blocker({"flags": flag, "static_faction_reaction": "hostile"})
    assert not combat_target_blocker({"flags": 0, "static_faction_reaction": "hostile"})


@pytest.mark.parametrize(
    ("flags", "dynamic", "reason"),
    [
        (0, 0, None),
        (1, 0, "in_use"),
        (2, 0, "locked"),
        (16, 0, "not_interactable"),
        (0, 4, "not_interactable"),
    ],
)
def test_object_interaction_flags(flags, dynamic, reason):
    obj = WorldObject(2, "gameobject", {GAMEOBJECT_FLAGS: flags, GAMEOBJECT_DYN_FLAGS: dynamic})
    assert interaction_blocker(obj) == reason


@pytest.mark.parametrize(
    ("kind", "reason"), [(1, "roll_pending"), (2, "master_loot"), (3, "locked"), (9, "restricted")]
)
def test_restricted_loot_never_sends_autostore(client, kind, reason):
    client.loot_window = {"items": [{"slot": 1, "slot_type": kind}]}
    assert asyncio.run(client.loot_item(1))["reason"] == reason
    assert not client.journal.query(["action_sent"])
    assert slot_blocker(0) is None and slot_blocker(4) is None
    assert not loot_target({"type": "creature", "alive": False, "lootable": False})


def test_sight_batch_limit_and_malformed_reply(monkeypatch):
    sizes = []

    def request(self, path, data, timeout):
        assert path == "/sight"
        sizes.append(len(data["targets"]))
        return {"clear": [True] * sizes[-1]}

    monkeypatch.setattr(Navigator, "_post", request)
    nav = Navigator("http://unused")
    assert len(nav.sight(0, (0, 0, 0), [(1, 1, 1)] * 514)) == 514
    assert sizes == [512, 2]
    monkeypatch.setattr(Navigator, "_post", lambda *args, **kwargs: {"clear": [1]})
    with pytest.raises(NavigationError):
        nav.sight(0, (0, 0, 0), [(1, 1, 1)])


def test_bystander_spell_cannot_reveal_hidden_containers(client):
    client.objects.store(wolf())
    asyncio.run(client.perception.refresh())
    hidden = 3
    client.objects.store(WorldObject(hidden, "gameobject"))

    def launch(caster, targets):
        client._on_SMSG_SPELL_GO(
            SimpleNamespace(caster=caster, spell=3365, hits=targets, misses=[])
        )

    launch(4, [hidden])
    launch(2, [hidden, 2])
    launch(4, [hidden, client.guid])
    observed = client.journal.query(["spell_launched"])
    assert [row["hits"] for row in observed] == [["0x0000000000000002"], ["0x0000000000000001"]]


def test_hidden_turn_in_only_discloses_the_minimap_tooltip(client):
    sent = []
    client.conn = SimpleNamespace(send=lambda op, body: sent.append((op, body)))
    client._refresh_quest_log()
    npc = wolf()
    npc.fields.update({F.OBJECT_ENTRY: 100, F.UNIT_NPC_FLAGS: UNIT_NPC_FLAG_QUESTGIVER})
    npc.position = Position(19.31, 1.37, 2.19)
    client.objects.store(npc)
    client._learn_spawn(npc)
    expected = (packets.CMSG_QUESTGIVER_STATUS_QUERY, packets.guid_body(npc.guid))
    assert sent.count(expected) == 1
    client._on_SMSG_CREATURE_QUERY_RESPONSE(SimpleNamespace(creature_entry=100, name1="Recipient"))
    answer = wm.SMSG_QUESTGIVER_STATUS(guid=npc.guid, status=wm.QuestGiverStatus(7))
    client._on_SMSG_QUESTGIVER_STATUS(answer)
    player = PlayerAPI(client)
    snap = player.snapshot(radius=None)
    assert snap["minimap_turn_ins"] == [
        {"name": "Recipient", "bearing": "N", "approx_yards": 20, "approx_vertical_yards": 0}
    ]
    for height, expected_height in [(56.2, 55), (-55.9, -55)]:
        npc.position = Position(19.31, 1.37, height)
        [dot] = client.perception.minimap_turn_ins(21)
        assert dot == dict(snap["minimap_turn_ins"][0], approx_vertical_yards=expected_height)
    npc.position = Position(19.31, 1.37, 2.19)
    assert not snap["nearby"] and not client.questgiver_statuses
    assert not client.journal.query(["appeared", "identified", "questgiver_status"])
    assert "Recipient" not in str({k: v for k, v in snap.items() if k != "minimap_turn_ins"})
    sent.clear()
    with pytest.raises(ValueError):
        asyncio.run(player.target("Recipient"))
    for action in (client.target, client.talk_to, client.attack, client.quest_status):
        assert asyncio.run(action(npc.guid))["reason"] == "not_visible"
    assert not sent

    for visible in (True, False, True, False):
        client.navigator.sight = lambda *_, value=visible: [value] * len(_[-1])
        asyncio.run(client.perception.refresh())
        assert bool(client.observe(npc.guid)) == visible
        if visible:
            assert client.observe(npc.guid)["quest_marker"] == "yellow_question_mark"
        assert player.snapshot()["minimap_turn_ins"] == snap["minimap_turn_ins"]
    assert not sent
    client.me.fields[QUEST_LOG_START] = 123
    client._refresh_quest_log()
    assert sent.count(expected) == 1
    assert not player.snapshot()["minimap_turn_ins"]
    client._on_SMSG_QUESTGIVER_STATUS(answer)
    assert player.snapshot()["minimap_turn_ins"]
    client._forget(npc.guid)
    client._on_SMSG_QUESTGIVER_STATUS(answer)
    assert not player.snapshot()["minimap_turn_ins"]


def test_minimap_rejects_unearned_markers_and_stale_spawns(client):
    npc = wolf()
    npc.fields[F.UNIT_NPC_FLAGS] = UNIT_NPC_FLAG_QUESTGIVER
    client.objects.store(npc)
    for status in ("available", "incomplete", "chat", "none", "reward_rep"):
        npc.questgiver_status = status
        assert not client.perception.minimap_turn_ins(130)
    npc.questgiver_status = "reward2"
    assert not client.perception.minimap_turn_ins(5)
    assert client.perception.minimap_turn_ins(130)
    npc.position = Position(130, 0, 0)
    assert not client.perception.minimap_turn_ins(float("inf"))
    npc.position = Position(7, 0, 0)
    npc.fields[F.UNIT_NPC_FLAGS] = 0
    assert not client.perception.minimap_turn_ins(130)
    npc.fields[F.UNIT_NPC_FLAGS] = UNIT_NPC_FLAG_QUESTGIVER
    npc.fields[F.UNIT_HEALTH] = 0
    assert not client.perception.minimap_turn_ins(130)
    replacement = wolf()
    replacement.fields[F.UNIT_NPC_FLAGS] = UNIT_NPC_FLAG_QUESTGIVER
    client.objects.store(replacement)
    assert not client.perception.minimap_turn_ins(130)


def test_prefetched_object_cannot_grant_page_access_or_reveal_scenery(client):
    sent = []
    client.conn = SimpleNamespace(send=lambda op, body: sent.append(op))
    book = WorldObject(
        12, "gameobject", {F.OBJECT_ENTRY: 58, GAMEOBJECT_TYPE_ID: 9}, position=Position(4, 0, 0)
    )
    client.objects.store(book)
    client._learn_spawn(book)
    client._on_SMSG_GAMEOBJECT_QUERY_RESPONSE(
        SimpleNamespace(entry_id=58, name1="Hidden Book", info_type=9, display_id=10, raw_data=[57])
    )
    assert sent == [packets.CMSG_GAMEOBJECT_QUERY]
    assert asyncio.run(client.read_page(57))["reason"] == "unknown_page"
    assert "Hidden Book" not in str(PlayerAPI(client).snapshot(radius=None))
    assert not client.journal.query(["identified", "appeared"])
    asyncio.run(client.perception.refresh())
    assert client.observe(book.guid)["name"] == "Hidden Book"
    assert sent == [packets.CMSG_GAMEOBJECT_QUERY]


def test_overhead_cover_and_threshold_do_not_reveal_contents(client, tmp_path):
    import struct

    from wowswarm.client import structures

    asset = b"HiddenMine.wmo"
    mid = 1600 / 3 * 32
    placement = struct.pack(
        "<IHI13fI",
        4,
        0,
        1,
        mid,
        mid,
        0,
        0,
        0,
        0,
        1,
        mid - 5,
        mid - 5,
        -1,
        mid + 5,
        mid + 5,
        6,
        len(asset),
    )
    data = b"VMAP_7.0" + struct.pack("<I", 1) + placement + asset + bytes(4)
    folder = tmp_path / "vmaps"
    folder.mkdir()
    (folder / "000_32_32.vmtile").write_bytes(data)
    assert not list(structures.placements(data[:-2]))
    api = PlayerAPI(client)
    asyncio.run(client.perception.refresh())
    assert api.snapshot()["character"]["surroundings"] == {"overhead": "open"}
    client.navigator.sight = lambda m, eye, targets: [False] * len(targets)
    asyncio.run(client.perception.refresh())
    info = api.snapshot()["character"]["surroundings"]
    assert info == {"overhead": "covered", "possible_interior": "cave or tunnel"}
    assert "Hidden" not in str(info)
    assert len(client.journal.query(["cover_changed"])) == 1
    client.position = Position(0, 0, 30)
    assert not client.perception.surroundings()
    asyncio.run(client.perception.refresh())
    assert client.perception.surroundings() == {"overhead": "covered"}
    client.position = Position(0, 0, 0)
    client.navigator.sight = lambda m, eye, targets: [True] * len(targets)
    asyncio.run(client.perception.refresh())
    assert len(client.journal.query(["cover_changed"])) == 1


def test_combat_records_keep_visible_names_but_do_not_identify_unseen_units(client):
    client.objects.store(wolf())
    asyncio.run(client.perception.refresh())
    client.objects.store(wolf(3, name="Unseen"))
    client._on_SMSG_ATTACKSTART(SimpleNamespace(attacker=3, victim=client.guid))
    client._on_SMSG_ATTACKSTART(SimpleNamespace(attacker=2, victim=client.guid))
    client._on_SMSG_ATTACKSTOP(SimpleNamespace(player=client.guid, enemy=2))
    hidden, seen, stopped = client.journal.query(["attack_started", "attack_stopped"])
    assert "attacker_name" not in hidden
    assert seen["attacker_name"] == stopped["target_name"] == "Wolf"
    assert seen["attacker"] == stopped["target"] == "0x0000000000000002"

import asyncio

from wowswarm.client.client import HeadlessClient
from wowswarm.client.journal import Journal
from wowswarm.client.objects import Position, WorldObject
from wowswarm.config import ServerSettings


def test_reconnect_observation_reset_discards_stale_world_and_pc_windows():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.position = Position(1, 2, 3)
    client.map_id = 0
    client.objects.objects[2] = WorldObject(2, "player")
    client.spells.add(133)
    client.loot_window = {"guid": 2, "items": []}
    client.attacking = 2
    client.quests[783] = {"title": "A Threat Within"}
    client.dialog = {"kind": "gossip"}
    client.npc_texts[1] = []
    client.mails[9] = {"id": 9}
    client.mailbox_guid = 3
    client._group = {"members": []}
    client._party_invitation = {"name": "Someone"}
    client._party_member_stats[2] = {"zone": "elwynn_forest"}
    client._visible_raid_targets[2] = 1
    client._trainer_offers = (2, {1875})
    client.home = {"area": "goldshire"}
    client.auction_house = {"guid": 2, "house": "stormwind"}
    client._auction_listings = {1: {}}
    client._auction_bids = {1: 50}
    client.flight = {"guid": 2, "current_node": 2}

    client._reset_client_observations()

    assert client.objects.objects == {}
    assert client.position is None and client.map_id is None
    assert client.spells == set() and client.loot_window is None and client.attacking is None
    assert client.quests == {} and client.dialog is None and client.npc_texts == {}
    assert client.mails == {} and client.mailbox_guid is None
    assert client._group is None and client._party_invitation is None
    assert client._party_member_stats == {} and client._visible_raid_targets == {}
    assert client._trainer_offers is None
    assert client.home is None
    assert client.auction_house is None
    assert client._auction_listings == {} and client._auction_bids == {}
    assert client.flight is None


def test_journal_can_reopen_for_reconnect_events_and_keeps_history(tmp_path):
    path = tmp_path / "journal.jsonl"
    journal = Journal(path)
    journal.record("connected")
    journal.close()
    journal.reopen()
    journal.record("reconnected")
    journal.close()
    assert [event["kind"] for event in Journal.load(path)] == ["connected", "reconnected"]


def test_move_to_the_current_location_is_already_arrived():
    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        client.conn = object()
        client.position = Position(1, 2, 3)
        client.map_id = 0
        result = await client.move_to(1.2, 2.1, 3.0)
        assert result == {"result": "arrived", "position": client.position.rounded()}

    asyncio.run(scenario())


def test_reconnect_clears_closed_state_after_reauthentication(tmp_path):
    async def scenario():
        client = HeadlessClient(
            ServerSettings(dashboard_url=None, navigation_url=None),
            "test",
            "test",
            journal_path=tmp_path / "journal.jsonl",
        )
        client.character = type("Character", (), {"name": "Kalore"})()
        client.objects.objects[1] = WorldObject(1, "player")
        client.closed.set()
        calls = []

        async def connect():
            calls.append("connect")

        async def enter_world(name):
            calls.append(("enter", name))
            assert not client.closed.is_set()

        client.connect = connect
        client.enter_world = enter_world
        await client.reconnect()
        assert calls == ["connect", ("enter", "Kalore")]
        assert not client.closed.is_set()
        assert client.journal.query(["reconnected"])[-1]["character"] == "Kalore"
        client.journal.close()

    asyncio.run(scenario())

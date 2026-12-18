from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import Position, WorldObject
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
    client.quests[783] = {"objectives": ["Talk to Marshal McBride"]}
    client.dialog = {"quests": [{"quest_id": 783}]}
    event = client.journal.record("dialog", dialog=client.dialog)
    client.journal.record("quest_accepted", quest_id=783)

    player = PlayerAPI(client)
    snapshot = player.snapshot(radius=5)
    assert snapshot["character"]["position"] == client.position.rounded()
    assert [int(unit["guid"], 16) for unit in snapshot["nearby"]] == [2]
    events = player.events(("dialog",), since=event["t"], until=event["t"])
    assert len(events) == 1

    snapshot["quests"][783]["objectives"].clear()
    snapshot["dialog"]["quests"].clear()
    events[0]["dialog"]["quests"].clear()
    assert player.snapshot()["quests"][783]["objectives"] == ["Talk to Marshal McBride"]
    assert player.snapshot()["dialog"]["quests"] == [{"quest_id": 783}]
    assert player.events(("dialog",))[0]["dialog"]["quests"] == [{"quest_id": 783}]

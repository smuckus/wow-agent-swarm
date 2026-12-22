import asyncio
import json
import math
from unittest.mock import AsyncMock, Mock

from wowswarm.inference.backend import ModelReply
from wowswarm.runtime.search_learning import SearchLearner
from wowswarm.runtime.search_map import SearchMap, road_clue


def test_road_clue_keeps_original_bearing_and_landmark():
    text = "You can find her to the west down the road. She's beside the frozen lake."
    assert road_clue({"details": text}) == ("west", text)
    assert road_clue({"details": "She's somewhere by the lake."}) is None


def test_search_learner_gets_coverage_and_the_previous_attempt():
    model = Mock(complete=AsyncMock(return_value=ModelReply('{"north": 25, "west": 75}')))
    record = Mock()
    coverage = {
        "origin": "The guide",
        "clue": "West down the road",
        "local_map": {"rows": ["G+?"]},
        "previous_guesses": [{"north": 0, "west": 25, "status": "done"}],
    }
    assert asyncio.run(SearchLearner(model, record).propose("Recipient", coverage)) == {
        "north": 25, "west": 75,
    }
    messages = model.complete.await_args.args[0]
    assert json.loads(messages[-1]["content"]) == {"target": "Recipient", **coverage}
    assert [call.args for call in record.call_args_list] == [
        ("search_waypoint_proposed",), ("search_learner_call",),
    ]


def test_vision_search_learner_sends_a_native_map_as_image_input():
    model = Mock(complete=AsyncMock(return_value=ModelReply('{"waypoint": 2}')))
    learner = SearchLearner(model, Mock(), player_view=True)
    url = "data:image/jpeg;base64,example"
    coverage = {"origin": "Guide", "waypoints": [
        {"number": 1, "north": 0, "west": 80},
        {"number": 2, "north": 25, "west": 75},
    ]}
    assert asyncio.run(learner.propose("Recipient", coverage, [({"image": "zone"}, url)])) == {
        "north": 25, "west": 75,
    }
    messages = model.complete.await_args.args[0]
    assert messages[-1]["content"][-1] == {"type": "image_url", "image_url": {"url": url}}


def test_numbered_waypoints_stay_local_and_exclude_failed_cells():
    search = SearchMap(None)
    search.active = (42, "recipient")
    search.failed[search.active].add((4, 11))
    options = search._visual_waypoints((100, 200), (100, 200), "west")
    assert [point["number"] for point in options] == [1, 2]
    assert (0, 80) not in [(point["north"], point["west"]) for point in options]
    assert all(75 <= math.hypot(point["north"], point["west"]) <= 85 for point in options)


def test_map_keeps_giver_origin_and_marks_only_sampled_travel(tmp_path):
    class Player:
        events_seen = [
            {"kind": "quest_accepted", "sequence": 1, "quest_id": 42, "map_id": 0,
             "giver_name": "Giver", "giver_position": {"x": 100, "y": 200}},
            {"kind": "entered_world", "sequence": 2, "map": 0, "position": {"x": 100, "y": 200}},
        ]

        def events(self, _kinds, *, after):
            return [event for event in self.events_seen if event["sequence"] > after]

        def nearby_roads(self, _radius):
            return {"segments": [{"points": [[100, 200], [100, 320]]}]}

    player = Player()
    state = {
        "character": {"map_id": 0, "position": {"x": 100, "y": 200}},
        "event_sequence": 2,
        "journal_id": "session",
        "quest_log": {42: {}},
        "quests": {42: {
            "title": "Delivery", "details": "Find the recipient west down the road.",
            "objective_text": "Deliver the parcel to the Recipient.",
        }},
        "travel": {"places": [
            {"kind": "poi", "map_id": 0, "name": "Camp", "position": {"x": 110, "y": 305}},
        ]},
    }
    report_path = tmp_path / "search-map.json"
    search = SearchMap(player, report_path)
    first = search.observations(state)
    assert search.matching_quest(state, "Recipient") == 42
    assert search.matching_quest(state, "camp") is None
    assert first["origin"] == "Giver" and first["player_north_west"] == [0, 0]
    assert SearchMap(player, report_path).anchors == {42: (0, (100, 200), "Giver")}
    assert first["next_waypoints"][0]["west"] > 0
    assert first["next_waypoint_source"] == "road"
    assert any("?" in row for row in first["local_map"]["rows"])
    assert first["world_map"]["landmarks"] == [
        {"name": "Camp", "source": "map pin", "north_west": [10, 105]},
    ]
    search.active = (42, "recipient")
    search.checking = True
    player.events_seen.append(
        {"kind": "move_sample", "sequence": 3, "position": {"x": 100, "y": 230}},
    )
    state["character"]["position"] = {"x": 100, "y": 260}
    state["event_sequence"] = 3
    second = search.observations(state)
    assert second["origin"] == "Giver" and second["player_north_west"] == [0, 60]
    assert any("+" in row for row in second["local_map"]["rows"])

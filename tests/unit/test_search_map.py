import asyncio
import json
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from wowswarm.inference.admission import InferenceAdmission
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
        "north": 25,
        "west": 75,
    }
    messages = model.complete.await_args.args[0]
    assert json.loads(messages[-1]["content"]) == {"target": "Recipient", **coverage}
    assert [call.args for call in record.call_args_list] == [
        ("search_waypoint_proposed",),
        ("search_learner_call",),
    ]


def test_vision_search_learner_sends_a_native_map_as_image_input():
    model = Mock(complete=AsyncMock(return_value=ModelReply('{"waypoint":2,"route":"scout"}')))
    preview = Mock()
    learner = SearchLearner(model, Mock(), player_view=True, preview=preview)
    images = [
        ({"image": name}, f"data:image/jpeg;base64,{name}")
        for name in ("local", "zone", "continent")
    ]
    coverage = {
        "origin": "Guide",
        "waypoints": [
            {
                "number": 1,
                "north": 0,
                "west": 80,
                "routes": {
                    "scout": [{"action": "scout_to", "destination": (0, 80, 20)}],
                    "road": [{"action": "follow_road_segment", "heading": "W", "yards": 80}],
                },
            },
            {
                "number": 2,
                "north": 25,
                "west": 75,
                "routes": {"scout": [{"action": "scout_to", "destination": (25, 75, 20)}]},
            },
        ],
    }
    assert asyncio.run(learner.propose("Recipient", coverage, images)) == {
        "north": 25,
        "west": 75,
        "route_id": "scout",
        "route": [{"action": "scout_to", "destination": (25, 75, 20)}],
    }
    options = model.complete.await_args.kwargs["response_schema"]["anyOf"]
    assert [option["properties"] for option in options] == [
        {
            "waypoint": {"type": "integer", "const": 1},
            "route": {"type": "string", "enum": ["scout", "road"]},
        },
        {
            "waypoint": {"type": "integer", "const": 2},
            "route": {"type": "string", "enum": ["scout"]},
        },
    ]
    messages = model.complete.await_args.args[0]
    parts = messages[-1]["content"][1:]
    assert [json.loads(part["text"]) for part in parts[::2]] == [bounds for bounds, _ in images]
    assert [part["image_url"]["url"] for part in parts[1::2]] == [url for _, url in images]

    submitted, proposed = [call.args[0] for call in preview.call_args_list]
    assert submitted["phase"] == "submitted"
    assert submitted["jpeg"] == "local"
    assert submitted["bounds"] == images[0][0]
    assert proposed == {
        **submitted,
        "phase": "proposed",
        "point": {"waypoint": 2, "north": 25, "west": 75, "route": "scout"},
    }


def test_vision_retries_an_invalid_route_with_the_exact_error():
    invalid = {"waypoint": 1, "route": "road"}
    valid = {"waypoint": 1, "route": "scout"}
    route = [{"action": "scout_to", "destination": (-20, 60, 20)}]
    model = Mock(
        complete=AsyncMock(
            side_effect=[ModelReply(json.dumps(invalid)), ModelReply(json.dumps(valid))]
        )
    )
    record = Mock()
    coverage = {"waypoints": [{"number": 1, "north": -20, "west": 60, "routes": {"scout": route}}]}
    point = asyncio.run(
        SearchLearner(model, record, player_view=True).propose("Recipient", coverage)
    )
    assert point["route"] == route
    assert (
        "Waypoint 1 offers these routes: scout." in model.complete.await_args.args[0][0]["content"]
    )
    assert record.call_args_list[0].args == ("search_route_rejected",)


def test_numbered_waypoints_stay_local_and_exclude_failed_cells():
    search = SearchMap(None)
    search.active = (0, 42, "recipient")
    search.failed[search.active].add((4, 11))
    options = search._visual_waypoints((100, 200), (100, 200), "west")
    assert [point["number"] for point in options] == [1, 2]
    assert (0, 80) not in [(point["north"], point["west"]) for point in options]
    assert all(75 <= math.hypot(point["north"], point["west"]) <= 85 for point in options)


def test_map_keeps_giver_origin_and_marks_only_sampled_travel(tmp_path):
    class Player:
        events_seen = [
            {
                "kind": "quest_accepted",
                "sequence": 1,
                "quest_id": 42,
                "map_id": 0,
                "giver_name": "Giver",
                "giver_position": {"x": 100, "y": 200},
            },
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
        "quests": {
            42: {
                "title": "Delivery",
                "details": "Find the recipient west down the road.",
                "objective_text": "Deliver the parcel to the Recipient.",
            }
        },
        "travel": {
            "places": [
                {"kind": "poi", "map_id": 0, "name": "Camp", "position": {"x": 110, "y": 305}},
            ]
        },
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
    search.active = (0, 42, "recipient")
    search.checking = True
    player.events_seen.append(
        {"kind": "move_sample", "sequence": 3, "position": {"x": 100, "y": 230}},
    )
    state["character"]["position"] = {"x": 100, "y": 260}
    state["event_sequence"] = 3
    second = search.observations(state)
    assert second["origin"] == "Giver" and second["player_north_west"] == [0, 60]
    assert any("+" in row for row in second["local_map"]["rows"])


def test_landmark_clue_is_available_without_bearing_or_quest_giver_position():
    player = Mock(
        events=Mock(return_value=[]),
        nearby_roads=Mock(return_value={"segments": [{"points": [[100, 200], [100, 300]]}]}),
        observed_road_polylines=Mock(return_value=[((150, 400), (175, 425))]),
    )
    snapshot = {
        "character": {"map_id": 0, "position": {"x": 100, "y": 200, "z": 20}},
        "nearby": [],
        "event_sequence": 0,
        "journal_id": "session",
        "quest_log": {42: {}},
        "quests": {
            42: {
                "title": "Introduction",
                "objective_text": "Speak with the Recipient.",
                "details": "The Recipient is in the chapel at the base of the hill.",
            }
        },
    }
    search = SearchMap(player)
    assert search.available(snapshot) == ["Introduction"]
    assert search.matching_quest(snapshot, "Recipient") == 42
    report = search.observations(snapshot)
    assert report["origin"] == "Search start"
    assert report["next_waypoint_source"] == "coverage"
    assert "chapel" in report["clue"]


@pytest.mark.parametrize("with_quest", [False, True])
def test_coverage_search_offers_new_ground_and_supplies_relevant_text(monkeypatch, with_quest):
    async def scenario():
        player = Mock(
            events=Mock(return_value=[]),
            nearby_roads=Mock(return_value={"segments": [{"points": [[100, 200], [100, 300]]}]}),
            observed_road_polylines=Mock(return_value=[((150, 400), (175, 425))]),
        )
        character = {"map_id": 0, "alive": True, "position": {"x": 100, "y": 200, "z": 20}}
        snapshot = {
            "character": character,
            "nearby": [],
            "quests": {},
            "quest_log": {},
            "event_sequence": 0,
            "journal_id": "session",
        }
        target = "Vile Familiar" if with_quest else "Merchant"
        details = "A long introduction. " * 25 + "They are skulking in a cave to the northeast."
        if with_quest:
            snapshot["quest_log"][42] = {}
            snapshot["quests"][42] = {
                "title": "Vile Familiars",
                "objective_text": "Kill 12 Vile Familiars.",
                "details": details,
            }
        model = Mock(complete=AsyncMock(return_value=ModelReply('{"waypoint":1,"route":"scout"}')))
        record = Mock()
        search = SearchMap(player, learner=SearchLearner(model, record, player_view=True))
        search.traversed[0].add((4, 11))
        image = Mock(return_value=[({"image": "zone"}, "data:image/jpeg;base64,example")])
        monkeypatch.setattr("wowswarm.runtime.search_map.player_map_inputs", image)
        attempts = [
            {"action": "search_nearby", "args": {"target": target}, "status": "needs_replan"},
            {"action": "search_nearby", "args": {"target": target}, "status": "progress"},
        ]
        assert search.stalled_targets(snapshot, attempts) == [target]
        unreachable = (100, 255, 20)
        moved = []

        async def action(name, *args, **_options):
            if name == "project_walkable":
                return args
            if name == "can_route_to":
                return args[0] != unreachable
            assert name == "move_to"
            moved.append(args)
            snapshot["nearby"].append({"name": target})
            return {"result": "arrived"}

        result = await search.search(
            SimpleNamespace(
                inputs={"target": target},
                snapshot=lambda **_: snapshot,
                action=action,
            )
        )
        assert result.status == "done" and moved and unreachable not in moved
        checked = next(
            call.kwargs
            for call in record.call_args_list
            if call.args == ("search_waypoint_checked",)
        )
        assert checked["target_seen"] and not checked["waypoint_reached"]
        input_text = json.loads(model.complete.await_args.args[0][-1]["content"][0]["text"])
        assert input_text["clue"] == ""
        assert "local_map" not in input_text and "legend" not in input_text
        assert image.call_args.kwargs["roads"] == (
            ((100, 200), (100, 300)),
            ((150, 400), (175, 425)),
        )
        assert input_text["quest_details"] == (details if with_quest else "")
        if with_quest:
            assert input_text["objective"] == "Kill 12 Vile Familiars."
        assert (100, 275) in image.call_args.args[-1]
        assert (0, 55) not in [(p["north"], p["west"]) for p in input_text["waypoints"]]
        assert search.stalled_targets(snapshot, attempts) == []

    asyncio.run(scenario())


def test_map_learning_releases_foreground_and_consumes_a_fresh_waypoint(monkeypatch):
    async def scenario():
        player = Mock(
            events=Mock(return_value=[]),
            nearby_roads=Mock(return_value={"segments": [{"points": [[100, 200], [100, 300]]}]}),
            observed_road_polylines=Mock(return_value=[((150, 400), (175, 425))]),
        )
        character = {"map_id": 0, "alive": True, "position": {"x": 100, "y": 200, "z": 20}}
        snapshot = {
            "character": character,
            "nearby": [],
            "quests": {},
            "quest_log": {},
            "event_sequence": 0,
            "journal_id": "session",
        }
        started, release = asyncio.Event(), asyncio.Event()
        actions = []

        async def complete(*_args, **_kwargs):
            started.set()
            await release.wait()
            return ModelReply('{"waypoint":1,"route":"scout"}')

        async def action(name, *args, **_options):
            actions.append(name)
            if name == "project_walkable":
                return args
            if name == "can_route_to":
                return True
            assert name == "move_to"
            character["position"].update(zip(("x", "y", "z"), args, strict=True))
            return {"result": "arrived"}

        admission = InferenceAdmission(slots=1)
        record = Mock()
        learner = SearchLearner(
            Mock(complete=AsyncMock(side_effect=complete)),
            record,
            player_view=True,
            admission=admission,
            agent="agent",
        )
        search = SearchMap(player, learner=learner, background_learning=True)
        notify = Mock()
        search.learning.notify = notify
        monkeypatch.setattr(
            "wowswarm.runtime.search_map.player_map_inputs", lambda *_args, **_kwargs: []
        )
        ctx = SimpleNamespace(
            inputs={"target": "Merchant"},
            snapshot=lambda **_: snapshot,
            action=action,
        )
        async with search.learning.run():
            async with admission.lease("other", planner=True):
                requested = await search.search(ctx)
                assert requested.status == "done" and "queued" in requested.reason
                assert search.learning_status(snapshot)["status"] == "pending"
                assert (await search.search(ctx)).reason.startswith("A waypoint request")
                assert not started.is_set() and "move_to" not in actions
            await started.wait()
            assert search.learning_status(snapshot)["status"] == "pending"
            assert "move_to" not in actions
            release.set()
            await search.learning.task
            assert search.learning_status(snapshot)["status"] == "ready"
            notify.assert_called_once()
            actions.clear()
            character["position"]["y"] += 25
            result = await search.search(ctx)
            assert result.status == "done"
            assert actions == ["project_walkable", "can_route_to", "move_to"]
            checked = next(
                call.kwargs
                for call in record.call_args_list
                if call.args == ("search_waypoint_checked",)
            )
            assert checked["waypoint_reached"] and not checked["target_seen"]
            assert search.learning_status(snapshot) is None

    asyncio.run(scenario())

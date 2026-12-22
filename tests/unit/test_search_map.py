from wowswarm.runtime.search_map import SearchMap, road_clue


def test_road_clue_keeps_original_bearing_and_landmark():
    text = "You can find her to the west down the road. She's beside the frozen lake."
    assert road_clue({"details": text}) == ("west", text)
    assert road_clue({"details": "She's somewhere by the lake."}) is None


def test_map_keeps_giver_origin_and_marks_only_sampled_travel():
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
        "quests": {42: {"title": "Delivery", "details": "Find the recipient west down the road."}},
        "travel": {"places": [
            {"kind": "poi", "map_id": 0, "name": "Camp", "position": {"x": 110, "y": 305}},
        ]},
    }
    search = SearchMap(player)
    first = search.observations(state)
    assert first["origin"] == "Giver" and first["player_north_west"] == [0, 0]
    assert first["next_waypoints"][0]["west"] > 0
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

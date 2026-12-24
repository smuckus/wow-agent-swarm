from wowswarm.evaluation.dream_map import DreamMap


def test_coverage_places_recorded_movement_and_discovery_on_the_correct_world_map():
    def event(id_, kind, **fields):
        return {
            "source": "client.jsonl",
            "id": id_,
            "raw": {
                "kind": kind,
                "journal_id": "one",
                **fields,
            },
        }

    coverage = DreamMap(
        [
            event("J1", "entered_world", map=1, position={"x": 0, "y": 0}),
            event("J2", "move_sample", position={"x": 25, "y": 0}),
            event("J3", "area_discovered", area=99),
            event("J4", "move_finished", position={"x": 50, "y": 25}),
            event("J5", "teleported", map=0, position={"x": 25, "y": 0}),
        ]
    )
    view = coverage.read(1, 25, 0, 5)
    assert view["grid"][1][1] == "@"
    assert view["grid"][2][2] == "D"
    assert view["grid"][3][2] == "+"
    assert view["discoveries"][0]["id"] == "J3"
    assert coverage.read(0, None, None, 5)["grid"][2][2] == "@"
    assert coverage.read(2, None, None).get("error")


def test_full_dream_session_delivers_a_coverage_image_and_accepts_a_waypoint():
    from wowswarm.evaluation.dreaming import review_hour

    events = [
        {
            "source": "client.jsonl",
            "id": "J1",
            "second": 0,
            "raw": {
                "kind": "entered_world",
                "map": 1,
                "position": {"x": 100, "y": 200},
            },
        },
        {
            "source": "decisions.jsonl",
            "id": "P1",
            "second": 1,
            "raw": {
                "kind": "step",
                "action": "search",
                "status": "needs_replan",
                "result": "Unseen",
            },
        },
    ]
    calls = 0

    def reply(messages, schema, tokens):
        nonlocal calls
        calls += 1
        if calls <= 5:
            if calls == 2:
                assert "images" in messages[-2]
                assert "top_left_cell_center" in messages[-2]["content"]
            return {
                "status": "investigate",
                "reads": [
                    {"view": "coverage", "map_id": 1, "cells": 9},
                    {"view": "client", "ids": ["J1"]},
                    {"view": "actions", "ids": ["P1"]},
                ],
            }, 200
        return {
            "status": "complete",
            "proposals": [
                {
                    "kind": "waypoint",
                    "when": "Target remains unseen",
                    "change": "Check the east edge.",
                    "verify": "Observe the target after scouting.",
                    "evidence": ["P1", "J1"],
                    "waypoint": {"map_id": 1, "x": 100, "y": 150},
                }
            ],
        }, 200

    report = review_hour(events, reply)
    assert report["turns"] == 6
    assert report["status"] == "complete"
    assert report["proposals"][0]["waypoint"]["y"] == 150


def test_player_maps_deliver_both_views_and_require_an_untried_waypoint():
    from wowswarm.evaluation.dreaming import PlayerMapImage, review_hour

    events = [
        {
            "source": "client.jsonl",
            "id": "J1",
            "second": 0,
            "raw": {
                "kind": "entered_world",
                "map": 1,
                "position": {"x": 100, "y": 200},
            },
        },
        {
            "source": "decisions.jsonl",
            "id": "P1",
            "second": 1,
            "raw": {
                "kind": "step",
                "action": "search",
                "status": "needs_replan",
                "result": "Unseen",
            },
        },
    ]
    maps = (
        PlayerMapImage("zone", 1, 500, -500, 500, -500, b"ZONE"),
        PlayerMapImage("local", 1, 140, 60, 240, 120, b"LOCAL"),
    )
    calls = 0

    def reply(messages, schema, tokens):
        nonlocal calls
        calls += 1
        images = [img for message in messages for img in message.get("images", ())]
        assert images == ["Wk9ORQ==", "TE9DQUw="]
        if calls == 1:
            return {
                "status": "investigate",
                "reads": [
                    {"view": "coverage", "map_id": 1},
                    {"view": "client", "ids": ["J1"]},
                    {"view": "actions", "ids": ["P1"]},
                ],
            }, 200
        assert '"grid"' not in messages[-2]["content"]
        return {
            "status": "complete",
            "proposals": [
                {
                    "kind": "waypoint",
                    "when": "Target remains unseen",
                    "change": "Check the east edge.",
                    "verify": "Observe the target after scouting.",
                    "evidence": ["P1", "J1"],
                    "waypoint": {"map_id": 1, "x": 100, "y": y},
                }
                for y in (150, 197, 110)
            ],
        }, 200

    report = review_hour(events, reply, player_maps=maps)
    assert [p["waypoint"]["y"] for p in report["proposals"]] == [150]
    assert [p["waypoint"]["y"] for p in report["rejected_proposals"]] == [197, 110]
    assert [view["name"] for view in report["player_maps"]] == ["zone", "local"]

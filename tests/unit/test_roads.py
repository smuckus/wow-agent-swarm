import gzip
import json
import math
from pathlib import Path

from wowswarm.roads import RoadBook, RoadMap


def road_payload():
    return {
        "version": 1,
        "map": 0,
        "nodes": [
            {"id": 0, "x": 0, "y": 0},
            {"id": 1, "x": 10, "y": 0},
            {"id": 2, "x": 20, "y": 0},
            {"id": 3, "x": 10, "y": 10},
        ],
        "segments": [
            {"id": 0, "start": 0, "end": 1, "points": [[0, 0], [10, 0]], "length": 10},
            {"id": 1, "start": 1, "end": 2, "points": [[10, 0], [20, 0]], "length": 10},
            {"id": 2, "start": 1, "end": 3, "points": [[10, 0], [10, 10]], "length": 10},
        ],
        "tiles": {"32_32": [0], "32_31": [0, 1, 2], "31_31": [2]},
    }


def write_road(root: Path, map_id: int = 0, payload: dict | None = None) -> Path:
    path = root / "mangosd/extracted-data/roads" / f"{map_id:03d}.roads.json.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump(payload or road_payload(), file)
    return path


def test_nearby_returns_segments_junctions_and_bearings(tmp_path):
    write_road(tmp_path)
    roads = RoadBook(tmp_path).map(0)
    result = roads.nearby(15, 0, radius=20)

    assert result["available"] is True
    assert result["on_road"] is True
    assert result["distance"] == 0.0
    assert result["nearest"]["segment"] == 1
    assert result["nearest"]["bearing_to_end"] == 0.0
    assert [segment["id"] for segment in result["segments"]][:3] == [1, 0, 2]
    junction = result["junctions"][0]
    assert (junction["id"], junction["x"], junction["y"], junction["degree"]) == (1, 10.0, 0.0, 3)
    assert [bearing["segment"] for bearing in junction["bearings"]] == [1, 2, 0]
    assert {point["id"] for point in result["endpoints"]} == {0, 2, 3}


def test_terminal_chain_counts_every_segment_back_to_the_junction():
    payload = road_payload()
    payload["nodes"].append({"id": 4, "x": 10, "y": 13})
    payload["segments"].append(
        {"id": 3, "start": 3, "end": 4, "points": [[10, 10], [10, 13]], "length": 3}
    )
    graph = RoadMap(0, payload)

    junction, chain = graph.terminal_chain(4)

    assert junction.id == 1
    assert chain == [3, 2]
    assert sum(graph.segments_by_id[segment].length for segment in chain) == 13


def test_short_terminal_branches_use_a_strict_cutoff_and_the_whole_chain():
    payload = road_payload()
    payload["nodes"][0]["x"] = -2
    payload["segments"][0]["points"][0][0] = -2
    payload["nodes"].append({"id": 4, "x": 10, "y": 13})
    payload["segments"].append(
        {"id": 3, "start": 3, "end": 4, "points": [[10, 10], [10, 13]], "length": 3}
    )
    graph = RoadMap(0, payload)

    branches = graph.short_terminal_branches(12)

    assert [(tip.id, junction.id, chain, length) for tip, junction, chain, length in branches] == [
        (2, 1, [1], 10.0)
    ]


def test_road_trace_stops_at_junctions_and_continues_straight_when_asked(tmp_path):
    write_road(tmp_path)
    roads = RoadBook(tmp_path).map(0)

    stopped = roads.trace(0, 0, heading=0, max_yards=50, stop_at_junction=True)
    assert stopped["found"] is True
    assert stopped["distance"] == 10.0
    assert stopped["stopped"] == "junction"
    assert stopped["junction"]["id"] == 1
    assert stopped["points"] == [[0.0, 0.0], [10.0, 0.0]]
    assert stopped["segments"] == [0]

    continued = roads.trace(0, 0, heading=0, max_yards=50, stop_at_junction=False)
    assert continued["distance"] == 20.0
    assert continued["stopped"] == "end_of_road"
    assert continued["junction"] is None
    assert continued["points"] == [[0.0, 0.0], [10.0, 0.0], [20.0, 0.0]]
    assert continued["segments"] == [0, 1]


def test_road_trace_chooses_outgoing_branch_after_arriving_at_a_junction():
    roads = RoadMap(0, road_payload())
    first = roads.trace(10, 9, heading=-math.pi / 2)
    assert first["stopped"] == "junction"
    assert first["points"][-1] == [10.0, 0.0]

    # Movement can stop just short of the node on the incoming branch.
    eastbound = roads.trace(10, 0.4, heading=-math.pi / 2)
    assert eastbound == {"found": False, "reason": "no_road_in_heading"}

    westbound = roads.trace(10, 0.4, heading=math.pi / 2)
    assert westbound["segments"] == [2]
    assert westbound["points"] == [[10.0, 0.0], [10.0, 10.0]]

    northbound = roads.trace(10, 0.4, heading=0)
    assert northbound["segments"] == [1]
    assert northbound["points"] == [[10.0, 0.0], [20.0, 0.0]]

    southbound = roads.trace(10, 0, heading=math.pi)
    assert southbound["segments"] == [0]

    explicit_branch = roads.trace(10, 0.4, heading=-math.pi / 2, segment=2)
    assert explicit_branch["segments"] == [2]
    assert explicit_branch["points"][-1] == [10.0, 10.0]


def test_road_trace_bounds_distance_and_returns_off_road_result(tmp_path):
    write_road(tmp_path)
    roads = RoadBook(tmp_path).map(0)

    bounded = roads.trace(0, 0, heading=0, max_yards=5, stop_at_junction=True)
    assert bounded["found"] is True
    assert bounded["distance"] == 5.0
    assert bounded["stopped"] == "max_yards"
    assert bounded["points"] == [[0.0, 0.0], [5.0, 0.0]]
    assert roads.trace(0, 0, heading=0, max_yards=5, stop_at_junction=False)["distance"] == 5.0

    missed = roads.trace(500, 500, heading=0)
    assert missed == {"found": False, "reason": "no_nearby_road"}
    assert roads.trace(0, 0, max_yards=0)["found"] is False
    assert roads.trace(0, 0, max_yards=10, heading=math.nan)["reason"] == "invalid_heading"


def test_road_route_crosses_a_junction_and_snaps_endpoints(tmp_path):
    write_road(tmp_path)
    roads = RoadMap(0, road_payload())

    route = roads.route(-5, 0, 25, 0, start_snap=20, goal_snap=20)
    assert route["found"] is True
    assert route["distance"] == 20.0
    assert route["points"] == [[0.0, 0.0], [10.0, 0.0], [20.0, 0.0]]
    assert route["segments"] == [0, 1]
    assert route["start_distance"] == 5.0
    assert route["goal_distance"] == 5.0

    same_run = roads.route(5, 0, 15, 0, start_snap=20, goal_snap=20)
    assert same_run["points"] == [[5.0, 0.0], [10.0, 0.0], [15.0, 0.0]]
    assert same_run["distance"] == 10.0

    branch = roads.route(0, 0, 10, 10, start_snap=20, goal_snap=20)
    assert branch["points"] == [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0]]
    assert branch["segments"] == [0, 2]


def test_road_book_handles_missing_and_malformed_data(tmp_path):
    book = RoadBook(tmp_path)
    assert book.map(0) is None
    assert book.nearby(0, 0, 0)["available"] is False
    assert book.trace(0, 0, 0) == {"found": False, "reason": "no_road_data"}
    assert book.route(0, 0, 0, 1, 1) == {"found": False, "reason": "no_road_data"}

    write_road(tmp_path, payload={"version": 999, "map": 0})
    assert RoadBook(tmp_path).map(0) is None


def test_disconnected_road_route_reports_no_connection():
    payload = road_payload()
    payload["nodes"] += [
        {"id": 4, "x": 100, "y": 100},
        {"id": 5, "x": 110, "y": 100},
    ]
    payload["segments"].append(
        {"id": 3, "start": 4, "end": 5, "points": [[100, 100], [110, 100]], "length": 10}
    )
    payload["tiles"]["31_31"].append(3)
    roads = RoadMap(0, payload)
    assert roads.route(0, 0, 100, 100, start_snap=20, goal_snap=20) == {
        "found": False,
        "reason": "no_road_connection",
    }


def test_same_heading_continues_around_a_hairpin_and_stays_at_a_dead_end():
    graph = RoadMap(
        0,
        {
            "version": 1,
            "map": 0,
            "nodes": [{"id": 0, "x": 0, "y": 0}, {"id": 1, "x": 2, "y": 20}],
            "segments": [
                {
                    "id": 0,
                    "start": 0,
                    "end": 1,
                    "points": [[0, 0], [8, 0], [8, 8], [2, 8], [2, 20]],
                    "length": 34,
                }
            ],
            "tiles": {"32_32": [0], "32_31": [0], "31_31": [0]},
        },
    )
    first = graph.trace(0, 0, 0, max_yards=21, with_continuation=True)
    assert first["points"][-1] == [3, 8]
    resumed = graph.trace(3, 8, 0, continuation=first["continuation"], with_continuation=True)
    assert resumed["points"] == [[3, 8], [2, 8], [2, 20]]
    assert resumed["stopped"] == "end_of_road"

    same_heading = graph.trace(2, 20, 0, continuation=resumed["continuation"])
    assert same_heading["stopped"] == "end_of_road"
    assert same_heading["distance"] == 0
    reverse = graph.trace(2, 20, -math.pi / 2, continuation=resumed["continuation"])
    assert reverse["points"][-1] == [0, 0]


def test_road_fork_prefers_progress_past_the_first_bend():
    payload = road_payload()
    payload["nodes"][3].update(x=25, y=7)
    payload["segments"][1].update(points=[[10, 0], [11, 0], [12, 6], [20, 0]])
    payload["segments"][2].update(points=[[10, 0], [13, 6], [25, 7]])
    roads = RoadMap(0, payload)
    result = roads.trace(0, 0, 0, stop_at_junction=False)
    assert result["segments"] == [0, 2]
    assert result["points"][-1] == [25, 7]


def test_routing_graph_contracts_bends_but_keeps_junctions_and_observed_ids(tmp_path):
    payload = road_payload()
    payload["nodes"].append({"id": 4, "x": 15, "y": 15})
    payload["segments"].append(
        {"id": 3, "start": 3, "end": 4, "points": [[10, 10], [15, 15]], "length": math.sqrt(50)}
    )
    payload["tiles"]["31_31"].append(3)
    write_road(tmp_path, payload=payload)
    book = RoadBook(tmp_path)
    observed = book.map(0)
    routing = book.routing_map(0)

    assert set(routing.nodes) == {0, 1, 2, 4}
    assert routing.nodes[1].degree == observed.nodes[1].degree == 3
    assert set(observed.segments_by_id) == {0, 1, 2, 3}
    result = routing.route(20, 0, 15, 15, start_snap=2, goal_snap=2)
    assert result["points"] == [[20, 0], [10, 0], [10, 10], [15, 15]]
    result = book.trace(0, 10, 9, math.pi / 2, segment=2)
    assert result["points"] == [[10, 9], [10, 10], [15, 15]]
    assert result["segments"] == [2, 3]
    short = book.trace(0, 13, 13, -3 * math.pi / 4, segment=3, max_yards=2)
    assert short["segments"] == [3]

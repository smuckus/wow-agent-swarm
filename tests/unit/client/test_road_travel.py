import asyncio
import gzip
import json
import math
from pathlib import Path

from wowswarm.client import packets
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import Position
from wowswarm.config import ServerSettings
from wowswarm.navigation import Path as NavPath
from wowswarm.player import PlayerAPI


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


def write_road(root: Path) -> None:
    path = root / "mangosd/extracted-data/roads/000.roads.json.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as file:
        json.dump(road_payload(), file)


class RecordingConnection:
    def __init__(self) -> None:
        self.sent: list[int] = []

    def send(self, opcode: int, body: bytes = b"") -> None:
        self.sent.append(opcode)

    async def drain(self) -> None:
        await asyncio.sleep(0)


class FakeNavigator:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[float, float, float], tuple[float, float, float]]] = []
        self.unavailable: set[tuple[float, float]] = set()
        self.partial_end: tuple[tuple[float, float], tuple[float, float]] | None = None

    async def apath(self, map_id, start, end):
        del map_id
        start = tuple(start)
        end = tuple(end)
        self.calls.append((start, end))
        target = (round(end[0], 2), round(end[1], 2))
        if target in self.unavailable:
            return NavPath("no_path", points=[], length=0.0, reason="test no path")
        if self.partial_end is not None and target == self.partial_end[0]:
            destination = (*self.partial_end[1], start[2])
            return NavPath(
                "partial",
                points=[start, destination],
                length=math.dist(start, destination),
            )
        return NavPath("complete", points=[start, end], length=math.dist(start, end))

    async def aheight(self, *args, **kwargs):
        del args, kwargs
        return None


def make_client(tmp_path: Path, position=(0.0, 0.0, 0.0)) -> HeadlessClient:
    write_road(tmp_path)
    client = HeadlessClient(
        ServerSettings(data_dir=str(tmp_path), navigation_url=None), "test", "test"
    )
    client.guid = 1
    client.map_id = 0
    client.position = Position(*position)
    client.run_speed = 1000.0
    client.conn = RecordingConnection()
    client.navigator = FakeNavigator()
    return client


def test_nearby_roads_and_player_snapshot_expose_road_geometry(tmp_path):
    client = make_client(tmp_path, (15, 0, 0))
    player = PlayerAPI(client)

    roads = player.nearby_roads(20)
    assert roads["available"] is True
    assert roads["on_road"] is True
    assert roads["nearest"]["segment"] == 1
    assert roads["junctions"][0]["id"] == 1
    assert player.snapshot(radius=20)["roads"] == roads
    visible = player.travel_graph(mode="road")["connections"]
    assert {"road:segment:0:1", "road:segment:0:2"} <= {connection["id"] for connection in visible}
    segment = next(row for row in visible if row["id"] == "road:segment:0:1")
    assert segment["sources"] == ["road_visibility"]
    assert segment["directionality"] == "bidirectional"
    assert segment["known_endpoints"] == {"source": "position", "destination": "position"}
    assert len(segment["evidence"]) == 1
    assert segment["recency"]["observation_count"] == 1
    client.nearby_roads(20)
    client.travel_graph()
    repeated = client.travel_connection("road:segment:0:1")
    assert len(repeated["evidence"]) == 1
    assert repeated["recency"]["observation_count"] == 1
    assert client.nearby_roads(0)["reason"] == "invalid_radius"
    assert client.nearby_roads(math.nan)["reason"] == "invalid_radius"


def test_follow_road_stops_at_junctions_and_journals_the_outcome(tmp_path):
    async def scenario():
        client = make_client(tmp_path)
        player = PlayerAPI(client)

        result = await player.follow_road(0, max_yards=50, stop_at_junction=True)
        assert result["result"] == "arrived"
        assert result["stopped"] == "junction"
        assert result["junction"]["id"] == 1
        assert result["road_distance"] == 10.0
        assert result["segments"] == [0]
        assert (client.position.x, client.position.y) == (10.0, 0.0)
        kinds = [event["kind"] for event in player.events()]
        assert kinds == [
            "road_started",
            "move_started",
            "move_finished",
            "road_finished",
            "travel_connection_verified",
        ]
        learned = [
            row
            for row in client.travel_graph(mode="road")["connections"]
            if "road_following" in row["sources"]
        ]
        assert len(learned) == 1
        assert learned[0]["status"] == "verified"
        assert learned[0]["directionality"] == "bidirectional"
        assert learned[0]["known_endpoints"] == {
            "source": "position",
            "destination": "position",
        }
        assert learned[0]["schedules"]["length_yards"] == 10.0
        assert learned[0]["outcomes"][-1]["result"] == "arrived"
        assert packets.MSG_MOVE_START_FORWARD in client.conn.sent
        assert client.conn.sent[-1] == packets.MSG_MOVE_STOP

        client.position = Position(0, 0, 0)
        continued = await player.follow_road(0, max_yards=50, stop_at_junction=False)
        assert continued["result"] == "arrived"
        assert continued["stopped"] == "end_of_road"
        assert continued["road_distance"] == 20.0
        assert continued["segments"] == [0, 1]
        assert client.position.x == 20.0

    asyncio.run(scenario())


def test_follow_road_bounds_distance_and_reports_missing_roads(tmp_path):
    async def scenario():
        client = make_client(tmp_path)

        bounded = await client.follow_road(0, max_yards=5)
        assert bounded["result"] == "partial"
        assert bounded["stopped"] == "max_yards"
        assert bounded["road_distance"] == 5.0
        assert client.position.x == 5.0

        client.position = Position(500, 500, 0)
        missed = await client.follow_road(0)
        assert missed["result"] == "no_road"
        assert missed["reason"] == "no_nearby_road"
        assert client.journal.query(["road_failed"])[-1]["reason"] == "no_nearby_road"

    asyncio.run(scenario())


def test_travel_road_to_follows_prebaked_segments_to_the_goal(tmp_path):
    async def scenario():
        client = make_client(tmp_path, (-5, 0, 0))
        player = PlayerAPI(client)

        result = await player.travel_road_to(25, 0, 0)

        assert result["result"] == "arrived"
        assert result["road_distance"] == 20.0
        assert result["road_segments"] == 2
        assert result["start_distance"] == 5.0
        assert result["goal_distance"] == 5.0
        assert result["entry"] == [0.0, 0.0]
        assert result["exit"] == [20.0, 0.0]
        assert result["distance_to_goal"] == 0.0
        assert client.position.x == 25.0
        kinds = [event["kind"] for event in client.journal.query()]
        assert kinds[0] == "road_started"
        assert "road_finished" in kinds and kinds[-1] == "travel_connection_verified"
        assert "move_finished" in kinds
        route = client.travel_graph(mode="road")["connections"]
        assert any(
            row["status"] == "verified" and row["schedules"]["length_yards"] == 20.0
            for row in route
        )

    asyncio.run(scenario())


def test_travel_road_to_walks_offroad_onto_the_road_and_back_to_the_goal(tmp_path):
    async def scenario():
        client = make_client(tmp_path, (-180, 0, 0))
        navigator = client.navigator
        assert isinstance(navigator, FakeNavigator)

        result = await client.travel_road_to(135, 0, 0)

        assert result["result"] == "arrived"
        assert result["road_distance"] == 20.0
        assert result["start_distance"] == 180.0
        assert result["goal_distance"] == 115.0
        assert result["entry"] == [0.0, 0.0]
        assert result["exit"] == [20.0, 0.0]
        assert (client.position.x, client.position.y) == (135.0, 0.0)
        targets = [(round(end[0], 2), round(end[1], 2)) for _start, end in navigator.calls]
        assert targets == [(0.0, 0.0), (20.0, 0.0), (135.0, 0.0)]

    asyncio.run(scenario())


def test_travel_road_to_can_stop_at_a_budget_and_accept_a_near_arrival(tmp_path):
    async def scenario():
        client = make_client(tmp_path, (-5, 0, 0))
        limited = await client.travel_road_to(25, 0, 0, max_yards=10)
        assert limited["result"] == "partial"
        assert limited["stopped"] == "max_yards"
        assert limited["planned_path_yards"] == 30.0
        assert limited["remaining_yards"] == 20.0
        assert limited["exit"] == [20.0, 0.0]
        assert client.position.x == 5.0

        near = make_client(tmp_path, (-5, 0, 0))
        assert isinstance(near.navigator, FakeNavigator)
        near.navigator.partial_end = ((25.0, 0.0), (24.0, 0.0))
        arrived = await near.travel_road_to(25, 0, 0)
        assert arrived["result"] == "arrived"
        assert arrived["arrived_near"] is True
        assert arrived["distance_to_goal"] == 1.0
        assert near.position.x == 24.0

        far = make_client(tmp_path, (-5, 0, 0))
        assert isinstance(far.navigator, FakeNavigator)
        far.navigator.partial_end = ((25.0, 0.0), (15.0, 0.0))
        partial = await far.travel_road_to(25, 0, 0)
        assert partial["result"] == "partial"
        assert partial["distance_to_goal"] == 10.0
        assert far.position.x == 15.0

    asyncio.run(scenario())


def test_travel_road_to_skips_an_unreachable_intermediate_waypoint(tmp_path):
    async def scenario():
        client = make_client(tmp_path, (-5, 0, 0))
        navigator = client.navigator
        assert isinstance(navigator, FakeNavigator)
        navigator.unavailable.add((0.0, 0.0))

        result = await client.travel_road_to(25, 0, 0)

        assert result["result"] == "arrived"
        targets = [(round(end[0], 2), round(end[1], 2)) for _start, end in navigator.calls]
        assert (0.0, 0.0) in targets
        assert (20.0, 0.0) in targets
        assert client.position.x == 25.0

    asyncio.run(scenario())


def test_road_travel_validates_inputs_and_requires_navigation(tmp_path):
    async def scenario():
        client = make_client(tmp_path)
        client.navigator = None
        assert (await client.travel_road_to(25, 0, 0))["reason"] == (
            "no navigation service configured"
        )
        assert (await client.follow_road())["reason"] == "no navigation service configured"

        client.navigator = FakeNavigator()
        assert (await client.travel_road_to(math.nan, 0, 0))["reason"] == "invalid_destination"
        assert (await client.travel_road_to(25, 0, math.inf))["reason"] == "invalid_destination"
        assert (await client.follow_road(max_yards=0))["reason"] == "invalid_max_yards"
        assert (await client.follow_road(heading=math.inf))["reason"] == "invalid_heading"

    asyncio.run(scenario())


def test_client_reuses_the_road_direction_across_bounded_calls(tmp_path):
    async def scenario():
        client = make_client(tmp_path)
        first = await client.follow_road(0, max_yards=10)
        assert first["stopped"] == "max_yards"
        assert client.position.x == 10
        next_leg = await client.follow_road(0, max_yards=10)
        assert next_leg["road_distance"] == 10
        assert client.position.x == 20
        same_heading = await client.follow_road(0)
        assert same_heading["stopped"] == "end_of_road"
        assert same_heading["road_distance"] == 0
        assert client.position.x == 20
        reversed_leg = await client.follow_road(math.pi, max_yards=5)
        assert reversed_leg["road_distance"] == 5
        assert client.position.x == 15

    asyncio.run(scenario())


def test_partial_mesh_stops_at_verified_prefix_and_cannot_reverse_into_a_loop(tmp_path):
    async def scenario():
        client = make_client(tmp_path)
        # A partial final path reports a reachable endpoint in the wrong direction.
        client.navigator.partial_end = ((20.0, 0.0), (0.0, 0.0))
        result = await client.follow_road(0, max_yards=10)
        assert result["road_distance"] == 10
        blocked = await client.follow_road(0, max_yards=10, stop_at_junction=False)
        assert blocked["road_distance"] == 0
        assert blocked["planned_road_distance"] == 10
        assert blocked["stopped"] == "road_blocked"
        assert blocked["result"] == "no_path"
        assert client.position.x == 10
        calls = len(client.navigator.calls)
        again = await client.follow_road(0, max_yards=10)
        assert again["reason"] == "road_blocked"
        assert len(client.navigator.calls) == calls
        assert client.position.x == 10
        reverse = await client.follow_road(math.pi, max_yards=5)
        assert reverse["road_distance"] == 5
        assert client.position.x == 5

    asyncio.run(scenario())

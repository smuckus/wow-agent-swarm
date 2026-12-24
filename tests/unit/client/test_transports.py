import asyncio
import math
import struct
import time
from types import SimpleNamespace

import pytest
import wow_world_messages.vanilla as wm

from wowswarm.client import packets, transports
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import GAMEOBJECT_TYPE_ID, F, Position, WorldObject
from wowswarm.client.transports import (
    TaxiPathNode,
    _catmull_eval,
    build_elevator_schedule,
    build_transport_schedule,
    load_elevator_schedule,
    load_taxi_path_nodes,
    load_transport_animations,
    load_transport_schedule,
    read_taxi_path_nodes,
    read_transport_animations,
)
from wowswarm.config import ServerSettings
from wowswarm.player import PlayerAPI

TRANSPORT_ENTRY = 176231
TRANSPORT_GUID = 0x800000000002B067


def pack_path_nodes(rows):
    fields = 9
    body = b"".join(struct.pack("<IIIIfffII", *row) for row in rows)
    return struct.pack("<4s4I", b"WDBC", len(rows), fields, fields * 4, 0) + body


def write_transport_dbc(root):
    dbc = root / "mangosd/extracted-data/5875/dbc"
    dbc.mkdir(parents=True, exist_ok=True)
    rows = []
    route = [
        (0, 0, 0.0, 0.0, 0.0, 0, 0),
        (1, 0, 10.0, 0.0, 0.0, 0, 0),
        (2, 0, 20.0, 0.0, 0.0, 0, 0),
        (3, 0, 30.0, 0.0, 0.0, 2, 60),
        (4, 0, 40.0, 0.0, 0.0, 0, 0),
        (5, 0, 50.0, 0.0, 0.0, 0, 0),
        (6, 0, 60.0, 0.0, 0.0, 0, 0),
        (7, 1, 100.0, 0.0, 0.0, 0, 0),
        (8, 1, 110.0, 0.0, 0.0, 0, 0),
        (9, 1, 120.0, 0.0, 0.0, 0, 0),
        (10, 1, 130.0, 0.0, 0.0, 2, 60),
        (11, 1, 140.0, 0.0, 0.0, 0, 0),
        (12, 1, 150.0, 0.0, 0.0, 0, 0),
        (13, 1, 160.0, 0.0, 0.0, 0, 0),
    ]
    for index, map_id, x, y, z, action, delay in route:
        rows.append((9000 + index, 900, index, map_id, x, y, z, action, delay))
    path = dbc / "TaxiPathNode.dbc"
    path.write_bytes(pack_path_nodes(rows))
    return dbc


def float_bits(value):
    return struct.unpack("<I", struct.pack("<f", value))[0]


def pack_transport_animations(rows):
    fields = 7
    packed = b"".join(
        struct.pack(
            "<7I",
            index,
            entry,
            time_ms,
            float_bits(x),
            float_bits(y),
            float_bits(z),
            162,
        )
        for index, (entry, time_ms, x, y, z) in enumerate(rows)
    )
    return struct.pack("<4s4I", b"WDBC", len(rows), fields, fields * 4, 0) + packed


def write_transport_animation_dbc(root):
    dbc = root / "mangosd/extracted-data/5875/dbc"
    dbc.mkdir(parents=True, exist_ok=True)
    rows = [
        (905, 0, 0.0, 0.0, 0.0),
        (905, 1000, 0.0, 0.0, 0.0),
        (905, 5000, 100.0, 0.0, 0.0),
        (905, 7000, 100.0, 0.0, 0.0),
        (905, 11000, 0.0, 0.0, 0.0),
        (905, 15000, 0.0, 0.0, 0.0),
    ]
    path = dbc / "TransportAnimation.dbc"
    path.write_bytes(pack_transport_animations(rows))
    return path


def transport_client(tmp_path):
    write_transport_dbc(tmp_path)
    client = HeadlessClient(ServerSettings(data_dir=str(tmp_path)), "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(0, 0, 0)
    sent = []

    class Connection:
        def send(self, opcode, body=b""):
            sent.append((opcode, body))

        async def drain(self):
            pass

    client.conn = Connection()
    client.sent = sent
    return client


def add_transport(client, *, guid=TRANSPORT_GUID, entry=900, phase_ms=0.0):
    obj = WorldObject(
        guid,
        "gameobject",
        {
            F.OBJECT_ENTRY: entry,
            GAMEOBJECT_TYPE_ID: 15,
        },
        position=Position(0, 0, 0),
        transport_progress_ms=int(phase_ms),
        transport_progress_at=time.monotonic(),
    )
    client.objects.objects[guid] = obj
    client._gameobject_info[entry] = {
        "type": 15,
        "raw_data": [900, 10, 5],
    }
    return obj


def test_taxi_path_node_catalog_builds_stops_and_map_legs(tmp_path):
    dbc = write_transport_dbc(tmp_path)
    catalog = read_taxi_path_nodes(dbc / "TaxiPathNode.dbc")
    assert set(catalog) == {900}
    nodes = catalog[900]
    assert len(nodes) == 14
    assert [node.node_index for node in nodes] == list(range(14))
    assert nodes[3].action_flag == 2 and nodes[3].delay == 60
    assert load_taxi_path_nodes(str(tmp_path)) == catalog

    schedule = build_transport_schedule(900, 900, 10.0, 5.0, nodes)
    assert schedule is not None
    assert schedule.period_ms > 60_000
    assert [(stop.map_id, stop.node_index) for stop in schedule.stops] == [(0, 3), (1, 10)]
    assert all(stop.depart_ms - stop.arrive_ms == 60_000 for stop in schedule.stops)

    stopped = schedule.state_at_phase(schedule.stops[0].arrive_ms + 1000)
    assert stopped is not None and stopped.stopped
    assert (stopped.map_id, stopped.x, stopped.y, stopped.z) == (0, 30.0, 0.0, 0.0)
    second_stop = schedule.state_at_phase(schedule.stops[1].arrive_ms + 1000)
    assert second_stop is not None and second_stop.map_id == 1
    assert (second_stop.x, second_stop.y, second_stop.z) == (130.0, 0.0, 0.0)
    next_stop = schedule.next_stop(schedule.stops[0].depart_ms + 1)
    assert next_stop is not None and next_stop["map_id"] == 1
    assert next_stop["wait_ms"] > 0


def test_transport_animation_catalog_builds_rotated_periodic_tram(tmp_path):
    path = write_transport_animation_dbc(tmp_path)
    catalog = read_transport_animations(path)
    assert set(catalog) == {905}
    assert [node.time_ms for node in catalog[905]] == [0, 1000, 5000, 7000, 11000, 15000]
    assert load_transport_animations(str(tmp_path)) == catalog

    origin = (10.0, 20.0, 30.0)
    orientation = math.pi / 2.0
    rotation = (0.0, 0.0, math.sqrt(0.5), math.sqrt(0.5))
    schedule = build_elevator_schedule(905, 369, origin, orientation, rotation, catalog[905])
    assert schedule is not None and schedule.period_ms == 15000
    loaded = load_elevator_schedule(905, 369, origin, orientation, rotation, str(tmp_path))
    assert loaded is not None and loaded.period_ms == schedule.period_ms
    assert [(row.node_index, row.arrive_ms, row.depart_ms) for row in schedule.stops] == [
        (2, 5000, 7000),
        (0, 11000, 16000),
    ]
    assert schedule.stops[1].y == pytest.approx(20.0)
    assert schedule.stops[0].y == pytest.approx(120.0)

    docked = schedule.state_at_phase(14000)
    assert docked is not None and docked.stopped
    assert (docked.x, docked.y, docked.z) == pytest.approx(origin)
    halfway = schedule.state_at_phase(3000)
    assert halfway is not None and not halfway.stopped
    assert (halfway.x, halfway.y, halfway.z) == pytest.approx((10.0, 70.0, 30.0))
    far = schedule.state_at_phase(6000)
    assert far is not None and far.stopped
    assert (far.x, far.y, far.z) == pytest.approx((10.0, 120.0, 30.0))

    approaching = schedule.next_stop(1500)
    assert approaching is not None
    assert approaching["docked"] is False and approaching["wait_ms"] == 3500
    waiting_far = schedule.next_stop(6000)
    assert waiting_far is not None
    assert waiting_far["docked"] is True and waiting_far["remaining_ms"] == 1000
    waiting_origin = schedule.next_stop(14000)
    assert waiting_origin is not None
    assert waiting_origin["docked"] is True and waiting_origin["remaining_ms"] == 2000


def test_observe_and_board_elevator_transport_from_animation_progress(tmp_path):
    write_transport_dbc(tmp_path)
    write_transport_animation_dbc(tmp_path)
    client = transport_client(tmp_path)
    client.map_id = 369
    rotation = (0.0, 0.0, math.sqrt(0.5), math.sqrt(0.5))
    fields = {
        F.OBJECT_ENTRY: 905,
        GAMEOBJECT_TYPE_ID: 11,
        int(F.GAME_OBJECT_ROTATION) + 2: float_bits(rotation[2]),
        int(F.GAME_OBJECT_ROTATION) + 3: float_bits(rotation[3]),
    }
    obj = WorldObject(
        0x6000000000000001,
        "gameobject",
        fields,
        position=Position(10.0, 20.0, 30.0, math.pi / 2.0),
        transport_progress_ms=0,
        transport_progress_at=time.monotonic(),
    )
    client.objects.objects[obj.guid] = obj
    client._gameobject_info[905] = {"type": 11, "raw_data": []}
    client.position = Position(10.0, 20.0, 17.8, 0.0)

    async def scenario():
        observed = await client.observe_transports()
        assert len(observed) == 1
        row = observed[0]
        assert row["entry"] == 905 and row["map_id"] == 369
        assert row["stopped"] is True
        assert row["next_stop"]["remaining_ms"] > 0
        assert client.journal.query(["transport_observed"])[-1]["source"] == "gameobject_update"

        deck = await client.transport_point(obj.guid, 0.0, 0.0, -12.2)
        assert deck is not None
        assert deck["position"] == {"x": 10.0, "y": 20.0, "z": 17.8}
        boarded = await client.board_transport(obj.guid)
        assert boarded["result"] == "boarded"
        assert boarded["local_position"]["z"] == pytest.approx(-12.2)
        opcode, body = client.sent[-1]
        assert opcode == packets.MSG_MOVE_HEARTBEAT
        movement = packets.MovementInfo.unpack(body)
        assert movement.flags & packets.MOVEFLAG_ONTRANSPORT
        assert movement.transport_guid == obj.guid
        assert movement.transport_z == pytest.approx(-12.2)

    asyncio.run(scenario())


def test_moving_schedule_interpolates_the_current_spline_segment():
    coordinates = [
        (0.0, 0.0, 0.0),
        (50.0, 10.0, 0.0),
        (100.0, 40.0, 0.0),
        (150.0, 30.0, 0.0),
        (200.0, 70.0, 0.0),
        (250.0, 20.0, 0.0),
        (300.0, 50.0, 0.0),
        (350.0, 0.0, 0.0),
    ]
    nodes = tuple(
        TaxiPathNode(
            9000 + index,
            900,
            index,
            0,
            x,
            y,
            z,
            2 if index == 4 else 0,
            60 if index == 4 else 0,
        )
        for index, (x, y, z) in enumerate(coordinates)
    )
    schedule = build_transport_schedule(900, 900, 20.0, 5.0, nodes)
    assert schedule is not None
    frame_index = next(
        index for index, frame in enumerate(schedule.frames) if frame.node_index == 5
    )
    frame = schedule.frames[frame_index]
    next_frame = schedule.frames[frame_index + 1]
    assert frame.span is not None and frame.next_arrive_ms > frame.depart_ms
    phase = (frame.depart_ms + frame.next_arrive_ms) / 2

    state = schedule.state_at_phase(phase)
    assert state is not None and state.node_index == frame.node_index
    distance = frame.span.start_dist + frame.span.distance(
        phase - frame.span.start_ms, schedule.speed, schedule.accel
    )
    segment_length = next_frame.spline_len - frame.spline_len
    fraction = (distance - frame.spline_len) / segment_length
    expected = _catmull_eval(frame.leg_points, frame.spline_index, fraction)
    assert (state.x, state.y, state.z) == pytest.approx(expected, abs=0.01)

    old_elapsed = phase - frame.depart_ms
    old_distance = frame.span.start_dist + frame.span.distance(
        old_elapsed, schedule.speed, schedule.accel
    )
    old_fraction = max(0.0, min(1.0, old_distance / frame.leg_length))
    old_expected = _catmull_eval(frame.leg_points, frame.spline_index, old_fraction)
    assert math.dist(expected, old_expected) > 1.0


def test_movement_info_round_trips_full_transport_guid_and_local_offset():
    info = packets.MovementInfo(
        1.0,
        2.0,
        3.0,
        0.5,
        1234,
        packets.MOVEFLAG_ONTRANSPORT,
        7,
        b"",
        TRANSPORT_GUID,
        4.0,
        5.0,
        6.0,
        1.5,
    )
    body = info.pack()
    assert struct.unpack_from("<Q", body, 24)[0] == TRANSPORT_GUID
    assert struct.unpack_from("<I", body, 48)[0] == 7
    assert packets.MovementInfo.unpack(body) == info


def test_observe_transports_reports_schedule_and_journals_discovery(tmp_path):
    async def scenario():
        client = transport_client(tmp_path)
        obj = add_transport(client, phase_ms=0)
        schedule = load_transport_schedule(900, 900, 10.0, 5.0, str(tmp_path))
        assert schedule is not None
        obj.transport_progress_ms = int(schedule.stops[0].arrive_ms + 1000)
        obj.transport_progress_at = time.monotonic()

        observed = await client.observe_transports()
        assert len(observed) == 1
        row = observed[0]
        assert row["entry"] == 900 and row["map_id"] == 0
        assert row["stopped"] is True
        assert row["period_ms"] == schedule.period_ms
        assert row["position"] == {"x": 30.0, "y": 0.0, "z": 0.0}
        assert client.cached_transports() == observed
        event = client.journal.query(["transport_observed"])[-1]
        assert event["entry"] == 900 and event["source"] == "gameobject_update"

    asyncio.run(scenario())


def test_transport_point_converts_local_deck_coordinates(tmp_path):
    async def scenario():
        client = transport_client(tmp_path)
        obj = add_transport(client)
        schedule = load_transport_schedule(900, 900, 10.0, 5.0, str(tmp_path))
        assert schedule is not None
        stop = schedule.stops[0]
        obj.transport_progress_ms = int(stop.arrive_ms + 1000)
        obj.transport_progress_at = time.monotonic()

        point = await client.transport_point(TRANSPORT_GUID, 2.0, -3.0, 4.0, 0.5)
        assert point is not None
        assert point["transport"] == "0x800000000002B067"
        assert point["stopped"] is True
        cos_o = math.cos(stop.orientation)
        sin_o = math.sin(stop.orientation)
        assert point["position"]["x"] == pytest.approx(
            stop.x + 2.0 * cos_o - (-3.0) * sin_o, abs=0.01
        )
        assert point["position"]["y"] == pytest.approx(
            stop.y + (-3.0) * cos_o + 2.0 * sin_o, abs=0.01
        )
        assert point["position"]["z"] == pytest.approx(stop.z + 4.0, abs=0.01)

    asyncio.run(scenario())


def test_snapshot_captures_character_and_transport_at_the_same_instant(tmp_path, monkeypatch):
    async def scenario():
        client = transport_client(tmp_path)
        schedule = load_transport_schedule(900, 900, 10.0, 5.0, str(tmp_path))
        assert schedule is not None
        stop = schedule.stops[0]
        client.objects.objects[client.guid] = WorldObject(
            client.guid,
            "player",
            {F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        )
        client.map_id = 1
        client._transport = {
            "guid": TRANSPORT_GUID,
            "entry": 900,
            "name": "Test ferry",
            "schedule": schedule,
            "phase_ms": float(stop.depart_ms + 5000),
            "phase_at": time.monotonic(),
            "local": (0.0, 0.0, 0.0, 0.0),
            "map_id": 1,
            "last_stopped": False,
            "last_stop_node": stop.node_index,
        }

        cached_transports = client.cached_transports

        def slow_cached_transports():
            time.sleep(0.15)
            return cached_transports()

        monkeypatch.setattr(client, "cached_transports", slow_cached_transports)
        snapshot = PlayerAPI(client).snapshot()

        assert snapshot["character"] is not None
        assert snapshot["transport"] is not None
        assert snapshot["character"]["position"]["x"] == pytest.approx(
            snapshot["transport"]["position"]["x"], abs=0.02
        )
        assert snapshot["character"]["position"]["y"] == pytest.approx(
            snapshot["transport"]["position"]["y"], abs=0.02
        )
        assert snapshot["character"]["position"]["z"] == pytest.approx(
            snapshot["transport"]["position"]["z"], abs=0.02
        )

    asyncio.run(scenario())


def test_board_and_leave_transport_preserve_position_and_wire_transport_data(tmp_path):
    async def scenario():
        client = transport_client(tmp_path)
        obj = add_transport(client)
        schedule = load_transport_schedule(900, 900, 10.0, 5.0, str(tmp_path))
        assert schedule is not None
        stop = schedule.stops[0]
        obj.transport_progress_ms = int(stop.arrive_ms + 1000)
        obj.transport_progress_at = time.monotonic()
        client.position = Position(stop.x + 3.0, stop.y + 4.0, stop.z + 2.0, 1.0)

        boarded = await client.board_transport(TRANSPORT_GUID)
        assert boarded["result"] == "boarded"
        assert client._transport is not None
        assert client.transport_ride_summary()["stopped"] is True
        opcode, body = client.sent[-1]
        assert opcode == packets.MSG_MOVE_HEARTBEAT
        movement = packets.MovementInfo.unpack(body)
        assert movement.flags & packets.MOVEFLAG_ONTRANSPORT
        assert movement.transport_guid == TRANSPORT_GUID
        cos_o = math.cos(stop.orientation)
        sin_o = math.sin(stop.orientation)
        assert (
            stop.x + movement.transport_x * cos_o - movement.transport_y * sin_o
        ) == pytest.approx(stop.x + 3.0)
        assert (
            stop.y + movement.transport_y * cos_o + movement.transport_x * sin_o
        ) == pytest.approx(stop.y + 4.0)
        assert stop.z + movement.transport_z == pytest.approx(stop.z + 2.0)
        assert client.position.x == pytest.approx(stop.x + 3.0)
        assert client.position.y == pytest.approx(stop.y + 4.0)
        assert client.position.z == pytest.approx(stop.z + 2.0)
        assert client.journal.query(["transport_boarded"])[-1]["transport"] == (
            "0x800000000002B067"
        )

        sent = len(client.sent)
        movement_result = await client.move_to(stop.x + 90.0, stop.y, stop.z)
        assert movement_result["reason"] == "on_transport"
        assert len(client.sent) == sent

        left = await client.leave_transport()
        assert left["result"] == "left"
        assert client._transport is None
        opcode, body = client.sent[-1]
        movement = packets.MovementInfo.unpack(body)
        assert opcode == packets.MSG_MOVE_HEARTBEAT
        assert not movement.flags & packets.MOVEFLAG_ONTRANSPORT
        assert movement.x == pytest.approx(stop.x + 3.0)
        assert movement.y == pytest.approx(stop.y + 4.0)
        assert movement.z == pytest.approx(stop.z + 2.0)
        assert client.journal.query(["transport_left"])[-1]["entry"] == 900

    asyncio.run(scenario())


def test_transport_ride_heartbeats_report_deck_offset(tmp_path, monkeypatch):
    async def scenario():
        client = transport_client(tmp_path)
        schedule = load_transport_schedule(900, 900, 10.0, 5.0, str(tmp_path))
        assert schedule is not None
        stop = schedule.stops[0]
        client.position = Position(stop.x + 3.0, stop.y + 4.0, stop.z + 2.0, 1.0)
        client._transport = {
            "guid": TRANSPORT_GUID,
            "entry": 900,
            "name": "Test ferry",
            "schedule": schedule,
            "phase_ms": float(stop.arrive_ms + 1000),
            "phase_at": time.monotonic(),
            "local": (3.0, 4.0, 2.0, 1.0),
            "map_id": 0,
            "last_stopped": True,
            "last_stop_node": stop.node_index,
        }
        monkeypatch.setattr(transports, "TRANSPORT_POLL_INTERVAL_S", 0.01)
        monkeypatch.setattr(transports, "TRANSPORT_HEARTBEAT_INTERVAL_S", 0.02)
        client._transport_task = asyncio.create_task(client._transport_loop())
        task = client._transport_task
        await asyncio.sleep(0.08)
        client._stop_transport_task()
        await asyncio.gather(task, return_exceptions=True)

        beats = [
            packets.MovementInfo.unpack(body)
            for opcode, body in client.sent
            if opcode == packets.MSG_MOVE_HEARTBEAT
        ]
        assert beats
        for movement in beats:
            assert movement.flags & packets.MOVEFLAG_ONTRANSPORT
            assert movement.transport_guid == TRANSPORT_GUID
            assert (movement.transport_x, movement.transport_y, movement.transport_z) == (
                pytest.approx(3.0),
                pytest.approx(4.0),
                pytest.approx(2.0),
            )
            assert movement.transport_orientation == pytest.approx(1.0)

    asyncio.run(scenario())


def test_board_transport_rejects_moving_and_distant_transports(tmp_path):
    async def scenario():
        client = transport_client(tmp_path)
        obj = add_transport(client)
        schedule = load_transport_schedule(900, 900, 10.0, 5.0, str(tmp_path))
        assert schedule is not None
        moving = schedule.stops[0].depart_ms + 100
        obj.transport_progress_ms = int(moving)
        obj.transport_progress_at = time.monotonic()
        result = await client.board_transport(TRANSPORT_GUID)
        assert result["result"] == "failed" and result["reason"] == "transport_moving"

        obj.transport_progress_ms = int(schedule.stops[0].arrive_ms + 1000)
        obj.transport_progress_at = time.monotonic()
        client.position = Position(500.0, 500.0, 50.0)
        result = await client.board_transport(TRANSPORT_GUID)
        assert result["result"] == "failed" and result["reason"] == "transport_out_of_range"

    asyncio.run(scenario())


def test_transport_map_change_is_journaled_when_new_world_arrives(tmp_path):
    client = transport_client(tmp_path)
    schedule = load_transport_schedule(900, 900, 10.0, 5.0, str(tmp_path))
    assert schedule is not None
    stop = schedule.stops[1]
    client._transport = {
        "guid": TRANSPORT_GUID,
        "entry": TRANSPORT_ENTRY,
        "name": "Proudmore's Treasure",
        "schedule": schedule,
        "phase_ms": float(stop.arrive_ms + 1000),
        "phase_at": time.monotonic(),
        "local": (0.0, 0.0, 0.0, 0.0),
        "map_id": 0,
    }
    client._on_SMSG_NEW_WORLD(
        SimpleNamespace(
            map=SimpleNamespace(value=1),
            # Transport passengers receive their local deck offset in this packet.
            position=SimpleNamespace(x=999.0, y=999.0, z=999.0),
            orientation=0.0,
        )
    )
    assert client.map_id == 1
    assert client._transport["map_id"] == 1
    event = client.journal.query(["transport_map_changed"])[-1]
    assert event["transport"] == "0x800000000002B067"
    assert event["from_map"] == 0 and event["to_map"] == 1
    assert event["position"]["x"] == 130.0
    assert event["position"]["y"] == 0.0 and event["position"]["z"] == 0.0
    assert event["position"]["o"] == pytest.approx(stop.orientation, abs=0.01)
    teleported = client.journal.query(["teleported"])[-1]
    assert teleported["position"] == event["position"]
    assert client.sent == [(packets.MSG_MOVE_WORLDPORT_ACK, b"")]


def test_worldport_keeps_self_fields_until_self_update_arrives(tmp_path):
    client = transport_client(tmp_path)
    client.objects.objects[client.guid] = WorldObject(
        client.guid,
        "player",
        {
            F.UNIT_HEALTH: 2609,
            F.UNIT_MAXHEALTH: 2609,
            F.UNIT_LEVEL: 60,
        },
    )

    client._on_SMSG_NEW_WORLD(
        SimpleNamespace(
            map=SimpleNamespace(value=1),
            position=SimpleNamespace(x=1.0, y=2.0, z=3.0),
            orientation=0.5,
        )
    )
    assert client.me is None

    client._on_SMSG_UPDATE_OBJECT(
        SimpleNamespace(
            objects=[
                SimpleNamespace(
                    update_type=wm.UpdateType.CREATE_OBJECT,
                    guid3=client.guid,
                    object_type=wm.ObjectType.PLAYER,
                    movement2=None,
                    mask2=SimpleNamespace(fields={}),
                )
            ]
        )
    )

    assert client.me is not None
    assert client.me.fields[F.UNIT_HEALTH] == 2609
    assert client.me.fields[F.UNIT_MAXHEALTH] == 2609
    assert client.me.describe()["alive"] is True


def test_worldport_fresh_self_fields_override_carried_state(tmp_path):
    client = transport_client(tmp_path)
    client.objects.objects[client.guid] = WorldObject(
        client.guid,
        "player",
        {F.UNIT_HEALTH: 2609, F.UNIT_MAXHEALTH: 2609},
    )
    client._on_SMSG_NEW_WORLD(
        SimpleNamespace(
            map=SimpleNamespace(value=1),
            position=SimpleNamespace(x=1.0, y=2.0, z=3.0),
            orientation=0.5,
        )
    )
    client._on_SMSG_UPDATE_OBJECT(
        SimpleNamespace(
            objects=[
                SimpleNamespace(
                    update_type=wm.UpdateType.CREATE_OBJECT,
                    guid3=client.guid,
                    object_type=wm.ObjectType.PLAYER,
                    movement2=None,
                    mask2=SimpleNamespace(fields={F.UNIT_HEALTH: 2100}),
                )
            ]
        )
    )

    assert client.me is not None
    assert client.me.fields[F.UNIT_HEALTH] == 2100
    assert client.me.fields[F.UNIT_MAXHEALTH] == 2609


def test_wait_for_transport_by_name_keeps_polling_until_it_stops_on_the_requested_map():
    async def scenario():
        client = HeadlessClient(ServerSettings(), "test", "test")
        client.position = Position(0, 0, 0)
        ship = {
            "entry": TRANSPORT_ENTRY,
            "name": "Serenity's Shore",
            "transport": f"0x{TRANSPORT_GUID:016X}",
            "map_id": 0,
            "stopped": True,
            "node_index": 7,
            "position": {"x": 25, "y": 0, "z": 0},
        }
        samples = iter(
            [
                [{**ship, "map_id": 1}, {**ship, "node_index": 5}],
                [{**ship, "position": {"x": 800, "y": 0, "z": 0}}],
                [ship],
            ]
        )

        async def observe():
            return next(samples)

        client.observe_transports = observe
        result = await PlayerAPI(client).wait_for_transport_stop(
            "serenity's shore", map_id=0, after_node=5, max_distance=500, timeout=2.0
        )
        assert result == {"result": "stopped", **ship}

    asyncio.run(scenario())

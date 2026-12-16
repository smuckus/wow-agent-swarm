"""Tier 1: pathfinding on the server's navigation meshes (M2).

Needs the navigation service (`scripts/server up` starts it)."""

import asyncio
import itertools
import math
import os

import pytest

from wowswarm.client import packets
from wowswarm.navigation import NavigationError, Navigator

MOVEMENT_OPCODES = {
    packets.MSG_MOVE_START_FORWARD,
    packets.MSG_MOVE_STOP,
    packets.MSG_MOVE_SET_FACING,
    packets.MSG_MOVE_HEARTBEAT,
}

pytestmark = pytest.mark.server

# Northshire Abbey: Brother Neals stands at the top of the tower stairs.
NORTHSHIRE_START = (-8949.95, -132.49, 83.53)
BROTHER_NEALS = (-8902.13, -181.65, 113.24)


@pytest.fixture(scope="session")
def navigator(settings) -> Navigator:
    nav = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    try:
        nav.nearest(0, NORTHSHIRE_START)
    except NavigationError as exc:
        if os.environ.get("WOWSWARM_REQUIRE_SERVER") == "1":
            pytest.fail(f"navigation service required: {exc}")
        pytest.skip(f"no navigation service: {exc}")
    return nav


def test_path_climbs_the_abbey_stairs(navigator):
    path = navigator.path(0, NORTHSHIRE_START, BROTHER_NEALS)
    assert path.status == "complete"
    # The straight line goes through the walls; the walkable route is far longer.
    assert path.length > 2 * math.dist(NORTHSHIRE_START, BROTHER_NEALS)
    assert math.dist(path.points[-1], BROTHER_NEALS) < 1.0
    # Consecutive points are close together, so the route follows the floor and stairs.
    assert max(math.dist(a, b) for a, b in itertools.pairwise(path.points)) < 4.0


def test_path_points_are_on_the_floor(navigator):
    """Points follow the ground and floors (the server's terrain and collision data),
    not the navigation mesh, which can sit well above them."""
    path = navigator.path(0, NORTHSHIRE_START, BROTHER_NEALS)
    for x, y, z in path.points[:: max(1, len(path.points) // 20)]:
        assert z == pytest.approx(navigator.height(0, (x, y, z)), abs=0.01)
    # The last point is on the tower's upper floor, where Brother Neals stands.
    assert path.points[-1][2] == pytest.approx(BROTHER_NEALS[2], abs=0.3)


@pytest.mark.parametrize("map_id", [0, 1], ids=["eastern_kingdoms", "kalimdor"])
def test_heights_match_where_the_server_spawns_creatures(navigator, query, map_id):
    """Creature spawn points are recorded at the creature's feet, on the ground, so
    they are an independent check of the heights clients will stand at. A few are
    above the ground (on objects or recorded mid-step), so the check is statistical."""
    rows = query(
        "mangos",
        "SELECT c.position_x AS x, c.position_y AS y, c.position_z AS z "
        "FROM creature c JOIN creature_template t ON t.entry = c.id "
        "WHERE c.map = %s AND t.inhabit_type = 1 ORDER BY RAND(1) LIMIT 300",
        map_id,
    )
    gaps = []
    for r in rows:
        z = navigator.height(map_id, (r["x"], r["y"], r["z"]))
        assert z is not None, f"no ground under the spawn at {r}"
        gaps.append(abs(z - r["z"]))
    gaps.sort()
    assert gaps[len(gaps) // 2] < 0.15, f"median gap {gaps[len(gaps) // 2]:.2f} yards"
    assert gaps[int(0.95 * len(gaps))] < 0.5, f"95th percentile {gaps[int(0.95 * len(gaps))]:.2f}"


def test_unreachable_destination_has_no_path(navigator):
    # Far out at sea west of Elwynn: no walkable mesh there.
    path = navigator.path(0, NORTHSHIRE_START, (-9500.0, -3000.0, 0.0))
    assert not path.found


def test_client_walks_up_the_tower_and_the_server_agrees(world, navigator, gm, eventually):
    async def scenario(new_client):
        client = await new_client(race="human", class_="warrior")
        p = client.position
        assert math.dist((p.x, p.y, p.z), NORTHSHIRE_START) < 5  # new humans start here
        result = await client.move_to(*BROTHER_NEALS)
        assert result["result"] == "arrived", result
        # Movement has no reply to wait for: save and read until the stop shows up.
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT position_x AS x, position_y AS y, position_z AS z "
            "FROM characters WHERE name = %s",
            client.character.name,
            check=lambda rows: (
                bool(rows)
                and math.dist((rows[0]["x"], rows[0]["y"], rows[0]["z"]), BROTHER_NEALS) < 2.0
            ),
            before=lambda: gm.execute("saveall"),
        )
        return client

    client = world(scenario)
    kinds = [e["kind"] for e in client.journal.query()]
    assert "move_finished" in kinds and "move_failed" not in kinds


def _unpack_guid(body: bytes) -> tuple[int, bytes]:
    mask, i, guid = body[0], 1, 0
    for bit in range(8):
        if mask & (1 << bit):
            guid |= body[i] << (8 * bit)
            i += 1
    return guid, body[i:]


def test_other_clients_can_follow_the_movement_smoothly(world, navigator):
    """What a player watching sees. Their client moves a running character along its
    facing at run speed until the next update and snaps it to wherever the update
    says, so every update the watcher receives must agree with that prediction, and
    the watcher must receive all of them (the server only relays movement to
    players it considers to be watching)."""
    sent: list[packets.MovementInfo] = []
    received: list[packets.MovementInfo] = []

    async def scenario(new_client):
        watcher = await new_client(race="human", class_="warrior")
        mover = await new_client(race="human", class_="warrior")
        mover_guid = mover.guid
        send, dispatch = mover.conn.send, watcher._dispatch

        def recording_send(opcode: int, body: bytes = b"") -> None:
            if opcode in MOVEMENT_OPCODES:
                sent.append(packets.MovementInfo.unpack(body))
            send(opcode, body)

        # The read loop looks up _dispatch for every message, so this sees them all.
        def recording_dispatch(packet):
            if packet.opcode in MOVEMENT_OPCODES:
                guid, rest = _unpack_guid(packet.body)
                if guid == mover_guid:
                    received.append(packets.MovementInfo.unpack(rest))
            dispatch(packet)

        mover.conn.send = recording_send
        watcher._dispatch = recording_dispatch
        # The server relays movement only to players who can see the mover.
        assert await watcher.wait_until(lambda: mover_guid in watcher.objects.objects, 10)
        result = await mover.move_to(*BROTHER_NEALS)  # stairs, doors, corners and slopes
        assert result["result"] == "arrived", result
        await asyncio.sleep(1)  # let the last relayed messages arrive
        return mover.run_speed

    speed = world(scenario)
    assert len(sent) > 20
    key = lambda m: (round(m.x, 2), round(m.y, 2), round(m.orientation, 3), m.flags)  # noqa: E731
    missing = [(i, m) for i, m in enumerate(sent) if key(m) not in {key(r) for r in received}]
    assert len(received) == len(sent), (
        f"watcher got {len(received)} of {len(sent)} updates; missing {missing}"
    )
    worst = 0.0
    for before, after in itertools.pairwise(received):
        if not before.flags & packets.MOVEFLAG_FORWARD:
            continue
        dt = (after.timestamp - before.timestamp) / 1000
        predicted = (
            before.x + math.cos(before.orientation) * speed * dt,
            before.y + math.sin(before.orientation) * speed * dt,
        )
        worst = max(worst, math.dist(predicted, (after.x, after.y)))
    # Message times are whole milliseconds: 1 ms at run speed is 0.007 yards.
    assert worst < 0.1, f"the watcher would see a {worst:.2f}-yard jump"


def test_new_characters_are_visible_to_players_nearby(world):
    """A new character's first login plays the intro cinematic, during which the
    server shows the player the cinematic's view instead of their surroundings.
    The client skips it, as a player pressing Escape would."""

    async def scenario(new_client):
        first = await new_client(race="human", class_="warrior")
        second = await new_client(race="human", class_="warrior")
        await asyncio.sleep(3)  # past the point where the cinematic camera moves away
        assert first.journal.query(["cinematic_skipped"])
        for viewer, other in ((first, second), (second, first)):
            names = {o.get("name") for o in viewer.nearby(30)}
            assert other.character.name in names, (
                f"{viewer.character.name} can't see {other.character.name}"
            )

    world(scenario)

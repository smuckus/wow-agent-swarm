import asyncio
import math
import struct
from types import SimpleNamespace

import pytest

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import PLAYER_FLAGS_GHOST, F, Position, WorldObject
from wowswarm.config import ServerSettings
from wowswarm.evaluation.scenario_skills import ScenarioSkills
from wowswarm.navigation import Path
from wowswarm.player import PlayerAPI
from wowswarm.terrain_water import (
    CORPSE_WATER_DANGER,
    DEEP_WATER_ROUTE,
    SUBMERGED_RECLAIM,
    TerrainWater,
)

FIRST_SITE = (-9450.87, -103.97, 50.4)
SECOND_SITE = (-9437.32, -131.25, 44.63)
LEVEL = 57.63103485


@pytest.fixture
def terrain_data(tmp_path):
    # Synthetic heights with the water level and offset layout at the two drowning sites.
    # World X is row, world Y is column. Terrain is dry outside this pool.
    maps = tmp_path / "mangosd/extracted-data/maps"
    maps.mkdir(parents=True)
    height = struct.pack("<4sIff", b"MHGT", 1, 42, 42)
    column, row, width, rows = 19, 81, 18, 16
    liquid = struct.pack("<4sBBHBBBBf", b"MLIQ", 0, 0, 0, column, row, width, rows, -500)
    flags = bytearray(256)
    for cell_row in range(10, 13):
        for cell_col in range(2, 5):
            flags[cell_row * 16 + cell_col] = 0x08
    levels = struct.pack(f"<{width * rows}f", *([LEVEL] * (width * rows)))
    liquid += bytes(512) + flags + levels
    header = struct.pack("<4s4s8I", b"MAPS", b"z1.4", 0, 0, 40, len(height), 56, len(liquid), 0, 0)
    (maps / "0004932.map").write_bytes(header + height + liquid)
    return tmp_path


@pytest.mark.parametrize("width, rows", [(129, 129), (130, 129), (129, 130)])
def test_boundary_water_samples(terrain_data, width, rows):
    path = terrain_data / "mangosd/extracted-data/maps/0004932.map"
    liquid = struct.pack("<4sBBHBBBBf", b"MLIQ", 0, 0, 0, 0, 0, width, rows, -500)
    liquid += bytes(512) + bytes([8]) * 256 + struct.pack("<f", LEVEL) * (width * rows)
    data = bytearray(path.read_bytes()[:56])
    struct.pack_into("<I", data, 28, len(liquid))
    path.write_bytes(data + liquid)
    assert TerrainWater(terrain_data).submerged(0, FIRST_SITE) == (width == rows == 129)


def test_terrain_liquid_offsets_type_and_route_height(terrain_data):
    water = TerrainWater(terrain_data)
    assert water.depth(0, FIRST_SITE) == pytest.approx(7.231, abs=0.001)
    assert water.depth(0, SECOND_SITE) == pytest.approx(13.001, abs=0.001)
    assert water.submerged(0, FIRST_SITE)
    assert water.submerged(0, SECOND_SITE)
    assert not water.submerged(0, (*FIRST_SITE[:2], LEVEL - 0.5))
    assert not water.submerged(0, (*FIRST_SITE[:2], LEVEL + 3))
    assert not water.submerged(0, (*FIRST_SITE[:2], 35))  # Below the outdoor terrain.
    assert not water.submerged(1, FIRST_SITE)  # No local tile.


def test_dry_to_dry_route_that_crosses_deep_water_is_blocked(terrain_data):
    water = TerrainWater(terrain_data)
    west, east = (FIRST_SITE[0], -65, 50.4), (FIRST_SITE[0], -165, 50.4)
    assert not water.submerged(0, west)
    assert not water.submerged(0, east)
    assert water.blocks_route(0, [west, east])
    assert water.blocks_route(0, [west, FIRST_SITE])
    assert water.blocks_route(0, [FIRST_SITE, SECOND_SITE])
    assert not water.blocks_route(0, [FIRST_SITE, west])
    bridge = [(*p[:2], LEVEL + 2) for p in (west, east)]
    assert not water.blocks_route(0, bridge)


def make_client(terrain_data, position, *, ghost=False):
    settings = ServerSettings(
        data_dir=str(terrain_data), navigation_url=None, avoid_deep_water=True
    )
    client = HeadlessClient(settings, "test", "test")
    client.guid = 1
    client.map_id = 0
    client.position = Position(*position)
    client.objects.objects[1] = WorldObject(
        1,
        "player",
        {F.UNIT_HEALTH: 0 if ghost else 100, F.PLAYER_FLAGS: PLAYER_FLAGS_GHOST if ghost else 0},
    )
    return client


def test_direct_movement_and_manual_reclaim_cannot_bypass_water_guard(terrain_data):
    async def scenario():
        client = make_client(terrain_data, (FIRST_SITE[0], -65, 50.4))
        packets = []
        client.conn = SimpleNamespace(send=lambda *args: packets.append(args))
        result = await client.move_to(*FIRST_SITE, pathfind=False)
        assert result == {"result": "no_path", "reason": DEEP_WATER_ROUTE}
        assert packets == []

        ghost = make_client(terrain_data, FIRST_SITE, ghost=True)
        ghost.conn = client.conn
        assert ghost.ghost
        result = await ghost.reclaim_corpse()
        assert result["result"] == "failed"
        assert result["reason"] == SUBMERGED_RECLAIM
        assert packets == []

    asyncio.run(scenario())


def test_escape_uses_a_mesh_verified_route_that_leaves_deep_water(terrain_data):
    async def scenario():
        client = make_client(terrain_data, FIRST_SITE)
        player = PlayerAPI(client)
        candidates = []

        async def path(map_id, start, end, *, timeout):
            assert (map_id, start) == (0, FIRST_SITE)
            assert timeout < 0.5
            candidates.append(end)
            if len(candidates) == 1:
                return Path("no_path")
            return Path("complete", [start, end])

        client.navigator = SimpleNamespace(apath=path)
        end = await player.find_dry_escape()
        assert end is not None and end in candidates[1:]
        assert not player.unsafe_water_position(0, end)

    asyncio.run(scenario())


@pytest.mark.parametrize("reachability", ["shore", "blocked", "stopped_in_water"])
def test_corpse_recovery_reclaims_only_after_reaching_shore(terrain_data, reachability):
    async def scenario():
        client = make_client(terrain_data, FIRST_SITE, ghost=True)
        player = PlayerAPI(client)
        skills = ScenarioSkills({}, player, ("recover_corpse",), None)
        character = {"alive": False, "ghost": True, "map_id": 0, "position": xyz(FIRST_SITE)}
        corpse = {**xyz(FIRST_SITE), "result": "found", "map": 0, "distance_yards": 0}
        calls = []

        async def action(name, *args, **kwargs):
            calls.append(name)
            if name == "project_walkable":
                return args
            if name == "can_route_to":
                return reachability != "blocked"
            if name == "move_to":
                if reachability == "stopped_in_water":
                    return {"result": "partial"}
                assert math.dist(args, FIRST_SITE) <= 35
                assert not player.unsafe_water_position(0, args)
                character["position"] = xyz(args)
                corpse["distance_yards"] = math.dist(args, FIRST_SITE)
                return {"result": "arrived"}
            assert name == "reclaim_corpse"
            return {"result": "resurrected"}

        ctx = SimpleNamespace(
            snapshot=lambda: {"character": character, "corpse": corpse, "nearby": []},
            action=action,
            log=lambda _: None,
        )
        result = await skills.recover_corpse(ctx)
        if reachability == "shore":
            assert result.status == "done"
            assert calls[-2:] == ["move_to", "reclaim_corpse"]
        else:
            assert (result.status, result.reason) == ("needs_replan", CORPSE_WATER_DANGER)
            assert "reclaim_corpse" not in calls

    asyncio.run(scenario())


def xyz(point):
    return dict(zip("xyz", point, strict=True))

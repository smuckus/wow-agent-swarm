import base64
import io
import struct

from PIL import Image

from wowswarm.agent.map_views import build_map_view, world_map_url, zone_map_url


def _write_areas(root):
    rows = [
        (10, 0, 0, 100, "Test Zone"),
        (11, 0, 10, 101, "Test Subzone"),
        (20, 0, 0, 102, "Neighbor Zone"),
    ]
    strings = bytearray(b"\0")
    records = bytearray()
    for area_id, map_id, parent, flag, name in rows:
        row = [0] * 25
        row[:4] = area_id, map_id, parent, flag
        row[11] = len(strings)
        strings.extend(name.encode() + b"\0")
        records.extend(struct.pack("<25I", *row))
    path = root / "5875/dbc/AreaTable.dbc"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", len(rows), 25, 100, len(strings)) + records + strings
    )


def _write_tiles(root):
    area = struct.pack("<4sHH", b"AREA", 1, 101)
    header = struct.pack("<4s4s8I", b"MAPS", b"z1.4", 40, len(area), 0, 0, 0, 0, 0, 0)
    for tile_x in (31, 32):
        for tile_y in (31, 32):
            path = root / "maps" / f"000{tile_x:02}{tile_y:02}.map"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(header + area)


def _write_frames(root):
    frames = [
        (1, 0, 10, 50.0, -50.0, 50.0, -50.0),
        (2, 0, 0, 500.0, -500.0, 500.0, -500.0),
        (3, 0, 20, 200.0, -200.0, 200.0, -200.0),
        (4, 1, 0, 500.0, -500.0, 500.0, -500.0),
    ]
    strings = b"\0Name\0"
    records = b"".join(
        struct.pack("<4I4f", row, map_id, area_id, 1, *edges)
        for row, map_id, area_id, *edges in frames
    )
    path = root / "5875/dbc/WorldMapArea.dbc"
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", len(frames), 8, 32, len(strings)) + records + strings
    )


def _map_data(root):
    _write_areas(root)
    _write_tiles(root)
    _write_frames(root)
    return root


def _client_state():
    return {
        "me": {
            "map": 0,
            "position": {"x": 10.0, "y": 10.0, "z": 0.0, "o": 0.0},
        },
        "spatial": {
            "explored_area_flags": [100, 101, 102],
            "recent_waypoints": [
                {"map": 0, "position": {"x": 0.0, "y": 0.0, "z": 0.0}, "t": 1.0},
                {"map": 0, "position": {"x": 10.0, "y": 10.0, "z": 0.0}, "t": 2.0},
            ],
            "quest_sightings": {
                7: [
                    {
                        "name": "Villager",
                        "entry": 11,
                        "type": "creature",
                        "position": {"x": 25.0, "y": -25.0, "z": 0.0},
                        "yards": 28.3,
                        "bearing": "northeast",
                    }
                ]
            },
        },
    }


def _decode_png(url):
    prefix, payload = url.split(",", 1)
    assert prefix == "data:image/png;base64"
    return Image.open(io.BytesIO(base64.b64decode(payload)))


def test_map_view_projects_zone_and_world_from_client_observations(tmp_path):
    data_dir = tmp_path / "data"
    _map_data(data_dir / "mangosd" / "extracted-data")
    state = _client_state()
    route = [
        {"map": 0, "x": 0.0, "y": 0.0, "z": 0.0, "t": 1.0},
        {"map": 0, "x": 10.0, "y": 10.0, "z": 0.0, "t": 2.0},
    ]

    view = build_map_view(state, route=route, data_dir=data_dir)

    assert view["location"]["zone"] == "Test Zone"
    assert view["location"]["subzone"] == "Test Subzone"
    assert view["discovered_zones"] == ["Test Zone", "Neighbor Zone"]
    zone = view["zone_map"]
    assert zone["available"] is True and zone["zone_id"] == 10
    assert zone["position"]["percent"] == [40.0, 40.0]
    assert [point["percent"] for point in zone["visited_points"]] == [
        [50.0, 50.0],
        [40.0, 40.0],
    ]
    assert zone["quest_sightings"][0]["percent"] == [75.0, 25.0]
    assert zone["discovered_subzones"] == ["Test Subzone"]
    assert zone["subzones"] == [
        {
            "area_id": 11,
            "name": "Test Subzone",
            "percent": [50.0, 50.0],
            "cells": 16,
        }
    ]

    world = view["world_map"]
    assert world["available"] is True and world["continent"] == "Eastern Kingdoms"
    assert world["position"]["percent"] == [49.0, 49.0]
    assert [item["name"] for item in world["discovered_zone_locations"]] == [
        "Test Zone",
        "Neighbor Zone",
    ]
    assert all(
        item["percent"] == [50.0, 50.0] for item in world["discovered_zone_locations"]
    )

    state["spatial"]["explored_area_flags"] = []
    undiscovered = build_map_view(state, route=route, data_dir=data_dir)
    assert undiscovered["zone_map"]["discovered_subzones"] == []
    assert [
        item["name"] for item in undiscovered["world_map"]["discovered_zone_locations"]
    ] == ["Test Zone"]

    zone_url = zone_map_url(state, route=route, data_dir=data_dir)
    world_url = world_map_url(state, route=route, data_dir=data_dir)
    assert zone_url is not None and world_url is not None
    with _decode_png(zone_url) as image:
        assert image.size == (512, 384)
    with _decode_png(world_url) as image:
        assert image.size == (800, 289)


def test_map_view_falls_back_safely_without_local_map_data(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()

    view = build_map_view(_client_state(), data_dir=empty)

    assert view["zone_map"]["available"] is False
    assert view["world_map"]["available"] is False
    assert zone_map_url(_client_state(), data_dir=empty) is None
    assert world_map_url(_client_state(), data_dir=empty) is None

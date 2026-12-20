import asyncio
import json
import struct

import pytest

from wowswarm.dashboard.areas import AreaLookup, read_areas, read_world_map_areas
from wowswarm.dashboard.server import Dashboard, Store


def write_areas(root, rows=None):
    rows = rows or [(10, 0, 0, 100, "Test Zone"), (11, 0, 10, 101, "Test Village")]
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
    return path


def write_tile(root, cells=None, default=101, version=b"z1.4", tile_x=32):
    area = struct.pack("<4sHH", b"AREA", 1 if cells is None else 0, default)
    if cells is not None:
        area += struct.pack("<256H", *cells)
    header = struct.pack("<4s4s8I", b"MAPS", version, 40, len(area), 0, 0, 0, 0, 0, 0)
    path = root / "maps" / f"000{tile_x:02}32.map"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(header + area)
    return path


def test_parent_zone_subzone_and_receipt_enrichment(tmp_path):
    write_areas(tmp_path)
    write_tile(tmp_path)
    areas = AreaLookup(tmp_path)
    assert areas.locate(0, {"x": -10, "y": -10}) == {
        "zone": "Test Zone",
        "zone_id": 10,
        "subzone": "Test Village",
        "area_id": 11,
        "source": "terrain",
    }
    store = Store(areas)
    store.put(
        {
            "guid": "42",
            "name": "Observer",
            "race": "human",
            "class": "warrior",
            "gender": "male",
            "level": 1,
            "map": 0,
            "observed_at": 1,
            "position": {"x": -10, "y": -10, "z": 1, "o": 0},
            "stats": {},
            "quests": [],
            "location": {"zone": "Forged location"},
        }
    )
    assert store.read("42")["location"]["zone"] == "Test Zone"
    assert store.read()[0]["location"]["subzone"] == "Test Village"


def test_cell_order_boundary_crossing_and_bounded_cache(tmp_path):
    write_areas(tmp_path)
    cells = [100] * 256
    cells[16] = 101  # x cell 1, y cell 0, not transposed
    write_tile(tmp_path, cells)
    lookup = AreaLookup(tmp_path)
    assert lookup.locate(0, {"x": -10, "y": -10})["subzone"] is None
    assert lookup.locate(0, {"x": -40, "y": -10})["subzone"] == "Test Village"
    assert lookup.locate(0, {"x": -10, "y": -40})["subzone"] is None
    # An unseen neighboring tile must not inherit a cached previous location.
    assert lookup.locate(0, {"x": -550, "y": -10}) is None
    for map_id in range(300):
        lookup.tile(map_id, 32, 32)
    assert lookup.tile.cache_info().currsize == 256


@pytest.mark.parametrize("failure", ["absent", "bad_version", "truncated", "unknown_flag"])
def test_missing_or_incompatible_tiles_return_unknown(tmp_path, failure):
    write_areas(tmp_path)
    if failure != "absent":
        path = write_tile(
            tmp_path,
            version=b"nope" if failure == "bad_version" else b"z1.4",
            default=999 if failure == "unknown_flag" else 101,
        )
        if failure == "truncated":
            path.write_bytes(path.read_bytes()[:42])
    lookup = AreaLookup(tmp_path)
    assert lookup.locate(0, {"x": -10, "y": -10}) is None


def test_missing_or_malformed_dbc_and_bad_positions_are_safe(tmp_path):
    assert AreaLookup(tmp_path).locate(0, {"x": 0, "y": 0}) is None
    path = write_areas(tmp_path)
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError):
        read_areas(path)
    assert AreaLookup(tmp_path).areas == {}
    write_areas(tmp_path)
    lookup = AreaLookup(tmp_path)
    assert lookup.locate(0, None) is None
    assert lookup.locate(None, {"x": 0, "y": 0}) is None
    assert lookup.locate(0, {"x": float("inf"), "y": 0}) is None
    assert lookup.locate(0, {"x": 100000, "y": 0}) is None


def test_parent_cycles_are_not_reported_as_real_zones(tmp_path):
    write_areas(tmp_path, [(10, 0, 11, 100, "A"), (11, 0, 10, 101, "B")])
    write_tile(tmp_path)
    assert AreaLookup(tmp_path).locate(0, {"x": -10, "y": -10}) is None


def write_frames(root, frames=((1, 0, 10, 0.0, -533.3333, 0.0, -266.6667),)):
    strings = b"\0Name\0"
    records = b"".join(struct.pack("<4I4f", row, m, a, 1, *edges) for row, m, a, *edges in frames)
    path = root / "5875/dbc/WorldMapArea.dbc"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        struct.pack("<4s4I", b"WDBC", len(frames), 8, 32, len(strings)) + records + strings
    )
    return path


def decode(zone):
    cells = []
    for value, count in zip(zone["cells"][::2], zone["cells"][1::2], strict=True):
        cells += [value] * count
    return cells


def test_zone_map_samples_frame_north_up_with_neighbors(tmp_path):
    write_areas(
        tmp_path,
        [
            (10, 0, 0, 100, "Test Zone"),
            (11, 0, 10, 101, "Test Village"),
            (20, 0, 0, 102, "Neighbor Zone"),
        ],
    )
    cells = [100] * 256
    for gx in range(16):
        cells[gx * 16] = 101  # westmost column (largest world Y) is the village
        cells[gx * 16 + 15] = 102  # eastmost column belongs to the neighbor
    write_tile(tmp_path, cells)
    write_frames(tmp_path)
    zone = AreaLookup(tmp_path).zone_map(0, 10)
    assert (zone["name"], zone["columns"], zone["rows"]) == ("Test Zone", 16, 8)
    assert zone["bounds"]["left"] == 0 and zone["bounds"]["bottom"] == pytest.approx(-266.6667)
    names = ["", *(f"{a['name']}:{a['inside']}" for a in zone["areas"])]
    grid = decode(zone)
    assert len(grid) == 16 * 8
    for row in range(8):
        line = [names[v] for v in grid[row * 16 : row * 16 + 16]]
        assert line[0] == "Test Village:True"  # west is drawn on the left
        assert line[15] == "Neighbor Zone:False"
        assert set(line[1:15]) == {"Test Zone:True"}
    assert AreaLookup(tmp_path).zone_map(0, 11) is None  # no frame for a subzone


def test_coordinates_for_name_finds_sampled_area_centroid(tmp_path):
    write_areas(tmp_path)
    write_tile(tmp_path)
    write_frames(tmp_path)
    lookup = AreaLookup(tmp_path)

    found = lookup.coordinates_for_name("test_village")
    assert found is not None
    assert found["map_id"] == 0
    assert found["area_id"] == 11
    assert found["zone_id"] == 10
    assert found["name"] == "Test Village"
    assert lookup.locate(0, found["position"])["subzone"] == "Test Village"
    assert lookup.coordinates_for_name("Test Village", map_id=0) == found
    assert lookup.coordinates_for_name("Test Village", map_id=1) is None
    assert lookup.coordinates_for_name("Missing Area") is None


def test_zone_map_needs_frame_and_terrain(tmp_path):
    write_areas(tmp_path)
    assert AreaLookup(tmp_path).zone_map(0, 10) is None  # no WorldMapArea.dbc
    write_frames(tmp_path)
    assert AreaLookup(tmp_path).zone_map(0, 10) is None  # no tiles in the frame
    # Continents are kept under area 0 but never served as zones; inverted frames drop.
    path = write_frames(
        tmp_path, ((1, 0, 0, 0, -1, 0, -1), (2, 0, 10, -1, 0, 0, -1), (3, 1, 14, 5, 1, 5, 1))
    )
    assert list(read_world_map_areas(path)) == [(0, 0), (1, 14)]
    assert AreaLookup(tmp_path).zone_map(0, 0) is None
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError):
        read_world_map_areas(path)


def test_zone_route(tmp_path):
    write_areas(tmp_path)
    write_tile(tmp_path)
    write_frames(tmp_path)
    app = Dashboard()
    app.store.areas = AreaLookup(tmp_path)

    class Reader:
        def __init__(self, path):
            self.raw = f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()

        async def readuntil(self, _):
            return self.raw

    def get(path):
        return asyncio.run(app.route(Reader(path)))

    status, mime, body = get("/api/zones/0/10")
    assert (status, mime) == (200, "application/json")
    assert json.loads(body)["areas"][0]["name"] == "Test Village"
    assert json.loads(body)["art"] is None
    assert get("/api/zones/0/99")[0] == 404
    for bad in ("/api/zones/0", "/api/zones/0/10/1", "/api/zones/x/10", "/api/zones/0/-1"):
        with pytest.raises(ValueError):
            get(bad)


def test_zone_and_continent_art_are_served_only_from_the_art_folder(tmp_path, monkeypatch):
    data, art = tmp_path / "data", tmp_path / "art"
    write_areas(data)
    write_tile(data)
    write_frames(data, ((1, 0, 10, 0.0, -533.3333, 0.0, -266.6667), (2, 0, 0, 1, -1, 1, -1)))
    art.mkdir()
    jpeg = b"\xff\xd8\xff\xe0 fake jpeg"
    (art / "0-10.jpg").write_bytes(jpeg)
    (art / "0-0.jpg").write_bytes(jpeg)
    (art / "0-11.jpg").write_bytes(b"not a jpeg")
    (tmp_path / "secret.jpg").write_bytes(jpeg)
    monkeypatch.setenv("WOWSWARM_DASHBOARD_ART_DIR", str(art))
    app = Dashboard()
    app.store.areas = AreaLookup(data)

    class Reader:
        def __init__(self, path):
            self.raw = f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()

        async def readuntil(self, _):
            return self.raw

    def get(path):
        return asyncio.run(app.route(Reader(path)))

    assert json.loads(get("/api/zones/0/10")[2])["art"] == "/zone-art/0-10.jpg"
    assert get("/zone-art/0-10.jpg") == (200, "image/jpeg", jpeg)
    continents = json.loads(get("/api/continents")[2])
    assert continents == [
        {
            "map": 0,
            "bounds": {"left": 1, "right": -1, "top": 1, "bottom": -1},
            "art": "/zone-art/0-0.jpg",
        }
    ]
    for path in (
        "/zone-art/0-11.jpg",  # not a JPEG
        "/zone-art/../secret.jpg",
        "/zone-art/0-10.png",
        "/zone-art/0-10.jpg.bak",
        "/zone-art/0--10.jpg",
        "/zone-art/0-99.jpg",
    ):
        assert get(path)[0] == 404, path
    (art / "0-0.jpg").unlink()
    assert json.loads(get("/api/continents")[2]) == []

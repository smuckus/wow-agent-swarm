import struct

import pytest

from wowswarm.dashboard.areas import AreaLookup, read_areas
from wowswarm.dashboard.server import Store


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

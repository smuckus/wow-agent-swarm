import struct

from wowswarm.client.factions import compass_bearing, faction_catalog


def test_client_dbcs_distinguish_static_hostiles_and_unknown_reputation(tmp_path):
    def dbc(name, width, rows):
        directory = tmp_path / "5875" / "dbc"
        directory.mkdir(parents=True, exist_ok=True)
        body = b"".join(struct.pack(f"<{width}I", *row) for row in rows)
        (directory / name).write_bytes(
            struct.pack("<4sIIII", b"WDBC", len(rows), width, width * 4, 1) + body + b"\0"
        )

    dbc(
        "Faction.dbc",
        37,
        [
            (faction, reputation, *([0] * 35))
            for faction, reputation in [(1, 0xFFFFFFFF), (2, 0xFFFFFFFF), (3, 0)]
        ],
    )
    dbc(
        "FactionTemplate.dbc",
        14,
        [
            (template, faction, 0, group, friendly, hostile, *([0] * 8))
            for template, faction, group, friendly, hostile in [
                (10, 1, 1, 1, 0),
                (20, 2, 2, 0, 1),
                (30, 3, 2, 0, 1),
                (11, 1, 1, 0, 0),
            ]
        ],
    )
    catalog = faction_catalog(str(tmp_path))
    assert catalog.reaction(20, 10) == "hostile"
    assert catalog.reaction(11, 10) == "friendly"
    assert catalog.reaction(30, 10) is None
    assert catalog.reaction(99, 10) is None


def test_bearing_uses_world_axes():
    assert [compass_bearing(x, y) for x, y in [(1, 0), (1, 1), (-1, -1), (0, -1)]] == [
        "N",
        "NW",
        "SE",
        "E",
    ]
    assert compass_bearing(0, 0) is None

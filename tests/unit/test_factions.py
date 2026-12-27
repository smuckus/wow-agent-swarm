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


def test_reputation_packets_use_slot_and_signed_standing_and_recheck_old_tags(tmp_path):
    import asyncio

    from wowswarm.client.client import HeadlessClient
    from wowswarm.client.factions import (
        FactionCatalog,
        FactionTemplate,
        Reputation,
        ReputationEntry,
        combat_target_blocker,
    )
    from wowswarm.client.world import parse_body
    from wowswarm.config import ServerSettings
    from wowswarm.evaluation.mob_labels import MobLabels

    client = HeadlessClient(ServerSettings(), "test", "unused")
    catalog = FactionCatalog(
        {57: FactionTemplate(47, 3, 2, 12, (), (), False)},
        frozenset(),
        {47: ReputationEntry(1, ((4, 4, 4000), (0, 0, 0))), 99: ReputationEntry(0, ((0, 0, 0),))},
    )
    rep = client.reputation = Reputation(catalog, 3, 3)

    def receive(code, body):
        packet = asyncio.run(parse_body(code, body))
        assert not packet.error
        client._dispatch(packet)
        assert not client.journal.query(("client_error",))

    def guard():
        reaction, war = rep.disposition(57, 3)
        return dict(
            name="Guard",
            guid="0x123",
            type="creature",
            alive=True,
            distance=10,
            position={"x": 3},
            npc_flags=0,
            static_faction_reaction=reaction,
            **war,
        )

    def snap():
        return {"character": {}, "nearby": [guard()]}

    assert combat_target_blocker(guard()) == "awaiting faction standing"
    receive(0x122, struct.pack("<IBiBi", 2, 5, -42000, 1, 250))
    assert rep.visible() == {47: dict(standing=4250, rank="friendly", at_war=False)}
    assert combat_target_blocker(guard()) == "friendly"
    # Each delta is the current offset from the base. It is not additive.
    receive(0x124, struct.pack("<IIiIi", 2, 1, -4000, 0, 6000))
    assert rep.standings[99].points == 6000
    assert guard()["static_faction_reaction"] == "neutral"
    assert combat_target_blocker(guard()) == "not at war with this faction"
    receive(0x124, struct.pack("<IIi", 1, 1, -7001))
    assert rep.visible()[47] == dict(standing=-3001, rank="hostile", at_war=True)
    assert combat_target_blocker(guard()) is None
    receive(0x124, struct.pack("<IIi", 1, 1, 0))
    assert rep.standings[47].at_war and guard()["static_faction_reaction"] == "neutral"
    labels = MobLabels(tmp_path / "tags")
    tag = labels.offer(snap())[0]["tag"]
    assert labels.resolve(tag, snap()) == "0x123"
    receive(0x2A5, struct.pack("<III", 1, 47, 4))
    assert labels.resolve(tag, snap()) is None
    assert combat_target_blocker(guard()) == "friendly"
    receive(0x2A5, struct.pack("<I", 0))
    assert not combat_target_blocker(guard())
    receive(0x122, struct.pack("<IBiBi", 2, 0, 0, 0, 0))
    assert rep.visible() == {}
    receive(0x123, struct.pack("<I", 1))
    assert rep.visible()[47]["at_war"] is False
    client._reset_client_observations()
    assert not rep.standings and not rep.forced


def test_faction_dbc_selects_first_matching_race_and_class_and_signed_base(tmp_path):
    from wowswarm.client.factions import Reputation

    dbc = tmp_path / "5875" / "dbc"
    dbc.mkdir(parents=True)

    def write(name, row):
        (dbc / name).write_bytes(
            struct.pack("<4sIIII", b"WDBC", 1, len(row), 4 * len(row), 1)
            + struct.pack(f"<{len(row)}i", *row)
            + b"\0"
        )

    write("Faction.dbc", [47, 0, 4, 4, 0, 0, 4, 0, 0, 0, 4000, 100, -42000, 0] + [0] * 23)
    write("FactionTemplate.dbc", [57, 47, 0x1000, 0, 0, 0] + [0] * 8)
    catalog = faction_catalog(str(tmp_path))
    for race, class_id, base in [(3, 3, 4000), (3, 1, 100), (1, 3, -42000)]:
        rep = Reputation(catalog, race, class_id)
        rep.initialize([(1, 0)])
        assert rep.standings[47].points == base
        assert rep.disposition(57, 10, contested=True) == ("hostile", {})
        rep.initialize([(3, 0)])
        assert rep.standings[47].at_war
    assert not Reputation(catalog, 3, 3).standings


def test_malformed_reputation_updates_are_rejected_atomically():
    import asyncio

    from wowswarm.client.world import parse_body

    for opcode in (0x122, 0x123, 0x124, 0x2A5):
        assert asyncio.run(parse_body(opcode, struct.pack("<IH", 1, 20))).error

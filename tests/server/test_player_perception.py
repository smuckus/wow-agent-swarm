"""Check packet, player, action and persisted views on disposable characters."""

import json
import sqlite3

import pytest

from wowswarm.client.objects import F
from wowswarm.client.perception import AURAS_VISIBLE, IMMUNE_TO_PLAYER
from wowswarm.evaluation.mob_labels import MobLabels
from wowswarm.player import PlayerAPI
from wowswarm.runtime.memory import AgentMemory

pytestmark = pytest.mark.server


def start_at(query, eventually, x, y, z, level=1):
    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)
        query(
            "characters",
            "UPDATE characters SET level=%s, position_x=%s,position_y=%s,position_z=%s "
            "WHERE name=%s",
            level,
            x,
            y,
            z,
            name,
        )

    return prepare


def test_northshire_cannot_target_peasant_or_learn_remote_ships(world, query, eventually, tmp_path):
    async def scenario(new_client):
        client = await new_client(
            class_="mage", before_login=start_at(query, eventually, -8903, -232, 80.45)
        )
        player = PlayerAPI(client)

        def immune():
            return [
                row for row in client.nearby(130) if row.get("entry") == 11260 and row.get("name")
            ]

        assert await client.wait_until(immune)
        row = immune()[0]
        assert row["flags"] & IMMUNE_TO_PLAYER
        snapshot = player.snapshot(radius=None)
        assert all(t["name"] != row["name"] for t in MobLabels(tmp_path / "seq").offer(snapshot))
        guid = int(row["guid"], 16)
        before = client.journal.sequence
        assert (await client.attack(guid))["reason"] == "non_combat_target"
        assert 133 in client.spells
        assert (await client.cast(133, guid))["reason"] == "non_combat_target"
        assert not client.journal.query(["action_sent"], after=before)

        ships = {o.entry for o in client.objects.wire_objects() if o.gameobject_type == 15}
        assert ships
        assert all(o["entry"] not in ships for o in snapshot["nearby"] if o["type"] == "gameobject")
        assert not any(row["entry"] in ships for row in await player.transports())
        assert not any(
            row.get("entry") in ships
            for row in client.journal.query(["appeared", "identified", "transport_observed"])
        )
        memory = AgentMemory(
            tmp_path / "memory.sqlite",
            snapshot["character"]["guid"],
            tmp_path / "episodes",
            character_name=client.character.name,
        )
        memory.observe_snapshot(snapshot)
        memory.import_journal(client.journal.path)
        with sqlite3.connect(memory.path) as db:
            entries = {
                json.loads(row[0]).get("entry")
                for row in db.execute("SELECT data FROM memory WHERE scope='world'")
            }
        assert 11260 in entries and not entries & ships
        assert not client.journal.query(["sight_unavailable", "client_error"])

    world(scenario, timeout=35)


def test_inn_volume_is_not_a_portal(world, query, eventually):
    async def scenario(new_client):
        client = await new_client(before_login=start_at(query, eventually, -9461, 37, 56))
        player = PlayerAPI(client)
        assert 562 in client._containing_area_triggers()
        assert not player.nearby_portals(100)
        assert (await player.enter_portal(562))["reason"] == "unknown_trigger"
        assert not any(c["mode"] == "portal" for c in player.travel_graph()["connections"])

    world(scenario, timeout=35)


def test_hostile_frost_armor_stays_private_without_detect_magic(world, query, eventually):
    async def scenario(new_client):
        client = await new_client(before_login=start_at(query, eventually, -9304, -291, 70.75, 35))

        def wizards():
            return [
                o
                for o in client.objects.objects.values()
                if o.kind == "creature"
                and o.entry == 474
                and o.name
                and any(o.fields.get(F.UNIT_AURA + i) == 12544 for i in range(32))
            ]

        assert await client.wait_until(wizards), [
            [o.fields.get(F.UNIT_AURA + i) for i in range(4)]
            for o in client.objects.objects.values()
            if o.entry == 474
        ]
        wizard = wizards()[0]
        assert not wizard.fields.get(F.UNIT_FLAGS, 0) & AURAS_VISIBLE
        unit = client.observe(wizard.guid)
        assert unit["static_faction_reaction"] == "hostile"
        assert not any(a["spell"] == 12544 for a in unit["auras"])
        assert not any(
            e.get("guid") == unit["guid"] and e.get("spell") == 12544 for e in client.journal.events
        )

    world(scenario, timeout=35)

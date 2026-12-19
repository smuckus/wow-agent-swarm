import json
import struct
import time
from types import SimpleNamespace

import wow_world_messages.vanilla as wm

from wowswarm.client.client import HeadlessClient
from wowswarm.client.journal import Journal
from wowswarm.client.objects import ObjectManager, Position, Spline, WorldObject, as_float
from wowswarm.config import ServerSettings

F = wm.UpdateMaskValue


def mask(**fields):
    return SimpleNamespace(fields={getattr(F, k): v for k, v in fields.items()})


def living(x, y, z, o=0.0):
    return SimpleNamespace(
        living_position=SimpleNamespace(x=x, y=y, z=z), living_orientation=o, position=None
    )


def test_as_float():
    assert as_float(struct.unpack("<I", struct.pack("<f", 1.5))[0]) == 1.5


def test_create_update_remove_and_nearby():
    om = ObjectManager()
    om.create(1, wm.ObjectType.UNIT, living(0, 0, 0), mask(OBJECT_ENTRY=823, UNIT_HEALTH=50))
    om.create(2, wm.ObjectType.UNIT, living(100, 0, 0), mask(OBJECT_ENTRY=721))
    om.create(3, wm.ObjectType.ITEM, None, mask(OBJECT_ENTRY=25))  # not a world object

    origin = Position(1, 0, 0)
    assert [o.guid for o in om.nearby(origin, 10)] == [1]
    obj, changed = om.update_values(1, mask(UNIT_HEALTH=40))
    assert changed == {F.UNIT_HEALTH: 40} and obj.unit_stats()["health"] == 40
    om.move(2, Position(2, 0, 0))
    assert [o.guid for o in om.nearby(origin, 10)] == [1, 2]
    assert om.remove(1).entry == 823 and om.get(1) is None


def test_describe_reports_distance_and_stats():
    om = ObjectManager()
    obj = om.create(7, wm.ObjectType.UNIT, living(3, 4, 0), mask(OBJECT_ENTRY=1, UNIT_LEVEL=5))
    obj.name = "Kobold"
    d = obj.describe(Position(0, 0, 0))
    assert d["type"] == "creature" and d["name"] == "Kobold"
    assert d["distance"] == 5.0 and d["level"] == 5


def test_describe_marks_a_unit_without_a_health_field_as_not_alive():
    obj = WorldObject(
        2,
        "creature",
        fields={F.OBJECT_ENTRY: 113, F.UNIT_DYNAMIC_FLAGS: 4},
        position=Position(0, 0, 0),
    )
    described = obj.describe()
    assert described["health"] == 0
    assert described["alive"] is False
    assert described["lootable"] is False


def test_spline_interpolates_between_start_and_end():
    s = Spline(Position(0, 0, 0), Position(10, 0, 0), started_at=100.0, duration_s=10.0)
    assert s.position_at(105.0).x == 5.0
    assert s.position_at(500.0).x == 10.0


def test_journal_records_queries_and_persists(tmp_path):
    path = tmp_path / "j.jsonl"
    j = Journal(path)
    seen = []
    j.subscribe(seen.append)
    start = time.time()
    j.record("appeared", name="Rabbit")
    j.record("chat", message="hi")
    assert [e["kind"] for e in j.query(["chat"])] == ["chat"]
    assert len(j.query(since=start - 1)) == 2 and len(seen) == 2
    j.close()
    assert [e["kind"] for e in Journal.load(path)] == ["appeared", "chat"]
    assert json.loads(path.read_text().splitlines()[0])["name"] == "Rabbit"


def test_client_journals_vendor_flag_changes_from_unit_value_updates():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.objects.objects[2] = WorldObject(
        2,
        "creature",
        fields={F.UNIT_HEALTH: 100, F.UNIT_MAXHEALTH: 100},
        position=Position(5, 0, 0),
    )
    update = SimpleNamespace(
        update_type=wm.UpdateType.VALUES,
        guid1=2,
        mask1=mask(UNIT_NPC_FLAGS=4),
    )

    client._on_SMSG_UPDATE_OBJECT(SimpleNamespace(objects=[update]))

    changed = client.journal.query(["unit_changed"])[-1]
    assert changed["guid"] == "0x0000000000000002"
    assert changed["npc_flags"] == 4
    assert client.observe(2)["is_vendor"] is True

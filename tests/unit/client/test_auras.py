from types import SimpleNamespace

from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, WorldObject
from wowswarm.config import ServerSettings


def test_aura_slots_unpack_applications_and_clear_timer_on_removal():
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    slot = 33
    obj = WorldObject(1, "player")
    client.objects.objects[1] = obj
    client._on_SMSG_UPDATE_AURA_DURATION(SimpleNamespace(aura_slot=slot, aura_duration=5000))
    obj.fields[F.UNIT_AURA + slot] = 11
    obj.fields[F.UNIT_AURAAPPLICATIONS + slot // 4] = 3 << 8
    client._observe_auras(obj)
    aura = client.auras()[0]
    assert aura["applications"] == 4 and not aura["helpful"]
    assert 0 < aura["remaining_ms"] <= 5000

    obj.fields[F.UNIT_AURA + slot] = 0
    client._observe_auras(obj)
    obj.fields[F.UNIT_AURA + slot] = 12
    client._observe_auras(obj)
    assert client.auras()[0]["remaining_ms"] is None
    assert [event["kind"] for event in client.journal.events] == [
        "aura_applied",
        "aura_removed",
        "aura_applied",
    ]
    assert [event["spell"] for event in client.journal.events] == [11, 11, 12]
    client._forget(1)
    assert client.auras() == []

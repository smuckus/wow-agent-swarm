import asyncio
import json
import struct
from types import SimpleNamespace

from wowswarm.client import gameplay
from wowswarm.client.client import HeadlessClient
from wowswarm.client.objects import F, Position, WorldObject
from wowswarm.client.world import parse_body
from wowswarm.config import ServerSettings
from wowswarm.player import PlayerAPI
from wowswarm.runtime import PlannerContext, PlannerWakeup, WakeupCause, WorkPlanStore


def setup_observer(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(gameplay, "time", SimpleNamespace(monotonic=lambda: clock.now))
    client = HeadlessClient(ServerSettings(), "test", "test")
    client.guid = 1
    client.map_id = 1
    client.position = Position(0, 0, 0)
    client.objects.objects[1] = WorldObject(1, "player", {F.UNIT_HEALTH: 40})
    return clock, client, PlayerAPI(client)


async def receive(client, opcode, body):
    packet = await parse_body(opcode, body)
    assert packet.error is None
    client._dispatch(packet)


def test_breath_timer_uses_signed_scale_pause_refresh_and_stop(monkeypatch):
    clock, client, player = setup_observer(monkeypatch)

    async def scenario():
        await receive(client, 0x1D9, struct.pack("<IIIiBI", 0, 20_000, 60_000, -1, 0, 0))
        assert player.snapshot()["breath"] is None
        await receive(client, 0x1D9, struct.pack("<IIIiBI", 1, 20_000, 60_000, -1, 0, 0))
        clock.now += 6
        assert player.snapshot()["breath"] == {
            "remaining_seconds": 14.0,
            "duration_seconds": 60.0,
            "scale": -1,
            "paused": False,
            "seconds_to_empty": 14.0,
        }
        await receive(client, 0x1DA, struct.pack("<IB", 1, 1))
        clock.now += 8
        assert player.snapshot()["breath"]["remaining_seconds"] == 14
        assert player.snapshot()["breath"]["seconds_to_empty"] is None
        await receive(client, 0x1DA, struct.pack("<IB", 1, 0))
        clock.now += 30
        assert player.snapshot()["breath"]["remaining_seconds"] == 0
        await receive(client, 0x1D9, struct.pack("<IIIiBI", 1, 10_000, 60_000, 10, 0, 0))
        clock.now += 3
        assert player.snapshot()["breath"]["remaining_seconds"] == 40
        assert player.snapshot()["breath"]["seconds_to_empty"] is None
        await receive(client, 0x1DB, struct.pack("<I", 1))
        assert player.snapshot()["breath"] is None

    asyncio.run(scenario())
    assert [(row["kind"], row["event_source"]) for row in player.events()] == [
        ("breath_started", "SMSG_START_MIRROR_TIMER"),
        ("breath_paused", "SMSG_PAUSE_MIRROR_TIMER"),
        ("breath_resumed", "SMSG_PAUSE_MIRROR_TIMER"),
        ("breath_started", "SMSG_START_MIRROR_TIMER"),
        ("breath_stopped", "SMSG_STOP_MIRROR_TIMER"),
    ]


def test_planner_sees_live_breath_and_recent_own_environmental_damage(monkeypatch, tmp_path):
    clock, client, player = setup_observer(monkeypatch)
    context = PlannerContext(player, WorkPlanStore(tmp_path / "plan.sqlite"), lambda _: 10)
    wakeup = PlannerWakeup(1, 1, (WakeupCause("step_ready"),))

    async def scenario():
        await receive(client, 0x1D9, struct.pack("<IIIiBI", 1, 12_000, 60_000, -1, 0, 0))
        await receive(client, 0x1FC, struct.pack("<QBIIi", 1, 1, 24, 0, -3))
        await receive(client, 0x1FC, struct.pack("<QBIIi", 2, 3, 9, 0, 0))
        clock.now += 1
        prompt = await context(wakeup)
        observations = json.loads(prompt.messages[1]["content"])["observations"]
        assert observations["breath"]["seconds_to_empty"] == 11
        damage = observations["recent_environmental_damage"]
        assert (damage["damage_type"], damage["damage"], damage["resisted"]) == ("drowning", 24, -3)
        assert damage["age_seconds"] == 1
        own_hit = player.snapshot()["environmental_damage"]
        assert own_hit["position"] == client.position.rounded()
        assert own_hit["map_id"] == client.map_id
        assert [
            (row["damage_type"], row["event_source"])
            for row in player.events(("environmental_damage",))
        ] == [
            ("drowning", "SMSG_ENVIRONMENTAL_DAMAGE_LOG"),
            ("lava", "SMSG_ENVIRONMENTAL_DAMAGE_LOG"),
        ]
        clock.now += 10
        prompt = await context(wakeup)
        assert (
            "recent_environmental_damage"
            not in json.loads(prompt.messages[1]["content"])["observations"]
        )
        client.me.fields[F.UNIT_HEALTH] = 0
        client._observe_corpse_state()
        assert player.snapshot()["breath"] is None
        client._reset_client_observations()
        assert player.snapshot()["environmental_damage"] is None

    asyncio.run(scenario())

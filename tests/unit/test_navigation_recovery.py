import asyncio
import math
from types import SimpleNamespace

from wowswarm.client.journal import Journal
from wowswarm.player import PlayerAPI
from wowswarm.runtime.navigation_recovery import (
    blocked_routes,
    recover_geometry,
    unstuck,
)


def test_blocked_routes_requires_route_failure_and_constrained_movement():
    stuck = {"action": "approach_known_target", "position": [10, 10], "result": "no route"}
    partial = {"action": "move_by_bearing", "position": [15, 12], "result": "partial"}
    miss = {"action": "search_nearby", "position": [10, 10], "result": "Reached 0 of 0 waypoints."}
    assert blocked_routes({"x": 10, "y": 10}, [stuck, miss, partial])
    assert not blocked_routes({"x": 10, "y": 10}, [miss, partial, miss])
    assert not blocked_routes({"x": 30, "y": 10}, [stuck] * 5)


def test_geometry_recovery_verifies_position_after_walkable_detour():
    class Context:
        x = 0

        def snapshot(self):
            return {
                "character": {
                    "map_id": 0,
                    "alive": True,
                    "in_combat": True,
                    "position": {"x": self.x, "y": 0, "z": 0},
                },
                "inventory": [],
            }

        async def action(self, name, *args, **kwargs):
            if name == "find_walkable_escape":
                return (18, 0, 0)
            assert name == "move_to" and args == (18, 0, 0) and kwargs == {"max_yards": 45}
            return {"result": "arrived"}

    context = Context()
    assert asyncio.run(recover_geometry(context)).status == "needs_replan"
    action = context.action

    async def move(name, *args, **kwargs):
        result = await action(name, *args, **kwargs)
        if name == "move_to":
            context.x = 18
        return result

    context.action = move
    assert asyncio.run(recover_geometry(context)).status == "done"


def test_geometry_recovery_uses_unstuck_during_hearthstone_cooldown():
    class Context:
        x = 0

        def snapshot(self):
            return {
                "character": {
                    "map_id": 0,
                    "alive": True,
                    "position": {"x": self.x, "y": 0, "z": 0},
                },
                "inventory": [{"entry": 6948, "guid": "stone"}],
            }

        async def action(self, name, *_args, **_kwargs):
            if name == "find_walkable_escape":
                return None
            if name == "item_cooldowns":
                return {8690: {"remaining_ms": 1000}}
            assert name == "unstuck"
            self.x = 8
            return {"result": "teleported"}

    ctx = Context()
    assert asyncio.run(recover_geometry(ctx)).status == "needs_replan"
    assert ctx.x == 0
    assert asyncio.run(unstuck(ctx)).status == "done"
    assert ctx.x == 8


def test_blocked_route_never_spends_a_ready_hearthstone():
    async def action(name, *args):
        assert name == "find_walkable_escape"
        return None

    ctx = SimpleNamespace(
        action=action,
        snapshot=lambda: dict(
            character=dict(alive=True, map_id=0, position=dict(x=0, y=0, z=0)),
            inventory=[dict(entry=6948, guid="stone")],
        ),
    )
    assert asyncio.run(recover_geometry(ctx)).status == "needs_replan"


def test_unreachable_destination_does_not_discard_a_walkable_exit():
    class Nav:
        async def anearest(self, map_id, wanted, search):
            return wanted

        async def apath(self, map_id, start, end):
            return SimpleNamespace(
                status="partial" if end == destination else "complete", points=[start, end]
            )

    destination = (90, 0, 0)
    pos = SimpleNamespace(x=0, y=0, z=0, orientation=0)
    client = SimpleNamespace(map_id=1, position=pos, navigator=Nav(), terrain_water=None)
    api = PlayerAPI(client)
    api.events = lambda *a: []

    def snapshot():
        return dict(character=dict(map_id=1, alive=True, position=vars(pos)), inventory=[])

    async def action(name, *args, **kw):
        if name == "move_to":
            pos.x, pos.y, pos.z = args
            return {"result": "arrived"}
        assert name in ("find_walkable_escape", "can_route_to")
        return await getattr(api, name)(*args)

    ctx = SimpleNamespace(inputs=dict(destination=destination), snapshot=snapshot, action=action)
    result = asyncio.run(recover_geometry(ctx))
    assert result.status == "done" and "onward route" in result.reason
    assert abs(pos.x) >= 12


def test_unstuck_cooldown_and_rejection_are_distinct_from_a_timeout():
    journal = Journal()
    sent = []

    async def say(message):
        sent.append(message)
        journal.record("action_failed", spell=7355, reason="not_ready")

    async def wait_until(done, timeout):
        assert done()
        return True

    client = SimpleNamespace(
        journal=journal,
        say=say,
        wait_until=wait_until,
        _transport=None,
        cooldown=lambda spell: {"remaining_ms": 200},
    )
    api = PlayerAPI(client)
    api.snapshot = lambda: dict(character={"alive": True})
    assert "cooldown" in asyncio.run(api.unstuck())["reason"]
    assert not sent
    client.cooldown = lambda spell: {}
    assert asyncio.run(api.unstuck())["reason"] == "not_ready"
    assert sent == [".start"]


def test_short_walk_inside_disconnected_pocket_does_not_count_as_escape():
    class Nav:
        exit = False

        async def anearest(self, map_id, wanted, search):
            return wanted

        async def apath(self, map_id, start, end):
            if math.dist(start, end) < 50 or self.exit and end[0] > 100:
                return SimpleNamespace(status="complete", points=[start, end])
            return SimpleNamespace(status="partial", points=[start, (33, 0, 0)])

    pos = SimpleNamespace(x=0, y=0, z=0, orientation=0)
    nav = Nav()
    api = PlayerAPI(SimpleNamespace(map_id=0, position=pos, navigator=nav, terrain_water=None))
    api.events = lambda *a: [dict(result="no_path")] * 3
    assert asyncio.run(api.find_walkable_escape()) is None
    nav.exit = True
    assert asyncio.run(api.find_walkable_escape()) is not None


def test_moving_around_inside_a_small_pocket_can_still_warrant_an_exit_probe():
    history = []
    for heading, x in (("N", 40), ("SE", 10), ("W", -15)):
        history.extend(
            [
                dict(
                    action="move_by_bearing",
                    args={"heading": heading},
                    position=[x, 0],
                    result="partial",
                ),
                dict(
                    action="explore_for",
                    position=[x, 0],
                    result="No reachable search viewpoint nearby.",
                ),
            ]
        )
    assert blocked_routes(dict(x=-15, y=0), history)
    assert not blocked_routes(dict(x=115, y=0), history)
    assert not blocked_routes(dict(x=-15, y=0), history[:-2])

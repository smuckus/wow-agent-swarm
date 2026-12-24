import asyncio

from wowswarm.runtime.navigation_recovery import (
    blocked_routes,
    recover_geometry,
    repeats_blocked_route,
)


def test_blocked_routes_requires_route_failure_and_constrained_movement():
    stuck = {"action": "goto", "position": [10, 10], "result": "no route"}
    partial = {"action": "scout", "position": [15, 12], "result": "partial"}
    miss = {"action": "search", "position": [10, 10], "result": "Reached 0 of 0 waypoints."}
    assert blocked_routes({"x": 10, "y": 10}, [stuck, miss, partial])
    assert not blocked_routes({"x": 10, "y": 10}, [miss, partial, miss])
    assert not blocked_routes({"x": 30, "y": 10}, [stuck] * 5)


def test_repeated_route_detects_alternate_approach_but_allows_a_new_search_heading():
    old_route = {"action": "engage_combat", "args": {"target": "Nightsaber"}}
    assert repeats_blocked_route("goto", {"target": "nightsaber"}, [old_route])
    assert not repeats_blocked_route("goto", {"target": "Boar"}, [old_route])
    search = {"target": "Nightsaber", "heading": "N"}
    assert not repeats_blocked_route("search", search, [old_route])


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

    assert asyncio.run(recover_geometry(Context())).status == "done"


def test_geometry_recovery_checks_that_relocation_reconnects_the_goal():
    class Context:
        inputs = {"destination": (130, 0, 0)}
        x = 0

        def snapshot(self):
            return {
                "character": {
                    "map_id": 0,
                    "alive": True,
                    "position": {
                        "x": self.x,
                        "y": 0,
                        "z": 0,
                    },
                },
                "inventory": [],
            }

        async def action(self, name, *args):
            if name == "find_walkable_escape":
                assert args == (self.inputs["destination"],)
                return None
            if name == "unstuck":
                self.x = 18
                return {"result": "teleported"}
            assert name == "can_route_to" and args == (self.inputs["destination"],)
            return False

    result = asyncio.run(recover_geometry(Context()))
    assert result.status == "needs_replan"
    assert "route remains blocked" in result.reason

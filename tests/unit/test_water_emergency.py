import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.evaluation.survival import SurvivalPolicy


@pytest.mark.parametrize(
    "breath,damage,point",
    [
        ({"seconds_to_empty": 1}, None, (5, 4, 3)),
        (None, {"damage_type": "drowning", "damage": 20, "age_seconds": 0.5}, None),
    ],
)
def test_water_escape_requires_a_request_and_a_reachable_shore(breath, damage, point):
    from wowswarm.runtime.navigation_recovery import leave_water

    async def scenario():
        search_calls, moves, logs = [], [], []
        snapshot = {
            "character": {"alive": True, "map_id": 1, "position": dict(x=0, y=0, z=0)},
            "breath": breath,
            "environmental_damage": damage,
            "nearby": [],
        }

        async def find():
            search_calls.append(True)
            return point

        async def move(*destination):
            moves.append(destination)
            return {"result": "arrived"}

        player = SimpleNamespace(snapshot=lambda **_: snapshot, find_dry_escape=find, move_to=move)
        policy = SurvivalPolicy(player, None, lambda kind, **data: logs.append((kind, data)))
        assert await policy.defend(None, None) is None
        assert not search_calls and not moves and not logs

        async def action(name, *args):
            return await getattr(player, name)(*args)

        result = await leave_water(SimpleNamespace(snapshot=player.snapshot, action=action))
        assert search_calls == [True]
        assert moves == ([point] if point else [])
        assert result.status == ("done" if point else "needs_replan")

    asyncio.run(scenario())


def test_map_change_during_pathfinding_invalidates_water_escape():
    from wowswarm.runtime.navigation_recovery import leave_water

    state = {"character": {"alive": True, "map_id": 1, "position": dict(x=0, y=0, z=0)}}

    async def action(name):
        assert name == "find_dry_escape"
        state["character"]["map_id"] = 2
        return (5, 4, 3)

    assert (
        asyncio.run(leave_water(SimpleNamespace(snapshot=lambda: state, action=action))).status
        == "needs_replan"
    )

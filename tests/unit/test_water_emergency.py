import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.evaluation.survival import SurvivalPolicy


@pytest.mark.parametrize(
    ("breath", "damage", "point", "searched"),
    [
        ({"seconds_to_empty": 12}, None, (5, 4, 3), True),
        (None, {"damage_type": "drowning", "damage": 20, "age_seconds": 0.5}, (5, 4, 3), True),
        ({"seconds_to_empty": 10}, None, None, True),
        ({"seconds_to_empty": 22}, None, None, False),
        (
            {"seconds_to_empty": None},
            {"damage_type": "drowning", "damage": 20, "age_seconds": 1},
            None,
            False,
        ),
        (None, {"damage_type": "fall", "damage": 20, "age_seconds": 0.5}, None, False),
        (None, {"damage_type": "drowning", "damage": 20, "age_seconds": 4}, None, False),
    ],
)
def test_standing_policy_leaves_water_during_planner_wait_if_a_dry_point_is_known(
    breath, damage, point, searched
):
    async def scenario():
        search_calls, moves, logs = [], [], []
        snapshot = {
            "character": {"alive": True, "map_id": 1, "position": dict(x=0, y=0, z=0)},
            "breath": breath,
            "environmental_damage": damage,
            "nearby": [],
        }
        reply = asyncio.get_running_loop().create_future()

        async def find():
            search_calls.append(True)
            if point is None:
                reply.set_result(None)
            return point

        async def move(*destination):
            moves.append(destination)
            reply.set_result(None)
            return {"result": "arrived"}

        player = SimpleNamespace(snapshot=lambda **_: snapshot, find_dry_escape=find, move_to=move)
        policy = SurvivalPolicy(player, None, lambda kind, **data: logs.append((kind, data)))
        if not searched:
            asyncio.get_running_loop().call_soon(reply.set_result, None)
        acted = await policy.while_pending(reply, None, None)
        assert bool(search_calls) == searched
        assert bool(acted) == bool(point)
        if point:
            assert moves == [point]
            assert [(kind, row["action"]) for kind, row in logs] == [
                ("local_tactic", "leave_water"),
                ("local_result", "leave_water"),
            ]
        else:
            assert not moves and not logs

    asyncio.run(scenario())


def test_surface_during_pathfinding_invalidates_water_escape():
    async def scenario():
        state = {
            "character": {"alive": True, "map_id": 1},
            "breath": {"seconds_to_empty": 9},
            "nearby": [],
        }

        async def find():
            state["breath"] = {"seconds_to_empty": None}
            return (5, 4, 3)

        player = SimpleNamespace(snapshot=lambda **_: dict(state), find_dry_escape=find)
        policy = SurvivalPolicy(player, None, lambda *_args, **_kwargs: None)
        assert await policy.defend(None, None) is None

    asyncio.run(scenario())

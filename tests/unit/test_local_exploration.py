"""Local search must work with no target database, image model or quest script."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from wowswarm.client.client import _route_guard, guard_route
from wowswarm.runtime.exploration import Exploration, SearchState, cell
from wowswarm.runtime.search_map import SearchMap

HERE = (0, 0, 0)
WEST = (0, 100, 0)
EAST = (0, -100, 0)


def snapshot():
    return {
        "character": {"map_id": 0, "alive": True, "position": {"x": 0, "y": 0, "z": 0}},
        "nearby": [],
        "quest_log": {},
        "quests": {},
        "journal_id": "session",
        "event_sequence": 0,
    }


def terrain():
    player = Mock()
    player.events.return_value = []
    player.nearby_roads.return_value = {}
    player.terrain_visibility = AsyncMock(side_effect=lambda eye, points: [True] * len(points))
    player.walkable_route = AsyncMock(side_effect=lambda p, **kwargs: [HERE, p])
    return player


def test_scans_require_visibility_are_soft_and_survive_restart(tmp_path):
    player = terrain()
    file = tmp_path / "exploration.json"
    engine = Exploration(player, file)
    state = engine.state((0, 5, "wolf"), HERE[:2])
    visible = (0, 30, 0)
    behind_wall = (0, -30, 0)
    player.terrain_visibility = AsyncMock(return_value=[True, False])
    asyncio.run(engine.finish(state, WEST, [visible, behind_wall, WEST], [HERE]))
    restored = Exploration(player, file)
    state = restored.state((0, 5, "wolf"), WEST[:2])
    assert state.misses == {cell(visible): 1}
    assert state.steps == 1 and tuple(state.origin) == HERE[:2]
    assert 0 < state.weight(visible, None) < state.weight(behind_wall, None)
    assert cell((0, 30, 20)) not in state.misses
    for key in ((1, 5, "wolf"), (0, 7, "wolf"), (0, 5, "bear")):
        assert not restored.state(key, HERE[:2]).misses


def test_bearing_prefers_new_ground_but_never_forces_an_unreachable_route():
    player = terrain()
    engine = Exploration(player)
    engine._ground = AsyncMock(return_value=[EAST, WEST])
    state = SearchState(HERE[:2])

    def choose():
        return asyncio.run(engine.propose(snapshot(), state, (0, 1)))

    assert choose()[0] == WEST
    player.walkable_route.side_effect = lambda p, **kw: [HERE, EAST] if p == EAST else None
    assert choose()[0] == EAST
    state.recent.append(cell(EAST))
    assert choose() is None


def test_search_uses_route_risk_and_updates_beliefs_from_new_evidence():
    risk = Mock()
    risk.estimate.side_effect = lambda snap, route: {"extra_pull": float(route[-1] == WEST)}
    engine = Exploration(terrain(), risk=risk)
    engine._ground = AsyncMock(return_value=[WEST, EAST])
    state = SearchState(HERE[:2])

    def choose():
        return asyncio.run(engine.propose(snapshot(), state, None))[0]

    assert choose() == EAST
    state.eliminate([EAST])
    assert choose() == WEST
    state.sighting = EAST
    assert choose() == EAST


def test_questless_search_stops_on_observation_without_disabling_outer_guard(tmp_path):
    player = terrain()
    search = SearchMap(player, tmp_path / "map.json", local_exploration=True)
    search.exploration._ground = AsyncMock(return_value=[WEST])
    data = snapshot()
    player.snapshot.return_value = data
    outer = Mock(return_value=None)
    on_start = Mock()

    async def action(name, *destination, **kwargs):
        assert name == "move_to" and destination == WEST
        check, started = _route_guard.get()
        assert check([HERE, WEST]) is None
        started([HERE, WEST])
        data["nearby"].append({"name": "Scout", "position": {"x": 2, "y": 64, "z": 0}})
        assert "observed" in check([WEST])
        return {"result": "interrupted"}

    ctx = SimpleNamespace(inputs={"target": "scout"}, snapshot=player.snapshot, action=action)
    with guard_route(outer, on_start=on_start):
        result = asyncio.run(search.search(ctx))
    assert outer.call_count == 2
    on_start.assert_called_once_with([HERE, WEST])
    assert result.status == "done" and "observed" in result.reason
    assert search.learning is None and search.learner is None
    restored = Exploration(player, tmp_path / "exploration.json")
    state = restored.state((0, None, "scout"), HERE[:2])
    assert tuple(state.sighting) == (2, 64, 0)
    assert not state.steps and not state.misses


@pytest.mark.parametrize("change", ["combat", "map", "death", "seen", "moved"])
def test_recheck_after_navigation_before_moving(change):
    player = terrain()
    search = SearchMap(player, local_exploration=True)
    before = snapshot()
    after = snapshot()
    if change == "combat":
        after["character"]["in_combat"] = True
    if change == "death":
        after["character"]["alive"] = False
    if change == "map":
        after["character"]["map_id"] = 1
    if change == "seen":
        after["nearby"].append({"name": "SCOUT"})
    if change == "moved":
        after["character"]["position"]["x"] = 50
    search.exploration.propose = AsyncMock(return_value=(WEST, [WEST]))
    ctx = SimpleNamespace(
        inputs={"target": "Scout"},
        action=AsyncMock(),
        snapshot=Mock(side_effect=[before, before, after]),
    )
    result = asyncio.run(search.search(ctx))
    assert result.status == ("done" if change == "seen" else "needs_replan")
    ctx.action.assert_not_called()


def test_no_route_to_best_viewpoint_does_not_hide_neighbor_behind_ridge():
    player = terrain()
    engine = Exploration(player)
    reachable = (0, 125, 0)
    # Too close to the preferred point for the first diverse shortlist.
    engine._ground = AsyncMock(return_value=[WEST, reachable])
    player.walkable_route.side_effect = lambda p, **kw: [HERE, p] if p == reachable else None
    dest, _ = asyncio.run(engine.propose(snapshot(), SearchState(HERE[:2]), None))
    assert dest == reachable
    assert [call.args[0] for call in player.walkable_route.await_args_list] == [WEST, reachable]

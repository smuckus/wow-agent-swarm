"""Local search must work with no target database, image model or quest script."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from wowswarm.client.client import _route_guard, guard_route
from wowswarm.runtime.exploration import Exploration, SearchState, cell
from wowswarm.runtime.search_map import SearchMap
from wowswarm.runtime.spatial import Hypotheses, Region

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
    assert cell(behind_wall) not in state.misses
    assert restored.state((0, 7, "wolf", "attackable"), HERE[:2]).misses == state.misses
    assert cell((0, 30, 20)) not in state.misses
    for key in ((1, 5, "wolf"), (0, 5, "bear")):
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


def test_search_updates_beliefs_from_new_evidence():
    engine = Exploration(terrain())
    engine._ground = AsyncMock(return_value=[WEST, EAST])
    state = SearchState(HERE[:2])

    def choose():
        return asyncio.run(engine.propose(snapshot(), state, None))[0]

    initial = choose()
    state.eliminate([initial])
    assert choose() != initial
    state.sighting = initial
    assert choose() == initial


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


def test_hypotheses_are_relative_to_giver_and_reweighted_after_restart(tmp_path):
    path = tmp_path / "exploration.json"
    key = (0, 77, "messenger")
    data = snapshot()
    data["quests"][77] = {"details": "Follow the southern road from the village."}
    data["character"]["position"]["y"] = 80
    engine = Exploration(terrain(), path)
    state = engine.state(key, HERE[:2])
    model = state.hypotheses = Hypotheses()
    assert model.choose(data, state.origin, key, False) is None
    near = model.choose(data, state.origin, key, True)
    assert near.road and near.center == pytest.approx((-220, 0))
    assert len(model.regions) > 1
    # A blocked path doesn't mean the region was inspected.
    model.update([], blocked=True)
    assert near.searched == 0
    alternative = model.choose(data, state.origin, key, True)
    assert alternative is not near
    model.update([(*alternative.center, 0)])
    engine.save()
    loaded = Exploration(terrain(), path)
    restored = loaded.state(key, WEST[:2])
    assert restored.hypotheses == model
    assert restored.hypotheses.choose(data, restored.origin, key, True) == alternative
    assert loaded.state((0, 77, "someone else"), HERE[:2]).hypotheses is None


def test_named_sign_refines_direction_only_for_relevant_quest_and_map():
    data = snapshot()
    key = (0, 77, "messenger")
    data["quests"][77] = {"details": "Take the road east out of Crossroads to the Harbor."}
    data["character"]["location"] = {"subzone": "Crossroads"}
    model = Hypotheses()
    assert model.choose(data, HERE[:2], key, True).evidence == "east"
    data["character"]["position"]["y"] = -300
    post = {"x": 0, "y": -310, "o": 0}
    details = {"sign_position": post, "display_id": 26, "name": "Harbor"}
    sign = {
        "source": {"map_id": 1},
        "sources": ["world_sign"],
        "evidence": [{"source": "world_sign", "details": details}],
    }
    data["travel"] = {"connections": [sign]}
    assert model.choose(data, HERE[:2], key, True).evidence == "east"
    sign["source"]["map_id"] = 0
    details["name"] = "Arbor"
    assert model.choose(data, HERE[:2], key, True).evidence == "east"
    details["name"] = "Harbor"
    details["display_id"] = 309
    chosen = model.choose(data, HERE[:2], key, True)
    assert chosen.evidence == "sign Harbor N" and chosen.center == (220, -310)
    # Passing out of view of the post must not lose the new direction.
    data.pop("travel")
    assert model.choose(data, HERE[:2], key, True) == chosen
    assert not any("Crossroads" in r.evidence for r in model.regions.values())


def test_contact_overrides_an_uncertain_region_without_inventing_a_sighting():
    data = snapshot()
    key = (0, 77, "messenger")
    data["quests"][77] = {"details": "Travel west."}
    model = Hypotheses()
    data["minimap_turn_ins"] = [dict(name="Other", bearing="E", approx_yards=35)]
    prior = model.choose(data, HERE[:2], key, True)
    assert prior.evidence == "west"
    data["minimap_turn_ins"].append(dict(name="Messenger", bearing="N", approx_yards=70))
    data["minimap_turn_ins"][-1]["approx_vertical_yards"] = 55
    contact = model.choose(data, HERE[:2], key, True)
    assert contact.center == (70, 0)
    assert contact.height == 55
    assert model.active is None
    del data["minimap_turn_ins"]
    assert model.choose(data, HERE[:2], key, True) == prior


def test_remote_travel_validates_road_and_respects_exposure():
    player = terrain()
    engine = Exploration(player)
    region = Region((0, 400), "west", 1, True)
    side = (50, 100, 0)
    player.nearby_roads.return_value = {"segments": [{"points": [[0, 95], [0, 100]]}]}
    player.project_walkable = AsyncMock(return_value=WEST)
    engine._ground = AsyncMock(return_value=[side, WEST])

    def choose():
        return asyncio.run(engine.propose(snapshot(), SearchState(HERE[:2]), None, region))[0]

    assert choose() == WEST

    def choose_route(scope, state, candidates, *, search_features):
        assert search_features[WEST]["road_view"] == 1
        assert scope == "search"
        assert {p for p, *_ in candidates} == {WEST, side}
        return side

    engine.predictions = SimpleNamespace(routes=choose_route)
    player.snapshot.return_value = snapshot()
    assert choose() == side
    player.walkable_route.side_effect = lambda p, **kw: None if p == WEST else [HERE, p]
    assert choose() == side


def test_close_minimap_contact_can_be_inside_the_current_search_cell():
    player = terrain()
    near = (0, 10, 0)
    player.project_walkable = AsyncMock(return_value=near)
    engine = Exploration(player)
    engine._ground = AsyncMock(return_value=[HERE, WEST])
    state = engine.state((0, 5, "guide"), HERE[:2])
    region = Region(near[:2], "minimap", 1)
    destination, _ = asyncio.run(engine.propose(snapshot(), state, None, region))
    assert destination == near
    assert not state.sighting
    player.walkable_route = AsyncMock(side_effect=lambda p, **_: None if p == near else [HERE, p])
    destination, _ = asyncio.run(engine.propose(snapshot(), state, None, region))
    assert destination == WEST


def test_settlement_uses_own_services_and_is_available_before_gear_breaks(tmp_path):
    from wowswarm.runtime.survey import BUDGET, TownSurvey

    player = terrain()
    file = tmp_path / "exploration.json"
    view = snapshot()
    contact = dict(map_id=0, position=view["character"]["position"], npc_flags=4)
    sightings = dict(trainer=dict(contact, npc_flags=16), merchant=dict(contact, map_id=1))
    survey = TownSurvey(Exploration(player, file), sightings)
    assert not survey.available(view)
    sightings["merchant"]["map_id"] = 0
    assert survey.available(view)
    options = {}
    survey.context(view, options)
    assert options["settlement"]["action"] == "survey_services"
    assert options["settlement"]["observed"] == {"vendor": 1, "trainer": 1}
    view["character"]["in_combat"] = True
    assert not survey.available(view)
    view["character"]["in_combat"] = False
    state = survey.site(view)[-2]
    state.steps = BUDGET
    survey.engine.save()
    assert not TownSurvey(Exploration(player, file), sightings).available(view)


def test_survey_does_not_force_covered_floor_and_checks_walkability():
    player = terrain()
    engine = Exploration(player)
    outside = (60, 0, 0)
    inside = (0, 60, 0)
    engine._town_ground = AsyncMock(return_value=([outside, inside], {inside}))
    engine.visible = AsyncMock(side_effect=lambda eye, points: [eye] if eye in points else [])
    assert (
        asyncio.run(engine.propose(snapshot(), SearchState(HERE[:2]), None, town=HERE))[0]
        == outside
    )
    player.walkable_route = AsyncMock(
        side_effect=lambda p, **kw: None if p == outside else [HERE, p]
    )
    assert (
        asyncio.run(engine.propose(snapshot(), SearchState(HERE[:2]), None, town=HERE))[0] == inside
    )


def test_survey_detects_new_service_only_from_visible_units():
    from wowswarm.runtime.survey import TownSurvey

    view = snapshot()
    contact = dict(map_id=0, position=view["character"]["position"], npc_flags=4)
    engine = Exploration(terrain())
    survey = TownSurvey(engine, dict(first=contact, second=contact))
    engine.propose = AsyncMock(return_value=(WEST, [WEST]))

    async def action(action, *args, **kw):
        assert action == "move_to"
        view["character"]["position"] = dict(x=0, y=100, z=0)
        view["nearby"] = [
            dict(name="New", alive=True, npc_flags=16388),
            dict(name="Hidden", alive=True, npc_flags=4, interactable=False),
        ]
        return {"result": "arrived"}

    result = asyncio.run(survey.run(SimpleNamespace(snapshot=lambda **kw: view, action=action)))
    assert (
        result.status == "done"
        and "New (repair)" in result.reason
        and "Hidden" not in result.reason
    )


def test_lone_merchant_is_a_clue_before_other_services_are_discovered():
    from wowswarm.runtime.survey import TownSurvey

    view = snapshot()
    contact = dict(map_id=0, position=view["character"]["position"], npc_flags=4)
    survey = TownSurvey(Exploration(terrain()), dict(merchant=contact))
    options = {}
    survey.context(view, options)
    assert options["settlement"]["evidence"] == "single merchant"
    assert options["settlement"]["observed"] == {"vendor": 1}
    assert survey.available(view)


def test_unreachable_survey_cools_down_by_location_across_restart(tmp_path):
    from wowswarm.runtime.survey import TownSurvey

    view = snapshot()
    contact = dict(map_id=0, position=dict(x=0, y=0, z=0), npc_flags=4)
    path = tmp_path / "history.json"
    survey = TownSurvey(Exploration(terrain(), path), dict(merchant=contact))
    survey.engine.propose = AsyncMock(return_value=None)
    result = asyncio.run(survey.run(SimpleNamespace(snapshot=lambda **kw: view)))
    assert result.status == "needs_replan"
    restored = TownSurvey(Exploration(terrain(), path), dict(merchant=contact))
    assert not restored.available(view)
    view["character"]["position"]["x"] = 15
    assert not restored.available(view)
    view["character"]["position"]["x"] = 60
    assert restored.available(view)


def test_directional_search_uses_moving_preference_until_contact():
    search = SearchMap(terrain(), local_exploration=True)
    state = snapshot()
    search.exploration.propose = AsyncMock(return_value=None)
    ctx = SimpleNamespace(
        inputs=dict(target="Guide", heading="E", prefer_road=True),
        snapshot=Mock(return_value=state),
        action=AsyncMock(),
    )

    def preference():
        asyncio.run(search.search(ctx))
        return search.exploration.propose.call_args.args[-1]

    first = preference()
    state["character"]["position"]["y"] = -75
    second = preference()
    assert first.road and second.road
    assert second.center[1] == pytest.approx(first.center[1] - 75)
    state["minimap_turn_ins"] = [dict(name="Guide", bearing="N", approx_yards=60)]
    contact = preference()
    assert contact.evidence == "minimap" and contact.center == (60, -75)
    ctx.action.assert_not_called()
    state["character"]["location"] = dict(subzone="Crossing")
    ctx.inputs.update(target="Crossing")
    assert asyncio.run(search.search(ctx)).reason == "Search area reached."


def test_off_road_search_can_rejoin_an_observed_road_ahead():
    player = terrain()
    search = SearchMap(player, local_exploration=True)
    state = snapshot()
    state["travel"] = {"connections": [{"mode": "road"}]}
    player.observed_road_polylines.return_value = [[(10, 35), (120, 0)], [(-50, 80), (-125, 95)]]
    assert search._directed_region(state, "S", False).evidence == "proposed bearing"
    player.observed_road_polylines.assert_not_called()
    region = search._directed_region(state, "S", True)
    assert region.center == (-125, 95) and region.evidence == "observed road"
    player.observed_road_polylines.assert_called_once_with(0, state["travel"])
    state["character"]["position"].update(x=-125, y=95)
    assert search._directed_region(state, "S", True).evidence == "proposed bearing"
    state["character"]["position"].update(x=-195)
    assert search._directed_region(state, "S", True).evidence == "proposed bearing"


def test_remote_sighting_guides_transit_over_already_checked_ground():
    player = terrain()
    engine = Exploration(player)
    engine._ground = AsyncMock(return_value=[EAST, WEST])
    state = SearchState(EAST[:2], sighting=(0, 550, 0))
    for _ in range(3):
        state.eliminate([WEST])
    # No new cells on the outward path. The original clue points back east.
    assert asyncio.run(engine.propose(snapshot(), state, (0, -1)))[0][1] >= 100
    assert not asyncio.run(engine.finish(state, WEST, [WEST], [WEST]))
    assert asyncio.run(engine.finish(state, EAST, [EAST], [EAST]))


def test_remote_sighting_can_follow_validated_detour_instead_of_walking_into_wall():
    player = terrain()
    engine = Exploration(player)
    engine._ground = AsyncMock(return_value=[WEST, EAST])
    detour = (110, 0, 0)
    sighting = (0, 480, 0)
    player.walkable_route.side_effect = lambda p, **kw: (
        [HERE, detour, sighting] if p == sighting else [HERE, p]
    )
    state = SearchState(HERE[:2], sighting=sighting)
    destination, _ = asyncio.run(engine.propose(snapshot(), state, None))
    assert destination[0] >= 100
    assert sum(c * c for c in destination) <= 145**2


def test_quest_bearing_uses_the_same_origin_across_a_lateral_detour():
    player = terrain()
    search = SearchMap(player, local_exploration=True, hierarchical_search=True)
    data = snapshot()
    data["quest_log"][7] = {}
    data["quests"][7] = dict(title="Delivery")
    data["character"]["position"]["y"] = -90
    player.snapshot.return_value = data
    search.exploration.propose = AsyncMock(return_value=None)
    ctx = SimpleNamespace(
        inputs=dict(target="Pass", target_kind="area", heading="S", from_origin=True),
        snapshot=player.snapshot,
    )
    asyncio.run(search._explore(ctx, (0, 7, "pass"), "Pass", HERE[:2], None))
    region = search.exploration.propose.await_args.args[-1]
    assert region.center[0] < 0
    assert region.center[1] == pytest.approx(0)


def test_corpse_search_stops_only_on_dead_contact_and_keeps_its_own_coverage():
    player = terrain()
    search = SearchMap(player, local_exploration=True)
    data = snapshot()
    player.snapshot.return_value = data
    data["nearby"] = [dict(type="creature", name="Wolf", guid="0x1", alive=False)]
    search.exploration.propose = AsyncMock(return_value=None)
    ctx = SimpleNamespace(
        inputs=dict(target="Wolf", target_kind="attackable"), snapshot=player.snapshot
    )
    assert asyncio.run(search.search(ctx)).status == "needs_replan"
    ctx.inputs["target_kind"] = "corpse"
    assert asyncio.run(search.search(ctx)).status == "done"
    assert len(search.exploration.states) == 2
    search.exploration.propose.assert_awaited_once()


def test_world_sighting_seeds_later_search_and_survives_empty_view(tmp_path):
    player = terrain()
    engine = Exploration(player, tmp_path / "exploration.json")
    engine.sightings = {"scout": dict(map_id=0, position=dict(x=0, y=60, z=0))}
    engine._ground = AsyncMock(return_value=[EAST, (0, 60, 0)])
    state = engine.state((0, 7, "scout", "attackable"), HERE[:2])
    asyncio.run(engine.propose(snapshot(), state, None))
    assert state.sighting == (0, 60, 0)
    engine.save()
    restored = Exploration(player, engine.path)
    restored.sightings = engine.sightings
    assert restored.state((0, 8, "scout"), HERE[:2]).sighting == state.sighting
    assert restored.state((1, 7, "scout"), HERE[:2]).sighting is None


def test_search_interruption_records_traveled_ground_only():
    player = terrain()
    search = SearchMap(player, local_exploration=True)
    data = snapshot()
    player.snapshot.return_value = data
    state = SearchState(HERE[:2])

    async def move(*args, **kwargs):
        check, _ = _route_guard.get()
        assert check([]) is None
        data["character"]["in_combat"] = True
        assert check([])
        return {"result": "interrupted"}

    ctx = SimpleNamespace(snapshot=player.snapshot, action=move)
    result = asyncio.run(search._local_leg(ctx, (0, None, "scout"), WEST, state, [HERE, WEST]))
    assert result.status == "needs_replan"
    assert cell(HERE) in state.misses
    assert cell(WEST) not in state.misses and not state.recent


def test_rechecking_empty_terrain_is_not_progress():
    player = terrain()
    search = SearchMap(player, local_exploration=True)
    player.snapshot.return_value = snapshot()
    state = SearchState(HERE[:2])
    state.eliminate([HERE])
    ctx = SimpleNamespace(
        snapshot=player.snapshot, action=AsyncMock(return_value={"result": "arrived"})
    )
    result = asyncio.run(search._local_leg(ctx, (0, None, "scout"), HERE, state, [HERE]))
    assert result.status == "needs_replan"

import asyncio
from types import SimpleNamespace

import pytest

from wowswarm.client.objects import Position
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.navigation import NavigationError, Path
from wowswarm.player import PlayerAPI
from wowswarm.runtime.route_risk import RouteRisk


def position(x, y=0, z=0):
    return {"x": x, "y": y, "z": z}


def escape_snapshot():
    return {
        "character": {
            "guid": "self",
            "alive": True,
            "in_combat": True,
            "position": position(0),
            "level": 5,
            "health": 35,
            "max_health": 100,
        },
        "nearby": [
            {
                "guid": "original",
                "target": "self",
                "type": "creature",
                "alive": True,
                "position": position(-4),
                "level": 5,
                "static_faction_reaction": "hostile",
            },
            {
                "guid": "guard",
                "name": "Den Grunt",
                "type": "creature",
                "alive": True,
                "position": position(22, 32),
                "level": 17,
                "static_faction_reaction": "hostile",
            },
        ],
    }


def test_polyline_exposure_depends_on_reaction_relative_level_and_the_existing_attacker():
    snapshot = escape_snapshot()
    model = RouteRisk()
    straight = [(0, 0, 0), (42, 0, 0)]
    bend = [(0, 0, 0), (18, 28, 0), (42, 0, 0)]
    exposed = model.estimate(snapshot, bend)
    safe = model.estimate(snapshot, straight)
    assert exposed["exposed_hostiles"] == 1
    assert safe["exposed_hostiles"] == 0
    assert exposed["extra_pull"] > safe["extra_pull"]
    assert exposed["clearance"] < safe["clearance"]

    grunt = snapshot["nearby"][1]
    grunt["position"] = position(20, 26)
    high_level = model.estimate(snapshot, straight)
    grunt["level"] = 5
    assert high_level["extra_pull"] > model.estimate(snapshot, straight)["extra_pull"]
    grunt["static_faction_reaction"] = "friendly"
    assert model.estimate(snapshot, bend)["exposed_hostiles"] == 0
    snapshot["nearby"] = snapshot["nearby"][:1]
    toward_attacker = [(0, 0, 0), (-10, 0, 0)]
    assert model.estimate(snapshot, toward_attacker)["exposed_hostiles"] == 0
    assert model.estimate(snapshot, toward_attacker)["clearance"] < safe["clearance"]


def test_retreat_outcomes_learn_only_from_the_relevant_leg_and_life():
    snapshot = escape_snapshot()
    path = [(0, 0, 0), (42, 0, 0)]
    model = RouteRisk()
    before = model.estimate(snapshot, path)
    features = model.features(snapshot, path)
    record = {
        "retreat_legs": [
            {
                "route_features": features,
                "at": 6.0,
                "known_attackers": ["original"],
                "preceding_deaths": 0,
            },
            {
                "route_features": dict(features, attacker_count=5),
                "at": 9.0,
                "known_attackers": ["original", "guard"],
                "preceding_deaths": 0,
            },
        ],
        "attacker_at": {"original": 1.0, "guard": 7.0},
        "deaths": [{"at": 10.0}],
        "survived_clearance": True,
        "clearance_at": 24.0,
        "duration_seconds": 45.0,
    }
    model.update(record)
    after = model.estimate(snapshot, path)
    assert after["extra_pull"] > before["extra_pull"]
    assert after["extra_support"] == pytest.approx(1.0, abs=0.0001)
    assert after["clearance_support"] < 0.0001
    final_leg = model.estimate_features(record["retreat_legs"][-1]["route_features"])
    assert final_leg["clearance_support"] == 1.0
    assert final_leg["clearance"] < model.estimate_features(features)["clearance"]


def test_censored_or_frozen_routes_do_not_supply_negative_outcomes():
    snapshot = escape_snapshot()
    path = [(0, 0, 0), (42, 0, 0)]
    model = RouteRisk()
    record = {
        "retreat_legs": [{"route_features": model.features(snapshot, path), "at": 6.0}],
        "learnable": False,
        "clearance_at": 12.0,
        "survived_clearance": True,
        "duration_seconds": 45.0,
    }
    model.update(record)
    model.update(dict(record, learnable=True, clearance_at=None, survived_clearance=False))
    assert model.estimate(snapshot, path)["support"] == 0.0

    model.update(dict(record, learnable=True))
    result = model.estimate(snapshot, path)
    assert result["extra_support"] == result["clearance_support"] == 1.0


def test_retreat_chooses_a_safe_reachable_leg_over_a_detour_past_the_grunt():
    async def scenario():
        snapshot = escape_snapshot()
        blocked = (44, -4, 0)
        detour = (42, 0, 0)
        escape = (0, -35, 0)
        skill = QuestSkills({})
        skill.rank_retreat_points = lambda *_: [blocked, detour, escape]
        skill.route_risk = RouteRisk()
        decisions = []
        skill.audit_escape = lambda kind, **data: decisions.append((kind, data))
        moves = []

        async def preview(options, *, max_yards):
            assert set(options) == {blocked, detour, escape}
            assert max_yards == 45
            return {
                blocked: None,
                detour: [(0, 0, 0), (18, 28, 0), (25, 25, 0)],
                escape: [(0, 0, 0), escape],
            }

        async def action(name, *args, **kwargs):
            if name == "move_to":
                moves.append(args)
                snapshot["character"].update(in_combat=False, position=position(*args))
                snapshot["nearby"] = []
            return {"result": "arrived"}

        skill.preview_retreat_routes = preview
        ctx = SimpleNamespace(snapshot=lambda **_: snapshot, action=action)
        assert (await skill.retreat(ctx)).status == "done"
        assert moves == [escape]
        kind, audit = decisions[0]
        assert kind == "escape_ranking"
        assert audit["blocked"] == [blocked]
        assert audit["selected"] == audit["without_experience"] == escape
        assert all(option["estimate"] == option["prior"] for option in audit["options"])

    asyncio.run(scenario())


def test_preview_clips_navmesh_paths_and_distinguishes_blocked_and_unknown():
    async def scenario():
        start, blocked, unavailable, detour = (0, 0, 0), (20, 0, 0), (0, 20, 0), (40, 0, 0)

        async def apath(map_id, origin, destination, *, timeout):
            assert map_id == 7
            assert origin == start
            assert timeout < 0.3
            if destination == blocked:
                return Path("no_path")
            if destination == unavailable:
                raise NavigationError("unavailable")
            return Path("complete", [start, (0, -20, 0), (40, -20, 0), detour])

        player = PlayerAPI(
            SimpleNamespace(
                map_id=7, position=Position(*start), navigator=SimpleNamespace(apath=apath)
            )
        )
        results = await player.preview_retreat_routes([blocked, unavailable, detour], max_yards=45)
        assert results == {blocked: None, detour: [start, (0, -20, 0), (25, -20, 0)]}

    asyncio.run(scenario())

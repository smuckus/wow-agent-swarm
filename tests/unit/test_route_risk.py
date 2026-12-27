import asyncio
from types import SimpleNamespace

from wowswarm.client.objects import Position
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.navigation import NavigationError, Path
from wowswarm.player import PlayerAPI
from wowswarm.runtime.route_risk import _visible_risk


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
    straight = [(0, 0, 0), (42, 0, 0)]
    bend = [(0, 0, 0), (18, 28, 0), (42, 0, 0)]
    exposed = _visible_risk(snapshot, bend)
    safe = _visible_risk(snapshot, straight)
    assert exposed["exposed_hostiles"] == 1
    assert safe["exposed_hostiles"] == 0
    assert exposed["pull_pressure"] > safe["pull_pressure"]
    assert exposed["detour_fraction"] > safe["detour_fraction"]

    grunt = snapshot["nearby"][1]
    grunt["position"] = position(20, 26)
    high_level = _visible_risk(snapshot, straight)
    grunt["level"] = 5
    assert high_level["pull_pressure"] > _visible_risk(snapshot, straight)["pull_pressure"]
    grunt["static_faction_reaction"] = "friendly"
    assert _visible_risk(snapshot, bend)["exposed_hostiles"] == 0
    snapshot["nearby"] = snapshot["nearby"][:1]
    toward_attacker = [(0, 0, 0), (-10, 0, 0)]
    assert _visible_risk(snapshot, toward_attacker)["exposed_hostiles"] == 0
    assert (
        _visible_risk(snapshot, toward_attacker)["attacker_distance_gain"]
        < safe["attacker_distance_gain"]
    )


def test_retreat_compares_all_walkable_legs_including_an_exposed_detour():
    async def scenario():
        snapshot = escape_snapshot()
        blocked = (44, -4, 0)
        detour = (42, 0, 0)
        escape = (0, -35, 0)
        skill = QuestSkills({})
        skill.rank_retreat_points = lambda *_: [blocked, detour, escape]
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

        def choose(scope, state, candidates):
            assert scope == "escape"
            assert [p for p, *_ in candidates] == [detour, escape]
            return escape

        skill.predictions = SimpleNamespace(routes=choose)
        skill.preview_retreat_routes = preview
        ctx = SimpleNamespace(snapshot=lambda **_: snapshot, action=action)
        assert (await skill.retreat(ctx)).status == "done"
        assert moves == [escape]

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

from types import SimpleNamespace

from wowswarm.evaluation.survival import SurvivalPolicy
from wowswarm.runtime.encounters import EncounterRecorder


def world(tmp_path):
    char = dict(
        guid="self",
        level=5,
        alive=True,
        map_id=0,
        health=100,
        max_health=100,
        power_type="energy",
        energy=65,
        max_energy=100,
        position=dict(x=0, y=0, z=0),
    )
    units = [
        dict(
            type="creature",
            guid=str(i),
            name="Wolf",
            alive=True,
            level=5,
            static_faction_reaction="hostile",
            position=dict(x=30 + i, y=25, z=0),
            distance=40,
        )
        for i in range(2)
    ]
    snapshot = dict(character=char, nearby=units)
    player = SimpleNamespace(snapshot=lambda **_: snapshot)
    return SurvivalPolicy(player, EncounterRecorder(tmp_path), lambda *a, **k: None), snapshot


def test_assess_the_actual_route_then_recheck_for_new_hostiles(tmp_path):
    policy, snapshot = world(tmp_path)
    route = [(0, 0, 0), (60, 0, 0)]
    assert policy.route(route) is None
    assert not policy.route([route[0], (30, 23, 0), route[1]])
    assert not policy.route([route[0], (30, 30, 0), (4, 0, 0)])
    assert policy.route([route[0], (0, -42, 0), (4, 0, 0)]) is None
    assert policy.observations(snapshot)["route"]["remaining_yards"] > 84
    snapshot["nearby"][0]["level"] = 9
    snapshot["nearby"][0]["position"]["y"] = 1
    assert not policy.route(route)
    snapshot["nearby"][0]["position"]["z"] = 35
    assert not policy.route(route)
    snapshot["nearby"][0]["position"] = dict(x=2, y=0, z=0)
    assert not policy.route([(0, 0, 0), (-15, 0, 0)])


def test_policy_tracks_power_and_drops_old_exits_after_death(tmp_path):
    policy, snapshot = world(tmp_path)
    policy.remember(snapshot)
    char = snapshot["character"]
    char.update(in_combat=True, position=dict(x=15, y=0, z=0))
    units = snapshot["nearby"]
    units[0]["target"] = "self"
    choice, ctx, target = policy.contact(snapshot)
    assert choice == "fight" and target == "0"
    assert ctx.resource_fraction == 0.65 and ctx.exit_kind == "traversed"
    policy.policy = "avoid_combat"
    assert policy.disengage(snapshot)
    policy.policy = "balanced"
    units[1]["target"] = "self"
    assert not policy.disengage(snapshot)
    assert policy.contact(snapshot)[0] == "fight"
    char["alive"] = False
    policy.remember(snapshot)
    assert not policy.exits(snapshot)
    assert not policy.contact(snapshot)


def test_legal_pull_is_possible_regardless_of_pack_health_or_level(tmp_path):
    policy, snapshot = world(tmp_path)
    first, other = snapshot["nearby"]
    first.update(guid="0x01", level=3, static_faction_reaction="neutral")
    snapshot["character"].update(level=1, health=86, max_health=86)
    for hp in (86, 2):
        snapshot["character"]["health"] = hp
        assert policy.check_target(snapshot, "fight", {"target": "0x01"}) is None
        assert not policy.deferred_targets(snapshot)
    first.update(skull=True, level=None, target="self", in_combat=True)
    other.update(target="self", in_combat=True)
    assert policy.contact(snapshot)[0] == "fight"
    assert not policy.disengage(snapshot)
    route = [(0, 0, 0), (31, 0, 0), (30, 25, 0)]
    assert policy.route(route, escaping=True) is None
    assert policy.observations(snapshot)["route"]["exposed_to"]

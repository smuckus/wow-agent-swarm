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
    assert "Defer" in policy.route([route[0], (30, 23, 0), route[1]])
    assert "Defer" in policy.route([route[0], (30, 30, 0), (4, 0, 0)])
    assert policy.route([route[0], (0, -42, 0), (4, 0, 0)]) is None
    assert policy.observations(snapshot)["route"]["remaining_yards"] > 84
    snapshot["nearby"][0]["level"] = 9
    snapshot["nearby"][0]["position"]["y"] = 1
    assert "Defer" in policy.route(route)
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
    assert policy.disengage(snapshot)
    assert policy.contact(snapshot)[0] == "retreat"
    char["alive"] = False
    policy.remember(snapshot)
    assert not policy.exits(snapshot)
    assert not policy.contact(snapshot)


def test_refused_pulls_reopen_when_threats_change_and_never_block_defense(tmp_path):
    policy, snapshot = world(tmp_path)
    first, other = snapshot["nearby"]
    first["guid"], other["guid"] = "0x01", "0x02"
    first["level"] = 7
    other["position"]["y"] = 0
    assert policy.check_target(snapshot, "fight", {"target": "0x01"})
    assert policy.deferred_targets(snapshot) == {"0x01"}
    assert policy.check_target(snapshot, "engage", {"target": "0x02"}) is None
    snapshot["character"]["level"] = 6
    assert not policy.deferred_targets(snapshot)
    other["position"]["y"] = 24
    assert policy.check_target(snapshot, "engage", {"target": "0x01"})
    assert policy.deferred_targets(snapshot) == {"0x01"}
    first["target"] = "self"
    snapshot["character"]["in_combat"] = True
    assert not policy.deferred_targets(snapshot)


def test_refused_route_tracks_the_exact_target_until_exposure_changes(tmp_path):
    policy, snapshot = world(tmp_path)
    a, b = snapshot["nearby"]
    a["guid"], b["guid"] = "0x01", "0x02"
    b["position"]["y"] = 0
    route = [(0, 0, 0), (31, 0, 0), (30, 25, 0)]
    assert policy.route(route, target=a["guid"])
    assert policy.deferred_targets(snapshot) == {a["guid"]}
    b["position"]["y"] = -35
    assert not policy.deferred_targets(snapshot)
    b["position"]["y"] = 0
    assert policy.route(route, target=a["guid"])
    snapshot["character"]["position"]["x"] = 10
    assert not policy.deferred_targets(snapshot)


def test_skull_with_hidden_level_is_dangerous(tmp_path):
    policy, snapshot = world(tmp_path)
    first, other = snapshot["nearby"]
    first.update(skull=True, level=None, target="self", in_combat=True)
    snapshot["character"]["in_combat"] = True
    assert policy.contact(snapshot)[0] == "retreat"

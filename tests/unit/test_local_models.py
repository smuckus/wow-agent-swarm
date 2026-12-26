import asyncio
import time

from wowswarm.dashboard.control import control_summary
from wowswarm.evaluation.survival import SurvivalPolicy
from wowswarm.runtime.encounters import EncounterLearning


def scene(combat=True, hp=59):
    return {
        "character": dict(
            guid="0x01",
            alive=True,
            health=hp,
            max_health=100,
            power_type="rage",
            rage=50,
            max_rage=100,
            in_combat=combat,
            level=6,
            map_id=1,
            position={"x": 0, "y": 0, "z": 0},
        ),
        "nearby": [
            dict(
                type="creature",
                guid="0x02",
                alive=True,
                level=3,
                distance=2,
                target="0x01" if combat else None,
                health=70,
                position={"x": 2, "y": 0, "z": 0},
            )
        ],
    }


def controller(path, **kwargs):
    learner = EncounterLearning(path, local_models=True, **kwargs)
    policy = SurvivalPolicy(None, learner, lambda *a, **kw: None, "cautious")
    return learner, policy


def test_frozen_contact_uses_reloaded_forecasts_and_reports_them(tmp_path):
    learner, policy = controller(tmp_path)
    now = time.monotonic()
    _, context, _ = policy.contact(scene())
    for i, tactic in enumerate(["fight", "retreat"] * 4):
        start = now + i * 100
        learner.observe(scene(), now=start)
        learner.choose(context, tactic, target="0x02", assigned=True, now=start)
        if tactic == "fight":
            learner.record_progress(
                "xp_gained",
                evidence={"target": "0x02", "total_exp": 30, "exp_type": "kill"},
                now=start + 10,
            )
        learner.observe(scene(False, 75), now=start + 12)
        learner.observe(scene(False, 90), now=start + 20)
        learner.observe(scene(False, 100), now=start + 65)
    asyncio.run(learner.flush())
    for enabled in (False, True):
        loaded, controller_policy = controller(tmp_path, learn=False, use_experience=enabled)
        asyncio.run(loaded.load())
        loaded.observe(scene())
        tactic, ctx, target = controller_policy.contact(scene())
        assert tactic == ("fight" if enabled else "retreat")
        controller_policy._record(ctx, tactic, "contact", target=target)
        summary = control_summary({"encounters": loaded.summary()})["encounters"]
        if enabled:
            row = summary["last_forecast"]["fight"]
            assert row["kill_seconds"] == 10 and row["ready_seconds"] == 20
            assert row["health_left"] == 0.75
            assert row["support"] == 4
            assert row["progress"] > summary["last_forecast"]["retreat"]["progress"]
            assert controller_policy.contact(scene(hp=24))[0] == "retreat"
        else:
            assert not summary.get("last_forecast")


def test_accepted_leg_captures_prior_attackers_and_updates_after_clearance(tmp_path):
    history, policy = controller(tmp_path)
    start = time.monotonic()
    state = scene()
    history.observe(state, now=start)
    tactic, ctx, target = policy.contact(state)
    policy._record(ctx, tactic, "respond", target=target)
    route = [(0, 0, 0), (-40, 0, 0)]
    history.record_retreat_leg(state, route)
    history.observe(scene(False), now=start + 8)
    history.observe(scene(False), now=start + 65)
    asyncio.run(history.flush())
    record = history._read()[0]
    assert len(record["retreat_legs"]) == 1
    assert record["retreat_legs"][0]["known_attackers"] == ["0x02"]
    assert history.models.route.estimate(state, route)["clearance_support"] == 1


def opponent(guid="0x02", *, combat=False, hp=100, entry=7):
    shot = scene(combat, hp)
    shot["nearby"][0].update(
        guid=guid,
        entry=entry,
        level=7,
        name="Guard",
        static_faction_reaction="hostile",
        distance=32,
        position={"x": 32, "y": 0, "z": 0},
    )
    return shot


def test_interventions_change_later_pulls_and_routes_after_reload(tmp_path, monkeypatch):
    learner, policy = controller(tmp_path)
    now = 0
    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: now)
        for i in range(2):
            now = i * 100
            initial = opponent(combat=True)
            learner.observe(initial)
            policy.disengage(initial)
            opening = learner.opening("contact")
            assert opening["tactic"] == "fight"
            for _ in range(2):
                now += 2
                learner.observe(
                    initial,
                    [
                        dict(kind="melee", attacker="0x01", target="0x02", damage=10),
                        dict(kind="melee", attacker="0x02", target="0x01", damage=31),
                    ],
                )
            now += 1
            assert policy.disengage(opponent(combat=True, hp=38))
            assert opening["health_at_handoff"] == 38
            now += 1
            learner.observe(initial, [dict(kind="melee", attacker="0x02", target="0x01", damage=8)])
            assert (opening["damage_taken"], opening["damage_dealt"]) == (62, 20)
            assert opening["last_hit_at"] - opening["first_hit_at"] == 2
            learner.record_progress("xp_gained", evidence={"target": "0x02", "total_exp": 10})
            now += 6
            learner.observe(opponent())
            now += 55
            learner.observe(opponent())
    asyncio.run(learner.flush())
    loaded, policy = controller(tmp_path, learn=False)
    asyncio.run(loaded.load())
    new = opponent("0x03")
    other = opponent("0x04", entry=8)["nearby"][0]
    other["position"]["x"] = -32
    new["nearby"].append(other)
    policy.player = type("Player", (), {"snapshot": lambda self, **kwargs: new})()
    assert policy.deferred_targets(new) == {"0x03"}
    assert policy.check_target(new, "fight", {"target": "0x03"})
    assert "repeated unsafe" in policy.route([(0, 0, 0), (24, 0, 0)])
    assert policy.check_target(new, "fight", {"target": "0x04"}) is None
    assert policy.route([(0, 0, 0), (-24, 0, 0)]) is None
    blocked = loaded.opening("approach")
    assert blocked["basis"] == "risk_avoidance" and blocked["without_experience"] == "proceed"
    assert blocked["alternatives"]["proceed"]["forecast"]["avoid"]
    assert (
        loaded.models.combat.enemy_difficulty(
            policy._context(new, "contact", [new["nearby"][0]]),
            loaded.models.combat.features(new, "0x03"),
        )["seconds_between_hits"]
        == 2
    )
    active = opponent("0x03", combat=True)
    assert not policy.deferred_targets(active)
    assert not policy.check_target(active, "fight", {"target": "0x03"})
    assert policy.contact(active)[0] == "retreat"
    _, fresh = controller(tmp_path, use_experience=False)
    assert not fresh.deferred_targets(new)
    assert fresh.check_target(new, "fight", {"target": "0x03"}) is None


def test_escape_receipt_can_arrive_without_work_progress(tmp_path):
    learner, policy = controller(tmp_path)
    shot = opponent(combat=True)
    _, ctx, target = policy.contact(shot)
    for i in range(3):
        now = i * 100
        learner.observe(shot, now=now)
        learner.choose(ctx, "retreat", target=target, assigned=True, now=now)
        learner.observe(opponent(), now=now + 5)
        learner.observe(opponent(), now=now + 12)
        learner._finish(now + 12, "next_approach")
    policy.contact(shot, allow_exploration=False)
    row = learner.summary()["last_comparison"]["options"]["retreat"]
    assert row["escape_weight"] == 3 and row["escape_seconds"] == 5
    assert row["progress_weight"] == row["success_weight"] == 0
    assert row["forecast"]["escape_probability"] > 0.75


def exchange_snapshot(hp=100, enemy_hp=100, maximum=100):
    state = opponent(combat=True, hp=hp)
    state["nearby"][0].update(health=enemy_hp, max_health=maximum, distance=2)
    return state


def hit_pair(harm, dealt, enemy_hp):
    return [
        dict(kind="melee", attacker="0x02", target="0x01", damage=harm),
        dict(kind="spell_damage", attacker="0x01", target="0x02", damage=dealt),
        dict(kind="unit_changed", guid="0x02", health=enemy_hp),
    ]


def test_losing_exchange_breaks_early_and_informs_next_pull_without_a_death(tmp_path, monkeypatch):
    learner, policy = controller(tmp_path)
    with monkeypatch.context() as patch:
        now = 0
        patch.setattr(time, "monotonic", lambda: now)
        for i in range(2):
            now = i * 100
            state = exchange_snapshot()
            learner.observe(state)
            assert not policy.disengage(state)
            opening = learner.opening("contact")
            for j in range(1, 5):
                now += 2
                health = 100 - j * 5
                state = exchange_snapshot(100 - j * 8, health)
                learner.observe(state, hit_pair(8, 3, health))
                assert policy.disengage(state) == (j == 4)
                if j == 3:
                    assert not policy.disengage(state)  # Same receipt.
                    assert len(opening["reassessments"]) == 1
            assert opening["health_at_handoff"] == 68
            assert opening["early_retreat"]
            assert policy.contact(state)[0] == "retreat"
            assert learner.summary()["changed_tactics"] == i + 1
            now += 6
            learner.observe(opponent())
            now += 60
            learner.observe(opponent())
    asyncio.run(learner.flush())
    saved, policy = controller(tmp_path, learn=False)
    asyncio.run(saved.load())
    view = exchange_snapshot()
    view["character"]["in_combat"] = False
    view["nearby"][0].update(target=None, guid="0x04")
    assert policy.deferred_targets(view) == {"0x04"}
    forecast = policy.pull_forecasts["0x04"]
    assert forecast["rate_support"] == 2 and forecast["enemy_support"] == 0
    assert forecast["damage_per_bar"] == 60
    assert forecast["projected_health_left"] == 0
    assert saved.summary()["completed"] == 2


def test_actual_hp_and_cadence_change_a_forecast(tmp_path):
    from wowswarm.runtime.combat_cost import live_exchange, project_exchange

    rates = dict(
        damage_taken_per_second=4,
        damage_dealt_per_second=5,
        seconds_between_hits=2,
        damage_per_hit=8,
        damage_per_bar=80,
    )
    assert project_exchange(rates, 1, 100, 1)["projected_health_left"] == 0.36
    assert (
        project_exchange(rates | {"seconds_between_hits": 1}, 1, 100, 1)["projected_health_left"]
        == 0.04
    )
    assert (
        project_exchange(rates | {"damage_dealt_per_second": 10}, 1, 100, 1)[
            "projected_health_left"
        ]
        == 0.68
    )
    state = exchange_snapshot(90, 150, 160)
    learner, _ = controller(tmp_path)
    opening = dict(
        at=0,
        combat_features=learner.models.combat.features(state, "0x02"),
        hits_taken=4,
        hits_dealt=3,
        first_hit_at=2,
        last_hit_at=8,
        enemy_damage=12,
        damage_dealt=40,
    )
    # The visible 150 HP is usable even without a preceding bar observation.
    estimate = live_exchange(opening, state["character"], state["nearby"][0], 8)
    assert estimate["remaining_seconds"] == 30


def test_reset_and_outside_assistance_do_not_extrapolate_bad_rates(tmp_path, monkeypatch):
    learner, policy = controller(tmp_path)
    now = 0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    state = exchange_snapshot()
    learner.observe(state)
    assert not policy.disengage(state)
    for i in range(1, 4):
        now += 2
        state = exchange_snapshot(100 - i * 8, 100 - i * 5)
        learner.observe(state, hit_pair(8, 3, 100 - i * 5))
        assert not policy.disengage(state)
    now += 20
    learner.observe(exchange_snapshot(), [dict(kind="unit_changed", guid="0x02", health=100)])
    state = exchange_snapshot(95, 92)
    learner.observe(state, hit_pair(5, 4, 92))
    assert not policy.disengage(state)
    opening = learner.opening("contact")
    assert opening["exchange"]["hits_taken"] == 1 and opening["hits_taken"] == 4
    learner.observe(state, [dict(kind="melee", attacker="0x03", target="0x02", damage=5)])
    for _ in range(3):
        now += 2
        learner.observe(state, hit_pair(6, 4, 92))
        assert not policy.disengage(state)
    assert len(opening["reassessments"]) == 1

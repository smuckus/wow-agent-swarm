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

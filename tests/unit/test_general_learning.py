import asyncio
import json
import math
import random
from copy import deepcopy
from types import SimpleNamespace

import pytest

from wowswarm.client.journal import Journal
from wowswarm.dashboard.control import control_summary
from wowswarm.evaluation.outcome_policy import PredictivePolicy
from wowswarm.player import PlayerAPI
from wowswarm.runtime.outcome_replay import compare, pack, unpack
from wowswarm.runtime.prediction import Example, Feature, OutcomeModel, features
from wowswarm.runtime.scheduler import ReactionScheduler, Skill, SkillResult, SkillStop
from wowswarm.runtime.transitions import Transitions, examples, outcomes


def scene():
    char = dict(
        guid="me",
        map_id=1,
        level=3,
        position=dict(x=0, y=0, z=0),
        alive=True,
        in_combat=False,
        health=100,
        max_health=100,
        mana=20,
        max_mana=40,
    )
    unit = dict(
        type="creature",
        alive=True,
        level=4,
        name="Boar",
        guid="0xaa",
        distance=20,
        health=130,
        max_health=140,
        static_faction_reaction="hostile",
        position=dict(x=20, y=0, z=0),
    )
    return dict(
        character=char,
        nearby=[unit],
        journal_id="session",
        event_sequence=0,
        inventory=[],
        equipment=[],
        state_version=0,
    )


def store(tmp_path):
    s = scene()
    player = SimpleNamespace(snapshot=lambda **_: deepcopy(s), events=lambda *a, **kw: [])
    return s, Transitions(tmp_path / "memory.sqlite", player, "me")


def test_unselected_outcomes_are_unknown_and_support_is_per_label():
    model = OutcomeModel()
    for x in (0, 1):
        model.learn(Example("skill:craft", {"health_fraction": x}, {"completed": x}))
    model.learn(Example("skill:craft", {"health_fraction": 0}, {"death": 1}))
    estimate = model.predict("skill:craft", {"health_fraction": 1})
    assert estimate.mean["completed"] == pytest.approx(1 / (1 + math.exp(-0.32 * 4)))
    assert estimate.support["death"] < estimate.support["completed"]
    assert estimate.adjusted("death") == pytest.approx(math.exp(-1.28) / (2 + math.exp(-1.28)))
    assert estimate.deviation["completed"] > 0
    assert not model.predict("skill:talk", {}).mean
    assert estimate.adjusted("credit", 0.3) == 0.3


def test_receipts_and_inventory_are_independent_of_success():
    start = scene()
    end = deepcopy(start)
    end["inventory"].append({"count": 3})
    end["character"].update(mana=4, health=50)
    end["character"]["position"]["x"] += 8
    y = outcomes(
        start,
        end,
        [dict(kind="crafted"), dict(kind="xp_gained", total_exp=12)],
        "skill_needs_replan",
        3,
    )
    assert y["completed"] == 0 and y["credit"] == 1 and y["xp"] == 12
    assert y["power_delta"] == -16 and y["inventory"] == 3
    assert y["displacement"] == 8 and y["health"] == 0.5
    assert "recovery" not in y
    end["character"]["map_id"] = 2
    assert "displacement" not in outcomes(start, end, [], "skill_completed", 4)


def test_interrupt_search_learns_contact_then_death(tmp_path):
    async def run():
        s = scene()
        journal = Journal()
        player = PlayerAPI(SimpleNamespace(journal=journal))
        player.snapshot = lambda **_: dict(deepcopy(s), event_sequence=journal.sequence)
        history = Transitions(tmp_path / "memory.sqlite", player, "me")

        async def move(*_):
            s["character"].update(in_combat=True)
            s["nearby"][0].update(target="me", in_combat=True)
            journal.record("attack_started", attacker="0xaa", target="me")
            await asyncio.sleep(10)

        async def search(ctx):
            await ctx.action("move_to", 20, 0, 0)
            return SkillResult("done")

        scheduler = ReactionScheduler(
            player,
            {"move_to": move},
            transitions=history,
            stops={
                "search": SkillStop(
                    ("attack_started",), lambda snap, _: snap["character"]["in_combat"], "combat"
                )
            },
        )
        async with history.watch():
            await scheduler.run(
                Skill("search", search, interruptible=True, revision="4"), target="missing"
            )
            assert len(history.pending) == 2
            s["character"].update(alive=False, health=0)
            history.follow(s)
            rows = list(examples(history.db))
            assert [r.action for r in rows] == ["skill:search", "action:move_to"]
            assert rows[1].location == (1, 20, 0, 0)
            assert all(
                r.revision == "4"
                and r.outcomes["contact"]
                and r.outcomes["interrupted"]
                and not r.outcomes["death"]
                and r.outcomes["delayed_death"]
                for r in rows
            )
            assert history.db.execute(
                "SELECT count(*) FROM transitions a JOIN transitions b ON a.parent=b.token"
            ).fetchone() == (1,)

    asyncio.run(asyncio.wait_for(run(), 3))


def test_saved_experience_changes_live_policy_but_not_neighbor_or_shadow(tmp_path):
    s, h = store(tmp_path)
    cold = PredictivePolicy(h, "active")
    assert not cold.approach(s, "fight", "0xaa", "balanced")
    h.start("a", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
    s["character"].update(alive=False, health=0)
    h.end("a", "skill_needs_replan")
    assert h.db.execute("SELECT dispatched FROM decisions").fetchone() == (1,)
    h.db.close()
    with pytest.raises(ValueError, match="another character"):
        Transitions(tmp_path / "memory.sqlite", h.player, "other")
    s, h = store(tmp_path)
    s["nearby"][0].update(guid="0xab")
    shadow = PredictivePolicy(h, "shadow")
    assert not shadow.approach(s, "fight", "0xab", "balanced")
    assert (
        json.loads(h.db.execute("SELECT details FROM decisions ORDER BY id DESC").fetchone()[0])[
            "proposal"
        ]
        == "defer"
    )
    active = PredictivePolicy(h, "active")
    assert active.approach(s, "fight", "0xab", "balanced")
    assert active.summary()["changed"] == 1 and h.total == 1
    neighbor = Transitions(tmp_path / "other.sqlite", h.player, "other")
    assert not neighbor.model.predict("skill:fight", features(s)).mean
    assert not active.approach(s, "fight", "0xmissing", "balanced")
    assert control_summary({"prediction": active.summary()})["prediction"]["changed"] == 1
    h.db.close()
    neighbor.db.close()


def test_censored_restart_and_disconnect(tmp_path):
    s, h = store(tmp_path)
    h.start("a", None, "skill:craft", "1", {}, s)
    h.db.close()
    s, h = store(tmp_path)
    h.start("b", None, "skill:craft", "1", {}, deepcopy(s))
    s["journal_id"] = "different"
    h.end("b", "skill_completed")
    assert (
        h.db.execute("SELECT status,labels FROM transitions").fetchall() == [("unknown", None)] * 2
    )
    assert not list(examples(h.db))
    h.db.close()


def test_held_out_mechanics_never_export_identity_or_world(tmp_path):
    ex = [
        Example(
            "action:move_to",
            {"pull_pressure": x, "coverage": x},
            {"contact": x, "credit": 1},
            "private",
            (1, 555, 999, 4),
        )
        for x in (0, 1)
    ] * 6
    data = pack([*ex, Example("skill:find_person", {}, {})])
    encoded = json.dumps(data)
    for k in ("coverage", "credit", "private", "555", "999", "find_person"):
        assert k not in encoded
    baseline = unpack(data)
    metrics = compare(baseline, ex[:2], portable=True)["contact"]
    assert metrics["kernel_mse"] < metrics["mean_mse"]
    data["samples"]["action:move_to"][0][0]["target_guid"] = 22
    with pytest.raises(ValueError):
        unpack(data)
    with pytest.raises(ValueError):
        OutcomeModel(ex)
    with pytest.raises(ValueError):
        Feature("health", "death", "product")
    assert Feature("health", "level", "difference").apply({}) is None


def test_safe_exploration_changes_route_and_logs_actual_dispatch(tmp_path):
    s, h = store(tmp_path)
    policy = PredictivePolicy(h, "active", rng=random.Random(2))
    a, b = (20, 0, 0), (-20, 0, 0)
    choices = [(p, [(0, 0, 0), p], v, 0.9) for p, v in ((a, 1), (b, 0.9))]
    assert policy.routes("search", s, choices) == a
    h.start("leg", None, "action:move_to", "2", {"positional": a}, deepcopy(s))
    s["character"]["in_combat"] = True
    h.end("leg", "action_interrupted")
    # A contact alone is not a loss. The actual follow-up was fatal.
    s["character"].update(alive=False, health=0)
    h.follow(s)
    s["character"].update(alive=True, health=100, in_combat=False)
    assert policy.routes("search", s, choices) == b
    assert policy.summary()["changed"] == 1
    assert h.db.execute("SELECT count(*) FROM decisions WHERE dispatched IS NULL").fetchone() == (
        1,
    )
    h.db.close()


def test_delegated_defense_respects_private_evidence(tmp_path):
    s, h = store(tmp_path)
    s["character"]["in_combat"] = True
    s["nearby"][0].update(target="me")
    policy = PredictivePolicy(h, "active")
    assert policy.defense(s, ["0xaa"], "fight") == ("fight", "0xaa")
    h.start("a", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
    s["character"].update(health=0, alive=False)
    h.end("a", "skill_needs_replan")
    s["character"].update(health=100, alive=True)
    assert policy.defense(s, ["0xaa"], "fight") == ("retreat", "0xaa")
    h.db.close()


def test_survival_followup_waits_for_clearance(tmp_path, monkeypatch):
    s, h = store(tmp_path)
    now = 10
    monkeypatch.setattr("wowswarm.runtime.transitions.time.monotonic", lambda: now)
    for i in range(3):
        s["character"].update(in_combat=False, alive=True)
        h.start(str(i), None, "skill:search", "1", {}, deepcopy(s))
        s["character"].update(in_combat=True)
        h.end(str(i), "skill_interrupted", "combat")
        now += 50
        h.follow(s)
        assert h.pending
        if i == 0:
            s["character"].update(alive=False)
        elif i == 1:
            s["character"].update(in_combat=False)
            h.follow(s)
            now += 5
        else:
            now += 200
        h.follow(s)
        assert not h.pending
    assert [e.outcomes.get("delayed_death") for e in examples(h.db)] == [1, 0, None]
    h.db.close()


def test_candidate_interactions_are_scored_on_later_data_only(tmp_path):
    s, h = store(tmp_path)
    spec = dict(left="level", right="health", operation="product", predict="completed")
    with pytest.raises(ValueError):
        h.propose({**spec, "right": "death"}, "episode")
    h.start("old", None, "skill:craft", "1", {}, deepcopy(s))
    assert h.propose(spec, "episode") == "shadow"
    h.end("old", "skill_completed")
    assert h.db.execute("select n from experiments").fetchone() == (0,)
    h.db.close()
    s, h = store(tmp_path)
    h.start("next", None, "skill:craft", "1", {}, deepcopy(s))
    h.end("next", "skill_needs_replan")
    n, baseline, trial = h.db.execute(
        "select n,baseline_loss,trial_loss from experiments"
    ).fetchone()
    assert n == 1 and baseline == trial and baseline > 0
    assert not h.model.extensions
    h.db.close()


def test_bound_effect_distinguishes_other_receipts(tmp_path):
    s, h = store(tmp_path)
    for i in (4, 5):
        h.start(str(i), None, "skill:turn_in", "1", {"quest": 5}, deepcopy(s))
        s["event_sequence"] += 1
        receipt = dict(
            kind="quest_rewarded",
            quest_id=i,
            sequence=s["event_sequence"],
            journal_id="session",
            event_source="SMSG_EVENT",
        )
        h.player.events = lambda *a, event=receipt, **kw: [event]
        h.end(str(i), "skill_completed")
    assert [(r.outcomes["credit"], r.outcomes["effect"]) for r in examples(h.db)] == [
        (1, 0),
        (1, 1),
    ]
    h.db.close()


def test_private_contact_point_precedes_unreached_destination(tmp_path):
    s, h = store(tmp_path)
    s["nearby"] = []
    far = (140, 0, 0)
    other = (0, 140, 0)
    unsafe = (50, 0, 0)
    good = (0, 50, 0)
    h.start("leg", None, "action:move_to", "1", {"positional": far}, deepcopy(s))
    s["character"]["position"]["x"] = 45
    s["character"].update(in_combat=True)
    h.end("leg", "action_interrupted")
    s["character"].update(alive=False, health=0)
    h.follow(s)
    h.db.close()
    s, h = store(tmp_path)
    s["nearby"] = []
    policy = PredictivePolicy(h, "active")
    path1 = [(0, 0, 0), unsafe, far]
    path2 = [(0, 0, 0), good, other]
    assert policy.routes("search", s, [(far, path1, 1, None), (other, path2, 0.8, None)]) == other
    seen = list(examples(h.db))[0]
    assert seen.contact_point == (45, 0, 0)
    assert unpack(pack([seen]))[0].contact_point == ()
    h.db.close()


def test_recent_kills_are_separate_from_current_objective_credit(tmp_path):
    scene, history = store(tmp_path)
    scene["quest_log"] = {8: {"counts": [1, 0]}}
    for i in range(3):
        history.start(str(i), None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(scene))
        history.player.events = lambda *a, i=i, **kw: [
            dict(
                kind="xp_gained",
                exp_type="kill",
                target=0xAA if i else 0xBB,
                total_exp=100,
                journal_id="session",
                sequence=i,
            )
        ]
        history.end(str(i), "skill_completed")
        if i < 2:
            assert not history.uncredited_kills(scene)[8]
    assert history.uncredited_kills(scene)[8] == {"Boar": 2}
    scene["quest_log"][8]["counts"][0] += 1
    assert not history.uncredited_kills(scene)[8]
    scene["quest_log"] = {9: {"counts": [1, 0]}}
    assert not history.uncredited_kills(scene)[9]
    history.db.close()


def test_recovery_uses_evidence_and_only_available_methods(tmp_path):
    s, h = store(tmp_path)
    s["character"].update(ghost=True, alive=False, health=1)
    methods = ["recover_corpse", "recover_and_hearth", "spirit_heal"]
    policy = PredictivePolicy(h, "active")
    assert policy.recovery(s, methods) is None
    h.model.learn(Example("skill:recover_and_hearth", features(s), dict(recovery=1)))
    assert PredictivePolicy(h, "shadow").recovery(s, methods) is None
    assert policy.recovery(s, methods) == "recover_and_hearth"
    h.start("a", None, "skill:recover_and_hearth", "1", {}, deepcopy(s))
    assert h.db.execute(
        "select count(*) from decisions where scope='recovery' and dispatched is not null"
    ).fetchone() == (1,)
    h.model.learn(Example("skill:recover_corpse", features(s), dict(delayed_death=1)))
    assert policy.recovery(s, ["recover_corpse", "spirit_heal"]) == "spirit_heal"
    h.db.close()


def test_successful_but_unproductive_cycle_survives_restart_and_resets_on_credit(tmp_path):
    s, h = store(tmp_path)
    for i in range(10):
        h.start(str(i), None, "skill:talk" if i % 2 else "skill:search", "1", {}, deepcopy(s))
        h.end(str(i), "skill_completed")
    h.db.close()
    s, h = store(tmp_path)
    assert h.plateau() == {"attempts": 10, "repeated": {"talk": 5, "search": 5}, "areas_sampled": 1}
    h.start("accept", None, "skill:accept", "1", {}, deepcopy(s))
    h.player.events = lambda *args, **kw: [dict(kind="quest_accepted")]
    h.end("accept", "skill_completed")
    assert h.plateau() is None
    h.db.close()


def test_death_during_combined_recovery_is_distinct_from_waiting_as_a_ghost():
    ghost = scene()
    ghost["character"].update(ghost=True, alive=False)
    assert "death" not in outcomes(ghost, ghost, [], "skill_needs_replan", 2)
    failed = outcomes(ghost, ghost, [dict(kind="resurrected")], "skill_needs_replan", 10)
    assert failed["death"] == 1 and failed["recovery"] == 0


def test_return_compares_risk_with_actual_reclaims(tmp_path):
    s, h = store(tmp_path)
    s["character"].update(ghost=True, alive=False, health=1, map_id=1)
    s["home_travel"] = dict(cooldown_ms=0, destination=dict(map_id=1, position=dict(x=500, y=50)))
    s["corpse"] = dict(result="found", map=1, x=0, y=0)
    methods = ["recover_corpse", "recover_and_hearth"]
    policy = PredictivePolicy(h, "active")
    for _ in range(6):
        h.model.learn(
            Example("skill:recover_and_hearth", features(s), dict(delayed_death=1, recovery=0))
        )
    assert policy.recovery(s, methods) == "recover_corpse"
    for _ in range(6):
        h.model.learn(Example("skill:recover_corpse", features(s), dict(death=1, recovery=0)))
    assert policy.recovery(s, methods) == "recover_and_hearth"
    h.db.close()


def test_search_and_map_share_service_contacts():
    from wowswarm.evaluation.quest_skills import search_target
    from wowswarm.runtime.exploration import SearchState
    from wowswarm.runtime.search_map import SearchMap

    state = SearchState((0, 0), target_kind="service")
    search = SimpleNamespace(exploration=SimpleNamespace(save=lambda: None))
    s = scene()
    smith = s["nearby"][0]
    smith.update(name="Smith", can_repair=True)
    for target in ["repairer", "repair_vendor", "repair vendor"]:
        assert search_target(s, target) == smith
        assert SearchMap._seen(target, s)
        assert SearchMap._remember_sighting(search, s, target, state)
    assert state.sighting == (20, 0, 0)
    for update in [dict(interactable=False), dict(interactable=True, alive=False)]:
        smith.update(update)
        assert not search_target(s, "repair_vendor")
        assert not SearchMap._seen("repair_vendor", s)
        assert not SearchMap._remember_sighting(search, s, "repair_vendor", state)


def test_full_bags_and_broken_gear_recall_contacts_without_granting_interaction():
    from wowswarm.client.objects import UNIT_NPC_FLAG_REPAIR, UNIT_NPC_FLAG_VENDOR
    from wowswarm.runtime.services import service_context

    s = scene()
    shop = dict(map_id=1, position=dict(x=100, y=0), npc_flags=UNIT_NPC_FLAG_VENDOR)
    sightings = {
        "shop": shop,
        "smith": dict(shop, npc_flags=UNIT_NPC_FLAG_REPAIR),
        "elsewhere": dict(shop, map_id=0),
    }
    assert not service_context(s, sightings)
    s["storage_capacity"] = dict(free_slots=0, empty_bag_slots=4, bags_to_equip=[])
    s["equipment"] = [dict(broken=True)]
    junk = dict(name="Pelt", count=2, quality="poor", guid="0x01", sell_price=5)
    s["inventory"] = [
        junk,
        dict(junk, guid="0x02", category="Quest"),
        dict(junk, guid="0x03", inventory_type=2),
        dict(junk, guid="0x04", sell_price=0),
    ]
    result = service_context(s, sightings)
    assert [r["target"] for r in result["sell"]["last_seen_targets"]] == ["shop"]
    assert result["repair"]["last_seen_targets"][0]["target"] == "smith"
    assert result["sale_stacks"] == [
        dict(item="Pelt", count=2, stack=guid, copper_each=5) for guid in ("0x01", "0x02", "0x03")
    ]
    assert service_context(s, {})["repair"] == {"search_for": "repairer"}
    s["nearby"] = [
        dict(name="Ada", guid=guid, is_vendor=True, alive=True) for guid in ["0x1", "0x2"]
    ]
    assert service_context(s, sightings)["sell"] == {"visible_targets": ["0x1", "0x2"]}
    s["character"]["in_combat"] = True
    assert not service_context(s, sightings)


@pytest.mark.parametrize("action", ["turn_in", "sell", "custom_trade", "recover_corpse", "retreat"])
def test_repeated_failures_are_evidence_across_menus_not_an_instruction(tmp_path, action):
    from wowswarm.evaluation.quest_baseline import QuestBaseline

    s, h = store(tmp_path)
    policy = PredictivePolicy(h, "active")
    revision = "1"
    agent = SimpleNamespace(
        predictions=policy,
        recent=[],
        sightings={},
        library=SimpleNamespace(
            latest=lambda name: SimpleNamespace(ref=SimpleNamespace(revision=revision))
        ),
    )

    def run(i, skill, failure=None):
        h.start(str(i), None, "skill:" + skill, "1", {"choice": i}, deepcopy(s))
        h.end(str(i), "skill_needs_replan" if failure else "skill_completed", reason=failure)

    for i in range(10):
        if i in (1, 5, 9):
            run(i, action, "No space")
        else:
            run(i, "menu")

    evidence = QuestBaseline._stalled_attempts(agent, s)
    assert evidence["repeated_failures"] == [
        dict(skill=action, reason="No space", revision="1", count=3)
    ]
    assert "try_other_skills" not in evidence
    s["character"]["in_combat"] = True
    assert QuestBaseline._stalled_attempts(agent, s) is None
    s["character"]["in_combat"] = False
    for i in range(10, 13):
        run(i, "menu")
    assert not h.plateau().get("repeated_failures")
    run(13, action, "No space")
    h.player.events = lambda *args, **kw: [dict(kind="item_sold")]
    run(14, "other")
    assert not h.plateau()
    h.db.close()


def test_broken_equipment_without_money_shows_possible_income_with_room_in_bags():
    from wowswarm.runtime.services import service_context

    s = scene()
    s["character"]["money"] = 0
    s["storage_capacity"] = {"free_slots": 8}
    s["equipment"] = [dict(broken=True)]
    s["inventory"] = [dict(name="Pelt", count=1, quality="poor", guid="0xf", sell_price=4)]
    info = service_context(s, {})
    assert "0 copper" in info["repair_cost"]
    assert "sell" in info and "free_space" not in info
    assert info["sale_stacks"][0]["stack"] == "0xf"
    s["character"]["money"] = 40
    assert set(service_context(s, {})) == {"repair"}


@pytest.mark.parametrize("name", ["talk", "equip", "custom_skill"])
def test_reversible_progress_does_not_hide_a_cycle(tmp_path, name):
    s, h = store(tmp_path)
    for i in range(12):
        h.start(str(i), None, "skill:" + name, "1", dict(target=i % 2), deepcopy(s))
        h.end(str(i), "skill_completed")
        h.db.execute(
            "UPDATE transition_records SET labels=? WHERE id=(select max(id) from transitions)",
            ('{"credit":1,"equipment":1}' if name == "equip" else '{"effect":1}',),
        )
    assert h.plateau()["attempts"] == 12
    h.db.execute(
        "UPDATE transition_records SET labels=? WHERE id=(select max(id) from transitions)",
        ('{"money":7}',),
    )
    assert h.plateau() is None
    h.db.close()


def test_broken_equipment_does_not_keep_recommending_unfunded_repairs():
    from wowswarm.runtime.services import service_context

    s = scene()
    s["character"]["money"] = 4
    legs = dict(
        slot_name="legs",
        broken=True,
        guid="0xa",
        durability=0,
        max_durability=25,
        base_repair_copper=15,
    )
    s["equipment"] = [legs]
    s["inventory"] = [dict(legs, quality="poor", sell_price=1, count=1, name="Pants")]
    info = service_context(s, {})
    assert "repair" not in info and "sell" not in info
    assert not info["sale_stacks"]
    del legs["base_repair_copper"]
    assert "repair" in service_context(s, {})


def test_durability_gain_is_observable_without_a_planner_proof():
    s = scene()
    s["equipment"] = [dict(guid="0xaa", durability=0, slot_name="legs")]
    after = deepcopy(s)
    after["equipment"][0]["durability"] = 20

    def effect():
        return outcomes(s, after, [], "skill_completed", 1)["durability_gain"]

    assert effect() == 20
    after["equipment"][0]["guid"] = "0xbb"
    assert effect() == 0


def test_same_state_replay_distinguishes_revisions_money_and_new_work(tmp_path):
    s, h = store(tmp_path)
    s["character"]["money"] = 3
    for i in range(6):
        h.start(str(i), None, "skill:custom_action", "4", {"target": "0x1"}, deepcopy(s))
        h.end(str(i), "skill_completed")
        s["character"]["orientation"] = i
    key = ("custom_action", "4", json.dumps({"target": "0x1"}))
    assert h.repeats(s)[key] == 6
    assert not h.repeats(s)[("custom_action", "5", key[-1])]
    s["character"]["money"] += 1
    assert not h.repeats(s)
    s["character"]["money"] -= 1
    s["character"]["position"]["y"] = 12
    assert not h.repeats(s)
    s["character"]["position"]["y"] = 0
    h.player.events = lambda *a, **kw: [dict(kind="quest_kill")]
    h.start("next", None, "skill:other", "1", {}, deepcopy(s))
    h.end("next", "skill_completed")
    assert not h.repeats(s)
    h.db.close()


def test_clock_outcomes_during_long_skill_and_idle_time_survive_restart(tmp_path, monkeypatch):
    s, h = store(tmp_path)
    now = 0
    monkeypatch.setattr("wowswarm.runtime.transitions.time.monotonic", lambda: now)
    h.start("a", None, "skill:custom", "1", {}, deepcopy(s))
    for i in range(6):
        h.start(str(i), "a", "action:face", "1", {}, deepcopy(s))
        h.end(str(i), "action_returned")
    assert list(h.horizons) == [1]
    now = 5
    h.follow(s)
    h.end("a", "skill_completed")
    y = h.model.private["skill:custom"][0].outcomes
    assert y["work_5s"] == 0 and "work_30s" not in y
    now = 30
    s["event_sequence"] = 1
    h.player.events = lambda *a, **kw: [dict(sequence=1, kind="quest_rewarded")]
    h.follow(s)
    assert y["work"] == 0 and y["work_30s"] == 1
    now = 120
    s["character"].update(health=55, mana=30)
    h.follow(s)
    assert not h.horizons
    h.db.close()
    _, h = store(tmp_path)
    saved = h.model.private["skill:custom"][0].outcomes
    assert saved == y and y["health_change_120s"] == -0.45 and y["power_change_120s"] == 0.25
    h.db.close()


def test_horizon_censors_missing_data_and_stops_at_death(tmp_path, monkeypatch):
    s, h = store(tmp_path)
    now = 0
    monkeypatch.setattr("wowswarm.runtime.transitions.time.monotonic", lambda: now)
    for i, name in enumerate(("skill:a", "action:move_to", "skill:b", "skill:c")):
        h.start(str(i), None, name, "1", {}, deepcopy(s))
        if i == 2:
            s["journal_id"] = "reconnected"
        if i == 3:
            s["character"]["alive"] = False
        h.end(str(i), "skill_completed")
    h.follow(s)
    assert not h.horizons
    for key in ("skill:a", "action:move_to"):
        assert "work_5s" not in h.model.private[key][0].outcomes
    assert h.model.private["skill:c"][0].outcomes["death_120s"] == 1
    s["character"]["alive"] = True
    h.start("e", None, "skill:e", "1", {}, deepcopy(s))
    h.end("e", "skill_completed")
    now = 40
    h.follow(s)
    assert "work_5s" not in h.model.private["skill:e"][0].outcomes
    h.db.close()


def test_controller_breakoff_is_censored_including_after_restart(tmp_path):
    s, h = store(tmp_path)
    h.start("fight", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
    s["character"].update(health=93, in_combat=True)
    h.end("fight", "skill_interrupted", "Break contact")
    sample = next(examples(h.db))
    assert sample.outcomes["censored"] == 1 and sample.outcomes["health_delta"] == -7
    assert "completed" not in sample.outcomes and not pack([sample])["samples"]
    assert not h.horizons and not h.pending
    h.db.close()
    _, h = store(tmp_path)
    assert not h.model.private["skill:fight"]
    h.db.close()


def test_no_reward_for_procedural_success_or_penalty_for_interrupt():
    from wowswarm.evaluation.utility import value
    from wowswarm.runtime.prediction import Estimate

    def score(**labels):
        return value(Estimate(labels, dict.fromkeys(labels, 6), {}))

    assert score(completed=1, cleared=1) == score(interrupted=1) == score() == 0
    assert score(xp=40) > score(seconds=30) > score(death=1)
    assert score(health_change=0.3) > score(durability_loss=2)
    assert score(death_30s=1) < score(death_30s=0)


def test_losing_exchange_interrupts_then_dispatches_retreat_once(tmp_path, monkeypatch):
    from wowswarm.evaluation.survival import SurvivalPolicy
    from wowswarm.runtime.encounters import EncounterRecorder

    s, h = store(tmp_path)
    now = 0
    monkeypatch.setattr("wowswarm.evaluation.survival.time.monotonic", lambda: now)
    s["character"].update(in_combat=True, health=32)
    s["nearby"][0].update(target="me", distance=3)
    policy = SurvivalPolicy(h.player, EncounterRecorder(tmp_path), lambda *a, **kw: None)
    policy.predictions = PredictivePolicy(h, "active")
    with policy.guarding("fight", "0xaa"):
        assert not policy.disengage(s)
        now = 4
        s["character"]["health"] = 18
        s["nearby"][0]["health"] = 125
        assert policy.disengage(s)
    assert not h.staged and not policy.predictions.choices
    assert policy.contact(s, dispatch=True)[0] == "retreat"
    assert h.staged[0] == "skill:retreat" and h.staged[2]["incoming_rate"] > 0
    h.start("out", None, "skill:retreat", "1", {}, deepcopy(s))
    h.end("out", "skill_completed")
    assert h.db.execute("SELECT dispatched FROM decisions").fetchall() == [(1,)]
    h.db.close()


def test_exchange_keeps_cast_progress_and_resets_on_changed_identity():
    from wowswarm.evaluation.utility import Exchange, projected_risk

    s = scene()
    ex = Exchange()
    unit = s["nearby"][0]
    ex.observe(s, "0xaa", 0)
    unit.update(health=30)
    ex.observe(s, "0xaa", 2)
    s["character"]["health"] = 94
    x = ex.observe(s, "0xaa", 11)
    assert projected_risk(x | features(s, target="0xaa"), x["span"]) == 0
    unit["guid"] = "0xbb"
    assert not ex.observe(s, "0xbb", 12)
    s["journal_id"] = "new"
    assert not ex.observe(s, "0xbb", 13)


def test_rank_changes_with_private_outcome_experience_and_preserves_unknowns(tmp_path):
    from wowswarm.evaluation.action_choices import rank

    s, h = store(tmp_path)
    policy = PredictivePolicy(h, "active")
    tags = [dict(tag="M1", level=4, name="Boar", yards=20)]
    markers = [dict(name="Merchant", quest_marker="yellow_exclamation", distance=32)]

    def choices():
        return rank(policy, s, {"fight", "talk"}, tags, [], {}, markers, {"M1": "0xaa"})[0]

    assert choices()[0]["choice"]["action"] == "talk"
    assert all("estimate" not in row for row in choices())
    for _ in range(3):
        h.model.learn(
            Example("skill:fight", features(s, target="0xaa"), dict(work=1, xp=40, death=0))
        )
    assert choices()[0]["choice"] == {"action": "fight", "target": "M1"}
    assert choices()[0]["estimate"]["xp"] == 40
    assert not h.db.execute("SELECT count(*) FROM decisions").fetchone()[0]
    h.db.close()


def test_boar_can_be_pulled_cold_and_contact_uses_evidence_even_when_outnumbered(tmp_path):
    from wowswarm.evaluation.survival import SurvivalPolicy
    from wowswarm.runtime.encounters import EncounterRecorder

    s, h = store(tmp_path)
    char = s["character"]
    char.update(level=1, health=86, max_health=86)
    unit = s["nearby"][0]
    unit.update(name="Small Crag Boar", level=3, static_faction_reaction="neutral")
    policy = SurvivalPolicy(h.player, EncounterRecorder(tmp_path), lambda *a, **k: None)
    policy.predictions = PredictivePolicy(h, "active")
    args = dict(target="0xaa")
    assert policy.check_target(s, "fight", args) is None
    h.start("opening", None, "skill:fight", "1", args, deepcopy(s))
    char.update(alive=False, health=0)
    h.end("opening", "skill_needs_replan")
    char.update(alive=True, health=86)
    assert policy.check_target(s, "fight", args)
    assert policy.deferred_targets(s) == {"fight": {"0xaa"}}
    char.update(in_combat=True, health=12)
    unit["target"] = "me"
    s["nearby"].append(dict(unit, guid="0xbb"))
    assert not policy.deferred_targets(s)
    for _ in range(5):
        h.model.learn(
            Example(
                "skill:fight",
                features(s, target="0xaa"),
                dict(cleared=1, completed=1, work=1, death=0),
            )
        )
    assert policy.contact(s, dispatch=True)[0] == "fight"
    staged = h.staged
    count = policy.predictions.choices
    assert not policy.disengage(s)
    assert policy.predictions.choices == count and h.staged == staged
    for _ in range(10):
        h.model.learn(Example("skill:fight", features(s, target="0xaa"), dict(death=1)))
    assert policy.disengage(s)
    h.db.close()


def test_defense_can_choose_the_more_distant_attacker_by_learned_outcomes(tmp_path):
    s, h = store(tmp_path)
    unit = s["nearby"][0]
    s["character"]["in_combat"] = True
    unit.update(distance=4, target="me", health=140)
    s["nearby"].append(dict(unit, guid="0xbb", health=5, distance=9))
    policy = PredictivePolicy(h, "active")
    for _ in range(4):
        h.model.learn(
            Example("skill:fight", features(s, target="0xbb"), dict(cleared=1, completed=1, work=1))
        )
    assert policy.defense(s, ["0xaa", "0xbb"], "retreat") == ("fight", "0xbb")
    assert h.staged[1] == "0xbb"
    h.db.close()


def test_reclaim_uses_actual_position_and_observed_followup(tmp_path):
    s, h = store(tmp_path)
    char = s["character"]
    char.update(ghost=True, alive=False)
    policy = PredictivePolicy(h, "active")
    here = (0, 0, 0)
    elsewhere = (-32, 0, 0)
    assert policy.reclaim_value(s, here) == policy.reclaim_value(s, elsewhere)
    h.start("rez", None, "action:reclaim_corpse", "", {}, deepcopy(s))
    char.update(alive=True, ghost=False)
    h.end("rez", "action_returned", result="resurrected")
    char.update(alive=False, ghost=True)
    h.follow(s)
    assert policy.reclaim_value(s, here) < policy.reclaim_value(s, elsewhere)
    h.db.close()


@pytest.mark.parametrize("won", [True, False])
def test_fight_over_two_minutes_has_one_terminal_outcome(tmp_path, monkeypatch, won):
    s, h = store(tmp_path)
    now = 0
    monkeypatch.setattr("wowswarm.runtime.transitions.time.monotonic", lambda: now)
    s["character"]["in_combat"] = True
    s["nearby"][0].update(target="me")
    for i, stops in enumerate(((5, 30, 45), (90,), (120, 134))):
        h.start(str(i), None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
        for instant in stops:
            now = instant
            s["character"]["health"] -= 5
            h.follow(s)
        if i < 2:
            h.end(str(i), "skill_needs_replan", "fight timed out")
            assert not h.model.private["skill:fight"]
            now += 0.3
    assert not h.horizons
    if won:
        h.player.events = lambda *a, **kw: [dict(kind="xp_gained", total_exp=70, sequence=1)]
        s["character"]["in_combat"] = False
    else:
        s["character"].update(alive=False, health=0)
    h.end("2", "skill_completed" if won else "skill_needs_replan")
    for _ in range(2):
        (opening,) = h.model.private["combat:commit"]
        assert opening.inputs["health"] == 100 and opening.outcomes["seconds"] == 134
        assert opening.outcomes["death"] == int(not won)
        assert len(h.model.private["skill:fight"]) == 1
        sample = h.model.private["skill:fight"][0]
        y = sample.outcomes
        assert sample.inputs["health"] == 100 and y["seconds"] == 134
        assert y["death_120s"] == 0 and y["xp_120s"] == 0
        assert y["death"] == int(not won) and y["xp"] == 70 * won
        h.db.close()
        _, h = store(tmp_path)
    h.db.close()


@pytest.mark.parametrize("change", ["mob", "session", "delay", "revision", "retreat"])
def test_timeout_does_not_join_unrelated_attempts(tmp_path, monkeypatch, change):
    s, h = store(tmp_path)
    now = 0
    monkeypatch.setattr("wowswarm.runtime.transitions.time.monotonic", lambda: now)
    s["character"]["in_combat"] = True
    s["nearby"][0].update(target="me")
    h.start("a", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
    now = 45
    h.end("a", "skill_needs_replan", "fight timed out")
    if change == "mob":
        s["nearby"][0]["guid"] = "0xbb"
    if change == "session":
        s["journal_id"] = "other"
    if change == "delay":
        now += 6
    action = "skill:retreat" if change == "retreat" else "skill:fight"
    h.start(
        "b",
        None,
        action,
        "2" if change == "revision" else "1",
        {"target": s["nearby"][0]["guid"]},
        deepcopy(s),
    )
    now += 2
    h.end("b", "skill_completed")
    assert h.model.private[action][0].outcomes["seconds"] == 2
    h.db.close()


@pytest.mark.parametrize("die", [True, False])
def test_opening_and_escape_keep_distinct_outcomes_across_restart(tmp_path, die):
    s, h = store(tmp_path)
    char = s["character"]
    char["health"] = 16
    h.start("pull", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
    char.update(health=9, in_combat=True)
    h.end("pull", "skill_interrupted", "Break contact")
    assert not h.model.private["skill:fight"]
    assert not h.model.private["combat:commit"]
    h.start("escape", None, "skill:retreat", "1", {}, deepcopy(s))
    char.update(alive=not die, health=0 if die else 7, in_combat=False)
    h.end("escape", "skill_needs_replan" if die else "skill_completed")
    h.follow(s)
    h.db.close()
    s, h = store(tmp_path)
    assert not h.model.private["skill:fight"]
    (opening,) = h.model.private["combat:commit"]
    (escape,) = h.model.private["skill:retreat"]
    assert opening.inputs["health"] == 16 and escape.inputs["health"] == 9
    assert opening.outcomes["death"] == escape.outcomes["death"] == int(die)
    assert opening.outcomes["withdrew"] == 1
    assert opening.outcomes["hp_spent"] == (16 if die else 9)
    assert escape.outcomes["cleared"] == int(not die)
    assert "completed" not in opening.outcomes
    assert not pack([opening])["samples"]
    h.db.close()


def test_credit_stops_at_clearance_and_allows_late_kill_during_escape(tmp_path):
    s, h = store(tmp_path)
    h.start("pull", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
    s["character"].update(in_combat=True, health=42)
    h.end("pull", "skill_interrupted")
    h.start("flee", None, "skill:retreat", "1", {}, deepcopy(s))
    s["character"].update(health=30)
    h.end("flee", "skill_needs_replan")
    assert not h.model.private["combat:commit"]
    receipts = [
        dict(kind="xp_gained", target=0xAA, total_exp=68, sequence=1),
        dict(kind="xp_gained", target=0, total_exp=45, sequence=2),
        dict(kind="quest_kill", guid="0xbb", sequence=3),
    ]
    h.player.events = lambda kinds, after: [e for e in receipts if e["sequence"] > after]
    s["event_sequence"] = 3
    h.follow(s)
    s["character"].update(in_combat=False, health=36)
    h.follow(s)
    s["character"].update(alive=False, health=0)
    h.follow(s)
    (sample,) = h.model.private["combat:commit"]
    assert sample.outcomes["xp"] == 68 and sample.outcomes["work"] == 0
    assert sample.outcomes["hp_spent"] == 70 and sample.outcomes["death"] == 0
    h.db.close()


@pytest.mark.parametrize("stop", ["journal", "disconnect", "owner"])
def test_unresolved_opening_never_becomes_a_survival_label(tmp_path, stop):
    s, h = store(tmp_path)
    h.start("pull", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
    s["character"].update(in_combat=True)
    h.end("pull", "skill_interrupted")
    if stop == "journal":
        s["journal_id"] = "new"
    elif stop == "disconnect":
        h.player.events = lambda *a, **kw: [dict(kind="disconnected", sequence=1)]
    else:
        s["character"]["guid"] = "other"
    s["character"].update(in_combat=False)
    h.follow(s)
    assert not h.commitment and not h.model.private["combat:commit"]
    h.db.close()


def test_depletion_uses_observed_tail_and_does_not_claim_unknown_fatal_margin():
    from wowswarm.evaluation.utility import value

    model = OutcomeModel()
    for loss in (5, 15, 25):
        model.learn(Example("combat:commit", {}, dict(health_delta=-loss, death=0)))
    model.learn(Example("combat:commit", {}, dict(health_delta=-8, death=1)))
    low = model.predict("combat:commit", dict(health=15))
    high = model.predict("combat:commit", dict(health=40))
    assert low.mean["depleted"] == pytest.approx(2 / 3)
    assert high.mean["depleted"] == 0
    assert value(low, reserve=True) < value(high, reserve=True)
    # Observed death and depletion describe the same risk for this opening.
    assert value(high, reserve=True) == value(high)


def test_pull_compares_rest_with_no_dispatch_and_no_bonus(tmp_path):
    s, h = store(tmp_path)
    policy = PredictivePolicy(h, "active")
    s["character"].update(health=30)
    assert policy._approaches(s, "fight", "0xaa", "balanced")[0]["value"] == 0
    for _ in range(8):
        h.model.learn(Example("skill:rest", features(s), dict(health_change=0.7, seconds=10)))
    assert "Resting" in policy.approach(s, "fight", "0xaa", "balanced")
    assert h.staged is None and policy.avoid(s, "fight", "0xaa", "balanced")
    assert h.db.execute("SELECT chosen,dispatched FROM decisions").fetchone() == ("rest", None)
    s["character"].update(health=100)
    assert not policy.avoid(s, "fight", "0xaa", "balanced")
    assert not policy.approach(s, "fight", "0xaa", "balanced")
    h.db.close()


def test_transfer_to_another_spawn_and_a_route_without_blocking_escape(tmp_path):
    from wowswarm.evaluation.survival import SurvivalPolicy
    from wowswarm.runtime.encounters import EncounterRecorder

    s, h = store(tmp_path)
    survival = SurvivalPolicy(h.player, EncounterRecorder(tmp_path), lambda *a, **kw: None)
    survival.predictions = PredictivePolicy(h, "active")
    route = [(0, 0, 0), (30, 0, 0)]
    assert not survival.route(route)
    x = features(s, target="0xaa")
    for _ in range(40):
        h.model.learn(Example("combat:commit", x, dict(work=1, xp=50), opponent="wolf"))
    for _ in range(3):
        h.model.learn(
            Example(
                "combat:commit",
                x,
                dict(death=0, health_delta=-95, health_change=-0.95, seconds=45, xp=0),
                opponent="boar",
            )
        )
    unit = s["nearby"][0]
    unit["guid"] = "0xbb"
    assert survival.route(route) is None
    assert survival.assess_route(s, "loot", route)["cost"] > 0
    assert survival.assess_route(s, "fight", route, "0xbb") == {"cost": 0, "threats": []}
    assert survival.check_target(s, "fight", dict(target="0xbb"))
    s["character"]["in_combat"] = True
    assert not survival.route(route)
    s["character"]["in_combat"] = False
    unit["name"] = "Wolf"
    assert survival.assess_route(s, "loot", route)["cost"] == 0
    assert not survival.route(route)
    assert not survival.check_target(s, "fight", dict(target="0xbb"))
    h.db.close()


def test_known_wins_can_exhaust_the_current_reserve_but_do_not_ban_an_opponent(tmp_path):
    s, h = store(tmp_path)
    policy = PredictivePolicy(h, "active")
    char = s["character"]
    for i in range(5):
        char["health"] = 100
        h.start(str(i), None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(s))
        char["health"] = 60
        s["event_sequence"] += 2
        h.player.events = lambda kinds, after: [
            dict(
                kind="attack_started",
                attacker="0xaa",
                target="me",
                sequence=s["event_sequence"] - 1,
            ),
            dict(kind="xp_gained", target=0xAA, total_exp=55, sequence=s["event_sequence"]),
        ]
        h.end(str(i), "skill_completed")
    assert len(h.model.private["combat:commit"]) == 5
    # No fatalities in training. Change just the HP and try another spawn.
    s["nearby"][0]["guid"] = "0xab"
    char["health"] = 16
    assert policy.approach(s, "fight", "0xab", "balanced")
    char["health"] = 90
    assert not policy.avoid(s, "fight", "0xab", "balanced")
    assert not policy.approach(s, "fight", "0xab", "balanced")
    h.db.close()


def test_historical_openings_use_only_prior_resolved_contacts(tmp_path):
    import runpy
    from pathlib import Path

    replay = runpy.run_path(str(Path(__file__).parents[2] / "scripts/replay-commitments.py"))
    modern = replay["modern"]
    s, h = store(tmp_path)
    # This recording predates the commitment model. The first opening is
    # fatal. The next two end in a kill, the last one clears after the skill.
    for i in (1, 2, 3):
        before = deepcopy(s)
        after = deepcopy(s)
        after["character"].update(alive=i != 1, health=0 if i == 1 else 80, in_combat=i == 3)
        after["event_sequence"] = i
        events = [] if i == 1 else [dict(kind="xp_gained", target=0xAA, total_exp=50, sequence=i)]
        action = "skill:fight"
        h.db.execute("INSERT INTO decisions(id,scope) VALUES (?, 'approach')", (i,))
        h.db.execute(
            """INSERT INTO transition_records
        (id,stamp,decision,action,args,before,inputs,labels,details)
        VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                i,
                10 * i,
                i,
                action,
                json.dumps(dict(target="0xaa")),
                json.dumps(before),
                json.dumps(dict(features(before, target="0xaa"), failures=0)),
                json.dumps(dict(death=int(i == 1), seconds=3, contact=1)),
                json.dumps(dict(after=after, events=events)),
            ),
        )
        s["event_sequence"] = i
    (tmp_path / "client.jsonl").write_text(
        json.dumps(
            dict(
                kind="unit_changed",
                guid="me",
                flags=0,
                health=80,
                journal_id="session",
                sequence=4,
                t=34,
            )
        )
        + "\n"
    )

    def simulate(**kwargs):
        policy = PredictivePolicy(SimpleNamespace(db=h.db, model=OutcomeModel()), "active")
        rows = modern(h.db, tmp_path, 35, policy, False, **kwargs)
        return rows, policy.history.model.private["combat:commit"]

    rows, trained = simulate(probe_hp=[20, 100])
    assert rows[0]["evidence"] == 0 and rows[1]["choice"] == "defer"
    assert rows[2]["resolved_at"] == 34 and rows[2]["actual"]["xp"] == 50
    assert rows[1]["probes"][20]["hp"] == 20
    assert [x.inputs["health"] for x in trained] == [100] * 3
    assert [r["choice"] for r in rows] == [r["choice"] for r in simulate()[0]]
    assert len(simulate(skip_deferred=True)[1]) == 1
    assert not simulate(train_until=12)[1]
    assert len(simulate(train_until=33)[1]) == 2
    h.db.close()


def test_objective_evidence_survives_restart_and_waits_for_eligible_loot(tmp_path):
    from wowswarm.runtime.objective_outcomes import outstanding, predictions

    s, h = store(tmp_path)
    unit = s["nearby"][0]
    unit["entry"] = 19
    s["quest_log"] = {1: {}, 2: {}}
    s["quests"] = {
        1: dict(objectives=[dict(creature_id=19, kill_count=5)]),
        2: dict(
            objectives=[
                dict(creature_id=25, kill_count=5),
                dict(required_item_id=70, required_item_count=5),
            ]
        ),
    }

    def run(skill, *events):
        start = deepcopy(s)
        h.start("token", None, "skill:" + skill, "1", dict(target=unit["guid"]), start)
        if skill == "fight":
            unit["alive"] = False
        for e in events:
            s["event_sequence"] += 1
            e.update(sequence=s["event_sequence"], journal_id="session")
        h.player.events = lambda kinds, **kw: [
            e for e in events if e["kind"] in kinds and e["sequence"] > kw["after"]
        ]
        h.end("token", "skill_completed")

    def rates():
        return {
            (r["quest"], r["kind"]): (r["trials"], r["rate"])
            for r in predictions(h.model, outstanding(s), unit)
        }

    window = dict(kind="loot_opened", event_source="SMSG_LOOT_RESPONSE", guid=170, items=[])
    kill = dict(kind="xp_gained", exp_type="kill", target=170, total_exp=60)
    run("fight", dict(kill, target=171))
    run("loot", dict(window))
    assert set(rates().values()) == {(0, None)}
    unit["alive"] = True
    run("fight", kill, dict(kind="quest_kill", quest_id=1, creature_id=19, guid=170))
    assert rates() == {(1, "kill"): (1, 1), (2, "kill"): (1, 0), (2, "item"): (0, None)}
    run("loot", dict(window, guid=171))
    assert rates()[2, "item"] == (0, None)
    run("loot", dict(window))
    run("loot", dict(window))
    assert rates()[2, "item"] == (1, 0)
    unit.update(alive=True, guid="0xbb")
    run("fight", dict(kill, target=187))
    run("loot", dict(window, guid=187, items=[dict(item=70)]))
    h.db.close()
    h = Transitions(tmp_path / "memory.sqlite", h.player, "me")
    assert rates()[2, "item"] == (2, 0.5)
    assert rates()[1, "kill"] == (2, 0.5)
    unit["entry"] = 20
    assert set(rates().values()) == {(0, None)}
    h.db.close()


def test_transition_replay_shares_unchanged_items_across_actions(tmp_path):
    import sqlite3

    s, h = store(tmp_path)
    s["inventory"] = [dict(guid="bag", count=3, name=None)]
    s["equipment"] = [dict(guid="helm", durability=2)]
    for i in range(4):
        h.start(str(i), None, "skill:talk", "1", {}, deepcopy(s))
        if i == 1:
            s["inventory"].clear()
            s["equipment"][0]["durability"] = 1
        h.end(str(i), "skill_completed")
    h.db.close()
    db = sqlite3.connect(tmp_path / "memory.sqlite")
    assert db.execute("SELECT count(*) FROM loadouts").fetchone() == (2,)
    before, after = db.execute("SELECT before, details FROM transitions WHERE id=2").fetchone()
    assert json.loads(before)["inventory"] == [dict(guid="bag", count=3, name=None)]
    assert json.loads(before)["equipment"][0]["durability"] == 2
    assert json.loads(after)["after"]["inventory"] == []
    assert json.loads(after)["after"]["equipment"] == s["equipment"]
    db.close()


def test_legacy_history_stays_readable_after_restart(tmp_path):
    import sqlite3

    path = tmp_path / "memory.sqlite"
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE transitions(id INTEGER PRIMARY KEY, stamp, version, token, parent,
        decision, action, revision, args, inputs, location, before, status,
        details, labels, followup)""")
    db.execute("INSERT INTO transitions(id,before) VALUES(1,?)", (json.dumps(scene()),))
    db.commit()
    db.close()
    for _ in range(2):
        _, h = store(tmp_path)
        view, status = h.db.execute("SELECT before,status FROM transitions").fetchone()
        assert json.loads(view) == scene()
        assert status == "unknown"
        h.db.close()


def test_archived_history_is_not_silently_replaced(tmp_path):
    (tmp_path / "memory.sqlite.zst").touch()
    with pytest.raises(FileExistsError, match="Restore archived"):
        store(tmp_path)
    assert not (tmp_path / "memory.sqlite").exists()


def test_live_retention_preserves_rare_and_delayed_predictions(tmp_path, monkeypatch):
    from wowswarm.runtime import training_history, transitions
    from wowswarm.runtime.prediction import PRIVATE_LIMIT

    monkeypatch.setattr(training_history, "REPLAY_ROWS", 8)
    monkeypatch.setattr(transitions, "SWEEP_INTERVAL", 5)
    state = scene()
    player = SimpleNamespace(snapshot=lambda **_: deepcopy(state), events=lambda *a, **kw: [])
    path = tmp_path / "live.sqlite"
    h = Transitions(path, player, "me", bounded=True)
    # A rare observation precedes many identical actions. Receipt arrives after a sweep.
    h.start("rare", None, "action:move_to", "1", {"positional": [4, 1, 0]}, deepcopy(state))
    state["character"]["in_combat"] = True
    h.end("rare", "action_interrupted")
    h.start("outer", None, "skill:talk", "1", {}, deepcopy(state))
    for i in range(PRIVATE_LIMIT + 30):
        state["inventory"] = [dict(guid="item", count=i + 1)]
        h.db.execute("INSERT INTO decisions(reference,chosen) VALUES('old','new')")
        h.start(str(i), "outer", "action:look", "1", {}, deepcopy(state))
        h.end(str(i), "action_completed")
        if i == 20:
            state["character"].update(health=0, alive=False)
            h.follow(state)
            state["character"].update(health=100, alive=True, in_combat=False)
    h.end("outer", "skill_completed")
    assert not h.db.execute("SELECT 1 FROM transitions WHERE token='rare'").fetchone()
    assert h.db.execute("SELECT count(*) FROM transitions").fetchone()[0] <= 14
    assert h.db.execute("SELECT count(*) FROM loadouts").fetchone()[0] <= 15
    assert h.db.execute("SELECT count(*) FROM decisions").fetchone()[0] <= 13
    assert len(h.model.private["action:look"]) == PRIVATE_LIMIT
    before = h.model.predict("action:move_to", {})
    assert before.mean["delayed_death"] == 1
    h.db.close()
    restored = Transitions(path, player, "me", bounded=True)
    assert restored.model.predict("action:move_to", {}) == before
    assert len(restored.model.private["action:look"]) == PRIVATE_LIMIT
    assert restored.total == h.total
    policy = PredictivePolicy(restored, "active")
    assert policy.choices == policy.changed == PRIVATE_LIMIT + 30
    assert restored.db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    restored.db.close()


def test_imported_training_survives_expired_raw_rows(tmp_path, monkeypatch):
    from wowswarm.runtime import training_history

    monkeypatch.setattr(training_history, "REPLAY_ROWS", 2)
    s, h = store(tmp_path)
    for i in range(12):
        h.start(str(i), None, "action:rare" if i == 0 else "action:look", "1", {}, deepcopy(s))
        h.end(str(i), "action_completed")
    before = h.model.predict("action:rare", {})
    assert before.support
    h.db.close()
    for _ in range(2):
        new = Transitions(tmp_path / "memory.sqlite", h.player, "me", bounded=True)
        assert new.total == 12
        assert new.db.execute("SELECT count(*) FROM transitions").fetchone() == (2,)
        assert new.model.predict("action:rare", {}) == before
        new.db.close()


def test_opening_equipment_survives_breakage_and_restart(tmp_path):
    state, history = store(tmp_path)
    state["equipment"] = [
        dict(
            name="Vest",
            guid="0x11",
            entry=12,
            slot=4,
            slot_name="chest",
            resistances=[12],
            stat_bonuses=[(7, 1)],
            durability=1,
            max_durability=30,
        )
    ]
    history.start("pull", None, "skill:fight", "1", {"target": "0xaa"}, deepcopy(state))
    state["character"].update(in_combat=True)
    history.end("pull", "skill_interrupted")
    state["character"].update(in_combat=False, alive=False, health=0)
    state["equipment"][0].update(broken=True, durability=0)
    history.follow(state)
    history.db.close()
    _, restored = store(tmp_path)
    (sample,) = restored.model.private["combat:commit"]
    assert sample.inputs["gear_armor"] == 12
    assert sample.inputs["gear_stamina"] == 1
    assert sample.outcomes["death"] == 1
    restored.db.close()


def test_route_comparison_prices_detours_before_choosing_loot(tmp_path):
    from wowswarm.evaluation.local_tasks import LocalQuestPlanner
    from wowswarm.evaluation.survival import SurvivalPolicy
    from wowswarm.runtime.encounters import EncounterRecorder
    from wowswarm.runtime.skill_effects import STARTER_EFFECTS

    s, h = store(tmp_path)
    survival = SurvivalPolicy(h.player, EncounterRecorder(tmp_path), lambda *a, **kw: None)
    survival.predictions = PredictivePolicy(h, "active")
    s.update(quests={}, quest_log={})
    boar = s["nearby"][0]
    boar.update(position=dict(x=20, y=30, z=0), distance=36)
    chest = dict(name="Chest", type="gameobject", gameobject_type=3, lootable=True, distance=45)
    s["nearby"].extend(
        [
            dict(chest, guid="0x01", position=dict(x=45, y=0, z=0)),
            dict(chest, guid="0x02", position=dict(x=-45, y=0, z=0)),
        ]
    )
    for _ in range(8):
        h.model.learn(
            Example("combat:commit", features(s, target="0xaa"), dict(death=1), opponent="boar")
        )
    planner = LocalQuestPlanner(sustained=True)

    def choose():
        return planner.choose(
            s,
            [],
            {},
            lambda name: STARTER_EFFECTS.get(name, ()),
            h.model,
            assess_route=survival.assess_route,
        )

    async def route(dest):
        return [(0, 0, 0), (20, 30, 0), dest] if dest[0] > 0 else [(0, 0, 0), dest]

    assert choose() == (None, [])
    asyncio.run(planner.preview_moves(SimpleNamespace(walkable_route=route)))
    chosen, rows = choose()
    assert chosen.skill == "loot" and chosen.inputs["target"] == "0x02"
    assert rows[0]["route_exposure"]["cost"] == 0
    assert rows[1]["route_exposure"]["incidental"] == ["0xaa"]
    assert rows[1]["score"] < rows[0]["score"]
    assert not h.db.execute("select count(*) from decisions").fetchone()[0]
    # A new observation after I/O can make this exact detour the better choice.
    assert choose() == (None, [])
    asyncio.run(planner.preview_moves(SimpleNamespace(walkable_route=route)))
    boar.update(position=dict(x=-22, y=0, z=0), distance=22)
    assert choose()[0].inputs["target"] == "0x01"
    h.db.close()


def test_intended_pull_only_exempts_one_guid_and_search_prices_the_same_risk(tmp_path):
    s, h = store(tmp_path)
    policy = PredictivePolicy(h, "active", rng=random.Random(0))
    boar = s["nearby"][0]
    twin = dict(boar, guid="0xbb", position=dict(x=26, y=0, z=0), distance=26)
    s["nearby"].append(twin)
    direct = [(0, 0, 0), (30, 0, 0)]
    clear = [(0, 0, 0), (-30, 0, 0)]
    assert policy.route_exposure(s, direct, intended="0xaa") == dict(cost=0, threats=["0xbb"])
    for _ in range(8):
        h.model.learn(
            Example("combat:commit", features(s, target="0xaa"), dict(death=1), opponent="boar")
        )
    assert policy.route_exposure(s, direct, intended="0xaa")["cost"] > 0
    assert (
        policy.routes("search", s, [(direct[-1], direct, 1, 1), (clear[-1], clear, 0.9, 1)])
        == clear[-1]
    )
    h.db.close()


def test_exposed_only_job_competes_with_reachable_bearings(tmp_path):
    from wowswarm.evaluation.local_tasks import LocalQuestPlanner
    from wowswarm.evaluation.survival import SurvivalPolicy
    from wowswarm.runtime.encounters import EncounterRecorder
    from wowswarm.runtime.skill_effects import STARTER_EFFECTS

    s, h = store(tmp_path)
    survival = SurvivalPolicy(h.player, EncounterRecorder(tmp_path), lambda *a, **kw: None)
    survival.predictions = PredictivePolicy(h, "active")
    s.update(quests={}, quest_log={})
    s["nearby"].append(
        dict(
            name="Chest",
            type="gameobject",
            gameobject_type=3,
            lootable=True,
            guid="0x02",
            distance=45,
            position=dict(x=45, y=0, z=0),
        )
    )
    for _ in range(8):
        h.model.learn(
            Example("combat:commit", features(s, target="0xaa"), dict(death=1), opponent="boar")
        )
    planner = LocalQuestPlanner(sustained=True)

    async def route(dest, **kw):
        return [(0, 0, 0), dest]

    async def project(*point, **kw):
        return point if abs(point[1]) < 1 else None

    player = SimpleNamespace(walkable_route=route, project_walkable=project)
    for _ in range(4):
        chosen, rows = planner.choose(
            s,
            [],
            {},
            lambda name: STARTER_EFFECTS.get(name, ()),
            h.model,
            assess_route=survival.assess_route,
            require_routes=True,
        )
        if chosen:
            break
        asyncio.run(planner.preview_moves(player))
    assert chosen and chosen.skill == "move_by_bearing" and chosen.inputs["heading"] == "S"
    assert not planner.paths.pending and not planner.probe_request
    assert rows[0]["route_exposure"] == dict(path="navmesh", incidental=[], cost=0)
    assert any(r["steps"][0]["action"] == "loot" and r["route_exposure"]["cost"] > 0 for r in rows)
    h.db.close()


def test_no_path_requires_both_failed_dispatch_and_fresh_preview(tmp_path):
    from wowswarm.evaluation.local_tasks import LocalQuestPlanner
    from wowswarm.runtime.skill_effects import STARTER_EFFECTS

    s, h = store(tmp_path)
    s.update(quests={}, quest_log={})
    s["nearby"][0].update(static_faction_reaction="neutral")
    planner = LocalQuestPlanner(sustained=True)
    policy = PredictivePolicy(h, "active")

    def risk(snapshot, skill, points, intended):
        return policy.route_exposure(snapshot, points, intended=intended)

    async def project(*point, **kw):
        return point

    async def choose(recent, status):
        async def route(end, **kw):
            if end == (20, 0, 0):
                if status == "timeout":
                    raise TimeoutError
                if status == "blocked":
                    return None
            return [(0, 0, 0), end]

        for _ in range(4):
            op, rows = planner.choose(
                s,
                [],
                {},
                lambda skill: STARTER_EFFECTS.get(skill, ()),
                h.model,
                recent=recent,
                require_routes=True,
                assess_route=risk,
            )
            if op:
                return op, rows
            await planner.preview_moves(
                SimpleNamespace(walkable_route=route, project_walkable=project)
            )
        pytest.fail("route checks did not converge")

    failure = dict(
        action="fight", args=dict(target="0xaa"), position=[0, 0], result="blocked", no_path=True
    )
    assert asyncio.run(choose([], "blocked"))[0].skill == "fight"
    op, rows = asyncio.run(choose([failure], "blocked"))
    assert op.skill == "move_by_bearing"
    assert all(row["steps"][0]["action"] != "fight" for row in rows)
    assert asyncio.run(choose([failure], "timeout"))[0].skill == "fight"
    assert asyncio.run(choose([failure], "open"))[0].skill == "fight"
    h.db.close()


def test_comparable_encounters_fill_the_prior_before_distant_fights_can_dilute_it():
    model = OutcomeModel()
    for _ in range(100):
        model.learn(
            Example(
                "combat:commit", dict(target_delta=-3), dict(death=0, work=1), opponent="rodent"
            )
        )
    model.learn(Example("combat:commit", dict(target_delta=7), dict(death=1), opponent="wolf"))
    model.learn(
        Example("combat:commit", dict(target_delta=7), dict(death=0, work=1), opponent="bear")
    )
    est = model.predict("combat:commit", dict(target_delta=7), opponent="crawler")
    # A shared pool of about one observation, with missing labels left out.
    assert est.pooled_support["death"] == pytest.approx(1, abs=0.001)
    assert est.adjusted("death") == pytest.approx(0.25, abs=0.001)
    assert est.adjusted("work") == pytest.approx(0.25, abs=0.001)
    assert est.adjusted("missing", 0.4) == 0.4
    model.learn(
        Example("combat:commit", dict(target_delta=7), dict(death=0, work=1), opponent="crawler")
    )
    direct = model.predict("combat:commit", dict(target_delta=7), opponent="crawler")
    assert direct.pooled_support["death"] == pytest.approx(0.5, abs=0.001)
    assert direct.adjusted("death") == pytest.approx(0.25 / 3, abs=0.001)
    assert direct.adjusted("work") == pytest.approx(1.25 / 3, abs=0.001)


def test_small_incidental_loss_changes_direction_without_vetoing_a_pull(tmp_path):
    from wowswarm.evaluation.local_navigation import EXPLORATION_GROUND_SEARCH, CandidatePaths
    from wowswarm.evaluation.quest_skills import scout_endpoint
    from wowswarm.evaluation.starter_tactics import uncertainty, value
    from wowswarm.runtime.commitment import contact_inputs, forecast
    from wowswarm.runtime.task_planner import Candidate, Fact, Operator

    s, h = store(tmp_path)
    policy = PredictivePolicy(h, "active")
    x = features(s, target="0xaa")
    history = contact_inputs(x, s)

    def assess(snapshot, skill, points, intended):
        return policy.route_exposure(snapshot, points, intended=intended)

    origin = (0, 0, 0)
    paths = {}
    plans = []
    for heading, point in [("N", (30, 0, 0)), ("S", (-30, 0, 0))]:
        op = Operator("move_by_bearing", dict(heading=heading, yards=30), frozenset(), frozenset())
        plans.append(Candidate(Fact("discovered"), (op,), 0))
        paths[scout_endpoint(origin, heading, 30), EXPLORATION_GROUND_SEARCH] = [origin, point]

    def rank():
        return CandidatePaths().compare(s, plans, {}, origin, assess, paths)

    assert rank()[0][0] == plans[0]
    h.model.learn(
        Example("combat:commit", history, dict(health_change=-0.25, death=0), opponent="wolf")
    )
    est = forecast(h.model, s, "0xaa", x)
    loss = -value(est, reserve=True)
    assert 0 < loss < uncertainty(est)
    ranked, details = rank()
    assert ranked[0] == plans[1]
    assert details[id(plans[0].steps[0])]["cost"] == round(loss, 4)
    assert policy.preview_approach(s, "fight", "0xaa", "balanced") == "proceed"
    for _ in range(5):
        h.model.learn(
            Example("combat:commit", history, dict(death=0, xp=50, work=1), opponent="boar")
        )
    assert rank()[0][0] == plans[0]
    assert policy.preview_approach(s, "fight", "0xaa", "balanced") == "proceed"
    h.db.close()


def test_quest_effort_counts_only_dispatched_work_and_resets_on_credit(tmp_path, monkeypatch):
    from wowswarm.runtime.objective_outcomes import quest_forecast

    state, history = store(tmp_path)
    state.update(
        quest_log={1: {}, 2: {}}, quests={1: dict(quest_level=2, max_level_money_reward=40)}
    )
    now = [0]
    monkeypatch.setattr("wowswarm.runtime.transitions.time.monotonic", lambda: now[0])

    def act(name, args, seconds):
        history.start("a", None, "skill:" + name, "1", args, deepcopy(state))
        now[0] += seconds
        history.end("a", "skill_completed")

    act("explore_for", dict(quest=1, target="Boar"), 30)
    act("rest", {}, 40)
    assert history.model.quest_seconds == {1: 30}
    history.db.close()
    now[0] += 600
    history = Transitions(tmp_path / "memory.sqlite", history.player, "me")
    assert quest_forecast(history.model, state, 1, "explore_for")["active_seconds"] == 30
    assert "quest:reward" not in history.model.private
    history.quest_intent = ("skill:fight", dict(target="0xaa"), (1,))
    history.player.events = lambda *a, **kw: [
        dict(kind="quest_kill", quest_id=1, creature_id=2, guid=170)
    ]
    act("fight", dict(target="0xaa"), 20)
    assert history.model.quest_seconds == {}
    history.player.events = lambda *a, **kw: [
        dict(kind="quest_rewarded", quest_id=1, experience_reward=85)
    ]
    act("turn_in", dict(quest=1), 2)
    sample = history.model.private["quest:reward"][-1]
    assert sample.inputs == dict(quest_level=2, quest_delta=-1, max_level_money_reward=40)
    assert sample.outcomes == dict(xp=85)

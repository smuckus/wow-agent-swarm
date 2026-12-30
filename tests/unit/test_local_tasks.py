"""Exercise the search separately from the starter policy and the live server."""

import asyncio

import pytest

from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.runtime.prediction import Example, OutcomeModel, features
from wowswarm.runtime.skill_effects import STARTER_EFFECTS
from wowswarm.runtime.task_planner import Fact, Operator, alternatives


def test_regression_chains_prerequisites_and_does_not_assume_success():
    key, power, open_door = Fact("key"), Fact("power"), Fact("open")
    actions = [
        Operator("unlock", {}, frozenset({key, power}), frozenset({open_door})),
        Operator("pick_up", {}, frozenset(), frozenset({key})),
        Operator("switch", {}, frozenset(), frozenset({power})),
    ]
    goals = {open_door: 5}
    [plan] = alternatives(set(), goals, actions)
    assert [a.skill for a in plan.steps] == ["switch", "pick_up", "unlock"]
    assert not alternatives(set(), goals, actions, depth=2)
    assert not alternatives(set(), goals, actions, expansions=1)
    assert not alternatives({open_door}, goals, actions)
    assert alternatives({power}, goals, actions)[0].steps[0].skill == "pick_up"
    assert not alternatives(
        set(),
        goals,
        [*actions[:2], Operator("cycle", {}, frozenset({open_door}), frozenset({power}))],
    )


def test_limit_and_forecasts_apply_to_distinct_executable_actions():
    goal = Fact("seen")
    actions = [Operator("look", {"at": i}, frozenset(), frozenset({goal})) for i in [1, 1, 2, 3]]
    calls = []

    def forecast(action):
        calls.append(action.inputs["at"])
        return calls[-1]

    choices = alternatives(set(), {goal: 1}, actions, limit=2, estimate=forecast)
    assert calls == [1, 2]
    assert choices[0].steps[0].inputs == {"at": 2}


@pytest.fixture
def state():
    return dict(
        character=dict(map_id=1, guid="0xA", alive=True), nearby=[], quest_log={}, quests={}
    )


def score_options(planner, state, preferred, sightings=None):
    # Test the planner boundary with explicit scores, independent of the torch install.
    def scores(pairs):
        return [1.0 if action.startswith(preferred) else -1.0 for _, action in pairs]

    async def prepare():
        if not await planner.prepare(state, sightings or {}, scores, 0):
            assert await planner.prepare(state, sightings or {}, scores, 0)

    asyncio.run(prepare())


def choose(state, entries=(), *, planner=None, effects=STARTER_EFFECTS, model=None, preferred=None):
    planner = planner or LocalQuestPlanner()
    if preferred:
        score_options(planner, state, preferred)
    names = [u["name"] for u in state["nearby"]]
    dots = [d["name"] for d in state.get("minimap_turn_ins", ())]
    selectors = {"talk": ("target", names), "approach_known_target": ("target", names + dots)}
    return planner.choose(state, entries, selectors, lambda skill: effects.get(skill, ()), model)


def test_only_live_dialog_can_bind_a_quest_or_reward(state):
    npc = dict(name="Any Name", guid="0xF", alive=True, distance=5, quest_status="available")
    state["nearby"] = [npc]
    assert choose(state)[0].skill == "talk"
    accept = dict(action="accept", quest=91037)
    assert choose(state, [accept])[0].skill == "accept"
    state["quest_log"][91037] = {}
    state["quests"][91037] = {"objective_text": "Return to Any Name."}
    npc.update(quest_marker="yellow_question_mark", quest_status="reward")
    reward = dict(action="turn_in", target=npc["name"], quest=91037, choice="0 (Any item)")
    assert choose(state, [accept, reward | {"quest": 99}])[0].skill == "talk"
    assert choose(state, [reward])[0].inputs == dict(
        target="Any Name", quest=91037, choice="0 (Any item)"
    )
    assert choose(state, [reward], effects={"talk": STARTER_EFFECTS["talk"]})[0].skill == "talk"


def test_dot_gives_tentative_plan_without_granting_sight_or_access(state):
    planner = LocalQuestPlanner()
    state["quest_log"][98] = {}
    state["quests"][98] = {"objective_text": "Speak with Test Character."}
    state["minimap_turn_ins"] = [dict(name="Test Character", approx_yards=45)]
    selected, choices = choose(state, planner=planner)
    assert selected.skill == "approach_known_target"
    assert [s["action"] for s in choices[0]["steps"]] == ["approach_known_target", "talk"]
    state["minimap_turn_ins"].clear()
    selected, _ = choose(state, planner=planner)
    assert selected.skill == "move_by_bearing"  # a name in prose cannot manufacture a sighting
    state["quest_log"].clear()
    assert choose(state, planner=planner)[0].skill == "move_by_bearing"


def test_missing_evidence_and_repeated_search(state):
    planner = LocalQuestPlanner()
    first, _ = choose(state, planner=planner)
    state["character"]["position"] = {"x": 32, "y": 0, "z": 0}
    second, _ = choose(state, planner=planner)
    assert first.skill == second.skill == "move_by_bearing"
    assert choose(state, effects={}) == (None, [])
    state["quest_log"][90] = {}
    assert choose(state)[0].skill == "read"
    state["character"]["alive"] = False
    assert choose(state)[0].skill == "recover_corpse"


def test_live_kill_counter_and_combat_eligibility(state):
    objective = dict(creature_id=91, kill_count=2, server_count=1)
    state["quest_log"][23] = {}
    state["quests"][23] = dict(objective_text="Defeat two creatures.", objectives=[objective])
    unit = dict(type="creature", name="Crab", guid="0xC", entry=91, alive=True, distance=6)
    state["nearby"] = [unit | dict(guid="0xD", static_faction_reaction="friendly"), unit]
    selected, options = choose(state, preferred="fight  on Crab")
    assert options[0]["subject"] == "Crab"
    assert selected.skill == "fight" and selected.inputs == {"target": "0xC"}
    objective["server_count"] = 2
    assert choose(state, preferred="fight  on Crab")[0].skill == "move_by_bearing"


def test_private_evidence_can_change_choice(state):
    state["quest_log"][34] = {}
    state["nearby"] = [dict(name="One", guid="0x1", quest_status="available", alive=True)]
    model = OutcomeModel()
    assert choose(state, model=model)[0].skill == "read"
    for _ in range(8):
        model.learn(Example("skill:read", features(state), {"death": 1}))
    assert choose(state, model=model)[0].skill == "talk"
    assert choose(state, model=OutcomeModel())[0].skill == "read"


def test_local_mode_rejects_backends(tmp_path):
    with pytest.raises(ValueError, match="inference"):
        QuestBaseline(
            None,
            None,
            None,
            tmp_path,
            "reward",
            local_planner=LocalQuestPlanner(),
            map_search_backend=object(),
        )


def test_local_cli_ignores_inference_settings(monkeypatch, tmp_path):
    from wowswarm.evaluation import quest_baseline

    monkeypatch.setenv("WOWSWARM_EVAL_PASSWORD", "unused")
    monkeypatch.delenv("WOWSWARM_BENCHMARK_TOKENIZER", raising=False)
    monkeypatch.setenv("WOWSWARM_LEARNING_MODEL", "unused")
    monkeypatch.setenv("WOWSWARM_SEARCH_VISION_MODEL", "unused")
    monkeypatch.setattr(quest_baseline.ServerSettings, "from_env", lambda: None)
    monkeypatch.setattr(
        quest_baseline.InferenceSettings, "from_env", lambda: pytest.fail("inference config loaded")
    )

    async def run(settings, inference, tokenizer, *args, **kwargs):
        assert inference is tokenizer is None
        assert kwargs["search_vision_inference"] is kwargs["learning_inference"] is None
        assert kwargs["required_rewards"] == 1
        return {}

    monkeypatch.setattr(quest_baseline, "run_evaluation", run)
    assert (
        quest_baseline.main(
            ["--local", "--account", "unused", "--character", "test", "--state-dir", str(tmp_path)]
        )
        == 0
    )


def sustained(state, planner=None, **selectors):
    planner = planner or LocalQuestPlanner(sustained=True)
    choices = {"talk": ("target", []), "approach_known_target": ("target", []), **selectors}
    return planner.choose(state, [], choices, lambda name: STARTER_EFFECTS.get(name, ()))[0]


def test_sustained_mode_rests_or_equips_using_current_character(state):
    state["character"].update(health=20, max_health=100)
    assert sustained(state).skill == "rest"
    state["character"].update(health=100)
    item = dict(entry=21, eligibility="eligible", adds_slots=6, call={"action": "equip"})
    state["equipment_options"] = [item | dict(eligibility="blocked", entry=20), item]
    assert sustained(state).inputs == dict(item=21)
    item["eligibility"] = "unverified"
    assert sustained(state).skill == "move_by_bearing"
    state["character"].update(mana=10, max_mana=100)
    state["consumables"] = [dict(entry=18, effect="Drink", call={"action": "rest"})]
    assert sustained(state).inputs == dict(item=18)


def test_sustained_only_binds_quest_drop_on_actual_gain(state):
    from copy import deepcopy

    planner = LocalQuestPlanner(sustained=True)
    state["quest_log"][1] = {}
    state["quests"][1] = dict(
        objective_text="Collect three shells.",
        objectives=[dict(required_item_id=123, required_item_count=3)],
    )
    corpse = dict(type="creature", name="Crab", alive=False, lootable=True, guid="0xF", distance=2)
    state["nearby"] = [corpse]
    state["storage_capacity"] = dict(free_slots=0)  # coins and existing stacks still fit
    action = sustained(state, planner)
    assert action.skill == "loot" and action.inputs == {"target": "0xF"}
    agent = planner.adventure
    agent.observe_result("loot", action.inputs, state, state, "done", "stored")
    assert not agent.sources
    after = deepcopy(state)
    after["quests"][1]["objectives"][0]["inventory_count"] = 1
    agent.observe_result("loot", action.inputs, state, after, "done", "stored")
    after["nearby"].clear()
    assert sustained(after, planner).inputs == dict(target="Crab", quest=1)
    assert not LocalQuestPlanner(sustained=True).adventure.sources
    after["quests"][1]["objectives"][0]["inventory_count"] = 3
    assert sustained(after, planner).skill == "move_by_bearing"


def test_prose_alone_never_binds_a_recipient(state):
    state["quest_log"][1] = {}
    state["quests"][1] = dict(
        objective_text="Deliver this letter to Alice Blue.",
        objectives=[dict(required_item_id=123, required_item_count=1, inventory_count=1)],
    )
    planner = LocalQuestPlanner(sustained=True)
    chosen, _ = planner.choose(
        state,
        [],
        {"approach_known_target": ("target", ["Old Friend"])},
        STARTER_EFFECTS.get,
    )
    assert chosen.skill == "move_by_bearing"


def test_sustained_progress_uses_quest_counters_and_xp(state):
    planner = LocalQuestPlanner(sustained=True)
    a = planner.adventure
    state["quest_log"][1] = {}
    row = dict(kill_count=2, creature_id=31)
    state["quests"][1] = dict(objectives=[row])
    a.observe(state, 0)
    a.trace.extend(["move_by_bearing", "approach_known_target"] * 3)
    a.observe_result(
        "approach_known_target", {"target": "Someone"}, state, state, "needs_replan", "blocked"
    )
    a.observe(state, 100)
    assert {b["reason"] for b in a.blockers} == {
        "action_cycle",
        "no_xp_or_quest_progress",
        "action_failed",
    }
    row["server_count"] = 1
    a.observe(state, 101)
    assert not a.blockers and a.context["seconds_without_progress"] == 0
    row["target_name"] = "Newly learned name"
    a.observe(state, 210)
    assert a.context["seconds_without_progress"] == 109
    state["character"]["sheet"] = {"xp": 45}
    a.observe(state, 212)
    assert not a.blockers
    for t in (220, 230):
        state["character"]["alive"] = False
        a.observe(state, t)
        state["character"]["alive"] = True
        a.observe(state, t + 1)
    assert a.blockers[0]["reason"] == "repeated_deaths"


def test_sustained_services_require_observed_offers_and_eligible_goods(state):
    state["character"].update(money=99, level=2, position=dict(x=0, y=0, z=0))
    assert sustained(state, train=("offer", [3, "Spark"])).inputs == dict(offer=3)
    state["equipment"] = [dict(guid="0xA", broken=True, slot_name="chest", base_repair_copper=50)]
    state["nearby"] = [
        dict(
            guid="0xB",
            alive=True,
            type="creature",
            distance=3,
            name="Smith",
            can_repair=True,
            is_vendor=True,
            static_faction_reaction="friendly",
        )
    ]
    assert sustained(state).inputs == dict(target="Smith", slot="chest")
    state["equipment"].clear()
    state["storage_capacity"] = dict(free_slots=0)
    junk = dict(entry=71, name="Old Hair", guid="0xC", count=2, quality="poor", sell_price=1)
    state["inventory"] = [junk]
    assert sustained(state).inputs == dict(target="Smith", item="0xC", count=2)
    junk["category"] = "Quest"
    assert sustained(state).skill == "sell"
    junk["sell_price"] = 0
    assert sustained(state).skill != "sell"


def test_named_recipient_uses_saved_location_before_search(state):
    state["quest_log"][1] = {"complete": True}
    state["quests"][1] = dict(objective_text="Collect four scales, then return to Keeper West.")
    planner = LocalQuestPlanner(sustained=True)
    selectors = {"approach_known_target": ("target", ["keeper west"]), "talk": ("target", [])}
    score_options(
        planner, state, "turn_in  on keeper west", {"keeper west": dict(map_id=1, npc_flags=2)}
    )
    choice, options = planner.choose(state, [], selectors, STARTER_EFFECTS.get)
    assert choice.skill == "approach_known_target" and choice.inputs == {"target": "keeper west"}
    assert "turn_in" not in [plan["steps"][0]["action"] for plan in options]
    # A failed approach can invalidate a stale sighting.
    selectors["approach_known_target"] = ("target", [])
    assert planner.choose(state, [], selectors, STARTER_EFFECTS.get)[0].skill == "move_by_bearing"


def test_prediction_observes_marker_displacement_without_sight(state):
    dot = dict(name="Guide", bearing="W", approx_yards=10, approx_vertical_yards=-55)
    state["minimap_turn_ins"] = [dot]
    x = features(state, target="guide")
    assert x["dot_horizontal"] == 10 and x["dot_vertical"] == -55
    assert not x["target_visible"]
    state["minimap_turn_ins"].append(dict(dot, bearing="E"))
    assert "dot_vertical" not in features(state, target="Guide")


@pytest.fixture
def task(state):
    state["quest_log"][91] = {"counts": [0]}
    state["quests"][91] = dict(
        objective_text="Use the Bell on Wayward Calves while enchanted. Return to Farmer Wil.",
        source_item_id=22,
        objectives=[dict(creature_id=28, kill_count=2, server_count=0, target_name="Wayward Calf")],
    )
    state["inventory"] = [
        dict(entry=22, name="Bell", activation=dict(implicit=False, range_yards=10)),
        dict(entry=23, name="Horn", activation=dict(implicit=True)),
    ]
    calf = dict(type="creature", name="Wayward Calf", entry=28, alive=True)
    state["nearby"] = [
        dict(calf, guid="0xA1", distance=2),
        dict(calf, guid="0xA2", distance=13, auras=[dict(name="Enchanted Animal")]),
        dict(calf, guid="0xA3", entry=29, name="Farmer Wil", distance=1),
    ]
    return state


def test_approach_then_use_specific_guid(task):
    task["nearby"][0]["distance"] = 22
    planner = LocalQuestPlanner()
    first, options = choose(task, planner=planner, preferred="use Bell on Wayward Calf")
    assert first.skill == "approach_known_target" and first.inputs == {"target": "0xA2"}
    assert options[0]["steps"][1] == {"action": "use", "item": 22, "target": "0xA2"}
    task["nearby"][1]["distance"] = 6
    action, _ = choose(task, planner=planner, preferred="use Bell on Wayward Calf")
    assert action.skill == "use" and action.inputs == {"item": 22, "target": "0xA2"}
    assert (
        choose(task, planner=planner, preferred="use Bell on Wayward Calf")[0].inputs.get("target")
        != "0xA2"
    )
    assert task["quests"][91]["objectives"][0]["server_count"] == 0


@pytest.mark.parametrize(
    "case",
    ["absent", "complete", "failed", "missing", "passive", "unrelated", "credited", "unseen"],
)
def test_no_speculative_item_use(task, case):
    if case == "absent":
        task["quest_log"].clear()
    elif case in ("complete", "failed"):
        task["quest_log"][91][case] = True
    elif case == "missing":
        task["inventory"].pop(0)
    elif case == "passive":
        del task["inventory"][0]["activation"]
    elif case == "unrelated":
        task["quests"][91]["objective_text"] = "Take the Bell to Farmer Wil."
    elif case == "credited":
        task["quests"][91]["objectives"][0]["server_count"] = 2
    else:
        task["nearby"] = task["nearby"][2:]
    _, options = choose(
        task, preferred="never" if case == "unrelated" else "use Bell on Wayward Calf"
    )
    assert all(step["action"] != "use" for p in options for step in p["steps"])


def test_targeted_tooltip_on_corpse_without_counter_or_source(task):
    task["quests"][91] = dict(objective_text="Use the Bell after the battle.")
    task["inventory"][0]["activation"]["description"] = "Use on the fallen body of a Wayward Calf."
    task["nearby"][1].update(alive=False, distance=4)
    task["inventory"][0]["category"] = "Quest"
    chosen, _ = choose(task, preferred="use Bell on Wayward Calf (dead)")
    assert chosen.skill == "use" and chosen.inputs == {"item": 22, "target": "0xA2"}


def test_pending_creature_counter_does_not_override_corpse_use_binding(task):
    task["nearby"] = [dict(task["nearby"][0], alive=False, lootable=False)]
    chosen, options = choose(task, preferred="use Bell on Wayward Calf (dead)")
    assert chosen.skill == "use" and chosen.inputs["target"] == "0xA1"
    assert all(p["steps"][0]["action"] != "explore_for" for p in options)


def test_proximity_does_not_pass_a_target_and_rechecks_after_moving(task):
    task["quests"][91] = dict(objective_text="Use the Bell near the Crystals.")
    task["inventory"][0]["activation"].update(implicit=True, proximity=True)
    task["nearby"] = [dict(type="gameobject", name="Crystal", guid="0xAA", distance=20)]
    task["inventory"][0]["category"] = "Quest"
    planner = LocalQuestPlanner()
    assert (
        choose(task, planner=planner, preferred="use Bell near Crystal")[0].skill
        == "approach_known_target"
    )
    task["nearby"].clear()
    assert choose(task, planner=planner, preferred="use Bell near Crystal")[0].skill != "use"
    task["nearby"] = [dict(type="gameobject", name="Crystal", guid="0xAB", distance=2)]
    chosen, _ = choose(task, planner=planner, preferred="use Bell near Crystal")
    assert chosen.skill == "use" and chosen.inputs == {"item": 22}
    task["channel"] = {"spell": 20}
    assert choose(task, planner=planner, preferred="use Bell near Crystal") == (None, [])


def test_aura_words_in_text_do_not_grant_targeting_knowledge(task):
    assert choose(task, preferred="use Bell on Wayward Calf")[0].inputs == {
        "item": 22,
        "target": "0xA1",
    }
    task["nearby"][1]["auras"] = []
    assert choose(task, preferred="use Bell on Wayward Calf")[0].inputs == {
        "item": 22,
        "target": "0xA1",
    }


def test_item_wait_requires_own_launch_and_channel_completion():
    import asyncio
    from types import SimpleNamespace

    from wowswarm.player import PlayerAPI

    rows = [dict(kind="spell_launched", spell=38, caster="0x2")]
    channel = {"spell": 38}

    async def wait_until(check, timeout):
        assert not check()
        rows.append(dict(kind="spell_launched", spell=38, caster="0x1"))
        assert not check()
        channel.clear()
        return check()

    player = PlayerAPI(
        SimpleNamespace(
            guid=1,
            dead=False,
            wait_until=wait_until,
            journal=SimpleNamespace(query=lambda kinds, after: rows),
            channel_state=lambda: channel,
        )
    )
    assert asyncio.run(player.wait_for_item_cast(38, 12)) == {"result": "launched"}


def test_repeated_partial_approach_does_not_reopen_same_minimap_search(state):
    import asyncio

    from wowswarm.evaluation.quest_skills import PARTIAL_APPROACH, QuestSkills

    npc = dict(
        name="Trainer",
        guid="0xF",
        alive=True,
        distance=20,
        quest_marker="yellow_question_mark",
        position=dict(x=20, y=4, z=1),
    )
    state["character"]["position"] = dict(x=12, y=0, z=0)
    state["quest_log"][17] = dict(complete=True)
    state["quests"][17] = dict(objective_text="Speak with Trainer.")
    state["minimap_turn_ins"] = [dict(name="Trainer", approx_yards=9)]
    before = state | dict(nearby=[npc])
    planner = LocalQuestPlanner(sustained=True)

    class Context:
        async def action(self, name, *args):
            assert name == "move_to"
            return dict(result="partial")

        def snapshot(self, **kwargs):
            return state

    result = asyncio.run(QuestSkills._approach(Context(), npc))
    assert result.reason == PARTIAL_APPROACH
    for _ in range(2):
        assert choose(before, planner=planner)[0].skill == "talk"
        planner.adventure.observe_result(
            "talk", {"target": npc["guid"]}, before, state, result.status, result.reason
        )

    assert choose(state, planner=planner)[0].skill == "move_by_bearing"
    assert any(b["reason"] == "partial_approach" for b in planner.adventure.blockers)
    away = state | dict(character=state["character"] | dict(position=dict(x=250, y=0, z=0)))
    assert choose(away, planner=planner)[0].skill == "move_by_bearing"
    assert choose(before, planner=planner)[0].skill == "move_by_bearing"
    other = npc | dict(guid="0xB", distance=3)
    choice, _ = choose(state | dict(nearby=[npc, other]), planner=planner)
    assert choice.inputs == dict(target="0xB")
    moved = npc | dict(position=dict(x=9, y=0, z=0), distance=3)
    assert choose(state | dict(nearby=[moved]), planner=planner)[0].skill == "talk"
    assert not planner.adventure.partial_paths


def test_local_planner_scores_escape_and_limits_relocation_to_failed_walkable_exits(state):
    planner = LocalQuestPlanner(sustained=True)
    state["character"].update(position=dict(x=10, y=11, z=2))
    recent = [
        dict(action="move_by_bearing", result=result, position=[10, 11])
        for result in ("partial", "no route", "partial")
    ]

    def select():
        return planner.choose(
            state,
            [],
            {"talk": ("target", []), "approach_known_target": ("target", [])},
            lambda name: STARTER_EFFECTS.get(name, ()),
            recent=recent,
        )[0].skill

    state["character"]["in_combat"] = True
    assert select() == "move_by_bearing"
    state["character"]["in_combat"] = False
    assert select() == "walk_out_of_obstacle"
    recent.append(
        dict(action="walk_out_of_obstacle", result="No walkable exit found.", position=[11, 11])
    )
    assert select() == "request_unstuck"
    assert select() == "move_by_bearing"
    planner.recovery_due.clear()
    recent[:] = [
        dict(
            action="explore_for", result="No reachable search viewpoint nearby.", position=[11, 11]
        )
    ] * 5
    assert select() == "move_by_bearing"


def test_blocked_walk_compares_ready_home_travel_as_its_own_skill(state):
    planner = LocalQuestPlanner(sustained=True)
    state["character"].update(position=dict(x=10, y=10, z=1))
    home = dict(action="use", item="Hearthstone", target="self")
    state["home_travel"] = dict(call=home)
    recent = [dict(action="move_by_bearing", result="no route", position=[10, 10])] * 4

    def rank():
        return planner.choose(
            state, [], {}, lambda name: STARTER_EFFECTS.get(name, ()), recent=recent
        )

    selected, choices = rank()
    assert selected.skill == "walk_out_of_obstacle"
    assert all(c["steps"][0] != home for c in choices)
    recent.append(
        dict(action="walk_out_of_obstacle", result="No walkable exit found.", position=[10, 10])
    )
    selected, choices = rank()
    assert any(c["steps"][0] == home for c in choices)
    assert selected.skill == "request_unstuck"
    recent.append(
        dict(
            action="request_unstuck", status="needs_replan", result="on cooldown", position=[10, 10]
        )
    )
    assert rank()[0].skill == "use"
    planner.recovery_due.clear()
    state["home_travel"] = dict(blocker="On cooldown.")
    assert all(c["steps"][0] != home for c in rank()[1])


@pytest.mark.parametrize(
    "objective",
    ["Find Tori by the cave to the north.", "Explore Echo Cavern, then return to Keeper West."],
)
def test_missing_counters_do_not_imply_return_to_known_giver(state, objective):
    state["quest_log"][1] = {"complete": False}
    state["quests"][1] = dict(objective_text=objective, objectives=[dict(kill_count=0)])
    planner = LocalQuestPlanner(sustained=True)

    def plan():
        return planner.choose(
            state,
            [],
            {"approach_known_target": ("target", ["keeper west"])},
            STARTER_EFFECTS.get,
        )

    selected, choices = plan()
    assert selected.skill == "move_by_bearing"
    assert all(c["subject"] != "Keeper West" for c in choices)
    state["quest_log"][1]["complete"] = True
    assert plan()[0].skill == "move_by_bearing"


def test_reward_can_require_more_than_one_free_slot(state):
    planner = LocalQuestPlanner(sustained=True)
    state["character"]["position"] = dict(x=0, y=0, z=0)
    state["quest_log"][17] = dict(complete=True)
    state["quests"][17] = dict(objective_text="Speak with Guide.")
    state["storage_capacity"] = dict(free_slots=1)
    state["inventory"] = [
        dict(entry=71, name="Old Hair", guid="0xC", count=2, quality="poor", sell_price=1)
    ]
    state["nearby"] = [
        dict(guid="0xD", name="Guide", alive=True, distance=3, quest_marker="yellow_question_mark"),
        dict(
            guid="0xE",
            name="Smith",
            alive=True,
            distance=3,
            is_vendor=True,
            type="creature",
            static_faction_reaction="friendly",
        ),
    ]
    args = dict(target="Guide", quest=17)
    entries = [dict(action="turn_in", **args)]
    assert choose(state, entries, planner=planner)[0].skill == "turn_in"
    planner.adventure.observe_result(
        "turn_in", args, state, state, "needs_replan", "inventory_full"
    )
    _, choices = choose(state, entries, planner=planner)
    assert any(b["reason"] == "reward_needs_space" for b in planner.adventure.blockers)
    assert {"turn_in", "sell", "talk"} <= {o["steps"][0]["action"] for o in choices}
    state["storage_capacity"]["free_slots"] = 2
    assert choose(state, entries, planner=planner)[0].skill == "turn_in"


def test_open_ground_scout_does_not_walk_a_compass_circle(state):
    import math

    from wowswarm.evaluation.quest_skills import HEADINGS

    planner = LocalQuestPlanner(sustained=True)
    pos = state["character"]["position"] = dict(x=0, y=0, z=0)
    visited = [(0, 0)]
    for _ in range(24):
        move, _ = choose(state, planner=planner)
        assert move.skill == "move_by_bearing"
        angle = math.radians(HEADINGS[move.inputs["heading"]])
        pos["x"] += move.inputs["yards"] * math.cos(angle)
        pos["y"] += move.inputs["yards"] * math.sin(angle)
        point = (pos["x"], pos["y"])
        assert min(math.dist(point, previous) for previous in visited) > 12
        visited.append(point)


@pytest.mark.parametrize("kind", ["fire", "slime", "lava", "drowning", "exhausted"])
def test_recurring_own_damage_bids_for_movement_then_resumes_rest(state, kind):
    pos = dict(x=-559, y=-4219, z=0)
    state["character"].update(position=pos, health=15, max_health=162)
    state["environmental_damage"] = dict(
        target="0xA", damage_type=kind, damage=15, age_seconds=3.9, map_id=1, position=pos
    )
    planner = LocalQuestPlanner(sustained=True)
    water = kind in {"drowning", "exhausted"}
    assert sustained(state, planner).skill == ("leave_water" if water else "walk_out_of_obstacle")
    assert features(state)["environmental_hit"] == round(15 / 162, 4)
    # No route available on the first attempt. A different movement should compete.
    assert sustained(state, planner).skill == "move_by_bearing"
    state["character"]["position"] = dict(pos, x=-535)
    assert sustained(state, planner).skill == "rest"
    assert features(state)["environmental_hit"] == 0


@pytest.mark.parametrize(
    "change",
    [
        dict(target="0xB"),
        dict(age_seconds=9),
        dict(damage=0),
        dict(damage_type="fall"),
        dict(map_id=0),
    ],
)
def test_resolved_or_other_players_damage_does_not_block_rest(state, change):
    state["character"].update(position=dict(x=1, y=2, z=3), health=20, max_health=100)
    state["environmental_damage"] = (
        dict(target="0xA", damage_type="fire", damage=12, age_seconds=1, map_id=1) | change
    )
    assert sustained(state).skill == "rest"


def test_planner_considers_shore_before_drowning_and_stops_on_refill(state):
    state["character"].update(position=dict(x=1, y=2, z=3), health=20, max_health=100)
    state["breath"] = dict(seconds_to_empty=3, remaining_seconds=3, duration_seconds=60)
    assert sustained(state).skill == "leave_water"
    state["breath"]["seconds_to_empty"] = None
    assert sustained(state).skill == "rest"


def test_search_does_not_rediscover_a_visible_corpse(state):
    state["quest_log"][7] = {}
    state["quests"][7] = dict(
        objective_text="Find one.", objectives=[dict(kill_count=1, target_name="Wolf")]
    )
    state["nearby"] = [dict(name="Wolf", alive=False, guid="0xF", type="creature")]
    action = choose(state)[0]
    assert action.skill == "explore_for" and action.inputs["target_kind"] == "attackable"
    state["nearby"].clear()
    assert choose(state)[0].skill == "explore_for"


def test_open_turn_in_scores_as_ready_without_packed_complete_flag(state):
    state["quest_log"][77] = dict(complete=False)
    state["quests"][77] = dict(objective_text="Return to Mira.")
    state["nearby"] = [
        dict(name="Mira", guid="0xF", alive=True, distance=2, quest_marker="yellow_question_mark")
    ]
    entries = [dict(action="turn_in", quest=77, target="Mira", choice="0 (Belt)")]
    planner = LocalQuestPlanner()

    def score(pairs):
        assert pairs == [("Ready to turn in. Return to Mira.", "turn_in  on Mira (alive). ")]
        return [5.0]

    async def run():
        assert not await planner.prepare(state, {}, score, 0, entries)
        assert await planner.prepare(state, {}, score, 0, entries)

    asyncio.run(run())
    model = OutcomeModel()
    selected, plans = choose(state, entries, planner=planner, model=model)
    assert selected.skill == "turn_in" and selected.inputs["choice"] == "0 (Belt)"
    assert plans[0]["score"] == plans[1]["score"] == 0
    model.learn(Example("skill:turn_in", features(state, target="Mira"), {"work": 0}))
    again, updated = choose(state, entries, planner=planner, model=model)
    assert again.skill == "turn_in"
    assert updated[0]["score"] == plans[0]["score"]
    for _ in range(8):
        model.learn(
            Example("skill:turn_in", features(state, target="Mira"), {"work": 0, "death": 1})
        )
    assert choose(state, entries, planner=planner, model=model)[0].skill == "talk"


def test_relevance_proposes_and_objective_evidence_reorders_visible_targets(state):
    from wowswarm.runtime.commitment import COMMIT
    from wowswarm.runtime.objective_outcomes import ObjectiveReceipts

    planner = LocalQuestPlanner()
    state.update(
        journal_id="test",
        quest_log={9: {}},
        quests={
            9: dict(objective_text="Thin the herd.", objectives=[dict(creature_id=2, kill_count=8)])
        },
    )
    young = dict(type="creature", name="Young Hart", guid="0xA1", entry=1, alive=True, distance=2)
    adult = dict(young, name="Hart", entry=2, guid="0xB2")
    state["nearby"] = [young, adult]

    async def prepare():
        def score(pairs):
            return [6 if "Young" in action else 1 for _, action in pairs]

        while not await planner.prepare(state, {}, score, 0):
            pass

    asyncio.run(prepare())
    model = OutcomeModel()
    for _ in range(10):
        model.learn(Example(COMMIT, {}, dict(xp=1000, work=1), opponent="young hart"))

    def target():
        op, options = choose(state, planner=planner, model=model)
        assert len(options) == 2
        return op.inputs["target"]

    assert target() == "0xA1"
    tracker = ObjectiveReceipts()
    kill = dict(kind="xp_gained", target=161, exp_type="kill")
    for sample in tracker.observe("skill:fight", "0xA1", state, state, [kill]):
        model.learn(sample)
    assert target() == "0xB2"
    assert choose(state, planner=planner, model=OutcomeModel())[0].inputs["target"] == "0xA1"


def test_rare_item_retries_survive_misses_and_measure_frequency(state):
    from wowswarm.runtime.objective_outcomes import ObjectiveReceipts

    planner = LocalQuestPlanner(sustained=True)
    state.update(
        journal_id="test",
        quest_log={5: {}},
        quests={
            5: dict(
                objective_text="Collect ten feathers.",
                objectives=[dict(required_item_id=3, required_item_count=10)],
            )
        },
    )
    unit = dict(type="creature", name="Bird", guid="0xB", entry=55, alive=True, distance=2)
    state["nearby"] = [unit]
    # Compete against a real alternative with a lower opportunity cost.
    state["quest_log"][6] = {}
    state["quests"][6] = dict(
        objective_text="Find a fox.",
        objectives=[dict(creature_id=60, target_name="Fox", kill_count=1)],
    )
    planner.adventure.sources[3] = "Bird"
    model = OutcomeModel()
    tracker = ObjectiveReceipts()
    for n in range(20):
        # Use the experienced source directly. No ranker is involved in this choice.
        op, options = choose(state, planner=planner, model=model)
        assert op.skill == "fight"
        assert options[1]["steps"][0]["action"] == "explore_for"
        assert options[0]["score"] > options[1]["score"]
        row = options[0]["objectives"][0]
        assert row["trials"] == n
        if n:
            assert row["rate"] == (n // 10) / n
        model.learn(Example("combat:commit", {}, {"seconds": 4}, opponent="bird"))
        end = dict(state, nearby=[dict(unit, alive=False)])
        for action, before, after, event in [
            ("fight", state, end, dict(kind="xp_gained", target=11, exp_type="kill")),
            (
                "loot",
                end,
                end,
                dict(
                    kind="loot_opened",
                    event_source="SMSG_LOOT_RESPONSE",
                    guid=11,
                    items=[dict(item=3)] if n % 10 == 9 else [],
                ),
            ),
        ]:
            for sample in tracker.observe("skill:" + action, "0xB", before, after, [event]):
                model.learn(sample)
    _, plans = choose(state, planner=planner, model=model)
    assert plans[0]["objectives"][0]["rate"] == 0.1


def test_equipment_tradeoff_follows_private_encounters_in_either_direction(state):
    from wowswarm.runtime.commitment import COMMIT
    from wowswarm.runtime.loadout import loadout

    heavy = dict(name="Heavy", entry=11, slot_name="chest", resistances=[45])
    light = dict(name="Light", entry=12, slot_name="chest", resistances=[10], stat_bonuses=[(7, 5)])
    state.update(
        equipment=[heavy],
        inventory=[light],
        equipment_options=[
            dict(
                entry=12,
                slots=["chest"],
                eligibility="eligible",
                call={"action": "equip"},
                stat_changes={"armor": -35, "stamina": 5},
            )
        ],
    )

    def plan(model):
        planner = LocalQuestPlanner(sustained=True)
        selected, _ = choose(state, planner=planner, model=model)
        return selected, planner.adventure.context.get("equipment_comparison", [])

    model = OutcomeModel()
    # Even successful inventory actions and old encounters without tooltips
    # don't say what wearing an item does.
    model.learn(Example("skill:equip", {}, dict(effect=1, xp=100)))
    model.learn(Example(COMMIT, {}, dict(death=1)))
    assert plan(model)[0].skill != "equip"
    for better, worse in [(heavy, light), (light, heavy)]:
        model = OutcomeModel()
        for _ in range(4):
            model.learn(
                Example(COMMIT, loadout([better]), dict(xp=30, seconds=5, health_change=-0.1))
            )
            model.learn(
                Example(COMMIT, loadout([worse]), dict(xp=30, seconds=30, health_change=-0.6))
            )
        selected, options = plan(model)
        assert all(o["trials"] == 4 and not o["exploration"] for o in options)
        assert options[0]["predicted"]["seconds"] < options[1]["predicted"]["seconds"]
        if better is light:
            assert selected.skill == "equip" and selected.inputs == dict(item=12, slot="chest")
        else:
            assert selected.skill != "equip"
    assert plan(OutcomeModel())[0].skill != "equip"
    state["equipment_options"][0]["eligibility"] = "blocked"
    assert plan(model)[0].skill != "equip"


def test_equipment_explores_a_tradeoff_then_waits_for_a_fight(state):
    from wowswarm.runtime.commitment import COMMIT
    from wowswarm.runtime.loadout import loadout

    model = OutcomeModel()
    one = dict(name="A", entry=1, slot_name="boots", resistances=[10])
    two = dict(name="B", entry=2, slot_name="boots", stat_bonuses=[(3, 1)])
    model.learn(Example(COMMIT, loadout([one]), dict(xp=50, seconds=8)))
    for old, new in ((one, two), (two, one)):
        state.update(
            equipment=[old],
            inventory=[new],
            equipment_options=[
                dict(
                    entry=new["entry"],
                    slots=["boots"],
                    eligibility="eligible",
                    call={"action": "equip"},
                )
            ],
        )
        selected, _ = choose(state, planner=LocalQuestPlanner(sustained=True), model=model)
        assert (selected.skill == "equip") == (old is one)


def test_loadout_models_both_hands_and_ring_destinations(state):
    from wowswarm.runtime.loadout import swaps

    state["equipment"] = [
        dict(name="Shield", slot_name="off_hand", resistances=[40]),
        dict(name="Ring", slot_name="ring1", stat_bonuses=[(7, 1)]),
    ]
    state["inventory"] = [
        dict(
            name="Two handed", entry=1, inventory_type=17, weapon_delay_ms=2000, damage=[(8, 12, 0)]
        ),
        dict(
            name="One handed", entry=2, inventory_type=13, weapon_delay_ms=1000, damage=[(2, 4, 0)]
        ),
        dict(name="Other ring", entry=3, inventory_type=11, stat_bonuses=[(7, 2)]),
    ]
    state["equipment_options"] = [
        dict(entry=i, slots=slots, eligibility="eligible", call={"action": "equip"})
        for i, slots in enumerate((["main_hand"], ["main_hand", "off_hand"], ["ring1", "ring2"]), 1)
    ]
    result = {(a["item"], a["slot"]): g for a, g in swaps(state)}
    assert len(result) == 4
    assert result[1, "main_hand"]["gear_armor"] == 0
    assert result[1, "main_hand"]["gear_main_hand_dps"] == 5
    assert result[2, "main_hand"]["gear_armor"] == 40
    assert result[3, "ring1"]["gear_stamina"] == 2
    assert result[3, "ring2"]["gear_stamina"] == 3
    state["spellbook"] = [dict(id=674)]
    assert any(a["slot"] == "off_hand" and g["gear_off_hand_dps"] == 3 for a, g in swaps(state))


def test_both_distances_compete_and_unproductive_moves_can_be_declined(state):
    import time

    from wowswarm.runtime.consequences import bearing_context, context

    state["character"].update(position=dict(x=0, y=0, z=0))
    planner = LocalQuestPlanner(sustained=True)
    model = OutcomeModel()
    steps = [dict(heading="N", yards=d) for d in (30, 12)]
    model.learn(Example("action:move_to", {}, dict(arrived=1), location=(1, 30, 0, 0)))
    planner.probe_cache = ((1, (0, 0, 0)), steps, time.monotonic(), {})

    def pick():
        return planner.choose(
            state, [], {}, lambda k: STARTER_EFFECTS.get(k, ()), model, require_routes=True
        )

    selected, opts = pick()
    assert selected.inputs == steps[1]
    assert opts[1]["movement"]["novel_yards"] == 0
    for args in steps:
        inputs = (
            features(state)
            | context(state, "skill:move_by_bearing", args)
            | bearing_context(state, args, model)[0]
        )
        model.learn(Example("skill:move_by_bearing", inputs, dict(death=1)))
    assert pick() == (None, [])
    assert planner.adventure.context["declined_plan"]["score"] < 0


def test_failed_equipment_exploration_is_specific_to_item_and_slot(state):
    from wowswarm.evaluation.local_adventuring import equipment_comparison
    from wowswarm.runtime.commitment import COMMIT
    from wowswarm.runtime.consequences import context
    from wowswarm.runtime.loadout import loadout

    model = OutcomeModel()
    state.update(
        equipment=[dict(name="Worn", entry=1, slot_name="ring1", resistances=[5])],
        inventory=[dict(name="New", entry=2, stat_bonuses=[(3, 1)])],
        equipment_options=[
            dict(
                entry=2, slots=["ring1", "ring2"], eligibility="eligible", call={"action": "equip"}
            )
        ],
    )
    model.learn(Example(COMMIT, loadout(state["equipment"]), dict(xp=30)))
    failed = dict(item=2, slot="ring1")
    inputs = features(state) | context(state, "skill:equip", failed)
    for _ in range(20):
        model.learn(Example("skill:equip", inputs, {"effect:equipped": 0}))
    opts = {r["args"]["slot"]: r for r in equipment_comparison(state, model) if r["args"]}
    assert opts["ring1"]["execution_probability"] < 0.1
    assert opts["ring2"]["execution_probability"] == 1
    assert opts["ring1"]["exploration"] < opts["ring2"]["exploration"]


def test_two_hand_swap_releases_only_one_bag_slot():
    from wowswarm.client.item_context import equipment_options

    carried = [dict(name="Two handed", entry=3, inventory_type=17, guid="c")]
    equipped = [
        dict(name="Sword", slot_name="main_hand", guid="a"),
        dict(name="Shield", slot_name="off_hand", guid="b"),
    ]

    def check(slots):
        return equipment_options(carried, equipped, dict(free_slots=slots), {}, {}, [])[0]

    assert check(0)["eligibility"] == "blocked"
    assert check(1)["eligibility"] != "blocked"
    equipped.pop()
    assert check(0)["eligibility"] != "blocked"


def test_quest_forecast_learns_instead_of_timing_out_old_work(state):
    from wowswarm.runtime.objective_outcomes import quest_inputs, reward_inputs

    model = OutcomeModel()
    state["character"]["level"] = 8
    entries = []
    for q, level, xp in [(1, 2, 20), (2, 8, 150)]:
        state["quests"][q] = dict(title=str(q), objective_text="Return", quest_level=level)
        state["quest_log"][q] = dict(complete=True)
        entries.append(dict(action="turn_in", target="Officer", quest=q))
        for _ in range(10):
            model.learn(Example("quest:reward", reward_inputs(state["quests"][q], 8), dict(xp=xp)))
            model.learn(Example("quest:attempt:turn_in", quest_inputs(state, q, 0), dict(credit=1)))
    assert choose(state, entries, model=model)[0].inputs["quest"] == 2
    model.quest_seconds[2] = 500
    for _ in range(12):
        model.learn(Example("quest:attempt:turn_in", quest_inputs(state, 2, 500), dict(credit=0)))
    chosen, options = choose(state, entries, model=model)
    assert chosen.inputs["quest"] == 1
    assert options[1]["quest_forecast"][0]["active_seconds"] == 500
    assert choose(state, entries[1:], model=model)[0].inputs["quest"] == 2


def test_carried_objective_unlocks_turn_in_bindings_without_server_bit(state):
    from wowswarm.client.objects import UNIT_NPC_FLAG_QUESTGIVER
    from wowswarm.evaluation.local_bindings import bindings
    from wowswarm.evaluation.quest_directions import objectives

    state["quest_log"][7] = dict(complete=False, counts=[0, 0, 0, 0])
    state["quests"][7] = dict(
        title="Parcel",
        objective_text="Bring two shells to Guide.",
        objectives=[dict(required_item_id=123, required_item_count=2, inventory_count=2)],
    )
    state["inventory"] = [dict(entry=123, count=2)]
    seen = {"guide": dict(map_id=state["character"]["map_id"], npc_flags=UNIT_NPC_FLAG_QUESTGIVER)}
    _, _, keys = bindings(state, seen, {}, [])
    ranked, _, _ = bindings(state, seen, dict.fromkeys(keys, 1.0), [])
    assert ranked[7][1]["skill"] == "turn_in"
    assert next(objectives(state, {}))[1]["step"] == "turn-in"
    assert not state["quest_log"][7]["complete"]
    state["inventory"][0]["count"] = 1
    assert 7 not in bindings(state, seen, dict.fromkeys(keys, 1.0), [])[0]


def test_reacquiring_a_target_is_not_itself_progress():
    from wowswarm.evaluation.starter_tactics import value

    model = OutcomeModel()
    for _ in range(16):
        model.learn(Example("look", {}, dict(found=1, seconds=4, work=0, work_30s=0)))
        model.learn(Example("talk", {}, dict(seconds=1, work=0, work_30s=1)))
    assert value(model.predict("look", {})) < 0 < value(model.predict("talk", {}))

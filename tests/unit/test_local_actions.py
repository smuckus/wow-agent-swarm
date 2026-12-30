from types import SimpleNamespace

import pytest

from wowswarm.evaluation import subgoals
from wowswarm.evaluation.local_actions import LocalActions, item_bindings
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import SKILL_SPECS
from wowswarm.runtime.blockers import progress_key
from wowswarm.runtime.skill_effects import STARTER_EFFECTS


@pytest.fixture
def world_state():
    return dict(
        character=dict(name="Mira", guid="0xA", level=4, map_id=1, alive=True),
        quest_log={7: {}},
        quests={7: dict(title="An Errand", objective_text="Investigate the ruins.")},
        inventory=[
            dict(entry=12, name="Crystal", activation=dict(implicit=False), category="Consumable")
        ],
        nearby=[],
    )


def propose(skill, **args):
    return dict(skill=skill, args=args)


def test_late_binding_and_independent_page_budget(world_state):
    selectors = {"use": ("item", [12, "Crystal"]), "cast": ("spell", ["Blink"])}
    space = LocalActions(world_state, SKILL_SPECS, selectors, [])
    world_state["nearby"] = [
        dict(type="creature", alive=True, name="Bat", guid=f"0x{i:04X}", distance=i)
        for i in range(1, 1001)
    ]
    assert len(list(item_bindings(world_state, limit=7))) == 7
    assert list(space.calls("move_by_bearing", heading="S", limit=2)) == [
        dict(heading="S", yards=10),
        dict(heading="S", yards=11),
    ]
    assert space.ground(propose("move_by_bearing", heading="S", yards=69))[1]["yards"] == 69
    assert space.ground(propose("cast", spell="Blink", target="self")) == (
        "cast",
        {"spell": "Blink"},
    )
    last = world_state["nearby"].pop()
    exact = propose("use", item="Crystal", target=last["guid"])
    with pytest.raises(ValueError):
        space.ground(exact)
    world_state["nearby"].append(last)
    assert space.ground(exact) == ("use", {"item": 12, "target": last["guid"]})
    with pytest.raises(ValueError):
        space.ground(propose("use", item="Crystal", target="Bat"))
    world_state["inventory"].clear()
    with pytest.raises(ValueError):
        space.ground(exact)


def test_registered_adviser_actions_use_real_schema(world_state):
    specs = dict(
        SKILL_SPECS, signal=dict(input_schema={"code": dict(type="integer", required=True)})
    )
    choices = subgoals.adviser_format(specs)["properties"]["actions"]["items"]["oneOf"]
    assert {s["properties"]["skill"]["enum"][0] for s in choices} == set(specs)
    rows = [
        propose("signal", code=1),
        propose("read", quest="An Errand"),
        propose("use", item="Crystal"),
    ]
    plan = subgoals.parse(dict(actions=rows), "Signal, read An Errand, then use Crystal.", specs)
    assert plan["actions"] == rows
    space = LocalActions(world_state, specs, {"read": ("quest", [7])}, [])
    assert space.ground(rows[1]) == ("read", {"quest": 7})
    assert subgoals.parse(dict(actions=[propose("cast", item=7)]), "", specs) is None
    assert (
        subgoals.parse(
            dict(actions=[propose("move_by_bearing", heading="N", yards=1000)]), "", specs
        )
        is None
    )
    assert subgoals.parse(dict(actions=[propose("raw_packet")]), "", specs) is None
    assert subgoals.parse(dict(actions=[propose("signal", code=True)]), "", specs) is None


@pytest.mark.parametrize("target", [None, "self"])
def test_adviser_can_use_unsampled_item_without_a_quest_binding(world_state, target):
    planner = LocalQuestPlanner(sustained=True)
    selected = []
    step = propose("use", item="Crystal", target=target)
    planner.adventure.consultant = SimpleNamespace(
        suggestions=lambda state: [("ticket", dict(quest=7), step)],
        selected=lambda *args: selected.append(args),
        audit=lambda *a, **k: None,
    )

    def choose(blocked=()):
        return planner.choose(
            world_state,
            [],
            {"use": ("item", [12, "Crystal"])},
            lambda name: STARTER_EFFECTS.get(name, ()),
            specs=SKILL_SPECS,
            blocked=blocked,
        )[0]

    assert choose().inputs == {"item": 12}
    assert selected[0][1].skill == "use"
    assert selected[0][2]["skill"] == "move_by_bearing"
    assert choose({"use"}).skill != "use"
    world_state["inventory"].clear()
    assert choose().skill != "use"
    assert len(selected) == 1


def test_quest_focus_does_not_reward_an_open_dialog_or_incidental_xp(world_state):
    p = LocalQuestPlanner(sustained=True, focus_quest=7)
    world_state["nearby"] = [
        dict(
            guid="0xF",
            name="Any",
            type="creature",
            alive=True,
            distance=2,
            quest_marker="yellow_question_mark",
            npc_flags=2,
        )
    ]
    world_state["dialog"] = {"guid": 15, "kind": "offer_reward"}
    action, _ = p.choose(
        world_state,
        [dict(action="accept", quest=50)],
        {"talk": ("target", ["Any"])},
        lambda name: STARTER_EFFECTS.get(name, ()),
        specs=SKILL_SPECS,
    )
    assert action.skill == "move_by_bearing"
    key = progress_key(p.adventure.context)
    assert any(b["reason"] == "objective_unverified" for b in p.adventure.blockers)
    world_state["character"]["sheet"] = {"xp": 30}
    p.adventure.observe(world_state, 2, focus_quest=7)
    assert key == progress_key(p.adventure.context)
    world_state["quest_log"][7]["complete"] = True
    p.adventure.observe(world_state, 3, focus_quest=7)
    assert key != progress_key(p.adventure.context)


def test_unprojectable_probe_invalidates_only_that_endpoint(world_state):
    world_state["character"]["position"] = dict(x=20, y=30, z=0)
    p = LocalQuestPlanner(sustained=True)
    action, options = p.choose(
        world_state,
        [],
        {},
        lambda name: STARTER_EFFECTS.get(name, ()),
        specs=SKILL_SPECS,
        recent=[
            dict(
                action="move_by_bearing",
                args=dict(heading="N", yards=30),
                result="no navigation mesh near that scout point",
                position=[20, 30],
            )
        ],
    )
    assert action.skill == "move_by_bearing"
    assert all(plan["steps"][0].get("heading") != "N" for plan in options)


def test_service_and_fight_targets_do_not_transfer_to_lookalikes(world_state):
    world_state["nearby"] = [
        dict(
            type="creature",
            guid="0xB",
            alive=True,
            name="Guard",
            static_faction_reaction="friendly",
        ),
        dict(type="creature", guid="0xC", alive=True, name="Wolf"),
        dict(type="creature", guid="0xD", alive=True, name="Wolf"),
    ]
    selectors = {"repair": ("target", ["0xF130000000001234"])}
    space = LocalActions(world_state, SKILL_SPECS, selectors, [])
    assert list(space.calls("fight")) == [dict(target="0xC"), dict(target="0xD")]
    for bad in [
        propose("fight", target="Guard"),
        propose("fight", target="Wolf"),
        propose("repair", target="0xF130000000001235"),
    ]:
        with pytest.raises(ValueError):
            space.ground(bad)


def test_action_sequence_grounds_each_step_only_when_it_is_due(world_state):
    rows = [propose("talk", target="Keeper"), propose("accept", quest="Delivery")]
    plan = subgoals.parse(dict(actions=rows), "Talk to Keeper and accept Delivery.", SKILL_SPECS)
    step = plan["actions"][1]
    space = LocalActions(world_state, SKILL_SPECS, {"accept": ("quest", [])}, [])
    with pytest.raises(ValueError):
        space.ground(step)
    world_state["dialog"] = dict(kind="quest_details", quest_id=42, title="Delivery")
    fresh = LocalActions(world_state, SKILL_SPECS, {"accept": ("quest", [42])}, [])
    assert fresh.ground(step) == ("accept", dict(quest=42))


@pytest.mark.parametrize("complete", [False, True, None])
def test_no_counters_does_not_imply_completion(complete):
    from wowswarm.evaluation.consultation import Evidence

    case = Evidence.live(
        dict(name="Any", guid="0x1"),
        dict(since=1, recent=[], questions=[], attempts={}),
        dict(
            t=2,
            level=4,
            xp=0,
            quests=[dict(id=7, title="Delivery", complete=complete, remaining=[])],
        ),
        {},
        [],
        [],
    )
    assert case.brief["quest_context"][0]["quest_log_complete"] is complete
    record = case.read("read_quest", {})["rows"][0]["data"]
    assert record["quest_log_complete"] is complete
    assert record["remaining_counters"] == []


def test_predictive_defer_and_rest_happen_before_dispatch(world_state):
    planner = LocalQuestPlanner(sustained=True)
    world_state.update(quest_log={}, quests={})
    world_state["nearby"] = [dict(name="Wolf", guid="0xAA", alive=True, type="creature")]

    def choose(policy):
        return planner.choose(
            world_state,
            [],
            {},
            lambda name: STARTER_EFFECTS.get(name, ()),
            specs=SKILL_SPECS,
            assess_pull=lambda state, skill, guid: policy,
        )

    for decision in ("defer", "rest"):
        action, options = choose(decision)
        assert all(row["steps"][0]["action"] != "fight" for row in options)
        if decision == "rest":
            assert any(row["steps"][0]["action"] == "rest" for row in options)
    assert choose("proceed")[0].skill == "fight"


def test_only_reachable_bearings_are_offered():
    import asyncio

    from wowswarm.evaluation.local_navigation import reachable_bearings

    async def project(x, y, z, **kw):
        return (x, y, z) if x > 1 else None

    async def reachable(end, **kw):
        return [(0, 0, 0), end] if abs(end[1]) < 1 and end[0] < 20 else None

    player = SimpleNamespace(project_walkable=project, walkable_route=reachable)
    assert asyncio.run(reachable_bearings(player, (0, 0, 0))) == [dict(heading="N", yards=12)]


def test_adviser_navigation_scope_must_be_explicit():
    from wowswarm.evaluation.local_navigation import adviser_specs
    from wowswarm.runtime.services import SEARCH_KINDS

    specs = adviser_specs(
        dict(
            SKILL_SPECS,
            explore_for=dict(
                input_schema=dict(
                    target=dict(type="string", required=True),
                    target_kind=dict(type="string", enum=list(SEARCH_KINDS)),
                    heading=dict(type="string"),
                )
            ),
        )
    )
    args = dict(target="Southern Pass", target_kind="area", heading="S")

    def parse(*actions):
        return subgoals.parse(dict(actions=list(actions)), "Look south", specs)

    assert not parse(propose("explore_for", **args))
    goal = propose("explore_for", **args, scope="objective")
    move = propose("move_by_bearing", heading="S", yards=30)
    assert not parse(goal, move)
    assert parse(move)["actions"] == [propose("move_by_bearing", heading="S", yards=30)]
    assert subgoals.objective(parse(goal))
    assert not subgoals.objective(parse(propose("explore_for", **args, scope="one_viewpoint")))


def test_route_previews_bound_io_and_keep_unpreviewed_candidates():
    import asyncio

    from wowswarm.evaluation.local_navigation import CandidatePaths
    from wowswarm.runtime.task_planner import Candidate, Fact, Operator

    here = (0, 0, 0)
    state = dict(
        character=dict(map_id=0, alive=True),
        nearby=[
            dict(
                type="creature",
                alive=True,
                static_faction_reaction="hostile",
                position=dict(x=40, y=0, z=0),
                guid="0xa",
            )
        ],
    )
    goal = Fact("discovered")
    plans = []
    for yards in [10, 10, *range(11, 20)]:
        op = Operator(
            "move_by_bearing", dict(heading="N", yards=yards), frozenset(), frozenset({goal})
        )
        plans.append(Candidate(goal, (op,), 1))
    batch = CandidatePaths()
    seen = []

    async def project(*point, **kw):
        return point

    async def route(point):
        seen.append(point)
        if point[0] == 10:
            raise TimeoutError
        return [here, point]

    def assess(snapshot, skill, path, intended):
        return dict(cost=0.25 if path[-1][0] < 19 else 0, threats=[])

    assert batch.compare(state, plans, {}, here, assess, {}) == ([], {})
    asyncio.run(batch.preview(SimpleNamespace(project_walkable=project, walkable_route=route)))
    assert len(seen) == len(set(seen)) == 8
    ranked, diagnostics = batch.compare(state, plans, {}, here, assess, {})
    assert not batch.pending and len(ranked) == len(plans)
    assert ranked[0].steps[0].inputs["yards"] == 19
    assert [diagnostics[id(p.steps[0])]["path"] for p in plans] == (
        ["direct_estimate"] * 2 + ["navmesh"] * 7 + ["direct_estimate"] * 2
    )

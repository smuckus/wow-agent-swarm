"""Catalog, sampling and decision integration independent of any quest or map ID."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from wowswarm.evaluation.local_actions import LocalActions
from wowswarm.evaluation.local_proposals import BINDINGS, SKILLS, Proposals
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import (
    SKILL_SPECS,
    QuestBaseline,
    _observed_skill_inputs,
)
from wowswarm.runtime.consequences import context
from wowswarm.runtime.library import SkillLibrary
from wowswarm.runtime.prediction import Example, OutcomeModel, binding_key, features
from wowswarm.runtime.skill_effects import STARTER_EFFECTS


@pytest.fixture
def state():
    return dict(
        character=dict(
            guid="0x1",
            level=3,
            map_id=0,
            alive=True,
            position=dict(x=0, y=0, z=0),
            location=dict(zone="Region", subzone="Home"),
        ),
        inventory=[],
        quest_log={},
        quests={},
        nearby=[],
    )


def test_road_both_directions_and_only_known_places(state):
    state.update(
        roads=dict(distance=3, nearest=dict(bearing_to_start=0, bearing_to_end=3.14)),
        travel=dict(
            places=[
                dict(name=k, map_id=0, position=dict(x=100, y=0, z=0)) for k in ("Home", "Town")
            ],
            connections=[dict(destination=dict(name="Sign only"))],
        ),
    )
    p = LocalQuestPlanner(sustained=True)

    def options():
        return [
            o["steps"][0]
            for o in p.choose(
                state,
                [],
                _observed_skill_inputs(state, {}),
                STARTER_EFFECTS.get,
                OutcomeModel(),
                specs=SKILL_SPECS,
            )[1]
        ]

    opts = options()
    assert {o["heading"] for o in opts if o["action"] == "follow_road_segment"} == {"N", "S"}
    assert [o["destination"] for o in opts if "destination" in o] == ["Town"]
    state["roads"]["distance"] = 100
    assert not any(o["action"] == "follow_road_segment" for o in options())
    state["transport"] = {"type": "boat"}
    assert not any("destination" in o for o in options())


def test_late_registration_and_argument_learning(state, tmp_path):
    # A saved skill has no entry in starter code, selectors, or STARTER_EFFECTS.
    new = "take_reading"
    library = SkillLibrary(tmp_path / "skills.sqlite", {})
    library.publish_authored(
        dict(
            name=new,
            description="Check the sensor.",
            input_schema=dict(sensor=dict(type="string", required=True, enum=["one", "two"])),
            body=[{"return": {"status": "done", "reason": "Checked."}}],
            effects=[dict(kind="discovered")],
        )
    )
    planner = LocalQuestPlanner(sustained=True)
    model = OutcomeModel()
    base = NS(
        skill_specs={},
        library=library,
        search_map=NS(observe=lambda s: None),
        local_planner=planner,
        predictions=NS(mode="active", history=NS(model=model)),
        survival=None,
        recent=[],
        sightings={},
        advice=None,
        consultant=None,
        telemetry=NS(set_plan_choices=lambda options: None),
        blocker_ledger=NS(observe=lambda progress: False),
        _audit=lambda *args, **kwargs: None,
    )

    def choose(blocked=()):
        return QuestBaseline._local_choice(base, state, {}, blocked, [], library.authored_cards())

    assert choose().inputs == dict(sensor="one")
    for sensor in ("one", "two"):
        args = dict(sensor=sensor)
        key = "skill:" + new
        for _ in range(6):
            model.learn(
                Example(
                    key,
                    features(state) | context(state, key, args),
                    dict(xp_120s=20 if sensor == "two" else 0, seconds=2),
                    binding=binding_key(args),
                )
            )
    assert choose().inputs == dict(sensor="two")
    assert choose([new]) is None


def test_small_budget_stable_previews_and_no_starvation(state):
    specs = {
        str(i): dict(
            input_schema=dict(n=dict(type="integer", required=True, minimum=0, maximum=63))
        )
        for i in range(SKILLS + 5)
    }
    p = Proposals()
    seen = set()
    for page in range(64):
        p.cursor = page

        def draw():
            return list(p.sample(state, None, LocalActions(state, specs, {}, []).streams(p.cursor)))

        picks = draw()
        assert len(picks) == SKILLS * BINDINGS
        assert draw() == picks
        seen.update(k for k, a in picks)
    assert seen == specs.keys()


def test_decline_survives_expansion_but_can_choose_an_untried_alternative(state):
    planner = LocalQuestPlanner(sustained=True)
    model = OutcomeModel()
    key = "skill:move_by_bearing"
    for _ in range(30):
        model.learn(Example(key, features(state), dict(death=1)))

    def pick():
        return planner.choose(
            state, [], _observed_skill_inputs(state, {}), STARTER_EFFECTS.get, model
        )[0]

    assert pick() is None
    assert planner.adventure.context["declined_plan"]["score"] < 0
    state["travel"] = dict(places=[dict(name="Town", map_id=0, position=dict(x=120, y=2, z=3))])
    assert pick().inputs == dict(destination="Town")


def test_navmesh_preview_does_not_execute_or_advance_cursor(state):
    planner = LocalQuestPlanner(sustained=True)

    async def project(*point, **kwargs):
        return point if point[0] > 0 else None

    async def path(point, **kwargs):
        return [(0, 0, 0), point]

    def pick():
        return planner.choose(state, [], {}, STARTER_EFFECTS.get, require_routes=True)

    assert pick() == (None, [])
    assert planner.proposals.cursor == 0
    asyncio.run(planner.preview_moves(NS(project_walkable=project, walkable_route=path)))
    assert pick()[0].inputs["heading"] == "N"
    assert planner.proposals.cursor == 1


def test_legacy_context_keeps_evidence_weight():
    model = OutcomeModel()
    key = "skill:move_by_bearing"
    model.learn(Example(key, {"level": 4}, {"seconds": 5}))
    old = model.predict(key, {"level": 4})
    assert old == model.predict(key, {"level": 4, "nearby_road": 1, "active_quests": 3})


def test_bound_call_defaults_and_infinite_domain(state):
    specs = {
        "example": dict(
            input_schema={"radius": dict(type="integer", required=True)}, defaults={"radius": 7}
        ),
        "ask": dict(input_schema={"question": dict(type="string", required=True)}),
    }
    actions = LocalActions(state, specs, {}, [])
    assert list(actions.calls("example")) == [{"radius": 7}]
    assert not list(actions.calls("ask"))
    assert list(actions.calls("ask", question="Where?")) == [{"question": "Where?"}]


def test_failed_invocation_gets_no_credit_for_later_work_or_passive_regen():
    from wowswarm.evaluation.starter_tactics import attributable, value

    model = OutcomeModel()
    key = "skill:loot"
    first, second = (binding_key({"target": guid}) for guid in ("0x01", "0x02"))
    for _ in range(24):
        model.learn(Example(key, {}, dict(effect=1, work=1, loot=1)))
    failed = dict(
        completed=0, effect=0, work=0, loot=0, seconds=1, health_change=0.1, work_30s=1, loot_30s=1
    )
    for _ in range(12):
        model.learn(Example(key, {}, failed, binding=first))
    assert value(model.predict(key, {}, binding=first, project=attributable)) < 0
    assert value(model.predict(key, {}, binding=second, project=attributable)) > 0
    assert failed["work_30s"] == 1
    partial = Example(key, {}, dict(failed, effect=1, loot=1))
    assert attributable(partial, {}) == partial.outcomes

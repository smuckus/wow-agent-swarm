"""Exercise the same library, scheduler, and player journal used by the swarm."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from wowswarm.client.journal import Journal
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import (
    ADAPTIVE_FIGHT_REVISION,
    FIGHT_SKILL_REVISION,
    QuestBaseline,
)
from wowswarm.player import PlayerAPI
from wowswarm.runtime import SkillRef
from wowswarm.runtime.authoring import validate_definition
from wowswarm.runtime.prediction import Example, features
from wowswarm.runtime.skill_workspace import SkillWorkspace
from wowswarm.runtime.tactics import Forecasts, current, executing


def agent(tmp_path, *, local=False):
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    char = dict(
        guid="0x01",
        name="Player",
        level=3,
        alive=True,
        health=100,
        max_health=100,
        map_id=0,
        position=dict(x=0, y=0, z=0),
        in_combat=True,
    )
    mob = dict(
        guid="0x02",
        type="creature",
        entry=12,
        level=3,
        alive=True,
        health=60,
        max_health=60,
        name="Wolf",
        distance=2,
        position=dict(x=2, y=0, z=0),
        target=char["guid"],
        static_faction_reaction="hostile",
    )
    calls = []

    def snapshot(**kwargs):
        return dict(
            journal_id=journal.id,
            state_version=journal.state_version,
            event_sequence=journal.sequence,
            character=deepcopy(char),
            nearby=[deepcopy(mob)],
            inventory=[],
            spellbook=[],
            quest_log={},
            quests={},
            equipment=[],
            dialog=None,
        )

    player.snapshot = snapshot

    async def face(guid):
        calls.append(("face", guid))

    async def attack(guid):
        calls.append(("attack", guid))
        return {"result": "target_died"}

    async def preview(options, **kw):
        return {p: [(0, 0, 0), p] if i < 2 else None for i, p in enumerate(options)}

    async def move(*xyz, **kw):
        calls.append(("move", xyz))
        char["in_combat"] = False
        return {"result": "arrived"}

    async def stop():
        calls.append(("stop",))

    player.attack, player.face, player.stop_attack = attack, face, stop
    player.preview_retreat_routes, player.move_to = preview, move
    baseline = QuestBaseline(
        player,
        None if local else object(),
        lambda _: 1,
        tmp_path,
        "Observe",
        survival=True,
        dreaming=False,
        predictive_mode="active",
        local_planner=LocalQuestPlanner() if local else None,
    )
    return baseline, char, mob, calls, journal


def edit(name, **scores):
    args = {"target": {"get": ["inputs", "target"]}} if name == "fight" else {}
    return dict(
        name=name,
        description="Revised tactics",
        input_schema={},
        tactics={hook: {"score": expr} for hook, expr in scores.items()},
        body=[{"call": {"skill": name, "inputs": args}}],
    )


def publish(baseline, definition):
    name = definition["name"]
    workspace = SkillWorkspace(baseline.state_dir / "workspace.git", baseline.library)
    trial = workspace.prepare([definition], name, "failure")
    return baseline.library.publish_workspace(trial.programs, trial.entry, episode="failure")


async def dispatch(baseline, ref):
    args = {"target": "0x02"} if ref.name == "fight" else {}
    with baseline.survival.guarding(ref.name, args.get("target")):
        return await baseline.scheduler.run(ref, **args)


def test_local_fight_hands_off_to_retreat_before_planning_again(tmp_path, monkeypatch):
    baseline, char, mob, calls, _ = agent(tmp_path)
    survival = baseline.survival
    evaluate = baseline.predictions.continuation

    def choose_retreat(*args):
        _, options = evaluate(*args)
        return True, options

    monkeypatch.setattr(baseline.predictions, "continuation", choose_retreat)

    async def defend_twice():
        first = await survival.defend(baseline.scheduler, baseline.library)
        assert first.startswith("Local fight needs_replan")
        assert survival._breakoff
        # None here would send the main loop back to ordinary search and
        # discard the pending decision on entry to the next movement guard.
        second = await survival.defend(baseline.scheduler, baseline.library)
        assert second and second.startswith("Local retreat")
        assert survival._breakoff is None
        assert any(call[0] == "move" for call in calls)

    asyncio.run(defend_twice())


def test_revision_owns_breakoff_and_one_handoff(tmp_path):
    baseline, char, mob, calls, journal = agent(tmp_path)
    starter = baseline.library.latest("fight").ref
    revision = publish(
        baseline,
        edit("fight", continuation="1 if name == 'retreat' and health_fraction < 0.5 else 0"),
    )
    char["health"] = 20
    assert asyncio.run(dispatch(baseline, starter)).status == "done"
    assert ("attack", 2) in calls
    calls.clear()
    assert asyncio.run(dispatch(baseline, revision)).status == "needs_replan"
    assert not calls and current.get() is None
    assert baseline.survival.contact(baseline.player.snapshot(), dispatch=True)[0] == "retreat"
    assert baseline.predictions.history.staged[0] == "skill:retreat"
    assert baseline.survival._breakoff is None
    char["health"] = 95
    assert asyncio.run(dispatch(baseline, revision)).status == "done"
    rows = baseline.predictions.history.db.execute(
        "SELECT revision FROM transitions WHERE action='skill:fight'"
    ).fetchall()
    assert rows == [(starter.revision,), (revision.revision,)]


def test_authored_pull_can_override_deferral_but_never_faction_eligibility(tmp_path):
    baseline, char, mob, calls, _ = agent(tmp_path)
    char["in_combat"] = False
    model = baseline.predictions.history.model
    x = features(baseline.player.snapshot(), target="0x02")
    model.learn(Example("skill:fight", x, dict(death=1)))
    starter = baseline.library.latest("fight").ref
    assert asyncio.run(dispatch(baseline, starter)).status == "needs_replan"
    assert baseline.survival.deferred_targets(baseline.player.snapshot())
    revision = publish(baseline, edit("fight", approach="1 if name == 'proceed' else 0"))
    assert not baseline.survival.deferred_targets(baseline.player.snapshot())
    assert asyncio.run(dispatch(baseline, revision)).status == "done"
    assert calls.count(("attack", 2)) == 1
    mob["static_faction_reaction"] = "friendly"
    result = asyncio.run(dispatch(baseline, revision))
    assert result.status == "needs_replan" and "friendly" in result.reason
    assert calls.count(("attack", 2)) == 1


def test_retreat_revision_scores_walkable_paths_and_does_not_change_starter(tmp_path):
    baseline, char, mob, calls, _ = agent(tmp_path)
    starter = baseline.library.latest("retreat").ref
    revision = publish(baseline, edit("retreat", escape="-route_yards"))
    for ref, yards in [(starter, 45), (revision, 20), (starter, 45)]:
        # Hold experience fixed, including the measured duration of earlier moves.
        baseline.predictions.history.model.private.clear()
        char["in_combat"] = True
        assert asyncio.run(dispatch(baseline, ref)).status == "done"
        assert calls[-1][0] == "move" and calls[-1][1][0] == pytest.approx(-yards)
    decisions = baseline.predictions.history.db.execute(
        "SELECT details FROM decisions WHERE scope='escape' ORDER BY id"
    ).fetchall()
    assert len(decisions) == 3
    selected = json.loads(decisions[1][0])["alternatives"]
    assert len(selected) == 2 and selected[0]["scored_by"] == revision.revision


def test_prediction_operator_uses_bound_opponent_and_stays_read_only(tmp_path):
    baseline, char, mob, calls, _ = agent(tmp_path)
    char["in_combat"] = False
    h = baseline.predictions.history
    snap = baseline.player.snapshot()
    x = features(snap, target="0x02")
    h.model.learn(Example("combat:commit", x, dict(death=1, hp_spent=30), opponent="wolf"))
    read = Forecasts(h.model, {"target": "0x02"})
    assert read.read(snap, "fight", "mean", "hp_spent") == pytest.approx(30)
    assert read.read(snap, "fight", "support", "death") > 0
    assert read.read(snap, "fight", "deviation", "death") == 0
    assert read.read(snap, "fight", "mean", "missing") is None
    assert read.remaining == 63
    assert Forecasts(h.model, {"target": "0xff"}).read(snap, "fight", "mean", "death") is None
    for n in range(10):
        read.read(snap, f"unknown{n}", "mean", "death")
    assert read.remaining == 60
    assert not h.staged and not baseline.predictions.choices
    draft = edit("fight")
    draft.pop("tactics")
    draft["body"].insert(
        0,
        {
            "if": {"gt": [{"predict": ["fight", "mean", "death"]}, 0.5]},
            "then": [{"return": {"status": "needs_replan", "reason": "private forecast"}}],
        },
    )
    revision = publish(baseline, draft)
    assert asyncio.run(dispatch(baseline, revision)).reason == "private forecast"
    assert not calls


@pytest.mark.parametrize(
    "source",
    [
        "__import__('os')",
        "health.__class__",
        "[v for v in nearby]",
        "death ** 999",
        "(a := 0)",
        "s.mana",
        "1" * 513,
    ],
)
def test_no_python_execution(source):
    with pytest.raises(ValueError, match="tactics.escape"):
        validate_definition(edit("retreat", escape=source))


def test_incomplete_forecasts_use_one_consistent_scale(tmp_path):
    baseline, *_ = agent(tmp_path)
    view = baseline.player.snapshot()
    with executing("retreat", "candidate", {"escape": {"score": "-death"}}):
        points = [(45, 0, 0), (20, 0, 0)]
        assert (
            baseline.predictions.routes(
                "escape", view, [(p, [(0, 0, 0), p], 0, None) for p in points]
            )
            == points[0]
        )
    assert current.get() is None


def test_missing_forecast_does_not_force_continuation_or_override_starter():
    from wowswarm.evaluation.starter_tactics import preferred, score

    options = [
        dict(name="fight", value=-2, uncertainty=0, prediction={"mean": {"death": 1}}),
        dict(name="retreat", value=0, uncertainty=0, prediction={"mean": {}}),
    ]
    with executing(
        "fight",
        "candidate",
        {
            "continuation": {
                "score": "1 if name==('retreat' if retreat_death < fight_death else 'fight') else 0"
            }
        },
    ):
        assert not score("continuation", {}, options)
    assert preferred(options)["name"] == "retreat"
    assert all("scored_by" not in o for o in options)


@pytest.mark.parametrize("name", ["fight", "retreat"])
def test_learner_revises_starter_and_trials_its_own_forecast_rule(tmp_path, name):
    from wowswarm.inference import ModelReply
    from wowswarm.runtime.learning import LearningLoop

    baseline, char, mob, calls, _ = agent(tmp_path)
    model = baseline.predictions.history.model
    char["health"] = 15
    snapshot = baseline.player.snapshot()
    if name == "fight":
        inputs = features(snapshot, target="0x02") | {"exit_known": 0}
        for skill, n in [("fight", 10), ("retreat", 11)]:
            for i in range(n):
                model.learn(Example("skill:" + skill, inputs, dict(death=int(i == 0))))
        expected = dict(low_health="retreat", high_health="fight")
        change = {"retreat_when": "retreat_death < fight_death"}
        args = {"target": "0x02"}
    else:
        expected = dict(short_path_high_risk="long", short_path_low_risk="short")
        change = {"route_score": "-death"}
        args = {}
        for yards in (20, 45):
            path = [(0, 0, 0), (-yards, 0, 0)]
            for _ in range(8):
                model.learn(
                    Example(
                        "action:move_to",
                        features(snapshot, route=path),
                        dict(death=int(yards == 45)),
                    )
                )

    class Model:
        async def complete(self, messages, **kwargs):
            assert json.loads(messages[1]["content"])["skill"] == name
            return ModelReply(
                json.dumps(
                    dict(
                        **change,
                        expected=expected,
                        claim="Lower risk",
                        guidance=dict(
                            episode_observation="Died",
                            when_to_use="In danger",
                            how_to_use="Compare risks",
                        ),
                    )
                )
            )

    loop = LearningLoop(
        tmp_path / "episodes",
        baseline.library,
        None,
        Model(),
        recurring_only=True,
        prediction_model=model,
    )
    episode = dict(
        kind="starter_failed",
        goal="Survive",
        observations_before_action=snapshot,
        failed_attempt=dict(action=name, args=args),
    )
    evidence = dict(
        episode={**episode, **loop._previous_revision(episode)},
        reflection=dict(observation="Died", revision_kind="tactic"),
    )
    _, candidate, sandbox = asyncio.run(
        loop._draft(tmp_path / "failure", evidence, episode, loop._candidate_children(episode), [])
    )
    assert sandbox["expected"] == expected and not calls
    ref = baseline.library.publish_workspace(candidate.programs, candidate.entry, episode="failure")
    assert baseline.library.latest(name).trial_status == "pending"
    result = asyncio.run(dispatch(baseline, ref))
    if name == "fight":
        assert result.status == "needs_replan" and not calls
        assert baseline.survival.contact(snapshot, dispatch=True)[0] == "retreat"
    else:
        assert result.status == "done" and calls[-1][1][0] == pytest.approx(-20)


def test_local_planner_uses_adaptive_revision_and_preserves_older_pins(tmp_path):
    baseline, _, mob, calls, journal = agent(tmp_path, local=True)
    baseline.player.combat_metadata = lambda: {}
    starter = SkillRef("fight", FIGHT_SKILL_REVISION)
    assert asyncio.run(dispatch(baseline, starter)).status == "done"
    assert not (tmp_path / "abilities.json").exists()
    current_ref = baseline.library.latest("fight").ref
    assert current_ref.revision == ADAPTIVE_FIGHT_REVISION

    async def attack(guid):
        calls.append(("attack", guid))
        return {"result": "started"}

    async def face(guid):
        if calls and calls[-1] == ("attack", guid):
            mob.update(health=0, alive=False)
            journal.record("melee", attacker="0x01", target="0x02", damage=10)

    calls.clear()
    baseline.scheduler._actions.update(attack=attack, face=face)
    assert asyncio.run(dispatch(baseline, current_ref)).status == "done"
    assert (tmp_path / "abilities.json").exists()
    samples = baseline.predictions.history.model.private["ability:autoattack"]
    assert len(samples) == 1 and samples[0].outcomes["damage"] == 10


@pytest.mark.parametrize("hp_after_open,break_off", [(36, False), (60, True)])
def test_continuation_includes_damage_before_contact(
    tmp_path, monkeypatch, hp_after_open, break_off
):
    from wowswarm.evaluation import survival as module

    baseline, char, mob, _, _ = agent(tmp_path, local=True)
    guard = baseline.survival
    now = 0
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    char.update(in_combat=False)
    mob.update(target=None)
    snap = baseline.player.snapshot
    with guard.guarding("fight", mob["guid"]):
        assert guard.check_target(snap(), "fight", {"target": mob["guid"]}) is None
        now = 2
        mob.update(health=hp_after_open)
        assert guard.contact(snap()) is None
        mob.update(target=char["guid"])
        char.update(in_combat=True)
        assert guard.contact(snap())[0] == "fight"
        now = 3
        char.update(health=81)
        assert (guard.contact(snap())[0] == "retreat") is break_off


def test_planner_can_propose_latest_fight_from_real_library(tmp_path):
    baseline, char, mob, _, _ = agent(tmp_path, local=True)
    char["in_combat"] = False
    mob["target"] = None
    state = baseline.player.snapshot()
    state["quest_log"][1] = {}
    state["quests"][1] = dict(
        objective_text="Defeat two creatures.",
        objectives=[dict(creature_id=mob["entry"], kill_count=2, server_count=1)],
    )

    def effects(name):
        return baseline.library.describe(baseline.library.latest(name).ref).effects

    for _ in range(2):
        asyncio.run(baseline.local_planner.prepare(state, {}, lambda pairs: [1] * len(pairs), 0))
    choice, _ = baseline.local_planner.choose(state, [], {}, effects)
    assert choice.skill == "fight" and choice.inputs == {"target": mob["guid"]}

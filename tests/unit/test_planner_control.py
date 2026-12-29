"""Decision ordering, life transitions and real journal subscriptions."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from wowswarm.client.journal import Journal
from wowswarm.evaluation.quest_baseline import (
    SEARCH_COMBAT_STOP,
    SKILL_SPECS,
    PlannerReaction,
    QuestBaseline,
    _search_in_danger,
)
from wowswarm.inference import ModelReply
from wowswarm.inference.admission import InferenceAdmission
from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    ReactionScheduler,
    Skill,
    SkillLibrary,
    SkillRef,
    SkillResult,
    WakeupCause,
)
from wowswarm.runtime.scheduler import SkillStop


def make_player():
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    character = {
        "guid": "agent",
        "alive": True,
        "map_id": 0,
        "health": 128,
        "max_health": 128,
        "in_combat": False,
        "position": None,
    }
    player.snapshot = lambda **_: {
        "journal_id": journal.id,
        "state_version": journal.state_version,
        "event_sequence": journal.sequence,
        "character": dict(character),
        "quest_log": {},
        "quests": {},
        "nearby": [],
        "spellbook": [],
        "inventory": [],
        "dialog": None,
    }
    return player, character, journal


def test_waypoint_during_work_cannot_shift_later_replies_by_one_turn(tmp_path, monkeypatch):
    async def scenario():
        player, _, _ = make_player()
        prompts = []

        class Backend:
            async def complete(self, messages, **_):
                prompts.append(json.loads(messages[1]["content"]))
                if len(prompts) == 1:
                    baseline.wakeups.request(WakeupCause("map_search_learning", "waypoint ready"))
                    return ModelReply('{"action":"inspect_state","section":"character"}')
                return ModelReply('{"action":"finish"}')

        baseline = QuestBaseline(
            player,
            Backend(),
            lambda _: 1,
            tmp_path,
            "Observe",
            inference_admission=InferenceAdmission(slots=1),
        )
        await baseline.run(max_decisions=2)
        assert len(prompts) == 2
        assert {c["kind"] for c in prompts[1]["wakeup"]["causes"]} == {
            "map_search_learning",
            "step_ready",
        }
        assert prompts[1]["inspection_result"]["section"] == "character"
        audit = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        for kind in ("planner_input", "model_call", "planner", "inference_admitted"):
            assert [r["decision_id"] for r in audit if r["kind"] == kind] == [1, 2]

    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")
    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("transition", ["death", "resurrect", "life_cycle", "plan_changed"])
def test_discard_decision_when_life_or_plan_changes(transition, tmp_path):
    player, character, journal = make_player()
    baseline = QuestBaseline.__new__(QuestBaseline)
    baseline.player = player
    baseline.store = SimpleNamespace(
        load=lambda: SimpleNamespace(version=2 if transition == "plan_changed" else 1)
    )
    if transition == "resurrect":
        character.update(alive=False, ghost=True)
    before = player.snapshot()
    if transition == "death":
        character.update(alive=False)
    elif transition in ("resurrect", "life_cycle"):
        character.update(alive=True, ghost=False)
        journal.record("resurrected", source="corpse")
    assert baseline._stale_decision(before, player.snapshot(), 1)


def test_real_attack_interrupts_search_and_binds_only_incoming_attacker(tmp_path):
    async def scenario():
        player, character, journal = make_player()
        baseline = QuestBaseline.__new__(QuestBaseline)
        baseline.player = player
        calls = []
        moved = asyncio.Event()

        async def defend(ctx):
            calls.append(ctx.inputs["target"])
            character["in_combat"] = False
            return SkillResult("done")

        async def search(ctx):
            if not moved.is_set():
                moved.set()
                await asyncio.Future()
            return SkillResult("done")

        ref = SkillRef("fight", "46")
        baseline.library = SkillLibrary(
            tmp_path / "skills.sqlite", {"fight": lambda _: Skill("fight", defend)}
        )
        baseline.library.save(ref, "fight", input_schema=SKILL_SPECS["fight"]["input_schema"])
        with pytest.raises(ValueError, match="combat_start"):
            baseline._reaction(
                PlannerReaction(("combat_start",), {}, ref, {"target": "$attacker"}), {}
            )
        callback = baseline._reaction(
            PlannerReaction(("attack_started",), {"target": "$self"}, ref, {"target": "$attacker"}),
            {},
        )
        scheduler = ReactionScheduler(
            player,
            {},
            stops={
                "search_nearby": SkillStop(
                    ("attack_started",), _search_in_danger, SEARCH_COMBAT_STOP
                )
            },
        )
        with scheduler.armed(callback):
            task = asyncio.create_task(
                scheduler.run(
                    Skill("search_nearby", search, interruptible=True, restart_on_interrupt=True)
                )
            )
            await moved.wait()
            journal.record("attack_started", target="someone", attacker="wrong")
            journal.record("attack_started", target="agent", attacker="mob-2")
            assert (await task).status == "done"
        assert calls == ["mob-2"]

    asyncio.run(asyncio.wait_for(scenario(), 3))


@pytest.mark.parametrize("health_changed", [False, True])
def test_wait_cannot_reset_identical_inspections_but_new_facts_can(
    tmp_path, monkeypatch, health_changed
):
    from wowswarm.evaluation.quest_skills import QuestSkills

    async def scenario():
        player, character, journal = make_player()
        prompts = []

        async def wait(self, ctx):
            if health_changed:
                character["health"] = 102
                journal.record("unit_changed", guid="agent", health=102)
            return SkillResult("done", "waited for a new observation")

        async def refresh():
            return player.snapshot()

        player.refresh_snapshot = refresh
        monkeypatch.setattr(QuestSkills, "wait", wait)

        class Backend:
            async def complete(self, messages, **_):
                prompts.append(json.loads(messages[1]["content"]))
                if len(prompts) in (1, 3):
                    return ModelReply('{"action":"inspect_state","section":"character"}')
                if len(prompts) == 2:
                    return ModelReply('{"action":"wait"}')
                return ModelReply('{"action":"finish"}')

        baseline = QuestBaseline(
            player, Backend(), lambda _: 1, tmp_path, "Observe", survival=True, dreaming=False
        )
        await baseline.run(max_decisions=4)
        audit = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        assert [r["action"] for r in audit if r["kind"] == "step"] == ["wait"]
        assert len([r for r in audit if r["kind"] == "state_inspection"]) == 1 + int(health_changed)
        assert ("inspection_result" in prompts[2]) != health_changed
        assert any(r["kind"] == "invalid_action" for r in audit) != health_changed

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("sibling", [False, True])
@pytest.mark.parametrize("defer", [False, True])
def test_deferred_pulls_limit_the_submitted_schema_by_identity(tmp_path, sibling, defer):
    async def scenario():
        player, character, _ = make_player()
        character.update(position=dict(x=0, y=0, z=0), level=2)
        snapshot = player.snapshot()
        player.snapshot = lambda **_: snapshot
        for i in range(1, 2 + int(sibling)):
            snapshot["nearby"].append(
                dict(
                    type="creature",
                    name="Wolf",
                    guid=f"0x0{i}",
                    alive=True,
                    level=4 if i == 1 else 2,
                    distance=20 * i,
                    position=dict(x=20 * i, y=0, z=0),
                    static_faction_reaction="hostile",
                )
            )
        calls = []

        class Backend:
            async def complete(self, messages, **_):
                calls.append(json.loads(messages[1]["content"])["task_observations"])
                return ModelReply('{"action":"finish"}')

        baseline = QuestBaseline(
            player, Backend(), lambda _: 1, tmp_path, "Observe", survival=True, dreaming=False
        )
        if defer:
            from wowswarm.evaluation.outcome_policy import PredictivePolicy
            from wowswarm.runtime.prediction import Example, features
            from wowswarm.runtime.transitions import Transitions

            history = Transitions(tmp_path / "test.sqlite", player, character["guid"])
            baseline.survival.predictions = PredictivePolicy(history, "active")
            history.model.learn(
                Example("skill:fight", features(snapshot, target="0x01"), dict(death=1))
            )
            assert baseline.survival.check_target(snapshot, "fight", {"target": "0x01"})
        await baseline.run(max_decisions=1)
        if defer:
            assert calls[0]["standing_policy"]["deferred_pulls"] == {"fight": ["M1"]}
            history.db.close()
        options = {
            props["action"]["const"]: props
            for branch in baseline.response_schema["anyOf"]
            if (props := branch["properties"])["action"]["const"] in ("fight", "engage")
        }
        expected = ([] if defer else ["M1"]) + (["M2"] if sibling else [])
        assert options.get("fight", {}).get("target", {}).get("enum", []) == expected
        if "engage" in options:
            assert "M1" in options["engage"]["target"]["enum"]

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("despawn", [False, True])
def test_planner_loots_exact_corpse_or_rejects_stale_reply(tmp_path, despawn):
    async def scenario():
        player, character, _ = make_player()
        character.update(position=dict(x=0, y=0, z=0), level=1)
        snapshot = player.snapshot()
        player.snapshot = lambda **_: snapshot
        corpse = dict(
            type="creature",
            name="Mindless Zombie",
            guid="0x01",
            alive=False,
            lootable=True,
            distance=3,
            position=dict(x=3, y=0, z=0),
        )
        box = dict(
            type="gameobject",
            name="Equipment Boxes",
            guid="0x03",
            gameobject_type=3,
            distance=1,
            position=dict(x=1, y=0, z=0),
        )
        snapshot["nearby"] = [box, dict(box, guid="0x04"), corpse, dict(corpse, guid="0x02")]
        calls = []

        async def loot(guid):
            calls.append(("open", guid))
            return {"result": "opened", "items": [], "gold": 4}

        async def money():
            calls.append("money")
            return {"result": "collected"}

        async def release():
            calls.append("release")
            return {"result": "closed"}

        async def refresh():
            return snapshot

        player.refresh_snapshot = refresh
        player.loot = loot
        player.loot_money = money
        player.release_loot = release

        class Backend:
            async def complete(self, messages, **_):
                data = json.loads(messages[-1]["content"])["task_observations"]
                offered = [row["target"] for row in data["loot_targets"]]
                props = next(
                    b["properties"]
                    for b in baseline.response_schema["anyOf"]
                    if b["properties"]["action"]["const"] == "loot"
                )
                assert props["target"]["enum"] == offered
                assert len(set(offered)) == 4 and all("0x" not in row for row in offered)
                assert "corpse, Mindless Zombie" in offered[0]
                if despawn:
                    snapshot["nearby"].remove(corpse)
                return ModelReply(
                    json.dumps({"action": "loot", "target": offered[0], "item": "all"})
                )

        baseline = QuestBaseline(player, Backend(), lambda _: 1, tmp_path, "Collect the loot")
        with pytest.raises(RuntimeError, match="planner decision budget exhausted"):
            await baseline.run(max_decisions=1)
        audit = [json.loads(line) for line in baseline.audit_path.read_text().splitlines()]
        assert calls == ([] if despawn else [("open", 1), "money", "release"])
        if despawn:
            assert any("stale or unknown" in row.get("reason", "") for row in audit)
        else:
            assert [row["args"] for row in audit if row["kind"] == "step"] == [{"target": "0x01"}]

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("policy", ["local_exploration", "hierarchical_search"])
def test_local_map_search_is_available_without_requesting_background_inference(tmp_path, policy):
    async def scenario():
        player, character, _ = make_player()
        character["position"] = {"x": 0, "y": 0, "z": 5}
        prompts = []

        class Backend:
            async def complete(self, messages, **_):
                prompts.append(messages)
                return ModelReply('{"action":"finish"}')

        baseline = QuestBaseline(
            player, Backend(), lambda _: 1, tmp_path, "Observe", **{policy: True}
        )
        assert baseline.search_map.learning is None
        assert baseline.search_map.learner is None
        assert baseline.search_map.exploration is not None
        assert "past scans" in baseline.library.latest("explore_for").description
        await baseline.run(max_decisions=1)
        assert ("candidate areas" in prompts[0][0]["content"]) == (policy == "hierarchical_search")
        assert baseline.search_revision == ("58" if policy == "hierarchical_search" else "57")
        kinds = baseline.skill_specs["explore_for"]["input_schema"]["target_kind"]["enum"]
        assert {"attackable", "corpse", "lootable"} <= set(kinds)
        assert "one reachable viewpoint" in prompts[0][0]["content"]
        assert "waypoint request is background learning" not in prompts[0][0]["content"]

    asyncio.run(asyncio.wait_for(scenario(), 5))

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from wowswarm.evaluation import subgoals
from wowswarm.evaluation.local_consultation import LocalConsultant
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.inference.admission import InferenceAdmission
from wowswarm.runtime.blockers import BlockerLedger
from wowswarm.runtime.skill_effects import STARTER_EFFECTS


def scenario(root, gate):
    state = dict(
        character=dict(name="Mira", guid="0xA", level=2, map_id=1, alive=True),
        quest_log={7: {}},
        quests={
            7: dict(
                title="Delivery",
                objective_text="Find Bell.",
                details="Head south.",
                objectives=[dict(creature_id=10, kill_count=1, target_name="Bell")],
            )
        },
        nearby=[],
    )
    planner = LocalQuestPlanner(sustained=True)
    ledger = BlockerLedger("0xA", "Play")
    events = []

    def record(kind, **fields):
        events.append(dict(kind=kind, **fields))

    coach = planner.adventure.consultant = LocalConsultant(
        SimpleNamespace(events=lambda *a, **kw: []),
        planner.adventure,
        ledger,
        {},
        record,
        root / "budget.json",
        gate,
        "model",
        None,
    )

    def decide():
        action, options = planner.choose(
            state,
            [],
            {"approach_known_target": ("target", []), "talk": ("target", [])},
            lambda skill: STARTER_EFFECTS.get(skill, ()),
        )
        progress = dict(
            **planner.adventure.context, blockers=planner.adventure.blockers, t=time.time()
        )
        ledger.observe(progress)
        coach.history.append(dict(t=progress["t"], kind="local_plan", options=options))
        coach.observe(state, progress)
        return action

    decide()
    planner.adventure.progress_at -= 100
    return state, coach, events, decide


async def answer(client, payload):
    if "format" in payload:
        return dict(
            message=dict(
                content=json.dumps(
                    dict(
                        actions=[dict(skill="search_nearby", args=dict(target="Bell", heading="S"))]
                    )
                )
            )
        )
    if len(payload["messages"]) == 2:
        return dict(message=dict(tool_calls=[dict(function=dict(name="read_quest", arguments={}))]))
    assert "Head south" in payload["messages"][-1]["content"]
    return dict(
        message=dict(content="q7: Try search_nearby(target=Bell, heading=S). Look for Bell.")
    )


def test_background_turns_release_gpu_and_feed_next_decision(tmp_path):
    async def run():
        gate = InferenceAdmission(slots=1)
        state, coach, events, decide = scenario(tmp_path, gate)
        assert coach.job is None
        started = asyncio.Event()
        order = []

        async def chat(client, payload):
            order.append("consult")
            started.set()
            await asyncio.sleep(0.01)
            return await answer(client, payload)

        coach._request = chat
        async with coach.watch():
            assert decide().skill in {"move_by_bearing", "explore_for"}
            await asyncio.wait_for(started.wait(), 2)
            first = coach.job
            async with gate.lease("peer", planner=False, lane="social"):
                order.append("social")
                assert decide().skill in {"move_by_bearing", "explore_for"}
                assert coach.job is first
            await first
            assert order == ["consult", "social", "consult", "consult"]
            action = decide()
            assert action.skill == "search_nearby" and action.inputs["heading"] == "S"
            assert events[-1]["without_proposal"]["skill"] in {"move_by_bearing", "explore_for"}
            coach.result("fight", {}, "done", [dict(kind="defeated", status="verified")])
            assert coach.plan["attempts"] == 0
            decide()
            coach.result(
                "search_nearby", action.inputs, "done", [dict(kind="sighted", status="verified")]
            )
            assert events[-2]["verified"] == ["sighted"] and not coach.plan
            assert not coach.ledger.pending()
            state["nearby"] = [
                dict(type="creature", name="Bell", entry=10, guid="0x03", alive=True, distance=4)
            ]
            decide()
            assert coach.job is first
        # Even a new blocker after a process restart must respect the budget.
        _, restarted, _, retry = scenario(tmp_path, gate)
        retry()
        assert restarted.job is None and restarted.next_allowed > time.time()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["xp", "observed", "map"])
def test_stale_consultation_withdraws_queued_ticket(tmp_path, change):
    async def run():
        gate = InferenceAdmission(slots=1)
        state, coach, events, decide = scenario(tmp_path, gate)
        async with coach.watch(), gate.lease("other", planner=False, lane="social"):
            decide()
            async with asyncio.timeout(2):
                while not gate.snapshot()["background_queued"]:
                    await asyncio.sleep(0.01)
            if change == "xp":
                state["character"]["sheet"] = {"xp": 1}
            elif change == "map":
                state["character"]["map_id"] = 2
            else:
                state["nearby"] = [
                    dict(
                        name="Bell", type="creature", entry=10, guid="0x03", distance=4, alive=True
                    )
                ]
            decide()
            await asyncio.gather(coach.job, return_exceptions=True)
            assert not gate.snapshot()["background_queued"]
            assert not coach.next_allowed and coach.plan is None
            assert any(e["kind"] == "consultation_cancelled" for e in events)

    asyncio.run(run())


def test_social_grace_and_late_reply_revalidation(tmp_path):
    async def run():
        state, coach, events, decide = scenario(tmp_path, InferenceAdmission(slots=1))
        ticket = dict(quest=7, sent=time.time())
        coach._request = answer
        async with coach.watch():
            # A stalled quest can wait for a reply without holding a GPU slot.
            decide_advice = SimpleNamespace(
                pending={7: ticket},
                plans={},
                queue=[],
                suggestions=lambda state: (),
                directions={},
                leads={},
            )
            coach.adventure.advice = decide_advice
            decide()
            assert not coach.job
            ticket["sent"] -= 200
            decide()
            await coach.job
            assert coach.plan
            state["quest_log"].clear()
            assert decide().skill != "search_nearby" and not coach.plan
            assert not any(e["kind"] == "consultation_selected" for e in events)

    asyncio.run(run())


@pytest.mark.parametrize("fails_again", [False, True])
def test_failed_tool_generation_can_finish_from_evidence_once(tmp_path, fails_again):
    import httpx

    async def run():
        gate = InferenceAdmission(slots=1)
        _, coach, events, decide = scenario(tmp_path, gate)
        calls = []

        async def backend(client, payload):
            calls.append(payload)
            if len(calls) == 2 or (fails_again and len(calls) == 3):
                request = httpx.Request("POST", "http://localhost/api/chat")
                httpx.Response(500, request=request, text="XML parse failure").raise_for_status()
            if len(calls) == 3:
                assert "tools" not in payload
                assert "Head south" in payload["messages"][-2]["content"]
                return dict(message=dict(content="q7: Try search_nearby(target=Bell, heading=S)."))
            return await answer(client, payload)

        coach._request = backend
        async with coach.watch():
            decide()
            await coach.job
            assert sum(e["kind"] == "consultation_retry" for e in events) == 1
            assert sum(e["kind"] == "consultation_admitted" for e in events) == len(calls)
            assert not any(gate.snapshot().values())
            if fails_again:
                assert len(calls) == 3 and not coach.plan
                assert events[-1]["kind"] == "consultation_failed"
                assert decide().skill != "search_nearby"
            else:
                assert len(calls) == 4 and decide().skill == "search_nearby"

    asyncio.run(run())


async def persistent_answer(client, payload):
    if "format" in payload:
        assert set(payload["format"]["properties"]) == {"actions"}
        step = dict(skill="move_by_bearing", args=dict(heading="S", yards=30))
        return dict(message=dict(content=json.dumps(dict(actions=[step]))))
    return await answer(client, payload)


def test_route_survives_restart_but_each_step_is_only_offered_until_attempted(tmp_path):
    async def run():
        gate = InferenceAdmission(slots=1)
        state, coach, events, decide = scenario(tmp_path, gate)

        async def route(client, payload):
            if "format" not in payload:
                return await answer(client, payload)
            steps = [
                dict(skill="move_by_bearing", args=dict(heading="S", yards=30)),
                dict(skill="search_nearby", args=dict(target="Bell", heading="S")),
            ]
            return dict(message=dict(content=json.dumps(dict(actions=steps))))

        coach._request = route
        decide()
        await coach.job
        action = decide()
        assert action.inputs == dict(heading="S", yards=30)

        def at(x):
            return {"character": {"map_id": 1, "position": dict(x=x, y=0)}, "nearby": []}

        coach.result(
            "move_by_bearing",
            action.inputs,
            "done",
            [dict(kind="moved", status="verified")],
            at(-30),
            at(0),
        )
        assert coach.summary()["yards"] == 30 and coach.summary()["attempts"] == 1
        assert coach.summary()["limit"] == 2
        state, coach, events, decide = scenario(tmp_path, gate)
        assert coach.summary()["yards"] == 30
        _, skill, args = coach.chosen
        assert skill == "search_nearby" and not coach.job
        coach.result(skill, args, "progress", [], state, at(-30))
        assert not list(coach.suggestions(state))
        assert not json.loads(coach.path.read_text())["plan"]

    asyncio.run(run())


@pytest.mark.parametrize("status", ["done", "needs_replan", "interrupted", "progress"])
def test_single_leg_does_not_repeat_for_unresolved_question(tmp_path, status):
    async def run():
        gate = InferenceAdmission(slots=1)
        state, coach, events, decide = scenario(tmp_path, gate)
        coach._request = persistent_answer
        decide()
        await coach.job
        action = decide()
        assert action.skill == "move_by_bearing"
        coach.result(
            action.skill,
            action.inputs,
            status,
            [dict(kind="moved", status="verified")],
            state,
            state,
        )
        assert coach.plan is None and not list(coach.suggestions(state))
        assert coach.review["attempts"] == 1
        assert coach.review["subject"] == "Bell"
        assert (coach.review["reason"] == "steps verified") == (status == "done")
        assert not json.loads(coach.path.read_text())["plan"]

    asyncio.run(run())


@pytest.mark.parametrize("incidental_xp", [False, True])
def test_only_two_followups_and_each_gets_the_measurements(tmp_path, incidental_xp):
    async def run():
        state, coach, events, decide = scenario(tmp_path, InferenceAdmission(slots=1))
        briefs = []

        async def chat(client, payload):
            if "format" not in payload and len(payload["messages"]) == 2:
                briefs.append(payload["messages"][-1]["content"])
            return await persistent_answer(client, payload)

        coach._request = chat
        decide()
        for n in range(3):
            await coach.job
            assert coach.plan and coach.followups == n

            state["character"]["position"] = dict(x=10 * (n + 1), y=0, z=0)
            action = decide()
            assert action.inputs.get("heading") == "S"
            coach.ledger.step(
                dict(
                    action=action.skill,
                    args=action.inputs,
                    status="needs_replan",
                    result="blocked",
                )
            )
            coach.result(action.skill, action.inputs, "needs_replan", [], state, state)
            assert coach.plan is None
            last = coach.job
            if incidental_xp:
                state["character"]["sheet"] = {"xp": (n + 1) * 45}
            decide()
            assert (coach.job is last) == (n == 2)
        assert len(briefs) == 3
        assert "last_subgoal" not in briefs[0]
        assert all("last_subgoal" in b and "no progress" in b for b in briefs[1:])
        assert [e["followup"] for e in events if e["kind"] == "consultation_queued"] == [0, 1, 2]
        assert coach.next_allowed > time.time() and not coach.review

    asyncio.run(run())


def test_incidental_xp_preserves_a_specific_active_question_but_dropping_it_does_not(tmp_path):
    async def run():
        state, coach, events, decide = scenario(tmp_path, InferenceAdmission(slots=1))
        coach._request = persistent_answer
        decide()
        await coach.job
        state["character"]["sheet"] = {"xp": 15}
        assert decide().inputs == dict(heading="S", yards=30)
        state["quest_log"].clear()
        decide()
        assert coach.plan is None and not coach.review
        assert events[-1]["kind"] == "consultation_retired"

    asyncio.run(run())


def test_a_verified_sequence_does_not_skip_a_failed_prerequisite():
    from wowswarm.evaluation import subgoals

    plan = subgoals.parse(
        dict(
            actions=[
                dict(skill="fight", args=dict(target="Crab")),
                dict(skill="loot", args=dict(target="Crab")),
            ],
        ),
        "Defeat the Crab then loot it.",
    )
    state = dict(character={})

    def run(skill, kind):
        return subgoals.advance(
            plan, skill, "done", [dict(kind=kind, status="verified")], state, state
        )[1]

    original = plan.copy()
    assert run("fight", "damaged") == "no progress"
    assert plan["cursor"] == 0
    plan = original
    assert not run("fight", "defeated")
    assert plan["cursor"] == 1
    assert run("loot", "looted") == "steps verified"


def test_active_subgoal_waits_for_local_defense_and_expires(tmp_path):
    async def run():
        state, coach, events, decide = scenario(tmp_path, InferenceAdmission(slots=1))
        coach._request = persistent_answer
        decide()
        await coach.job
        state["character"]["in_combat"] = True
        for _ in range(5):
            assert list(coach.suggestions(state)) == []
        assert coach.plan["skipped"] == 0 and not coach.review
        state["character"]["in_combat"] = False
        coach.scope["until"] = time.time() - 1
        decide()
        assert not coach.chosen
        assert coach.plan is None
        assert not json.loads(coach.path.read_text())["scope"]

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["length", "read_limit"])
def test_excess_reads_or_truncated_advice_get_one_final_pass(tmp_path, reason):
    async def run():
        _, coach, events, decide = scenario(tmp_path, InferenceAdmission(slots=1))
        calls = []

        async def backend(client, payload):
            calls.append(payload)
            if len(calls) == 2:
                if reason == "length":
                    return dict(
                        done_reason="length", message=dict(content="an incomplete proposal")
                    )
                return dict(
                    message=dict(
                        tool_calls=[dict(function=dict(name="read_events", arguments={}))] * 5
                    )
                )
            if len(calls) == 3:
                assert not payload["think"] and "tools" not in payload
                assert sum(m["role"] == "tool" for m in payload["messages"]) == 1
                assert "Head south" in payload["messages"][-2]["content"]
                return dict(message=dict(content="Try search_nearby(target=Bell,heading=S)"))
            return await answer(client, payload)

        coach._request = backend
        decide()
        await coach.job
        assert len(calls) == 4 and coach.plan
        assert [e["error"] for e in events if e["kind"] == "consultation_retry"] == [reason]

    asyncio.run(run())


def test_method_selection_still_has_the_original_question_after_a_detour():
    from wowswarm.evaluation import subgoals

    question = dict(subject="Bell", quest="Arrival")
    context = dict(title="Arrival", details="Travel by the eastern road.")
    brief = dict(goal="Play", questions=[question], quest_context=[dict(title="Other"), context])
    request = subgoals.selection(brief, "Scout until you reach the gate.")
    assert request["original_question"] == question
    assert request["quest_context"] == [context]


def test_diagnosis_of_another_problem_cannot_ground_search_from_question(tmp_path):
    async def run():
        _, coach, events, decide = scenario(tmp_path, InferenceAdmission(slots=1))
        questions = []

        async def chat(client, payload):
            if len(payload["messages"]) == 2:
                data = json.loads(payload["messages"][-1]["content"])
                questions.append(data["original_question"])
            if "format" not in payload and len(payload["messages"]) > 2:
                return dict(message=dict(content="Talk to the trainer in the other village."))
            return await answer(client, payload)

        coach._request = chat
        decide()
        await coach.job
        assert len(questions) == 2 and questions[0] == questions[1]
        assert questions[0]["subject"] == "Bell"
        assert coach.plan is None
        assert next(r for r in events if r["kind"] == "consultation_advice")["actions"] == []

    asyncio.run(run())


def test_route_does_not_accept_translator_loop_conditions():
    step = dict(skill="move_by_bearing", args=dict(heading="W", yards=30))
    assert not subgoals.parse(dict(actions=[step], evidence="observe", subject="Camp"), "Camp")


def test_unknown_outcome_is_not_reissued_after_restart(tmp_path):
    async def run():
        gate = InferenceAdmission(slots=1)
        state, coach, events, decide = scenario(tmp_path, gate)
        coach._request = persistent_answer
        decide()
        await coach.job
        assert decide().skill == "move_by_bearing" and coach.chosen
        assert json.loads(coach.path.read_text())["plan"]["pending_result"]
        restored = LocalConsultant(
            coach.player,
            coach.adventure,
            coach.ledger,
            {},
            coach.audit,
            coach.path,
            gate,
            "model",
            None,
        )
        assert not list(restored.suggestions(state))
        assert restored.review["reason"] == "outcome unknown after restart"

    asyncio.run(run())


def test_exploration_objective_survives_a_detour_and_restart(tmp_path):
    async def run():
        gate = InferenceAdmission(slots=1)
        state, coach, events, decide = scenario(tmp_path, gate)
        coach._request = persistent_answer
        decide()
        await coach.job
        args = dict(target="Bell", target_kind="corpse", quest=7)
        coach.plan.update(actions=[dict(skill="explore_for", args=args, objective=True)])
        op = SimpleNamespace(skill="explore_for", inputs=args)
        coach.selected(coach.scope["episode"], op, None)
        coach.result(
            op.skill, args, "progress", [dict(kind="moved", status="verified")], state, state
        )
        state, coach, events, decide = scenario(tmp_path, gate)
        assert coach.summary()["attempts"] == 1
        state["character"]["in_combat"] = True
        assert not coach.objective(state)
        state["character"]["in_combat"] = False
        state["nearby"] = [dict(name="Bell", type="creature", alive=True)]
        assert coach.objective(state)["args"] == args
        state["nearby"][0]["alive"] = False
        assert not coach.objective(state)
        assert coach.plan is None

    asyncio.run(run())


@pytest.mark.parametrize("arrived", [True, False])
def test_persistent_search_after_travel_is_gated_by_arrival_and_resumes(tmp_path, arrived):
    from wowswarm.evaluation.local_navigation import adviser_specs
    from wowswarm.evaluation.quest_baseline import SKILL_SPECS
    from wowswarm.runtime.search_map import MAP_SEARCH_SPEC

    async def run():
        gate = InferenceAdmission(slots=1)
        state, coach, events, decide = scenario(tmp_path, gate)
        fields = dict(MAP_SEARCH_SPEC["input_schema"], target_kind=dict(type="string"))
        coach.specs = adviser_specs(dict(SKILL_SPECS, explore_for=dict(input_schema=fields)))
        travel = dict(skill="travel_to_known_place", args=dict(destination="Mountain Path"))
        search = dict(
            skill="explore_for",
            args=dict(target="Bell", target_kind="object", scope="objective"),
        )

        async def route(client, payload):
            if "format" in payload:
                return dict(message=dict(content=json.dumps(dict(actions=[travel, search]))))
            return await answer(client, payload)

        coach._request = route
        decide()
        await coach.job
        assert coach.summary()["method"] == travel["skill"]
        assert coach.objective(state) is None
        episode, _, step = next(coach.suggestions(state))
        assert step == travel
        coach.selected(episode, SimpleNamespace(skill=step["skill"], inputs=step["args"]), None)
        coach.result(
            step["skill"],
            step["args"],
            "done" if arrived else "needs_replan",
            [dict(kind="moved", status="verified")],
            state,
            state,
        )
        if not arrived:
            assert coach.plan is None and coach.objective(state) is None
            return
        assert not list(coach.suggestions(state))
        assert coach.summary()["method"] == "explore_for"
        state, coach, _, _ = scenario(tmp_path, gate)
        step = coach.objective(state)
        assert step["skill"] == "explore_for"
        assert step["args"] == dict(target="Bell", target_kind="object", quest=7)
        coach.selected(episode, SimpleNamespace(skill=step["skill"], inputs=step["args"]), None)
        coach.result(
            step["skill"],
            step["args"],
            "progress",
            [dict(kind="moved", status="verified")],
            state,
            state,
        )
        assert coach.objective(state) == step
        assert coach.summary()["attempts"] == 2

    asyncio.run(run())


def test_cooldown_backoff_survives_restart_and_resets_on_advice(tmp_path, monkeypatch):
    from wowswarm.evaluation import local_consultation

    monkeypatch.setattr(local_consultation.random, "uniform", lambda a, b: (a + b) / 2)
    gate = InferenceAdmission(slots=1)
    _, coach, _, _ = scenario(tmp_path, gate)
    for delay in (210, 420, 840, 840):
        coach._defer("episode", "failed")
        assert coach.next_allowed - time.time() == pytest.approx(delay, abs=1)
        _, restarted, _, _ = scenario(tmp_path, gate)
        assert restarted.next_allowed == coach.next_allowed
        coach = restarted
    coach._defer("new", "cancelled")
    assert coach.failures == 1
    coach._defer("new", "plan")
    assert coach.failures == 0
    assert coach.next_allowed - time.time() == pytest.approx(900, abs=1)


def test_hour_cooldown_is_shortened_once_and_not_redrawn_on_restart(tmp_path):
    gate = InferenceAdmission(slots=1)
    _, coach, _, _ = scenario(tmp_path, gate)
    coach.path.write_text(
        json.dumps(dict(owner=coach.ledger.owner, next_allowed=time.time() + 3200))
    )
    _, migrated, _, _ = scenario(tmp_path, gate)
    assert 119 <= migrated.next_allowed - time.time() <= 300
    _, again, _, _ = scenario(tmp_path, gate)
    assert again.next_allowed == migrated.next_allowed


def test_failed_call_can_retry_and_translate_at_the_shared_context_size(tmp_path):
    async def run():
        gate = InferenceAdmission(slots=1)
        _, coach, events, decide = scenario(tmp_path, gate)
        sizes = []

        async def chat(client, payload):
            sizes.append(payload["options"]["num_ctx"])
            if len(sizes) == 1:
                raise TimeoutError
            return await answer(client, payload)

        coach._request = chat
        decide()
        await coach.job
        assert 119 <= coach.next_allowed - time.time() <= 300
        assert events[-1]["kind"] == "consultation_failed"
        old = coach.job
        decide()
        assert coach.job is old
        coach.next_allowed = 0
        decide()
        await coach.job
        assert coach.plan and coach.failures == 0
        assert sizes == [32768] * 4
        assert 719 <= coach.next_allowed - time.time() <= 1080

    asyncio.run(run())


def test_live_adviser_and_translation_get_bag_state_without_vendor_forecast(tmp_path):
    async def run():
        state, coach, _, decide = scenario(tmp_path, InferenceAdmission(slots=1))
        state.update(
            storage_capacity=dict(free_slots=0, empty_bag_slots=0),
            inventory=[dict(name="Pearl", count=2)],
        )
        state["quests"][7]["details"] = "x" * 3000 + "Head south."
        inputs = []

        async def chat(client, payload):
            if len(payload["messages"]) == 2:
                inputs.append(json.loads(payload["messages"][-1]["content"]))
                return await answer(client, payload)
            assert "q7" in payload["messages"][-1]["content"]
            return dict(message=dict(content="q7: Search for Bell to the south."))

        coach._request = chat
        decide()
        await coach.job
        assert len(inputs) == 2
        for data in inputs:
            assert data["free_slots"] == data["empty_bag_slots"] == 0
            assert data["inventory"] == [dict(name="Pearl", count=2)]
            assert data["quest_context"][0]["details"].endswith("Head south.")
            assert data["quest_context"][0]["remaining_counters"][0]["name"] == "Bell"

    asyncio.run(run())

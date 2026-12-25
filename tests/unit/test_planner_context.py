import asyncio
import json
from types import SimpleNamespace

import pytest
from tokenizers import Tokenizer, models, pre_tokenizers, trainers

from wowswarm.client.journal import Journal
from wowswarm.inference import ModelReply, QwenChatTokens
from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    PlannerBudget,
    PlannerContext,
    PlannerContextError,
    PlannerWakeup,
    PlannerWakeups,
    SkillLibrary,
    SkillRef,
    WakeupCause,
    WorkPlan,
    WorkPlanStore,
    WorkStep,
)
from wowswarm.runtime.context import StateInspection, quest_text_excerpt

GUID = "0x0000000000000001"


def test_named_quests_use_one_label_in_the_plan_dialog_and_inspection(tmp_path):
    player = PlayerAPI(SimpleNamespace(journal=Journal()))
    player.snapshot = lambda: {
        "journal_id": "live",
        "event_sequence": 1,
        "state_version": 1,
        "character": {"guid": GUID},
        "quests": {2158: {"title": "Rest and Relaxation"}},
        "quest_log": {2158: {"quest_id": 2158, "complete": False}},
        "dialog": {"kind": "offer_reward", "quest_id": 2158},
    }
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    store.install(
        GUID,
        WorkPlan(
            "Claim the reward",
            (WorkStep("reward", SkillRef("turn_in", "1"), "observe", {"quest": 2158}),),
        ),
    )
    context = PlannerContext(
        player,
        store,
        lambda _: 10,
        named_quests=True,
        inspection=lambda: StateInspection("quest_log", "rest and relaxation"),
        supplement=lambda _: {"recent_actions": [{"args": {"quest": 2158}}]},
    )
    prompt = asyncio.run(context(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    body = json.loads(prompt.messages[1]["content"])
    assert body["plan"]["step"]["inputs"]["quest"] == "Rest and Relaxation"
    assert body["observations"]["dialog"]["quest"] == "Rest and Relaxation"
    assert body["observations"]["active_quest_log"] == ["Rest and Relaxation"]
    assert body["observations"]["quests"][0]["quest"] == "Rest and Relaxation"
    assert body["inspection_result"]["rows"] == [
        {"quest": "Rest and Relaxation", "complete": False},
    ]
    assert body["task_observations"]["recent_actions"][0]["args"]["quest"] == "Rest and Relaxation"
    assert "quest_id" not in json.dumps(body)


def test_active_quest_log_is_explicitly_empty_with_an_open_offer(tmp_path):
    player = PlayerAPI(SimpleNamespace(journal=Journal()))
    player.snapshot = lambda: {
        "journal_id": "live",
        "event_sequence": 1,
        "state_version": 1,
        "character": {"guid": GUID},
        "quest_log": {},
        "dialog": {"kind": "quest_details", "quest_id": 21, "title": "Skirmish at Echo Ridge"},
    }
    context = PlannerContext(
        player,
        WorkPlanStore(tmp_path / "plan.sqlite"),
        lambda _: 10,
        budget=PlannerBudget(input_tokens=10),
        named_quests=True,
    )
    prompt = asyncio.run(context(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    observations = json.loads(prompt.messages[1]["content"])["observations"]
    assert observations["active_quest_log"] == []
    assert observations["dialog"]["quest"] == "Skirmish at Echo Ridge"
    assert observations["dialog"]["accepted"] is False


@pytest.mark.parametrize(
    "distance,expected",
    [(3, "in range"), (9, "out of range"), (None, "last seen, source no longer visible")],
)
def test_details_packet_does_not_imply_quest_acceptance_or_interaction_range(
    tmp_path, distance, expected
):
    player = PlayerAPI(SimpleNamespace(journal=Journal()))
    snapshot = {
        "journal_id": "live",
        "event_sequence": 1,
        "state_version": 1,
        "character": {"guid": GUID},
        "quest_log": {},
        "nearby": [] if distance is None else [{"guid": "0x0F", "distance": distance}],
        "dialog": {
            "kind": "quest_details",
            "quest_id": 21,
            "guid": 15,
            "title": "An offer",
            "auto_finish": True,
            "text": "Bring me ten.",
        },
    }
    player.snapshot = lambda: snapshot
    context = PlannerContext(
        player, WorkPlanStore(tmp_path / "plan.sqlite"), lambda _: 10, named_quests=True
    )
    for accepted in [False, True]:
        if accepted:
            snapshot["quest_log"][21] = {"complete": False}
        prompt = asyncio.run(context(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
        dialog = json.loads(prompt.messages[1]["content"])["observations"]["dialog"]
        assert dialog["accepted"] is accepted and dialog["source_status"] == expected
        assert "auto_finish" not in dialog
        inspected = asyncio.run(context.answer_inspection(snapshot, StateInspection("dialog")))
        assert {"key": "accepted", "value": accepted} in inspected.rows
        assert {"key": "source_status", "value": expected} in inspected.rows
    assert snapshot["dialog"]["auto_finish"] is True


def test_quest_text_offsets_cover_the_exact_unread_text(tmp_path):
    objective = "A" * 195
    description = "B" * 904 + " The contact is mentioned here."
    quest = {"title": "A sealed letter", "objective_text": objective, "details": description}
    untouched = objective + "\n\n" + description
    excerpt = quest_text_excerpt(quest)
    assert excerpt["quest_text_next_offset"] == 180
    player = PlayerAPI(SimpleNamespace(journal=Journal()))
    player.snapshot = lambda: {
        "journal_id": "live",
        "event_sequence": 1,
        "state_version": 1,
        "character": {"guid": GUID},
        "quests": {1: quest},
        "quest_log": {1: {}},
    }
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    offset = excerpt["quest_text_next_offset"]
    text = untouched[:offset]
    for _ in range(10):
        query = StateInspection("quest_text", quest["title"], offset)
        context = PlannerContext(
            player,
            store,
            lambda messages: len(messages[1]["content"]) // 3,
            budget=PlannerBudget(input_tokens=290),
            named_quests=True,
            inspection=lambda query=query: query,
        )
        prompt = asyncio.run(context(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
        inspection = json.loads(prompt.messages[1]["content"])["inspection_result"]
        [row] = inspection["rows"]
        assert row["quest"] == quest["title"] and row["text"]
        text += row["text"]
        offset = inspection.get("next_offset")
        if offset is None:
            break
    assert text == untouched


def test_requested_observations_take_priority_and_paginate_within_budget(tmp_path):
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID},
        "inventory": [{"name": f"Waterskin {index}", "entry": index} for index in range(10)],
    }
    query = StateInspection("inventory", "waterskin", 7)

    def count(messages):
        body = json.loads(messages[1]["content"])
        return (
            10
            + 10 * len(body.get("inspection_result", {}).get("rows", []))
            + 10 * len(body["observations"].get("inventory", []))
            + 10 * len(body.get("task_observations", {}))
        )

    context = PlannerContext(
        player,
        WorkPlanStore(tmp_path / "plan.sqlite"),
        count,
        budget=PlannerBudget(input_tokens=20),
        inspection=lambda: query,
        supplement=lambda _: {"other_task_info": True},
        priority_supplement_sections=("other_task_info",),
    )
    prompt = asyncio.run(context(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    body = json.loads(prompt.messages[1]["content"])
    assert prompt.input_tokens == 20
    assert body["inspection_result"] == {
        "section": "inventory",
        "match": "waterskin",
        "offset": 7,
        "matches": 10,
        "rows": [{"name": "Waterskin 7", "entry": 7}],
        "next_offset": 8,
    }
    assert "task_observations" not in body
    assert "inventory" not in body["observations"]


def test_compact_creature_rows_shrink_to_fit_alongside_quest_directions(tmp_path):
    player = PlayerAPI(SimpleNamespace(journal=Journal()))
    player.snapshot = lambda: {
        "journal_id": "live",
        "event_sequence": 1,
        "state_version": 1,
        "character": {"guid": GUID, "level": 4},
    }

    def count(messages):
        task = json.loads(messages[1]["content"]).get("task_observations", {})
        return 10 + 10 * ("quest_directions" in task) + 10 * len(task.get("creatures", []))

    context = PlannerContext(
        player,
        WorkPlanStore(tmp_path / "plan.sqlite"),
        count,
        budget=PlannerBudget(input_tokens=40),
        supplement=lambda _: {
            "quest_directions": {"quest_level": 6, "text": "Follow the road south."},
            "creatures": [["Wolf", 5], ["Kobold", 9], ["Boar", 4], ["Bear", 12]],
        },
        supplement_row_sections=("creatures",),
    )
    prompt = asyncio.run(context(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    body = json.loads(prompt.messages[1]["content"])
    assert prompt.input_tokens == 40
    assert body["observations"]["self"]["level"] == 4
    assert body["task_observations"] == {
        "quest_directions": {"quest_level": 6, "text": "Follow the road south."},
        "creatures": [["Wolf", 5], ["Kobold", 9]],
    }


def test_planner_sees_saved_npc_directions_after_dialog_closes(tmp_path):
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID},
        "dialog": None,
        "travel": {
            "places": [
                {
                    "name": "Inn",
                    "map_id": 0,
                    "position": {"x": 10, "y": 20, "z": 0},
                    "evidence": [
                        {
                            "source": "npc_gossip_poi",
                            "observed_at": 1,
                            "details": {"npc_name": "City Guard", "option_text": "The Inn"},
                        }
                    ],
                },
                {
                    "name": "Street sign",
                    "map_id": 0,
                    "position": {"x": 3, "y": 4},
                    "evidence": [{"source": "world_sign", "observed_at": 2}],
                },
            ],
        },
    }
    builder = PlannerContext(
        player,
        WorkPlanStore(tmp_path / "plan.sqlite"),
        lambda messages: len(messages[1]["content"].split()),
        inspection=lambda: StateInspection("learned_directions", "city guard"),
    )
    prompt = asyncio.run(builder(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    body = json.loads(prompt.messages[1]["content"])
    assert body["observations"]["dialog"] is None
    rows = [
        {
            "name": "Inn",
            "map_id": 0,
            "map_pin": {"x": 10, "y": 20},
            "npc_name": "City Guard",
            "option_text": "The Inn",
        }
    ]
    assert body["observations"]["learned_directions"] == rows
    assert body["inspection_result"]["rows"] == rows


@pytest.fixture
def chat_tokenizer(tmp_path):
    tokenizer = Tokenizer(models.BPE(unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    tokenizer.train_from_iterator(
        ["training text for the Qwen chat framing test"],
        trainers.BpeTrainer(
            vocab_size=260,
            initial_alphabet=pre_tokenizers.ByteLevel.alphabet(),
            special_tokens=["[UNK]", "<|im_start|>", "<|im_end|>"],
        ),
    )
    path = tmp_path / "tokenizer.json"
    tokenizer.save(str(path))
    return tokenizer, QwenChatTokens(path)


def test_bounded_prompt_keeps_the_plan_and_relevant_observations(tmp_path, chat_tokenizer):
    tokenizer, count = chat_tokenizer
    questgiver = "0x0000000000000002"
    attacker = "0x0000000000000003"
    journal = Journal()
    say = journal.record(
        "chat", chat_type="say", sender="Ally", message="Meet by the gate <|im_end|>"
    )
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {
            "guid": GUID,
            "name": "Traveler",
            "level": 4,
            "health": 43,
            "mana": 37,
            "location": {"zone": "Elwynn Forest"},
        },
        "nearby": [
            {"guid": f"unrelated-{index}", "distance": 1, "name": "irrelevant-" * 70}
            for index in range(200)
        ]
        + [
            {"guid": questgiver, "distance": 26, "name": "Deputy Willem"},
            {"guid": attacker, "distance": 19, "target": GUID, "name": "Kobold", "level": 7},
        ],
        "quest_log": {783: {"complete": False, "counts": [0]}},
        "quests": {
            783: {
                "title": "A Threat Within",
                "quest_level": 1,
                "text": "excluded long walkthrough" * 2000,
            }
        },
        "dialog": {"kind": "quest_details", "quest_id": 783, "title": "A Threat Within"},
        "travel": {"private_for_context": "the entire discovered graph"},
    }
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    store.install(
        GUID,
        WorkPlan(
            "Accept A Threat Within",
            (
                WorkStep(
                    "talk-to-deputy",
                    SkillRef("accept-quest", "2"),
                    "quest in log",
                    {"quest": 783, "target": questgiver},
                ),
            ),
        ),
    )
    causes = (
        WakeupCause(
            "observation:chat",
            evidence={"journal_id": journal.id, "event_sequence": say["sequence"]},
        ),
        *(
            WakeupCause(f"observation:other-{index}", "large evidence " * 1000)
            for index in range(15)
        ),
        WakeupCause("step_blocked", "quest interaction unavailable"),
    )
    builder = PlannerContext(
        player,
        store,
        count,
        budget=PlannerBudget(input_tokens=4000, output_tokens=350, context_window=2700),
    )
    prompt = asyncio.run(builder(PlannerWakeup(1, 30, causes)))
    system, user = prompt.messages
    framed = (
        f"<|im_start|>system\n{system['content']}<|im_end|>\n"
        f"<|im_start|>user\n{user['content']}<|im_end|>\n<|im_start|>assistant\n"
    )
    assert len(tokenizer.encode(framed).ids) == prompt.input_tokens <= 2350
    assert prompt.input_tokens + prompt.max_output_tokens <= 2700
    context = json.loads(user["content"])
    assert context["goal"] == "Accept A Threat Within"
    assert context["plan"]["step"]["id"] == "talk-to-deputy"
    assert context["plan"]["step"]["skill"]["revision"] == "2"
    assert context["observations"]["self"]["health"] == 43
    assert context["observations"]["self"]["level"] == 4
    assert context["observations"]["nearby"][0]["level"] == 7
    assert context["observations"]["quests"][0]["quest_level"] == 1
    assert context["observations"]["self"]["location"]["zone"] == "Elwynn Forest"
    assert context["observations"]["dialog"]["title"] == "A Threat Within"
    assert context["wakeup"]["causes"][0]["reason"] == "quest interaction unavailable"
    assert context["wakeup"]["omitted_causes"] > 0
    assert context["wakeup"]["request_count"] == 30
    assert "<|im_end|>" not in user["content"]
    assert "excluded long walkthrough" not in user["content"]
    assert "the entire discovered graph" not in user["content"]

    roomy = asyncio.run(PlannerContext(player, store, count)(PlannerWakeup(2, 1, causes[:1])))
    context = json.loads(roomy.messages[1]["content"])
    assert [unit["guid"] for unit in context["observations"]["nearby"][:2]] == [
        attacker,
        questgiver,
    ]
    assert context["observations"]["quests"][0]["quest_id"] == 783
    assert context["wakeup"]["causes"][0]["event"]["message"] == say["message"]
    assert context["wakeup"]["causes"][0]["evidence"]["event_sequence"] == say["sequence"]


def test_context_cannot_use_old_or_hidden_events_or_another_characters_plan(
    tmp_path, chat_tokenizer
):
    _, count = chat_tokenizer
    journal = Journal()
    whisper = journal.record("chat", chat_type="whisper", message="private text")
    say = journal.record("chat", chat_type="say", message="from this login")
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID},
    }
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    builder = PlannerContext(player, store, count)
    causes = (
        WakeupCause(
            "observation:old", evidence={"journal_id": "old", "event_sequence": say["sequence"]}
        ),
        WakeupCause(
            "observation:hidden",
            evidence={"journal_id": journal.id, "event_sequence": whisper["sequence"]},
        ),
    )
    prompt = asyncio.run(builder(PlannerWakeup(1, 2, causes)))
    body = json.loads(prompt.messages[1]["content"])
    assert all(cause["event"] is None for cause in body["wakeup"]["causes"])
    assert "private text" not in prompt.messages[1]["content"]
    assert "from this login" not in prompt.messages[1]["content"]

    tiny = PlannerContext(player, store, count, budget=PlannerBudget(10, 5, 15))
    with pytest.raises(PlannerContextError, match="required planner context"):
        asyncio.run(tiny(PlannerWakeup(2, 1, causes[:1])))
    store.install(
        "different-owner",
        WorkPlan("Private goal", (WorkStep("one", SkillRef("one", "1"), "check"),)),
    )
    with pytest.raises(PlannerContextError, match="does not match"):
        asyncio.run(builder(PlannerWakeup(3, 1, causes[:1])))


def test_wakeup_passes_completion_cap_and_rejects_an_overbudget_backend():
    from wowswarm.runtime.planner import PlannerPrompt

    async def scenario():
        class Backend:
            async def complete(self, _messages, *, max_tokens=None):
                assert max_tokens == 35
                attempted.set()
                return ModelReply("ignored", usage={"prompt_tokens": 201, "completion_tokens": 10})

        async def on_reply(_wakeup, _reply):
            pytest.fail("an over-budget response must not reach the planner reply handler")

        attempted = asyncio.Event()
        coordinator = PlannerWakeups(
            Backend(),
            lambda _: PlannerPrompt([{"role": "user", "content": "test"}], 185, 200, 35),
            on_reply,
            coalesce_for=0,
        )
        async with coordinator:
            coordinator.request(WakeupCause("step_blocked"))
            await attempted.wait()
        assert coordinator.trace[-1]["kind"] == "planner_failed"
        assert "201 prompt_tokens, budget 200" in coordinator.trace[-1]["reason"]

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_planner_context_includes_the_searched_skill_catalog(tmp_path, chat_tokenizer):
    _, count = chat_tokenizer
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID, "name": "Observer", "level": 1},
        "nearby": [],
        "quests": {},
        "quest_log": {},
        "dialog": None,
        "party": None,
        "equipment": [],
        "inventory": [],
    }
    library = SkillLibrary(tmp_path / "skills.sqlite", {"v1": lambda _: None, "v2": lambda _: None})
    library.save(
        SkillRef("talk", "1"),
        "v1",
        description="Open dialogue with an NPC.",
        input_schema={"target": {"type": "string", "required": True}},
        tags=("social",),
    )
    revised = SkillRef("kick", "2")
    library.save(
        revised,
        "v2",
        description="Kick a remembered melee target.",
        input_schema={"target": {"type": "string", "required": True}},
        expected_effects=("enemy interrupted",),
        tags=("combat", "interrupt"),
    )
    library.record_outcome(revised, "attempt", "success", reason=None, duration_seconds=0.1)
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    store.install(
        GUID,
        WorkPlan(
            "Interrupt a dangerous melee attacker",
            (WorkStep("interrupt", revised, "observe"),),
        ),
    )

    prompt = asyncio.run(
        PlannerContext(
            player,
            store,
            count,
            skills=library,
            skill_limit=2,
            skill_query="melee attack",
        )(PlannerWakeup(1, 1, (WakeupCause("step_ready"),)))
    )
    context = json.loads(prompt.messages[1]["content"])
    cards = context["available_skills"]
    assert [item["name"] for item in cards] == ["kick", "talk"]
    card = cards[0]
    assert card["name"] == "kick"
    assert card["revision"] == "2"
    assert card["description"] == "Kick a remembered melee target."
    assert card["inputs"]["target"]["required"] is True
    assert card["expected_effects"] == ["enemy interrupted"]
    assert card["metrics"]["successes"] == 1


def test_planner_context_hides_internal_step_bindings(tmp_path, chat_tokenizer):
    _, count = chat_tokenizer
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID, "name": "Observer", "level": 1},
        "nearby": [],
        "quests": {},
        "quest_log": {},
    }
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    store.install(
        GUID,
        WorkPlan(
            "Explore",
            (
                WorkStep(
                    "internal-step-id",
                    SkillRef("goto", "3"),
                    "observe",
                    {"target": "Mindless Zombie", "_step": "internal-step-id"},
                ),
            ),
        ),
    )

    prompt = asyncio.run(
        PlannerContext(player, store, count)(PlannerWakeup(1, 1, (WakeupCause("step_ready"),)))
    )
    context = json.loads(prompt.messages[1]["content"])
    assert context["plan"]["step"]["inputs"] == {"target": "Mindless Zombie"}
    assert "_step" not in prompt.messages[1]["content"]


def test_catalog_details_yield_to_quest_observations_under_budget(tmp_path):
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID, "name": "Observer"},
        "nearby": [],
    }
    library = SkillLibrary(tmp_path / "skills.sqlite", {"impl": lambda _: None})
    library.save(SkillRef("travel", "1"), "impl", description="Travel to a discovered destination.")
    library.save(SkillRef("read", "1"), "impl", description="Read the quest details.")
    quest_text = "Return to the quest giver once the server shows the required items."

    def count(messages):
        payload = json.loads(messages[1]["content"])
        cards = payload.get("available_skills", ())
        task = payload.get("task_observations", {})
        return 10 + 5 * len(cards) + 15 * sum("inputs" in card for card in cards) + 20 * len(task)

    builder = PlannerContext(
        player,
        WorkPlanStore(tmp_path / "plan.sqlite"),
        count,
        budget=PlannerBudget(input_tokens=45),
        skills=library,
        supplement=lambda _: {"quest_text": quest_text},
    )
    prompt = asyncio.run(builder(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    payload = json.loads(prompt.messages[1]["content"])
    assert payload["task_observations"]["quest_text"] == quest_text
    assert payload["available_skills"] == [
        {"name": "read", "revision": "1"},
        {"name": "travel", "revision": "1"},
    ]


def test_recent_authored_skill_carries_episode_guidance_under_budget(tmp_path, chat_tokenizer):
    _, count = chat_tokenizer
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    player.snapshot = lambda: {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID, "name": "Observer", "level": 3},
        "nearby": [],
    }
    path = tmp_path / "skills.sqlite"
    library = SkillLibrary(path, {})
    program = {
        "name": "guarded_search",
        "description": "Search for a target while avoiding higher-level hostiles.",
        "input_schema": {
            "target": {"type": "string", "required": True},
            "heading": {"type": "string", "required": True},
        },
        "body": [{"return": {"status": "needs_replan", "reason": "Pack ahead."}}],
    }
    original = library.publish_authored(program)
    guidance = {
        "episode_observation": "The character died after entering a pack of higher-level hostiles.",
        "when_to_use": "While scouting toward visible hostiles above your level.",
        "how_to_use": "Supply the target and intended heading so the skill can look for a detour.",
    }
    reopened = SkillLibrary(path, {})
    assert reopened.card(original).guidance is None

    planner = PlannerContext(
        player,
        WorkPlanStore(tmp_path / "plan.sqlite"),
        count,
        budget=PlannerBudget(input_tokens=1150),
        skills=reopened,
        supplement=lambda _: {"long_game_text": "over budget " * 1000},
    )
    wakeup = PlannerWakeup(1, 1, (WakeupCause("step_ready"),))
    first = json.loads(asyncio.run(planner(wakeup)).messages[1]["content"])
    [legacy_notice] = first["authored_skill_updates"]
    assert legacy_notice["description"] == program["description"]
    assert "episode_observation" not in legacy_notice

    revised = library.publish_authored({**program, "guidance": guidance})
    assert reopened.card(revised).to_dict()["guidance"] == guidance
    prompt = asyncio.run(planner(wakeup))
    payload = json.loads(prompt.messages[1]["content"])
    assert payload["authored_skill_updates"] == [
        {
            "name": revised.name,
            "revision": revised.revision,
            "unverified_guidance": guidance,
            "required_inputs": {"heading": "string", "target": "string"},
        }
    ]
    assert "unverified proposal" in prompt.messages[0]["content"]
    assert original.revision not in prompt.messages[1]["content"]
    assert "long_game_text" not in payload.get("task_observations", {})
    assert prompt.input_tokens <= 1150

    old_quest_revision = library.publish_authored(
        {
            **program,
            "guidance": {
                **guidance,
                "episode_observation": "The character is working on Investigate Echo Ridge.",
            },
        }
    )
    snapshot = player.snapshot()
    snapshot["dialog"] = {
        "kind": "quest_details",
        "quest_id": 21,
        "title": "Investigate Echo Ridge",
    }
    snapshot["quest_log"] = {}
    player.snapshot = lambda: snapshot
    reward_confirmations = []
    quest_planner = PlannerContext(
        player,
        WorkPlanStore(tmp_path / "quest-plan.sqlite"),
        count,
        skills=reopened,
        named_quests=True,
        supplement=lambda _: {"reward_confirmations": reward_confirmations},
    )
    payload = json.loads(asyncio.run(quest_planner(wakeup)).messages[1]["content"])
    assert payload["observations"]["active_quest_log"] == []
    assert not payload.get("authored_skill_updates")
    assert any(
        row["name"] == old_quest_revision.name and row["revision"] == old_quest_revision.revision
        for row in payload["available_skills"]
    )
    snapshot["quest_log"][21] = {}
    payload = json.loads(asyncio.run(quest_planner(wakeup)).messages[1]["content"])
    assert payload["observations"]["active_quest_log"] == ["Investigate Echo Ridge"]
    assert payload["authored_skill_updates"][0]["revision"] == old_quest_revision.revision

    del snapshot["quest_log"][21]
    del snapshot["dialog"]
    reward_confirmations.append({"title": "Investigate Echo Ridge"})
    payload = json.loads(asyncio.run(quest_planner(wakeup)).messages[1]["content"])
    assert not payload.get("authored_skill_updates")


def test_inspection_dialogue_keeps_prior_answers_and_marks_the_snapshot(tmp_path):
    async def scenario():
        player = PlayerAPI(SimpleNamespace(journal=Journal()))
        state = {
            "journal_id": "live",
            "event_sequence": 1,
            "state_version": 1,
            "character": {"guid": GUID},
            "inventory": [{"name": "Cactus Apple", "count": 2}],
            "nearby": [{"name": "Cactus Apple", "guid": "0x123", "distance": 3}],
        }
        player.snapshot = lambda: state
        history = []
        first = StateInspection("inventory", "apple")
        second = StateInspection("nearby", "apple")
        context = PlannerContext(
            player,
            WorkPlanStore(tmp_path / "plan.sqlite"),
            lambda messages: sum(len(item["content"]) for item in messages) // 4,
            inspection=lambda: second,
            inspection_history=lambda: tuple(history),
        )
        history.append(await context.answer_inspection(state, first))
        state["event_sequence"] = 2
        state["inventory"] = [{"name": "Cactus Apple", "count": 3}]
        history.append(await context.answer_inspection(state, second))
        prompt = await context(PlannerWakeup(1, 1, (WakeupCause("test"),)))
        display = json.loads(prompt.messages[1]["content"])
        [prior] = display["inspection_dialogue"]
        assert prior["rows"][0]["count"] == 2
        assert prior["observed_at_sequence"] == 1
        assert display["inspection_result"]["rows"][0]["guid"] == "0x123"

    asyncio.run(scenario())

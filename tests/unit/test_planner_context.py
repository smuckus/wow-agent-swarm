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

GUID = "0x0000000000000001"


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
            {"guid": attacker, "distance": 19, "target": GUID, "name": "Kobold"},
        ],
        "quest_log": {783: {"complete": False, "counts": [0]}},
        "quests": {783: {"title": "A Threat Within", "text": "excluded long walkthrough" * 2000}},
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
    assert context["observations"]["quests"][0]["accepted"] is True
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
    assert "version" not in context["plan"]
    assert "_step" not in prompt.messages[1]["content"]


def test_planner_context_only_exposes_accepted_or_currently_offered_quests(
    tmp_path, chat_tokenizer
):
    _, count = chat_tokenizer
    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    snapshot = {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID, "name": "Observer", "level": 1},
        "nearby": [],
        "party": None,
        "equipment": [],
        "inventory": [
            {
                "guid": "0x4000000000000001",
                "entry": 2855,
                "name": "Putrid Claw",
                "count": 6,
            }
        ],
        "dialog": None,
        "quest_log": {
            404: {"slot": 0, "complete": False, "failed": False, "counts": [6, 0, 0, 0]},
            427: {"slot": 1, "complete": False, "failed": False, "counts": [0, 0, 0, 0]},
        },
        "quests": {
            427: {"title": "At War With The Scarlet Crusade", "objectives": []},
            364: {"title": "Already Turned In", "objectives": []},
            790: {"title": "Offered Quest", "objectives": []},
            404: {
                "title": "A Putrid Task",
                "objectives": [
                    {
                        "creature_id": 0,
                        "kill_count": 0,
                        "required_item_id": 2855,
                        "required_item_count": 7,
                    }
                ],
            },
        },
    }
    player.snapshot = lambda: snapshot
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    store.install(
        GUID,
        WorkPlan(
            "Finish quests and inspect an offer",
            (WorkStep("complete-offer", SkillRef("turn_in", "15"), "observe", {"quest": 790}),),
        ),
    )
    builder = PlannerContext(player, store, count)

    prompt = asyncio.run(builder(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    context = json.loads(prompt.messages[1]["content"])
    assert [quest["quest_id"] for quest in context["observations"]["quests"]] == [404, 427]

    snapshot["dialog"] = {
        "kind": "quest_details",
        "guid": 16,
        "quest_id": 790,
        "title": "Offered Quest",
    }
    prompt = asyncio.run(builder(PlannerWakeup(2, 1, (WakeupCause("step_ready"),))))
    context = json.loads(prompt.messages[1]["content"])
    assert [quest["quest_id"] for quest in context["observations"]["quests"]] == [
        404,
        427,
        790,
    ]
    assert context["observations"]["quests"][-1]["accepted"] is False


def test_planner_context_keeps_task_directions_ahead_of_skill_cards(tmp_path):
    def count_tokens(messages):
        return sum(len(message["content"]) // 4 for message in messages)

    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    snapshot = {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {"guid": GUID, "name": "Observer", "level": 6},
        "nearby": [],
        "party": None,
        "equipment": [],
        "inventory": [
            {
                "guid": "0x4000000000000001",
                "entry": 2855,
                "name": "Putrid Claw",
                "count": 6,
            }
        ],
        "dialog": None,
        "quest_log": {
            404: {"slot": 0, "complete": False, "failed": False, "counts": [6, 0, 0, 0]},
            427: {"slot": 1, "complete": False, "failed": False, "counts": [0, 0, 0, 0]},
        },
        "quests": {
            404: {
                "title": "A Putrid Task",
                "objectives": [
                    {
                        "creature_id": 0,
                        "kill_count": 0,
                        "required_item_id": 2855,
                        "required_item_count": 7,
                    }
                ],
            },
            427: {"title": "At War With The Scarlet Crusade", "objectives": []},
        },
    }
    player.snapshot = lambda: snapshot
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    store.install(
        GUID,
        WorkPlan(
            "Play a mage toward level 20",
            (WorkStep("goto", SkillRef("goto", "1"), "observe", {"target": "Ravaged Corpse"}),),
        ),
    )
    library = SkillLibrary(tmp_path / "skills.sqlite", {"run": lambda _inputs: None})
    for index in range(16):
        library.save(
            SkillRef(f"action-{index:02d}", "1"),
            "run",
            description=(
                f"Catalog action {index} for exploring, fighting, questing, looting, "
                "recovering, and travelling through the world."
            )
            * 2,
            input_schema={"target": {"type": "string", "description": "Target name."}},
            expected_effects=("observable state change",),
            tags=("quest", "movement", "combat"),
        )
    supplement = {
        "character_progress": {"level": 6, "xp": 1070, "next_level_xp": 3600},
        "next_objective": {
            "skill": "goto",
            "inputs": {"target": "Ravaged Corpse"},
            "quest": 404,
            "remaining": 1,
            "item": "Putrid Claw",
        },
        "quests_and_directions": [
            {
                "id": 404,
                "accepted": True,
                "title": "A Putrid Task",
                "objective": "Bring 7 Putrid Claws to Deathguard Dillinger in Brill.",
                "targets": {"speak_with": ["Deathguard Dillinger"]},
            },
            {
                "id": 427,
                "accepted": True,
                "title": "At War With The Scarlet Crusade",
                "objective": "Executor Zygand wants you to kill 10 Scarlet Warriors.",
                "targets": {"speak_with": ["Executor Zygand"]},
            },
        ],
    }
    builder = PlannerContext(
        player,
        store,
        count_tokens,
        budget=PlannerBudget(input_tokens=800, output_tokens=100, context_window=2000),
        supplement=lambda _snapshot: supplement,
        skills=library,
        skill_limit=16,
    )
    prompt = asyncio.run(builder(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))
    context = json.loads(prompt.messages[1]["content"])
    assert [quest["quest_id"] for quest in context["quest_log"]] == [404, 427]
    assert context["quest_log"][0]["counts"] == [6, 0, 0, 0]
    assert [quest["id"] for quest in context["task_observations"]["quests_and_directions"]] == [
        404,
        427,
    ]
    assert 0 < len(context["available_skills"]) < 16


def test_compact_llm_input_preserves_all_active_quests(tmp_path):
    from wowswarm.inference import InferenceStreamBackend

    def count_tokens(messages):
        return sum(len(message["content"]) // 4 for message in messages)

    class Backend:
        async def complete(self, _messages, *, max_tokens=None):
            return ModelReply("{}")

    journal = Journal()
    player = PlayerAPI(SimpleNamespace(journal=journal))
    snapshot = {
        "journal_id": journal.id,
        "event_sequence": journal.sequence,
        "state_version": journal.state_version,
        "character": {
            "guid": GUID,
            "name": "Maelis",
            "class": "mage",
            "level": 6,
            "health": 100,
            "max_health": 137,
            "position": {"x": 2340, "y": 480, "z": 33, "o": 2},
            "location": {"zone": "Tirisfal Glades"},
        },
        "nearby": [],
        "party": None,
        "equipment": [],
        "inventory": [
            {
                "guid": "0x4000000000000001",
                "entry": 2855,
                "name": "Putrid Claw",
                "count": 6,
            }
        ],
        "dialog": None,
        "quest_log": {
            404: {"slot": 0, "complete": False, "failed": False, "counts": [6, 0, 0, 0]},
            427: {"slot": 1, "complete": False, "failed": False, "counts": [0, 0, 0, 0]},
        },
        "quests": {
            404: {
                "title": "A Putrid Task",
                "objective_text": "Bring 7 Putrid Claws to Deathguard Dillinger in Brill.",
                "objectives": [
                    {
                        "creature_id": 0,
                        "kill_count": 0,
                        "required_item_id": 2855,
                        "required_item_count": 7,
                    }
                ],
            },
            427: {
                "title": "At War With The Scarlet Crusade",
                "objective_text": (
                    "Executor Zygand of Brill wants you to kill 10 Scarlet Warriors."
                ),
                "objectives": [{"creature_id": 1535, "kill_count": 10}],
            },
        },
    }
    player.snapshot = lambda: snapshot
    store = WorkPlanStore(tmp_path / "plan.sqlite")
    store.install(
        GUID,
        WorkPlan(
            "Play toward level 20",
            (WorkStep("goto", SkillRef("goto", "15"), "observe", {"target": "Ravaged Corpse"}),),
        ),
    )
    library = SkillLibrary(tmp_path / "skills.sqlite", {"run": lambda _inputs: None})
    for index in range(16):
        library.save(
            SkillRef(f"action-{index:02d}", "1"),
            "run",
            description=(
                f"Catalog action {index} for exploring, fighting, questing, looting, "
                "recovering, and travelling through the world."
            )
            * 2,
            input_schema={"target": {"type": "string", "description": "Target name."}},
            expected_effects=("observable state change",),
            tags=("quest", "movement", "combat"),
        )
    supplement = {
        "character_progress": {"level": 6, "xp": 1070, "next_level_xp": 3600},
        "next_objective": {
            "skill": "goto",
            "inputs": {"target": "Ravaged Corpse"},
            "quest": 404,
            "remaining": 1,
            "item": "Putrid Claw",
        },
        "quests_and_directions": [
            {"id": 404, "accepted": True, "title": "A Putrid Task"},
            {"id": 427, "accepted": True, "title": "At War With The Scarlet Crusade"},
        ],
    }
    prompt = asyncio.run(
        PlannerContext(
            player,
            store,
            count_tokens,
            supplement=lambda _snapshot: supplement,
            skills=library,
            skill_limit=16,
        )(PlannerWakeup(1, 1, (WakeupCause("step_ready"),)))
    )
    stream = InferenceStreamBackend(Backend())
    context = json.loads(prompt.messages[1]["content"])
    assert context["quest_log"][0]["counts"] == [6, 0, 0, 0]
    asyncio.run(stream.complete(prompt.messages, max_tokens=10))
    captured = stream.snapshot()["recent"][0]["input"]
    assert '"quest_id":404' in captured
    assert '"quest_id":427' in captured

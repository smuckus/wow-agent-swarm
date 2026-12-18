import sqlite3

import pytest

from wowswarm.agent.memory import AgentMemory, MemoryUpdate, SkillDraft


def test_memory_persists_goal_strategy_memories_and_episodes(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.ensure_goal("Complete a starting-zone quest")
    memory.save_strategy(
        intent="Talk to the quest giver",
        plan=["Find Deputy Willem", "Ask for work"],
        expectation="A quest offer opens",
        cursor=123.5,
    )
    memory.add_memories(
        [
            MemoryUpdate("semantic", "Deputy Willem gives a starting quest"),
            MemoryUpdate("invalid", "must be ignored"),
            MemoryUpdate("social", "Willem stands near Northshire"),
        ]
    )
    memory.record_episode(
        summary={"say": ["hello"]},
        report={"reason": "finished"},
        policy="async def policy(g):\n    return 1\n",
        policy_fingerprint="fingerprint-1",
        intent="Talk to the quest giver",
    )
    memory.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    assert reopened.goal == "Complete a starting-zone quest"
    assert reopened.turn == 1 and reopened.journal_cursor == 123.5
    assert reopened.strategy == {
        "intent": "Talk to the quest giver",
        "plan": ["Find Deputy Willem", "Ask for work"],
        "expectation": "A quest offer opens",
    }
    assert [item["text"] for item in reopened.recent_memories()] == [
        "Deputy Willem gives a starting quest",
        "Willem stands near Northshire",
    ]
    episode = reopened.recent_episodes()[0]
    assert episode["summary"] == {"say": ["hello"]}
    assert episode["report"] == {"reason": "finished"}
    assert episode["policy"] == "async def policy(g):\n    return 1\n"
    assert episode["policy_fingerprint"] == "fingerprint-1"
    assert episode["intent"] == "Talk to the quest giver"
    reopened.close()


def test_memories_deduplicate_and_cleanup_existing_duplicates(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    first = memory.add_memories(
        [
            MemoryUpdate("semantic", "Killed Young Nightsabers"),
            MemoryUpdate("semantic", "Found Sten Stoutarm"),
        ]
    )
    repeated = memory.add_memories([MemoryUpdate("semantic", "Killed Young Nightsabers")])
    assert repeated == [first[0]]
    assert [item["text"] for item in memory.recent_memories()] == [
        "Found Sten Stoutarm",
        "Killed Young Nightsabers",
    ]
    memory.close()

    db_path = tmp_path / "Kalore" / "memory.sqlite3"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "INSERT INTO memories(created, turn, kind, text) VALUES(1, 1, 'semantic', "
        "'Killed Young Nightsabers')"
    )
    connection.execute(
        "INSERT INTO memories(created, turn, kind, text) VALUES(2, 2, 'semantic', "
        "'Killed Young Nightsabers')"
    )
    connection.commit()
    connection.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    texts = [item["text"] for item in reopened.recent_memories()]
    assert texts.count("Killed Young Nightsabers") == 1
    assert set(texts) == {"Killed Young Nightsabers", "Found Sten Stoutarm"}
    reopened.close()


def test_two_agents_cannot_see_each_others_memory(tmp_path):
    first = AgentMemory(tmp_path, agent_id="First")
    second = AgentMemory(tmp_path, agent_id="Second")
    first.add_memories([MemoryUpdate("semantic", "private fact")])
    first.save_skill(
        SkillDraft(
            "private_skill",
            "Belongs only to the first agent",
            (),
            "async def policy(g):\n    return True\n",
        )
    )
    assert len(first.recent_memories()) == 1
    assert second.recent_memories() == []
    assert second.get_skill("private_skill") is None and second.list_skills() == []
    assert first.path != second.path
    first.close()
    second.close()


def test_memory_persists_a_structured_work_plan_across_turns_and_reopen(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    assert memory.work_plan is None
    memory.save_strategy(
        intent="Travel toward Goldshire",
        plan=["Follow the southern road"],
        expectation="A new settlement appears",
        cursor=10.0,
    )
    plan = {
        "phase": "travel",
        "objective": "Reach Goldshire and start questing",
        "done_when": "Marshal Dughan is observed in Goldshire",
        "steps": [
            {
                "text": "Follow the southern road",
                "done_when": "Goldshire discovered",
                "status": "active",
            },
            {
                "text": "Find Marshal Dughan",
                "done_when": "Marshal Dughan observed",
                "status": "pending",
            },
        ],
        "current_step": 0,
        "fallback": "Return to the last observed quest giver",
        "assumptions": ["Goldshire lies south of the current road"],
    }
    stored = memory.save_work_plan(plan)
    assert stored["updated_turn"] == 1 and stored["updated_at"] > 0
    memory.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    assert reopened.work_plan == stored
    reopened.save_strategy(
        intent="Continue the road",
        plan=["Keep heading south"],
        expectation="Reach the gate",
        cursor=20.0,
    )
    advanced = reopened.save_work_plan({**reopened.work_plan, "current_step": 1})
    assert advanced["updated_turn"] == 2 and advanced["current_step"] == 1
    assert advanced["objective"] == "Reach Goldshire and start questing"
    reopened.close()


def test_long_term_memories_and_reflections_persist_without_duplicates(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.save_strategy(
        intent="Old plan",
        plan=["Keep trying"],
        expectation="Something changes",
        cursor=50.0,
    )
    turn = memory.record_reflection(
        summary="The route loops back to the same field.",
        diagnosis="Movement returns to the same visited area.",
        next_test="Try the unvisited map direction for three bounded steps.",
        context_stats={"episodes": 12},
        model_turns=3,
        strategy={
            "intent": "Search the east road",
            "plan": ["Leave the field", "Follow the east road"],
            "expectation": "A new quest giver appears",
        },
    )
    first = memory.add_long_term_memories(
        [
            MemoryUpdate("semantic", "The north road loops back to the same field"),
            MemoryUpdate("procedural", "Check the east road when the field is empty"),
            MemoryUpdate("invalid", "ignored"),
        ]
    )
    repeated = memory.add_long_term_memories(
        [MemoryUpdate("semantic", "The north road loops back to the same field")]
    )
    memory.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    assert reopened.turn == turn == 2
    assert reopened.journal_cursor == 50.0
    assert reopened.strategy == {
        "intent": "Search the east road",
        "plan": ["Leave the field", "Follow the east road"],
        "expectation": "A new quest giver appears",
    }
    assert len(first) == 2 and repeated == [first[0]]
    assert {item["text"] for item in reopened.long_term_memories()} == {
        "The north road loops back to the same field",
        "Check the east road when the field is empty",
    }
    reflection = reopened.recent_reflections()[0]
    assert reflection["turn"] == 2 and reflection["model_turns"] == 3
    assert reflection["summary"] == "The route loops back to the same field."
    assert reflection["diagnosis"] == "Movement returns to the same visited area."
    assert reflection["next_test"] == "Try the unvisited map direction for three bounded steps."
    assert reflection["strategy"]["intent"] == "Search the east road"
    assert reflection["context_stats"] == {"episodes": 12}
    reopened.close()


def test_memory_migrates_existing_reflections_for_diagnosis_and_next_test(tmp_path):
    directory = tmp_path / "Kalore"
    directory.mkdir()
    connection = sqlite3.connect(directory / "memory.sqlite3")
    connection.executescript(
        """
        CREATE TABLE reflections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created REAL NOT NULL,
            turn INTEGER NOT NULL,
            summary TEXT NOT NULL,
            strategy TEXT NOT NULL,
            context_stats TEXT NOT NULL,
            model_turns INTEGER NOT NULL
        );
        INSERT INTO reflections(created, turn, summary, strategy, context_stats, model_turns)
        VALUES(1, 4, 'old reflection', '{}', '{}', 2);
        """
    )
    connection.commit()
    connection.close()

    memory = AgentMemory(tmp_path, agent_id="Kalore")
    reflection = memory.recent_reflections()[0]

    assert reflection["summary"] == "old reflection"
    assert reflection["diagnosis"] == "" and reflection["next_test"] == ""
    memory.close()


def test_journal_cursor_can_advance_without_replaying_old_observations(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.advance_journal_cursor(100.0)
    memory.advance_journal_cursor(50.0)
    assert memory.journal_cursor == 100.0
    memory.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    assert reopened.journal_cursor == 100.0
    reopened.close()


def test_memory_persists_the_first_observed_position(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    assert memory.initial_position is None
    memory.remember_initial_position({"map": 0, "x": 1.0, "y": 2.0, "z": 3.0})
    memory.remember_initial_position({"map": 0, "x": 99.0, "y": 2.0, "z": 3.0})
    memory.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    assert reopened.initial_position == {"map": 0, "x": 1.0, "y": 2.0, "z": 3.0}
    reopened.close()


def test_late_progress_events_augment_the_latest_episode(tmp_path):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.record_episode(
        summary={},
        report={
            "reason": "finished",
            "progress": {"changed": True, "changes": ["position"], "moved_yards": 3.0},
        },
        policy_fingerprint="move",
    )
    memory.augment_latest_episode_progress(["xp", "quest_log"])
    memory.augment_latest_episode_progress(["xp"])
    memory.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    progress = reopened.recent_episodes()[0]["report"]["progress"]
    assert progress["changed"] is True
    assert progress["changes"] == ["position", "quest_log", "xp"]
    assert progress["moved_yards"] == 3.0
    reopened.close()


def test_memory_migrates_existing_episodes_for_stuck_metadata(tmp_path):
    directory = tmp_path / "Kalore"
    directory.mkdir()
    connection = sqlite3.connect(directory / "memory.sqlite3")
    connection.executescript(
        """
        CREATE TABLE episodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created REAL NOT NULL,
            turn INTEGER NOT NULL,
            summary TEXT NOT NULL,
            report TEXT NOT NULL
        );
        INSERT INTO episodes(created, turn, summary, report)
        VALUES(1, 1, '{}', '{"reason":"finished"}');
        """
    )
    connection.commit()
    connection.close()

    memory = AgentMemory(tmp_path, agent_id="Kalore")
    old = memory.recent_episodes()[0]
    assert old["policy"] == "" and old["policy_fingerprint"] == "" and old["intent"] == ""
    memory.record_episode(
        summary={},
        report={"reason": "finished"},
        policy_fingerprint="new-fingerprint",
        intent="Try a new action",
    )
    assert memory.recent_episodes()[-1]["policy_fingerprint"] == "new-fingerprint"
    assert memory.recent_episodes()[-1]["intent"] == "Try a new action"
    memory.close()


def test_skills_persist_with_source_parameters_and_usage_stats(tmp_path):
    source = (
        "async def policy(g, npc_name):\n"
        "    npc = g.nearest(name=npc_name, radius=150)\n"
        "    return npc is not None\n"
    )
    skill = SkillDraft(
        name="find_npc",
        description="Find a named NPC in this client's observations",
        parameters=("npc_name",),
        source=source,
    )
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    memory.save_skill(skill)
    memory.record_skill_result("find_npc", reason="finished", success=True)
    memory.record_skill_result("find_npc", reason="timeout", success=False)
    memory.close()

    reopened = AgentMemory(tmp_path, agent_id="Kalore")
    loaded = reopened.get_skill("find_npc")
    assert loaded["description"] == skill.description
    assert loaded["parameters"] == ["npc_name"]
    assert loaded["source"] == source
    assert loaded["successes"] == 1 and loaded["failures"] == 1
    assert loaded["last_reason"] == "timeout"
    summary = reopened.list_skills()[0]
    assert "source" not in summary and summary["name"] == "find_npc"
    assert reopened.list_skills(include_source=True)[0]["source"] == source
    reopened.close()


@pytest.mark.parametrize(
    "skill",
    [
        SkillDraft("Bad Name", "description", (), "async def policy(g): pass"),
        SkillDraft("valid_name", "", (), "async def policy(g): pass"),
        SkillDraft("valid_name", "description", ("g",), "async def policy(g): pass"),
        SkillDraft("valid_name", "description", ("x", "x"), "async def policy(g): pass"),
        SkillDraft("valid_name", "description", (), "def policy(g): pass"),
        SkillDraft("valid_name", "description", ("arg",), "async def policy(g): pass"),
        SkillDraft("valid_name", "description", (), "async def policy(g):\n    if True:\n"),
    ],
)
def test_invalid_skills_are_rejected(tmp_path, skill):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    with pytest.raises(ValueError):
        memory.save_skill(skill)
    assert memory.list_skills() == []
    memory.close()

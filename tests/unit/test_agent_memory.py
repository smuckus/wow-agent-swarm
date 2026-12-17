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
    ],
)
def test_invalid_skills_are_rejected(tmp_path, skill):
    memory = AgentMemory(tmp_path, agent_id="Kalore")
    with pytest.raises(ValueError):
        memory.save_skill(skill)
    assert memory.list_skills() == []
    memory.close()

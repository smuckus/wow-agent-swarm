from wowswarm.agent.memory import AgentMemory, MemoryUpdate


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
    assert len(first.recent_memories()) == 1
    assert second.recent_memories() == []
    assert first.path != second.path
    first.close()
    second.close()

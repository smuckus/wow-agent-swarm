import asyncio
import json
from pathlib import Path

import pytest

from wowswarm.client.journal import Journal
from wowswarm.runtime.context import PlannerBudget, PlannerContext, StateInspection
from wowswarm.runtime.lifecycle import agent_lifecycle
from wowswarm.runtime.memory import AgentMemory
from wowswarm.runtime.planner import PlannerWakeup, WakeupCause
from wowswarm.runtime.plans import WorkPlan, WorkPlanStore, WorkStep
from wowswarm.runtime.replay_protocol import SkillRef

OWNER = "0x0000000000000002"
VENDOR = "0xF130000000000031"


def _snapshot():
    return {
        "journal_id": "one",
        "event_sequence": 21,
        "state_version": 4,
        "character": {
            "guid": OWNER,
            "name": "Learner",
            "map_id": 0,
            "location": {"zone": "Elwynn Forest", "subzone": "Goldshire"},
        },
        "nearby": [
            {
                "guid": VENDOR,
                "type": "creature",
                "name": "Tharynn Bouden",
                "npc_flags": 4,
                "position": {"x": 1, "y": 2, "z": 3},
            },
            {
                "guid": "wolf",
                "type": "creature",
                "name": "Forest Wolf",
                "static_faction_reaction": "hostile",
                "level": 5,
            },
        ],
        "quests": {51: {"title": "Learn to Gather", "quest_level": 7}},
    }


def _memory(path: Path) -> AgentMemory:
    return AgentMemory(path / "memory.sqlite", OWNER, path / "episodes", character_name="Learner")


def _event(kind, sequence, **data):
    return {
        "journal_id": "one",
        "kind": kind,
        "sequence": sequence,
        "t": float(sequence),
        "event_source": "SMSG_TEST",
        **data,
    }


def test_world_facts_survive_restart_and_new_vendor_stock_replaces_old_evidence(tmp_path):
    memory = _memory(tmp_path)
    memory.observe_snapshot(_snapshot())
    memory.observe_events(
        [
            _event(
                "identified",
                21,
                guid="herb",
                type="gameobject",
                name="Peacebloom",
                map_id=0,
                position={"x": 4, "y": 5, "z": 6},
            )
        ]
    )
    memory.observe_events(
        [
            _event(
                "vendor_stock",
                22,
                vendor=VENDOR,
                items=[{"name": f"Stock {item}"} for item in range(12)]
                + [{"name": "Empty Vial", "entry": 3371, "price": 5, "available": None}],
            )
        ]
    )
    reopened = _memory(tmp_path)
    total, [stock] = reopened.search("world", "tharynn empty vial")
    assert total == 1
    assert stock["data"]["name"] == "Tharynn Bouden"
    assert stock["data"]["position"] == {"x": 1, "y": 2, "z": 3}
    assert stock["data"]["items"][0]["name"] == "Empty Vial"
    assert stock["data"]["observed_count"] == 13
    assert stock["observed_at"] == 22 and stock["source"]["sequence"] == 22
    assert stock["confidence"] == "observed"
    assert reopened.search("world", "forest wolf")[1][0]["kind"] == "hazard"
    assert reopened.search("world", "learn to gather")[1][0]["data"]["quest_level"] == 7
    assert reopened.search("world", "peacebloom")[1][0]["data"]["position"]["x"] == 4

    reopened.observe_events([_event("vendor_stock", 24, vendor=VENDOR, items=[])])
    reopened.observe_events(
        [
            _event("vendor_stock", 23, vendor=VENDOR, items=[{"name": "Empty Vial"}]),
        ]
    )
    assert reopened.search("world", "empty vial")[0] == 0
    _, [latest] = reopened.search("world", "vendor_stock tharynn")
    assert latest["first_seen"] == 22 and latest["observed_at"] == 24

    with pytest.raises(ValueError, match="different character"):
        AgentMemory(memory.path, "someone-else", memory.episodes)


def test_quest_item_source_requires_an_observed_loot_window_and_matches_exact_item(tmp_path):
    memory = _memory(tmp_path)
    wolf = {"name": "Forest Wolf", "type": "creature", "entry": 12}
    snapshot = _snapshot()
    snapshot["quest_log"] = {51: {"complete": False}}
    snapshot["quests"][51]["objectives"] = [
        {"required_item_id": 100, "required_item_count": 2, "inventory_count": 0},
    ]
    memory.observe_events(
        [
            _event("loot_opened", 22, loot_source=wolf, items=[]),
            {
                **_event("loot_opened", 23, loot_source=wolf, items=[{"item": 1000}]),
                "event_source": "SMSG_LOOT_RESPONSE",
            },
            {
                **_event("loot_opened", 24, loot_source=wolf, items=[{"item": 100}]),
                "event_source": "client",
            },
        ]
    )
    assert not memory.quest_item_sources(snapshot)
    memory.observe_events(
        [
            {
                **_event("loot_opened", 25, loot_source=wolf, items=[{"item": 100}]),
                "event_source": "SMSG_LOOT_RESPONSE",
            },
        ]
    )
    [fact] = _memory(tmp_path).quest_item_sources(snapshot)
    assert fact["item"] == 100 and fact["loot_source"] == wolf
    assert fact["evidence"]["sequence"] == 25
    assert fact["observed_in_loot_window"] is True
    snapshot["quests"][51]["objectives"][0]["item_name"] = "Wolf Tooth"
    memory.observe_snapshot(snapshot)
    [card] = [
        row
        for row in agent_lifecycle(tmp_path)["world_facts"]
        if row["kind"] == "loot_source" and row["name"] == "Wolf Tooth"
    ]
    assert card["detail"] == "Seen in loot from Forest Wolf."
    assert card["source"] == "SMSG_LOOT_RESPONSE" and card["sequence"] == 25
    snapshot["quests"][51]["objectives"][0]["inventory_count"] = 2
    assert not memory.quest_item_sources(snapshot)


def _episode(path: Path, goal: str, observed_at: float, *, owner=OWNER) -> None:
    snapshot = _snapshot()
    snapshot["character"]["guid"] = owner
    path.write_text(
        json.dumps(
            {
                "goal": goal,
                "recorded_at": observed_at,
                "kind": "action_cycle",
                "observations": snapshot,
                "attempts": [{"action": "search", "result": "No path"}],
                "events": [],
            }
        )
    )


def test_episode_recall_prefers_related_history_and_refreshes_later_reflection(tmp_path):
    memory = _memory(tmp_path)
    memory.episodes.mkdir()
    old = memory.episodes / "older.json"
    _episode(old, "Reach Goldshire Innkeeper Farley", 100)
    _episode(memory.episodes / "newer.json", "Find herbs near Darnassus", 200)
    _episode(
        memory.episodes / "foreign.json",
        "Reach Goldshire Innkeeper Farley",
        300,
        owner="somebody-else",
    )
    memory.index_episodes()
    _, [older] = memory.search("episode", "reach goldshire innkeeper farley", automatic=True)
    assert older["key"] == "older.json"
    assert older["data"]["actions"] == [{"action": "search", "result": "No path"}]
    memory.reflections.mkdir()
    (memory.reflections / old.name).write_text(
        json.dumps(
            {
                "reflection": {
                    "observation": "The Innkeeper was out of view.",
                    "strategy": "Read the road sign before searching.",
                },
            }
        )
    )
    reopened = _memory(tmp_path)
    reopened.index_episodes()
    assert reopened.search("episode", "road sign")[1][0]["source"]["episode"] == "older.json"
    assert reopened.search("episode", "")[0] == 2


def test_social_history_backfills_only_owned_journal_and_commitments_are_quoted(tmp_path):
    memory = _memory(tmp_path)
    path = tmp_path / "client.jsonl"
    journal = Journal(path)
    journal.record("entered_world", character="Another", guid="not-owner")
    journal.record("chat", chat_type="say", sender="Eve", message="Other character's conversation")
    journal.record("logged_out")
    journal.record("entered_world", character="Learner", guid=OWNER)
    said = journal.record("said", message="I will meet Mira at the inn.")
    journal.record("chat", chat_type="say", sender="Mira", message="I'll wait by the door.")
    journal.record("chat", chat_type="whisper", sender="Mira", message="Excluded whisper")
    journal.record("party_joined", members=[{"guid": "mira", "name": "Mira"}])
    journal.record("mail_sent", recipient="Mira", subject="Meetup", body="See you at the inn")
    journal.record("mail_list", mails=[{"id": 9, "sender_name": "Mira", "subject": "Re: Meetup"}])
    journal.record("mail_read", mail_id=9, subject="Re: Meetup", body="I arrived")
    memory.import_journal(path)
    key = f"{said['journal_id']}:{said['sequence']}"
    memory.remember_social(key, "commitment")
    memory.remember_social(key, "note", "Rendezvous at the inn door")
    reopened = _memory(tmp_path)
    reopened.import_journal(path)
    journal.record("party_left", reason="left")
    journal.close()
    reopened.import_journal(path)

    assert reopened.search("social", "excluded")[0] == 0
    assert reopened.search("social", "eve")[0] == 0
    assert reopened.search("social", "party_joined mira")[0] == 1
    assert reopened.search("social", "party_left")[0] == 1
    _, [commitment] = reopened.search("social", "commitment mira")
    assert commitment["data"]["message"] == "I will meet Mira at the inn."
    assert commitment["data"]["quoted_at"] == said["t"]
    assert commitment["source"]["sequence"] == said["sequence"]
    assert commitment["confidence"] == "agent_annotation"
    _, [note] = reopened.search("social", "rendezvous")
    assert note["data"]["note"] == "Rendezvous at the inn door"
    _, letters = reopened.search("social", "mira meetup")
    assert len(letters) == 3
    assert all(row["data"]["thread"] == {"peer": "Mira", "subject": "meetup"} for row in letters)
    with pytest.raises(ValueError, match="evidence ID"):
        reopened.remember_social("invented-promise", "commitment")


def test_planner_recalls_a_related_episode_and_can_page_memory(tmp_path):
    memory = _memory(tmp_path)
    memory.episodes.mkdir()
    _episode(memory.episodes / "farley.json", "Find Innkeeper Farley in Goldshire", 100)
    _episode(memory.episodes / "unrelated.json", "Complete a recipe in Darnassus", 200)

    class Player:
        def snapshot(self):
            return _snapshot()

    store = WorkPlanStore(tmp_path / "work.sqlite")
    store.install(
        OWNER,
        WorkPlan(
            "Find Innkeeper Farley",
            (WorkStep("seek", SkillRef("search", "1"), "observe"),),
        ),
    )
    inspection = None
    builder = PlannerContext(
        Player(),
        store,
        lambda messages: sum(len(row["content"]) for row in messages) // 4,
        budget=PlannerBudget(input_tokens=1600),
        memory=memory,
        inspection=lambda: inspection,
    )
    wakeup = PlannerWakeup(1, 1, (WakeupCause("step_ready"),))
    prompt = asyncio.run(builder(wakeup))
    body = json.loads(prompt.messages[1]["content"])
    assert prompt.input_tokens <= 1600
    assert [row["key"] for row in body["recalled_memory"]["episode"]] == ["farley.json"]
    inspection = StateInspection("episode_memory", "", 1)
    body = json.loads(asyncio.run(builder(wakeup)).messages[1]["content"])
    assert body["inspection_result"]["matches"] == 2
    assert [row["key"] for row in body["inspection_result"]["rows"]] == ["farley.json"]


def test_relevant_episode_survives_bulk_observations_after_current_evidence(tmp_path):
    memory = _memory(tmp_path)
    memory.episodes.mkdir()
    memory.reflections.mkdir()
    goal = "Explore the region and gain experience"
    failure = memory.episodes / "broken.json"
    _episode(failure, goal, 100)
    _episode(memory.episodes / "newer.json", goal, 200)
    broken = {"slot_name": "Main Hand", "name": "Cracked Club", "broken": True, "durability": 0}
    episode = json.loads(failure.read_text())
    episode.update(
        kind="death",
        observations_before_action={"equipment": [broken]},
        attempts=[{"action": "fight", "status": "needs_replan", "result": "Lost combat"}],
    )
    failure.write_text(json.dumps(episode))
    reflection = memory.reflections / failure.name
    reflection.write_text(
        json.dumps(
            {
                "reflection": {
                    "observation": "The equipment was broken before combat.",
                    "strategy": "Replace broken equipment before going back into combat.",
                }
            }
        )
    )

    snapshot = _snapshot()
    snapshot["equipment"] = [broken]
    snapshot["inventory"] = [{"name": "Intact Club"}]
    snapshot["character"].update(health=12, in_combat=True)
    snapshot["nearby"][1]["target"] = OWNER

    class Player:
        def snapshot(self):
            return snapshot

    store = WorkPlanStore(tmp_path / "work.sqlite")
    store.install(
        OWNER, WorkPlan(goal, (WorkStep("encounter", SkillRef("fight", "1"), "observe"),))
    )

    def count(messages):
        body = json.loads(messages[1]["content"])
        task = body.get("task_observations", {})
        return (
            10
            + 10 * len(body.get("inspection_result", {}).get("rows", ()))
            + 10 * len(body["observations"].get("equipment_issues", ()))
            + 10 * sum(row.get("target") == OWNER for row in body["observations"].get("nearby", ()))
            + 10 * ("combat_situation" in task)
            + 10 * ("visible_creatures" in task)
            + 10 * ("episode" in body.get("recalled_memory", {}))
        )

    def build(limit):
        builder = PlannerContext(
            Player(),
            store,
            count,
            budget=PlannerBudget(input_tokens=limit),
            memory=memory,
            named_quests=True,
            inspection=lambda: StateInspection("inventory", ""),
            supplement=lambda _: {
                "combat_situation": {"active_attackers": 1},
                "visible_creatures": ["Wolf", "Bear"],
            },
            required_supplement_sections=("combat_situation",),
            priority_supplement_sections=("visible_creatures",),
        )
        return asyncio.run(builder(PlannerWakeup(1, 1, (WakeupCause("step_ready"),))))

    prompt = build(60)
    body = json.loads(prompt.messages[1]["content"])
    [past] = body["recalled_memory"]["episode"]
    assert past["key"] == "broken.json" and past["kind"] == "death"
    assert past["source"] == {"journal_id": "one", "sequence": 21}
    assert past["data"]["actions"][0]["result"] == "Lost combat"
    assert past["unverified_reflection"]["strategy"].startswith("Replace broken")
    assert "unverified proposal" in prompt.messages[0]["content"]

    for payload in (body, json.loads(build(50).messages[1]["content"])):
        assert payload["inspection_result"]["rows"] == [{"name": "Intact Club"}]
        assert payload["observations"]["nearby"][0]["name"] == "Forest Wolf"
        assert payload["observations"]["equipment_issues"] == [broken]
        assert payload["task_observations"] == {"combat_situation": {"active_attackers": 1}}
    assert "episode" not in json.loads(build(50).messages[1]["content"]).get("recalled_memory", {})

    # The player has seen this offer, but the log contains no accepted quest.
    # A new reflection can be applicable to the gear while its quest premise is false.
    pending = reflection.with_suffix(".tmp")
    pending.write_text(
        json.dumps(
            {
                "reflection": {
                    "observation": "The character is doing Learn to Gather.",
                    "strategy": "Replace the broken equipment to keep making quest progress.",
                }
            }
        )
    )
    pending.replace(reflection)
    body = json.loads(build(60).messages[1]["content"])
    [past] = body["recalled_memory"]["episode"]
    assert body["observations"]["active_quest_log"] == []
    assert past["key"] == "broken.json"
    assert "unverified_reflection" not in past

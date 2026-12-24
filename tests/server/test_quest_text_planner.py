"""Let the real planner read a late clue and talk to its named contact."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from wowswarm.client.journal import Journal
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_planner_reads_late_quest_clue_before_talking(
    world,
    query,
    eventually,
    tmp_path,
    monkeypatch,
):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer or os.getenv("WOWSWARM_PHASE2_SCORE") != "1":
        pytest.skip("requires the real planner benchmark settings")
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")
    quest = 123_456
    title = "A Quiet Introduction"
    contact = "Brother Danil"
    clue = f"Your contact is {contact}. Speak with him in person."
    paragraph = (
        "The ledger was copied in the abbey during a quiet winter. Several pages describe "
        "how the clerks organized their records and numbered the letters in each bundle. "
        "These entries refer to old correspondence and have no instructions for visitors. "
    )
    description = paragraph * 3 + clue
    assert description.index(clue) > 420

    def start_near_contact(name):
        eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
        query(
            "characters",
            "UPDATE characters SET position_x=%s, position_y=%s, position_z=%s WHERE name=%s",
            -8902.6,
            -112.72,
            82.03,
            name,
        )

    async def scenario(new_client):
        client = await new_client(race="human", class_="warrior", before_login=start_near_contact)
        player = PlayerAPI(client)
        snapshot = player.snapshot

        # Inject only the quest description at the observation boundary. Movement and the
        # NPC conversation run through the regular skills and the live realm.
        def observe(**kwargs):
            state = snapshot(**kwargs)
            state["quests"][quest] = {
                "title": title,
                "objective_text": "Carry out the final instruction in the letter.",
                "details": description,
                "objectives": [],
            }
            state["quest_log"][quest] = {"complete": False}
            return state

        player.snapshot = observe
        async with asyncio.timeout(10):
            while not (
                unit := next(
                    (row for row in snapshot()["nearby"] if row.get("name") == contact), None
                )
            ):
                await asyncio.sleep(0.1)
        guid = int(unit["guid"], 16)

        def confirmed():
            return next(
                (
                    row
                    for row in player.events(("dialog",))
                    if row["dialog"].get("guid") == guid and row["event_source"].startswith("SMSG_")
                ),
                None,
            )

        state = tmp_path / "agent"
        planner = QuestBaseline(
            player,
            OpenAICompatibleBackend(
                InferenceSettings.from_env(),
                response_schema=lambda: planner.response_schema,
            ),
            QwenChatTokens(Path(tokenizer)),
            state,
            f"Carry out the letter's instruction in {title}.",
            completion_check=lambda: "Server confirmed conversation" if confirmed() else None,
            planner_reply_timeout=180,
        )
        await planner.run(max_decisions=16)
        records = Journal.load(state / "decisions.jsonl")
        prompts = [
            json.loads(row["messages"][-1]["content"])
            for row in records
            if row["kind"] == "planner_input"
        ]
        requests = [
            row
            for row in records
            if row["kind"] == "state_inspection" and row["section"] == "quest_text"
        ]
        assert prompts[0]["task_observations"]["quest_progress"][0]["quest_text_next_offset"]
        assert clue not in json.dumps(prompts[0])
        assert all(not prompt.get("task_observations", {}).get("goal_hint") for prompt in prompts)
        assert requests
        assert any(
            clue in row.get("text", "")
            for prompt in prompts
            for row in prompt.get("inspection_result", {}).get("rows", ())
        )
        assert confirmed() is not None
        assert requests[-1]["t"] < confirmed()["t"]
        assert planner.report()["completed"]

    world(scenario, timeout=480)

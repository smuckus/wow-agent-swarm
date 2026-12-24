"""Verify that a real planner acts on progress evidence for non-quest goals."""

import asyncio
import math
import os

import pytest
from live_gear import prepare_kit

from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI
from wowswarm.runtime.context import StateInspection

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


@pytest.fixture
def tokenizer_path():
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER for real-planner tests")
    return tokenizer


def progress_planner(player, state_dir, goal, completion_check, tokenizer, *, crafting=False):
    baseline = QuestBaseline(
        player,
        OpenAICompatibleBackend(
            InferenceSettings.from_env(),
            response_schema=lambda: baseline.response_schema,
        ),
        QwenChatTokens(tokenizer),
        state_dir,
        goal,
        completion_check=completion_check,
        profession_skills=crafting,
    )
    return baseline


async def inspect_progress(baseline, subject):
    answer = await baseline.planner_context.answer_inspection(
        baseline.player.snapshot(),
        StateInspection("progress_evidence", subject),
    )
    assert answer.matches == 1, answer
    [row] = answer.rows
    return row


def test_planner_crafts_and_verifies_output(
    world,
    db,
    gm,
    eventually,
    saveall,
    tmp_path,
    tokenizer_path,
):
    recipe, potion = 2330, 118
    reagents = (2447, 765, 3371)
    subject = "Minor Healing Potion"

    def prepare(name):
        [character] = eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)
        prepare_kit(
            guid=character["guid"],
            name=name,
            gm=gm,
            db=db,
            eventually=eventually,
            gear=tuple(enumerate(reagents, start=23)),
            spells=(2259, recipe),
            skills=(171,),
            skill_rank=1,
        )

    async def scenario(new_client):
        client = await new_client(class_="mage", before_login=prepare)
        player = PlayerAPI(client)
        assert await client.wait_until(
            lambda: any(
                row["recipe"] == recipe and row["can_craft"] for row in player.snapshot()["recipes"]
            ),
            timeout=10,
        )

        def complete():
            if any(item["entry"] == potion for item in client.carried_inventory) and any(
                event["recipe"] == recipe for event in player.events(("crafted",))
            ):
                return "Craft receipt and potion in carried inventory"

        baseline = progress_planner(
            player,
            tmp_path / "agent",
            f"Craft one {subject}.",
            complete,
            tokenizer_path,
            crafting=True,
        )
        before = await inspect_progress(baseline, subject)
        assert before["needs_verification"] == "Craft output receipt."
        await baseline.run(max_decisions=8)
        after = await inspect_progress(baseline, subject)
        assert "Craft and output receipt observed earlier." in after["confirmed"]
        assert after["needs_verification"] is None
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT item_id FROM character_inventory WHERE guid=%s "
            "AND item_id IN (118,2447,765,3371)",
            client.guid,
            check=lambda rows: rows == [{"item_id": potion}],
            before=saveall,
        )

    world(scenario, timeout=155)


def test_planner_travels_and_verifies_arrival(
    world,
    settings,
    eventually,
    saveall,
    tmp_path,
    tokenizer_path,
):
    subject = "Training Trail Marker"

    async def scenario(new_client):
        client = await new_client()
        player = PlayerAPI(client)
        start = client.position
        navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
        endpoint = await navigator.anearest(client.map_id, (start.x + 28, start.y + 7, start.z))
        assert endpoint is not None
        position = dict(zip("xyz", endpoint, strict=True))
        client.travel_knowledge.observe_place(
            "progress-fixture-marker",
            kind="landmark",
            name=subject,
            map_id=client.map_id,
            position=position,
            source="observed_landmark",
            event="fixture_known_destination",
        )
        assert player.plan_travel(subject)["result"] == "routes"

        def complete():
            if player.plan_travel(subject)["result"] == "arrived":
                return "Arrived at the learned landmark"

        baseline = progress_planner(
            player,
            tmp_path / "agent",
            f"Reach the known travel destination {subject}.",
            complete,
            tokenizer_path,
        )
        before = await inspect_progress(baseline, subject)
        assert before["needs_verification"] == "Arrival."
        await baseline.run(max_decisions=8)
        after = await inspect_progress(baseline, subject)
        assert "Arrival verified on the last travel attempt." in after["confirmed"]
        assert after["needs_verification"] is None
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT position_x,position_y FROM characters WHERE guid=%s",
            client.guid,
            check=lambda rows: (
                bool(rows)
                and math.hypot(
                    rows[0]["position_x"] - position["x"],
                    rows[0]["position_y"] - position["y"],
                )
                <= 10
            ),
            before=saveall,
        )

    world(scenario, timeout=155)

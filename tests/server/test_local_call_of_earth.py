"""End-to-end quest trial. Only setup and verification know the quest identity."""

import asyncio
import os
import time
from pathlib import Path

import pytest
from test_m2_quest_objectives import seed_character
from test_m2_quests import approach_visible_npc
from test_phase3_quest_experience import saved_result

from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.inference.admission import ProcessSocialAdmission
from wowswarm.player import PlayerAPI

pytestmark = [
    pytest.mark.server,
    pytest.mark.long_scenario,
    pytest.mark.skipif(not os.getenv("WOWSWARM_CONSULT_MODEL"), reason="requires local adviser"),
]


def test_local_call_of_earth(world, db, eventually, saveall, tmp_path, monkeypatch):
    monkeypatch.setenv("WOWSWARM_SOCIAL_MODEL", "")
    seconds = int(os.environ.get("WOWSWARM_LOCAL_QUEST_SECONDS", "480"))
    # Give follow-ups time to complete in extended trials.
    if seconds > 900:
        monkeypatch.setattr("wowswarm.evaluation.local_consultation.MAX_AGE", seconds)
    # Allow a cold 27B load while retaining the overall gameplay time limit.
    monkeypatch.setattr("wowswarm.evaluation.local_consultation.INFERENCE_SECONDS", 360)
    gate = ProcessSocialAdmission(
        Path(os.getenv("WOWSWARM_ADMISSION_PATH", tmp_path / ".admission"))
    )

    async def scenario(new_client):
        client = await new_client(
            race="orc",
            class_="shaman",
            before_login=lambda name: seed_character(
                name,
                eventually=eventually,
                db=db,
                level=4,
                map_id=1,
                start=(-627.0, -4202.0, 38.13),
                rewarded=(1516,),
            ),
        )
        player = PlayerAPI(client)
        giver = await approach_visible_npc(player, "Canaga Earthcaller")
        assert (await player.talk_to(giver))["result"] == "opened"
        assert (await player.accept_quest(giver, 1517))["result"] == "accepted"
        assert await client.wait_until(
            lambda: any(i["entry"] == 6635 for i in client.carried_inventory)
        )
        assert (await player.quest_info(1517))["result"] == "read"
        started = time.monotonic()
        print("START", client.character.name, player.snapshot()["quests"][1517], flush=True)

        def rewarded():
            return any(
                e.get("quest_id") == 1517
                and e.get("event_source") == "SMSG_QUESTGIVER_QUEST_COMPLETE"
                for e in player.events(("quest_rewarded",))
            )

        async def trace(step):
            end = step["after"]
            print(
                round(time.monotonic() - started),
                step["action"],
                step["args"],
                step["status"],
                step["result"],
                end.get("location"),
                end.get("position"),
                flush=True,
            )

        runner = QuestBaseline(
            player,
            None,
            None,
            tmp_path / client.character.name,
            "Earn the reward for your active Call of Earth quest.",
            local_planner=LocalQuestPlanner(sustained=True, focus_quest=1517),
            inference_admission=gate,
            telemetry=getattr(client, "_agent_telemetry_session", None),
            survival=True,
            predictive_mode="active",
            hierarchical_search=True,
            observe_step=trace,
            completion_check=lambda: "Rewarded" if rewarded() else None,
        )
        runner.local_planner.adventure.stall_seconds = 10
        try:
            async with asyncio.timeout(seconds):
                await runner.run(max_decisions=None)
        finally:
            discoveries = [e for e in player.events(("area_discovered",)) if e.get("area") == 639]
            uses = [e for e in player.events(("item_use_result",)) if e.get("entry") == 6635]
            saved = await saved_result(eventually, saveall, client.guid, 1517, rewarded=rewarded())
            print("PROOF", discoveries, uses, saved, flush=True)
        assert discoveries
        assert any(e.get("result") in ("started", "launched") for e in uses)
        assert rewarded() and saved["rewarded"] == 1

    world(scenario, timeout=seconds + 80)

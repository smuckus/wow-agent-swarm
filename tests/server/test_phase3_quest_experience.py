"""Pilot fresh versus experienced comparison on a different live delivery quest."""

import asyncio
import hashlib
import json
import math
import os
import subprocess
import time
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import pytest
from test_m2_quests import approach, approach_visible_npc

from wowswarm.client.telemetry import publish
from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_experience import (
    REFLECTION_SCHEMA,
    QuestExperience,
    QuestExperienceBaseline,
    confirmed_reward_step,
    episode_evidence,
    reflect_on_quest,
)
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI
from wowswarm.runtime import AgentTelemetry

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

TRAINING = (783, "A Threat Within")
HELD_OUT = (40, "A Fishy Peril")
HELD_OUT_START = (-9494.32, 72.8264, 56.598)
HELD_OUT_LEVEL = 7
TIME_LIMIT = 210
DECISION_LIMIT = 48


async def saved_result(eventually, saveall, guid, quest, *, rewarded):
    [row] = await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT c.level, c.xp, q.rewarded FROM characters c "
        "LEFT JOIN character_queststatus q ON q.guid=c.guid AND q.quest=%s WHERE c.guid=%s",
        quest,
        guid,
        check=lambda rows: bool(rows) and bool(rows[0]["rewarded"]) == rewarded,
        before=saveall,
    )
    return {**row, "rewarded": int(row["rewarded"] or 0)}


async def scored_arm(
    client,
    settings,
    inference,
    tokenizer,
    state,
    quest,
    eventually,
    saveall,
    *,
    role,
    experience=None,
    lesson=None,
    ready_to_turn_in=False,
    group_quest_evidence=False,
):
    quest_id, title = quest
    player = PlayerAPI(client)
    starting_snapshot = player.snapshot()
    initial = starting_snapshot["character"]
    before = await saved_result(eventually, saveall, client.guid, quest_id, rewarded=False)
    assert before["rewarded"] == 0
    quest_log = starting_snapshot["quest_log"]
    if ready_to_turn_in:
        assert set(quest_log) == {quest_id} and not quest_log[quest_id]["failed"]
        goal = f"Earn the quest reward for {title}."
    else:
        assert not quest_log
        goal = f"Accept {title} and earn its quest reward."

    def complete():
        if quest_id in baseline.rewards:
            return "Received the required quest reward"

    status = "done"
    learning = {"role": role, "quest": title, "status": "running", "lesson": lesson}
    async with AgentTelemetry.session(client, settings.dashboard_url) as telemetry:
        telemetry.set_learning(learning)
        baseline = QuestExperienceBaseline(
            player,
            OpenAICompatibleBackend(inference, response_schema=lambda: baseline.response_schema),
            tokenizer,
            state,
            goal,
            completion_check=complete,
            telemetry=telemetry,
            experience=experience,
            group_quest_evidence=group_quest_evidence,
        )
        started = time.monotonic()
        try:
            async with asyncio.timeout(TIME_LIMIT):
                await baseline.run(max_decisions=DECISION_LIMIT)
        except TimeoutError:
            status = "timeout"
        except RuntimeError as exc:
            if str(exc) not in {
                "planner decision budget exhausted",
                "character death budget exceeded",
            }:
                raise
            status = str(exc)
        elapsed = time.monotonic() - started
        report = baseline.report()
        receipt = next((r for r in report["rewards"] if r["quest"] == quest_id), None)
        after = await saved_result(
            eventually, saveall, client.guid, quest_id, rewarded=bool(receipt)
        )
        telemetry.set_learning(
            {
                **learning,
                "status": "rewarded" if after["rewarded"] else "incomplete",
            }
        )
        if settings.dashboard_url:
            with suppress(OSError, TimeoutError):
                await publish(settings.dashboard_url, telemetry.report(client))
    assert bool(receipt) == bool(after["rewarded"]), (receipt, after)
    assert report["planner"]["calls"] > 0
    prompts = [
        json.loads(row["messages"][-1]["content"])
        for line in baseline.audit_path.read_text().splitlines()
        if (row := json.loads(line))["kind"] == "planner_input"
    ]
    expected = [experience.observations()] if experience else []
    assert prompts and all(
        prompt["task_observations"]["prior_quest_experience"] == expected for prompt in prompts
    )
    if group_quest_evidence:
        evidence = next(
            prompt["task_observations"]["grouped_quest_evidence"]
            for prompt in prompts
            if "grouped_quest_evidence" in prompt["task_observations"]
        )
        assert evidence["active_objectives"]
    await client.close()
    return {
        "status": status,
        "audit": str(baseline.audit_path),
        "starting_quest_log": quest_log,
        "server": after,
        "reward": receipt,
        "elapsed_seconds": round(elapsed, 3),
        "xp_delta": after["xp"] - before["xp"] if before["level"] == after["level"] else None,
        "deaths": report["deaths"],
        "planner": report["planner"],
        "invalid_actions": report["invalid_actions"],
        "before": {
            key: initial[key]
            for key in (
                "map_id",
                "level",
                "class",
                "position",
                "health",
                "max_health",
                "money",
            )
        },
        "starting_spells": sorted(spell["id"] for spell in starting_snapshot["spellbook"]),
        "starting_gear": [
            (item["slot"], item["entry"]) for item in starting_snapshot["equipment"] if item
        ],
    }


def test_held_out_quest_with_and_without_experience(
    world, settings, tmp_path, db, eventually, saveall, monkeypatch
):
    if os.environ.get("WOWSWARM_PHASE3_SCORE") != "1":
        pytest.skip("set WOWSWARM_PHASE3_SCORE=1 to run the real-model comparison")
    tokenizer_path = Path(os.environ["WOWSWARM_BENCHMARK_TOKENIZER"])
    tokenizer = QwenChatTokens(tokenizer_path)
    inference = replace(InferenceSettings.from_env(), temperature=0.0)
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")
    report_path = Path(os.environ.get("WOWSWARM_PHASE3_REPORT", tmp_path / "comparison.json"))
    report = {
        "revision": subprocess.check_output(("git", "rev-parse", "HEAD"), text=True).strip(),
        "tokenizer_sha256": hashlib.sha256(tokenizer_path.read_bytes()).hexdigest(),
        "model": inference.model,
        "temperature": inference.temperature,
        "training_quest": TRAINING,
        "held_out_quest": HELD_OUT,
        "time_limit_seconds": TIME_LIMIT,
        "decision_limit": DECISION_LIMIT,
        "arms": {},
    }

    def prepare(name):
        [character] = eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)
        with db.lock, db("characters").cursor() as cursor:
            cursor.execute(
                "UPDATE characters SET level=%s,position_x=%s,position_y=%s,position_z=%s,"
                "orientation=0 WHERE guid=%s AND online=0",
                (HELD_OUT_LEVEL, *HELD_OUT_START, character["guid"]),
            )
            assert cursor.rowcount == 1

    async def scenario(new_client):
        async def held_out_client():
            client = await new_client(race="human", class_="warrior", before_login=prepare)
            assert await client.wait_until(
                lambda: client.me.describe()["health"] == client.me.describe()["max_health"],
                timeout=35.0,
            )
            assert 6.8 <= client.run_speed <= 7.2
            assert client.me.describe()["level"] == HELD_OUT_LEVEL
            position = client.position
            assert math.dist((position.x, position.y, position.z), HELD_OUT_START) < 0.5
            return client

        # Scripted comparator has a separate character and no shared knowledge.
        client = await held_out_client()
        player = PlayerAPI(client)
        giver = await approach_visible_npc(player, 'Remy "Two Times"')
        assert (await player.talk_to(giver))["result"] == "opened"
        assert (await player.accept_quest(giver, HELD_OUT[0]))["result"] == "accepted"
        recipient = await approach(client, 240)
        assert (await player.complete_quest(recipient, HELD_OUT[0]))["kind"] == "offer_reward"
        assert (await player.choose_reward(recipient, HELD_OUT[0]))["result"] == "rewarded"
        report["scripted_preflight"] = await saved_result(
            eventually, saveall, client.guid, HELD_OUT[0], rewarded=True
        )
        assert report["scripted_preflight"]["rewarded"] == 1
        await client.close()

        training_dir = tmp_path / "training"
        training = await new_client(race="human", class_="warrior")
        report["training"] = await scored_arm(
            training,
            settings,
            inference,
            tokenizer,
            training_dir,
            TRAINING,
            eventually,
            saveall,
            role="training",
        )
        assert report["training"]["server"]["rewarded"] == 1, report["training"]
        evidence = episode_evidence(training_dir / "decisions.jsonl")
        confirmed = confirmed_reward_step(evidence, TRAINING[0])
        memory_path = tmp_path / "experience.json"
        await reflect_on_quest(
            OpenAICompatibleBackend(inference, response_schema=REFLECTION_SCHEMA),
            evidence,
            memory_path,
            quest_id=TRAINING[0],
        )
        memory = QuestExperience.from_reply(
            memory_path.read_text(),
            evidence,
            confirmed_step=confirmed,
        )
        report["confirmed_reward_step"] = confirmed
        report["reflection"] = json.loads(memory_path.read_text())
        report["reflection_evidence"] = [evidence[index - 1] for index in memory.evidence_steps]
        lesson = {
            "when": memory.when,
            "strategy": memory.strategy,
            "source": TRAINING[1],
            "evidence": [
                {
                    "step": index,
                    "summary": (
                        row["rejected"]
                        if "rejected" in row
                        else f"{row['action']} · {row['result']}"
                        + (" · server reward confirmed" if row.get("reward_confirmation") else "")
                    )[:240],
                }
                for index, row in zip(
                    memory.evidence_steps, report["reflection_evidence"], strict=True
                )
            ],
        }

        for label, experience in (("fresh", None), ("experienced", memory)):
            report["arms"][label] = await scored_arm(
                await held_out_client(),
                settings,
                inference,
                tokenizer,
                tmp_path / label,
                HELD_OUT,
                eventually,
                saveall,
                role=label,
                experience=experience,
                lesson=lesson if experience else None,
            )
            write_report(report, report_path)
        fresh, experienced = (report["arms"][label] for label in ("fresh", "experienced"))
        assert fresh["before"] == experienced["before"]
        assert fresh["starting_spells"] == experienced["starting_spells"]
        assert fresh["starting_gear"] == experienced["starting_gear"]
        assert fresh["planner"]["models"] == experienced["planner"]["models"]

    try:
        world(scenario, timeout=3 * TIME_LIMIT + 240)
    finally:
        write_report(report, report_path)

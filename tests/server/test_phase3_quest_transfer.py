"""Paired live quest trials using one previously generated lesson."""

import asyncio
import hashlib
import json
import math
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from test_m2_quests import approach_visible_npc
from test_phase3_quest_experience import (
    DECISION_LIMIT,
    TIME_LIMIT,
    saved_result,
    scored_arm,
)

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_experience import QuestExperience
from wowswarm.inference import InferenceSettings, QwenChatTokens
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

REPETITIONS = 3

# Coordinates and names are for disposable character placement and scripted setup.
QUESTS = (
    pytest.param(
        (4641, "Your Place In The World"), "orc",
        (-606.0, -4251.33, 39.0393), "Kaltunk",
        (-600.132, -4186.19, 41.2663), "Gornek", id="your-place",
    ),
    pytest.param(
        (458, "The Woodland Protector"), "night_elf",
        (10391.0, 763.477, 1320.33), "Melithar Staghelm",
        (10296.9, 870.227, 1335.91), "Tarindrella", id="woodland-protector",
    ),
    pytest.param(
        (363, "Rude Awakening"), "undead",
        (1680.5, 1667.86, 135.855), "Undertaker Mordo",
        (1843.32, 1639.9, 97.8113), "Shadow Priest Sarvis", id="rude-awakening",
    ),
)


def wasted_calls(audit):
    """Count rejected decisions and repeated unchanged results once per planner reply."""
    call = 0
    wasted = {}
    previous = set()
    for line in Path(audit).read_text().splitlines():
        row = json.loads(line)
        kind = row["kind"]
        if kind == "planner":
            call += 1
        elif kind in {"invalid_action", "skill_description_repeated"}:
            wasted[call] = {"kind": kind, "reason": row.get("reason", row.get("skill"))}
        elif kind == "step":
            if row["gameplay_changed"]:
                previous.clear()
            elif row["action"] not in {"wait", "wait_for_transport"}:
                step = {key: row[key] for key in ("action", "args", "result", "position")}
                signature = json.dumps(step, sort_keys=True)
                if signature in previous:
                    wasted[call] = {"kind": "repeated_unchanged_result", **step}
                previous.add(signature)
    assert 0 not in wasted
    return [{"call": call, **outcome} for call, outcome in wasted.items()]


@pytest.mark.parametrize(("quest", "race", "start", "giver", "destination", "recipient"), QUESTS)
@pytest.mark.parametrize("turn_in_only", (False, True), ids=("full-quest", "turn-in-only"))
def test_repeated_quest_transfer(
    quest, race, start, giver, destination, recipient, world, settings, tmp_path, db,
    eventually, saveall, monkeypatch, turn_in_only,
):
    lesson_path = os.environ.get("WOWSWARM_PHASE3_TRANSFER_SOURCE")
    if not lesson_path:
        pytest.skip("set WOWSWARM_PHASE3_TRANSFER_SOURCE to the original comparison report")

    source_bytes = Path(lesson_path).read_bytes()
    source = json.loads(source_bytes)
    # Preserve original step numbers, including any uncited steps. Only the
    # original, checked reflection is eligible for reuse.
    reflection = source["reflection"]
    citations = reflection["evidence_steps"]
    evidence = [{} for _ in range(max(citations))]
    for index, row in zip(citations, source["reflection_evidence"], strict=True):
        evidence[index - 1] = row
    confirmed = source["confirmed_reward_step"]
    assert evidence[confirmed - 1]["reward_confirmation"]["quest_id"] == source["training_quest"][0]
    memory = QuestExperience.from_reply(json.dumps(reflection), evidence, confirmed_step=confirmed)
    lesson = {
        "source": source["training_quest"][1],
        "when": memory.when,
        "strategy": memory.strategy,
        "evidence": [
            {"step": confirmed, "summary": f"{memory.action} · rewarded · server reward confirmed"}
        ],
    }
    tokenizer_path = Path(os.environ["WOWSWARM_BENCHMARK_TOKENIZER"])
    tokenizer_sha = hashlib.sha256(tokenizer_path.read_bytes()).hexdigest()
    assert tokenizer_sha == source["tokenizer_sha256"]
    tokenizer = QwenChatTokens(tokenizer_path)
    inference = replace(InferenceSettings.from_env(), temperature=source["temperature"])
    assert inference.model == source["model"]
    monkeypatch.setenv("WOWSWARM_PHASE2_AUDIT", "1")
    report_dir = Path(os.environ.get("WOWSWARM_PHASE3_TRANSFER_REPORT_DIR", tmp_path))
    report_path = report_dir / (f"{quest[0]}-turn-in.json" if turn_in_only else f"{quest[0]}.json")
    report = {
        "revision": subprocess.check_output(("git", "rev-parse", "HEAD"), text=True).strip(),
        "held_out_quest": quest,
        "race": race,
        "start": destination if turn_in_only else start,
        "turn_in_only": turn_in_only,
        "recipient": recipient,
        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "reflection": reflection,
        "model": inference.model,
        "temperature": inference.temperature,
        "tokenizer_sha256": tokenizer_sha,
        "time_limit_seconds": TIME_LIMIT,
        "decision_limit": DECISION_LIMIT,
        "repetitions": REPETITIONS,
        "pairs": [],
    }

    def prepare(name, position=start):
        [character] = eventually(
            "characters", "SELECT guid FROM characters WHERE name=%s", name
        )
        with db.lock, db("characters").cursor() as cursor:
            cursor.execute(
                "UPDATE characters SET position_x=%s,position_y=%s,position_z=%s,"
                "orientation=0 WHERE guid=%s AND online=0",
                (*position, character["guid"]),
            )
            assert cursor.rowcount == 1

    async def scenario(new_client):
        async def at_start():
            client = await new_client(race=race, class_="warrior", before_login=prepare)
            assert await client.wait_until(
                lambda: client.me.describe()["health"] == client.me.describe()["max_health"],
                timeout=35,
            )
            position = client.position
            assert math.dist((position.x, position.y, position.z), start) < 0.5
            return client

        async def accept_from_giver(client):
            player = PlayerAPI(client)
            npc = await approach_visible_npc(player, giver)
            assert (await player.talk_to(npc))["result"] == "opened"
            assert (await player.accept_quest(npc, quest[0]))["result"] == "accepted"

        async def at_scored_start():
            client = await at_start()
            if not turn_in_only:
                return client, None
            await accept_from_giver(client)
            account, name = client.account, client.character.name
            await client.close()
            await asyncio.to_thread(
                eventually, "characters", "SELECT online FROM characters WHERE name=%s", name,
                check=lambda rows: bool(rows) and rows[0]["online"] == 0,
            )
            client = await new_client(
                name, account=account, reconnect=True,
                before_login=lambda chosen: prepare(chosen, destination),
            )
            player = PlayerAPI(client)

            def nearby_recipient():
                return next((
                    unit for unit in player.snapshot()["nearby"]
                    if unit.get("name") == recipient and unit["distance"] <= 4
                ), None)

            assert await client.wait_until(nearby_recipient)
            target = nearby_recipient()
            npc = int(target["guid"], 16)
            status = await client.quest_status(npc)
            # Delivery quests can offer the reward with the quest-log completion bit unset.
            assert status["marker"] == "yellow_question_mark", status
            target = nearby_recipient()
            assert target and player.snapshot()["dialog"] is None
            return client, {"name": recipient, "distance": target["distance"], **status}

        client = await at_start()
        await accept_from_giver(client)
        player = PlayerAPI(client)
        walk = await player.move_to(*destination)
        assert walk["result"] == "arrived", walk
        npc = await approach_visible_npc(player, recipient)
        assert (await player.complete_quest(npc, quest[0]))["kind"] == "offer_reward"
        assert (await player.choose_reward(npc, quest[0]))["result"] == "rewarded"
        report["scripted_preflight"] = await saved_result(
            eventually, saveall, client.guid, quest[0], rewarded=True
        )
        await client.close()
        write_report(report, report_path)

        # Alternate first arm within quests and reverse the pattern on odd IDs.
        for trial in range(1, REPETITIONS + 1):
            roles = ("fresh", "experienced")
            if (trial + quest[0]) % 2:
                roles = roles[::-1]
            pair = {"trial": trial, "order": roles, "arms": {}}
            report["pairs"].append(pair)
            for role in roles:
                experience = memory if role == "experienced" else None
                state = tmp_path / f"pair-{trial}" / role
                client, readiness = await at_scored_start()
                arm = await scored_arm(
                    client, settings, inference, tokenizer, state, quest,
                    eventually, saveall, role=role, experience=experience,
                    lesson=lesson if experience else None,
                    ready_to_turn_in=turn_in_only,
                )
                if readiness:
                    arm["starting_recipient"] = readiness
                assert arm["planner"]["models"] == source["arms"]["fresh"]["planner"]["models"]
                arm["wasted_calls"] = wasted_calls(arm["audit"])
                arm["wasted_call_count"] = len(arm["wasted_calls"])
                pair["arms"][role] = arm
                write_report(report, report_path)
            fresh, experienced = (pair["arms"][role] for role in ("fresh", "experienced"))
            for key in ("before", "starting_spells", "starting_gear", "starting_quest_log"):
                assert fresh[key] == experienced[key]

    try:
        world(scenario, timeout=2 * REPETITIONS * (TIME_LIMIT + 60) + 120)
    finally:
        write_report(report, report_path)

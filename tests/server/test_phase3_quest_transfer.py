"""Paired live quest trials using one previously generated lesson."""

import asyncio
import hashlib
import json
import math
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from live_gear import prepare_kit
from test_m2_quests import approach_visible_npc
from test_phase3_quest_experience import (
    DECISION_LIMIT,
    TIME_LIMIT,
    saved_result,
    scored_arm,
)

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_experience import (
    REFLECTION_SCHEMA,
    QuestExperience,
    confirmed_recipient_search,
    confirmed_reward_step,
    episode_evidence,
    reflect_on_quest,
)
from wowswarm.evaluation.quest_skills import RADIUS, QuestSkills
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

REPETITIONS = 3
RUDE_AWAKENING = (
    (363, "Rude Awakening"),
    "undead",
    (1680.5, 1667.86, 135.855),
    "Undertaker Mordo",
    (1843.32, 1639.9, 97.8113),
    "Shadow Priest Sarvis",
)
REST_AND_RELAXATION = (
    (2158, "Rest and Relaxation"),
    "human",
    (-9042.56, -45.9817, 88.4193),
    "Falkhaan Isenstrider",
    (-9462.66, 16.1915, 57.0459),
    "Innkeeper Farley",
)
RECIPIENT_WARRIOR_LEVEL = 6
RECIPIENT_WARRIOR_GEAR = (
    (4, 2398),  # Light Chain Armor
    (5, 2399),  # Light Chain Belt
    (6, 2400),  # Light Chain Leggings
    (7, 2401),  # Light Chain Boots
    (8, 2402),  # Light Chain Bracers
    (9, 2403),  # Light Chain Gloves
    (15, 727),  # Notched Shortsword
    (16, 7108),  # Infantry Shield
)
RECIPIENT_WARRIOR_SPELLS = (100, 772, 6343, 6673)  # Charge, Rend, Thunder Clap, Battle Shout

# Coordinates and names are for disposable character placement and scripted setup.
QUESTS = (
    pytest.param(
        (4641, "Your Place In The World"),
        "orc",
        (-606.0, -4251.33, 39.0393),
        "Kaltunk",
        (-600.132, -4186.19, 41.2663),
        "Gornek",
        id="your-place",
    ),
    pytest.param(
        (458, "The Woodland Protector"),
        "night_elf",
        (10391.0, 763.477, 1320.33),
        "Melithar Staghelm",
        (10296.9, 870.227, 1335.91),
        "Tarindrella",
        id="woodland-protector",
    ),
    pytest.param(*RUDE_AWAKENING, id="rude-awakening"),
)


def place_disposable_character(db, eventually, name, position):
    [character] = eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)
    with db.lock, db("characters").cursor() as cursor:
        cursor.execute(
            "UPDATE characters SET position_x=%s,position_y=%s,position_z=%s,"
            "orientation=0 WHERE guid=%s AND online=0",
            (*position, character["guid"]),
        )
        assert cursor.rowcount == 1
    return character["guid"]


async def reconnect_disposable_character(new_client, client, eventually, prepare):
    account, name = client.account, client.character.name
    await client.close()
    await asyncio.to_thread(
        eventually,
        "characters",
        "SELECT online FROM characters WHERE name=%s",
        name,
        check=lambda rows: bool(rows) and rows[0]["online"] == 0,
    )
    return await new_client(name, account=account, reconnect=True, before_login=prepare)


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


def recipient_milestones(audit, recipient):
    decision = 0
    milestones = {"first_visible_prompt": None, "first_approach_call": None}
    for line in Path(audit).read_text().splitlines():
        row = json.loads(line)
        if row["kind"] == "planner_input" and milestones["first_visible_prompt"] is None:
            prompt = json.loads(row["messages"][-1]["content"])
            visible = prompt["task_observations"].get(
                "visible_creatures_name_distance_state_lootable_level", ()
            )
            if any(unit[0] == recipient for unit in visible):
                milestones["first_visible_prompt"] = decision + 1
        elif row["kind"] == "planner":
            decision += 1
        elif (
            row["kind"] == "step"
            and milestones["first_approach_call"] is None
            and row["result"] == f"within 4 yards of {recipient}"
        ):
            milestones.update(first_approach_call=decision, approach_action=row["action"])
    return milestones


@pytest.mark.parametrize(("quest", "race", "start", "giver", "destination", "recipient"), QUESTS)
@pytest.mark.parametrize("turn_in_only", (False, True), ids=("full-quest", "turn-in-only"))
def test_repeated_quest_transfer(
    quest,
    race,
    start,
    giver,
    destination,
    recipient,
    world,
    settings,
    tmp_path,
    db,
    eventually,
    saveall,
    monkeypatch,
    turn_in_only,
):
    run_transfer(
        quest,
        race,
        start,
        giver,
        destination,
        recipient,
        world,
        settings,
        tmp_path,
        db,
        eventually,
        saveall,
        monkeypatch,
        turn_in_only=turn_in_only,
    )


def test_find_held_out_recipient(
    world,
    settings,
    tmp_path,
    db,
    eventually,
    saveall,
    gm,
    monkeypatch,
):
    repetitions = int(os.environ.get("WOWSWARM_PHASE3_RECIPIENT_PAIRS", REPETITIONS))
    assert repetitions > 0
    run_transfer(
        *REST_AND_RELAXATION,
        world,
        settings,
        tmp_path,
        db,
        eventually,
        saveall,
        monkeypatch,
        find_recipient=True,
        repetitions=repetitions,
        gm=gm,
    )


@pytest.mark.parametrize(
    ("quest", "race", "start", "giver", "destination", "recipient", "reward_choice"),
    (
        pytest.param(*RUDE_AWAKENING, "?", id="rude-awakening"),
        pytest.param(*REST_AND_RELAXATION, "1", id="rest-and-relaxation"),
    ),
)
def test_reward_preview_without_recipient_marker(
    quest,
    race,
    start,
    giver,
    destination,
    recipient,
    reward_choice,
    world,
    db,
    eventually,
    saveall,
):
    async def scenario(new_client):
        client = await new_client(
            race=race,
            class_="warrior",
            before_login=lambda name: place_disposable_character(db, eventually, name, start),
        )
        player = PlayerAPI(client)
        npc = await approach_visible_npc(player, giver)
        assert (await player.talk_to(npc))["result"] == "opened"
        assert (await player.accept_quest(npc, quest[0]))["result"] == "accepted"
        assert (await player.quest_status(npc))["status"] == "none"
        assert (await player.complete_quest(npc, quest[0]))["kind"] == "offer_reward"

        async def action(name, *args):
            return await getattr(player, name)(*args)

        ctx = SimpleNamespace(
            inputs={"target": giver, "quest": quest[0]},
            snapshot=player.snapshot,
            action=action,
        )
        skills = QuestSkills({})
        wrong = await skills.turn_in(ctx)
        assert wrong.status == "needs_replan" and "server reports no reward marker" in wrong.reason
        before = await saved_result(eventually, saveall, client.guid, quest[0], rewarded=False)
        assert before["rewarded"] == 0

        # Isolate the two reward interactions from incidental combat on the road.
        client = await reconnect_disposable_character(
            new_client,
            client,
            eventually,
            lambda name: place_disposable_character(db, eventually, name, destination),
        )
        player = PlayerAPI(client)
        npc = await approach_visible_npc(player, recipient)
        assert (await player.quest_status(npc))["marker"] == "yellow_question_mark"
        ctx.inputs.update(target=recipient, choice=reward_choice)
        ctx.snapshot = player.snapshot
        result = await skills.turn_in(ctx)
        assert result.status == "done" and result.reason == "rewarded"
        after = await saved_result(eventually, saveall, client.guid, quest[0], rewarded=True)
        assert after["rewarded"] == 1

    world(scenario, timeout=150)


def run_transfer(
    quest,
    race,
    start,
    giver,
    destination,
    recipient,
    world,
    settings,
    tmp_path,
    db,
    eventually,
    saveall,
    monkeypatch,
    *,
    turn_in_only=False,
    find_recipient=False,
    repetitions=REPETITIONS,
    gm=None,
):
    source_var = (
        "WOWSWARM_PHASE3_RECIPIENT_SOURCE" if find_recipient else "WOWSWARM_PHASE3_TRANSFER_SOURCE"
    )
    lesson_path = os.environ.get(source_var)
    if not lesson_path:
        pytest.skip(f"set {source_var} to the original comparison report")

    source_bytes = Path(lesson_path).read_bytes()
    source = json.loads(source_bytes)
    tokenizer_path = Path(os.environ["WOWSWARM_BENCHMARK_TOKENIZER"])
    tokenizer_sha = hashlib.sha256(tokenizer_path.read_bytes()).hexdigest()
    assert tokenizer_sha == source["tokenizer_sha256"]
    tokenizer = QwenChatTokens(tokenizer_path)
    inference = replace(InferenceSettings.from_env(), temperature=source["temperature"])
    model_override = os.environ.get("WOWSWARM_PHASE3_RECIPIENT_MODEL") if find_recipient else None
    group_quest_evidence = (
        find_recipient and os.environ.get("WOWSWARM_PHASE3_GROUP_QUEST_EVIDENCE") == "1"
    )
    if model_override:
        assert os.environ.get("WOWSWARM_PHASE3_RECIPIENT_LESSON"), "reuse the saved lesson"
        inference = replace(inference, model=model_override)
    else:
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
        "find_recipient": find_recipient,
        "recipient": recipient,
        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "model": inference.model,
        "lesson_source_model": source["model"],
        "grouped_quest_evidence": group_quest_evidence,
        "temperature": inference.temperature,
        "tokenizer_sha256": tokenizer_sha,
        "time_limit_seconds": TIME_LIMIT,
        "decision_limit": DECISION_LIMIT,
        "repetitions": repetitions,
        "pairs": [],
    }

    if find_recipient:
        report["starting_kit"] = {
            "level": RECIPIENT_WARRIOR_LEVEL,
            "equipment": RECIPIENT_WARRIOR_GEAR,
            "trained_spells": RECIPIENT_WARRIOR_SPELLS,
        }

    def prepare(name, position=start, *, first_login=False):
        guid = place_disposable_character(db, eventually, name, position)
        if find_recipient and first_login:
            with db.lock, db("characters").cursor() as cursor:
                cursor.execute(
                    "UPDATE characters SET level=%s, health=65535 WHERE guid=%s AND online=0",
                    (RECIPIENT_WARRIOR_LEVEL, guid),
                )
                assert cursor.rowcount == 1
            prepare_kit(
                guid=guid,
                name=name,
                gm=gm,
                db=db,
                eventually=eventually,
                gear=RECIPIENT_WARRIOR_GEAR,
                spells=RECIPIENT_WARRIOR_SPELLS,
                skills=(43, 95),
                skill_rank=5 * RECIPIENT_WARRIOR_LEVEL,
            )

    async def scenario(new_client):
        async def at_start():
            client = await new_client(
                race=race,
                class_="warrior",
                before_login=lambda name: prepare(name, first_login=True),
            )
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
            if not (turn_in_only or find_recipient):
                return client, None
            await accept_from_giver(client)
            client = await reconnect_disposable_character(
                new_client,
                client,
                eventually,
                lambda chosen: prepare(chosen, destination if turn_in_only else start),
            )
            player = PlayerAPI(client)
            if find_recipient:
                assert (await player.quest_info(quest[0]))["result"] == "read"
                assert await client.wait_until(
                    lambda: any(unit.get("name") == giver for unit in player.snapshot()["nearby"])
                )
                snapshot = player.snapshot(radius=RADIUS)
                character = snapshot["character"]
                assert character["level"] == RECIPIENT_WARRIOR_LEVEL
                assert character["health"] == character["max_health"]
                assert set(RECIPIENT_WARRIOR_GEAR) <= {
                    (item["slot"], item["entry"]) for item in snapshot["equipment"] if item
                }
                assert set(RECIPIENT_WARRIOR_SPELLS) <= {
                    spell["id"] for spell in snapshot["spellbook"]
                }
                assert snapshot["dialog"] is None
                assert not any(unit.get("name") == recipient for unit in snapshot["nearby"])
                return client, {"visible": False}

            def nearby_recipient():
                return next(
                    (
                        unit
                        for unit in player.snapshot()["nearby"]
                        if unit.get("name") == recipient and unit["distance"] <= 4
                    ),
                    None,
                )

            assert await client.wait_until(nearby_recipient)
            target = nearby_recipient()
            npc = int(target["guid"], 16)
            status = await client.quest_status(npc)
            # Delivery quests can offer the reward with the quest-log completion bit unset.
            assert status["marker"] == "yellow_question_mark", status
            target = nearby_recipient()
            assert target and player.snapshot()["dialog"] is None
            return client, {"name": recipient, "distance": target["distance"], **status}

        write_report(report, report_path)
        if find_recipient:
            training_quest = source["held_out_quest"]
            assert training_quest == [363, "Rude Awakening"]
            [training] = [
                pair["arms"]["fresh"]
                for pair in source["pairs"]
                if pair["arms"]["fresh"]["server"]["rewarded"] == 1
            ]
            audit = Path(training["audit"])
            evidence = episode_evidence(audit)
            confirmed = confirmed_reward_step(evidence, training_quest[0])
            search = confirmed_recipient_search(evidence, confirmed)
            quest_text = next(
                item
                for line in audit.read_text().splitlines()
                if (row := json.loads(line))["kind"] == "planner_input"
                for item in json.loads(row["messages"][-1]["content"])["task_observations"].get(
                    "quests_and_directions", ()
                )
                if item["id"] == training_quest[0] and item.get("accepted")
            )
            save_to = report_dir / "recipient-lesson.json"
            search_schema = {
                **REFLECTION_SCHEMA,
                "properties": {
                    **REFLECTION_SCHEMA["properties"],
                    "evidence_steps": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 2,
                        "items": {"type": "integer", "enum": [search, confirmed]},
                    },
                },
            }
            if saved_lesson := os.environ.get("WOWSWARM_PHASE3_RECIPIENT_LESSON"):
                content = Path(saved_lesson).read_text()
                memory = QuestExperience.from_reply(
                    content,
                    evidence,
                    confirmed_step=confirmed,
                    search_step=search,
                )
                save_to.write_text(content)
            else:
                memory = await reflect_on_quest(
                    OpenAICompatibleBackend(inference, response_schema=search_schema),
                    evidence,
                    save_to,
                    quest_id=training_quest[0],
                    recipient_context={key: quest_text[key] for key in ("objective", "details")},
                )
            reflection = json.loads(save_to.read_text())
            planner_models = training["planner"]["models"]
            report.update(training_audit=str(audit), recipient_search_step=search)
        else:
            training_quest = source["training_quest"]
            reflection = source["reflection"]
            citations = reflection["evidence_steps"]
            # Keep the original citation numbers, including any uncited steps.
            evidence = [{} for _ in range(max(citations))]
            for index, row in zip(citations, source["reflection_evidence"], strict=True):
                evidence[index - 1] = row
            confirmed = confirmed_reward_step(evidence, training_quest[0])
            memory = QuestExperience.from_reply(
                json.dumps(reflection),
                evidence,
                confirmed_step=confirmed,
            )
            planner_models = source["arms"]["fresh"]["planner"]["models"]
        cited_evidence = [evidence[index - 1] for index in memory.evidence_steps]
        report.update(
            training_quest=training_quest,
            reflection=reflection,
            reflection_evidence=cited_evidence,
            confirmed_reward_step=confirmed,
        )
        lesson = {
            "source": training_quest[1],
            "when": memory.when,
            "strategy": memory.strategy,
            "evidence": [
                {
                    "step": index,
                    "summary": (
                        row["rejected"]
                        if "rejected" in row
                        else f"{row['action']} · {row['result']}"
                        + (" · server reward confirmed" if index == confirmed else "")
                    )[:240],
                }
                for index, row in zip(memory.evidence_steps, cited_evidence, strict=True)
            ],
        }
        write_report(report, report_path)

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
        for trial in range(1, repetitions + 1):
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
                    client,
                    settings,
                    inference,
                    tokenizer,
                    state,
                    quest,
                    eventually,
                    saveall,
                    role=role,
                    experience=experience,
                    lesson=lesson if experience else None,
                    ready_to_turn_in=turn_in_only or find_recipient,
                    group_quest_evidence=group_quest_evidence,
                )
                if readiness:
                    arm["starting_recipient"] = readiness
                if find_recipient:
                    arm["recipient_milestones"] = recipient_milestones(arm["audit"], recipient)
                    assert arm["recipient_milestones"]["first_visible_prompt"] != 1
                assert arm["planner"]["models"] == (
                    [model_override] if model_override else planner_models
                )
                arm["wasted_calls"] = wasted_calls(arm["audit"])
                arm["wasted_call_count"] = len(arm["wasted_calls"])
                pair["arms"][role] = arm
                write_report(report, report_path)
            fresh, experienced = (pair["arms"][role] for role in ("fresh", "experienced"))
            for key in ("before", "starting_spells", "starting_gear", "starting_quest_log"):
                assert fresh[key] == experienced[key]

    try:
        world(scenario, timeout=2 * repetitions * (TIME_LIMIT + 60) + 120)
    finally:
        write_report(report, report_path)

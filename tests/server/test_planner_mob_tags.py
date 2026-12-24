"""Live text-planner check for exact targeting and a stale reply."""

import json
import os
from pathlib import Path

import pytest

from wowswarm.evaluation import write_report
from wowswarm.evaluation.quest_baseline import QuestBaseline, decision
from wowswarm.inference import InferenceSettings, OpenAICompatibleBackend, QwenChatTokens
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]


def test_real_planner_targets_one_of_two_same_named_creatures(world, query, db, tmp_path):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if not tokenizer:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER to use the real planner")

    async def scenario(new_client):
        spawn = query(
            "mangos",
            """
            SELECT a.position_x AS x, a.position_y AS y, a.position_z AS z
            FROM creature a JOIN creature b ON a.id = b.id AND a.guid <> b.guid
            WHERE a.id = 6 AND a.map = 0 AND b.map = 0
                AND ABS(a.position_z - b.position_z) < 4
                AND POW(a.position_x - b.position_x, 2) + POW(a.position_y - b.position_y, 2)
                    BETWEEN 225 AND 484
            ORDER BY a.guid LIMIT 1
            """,
        )[0]

        def prepare(name):
            with db("characters").cursor() as cursor:
                cursor.execute("UPDATE characters SET level=8 WHERE name=%s", (name,))

        client = await new_client(before_login=prepare)
        movement = await client.move_to(**spawn)
        assert movement["result"] == "arrived", movement
        player = PlayerAPI(client)
        model = OpenAICompatibleBackend(
            InferenceSettings.from_env(), response_schema=lambda: baseline.response_schema
        )
        proof = {}

        def vermin():
            return {
                row["guid"]: row
                for row in player.snapshot(radius=70)["nearby"]
                if row.get("alive") and (row.get("name") or "").casefold() == "kobold vermin"
            }

        assert await client.wait_until(lambda: len(vermin()) >= 2, timeout=15)

        class ReplayAfterKill:
            async def complete(self, messages, *, max_tokens=None):
                if proof:
                    assert await client.wait_until(
                        lambda: proof["selected_guid"] not in vermin(), timeout=35
                    ), proof
                    live = vermin()
                    assert proof["selected_guid"] not in live, live
                    assert set(proof["other_guids"]) & live.keys(), live
                    proof["other_guids_alive_at_replay"] = sorted(
                        set(proof["other_guids"]) & live.keys()
                    )
                    return proof["reply"]

                prompt = json.loads(messages[-1]["content"])
                options = [
                    row
                    for row in prompt["task_observations"]["mob_targets"]
                    if row["name"].casefold() == "kobold vermin"
                ]
                assert len(options) >= 2, options
                reply = await model.complete(messages, max_tokens=max_tokens)
                plan = decision(reply.content)
                assert plan.skill and plan.skill.name in {"fight", "engage"}, reply.content
                selected_tag = plan.inputs.get("target")
                offered = {
                    row["tag"]: baseline.mob_labels.resolve(row["tag"], player.snapshot(radius=70))
                    for row in options
                }
                assert selected_tag in offered and offered[selected_tag], (reply.content, options)
                guid = offered[selected_tag]
                proof.update(
                    reply=reply,
                    selected_tag=selected_tag,
                    selected_guid=guid,
                    other_guids=[other for other in offered.values() if other != guid],
                    offered=options,
                )
                return reply

        baseline = QuestBaseline(
            player,
            ReplayAfterKill(),
            QwenChatTokens(tokenizer),
            tmp_path / "agent",
            "Defeat one nearby Kobold Vermin. Use the fight skill with the exact tag "
            "of the closest one.",
            dreaming=False,
        )
        with pytest.raises(RuntimeError, match="^planner decision budget exhausted$"):
            await baseline.run(max_decisions=2)

        trace = [json.loads(row) for row in baseline.audit_path.read_text().splitlines()]
        resolutions = [row for row in trace if row["kind"] == "mob_tag_resolution"]
        assert [(row["tag"], row["guid"]) for row in resolutions] == [
            (proof["selected_tag"], proof["selected_guid"]),
            (proof["selected_tag"], None),
        ], trace
        attacks = [
            row["target"]
            for row in client.journal.query(["attack_started"])
            if row["attacker"] == player.snapshot()["character"]["guid"]
        ]
        assert attacks and set(attacks) == {proof["selected_guid"]}, attacks
        steps = [row for row in trace if row["kind"] == "step"]
        assert len(steps) == 1 and steps[0]["args"]["target"] == proof["selected_guid"], steps
        assert any("is stale or unknown" in row.get("reason", "") for row in trace), trace
        report = {
            **{key: value for key, value in proof.items() if key != "reply"},
            "model": proof["reply"].model,
            "model_reply": json.loads(proof["reply"].content),
            "server_attack_targets": attacks,
            "stale_tag_rejected": True,
        }
        report_path = Path(os.environ.get("WOWSWARM_BENCHMARK_REPORT", tmp_path / "proof.json"))
        write_report(report, report_path)
        print(json.dumps(report))

    world(scenario, timeout=120)

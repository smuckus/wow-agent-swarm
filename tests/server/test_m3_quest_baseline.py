"""Real-model Sarkoth baseline with server verification and a forced process restart."""

import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path

import pytest

from wowswarm.evaluation import write_report
from wowswarm.player import PlayerAPI
from wowswarm.runtime import WorkPlanStore

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]
GOAL = (
    "Earn both quest rewards in Hana'zua's Sarkoth chain. Bring Sarkoth's claw to "
    "Hana'zua for the first reward, then deliver her report to Gornek and choose a "
    "reward for the second."
)


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


async def _communicate(worker, *, timeout):
    try:
        return await asyncio.wait_for(worker.communicate(), timeout)
    finally:
        if worker.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                worker.kill()
            await worker.communicate()


def test_sarkoth_quest_chain_with_real_model_and_restart(world, tmp_path, db, eventually, saveall):
    tokenizer = os.environ.get("WOWSWARM_BENCHMARK_TOKENIZER")
    if tokenizer is None:
        pytest.skip("set WOWSWARM_BENCHMARK_TOKENIZER to the serving model's tokenizer.json")
    assert Path(tokenizer).is_file(), tokenizer
    time_budget = os.environ.get("WOWSWARM_PHASE2_TIME_BUDGET_SECONDS") or os.environ.get(
        "WOWSWARM_SARKOTH_TIME_BUDGET_SECONDS"
    )
    death_budget = os.environ.get("WOWSWARM_PHASE2_DEATH_BUDGET") or os.environ.get(
        "WOWSWARM_SARKOTH_DEATH_BUDGET"
    )
    report_path = Path(
        os.environ.get("WOWSWARM_BENCHMARK_REPORT", tmp_path / "sarkoth-baseline.json")
    )

    async def scenario(new_client):
        def prepare(name):
            eventually("characters", "SELECT guid FROM characters WHERE name = %s", name)
            # Match the Phase 1 comparator: only the benchmark level and start position are preset.
            with db("characters").cursor() as cursor:
                cursor.execute(
                    "UPDATE characters SET level = 6, position_x = %s, position_y = %s, "
                    "position_z = %s, orientation = 0 WHERE name = %s",
                    (-398.0, -4114.0, 50.29, name),
                )

        client = await new_client(race="orc", class_="rogue", before_login=prepare)
        player = PlayerAPI(client)
        account = client.account
        character = client.character.name
        assert not ({790, 804} & player.snapshot()["quest_log"].keys())
        await client.close()
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT online FROM characters WHERE name = %s",
            character,
            check=lambda rows: bool(rows) and rows[0]["online"] == 0,
            before=saveall,
        )

        state_dir = tmp_path / "agent"
        journal_path = state_dir / "client.jsonl"
        env = os.environ.copy()
        env["WOWSWARM_EVAL_PASSWORD"] = "testpass"
        env["WOWSWARM_BENCHMARK_TOKENIZER"] = tokenizer
        env.setdefault("WOWSWARM_MODEL_TEMPERATURE", "0")
        command = [
            sys.executable,
            "-m",
            "wowswarm.evaluation.quest_baseline",
            "--account",
            account,
            "--character",
            character,
            "--state-dir",
            str(state_dir),
            "--journal",
            str(journal_path),
            "--goal",
            GOAL,
            "--goal-hint",
            "The claw comes from Sarkoth's corpse. When he is alive, fight with a ready class "
            "ability from the spellbook. Gornek is in the Den, roughly 220 yards SSE of "
            "Hana'zua. The walkable approach starts SE and leads down into the Den.",
            "--tokenizer",
            tokenizer,
            "--max-decisions",
            "64",
            "--required-rewards",
            "2",
        ]

        first = await asyncio.create_subprocess_exec(
            *command,
            "--interrupt-after-accept",
            cwd=Path.cwd(),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(first, timeout=360)
        assert first.returncode == 75, (
            f"restart was not injected (status {first.returncode}): "
            f"{stdout.decode()[-2000:]} {stderr.decode()[-2000:]}"
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT online FROM characters WHERE name = %s",
            character,
            check=lambda rows: bool(rows) and rows[0]["online"] == 0,
            before=saveall,
        )
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT status, rewarded FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid WHERE c.name = %s AND qs.quest = 790",
            character,
            check=lambda rows: (
                len(rows) == 1 and rows[0]["status"] != 0 and rows[0]["rewarded"] == 0
            ),
            before=saveall,
        )
        pending = WorkPlanStore(state_dir / "work.sqlite").load()
        assert pending is not None and pending.outcome_unknown
        assert pending.current_step is not None and pending.current_step.skill.name == "accept"

        second = await asyncio.create_subprocess_exec(
            *command,
            cwd=Path.cwd(),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(second, timeout=480)
        assert second.returncode == 0, (
            f"resumed agent failed (status {second.returncode}): "
            f"{stdout.decode()[-2000:]} {stderr.decode()[-2000:]}"
        )

        report = json.loads((state_dir / "report.json").read_text())
        assert report["completed"] is True
        assert report["runs"] == 2
        assert report["planner"]["calls"] > 0
        assert report["rewards"], report
        assert len(report["recoveries"]) == 1
        recovery = report["recoveries"][0]
        assert recovery["step"].endswith("-accept")
        assert recovery["before_unknown"] is True
        assert recovery["after_unknown"] is False
        assert recovery["evidence"] == "fresh quest log confirms acceptance"
        assert recovery["old_journal"] and recovery["journal"]
        assert recovery["old_journal"] != recovery["journal"]
        audits = _jsonl(state_dir / "decisions.jsonl")
        injected = [record for record in audits if record["kind"] == "restart_injected"]
        assert len(injected) == 1 and injected[0]["quest"] == 790
        assert injected[0]["journal"] == recovery["old_journal"]

        if time_budget is not None:
            assert report["elapsed_seconds"] <= float(time_budget), report
        if death_budget is not None:
            assert report["deaths"] <= int(death_budget), report

        rows = await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT qs.quest, qs.rewarded, c.xp FROM character_queststatus qs "
            "JOIN characters c ON c.guid = qs.guid "
            "WHERE c.name = %s AND qs.quest IN (790, 804)",
            character,
            check=lambda rows: (
                {row["quest"] for row in rows if row["rewarded"]} == {790, 804}
                and all(row["xp"] > 0 for row in rows)
            ),
            before=saveall,
        )
        events = _jsonl(journal_path)
        assert not [event for event in events if event.get("kind") in {"unparsed", "client_error"}]
        report["server"] = {
            "character": character,
            "quests": {
                str(row["quest"]): {"rewarded": bool(row["rewarded"]), "xp": row["xp"]}
                for row in rows
            },
            "time_budget_seconds": float(time_budget) if time_budget is not None else None,
            "death_budget": int(death_budget) if death_budget is not None else None,
        }
        write_report(report, report_path)
        print(json.dumps(report, indent=2))

    world(scenario, timeout=600)

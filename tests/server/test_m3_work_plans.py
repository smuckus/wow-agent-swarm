"""Verify a durable quest step across a lost outcome and a fresh login."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    ReactionScheduler,
    Skill,
    SkillLibrary,
    SkillRef,
    SkillResult,
    StepCheck,
    WorkPlan,
    WorkPlanRunner,
    WorkPlanStore,
    WorkStep,
)

pytestmark = pytest.mark.server
QUEST = 783


def deputy(snapshot):
    return next((unit for unit in snapshot["nearby"] if unit.get("entry") == 823), None)


def check_arrival(snapshot, _step):
    npc = deputy(snapshot)
    if npc is None:
        return StepCheck("unknown", "Deputy Willem is out of sight")
    if npc["distance"] < 3:
        return StepCheck("satisfied", "within talking range")
    return StepCheck("ready", "Deputy Willem is visible")


def check_acceptance(snapshot, step):
    quest = step.inputs["quest"]
    if quest in snapshot["quest_log"]:
        return StepCheck("satisfied", "quest is in the current log")
    dialog = snapshot["dialog"] or {}
    if dialog.get("kind") == "quest_details" and dialog.get("quest_id") == quest:
        return StepCheck("ready", "quest is still offered")
    return StepCheck("unknown", "quest outcome is not visible")


async def approach(context):
    npc = deputy(context.snapshot())
    pos = npc["position"]
    moved = await context.action("move_to", pos["x"], pos["y"], pos["z"])
    return SkillResult("done" if moved["result"] == "arrived" else "needs_replan")


async def accept(context):
    npc = deputy(context.snapshot())
    result = await context.action("accept", int(npc["guid"], 16), context.inputs["quest"])
    return SkillResult("done" if result["result"] == "accepted" else "needs_replan")


async def open_offer(player):
    guid = int(deputy(player.snapshot())["guid"], 16)
    assert (await player.talk_to(guid))["result"] == "opened"
    assert (await player.quest_details(guid, QUEST))["result"] == "opened"


@pytest.mark.parametrize("applied_before_restart", [True, False], ids=["applied", "not-applied"])
def test_restart_reconciles_unknown_quest_acceptance(
    world, tmp_path, eventually, saveall, applied_before_restart
):
    async def scenario(new_client):
        client = await new_client()
        player = PlayerAPI(client)
        assert await client.wait_until(lambda: deputy(player.snapshot()))
        character_guid = player.snapshot()["character"]["guid"]
        original_journal = player.snapshot()["journal_id"]
        approach_ref, accept_ref = SkillRef("approach", "1"), SkillRef("accept", "1")
        implementations = {
            "approach-v1": lambda _: Skill("approach", approach),
            "accept-v1": lambda _: Skill("accept", accept),
        }
        library_path = tmp_path / "skills.sqlite"
        library = SkillLibrary(library_path, implementations)
        library.save(approach_ref, "approach-v1")
        library.save(accept_ref, "accept-v1")
        state_path = tmp_path / "plan.sqlite"
        store = WorkPlanStore(state_path)
        plan = WorkPlan(
            "Accept A Threat Within",
            (
                WorkStep("reach-deputy", approach_ref, "arrival"),
                WorkStep(
                    "accept-quest",
                    accept_ref,
                    "acceptance",
                    {"quest": QUEST},
                    fallback="Check the quest offer with Deputy Willem",
                ),
            ),
        )
        store.install(character_guid, plan)
        checks = {"arrival": check_arrival, "acceptance": check_acceptance}
        at_checkpoint_boundary = asyncio.Event()

        async def lose_outcome(guid, quest):
            if applied_before_restart:
                assert (await player.accept_quest(guid, quest))["result"] == "accepted"
            at_checkpoint_boundary.set()
            await asyncio.Future()

        scheduler = ReactionScheduler(
            player, {"move_to": player.move_to, "accept": lose_outcome}, library=library
        )
        runner = WorkPlanRunner(store, scheduler, checks)
        reached = await runner.advance()
        assert reached.current_step.id == "accept-quest"
        await open_offer(player)

        work = asyncio.create_task(runner.advance())
        try:
            async with asyncio.timeout(15):
                await at_checkpoint_boundary.wait()
            pending = store.load()
            assert pending.current_step == plan.steps[1]
            assert pending.attempts == 1 and pending.outcome_unknown
            assert pending.evidence.journal_id == original_journal
        finally:
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work

        account, name = client.account, client.character.name
        await client.close()
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT online FROM characters WHERE name = %s",
            name,
            check=lambda rows: bool(rows) and rows[0]["online"] == 0,
        )
        client = await new_client(name, account=account, reconnect=True)
        player = PlayerAPI(client)
        new_journal = player.snapshot()["journal_id"]
        assert new_journal != original_journal
        restored_store = WorkPlanStore(state_path)
        assert restored_store.load() == pending
        if not applied_before_restart:
            await open_offer(player)

        decisions = []
        resent = []

        def recovery_check(snapshot, step):
            result = check_acceptance(snapshot, step)
            decisions.append((snapshot["journal_id"], result.decision))
            return result

        async def send_accept(guid, quest):
            assert decisions == [(new_journal, "ready")]
            resent.append(quest)
            return await player.accept_quest(guid, quest)

        scheduler = ReactionScheduler(
            player,
            {"accept": send_accept},
            library=SkillLibrary(library_path, implementations),
        )
        recovered = await WorkPlanRunner(
            restored_store, scheduler, {"acceptance": recovery_check}
        ).advance()
        assert recovered.status == "done" and recovered.current_step is None
        assert not recovered.outcome_unknown
        assert recovered.evidence.journal_id == new_journal
        if applied_before_restart:
            assert decisions == [(new_journal, "satisfied")]
            assert resent == []
        else:
            assert decisions == [(new_journal, "ready"), (new_journal, "satisfied")]
            assert resent == [QUEST]
        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT status, rewarded FROM character_queststatus WHERE guid = %s AND quest = %s",
            client.guid,
            QUEST,
            check=lambda rows: (
                len(rows) == 1 and rows[0]["status"] != 0 and rows[0]["rewarded"] == 0
            ),
            before=saveall,
        )

    world(scenario)

"""Replay a real server rejection without using the live action dispatcher."""

import asyncio

import pytest

from wowswarm.player import PlayerAPI
from wowswarm.runtime import (
    ReactionScheduler,
    SkillDebugger,
    SkillLibrary,
    SkillRef,
    SkillResult,
    SkillSource,
)

pytestmark = pytest.mark.server


def test_replay_uses_the_exact_revision_and_recorded_spell_failure(world, tmp_path):
    async def scenario(new_client):
        client = await new_client(class_="mage")
        player = PlayerAPI(client)
        path = tmp_path / "skills.sqlite"
        first, second = SkillRef("spell-probe", "1"), SkillRef("spell-probe", "2")
        v1 = SkillSource("""
async def run(context):
    before = context.snapshot(radius=15)
    target = int(before["character"]["guid"], 16)
    result = await context.action("cast", context.inputs["spell"], target)
    after = context.snapshot()
    context.log(f"v1 {before['character']['name']}: {result['reason']} at {after['state_version']}")
    return SkillResult("needs_replan", result["reason"])
""")
        v2 = SkillSource("""
async def run(context):
    return SkillResult("done", "new implementation")
""")
        library = SkillLibrary(path, {"spell-v1": v1, "spell-v2": v2})
        library.save(first, "spell-v1", defaults={"spell": 133})
        library.save(second, "spell-v2", defaults={"spell": 133})
        casts = []

        async def cast(*args):
            casts.append(args)
            return await player.cast(*args)

        scheduler = ReactionScheduler(player, {"cast": cast}, library=library)
        result = await scheduler.run(first)
        assert result == SkillResult("needs_replan", "bad_targets")
        [terminal] = library.history(first)
        saved = SkillLibrary(path, {})
        debugger = SkillDebugger(saved)
        before = player.events(("action_sent", "action_failed"))
        report = await asyncio.to_thread(debugger.replay, terminal.attempt_id)
        assert report.matched, report
        assert report.ref == first
        assert report.outcome == {
            "kind": "skill_needs_replan",
            "error": None,
            "reason": "bad_targets",
        }
        logged = [row["message"] for row in scheduler.trace if row["kind"] == "skill_log"]
        assert report.log.splitlines() == logged
        assert "v1" in report.log and "bad_targets" in report.log
        assert casts == [(133, client.guid)]
        assert player.events(("action_sent", "action_failed")) == before
        assert len(saved.history(first)) == 1 and saved.history(second) == []

    world(scenario)

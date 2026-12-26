"""Measure a standing encounter policy while the strategic planner is unavailable."""

import asyncio
import json
import time
from pathlib import Path

import pytest

from wowswarm.evaluation.quest_baseline import QuestBaseline
from wowswarm.evaluation.quest_skills import RADIUS, coordinates
from wowswarm.inference import ModelReply
from wowswarm.navigation import Navigator
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

_DELAY_SECONDS = 30
_START = (-9079.0, -201.0, 72.0)
_THUG_ENTRY = 38
_FIREBALL = 133


class DelayedPlanner:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.started_at = None

    async def complete(self, _messages, **_):
        if self.started_at is None:
            self.started_at = time.monotonic()
            self.started.set()
        await self.release.wait()
        return ModelReply('{"action":"finish"}')


def _visible_unit(snapshot, entry, *, min_range=15):
    living = [
        unit
        for unit in snapshot["nearby"]
        if unit.get("type") == "creature"
        and unit.get("alive")
        and unit.get("static_faction_reaction") != "friendly"
    ]
    return min(
        (
            unit
            for unit in living
            if unit.get("entry") == entry
            and not unit.get("in_combat")
            and unit["distance"] > min_range
        ),
        key=lambda unit: unit["distance"],
        default=None,
    )


def _hostile_contact(player, guid, *, after):
    return next(
        (
            event
            for event in player.events(("attack_started", "melee", "spell_damage"), after=after)
            if event.get("target") == guid
            and event.get("attacker") != guid
            and event.get("event_source", "").startswith("SMSG_")
        ),
        None,
    )


def _retained_control_report(state: Path) -> dict:
    path = state / "control.json"
    return json.loads(path.read_text()) if path.exists() else {}


def test_standing_policy_responds_during_delayed_planner(
    world, query, eventually, settings, tmp_path
):
    navigator = Navigator(settings.navigation_url or "http://127.0.0.1:8090")
    start = navigator.nearest(0, _START, search=(8.0, 10.0, 8.0))
    assert start is not None

    def prepare(name):
        eventually("characters", "SELECT guid FROM characters WHERE name=%s", name)
        query(
            "characters",
            "UPDATE characters SET level=8, health=65535, power1=65535, map=0, "
            "position_x=%s, position_y=%s, position_z=%s, orientation=0 WHERE name=%s",
            *start,
            name,
        )

    async def scenario(new_client):
        pull_position = None
        pulled_guid = None

        async def run_arm(label, survival):
            nonlocal pull_position, pulled_guid
            client = await new_client(class_="mage", before_login=prepare)
            player = PlayerAPI(client)

            def snapshot():
                return player.snapshot(radius=RADIUS)

            def target():
                if pulled_guid is None:
                    return _visible_unit(snapshot(), _THUG_ENTRY)
                return next(
                    (
                        row
                        for row in snapshot()["nearby"]
                        if row["guid"] == pulled_guid
                        and row.get("alive")
                        and not row.get("in_combat")
                        and row["health"] == row["max_health"]
                    ),
                    None,
                )

            task = None
            try:
                if pull_position is None:
                    for _ in range(3):
                        assert await client.wait_until(target, timeout=15)
                        unit = target()
                        assert unit
                        if unit["distance"] < 30:
                            pull_position = coordinates(snapshot()["character"]["position"])
                            pulled_guid = unit["guid"]
                            break
                        movement = await player.move_to(
                            *coordinates(unit["position"]), max_yards=unit["distance"] - 23
                        )
                        assert movement["result"] in {"arrived", "partial"}, movement
                    assert pull_position is not None
                else:
                    movement = await player.move_to(*pull_position)
                    assert movement["result"] == "arrived", movement
                assert await client.wait_until(target, timeout=20)
                before = snapshot()
                assert before["character"]["alive"] and not before["character"]["in_combat"]
                area_state = tmp_path / label
                planner = DelayedPlanner()
                baseline = QuestBaseline(
                    player,
                    planner,
                    lambda _: 1,
                    area_state,
                    "Stay alive until the delayed planner can check the encounter.",
                    dreaming=False,
                    death_budget=3,
                    survival=survival,
                    predictive_mode="active" if survival else None,
                )
                task = asyncio.create_task(baseline.run(max_decisions=8))
                await asyncio.wait_for(planner.started.wait(), timeout=10)
                cursor = snapshot()["event_sequence"]
                own = before["character"]["guid"]
                cast_attempts = []
                for _ in range(3):
                    if _hostile_contact(player, own, after=cursor):
                        break
                    faced = await player.face(pulled_guid)
                    assert faced["result"] == "sent", faced
                    await asyncio.sleep(0.3)
                    if _hostile_contact(player, own, after=cursor):
                        break
                    cast = await player.cast(_FIREBALL, pulled_guid)
                    cast_attempts.append(cast)
                    if cast["result"] in {"started", "launched"} and await client.wait_until(
                        lambda: _hostile_contact(player, own, after=cursor), timeout=5
                    ):
                        break
                assert _hostile_contact(player, own, after=cursor), {
                    "cast_attempts": cast_attempts,
                    "events": player.events(after=cursor),
                }

                await asyncio.sleep(max(0, planner.started_at + _DELAY_SECONDS - time.monotonic()))
                paused_seconds = time.monotonic() - planner.started_at
                observed_before_reply = snapshot()
                pre_reply_actions = player.events(
                    ("action_sent", "move_started", "move_cancelled"), after=cursor
                )
                inquiry = _hostile_contact(player, own, after=cursor)
                assert inquiry
                local_receipts = [
                    event for event in pre_reply_actions if event["sequence"] > inquiry["sequence"]
                ]
                planner.release.set()
                await asyncio.wait_for(task, timeout=30)
                return {
                    "opening_health": before["character"]["health"],
                    "paused_seconds": round(paused_seconds, 3),
                    "incoming": inquiry,
                    "before_reply": observed_before_reply["character"],
                    "local_receipts": local_receipts,
                    "control": _retained_control_report(area_state),
                }
            finally:
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await client.close()

        baseline = await run_arm("controller-off", False)
        standing = await run_arm("controller-on", True)
        report = {"controller_off": baseline, "controller_on": standing}
        (tmp_path / "delayed-planner-control.json").write_text(json.dumps(report, indent=2))
        assert baseline["paused_seconds"] >= _DELAY_SECONDS
        assert standing["paused_seconds"] >= _DELAY_SECONDS
        assert not baseline["local_receipts"], report
        assert standing["local_receipts"], report
        assert standing["control"].get("metrics", {}).get("local_actions"), report
        assert standing["control"]["prediction"]["examples"] > 0, report
        assert standing["before_reply"]["alive"], report
        assert not standing["before_reply"]["in_combat"], report

    world(scenario, timeout=210)

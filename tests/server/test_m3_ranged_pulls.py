"""Verify that the local caster skill launches a spell before melee range."""

import asyncio
import math

import pytest

from wowswarm.evaluation.quest_skills import RADIUS, QuestSkills
from wowswarm.player import PlayerAPI
from wowswarm.runtime import ReactionScheduler, Skill

pytestmark = pytest.mark.server


def test_mage_pulls_a_visible_creature_at_spell_range(world, query):
    async def scenario(new_client):
        client = await new_client(class_="mage")
        player = PlayerAPI(client)
        fireball = next(spell for spell in player.spellbook() if spell["id"] == 133)
        assert fireball["max_range_yards"] > 20
        spawn = query(
            "mangos",
            "SELECT position_x AS x, position_y AS y, position_z AS z "
            "FROM creature WHERE id = 6 AND map = 0 ORDER BY "
            "POW(position_x - %s, 2) + POW(position_y - %s, 2) LIMIT 1",
            client.position.x,
            client.position.y,
        )[0]

        def targets():
            return [
                unit
                for unit in player.snapshot(radius=RADIUS)["nearby"]
                if unit["entry"] == 6 and unit.get("alive") and 12 <= unit["distance"] <= 55
            ]

        if not targets():
            origin = (client.position.x, client.position.y, client.position.z)
            target_position = spawn["x"], spawn["y"], spawn["z"]
            ratio = 1 - 27 / max(math.dist(origin, target_position), 27)
            position = tuple(
                start + (end - start) * ratio
                for start, end in zip(origin, target_position, strict=True)
            )
            moved = await player.move_to(*position)
            assert moved["result"] in {"arrived", "partial"}, moved
        assert await client.wait_until(targets), player.snapshot(radius=RADIUS)["nearby"]
        target = min(targets(), key=lambda unit: unit["distance"])
        casts = []
        launched = asyncio.Event()

        async def cast(spell, guid):
            before = next(
                unit
                for unit in player.snapshot(radius=RADIUS)["nearby"]
                if int(unit["guid"], 16) == guid
            )
            result = await player.cast(spell, guid)
            casts.append((spell, before["distance"], result))
            if result["result"] == "launched":
                launched.set()
            return result

        scheduler = ReactionScheduler(
            player,
            {"move_to": player.move_to, "face": player.face, "cast": cast, "attack": player.attack},
        )
        fight = asyncio.create_task(
            scheduler.run(Skill("fight", QuestSkills({}).fight), target=target["guid"], spell=133)
        )
        observed = asyncio.create_task(launched.wait())
        try:
            await asyncio.wait((fight, observed), return_when=asyncio.FIRST_COMPLETED, timeout=35)
            result = fight.result() if fight.done() else None
            assert launched.is_set(), (result, casts)
            spell, distance, outcome = next(row for row in casts if row[2]["result"] == "launched")
            assert spell == 133 and 4 < distance <= fireball["max_range_yards"], (distance, outcome)
            sent = client.journal.query(["action_sent"])
            assert not any(event["action"] == "attack" for event in sent)
        finally:
            for task in (observed, fight):
                task.cancel()
            await asyncio.gather(observed, fight, return_exceptions=True)

    world(scenario, timeout=65)

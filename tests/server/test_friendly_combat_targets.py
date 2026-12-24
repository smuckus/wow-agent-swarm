"""Use normal spawn observations to verify a quest giver is excluded from combat."""

from types import SimpleNamespace

import pytest

from wowswarm.client.factions import combat_target_blocker
from wowswarm.client.objects import UNIT_NPC_FLAG_QUESTGIVER
from wowswarm.evaluation.mob_labels import MobLabels
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.evaluation.scenario_skills import ScenarioSkills
from wowswarm.player import PlayerAPI

pytestmark = pytest.mark.server


def test_observed_quest_giver_cannot_be_selected_for_combat(world, tmp_path):
    async def scenario(new_client):
        client = await new_client()
        player = PlayerAPI(client)

        def quest_givers():
            return [
                unit
                for unit in player.snapshot()["nearby"]
                if unit.get("name")
                and unit.get("alive")
                and (unit.get("npc_flags") or 0) & UNIT_NPC_FLAG_QUESTGIVER
                and combat_target_blocker(unit)
            ]

        assert await client.wait_until(quest_givers, timeout=10)
        npc = quest_givers()[0]
        before = client.journal.sequence
        offers = MobLabels(tmp_path / "sequence").offer(player.snapshot())
        assert all(offer["name"] != npc["name"] for offer in offers)

        async def unexpected_action(*args):
            pytest.fail(f"Attempted gameplay action on quest giver: {args}")

        for target in (npc["name"], npc["guid"]):
            ctx = SimpleNamespace(
                snapshot=player.snapshot,
                action=unexpected_action,
                inputs={"target": target},
            )
            for skill in (QuestSkills({}).fight, ScenarioSkills({}, player, (), None).engage):
                result = await skill(ctx)
                assert result.status == "needs_replan" and npc["name"] in result.reason
        assert (await client.attack(int(npc["guid"], 16)))["reason"] == "non_combat_target"
        assert not client.journal.query(("action_sent",), after=before)

    world(scenario, timeout=35)

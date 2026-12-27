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


def test_dwarf_reputation_blocks_mountaineer_but_permits_neutral_wildlife(world, tmp_path):
    from wowswarm.evaluation.planner_targets import target_options

    async def scenario(new_client):
        client = await new_client(race="dwarf", class_="hunter")
        player = PlayerAPI(client)

        def pair():
            nearby = player.snapshot(radius=None)["nearby"]
            guard = next((r for r in nearby if r.get("name") == "Coldridge Mountaineer"), None)
            neutral = next(
                (
                    r
                    for r in nearby
                    if r.get("name")
                    in ("Ragged Timber Wolf", "Small Crag Boar", "Ragged Young Wolf")
                    and r.get("alive")
                    and not r.get("in_combat")
                ),
                None,
            )
            return (guard, neutral) if guard and neutral else None

        assert await client.wait_until(pair, timeout=15)
        guard, neutral = pair()
        snap = player.snapshot(radius=None)
        assert snap["reputations"][47]["at_war"] is False
        assert guard["static_faction_reaction"] == "friendly" and not guard["attackable"]
        assert not guard["npc_flags"] and not guard.get("skull")
        assert neutral["static_faction_reaction"] == "neutral" and neutral["attackable"]
        for action in ("fight", "engage"):
            choices = target_options(action, snap, ())
            assert guard["guid"] not in choices and neutral["guid"] in choices
        labels = MobLabels(tmp_path / "labels")
        offers = labels.offer(snap)
        assert all(row["name"] != guard["name"] for row in offers)
        tag = labels.tag_for(neutral["guid"])
        assert tag is not None
        guid = labels.resolve(tag, snap)
        assert guid == neutral["guid"]
        before = client.journal.sequence
        assert (await player.attack(guard["guid"]))["reason"] == "non_combat_target"
        assert not client.journal.query(("action_sent",), after=before)
        for _ in range(5):
            unit = client.observe(int(guid, 16))
            assert unit and unit["alive"]
            if unit["distance"] <= 4:
                break
            pos = unit["position"]
            await player.move_to(pos["x"], pos["y"], pos["z"])
        await player.face(guid)
        assert (await player.attack(guid))["result"] == "started"
        assert await client.wait_until(
            lambda: any(
                e["attacker"] == snap["character"]["guid"]
                and e["target"] == guid
                and e["damage"] > 0
                and e.get("event_source") == "SMSG_ATTACKERSTATEUPDATE"
                for e in client.journal.query(("melee",), after=before)
            ),
            timeout=12,
        )
        await client.stop_attack()
        assert not client.journal.query(("unparsed", "client_error"))

    world(scenario, timeout=65)

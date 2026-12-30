"""Counterbalanced live gear trials. Only disposable characters on the isolated realm."""

import json
import os
from pathlib import Path

import pytest
from test_ability_policy import LANES, TRAIN, UNSEEN, Context, bout, setup_lane
from test_m2_combat_recovery import attach_fixture_item as attach_fixture_item

from wowswarm.client.item_context import item_stat_changes
from wowswarm.evaluation.local_tasks import LocalQuestPlanner
from wowswarm.evaluation.quest_skills import QuestSkills
from wowswarm.runtime.commitment import COMMIT
from wowswarm.runtime.prediction import OutcomeModel
from wowswarm.runtime.skill_effects import STARTER_EFFECTS
from wowswarm.runtime.transitions import Transitions

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]
SWORDS = [(18957, 3572), (5321, 16890)]


@pytest.mark.parametrize("pair", range(len(SWORDS)))
@pytest.mark.parametrize("index", range(4))
def test_equipment(
    index, pair, settings, world, db, eventually, query, temp_account, gm, attach_fixture_item
):
    if not os.getenv("WOWSWARM_GEAR_RESULTS"):
        pytest.skip("Opt in with WOWSWARM_GEAR_RESULTS on the isolated realm")
    assert settings.host == settings.world_host == "127.0.0.2"
    assert os.getenv("WOWSWARM_PHASE2_AUDIT") == "1"
    folder = Path(os.environ["WOWSWARM_GEAR_RESULTS"]) / f"{pair}-{index}"
    folder.mkdir()
    site = (960 + pair * 160, list(LANES.values())[index], -29.55)
    order = SWORDS[pair][::-1] if index % 2 else SWORDS[pair]

    def items(name, guid):
        # Bank the starter weapon, leave the shield alone.
        query(
            "characters",
            "UPDATE character_inventory SET slot=39 WHERE guid=%s AND bag=0 AND slot=15",
            guid,
        )
        for slot, entry in enumerate(order, 32):
            attach_fixture_item(name, guid, entry, slot)

    async def run(new_client):
        client, player, admin = await setup_lane(
            new_client, "warrior", site, db, eventually, query, temp_account, gm, items
        )
        skills = QuestSkills({})
        owner = player.snapshot()["character"]["guid"]
        path = folder / "training.sqlite"
        report = []

        async def equip(args):
            ctx = Context(player, 0)
            ctx.inputs = args
            result = await skills.equip(ctx)
            assert result.status == "done", result
            assert await client.wait_until(
                lambda: (client.equipment[15] or {}).get("entry") == args["item"], 5
            )

        async def ready():
            def check():
                s = player.snapshot()
                c = s["character"]
                return (
                    c["health"] == c["max_health"]
                    and not c["in_combat"]
                    and all(not i or i["name"] for i in s["equipment"])
                    and any(
                        r["entry"] in order and r["eligibility"] == "eligible"
                        for r in s["equipment_options"]
                    )
                )

            assert await client.wait_until(check, 30), player.snapshot()["equipment_options"]

        async def trial(arm, model, history=None):
            await ready()
            state = player.snapshot()
            initial = state["equipment"][15]["entry"]
            planner = LocalQuestPlanner(sustained=True)
            selected, _ = planner.choose(
                state,
                [],
                {"talk": ("target", []), "approach_known_target": ("target", [])},
                lambda name: STARTER_EFFECTS.get(name, ()),
                model,
            )
            comparison = planner.adventure.context["equipment_comparison"]
            assert len(comparison) == 2, comparison
            if selected and selected.skill == "equip":
                await equip(selected.inputs)
                await ready()
            else:
                assert not comparison[0]["args"], selected
            used = client.equipment[15]["entry"]
            projection = comparison[0]["sheet"]
            actual = player.snapshot()["character"]
            assert projection["max_health"] == actual["max_health"]
            for field in ("armor", "attack_power", "ranged_attack_power"):
                assert projection["sheet_" + field] == actual["sheet"][field]
            if arm == "experienced":
                assert all(not option["exploration"] for option in comparison)

            row = await bout(
                client, player, admin, site, TRAIN if history else UNSEEN, skills, None, history
            )
            report.append(dict(arm=arm, initial=initial, used=used, comparison=comparison, **row))
            (folder / "results.json").write_text(json.dumps(report, indent=2))
            assert row["end"]["alive"] and row["credit"], row

        assert await client.wait_until(
            lambda: all(
                any(i["entry"] == e and i.get("name") for i in client.carried_inventory)
                for e in order
            ),
            10,
        )
        weapons = {i["entry"]: i for i in client.carried_inventory if i["entry"] in order}

        changes = item_stat_changes(*(weapons[e] for e in order))
        assert min(changes.values()) < 0 < max(changes.values()), changes
        await equip(dict(item=order[0], slot="main_hand"))
        history = Transitions(path, player, owner, bounded=True)
        for i in range(6):
            await trial("training", history.model, history)
            assert len(history.model.private[COMMIT]) == i + 1
        for sample in history.model.private[COMMIT]:
            assert sample.outcomes["swing_share"] == 1 and sample.outcomes["damage_seconds"] > 0
        history.db.close()
        assert {r["used"] for r in report} == set(order)
        restored = Transitions(path, player, owner, bounded=True)
        assert len(restored.model.private[COMMIT]) == 6
        restored.db.close()
        # Matched test pairs. Neither policy gets to learn the holdout.
        arms = ["fresh", "experienced"]
        if index >= 2:
            arms.reverse()
        for entry in order:
            for arm in arms:
                if client.equipment[15]["entry"] != entry:
                    await equip(dict(item=entry, slot="main_hand"))
                await trial(arm, OutcomeModel() if arm == "fresh" else restored.model)
            arms.reverse()

    world(run, timeout=900)

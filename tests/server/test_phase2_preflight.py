"""Scored-fixture adapters for the Phase 2 scripted preflight."""

from __future__ import annotations

import inspect
import os
from functools import partial

import pytest
from phase2_travel_fixtures import guard_and_sign, unseeded_taxi_round_trip
from test_m2_auction import at_auctioneer as at_auctioneer
from test_m2_auction import test_auction_browse_bid_buyout_cancel_and_mail as auction
from test_m2_auras import test_own_buff_and_hostile_debuffs_are_observed_at_game_speed as auras
from test_m2_auras import trapper_approach as trapper_approach
from test_m2_combat_recovery import combat_recovery_setup as combat_recovery_setup
from test_m2_combat_recovery import (
    test_pull_retreat_rest_and_item_use_in_and_out_of_combat as combat,
)
from test_m2_deeprun_tram import test_ironforge_to_stormwind_innkeepers_by_deeprun_tram as tram
from test_m2_deeprun_tram import tram_setup as tram_setup
from test_m2_equipment import test_human_warrior_swaps_starting_equipment as equipment
from test_m2_game_manual import at_innkeeper as at_innkeeper
from test_m2_game_manual import (
    test_manual_rules_match_live_consumable_and_hearthstone_behavior as manual,
)
from test_m2_item_repair import repair_fixture as repair_fixture
from test_m2_item_repair import (
    test_repair_item_restores_durability_and_pays_the_server_cost as repair,
)
from test_m2_live_events import (
    test_scheduler_defends_and_resumes_travel_while_planner_is_pending as reaction,
)
from test_m2_mail import at_mailbox as at_mailbox
from test_m2_mail import test_text_mail_is_delivered_read_and_deleted as mail
from test_m2_parties import test_northshire_rendezvous_baseline as rendezvous
from test_m2_portals import portal_setup as portal_setup
from test_m2_portals import test_stockades_portal_requirement_and_round_trip as portals
from test_m2_quest_objectives import taming_start as taming_start
from test_m2_quest_objectives import test_use_targeted_quest_item_on_live_creature as taming
from test_m2_quests import test_sarkoth_single_kill_baseline as sarkoth
from test_m2_road_travel import test_follow_an_unknown_road_to_a_settlement as road
from test_m2_road_travel import unknown_road_start as unknown_road_start
from test_m2_talents import test_warrior_spends_a_talent_point as talent
from test_m2_talents import warrior_talent_start as warrior_talent_start
from test_m2_trainer import paladin_trainer_start as paladin_trainer_start
from test_m2_trainer import test_paladin_trains_early_abilities_baseline as train
from test_m2_transports import test_menethil_to_auberdine_innkeepers_by_ship as ship
from test_m2_transports import test_orgrimmar_to_undercity_by_zeppelin as zeppelin
from test_m2_transports import transport_setup as transport_setup
from test_m2_transports import zeppelin_setup as zeppelin_setup
from test_m2_travel_graph import travel_graph_setup as travel_graph_setup
from test_m2_vendor import test_vendor_purchase_sale_and_buyback_baseline as vendor
from test_m2_vendor import vendor_start as vendor_start

from wowswarm.evaluation.phase2 import SCENARIOS
from wowswarm.player import PlayerAPI

pytestmark = [pytest.mark.server, pytest.mark.long_scenario]

COMPARATORS = {
    "Q1": sarkoth,
    "C1": (partial(combat, scored=True), partial(reaction, scored=True)),
    "C2": partial(auras, scored=True),
    "Q2": partial(taming, scored=True),
    "T1": partial(road, scored=True),
    "T2": guard_and_sign,
    "T3": unseeded_taxi_round_trip,
    "T4": ship,
    "T5": zeppelin,
    "T6": tram,
    "T7": partial(portals, scored=True),
    "T8": partial(manual, scored=True),
    "S1": partial(vendor, sold_count=2),
    "S2": equipment,
    "S3": repair,
    "S4": train,
    "S5": partial(talent, scored=True),
    "S6": partial(mail, scored=True),
    "S7": auction,
    "P1": partial(rendezvous, scored=True),
}


def normal_speed(world, *, rest_timeout=0):
    """Give the source script ordinary movement on the scored fixture."""

    def run(scenario, timeout=120):
        async def adapted(new_client):
            async def login(*args, **kwargs):
                kwargs.pop("gm_speed", None)
                client = await new_client(*args, **kwargs)
                assert 6.8 <= client.run_speed <= 7.2, client.run_speed
                if rest_timeout and not kwargs.get("reconnect"):
                    player = PlayerAPI(client)

                    def rested():
                        character = player.snapshot()["character"]
                        return (
                            character["alive"]
                            and not character["in_combat"]
                            and character["health"] == character["max_health"]
                        )

                    assert await client.wait_until(rested, timeout=rest_timeout), (
                        "character did not reach ordinary full health before goal release"
                    )
                return client

            return await scenario(login)

        return world(adapted, timeout=timeout + rest_timeout)

    return run


@pytest.mark.parametrize(
    "scenario", [row for row in SCENARIOS if row.id in COMPARATORS], ids=lambda row: row.id
)
def test_scored_fixture(scenario, request, world):
    if not os.environ.get("WOWSWARM_PHASE2_PREFLIGHT"):
        pytest.skip("use the Phase 2 preflight runner")
    if scenario.isolated_realm and os.environ.get("WOWSWARM_PHASE2_ISOLATED_REALM") != "1":
        pytest.skip("requires an isolated evaluation realm")
    selected = COMPARATORS[scenario.id]
    comparators = selected if isinstance(selected, tuple) else (selected,)
    for leg, comparator in enumerate(comparators):
        fixtures = {
            name: request.getfixturevalue(name)
            for name, parameter in inspect.signature(comparator).parameters.items()
            if name != "world" and parameter.default is inspect.Parameter.empty
        }
        rested = scenario.id in {"C2", "Q2", "T1"} or (scenario.id == "C1" and leg == 1)
        comparator(world=normal_speed(world, rest_timeout=150 if rested else 0), **fixtures)

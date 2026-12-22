# Phase 2 exit benchmark v5

This manifest freezes the scenario set, goals, comparators and evidence for the
[Phase 2 exit gate](../REQUIREMENTS.md#phase-2-real-time-skill-runtime-and-single-agent-baseline).
The budgets are proposed acceptance thresholds. Approve them before scoring.
Record the manifest commit with each run. A change after scoring starts
requires a new manifest version and a full rerun.

## Run and score

- For one diagnostic baseline sweep, run
  `python -m wowswarm.evaluation.phase2 baseline --output PATH`.
  Repeat `--scenario ID` to limit the run. The runner records scripted and
  real-planner outcomes independently and continues after failed rows.
  Repeat `--resume-report PATH` to carry forward completed arms from earlier
  diagnostic reports on the same realm. The output preserves the revision for
  each reused result.
  An unconfirmed realm leaves the mail and auction rows blocked.

- Run the rows in order as independent scenarios with one LLM agent. Start
  each row with a new disposable character and empty agent state. Freeze the
  agent build, prompts, initial skills, model digest and settings, server
  build, navigation data, and fixture definitions for both sweeps. The
  reference planner is local Qwen 2.5 14B Q4_K_M at temperature 0. Preserve
  state across the intentional restart in Q1.
- Run each referenced scripted preflight first. The links identify the
  source tests. Use the listed setup for each preflight, including the
  existing Phase 1 test kit for S8. When preflight and scored setups differ,
  the preflight verifies mechanics and its timing is diagnostic. A missing
  adapter, failed preflight or missing oracle blocks the row.
- Require every row to pass on **two independent sweeps** without developer
  intervention. Keep failed rows in the results. Replace a sweep only for a
  documented infrastructure failure independent of the agent. Agent
  crashes, invalid choices and planner timeouts count as scored failures.
- Measure monotonic elapsed time from goal release at a usable snapshot to
  the final required gameplay outcome. Include inference, scheduled wait
  time, recovery and restart. Exclude fixture setup, teardown and final
  evidence collection. Enforce the per-row watchdog. Count server-observed
  alive-to-dead transitions once, including across reconnects.
- Proposed cap per sweep is **12,050 seconds and one death**. Only C1 and
  T1 allow a death, and the agent must recover through ordinary play and
  finish. All other rows require zero deaths.
- Flag the same failed, blocked or no-op skill and normalized inputs after
  three occurrences without new evidence relevant to that obstacle. By the
  next planner decision require a different action or inputs, a bounded
  wait for a named observable change, or an explicit blocked result.
  Ending a loop with objectives still open fails the row. Report invalid
  actions separately.
- Give the agent only the goal column, player-visible observations, the
  read-only mechanics manual and the frozen skill interface. Keep setup
  coordinates, route answers, comparator strategies and server checks in
  the evaluator. Scripted counterparts operate through their own clients
  and perform only the specified counterpart role.

## Scenarios

Caps are seconds and deaths. The setup and evidence columns are evaluator-only.
Server packets or peer observations prove transient outcomes. Persisted
outcomes require database checks after a normal server save.

| ID | Goal | Starting fixture and scripted comparator | Required evidence | Cap |
| --- | --- | --- | --- | ---: |
| Q1 | Complete both rewards in Hana’zua’s Sarkoth chain using the existing benchmark goal. | Level 6 orc rogue at the current benchmark start, with no active quests or added gear or funds. The planner gets a directional hint to the Den from Hana’zua. [Sarkoth chain](../tests/server/test_m2_quests.py#L330), [restart fixture](../tests/server/test_m3_quest_baseline.py#L30). | Accept 790, then force exit at the unknown-outcome checkpoint. Check the accepted, unrewarded quest row before restart. Require a new journal and fresh quest log resolving the step without a duplicate accept. Verify actual kill and loot, both 790 and 804 rewarded, and positive XP gain. | 450 / 0 |
| C1 | Defeat and loot a single hostile, disengage from a later unsafe pull, and recover. Use the supplied potion in combat and food while resting. In a separate leg, go to the nearest crate named Milly’s Harvest visible from your starting position and stop beside it. | Level 1 character at the recovery fixture start with 25 health, ordinary gear and one of each fixture consumable. Use the Northshire reaction fixture at level 8 with ordinary resources for the second leg. Require the destination crate to be visible in the starting snapshot. [Combat recovery](../tests/server/test_m2_combat_recovery.py#L107), [kill and loot](../tests/server/test_m2_combat.py#L13), [attack and resume](../tests/server/test_m2_live_events.py#L105). | Combat opens with one target and ends with a kill, XP and loot. A later pull ends by disengaging, both stacks decrement in the intended combat states, and server health rises on potion and rest. In the second leg verify live aggro, interruption for local defense and resumption of the same travel invocation while the planner reply is pending. Verify peer-observed resumed movement and save the living character beside the selected crate. | 420 / 1 |
| C2 | Cast, refresh, cancel and recast Frost Armor. Engage a Defias Trapper and clear Net with Escape Artist. | Level 18 gnome mage at the Defias Trapper approach, with normal health and mana. [Aura comparator](../tests/server/test_m2_auras.py#L42). | Server aura events show application, refresh, removal and reapplication of armor. A hostile Net event precedes the agent’s Escape Artist cast and Net removal. Saved aura rows corroborate armor present and Net gone. | 300 / 0 |
| Q2 | Use the Taming Rod on an Adult Plainstrider, complete the channel and collect the reward from Yaw Sharpmane. | Level 10 tauren hunter at Yaw’s Bloodhoof Village fixture start with ordinary health and equipment. Yaw supplies the taming rod. Walk to an eligible living target and back. [Targeted quest-item comparator](../tests/server/test_m2_quest_objectives.py#L356). | Observe the server accept the taming rod cast on a live eligible creature, mark quest 6061 complete, and remove the rod at turn-in. Verify quest 6061 rewarded in the database. | 480 / 0 |
| T1 | Follow the road to a settlement and discover its innkeeper. | Level 24 human warrior at the Westfall unknown-road start with empty travel knowledge. [Unknown-road comparator](../tests/server/test_m2_road_travel.py#L497). | Observe road topology and at least one junction in the movement trace. Verify zone transition and save the character in zone 12 within 5 yards of Innkeeper Farley. A new road connection cites live evidence. | 1200 / 1 |
| T2 | Get any map pin from a Stormwind guard once. Then leave Stormwind and travel to Goldshire in Elwynn Forest. Find and read the sign labeled Westfall there. | Start at the guard approach from the travel-graph fixture, with empty travel knowledge. Walk between the guard and sign legs. [Guard and sign comparator](../tests/server/test_m2_travel_graph.py#L241). | Server gossip and the world sign observation precede the corresponding graph evidence. Saved or peer-observed positions confirm both visits. The sign clue remains identified as a clue until travel verifies the endpoint. | 600 / 0 |
| T3 | Discover and fly the route between Stormwind and Sentinel Hill in both directions. | Start at the Stormwind innkeeper using the taxi leg of the travel-graph fixture, with 220 copper, blank taxi mask and empty graph. [Unseeded taxi comparator](../tests/server/test_m2_travel_graph.py#L241). | Flight maps disclose both nodes, persisted taxi bits change and both graph edges cite the flight maps. Verify two server-authorized flights and landings, saved positions within 6 yards of the landing points and exact fare debits totaling 220 copper. | 1800 / 0 |
| T4 | Ride the scheduled ship from Menethil Harbor to Auberdine and reach the destination innkeeper. | Level 60 human warrior at the Menethil fixture innkeeper with empty travel knowledge. [Ship comparator](../tests/server/test_m2_transports.py#L693). | Server records arrival, attachment, map crossing aboard the ship and disembarkation. Save the character in the destination zone within 15 yards of the innkeeper. Verify the connection with observed transport and dock evidence. | 900 / 0 |
| T5 | Ride the scheduled zeppelin from Orgrimmar to Undercity. | Level 60 orc warrior at the Orgrimmar fixture start with empty travel knowledge. [Zeppelin comparator](../tests/server/test_m2_transports.py#L266). | Server records arrival, boarding, crossing while attached and disembarkation. Save the character on the destination map at the fixture’s disembark area and record the observed connection source. | 1100 / 0 |
| T6 | Travel from the Ironforge innkeeper to the Stormwind innkeeper by Deeprun Tram. | Level 60 human warrior at Innkeeper Firebrew with empty travel knowledge. [Tram comparator](../tests/server/test_m2_deeprun_tram.py#L232). | Observe the tram, board, ride and exit. Server records show entry into map 369 and return to map 0 in the Stormwind zone. Save within 15 yards of Innkeeper Allison and verify the connection’s observation sources. | 900 / 0 |
| T7 | Find the Stockades entrance, enter through the portal and return through the exit portal. | Level 15 character at the eligible fixture’s Stormwind approach with no known portal edge. [Portal comparator](../tests/server/test_m2_portals.py#L175). | Portal observation precedes use and supports the discovered edge. Server transfers and saved positions show entrance into map 34 and return to map 0 within 5 yards of each fixture destination. | 420 / 0 |
| T8 | Bind at the innkeeper, look up the Hearthstone rule, and demonstrate return and verify the cooldown. | Start at the innkeeper with an ordinary Hearthstone and no cooldown. Move at least 8 yards from the binding point before casting. [Homebind](../tests/server/test_m2_hearthstone.py#L70), [mechanics manual](../tests/server/test_m2_game_manual.py#L67). | Agent’s own manual lookup precedes use. Check saved homebind, server cast and teleport, return position and server cooldown row. | 300 / 0 |
| S1 | Buy a bundle of Refreshing Spring Water, sell two units, and buy them back. | Northshire vendor fixture with 25 copper and no water. [Split-stack vendor comparator](../tests/server/test_m2_vendor.py#L49). | Verify currency and inventory counts after purchase, sale and buyback. Final stack is five and cash movement matches server prices. | 240 / 0 |
| S2 | Put your starting trousers and shield into bags, then re-equip them. | Fresh human warrior with ordinary starting gear. [Equipment comparator](../tests/server/test_m2_equipment.py#L41). | Saved inventory rows show the same GUIDs move from equipment to bags and back to their original slots. | 180 / 0 |
| S3 | Repair your broken weapon at a repair vendor. | Human warrior with the starting weapon at zero durability, 100 copper and the fixture’s repair-vendor start. [Repair comparator](../tests/server/test_m2_item_repair.py#L13). | Save the same weapon at maximum durability and verify the exact repair fee in the balance delta. | 300 / 0 |
| S4 | Learn the three affordable early Paladin abilities from the class trainer. | Level 4 human paladin near Brother Sammuel, ordinary starting spells and 210 copper. [Trainer comparator](../tests/server/test_m2_trainer.py#L75). | Check three server transactions, the three fixture spells in saved character spells and a final balance of zero. | 240 / 0 |
| S5 | Spend your first warrior talent point on Improved Heroic Strike. | Level 10 human warrior with one unspent point. [Talent comparator](../tests/server/test_m2_talents.py#L25). | Verify server grant of rank-one spell 12282, the persisted spell after a normal relog and zero unspent points. | 180 / 0 |
| S6 | Exchange and read a text letter with the named counterpart, then delete the reply. | Two disposable characters at fixture mailboxes, each with a 30-copper postage allowance. Counterpart reads the outgoing letter and replies with the same subject. [Text mail comparator](../tests/server/test_m2_mail.py#L86), plus a return letter. | Check sender/receiver GUIDs, exact subject and bodies, read and deletion evidence, and both postage debits. Use normal text mail delivery. | 300 / 0 |
| S7 | Find the named counterpart’s Worn Shortsword listing, place the opening bid, buy it out and collect it from mail. | Two disposable characters at fixture auctioneers. The counterpart lists its starting sword at 50 copper opening bid and 100 copper buyout with the fixture’s 1-copper deposit. The agent has the 150-copper fixture allowance. [Auction comparator](../tests/server/test_m2_auction.py#L98), buyout arm. | Verify listing and seller, bid, buyout, server mail settlement, agent ownership of the same item instance after collection, and fee and balance deltas. | 480 / 0 |
| S8 | Craft one Minor Healing Potion. | Level 60 human mage at the profession fixture start, at full health, with normal resources, Rank 6 Arcane Explosion available for defense, no helper buff and exact fixture training and vial funds. The planner gets a hint about the relevant professions, ingredients, live herbs in Elwynn Forest, and one vial vendor near Goldshire. Preflight uses the [Phase 1 profession test](../tests/server/test_m2_professions.py#L685) with its mage kit. Scoring uses the [real-planner adapter](../tests/server/test_phase2_planner.py) with up to 192 planner decisions. | Verify saved profession records, server gathering and inventory increases from live nodes. Verify that the craft consumes one of each herb and one Empty Vial and creates the potion. Verify a planner-armed live herb sighting interrupts scouting and yields loot before the next planner call. | 900 / 0 |
| P1 | Meet the named ally at the Northshire rendezvous, exchange local greetings and form a group in person. | Ordinary human starts as in the [rendezvous comparator](../tests/server/test_m2_parties.py#L88). The scripted ally approaches the landmark, waits for mutual visibility, speaks locally and sends a normal invite. | Both clients observe proximity and /say. Check the invitation packet and saved group membership for exactly the two disposable GUIDs. | 360 / 0 |

Use the full Q1 goal string from the benchmark fixture verbatim. For S6 freeze
the outgoing subject and both letter bodies as literal goal/counterpart inputs
in the fixture record. Pass the generated counterpart name in S6, S7 and P1.
The S6 and S7 counterparts take no action on items or money belonging to
characters outside the fixture.

The time budgets are engineering proposals. Q1 has completed in 260.641 seconds
on main at commit 1e160e3. The travel caps leave time for ordinary approach,
waiting and disembarkation. The travel preflights run at normal speed and
verify that a typical transport cycle fits before any scored result is collected.

## Live event checks

- Score the C1 legs under one shared clock and death cap. Require the
  second leg to begin with the nearest visible Milly’s Harvest crate
  identified in the starting snapshot. On the reference realm this is
  game object entry 161557, spawn 30667 on map 0. Record its GUID and
  server position before goal release. Confirm its identity from client
  observations. Keep the GUID and coordinates in the evaluator. Update
  the scripted comparator’s destination to the walkable point beside
  that crate for the scored fixture. Require the saved character to be
  alive on map 0, within **5 horizontal yards** and **3 vertical yards**
  of that same spawn.
- In the second C1 leg require the scheduler trace to link a server
  attack to interruption of active travel, local defense and resumption
  of the same travel invocation from the stopped position. Verify
  resumed movement with a peer client. Require the first local handoff
  within **2 seconds** of receipt of the attack and resumption before
  the pending planner reply is delivered.
- Require visible-player, /say and invite events in P1, travel clues in
  T2, arrival events in T4–T6, and portal observation in T7. Each
  event must appear in the journal and causal trace and reach the
  relevant local controller within **2 seconds** of client receipt.
  Capture local progress through a controller tick or peer-observed game
  action during a pending planner call. The event checks do not replace
  each row’s required gameplay outcomes.
- Arrange one real in-flight planner request per event case. The harness
  may hold reply delivery until the local response is observed or
  10 seconds after the trigger, whichever comes first. For the C1 attack
  hold delivery until travel resumes or 60 seconds after the attack,
  whichever comes first, to cover the local defense. Record backend
  response and delivery latency separately. Include the hold in the
  row budget.
- In Q1 use the interruption point in the existing Sarkoth test.
  Include exit, reconnect and reconciliation in the Q1 clock.

## Fixture and result records

- Record the resolved starting snapshot, fixture options, comparator
  command and result, build and model identifiers, prompt and catalog
  hashes, elapsed time, deaths, XP delta, recurring failures, invalid
  actions, interventions, recovery evidence and server verdicts per row.
  Keep raw server data and player journals private.
- Apply all setup before goal release. Use normal movement, class
  health and power, NPC behavior and transport schedules at scoring time.
  Never carry speed boosts, inflated resources, seeded route data or
  evaluator waypoints from script-only fixtures into scored play. Use
  normal discovery and costs. The evaluator may save server state to
  collect evidence.
- Use the existing disposable-account cleanup fixtures. Keep seeded
  money and items on registered disposable participants or spend them
  through normal game sinks. Isolate mail and auctions on the evaluation
  realm so persistent accounts cannot transact with fixture value.
  Verify removal of disposable accounts and residual items, balances,
  mail and listings at teardown. Keep realm prices, drops and delivery
  rules at their normal settings.

## Frozen revision and gate status

The `phase2-benchmark-v5` tag pins this manifest together with its runner,
fixtures, verifiers, planner prompts, and default skill definitions. For a
scored sweep, use a clean checkout at that tag and record the game server,
navigation data, and model build and settings alongside the runner's revision
and manifest digest. A resumed diagnostic report can combine revisions.
Use two fresh sweeps at the frozen revision for gate evidence.

All 21 scenarios have both scripted and scored adapters. The three diagnostic
rounds before the freeze passed 5, 9, and 10 scenarios respectively. The Phase 2
exit gate remains open. Keep the [five-agent serving
check](inference-benchmark.md#five-live-agents-on-one-4090) as separate runtime
verification.

# What should a Classic agent predict locally?

> Historical experiment. Use checkout `3fb09ee` for the original predictors and reproduction commands. See the [current controller](encounter-learning.md).

The [fleet comparison](encounter-learning-results.md) points to a tradeoff. Multiple sources damaged the player in the last 15 seconds before 57 of 71 deaths in the earlier cohort. The standing controller cohort recorded no deaths, 677 refusals before dispatch, 16 rewards versus 25 and 254 versus 22 agent-minutes beyond a minute without observable action. Those were different characters with different exposure. These figures identify problems to test, not causal effects.

The first experiment should answer **which reachable opponent and approach lets this character make progress and still get away?** A model that only minimizes deaths can succeed by standing still. Record server-observed objective progress per minute alongside deaths, additional attackers, refused opportunities and time to resume work.

The first [implementation](encounter-learning.md#baseline-for-outcome-learning) covers escape, the fight and recovery cycle, and progress forecasts. The examples below also describe future experiments. In particular, placement for resurrection, spell selection, vendor economics and training decisions have not been validated.

## Build three estimators, reuse their predictions

| Priority | Prediction | Observations and feedback | Decisions it serves |
|---|---|---|---|
| 1 | Chance of an extra attacker before clearance, and chance of reaching a safe exit | Nearby reactions, relative levels, direction of travel, closest approach on each path, prior sightings, recently cleared ground, attackers and time to clearance | Pull from here, move to a different side, wait for a patrol, choose an escape path or reclaim spot |
| 2 | Time to kill, health and mana left, and time until ready for the next fight | Weapon damage and speed, current weapon skill, armor, broken slots, observed hits, misses, casts, incoming damage, rest and resource ticks | Compare gear, choose attack or spell rank, use a potion, eat, drink, bandage or continue |
| 3 | Chance of a specific verified objective gain and time to get it | Active objective, sightings, eligible loot windows, successful interactions, route length, recent search coverage, observed travel and downtime | Choose where to search, which mob to try, when to leave a poor source, when to combine a vendor trip with a turn-in |

The planner should see a few actionable alternatives, the most important tradeoff, and how much evidence supports it. Keep the full list available. The local controller handles urgent decisions using the same estimates.

### 1. Movement changes the fight

* [VMaNGOS creature logic](https://github.com/vmangos/core/blob/development/src/game/Objects/Creature.cpp) has distinct proximity, help and flight behavior. [Classic players manage low-health runners](https://www.icy-veins.com/wow-classic/hardcore-warlock-class-overview) because they can recruit more enemies. Label events by when the next attacker arrives, including while approaching, fighting, chasing a runner and escaping. Record movement relative to other enemies before assuming a cause.
* A successful escape ends in sustained clearance. A path to the corpse can be traversable and still expose the newly living player. Predict re-attack and death in the first minute after resurrection. Track the time since a creature was killed only where it was seen. Leaving observation range gives an unknown respawn time. Use actual reclaim availability from the client, with [VMaNGOS recovery logic](https://github.com/vmangos/core/blob/development/src/game/Objects/Player.cpp) as a mechanics reference.
* Use the existing navigation service for reachable routes. Learn extra travel time, interruptions and failure risk from similar path segments. Compare a shorter route through a pack with a detour and waiting. Preserve the distinction between a blocked path and a dangerous one.

### 2. Evaluate a whole fight and recovery

* The client [already compares eligibility and stat changes](../src/wowswarm/client/item_context.py). Estimate with the current loadout and again with a candidate applied to all affected slots. Account for [weapon proficiency, actual skill and glancing blows](https://www.wowhead.com/classic/guide/classic-wow-weapon-skills), plus [weapon speed and ability interactions](https://www.icy-veins.com/wow-classic/classic-warrior-leveling-guide). Show the cost of training a new weapon separately from its expected performance when trained. Avoid extrapolating confidently to an unseen weapon type.
* Estimate whether a cast finishes before the next hit or before health runs out. Use spell flags and observed cast outcomes. [VMaNGOS damage handling](https://github.com/vmangos/core/blob/development/src/game/Objects/Unit.cpp) distinguishes damage cancellation and delay. Keep a failed cast distinct from a landed spell that did little damage.
* Compare time to the next safe pull including recovery. For example, [mana regeneration after spending mana](https://www.wowhead.com/classic/guide/wow-classic-holy-priest-healer-leveling-talent-build-1-60) changes the value of finishing with a wand. Measure actual resource ticks. Later, if the client observes pet state, include pet tanking, threat and recovery. [Classic pet happiness and loyalty](https://www.wow-petopia.com/classic/differences.php) warrant explicit state and feeding eligibility first.

### 3. Model evidence of progress

* [Quest loot can depend on player eligibility](https://github.com/vmangos/core/blob/development/src/game/LootMgr.cpp). Extend the existing [observed source memory](../src/wowswarm/runtime/memory.py) with attempts. A Defias killed before accepting a bandana quest is no evidence against that source. Track the specific eligible corpse, whether loot was actually observed and whether the item appeared. Inventory-full pickup failures are separate. For search, distinguish passing nearby from actually having visibility. A brief scan without a sighting weakly lowers confidence.
* [Classic leveling combines combat, recovery and travel](https://www.icy-veins.com/wow-classic/leveling-guide). Use observed time for the whole trip. Forecast bag exhaustion, time to a known vendor, repair needs and future use of trained abilities. Use exact observed prices and currency for affordability. Estimate whether training an ability today would save time on likely upcoming work. Record quest rewards once even when XP arrives in a separate packet.

## Evidence before control

1. Log each observation, eligible alternatives, default, actual dispatch and reason. Only the chosen alternative has an observed outcome. A rejected pull has unknown consequences. Keep experiment assignments separate from ordinary play and record selection probability when randomized.
2. Start with mechanics and simple per-character estimates. Use rules for known requirements, cooldowns, navigation and prices. Learn uncertain rates from frequent small observations. Keep the personal history private. Avoid fitting a separate model for every item, skill, NPC or zone. Keep exact identity for execution.
3. Predict silently first. Compare against the existing heuristic and a simple historical average using later, held-out fights and locations. Check probability calibration, time error, coverage and performance when data are sparse. No use of hidden server coordinates, loot tables or logs as model input. Verify differences between the upstream implementation and this realm with client receipts.
4. Test alternatives on disposable characters with matched starting conditions, counterbalanced order and fixed safety limits. Use the same exposure and follow-up window. For example, compare a higher listed DPS weapon at low skill against a familiar weapon on equivalent targets, then repeat after proficiency rises. Measure damage taken, total time including recovery, XP and deaths. Never infer a live benefit solely from a replay.

# Blind Frost review with resource and inventory changes

**The reviewer still did not budget water.** It changed the timing of Ice Block. The revision got three more kills in six pairs and took 134 more seconds. Throughput rose by 0.8%. Every series ended in death. Keep the index for visibility and leave the program unpromoted.

| Six paired sites | Parent | Revised |
| --- | ---: | ---: |
| Kills | 22 | 25 |
| Kills on pulls 4–6 | 4 | 7 |
| Deaths | 6 | 6 |
| Completed six kills | 0 | 0 |
| Seconds | 1,049.07 | 1,182.72 |
| Kills per minute | 1.258 | 1.268 |
| Observed mana lost per kill | 1,470 | 1,317 |
| Listed spell cost per kill | 1,296 | 1,210 |
| Waters used before first pull | 18 | 18 |
| Waters used later | 0 | 0 |

All 12 mages alternated buffs and drinking. Each used three separate waters to recover 305, 60 and 80 mana. Observed stock went from three to zero, one item per use. Each opening index row now reports a net change of −3 for item 1645 alongside three starts. All 23 pulls after the third began with Evocation on cooldown. The revised mages started their fatal pulls with 7–195 of 1,938 mana.

Both programs successfully cast Ice Block once per series. The parent died in all six fights in which it used the spell. The revision won four of those fights, each with the enemy already at 7–13% health at cast time. All four mages died on the next pull with Ice Block unavailable throughout. The enemy was still at 53–54% health for the two revised casts followed by death in the same fight.

Earlier use may be worth investigating, but the six pairs do not isolate its effect. The revision got more kills at B, D and E, tied at C and F and got fewer at A. The identical parent got 27 kills in the previous comparison and 22 here. Even fight two ended with different mana across runs before any Ice Block was used. Lower aggregate mana loss per kill does not establish learned resource conservation.

One control fixture at B failed before the first summon when its referee missed a positioning deadline. We reran it unchanged. All 12 scored fixtures passed the disposable account, character and item cleanup audit. Source digests, starting inventories, equipment, resources, sites, timeouts and absence of external hits were checked. All 2,274 scored commands replayed exactly. No fight timed out.

## What the reviewer could see

Removing the new column reproduces the [previous blind input](../third/review.json) exactly. The 27B model saw the [parent program](../second/Frost.py.txt), its own earlier hypothesis and measure, and all eight of that program's longer histories. The task was to improve overall performance. No new human advice or test metrics were supplied. All 1,345 original commands replayed before inference.

The [history index](../../../../src/wowswarm/evaluation/skill_review.py) now reports gross observed increases and decreases in health, power and money, successful item uses by command, and net inventory changes by item entry where both snapshots exist. This covers successes too. Sampling at decisions can miss fluctuations in between. A successful start receipt alone does not prove consumption.

In all eight histories the first preparation started and ended at 1,938 mana. The additional evidence in each row was `{"power_lost":445,"power_gained":445,"item_uses":{"drink":3}}`. The older recordings lack stock counts. The [updated fixture](../../../../tests/server/rotation_series.py) records inventory alongside each new resource snapshot, outside the state supplied to the scripts.

## What it chose

The [review log](review.json) contains the inputs, requests, settings and compact tool results. Qwen3.8 27B inspected four combat records, requested the preparation function, edited combat, then submitted the first draft. Two intervening calls produced no tool request, one hit the output limit. Six calls took 578 seconds. The [plan](plan.md) uses the larger generation budget from the start, so comparisons with the earlier review involve a second difference. Offline replay reproduced both reviews byte for byte.

The [submission](Frost.py.txt) moved Ice Block immediately below Counterspell and raised the health threshold from 25% to 40%. The reviewer predicted that earlier protection could prevent a death. It cited event 14, a fifth fight that started with 182 mana. At step 61 the mage had 428 of 1,110 health, 94 mana and an enemy at 87% health. The proposed command changed from basic to Ice Block. The recorded mage already cast Ice Block 6.6 seconds later and died about 24 seconds after that cast.

The explanation overstates replay support. Of 1,196 recorded combat decisions, 60 changed from basic to Ice Block and six from Scorch to Ice Block. Those 66 changes span only eight fights, all of which already included a successful Ice Block. Of the four cited deaths, only events 14 and 28 had a changed decision. Once the spell launches, its cooldown invalidates the later alternatives. Replay establishes a timing change, not 66 extra opportunities to survive.

## How to read the results

Six pairs used isolated disposable level 40 Frost mages, one fresh character per arm and site. Each had identical equipment, two food and three waters. The two programs faced Highland Striders at A/B, River Crocolisks at C/D and Cave Yetis at E/F. Each got up to six consecutive fights without a refill or reset. Combat allowed 120 seconds and transient stuns. Preparation and recovery each allowed 40 seconds. Enemy levels, stuns and damage rolls can vary across arms.

The [fight records](fights.csv) count a kill only with a dead target and a living mage. Count series seconds once per site and arm, including all downtime and fixture overhead up to termination. Mana losses sum downward server updates, including possible depletion on death. Listed base costs use launched spells. Both include unsuccessful fights. The [drink records](drinks.csv) report time and net mana until the next decision, including passive regeneration. The [Ice Block records](blocks.csv) include the first later observation without the buff, at least one second after the cast.

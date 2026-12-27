# Third blind Frost mage review

**Keep the previous revision.** The model changed combat timing and saved no drinks. Throughput was close, but the new program finished fewer fights and every run ended in death.

| Six paired sites | Previous revision | New revision |
| --- | ---: | ---: |
| Kills | 27 | 25 |
| Deaths | 4 | 6 |
| Full six-kill series | 2 | 0 |
| Kills per minute | 1.434 | 1.415 |
| Elapsed seconds | 1,129.32 | 1,060.34 |
| Drinks before combat | 18 | 18 |
| Drinks after combat began | 0 | 0 |
| Observed mana loss per kill | 1,217 | 1,240 |
| Listed spell cost per kill | 1,134 | 1,172 |

Both arms won all 18 initial fights across pulls one to three. Under the new program, observed mana loss per kill was lower on those fights (1,050 versus 1,133). On pulls four through six, Evocation was on cooldown every time. Each arm attempted 13 late pulls. The parent won nine and the revision seven. Observed mana loss per late kill rose from 1,384 to 1,730.

The parent completed both crocolisk series, while the revision died on fight five in both. The revision earned two more kills than the parent on one strider site and tied on the other three sites. These six pairs cannot establish a general survival rate. No scored fight was censored by timeout, a stun or outside assistance. All 12 series passed source digest, fixture and temporary account cleanup checks. All 2,199 scored commands reproduced in replay.

## What the reviewer saw

Qwen3.8 27B reviewed all eight long series of the [previous revision](../second/Frost.py.txt), including the two additional trials that allowed the character to play through stuns. That gave it 118 activities across 42 fights, with 34 kills, four deaths and four unfinished fights. The program reproduced all 1,345 recorded decisions before inference. The model received its own previous hypothesis and measure, an index with before and after states, the three current functions, the ordinary typed API and the standard tools for inspecting the underlying traces. We gave it no human feedback, comparison or desired metric.

The [protocol](plan.md) records the change to the generation budget after nine calls. The [review log](review.json) records the input, tool requests and settings. The first inspection covered fights starting at 891, 182, 44 and 87 of 1,938 mana. The first attempt to edit preparation ended mid-string and failed parsing. No human repaired a draft.

## Live comparison

Each site used a new disposable level 40 Frost mage per arm, with the same equipment, three drinks and two food. The [live fixture](../../../../tests/server/rotation_series.py) summoned one enemy at a time, with no reset of supplies, health, mana, cooldowns or buffs within a series. A kill requires a dead target and a living character. Enemy level, critical hits and control effects can vary across runs. These are new trials on familiar enemy types.

Both arms used the previous supplementary settings throughout. Repeated stunned receipts can pass and the per-fight limit is 120 seconds. The previous primary trial cut off fights after four repeated cast failures and capped combat at 90 seconds. Use this trial's newly run parent for direct comparisons.

The [fight records](fights.csv) include all observed mana updates. The [drink records](drinks.csv) count distinct items with successful start receipts. Each drink's gain is the change until the next decision and can include passive regeneration. Times include standing up and polling. A drink during recovery after the first fight counts as a later drink.

Count series time once per site and arm. Kills per minute includes preparation, recovery, combat and referee overhead, with no additional penalty after death. Observed mana loss sums all downward changes, including shields and possible zeroing at death. Listed spell cost sums base prices for launched spells, including buffs. These measure different aspects of mana usage. We count costs incurred on failed attempts in both measures.

## What changed

The reviewer queried the profile and inspected four late combat records. It never inspected the individual preparation actions. The activity index showed opening preparation beginning and ending at full mana. It showed the number of commands, duration and first command, but the drinks between the buffs required opening the underlying record. The skill code and the general food and drink API descriptions were in the initial prompt.

After the incomplete edit, the model drafted a recovery change that would wait below 30% mana if nothing else was available. That changed 14 of 45 replayed recovery decisions. It then drafted and submitted a [combat change](Frost.py.txt). The one-function protocol keeps drafts independent. The submitted program has exactly the parent's preparation and recovery logic. All 12 calls together took 966 seconds. Replaying the saved exchanges reproduced the submission byte for byte.

The reviewer said the parent put basic attacks ahead of Ice Block. In fact both Ice Block and Evocation already came before basic attacks. The submitted code raised the Ice Block health threshold from 25% to 30% and the Evocation mana threshold from 100 to 300 points. It also moved both spells ahead of damage spells, leaving Counterspell first.

### Checking the explanation

At the cited decision (event 14, step 66), health was 324/1,110 or 29.2%. The available actions were Ice Block, basic and wait. Offline replay against the same 1,196 combat decisions isolated the effect of each change. The diagnostic variants were never shown to the model or run live.

| Replay variant | Changed decisions | Cited decision |
| --- | ---: | --- |
| Priority change only | 4 | basic |
| Ice Block threshold only | 26 | Ice Block |
| Both thresholds alone | 26 | Ice Block |
| Submitted revision | 33 | Ice Block |

Of the 33 changes, 26 replaced basic attacks with Ice Block, three replaced Scorch with Ice Block and four replaced Frostbolt with Evocation. A replayed change does not establish that it could avert the death. Casting the first time changes which actions will be available later.

## What happened on the fifth pull

The parent used Evocation during fight three at all six sites. The revision used it during fight two at four sites and during the ensuing recovery at the other two. Median mana at the start of fight three improved from 219 to 1,938. The improvement was short lived. At the end of fight four, median remaining mana was 8 on the revised mages.

The [cast comparison](casts.csv) evaluates both programs on identical recorded combat states. At four of the six revised Ice Block decisions, the parent would have requested basic melee. Only one of those four mages won that fight. This establishes that the revision was exercised. Replay cannot tell us what the parent would have achieved from those states.

Every revised mage entered fight five with 7–87 of 1,938 mana, no drinks and 378–449 seconds left on Evocation. All six cast Ice Block. The effect was observed and the target's displayed health percentage stayed unchanged over the roughly ten seconds of protection. At the first decision after protection ended mana was 92–151, below the listed cost of even one Frostbolt (160). Five died during that fight. The sixth won with 17 HP and died on fight six.

For example, the revised mage at site B opened fight five at full health with 44 mana. At 40.26 seconds it cast Ice Block at 278 HP, 40 mana and target health 33%. It paid 15 mana, then repeatedly requested basic attacks during protection. At 50.30 seconds Ice Block had ended. The mage still had 278 HP, now had 97 mana, and the enemy was still at 33%. Two Scorch casts later the enemy was at 5%. The mage died at 62.55 seconds.

## What the index hides

In the prior histories, preparation went from full to full mana while using three separate drinks. On the first recorded run at A the first drink began at 1.30 seconds, then the mage stood up and cast Frost Armor. The second began at 7.51 seconds. It stood up again and cast Mana Shield. The third began at 9.41 seconds. Each start had a distinct item ID. At each of these decisions the only available options were drink, wait and done. The skill selects drink whenever available after its higher-priority checks.

A useful next test would add a generic inventory delta to every indexed activity and keep the review instructions unchanged. This would expose the cost of successful actions even when health and mana finish where they started. The underlying action histories were accessible in this review, so a missing index field is one plausible cause of the oversight. The experiment did not isolate that cause.

# Blind review of a successful Frost mage

The revision improved kills per minute by 19.3% and finished faster at all six sites. Both scripts survived all 18 pulls. Both spent all three drinks before the first pull every time. The revision missed the combined goal and its own mana prediction.

| Script | Kills / deaths | Total seconds | Kills/min | Combat seconds | Drinks | Drink seconds | Median mana after fight 2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Original | 18 / 0 | 399.54 | 2.70 | 310.39 | 18 | 51.20 | 383 |
| 27B revision | 18 / 0 | 334.92 | 3.22 | 246.56 | 18 | 50.70 | 219 |

| Enemy | Sites | Original seconds | Revised seconds | Original kills/min | Revised kills/min |
| --- | --- | ---: | ---: | ---: | ---: |
| Highland Strider | A and B | 135.65 | 108.49 | 2.65 | 3.32 |
| River Crocolisk | C and D | 135.35 | 118.31 | 2.66 | 3.04 |
| Cave Yeti | E and F | 128.54 | 108.12 | 2.80 | 3.33 |

On the four held-out pairs, throughput rose from 2.73 to 3.18 kills per minute. The model wanted more than 739 mana after the second fight and at least 500 through later fights. Five revised runs ended fight two with 219–334 mana. The sixth used Evocation during that fight. All six fell below 500 at some point.

Both scripts drank after casting defensive spells, replacing 305, 60 and 80 mana in separate stops. The small difference in drinking time comes from identical commands waiting for resource updates. A combat-only edit cannot change those initial decisions. Each revised series used Evocation once. Three enemies and then a fresh character leave its longer cooldown untested. This is evidence for faster short fights, with no demonstrated reduction in supply use or assurance of survival over extended play.

## What the model changed

We asked Qwen3.8 27B to find the most significant opportunity to improve overall performance. It saw two live three-kill sessions, the three functions, the typed API and the usual interactive tools. Neither the objective metrics nor a suggested change appeared in its instructions. The [review record](review.json) includes the initial messages, tool requests, compiler feedback and draft comparisons. The [protocol](plan.md) was written before inference.

The model inspected four fights. It never opened preparation or recovery details, asked for its character profile or requested a prediction. One turn exhausted 8,192 tokens without a tool call. The compiler rejected a comparison inherited from the original script. The next edit used `s.power_points` for the absolute threshold. Its Fireball draft changed 26 of 59 combat decisions in replay. Its [submitted revision](Frost.py.txt) prioritized Arcane Missiles and changed 24. It left preparation and recovery untouched. The six calls took 228 seconds in total. Replaying the saved tool exchanges reproduced the submission byte for byte.

The model correctly counted Arcane Missiles as available in 28 of 59 decisions. It described this as “free damage.” Readiness only establishes that casting is possible. The profile tool listed 410 base mana for rank 5 Arcane Missiles and 160 for rank 7 Frostbolt. The index did not include prices. At site B the revised mage opened with two Arcane Missiles casts. Mana went from 1,938 to 1,528 to 1,118 and the server reported damage from spell 8418. Replay verified command changes but supplied no new outcomes for a spell the original never cast.

## Setup

The [older series](../series/README.md) lacked several inputs needed for exact replay. We collected two fresh Highland Strider histories with the [identical original program](../series/Frost.py.txt). All 21 preparation, 59 combat and five recovery decisions replayed exactly. We reserved the histories for review and collected new scored runs. The reviewer saw neither River Crocolisks nor Cave Yetis.

The [live fixture](../../../tests/server/rotation_series.py) used disposable level 40 Frost mages against one level 30–31 enemy at a time, with three drinks and two food per series. Characters carried resources, buffs and cooldowns between fights. We reversed arm order within each enemy type and used fresh characters at each site. Server rolls were independent. The original ran in two groups of three and the revision in one group of six. No model ran inside combat.

In the [fight records](fights.csv), count series seconds once per site and arm. Drink time runs from a successful drink start to the next decision, including standing and the polling interval. Mana gained over this interval can include passive regeneration. Kills require a dead target and a living mage. Damage event counts are distinct from cast launches. A channel can land several ticks.

All 12 scored series passed fixture and temporary account cleanup checks. Another NPC landed 366 damage across two fights in one additional site F control. We excluded it and repeated it unchanged. The original faced eleven level 31 enemies and the revision ten. The rest were level 30. No scored series timed out. The lowest health recorded at a kill was 851/1,110 in the control and 1,110/1,110 in the revision.

All 356 scored commands reproduced under their own scripts. The original launched 75 Frostbolts and issued 54 basic attack commands. The revision launched 34 Arcane Missiles and seven Frostbolts, and issued four basic attack commands. The revision saved 63.83 seconds in combat out of 64.62 seconds saved overall. The observed benefit came from combat speed. There was no change to the logic that spent the supplies.

A follow-up should let the reviewer inspect these live outcomes and compare spell costs before submitting again. Test longer series that continue while Evocation is on cooldown. Keep the original skills available and avoid telling the model which phase to edit.

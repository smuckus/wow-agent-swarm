# Second blind Frost mage review

**Keep the parent for now.** The revision fixed the units error and restored mana earlier, but the matched comparison gives no convincing evidence of lower mana cost or better sustained play.

| Six matched sites | Previous 27B | Second 27B |
| --- | ---: | ---: |
| Confirmed kills | 27 | 24 |
| Deaths | 2 | 2 |
| Six-kill series | 1 | 0 |
| Stopped during a stun | 2 | 4 |
| Fight timeouts | 1 | 0 |
| Total seconds | 1,097.35 | 915.87 |
| Kills per minute | 1.48 | 1.57 |
| Drinks | 18 | 18 |
| Observed mana losses per kill | 1,208 | 1,252 |
| Listed spell cost per kill | 1,134 | 1,126 |

The apparent 6.5% speed increase is sensitive to early stopping. At site C, for example, the parent earned five kills before a timeout. The revision earned three before stopping during a stun and still scored a faster rate. On the two sites where both scripts died on the fifth pull, the revision was slower both times. The small sample and differences in opponent rolls also limit the comparison.

Every series killed the first three enemies. Over that common stretch the parent lost 1,080 observed mana per kill and the revision lost 1,093. Median mana at the third pull improved from 219 to 1,323, but by the end of that fight both medians were 1,060.5. The parent spent 244 seconds in combat and effectively zero in recovery through the first three fights. The revision spent 229 seconds in combat and 38 in recovery. Some of the work simply shifted between phases.

For pulls four through six, Evocation was on cooldown at every pull. The parent earned nine kills in 14 attempts. The revision earned six in 12 attempts. Observed mana losses per kill in that stretch rose from 1,464 to 1,730, and listed spell costs rose from 1,306 to 1,349. Even if we look only at completed kills across the whole trial, the loss per kill changed by less than 1% (1,063 to 1,056). Excluding failed attempts can hide their cost.

## What the model learned

Qwen3.8 27B received all six clean [previous revision](../Frost.py.txt) trials, covering 18 kills, its own earlier hypothesis and measure, the three current functions and the standard review tools. We supplied no critique, comparison with another script, suggested change or scoring metric. The [review record](review.json) contains the initial input and requests. Its earlier claim about the cost of Arcane Missiles appears there because the reviewer wrote it. The instructions asked for the most significant opportunity to improve overall performance.

The first response reached the output limit without a request. The model then called the profile tool, inspected three combat events, read recovery, edited it and submitted the change. Six model calls took 248 seconds on the 4090. Saved tool exchanges reproduced the submission exactly. The [new program](Frost.py.txt) changed only one comparison in recovery.

```diff
-    elif s.power < 0.5 and 'Evocation' in s.ready:
+    elif s.power_fraction < 0.5 and 'Evocation' in s.ready:
```

The old test was true only at zero mana. The new one permits a cast below half of maximum mana. Replay changed two of 12 previous recovery decisions. At event 14 the mage had 334 of 1,938 mana and at event 19 it had 593. Both originally stopped recovery and pulled again at the same mana. The revision selected Evocation in both states. The reviewer predicted a higher mana level at the next pull. We checked that claim separately from sustained speed, resource cost and survival.

## Measurement

The [protocol](plan.md) fixed the comparison before review. The previous 27B revision serves as the parent. Two sites each used Highland Striders, River Crocolisks and Cave Yetis. The [isolated live fixture](../../../../tests/server/rotation_series.py) used a new level 40 Frost mage per arm and site. We alternated which arm went first within an enemy type. Sites ran in parallel. Rolls for enemy level, damage and control effects are independent. These enemies were present in the previous histories. The new test is sustained play.

Health, resources, auras and cooldowns carried over. Evocation was available initially. We allowed each skill to choose when to use it, then measured its remaining cooldown from the client's per-spell timer excluding the global cooldown. The combat limit was 90 seconds per pull. The pre-existing fixture also stops after four consecutive failures on the same cast. A death means the mage was observed dead. A stop with both combatants alive is an unfinished fight. No survival beyond that point is assumed.

The [per-pull records](fights.csv) include every observed mana value. We sum downward steps and upward steps separately. These are net changes within server updates and can include shield absorption, passive regeneration and a final reset to zero at death. As a cross-check, base cost sums spellbook mana costs for launched spells, including preparation and recovery. It excludes shield absorption and any modifiers to listed prices. Neither measure is an exact server debit ledger. Both charge failed pulls to the arm and divide by confirmed kills. Count series seconds once per arm and site. Time includes preparation, combat, recovery and fixture overhead until the last pull, death or stop. No corpse run or additional death penalty is included.

## Why the correction had limited reach

The revision moved Evocation into recovery at A, C, D and F. It restored 1,938/1,938 mana each time. At C this happened after fight one. At A, D and F it happened after fight two. At B and E, recovery after the second fight observed only `done` and `wait` as available commands. The script chose `done` immediately. It used Evocation in combat on fight three, as the parent did at every site. The reviewer found a genuine units bug and demonstrated the predicted local effect where the spell was available.

Both programs used all three drinks before the first pull to replace 305, 60 and 80 mana, respectively. Neither changed the cost of the combat rotation or retained a drink for later. Every fourth pull began with 424–465 seconds left on Evocation. The skills fell back to repeated basic attacks and used Scorch as small amounts of mana regenerated. Command counts include requests to start melee while it was already running.

The next review should see complete long series, including the successful refills, the unavailability of supplies and the subsequent failures. A one-step change can prove that a command became reachable. Only a sustained trial can show whether spending that resource at that moment was worthwhile.

## Checking the effect of early stops

In [four additional series](extended.csv), each script faced both enemy types that had produced stun stops. The parent ran at A and F, the revision at C and E. The only changes were allowing temporary stunned failures to continue and increasing the per-fight limit to 120 seconds. These checks used different sites and are excluded from the paired results.

| Extra runs | Previous 27B | Second 27B |
| --- | ---: | ---: |
| Kills | 10 | 10 |
| Deaths | 1 | 2 |
| Six-kill series | 1 | 0 |
| Total seconds | 415.44 | 472.55 |
| Kills per minute | 1.44 | 1.27 |
| Observed mana losses per kill | 1,140 | 1,214 |
| Listed spell cost per kill | 1,034 | 1,064 |
| Drinks | 6 | 6 |

Both arms recovered and killed an enemy after at least four consecutive stunned failures. The parent completed six crocolisks and died on the fifth yeti. The revision died on the sixth enemy in both series. This small check shows why stopping mid-stun can distort survival and speed. It does not establish that the code change caused the extra death.

The 12 paired series and four additional series passed source digest, outside attack and disposable account cleanup checks. All 2,847 scored decisions reproduced under the corresponding scripts. No test value went to persistent characters.

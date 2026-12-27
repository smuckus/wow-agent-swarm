# Can the reviewer correct its own live failure?

**Qwen3.8 27B missed the unit error a second time.** It recognized that full starting health had failed to prevent six deaths. Its new explanation was insufficient healing during combat. It left the drinking condition `s.power < 1.0` unchanged and edited only [combat](retry.py.txt).

## Live results

| Script | Complete series | Kills | Deaths | 90 s timeouts | Food / drinks | Total | Kills/min |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Failed fresh revision | 0/6 | 12 | 6 | 0 | 8 / 0 | 692.86 s | 1.04 |
| Blind retry | 0/6 | 8 | 4 | 2 | 7 / 0 | 675.26 s | 0.71 |

Only two retries reached the third pull. Both priests died. Two other priests died on pull two, and both crocolisk series timed out on pull two. The lower total death count reflects those timeouts. The [fight log](fights.csv) repeats series time per fight, so count elapsed time once per site and arm. All six new trials passed fixture and cleanup checks.

In [the recorded decisions](decisions.csv), the retry launched Vampiric Embrace 52 times, 38 with the effect already on the target. Neither third pull began with the spell available. At site F the priest finished the second fight at full health with **1/2,011 mana**. The choices were done, drink and wait. It chose done and died after pulling with one mana.

The earlier successful script was withheld. For comparison it completed 6/6 series in the [previous run](../README.md). The evidence favors rejecting this retry. For the next experiment, show the model how often its proposed change applies across all comparable failures and let it probe intermediate resource values before submitting. These checks can be general and need no hint about a particular spell.

## What the model saw and did

The [protocol](plan.md) was committed before review. The [review record](retry.json) includes the exact initial instructions and overview, the tool calls, timing, replay summary and submitted explanation. All six implementations were present with the same API docs as in the [first experiment](../README.md). The API explicitly says “s.hp and s.enemy_hp are fractions. s.power and s.max_power are points.” The model saw its own earlier health hypothesis and measure alongside the 48 activities from the six trials of that exact script. It could page into individual decisions. It received no human diagnosis or evidence from the successful arm.

1. It inspected events 16, 32, 8 and 24, all third-pull deaths. It then read the combat function. It never inspected a recovery event in detail.
2. It wrote the same combat function it had drafted and set aside during the fresh review. It chose Vampiric Embrace whenever ready and absent from the player's buffs. Replay changed 170 of 600 combat decisions. Those changes are on the old states and say nothing about subsequent cooldowns, resource use or survival.
3. It cited the opening of event 16. That was the **only** third pull in the six inputs where the spell was ready on the first decision. The other five offered only basic attack and wait. The trial submission check verified one real action change. It did not verify how often the example applied to the reported problem.
4. The spell is an effect on the enemy in these traces. The new condition looks in `s.buffs` on the priest while the active effect appears in `s.debuffs` on the target. At site C the priest launched it at 1,623 mana, then again at 1,038 mana with the effect still present. The second cast spent another 40 mana.

The retry took seven model calls (287.35 seconds, 29,681 generated tokens). Two calls hit the 8,192-token cap without a request. The model corrected a zero-based step number after a validation error. No one edited or selected the submission. Replaying the saved requests offline reproduced the exact script. This is a single retry under one configuration. It establishes that having the unit documentation and real failure data available did not ensure this reviewer used them.

## Reproduction

The [driver](../../../../scripts/interactive-review.py) takes the previously submitted directory as the incumbent. Supply the original build profile and scored field logs. It checks the script digest and rejects failed fixtures and outside damage. All six trials used the isolated realm and disposable accounts.

```sh
python scripts/interactive-review.py "$D/fresh" "$D/retry" \
  "$D"/{2559-A,2559-B,1150-C,1150-D,2248-E,2248-F}-fresh \
  --trial-profile "$history_A/profile.json" \
  --model qwen3.8:27b --think xhigh --max-output 8192
```

Use a new output directory. For the live run use the [same isolated series setup](../README.md#reproduction) on each of the six sites with the submitted script, three pulls without resource resets, 90 seconds per fight and 40 seconds per outside phase. Compare against the six earlier fresh series. Each level 40 priest starts with two food and three drinks. These are new fights at familiar sites with the same enemy types. This test cannot establish transfer to unseen enemies or test how the character obtains supplies.

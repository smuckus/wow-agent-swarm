# Blind Shadow priest review with the typed skill API

**The retry fixed the mana bug without a hint and won every series.** The fresh review confused food with drink. The compiler-feedback continuation corrected two errors, then submitted a different edit that also confused the resources. It won all six series despite failing the separate resource checks below.

| Script | Completed triples | Kills | Deaths | Food / drinks | Total seconds | Kills/min |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Original control | 0/6 | 12 | 6 | 0 / 0 | 539.00 | 1.34 |
| Fresh typed review | 1/6 | 13 | 5 | 9 / 1 | 625.79 | 1.25 |
| Feedback continuation | 6/6 | 18 | 0 | 2 / 7 | 426.09 | 2.53 |
| Earlier failed revision control | 0/6 | 12 | 6 | 6 / 0 | 672.74 | 1.07 |
| Typed retry of that revision | 6/6 | 18 | 0 | 6 / 12 | 510.43 | 2.12 |

The [90 fights](fights.csv) and [recovery calls](recovery.csv) cover 30 scored series. There were no scored timeouts. All passed script digest, external damage and disposal checks. One additional setup timed out entering the world at site B before any fight. It was rerun with the unchanged continuation script. On A/C/E the original control ran before the fresh and continuation trials, and the earlier failed revision ran after its retry. On B/D/F the respective controls ran in the opposite order.

The fresh script's 75% health threshold triggered a drink only once, at the single site where it won. Its five losses began the last fight with 26–145 mana. The continuation drank below 90% health, triggering a drink after the first fight at all six sites. Its third pulls started with 983–2,011 mana. The retry drank twice per series and started its third pulls with 1,761–2,011. All 12 drinks restored full mana before preparation.

## Independent reviews

The [frozen protocol](plan.md) keeps the system instructions, model and inference budget from the previous reviews. The initial input comparison allowed only the API descriptions to change. Both new reviews picked `recover` on their first edit. Neither received a compiler error. They are evidence about the experience of using the [typed API](../../skill-api.md), including its documentation. They cannot isolate the effect of compiler feedback.

* **[Fresh](fresh.json)** started from the original six functions and the same two mixed histories. On turn one it changed all four recovery decisions. On turn two it submitted the [script](fresh.py.txt), predicting that eating would restore power. It had correctly identified resource depletion. Its script drinks when health falls below 75% and eats when power falls below 75%. Both tests are type-correct. The API states that eating and drinking wait for their effect, but does not specify which resource each restores.
* **[Retry](retry.json)** started from its own [earlier failed revision](../fresh.py.txt), the original hypothesis and measure, and the same six failed trials as the [untyped retry](../retry/README.md). It inspected recovery events 7, 15, 31 and 47 and read the function. It explicitly diagnosed a comparison of raw points with 1.0. Its [one-line change](retry.py.txt) was to compare `s.power_fraction < 1.0` instead. Replay changed 12 of 20 decisions. It submitted on turn five. The earlier untyped retry had changed combat and achieved eight kills with no completed series.

## Compiler feedback

Neither independent review triggered a type error, so the [continuation](continuation.json) used the preplanned diagnostic. The driver replayed exactly the first two requests from the older 27B fresh run. It stopped reading old requests when the checker rejected the combat edit on turn two for looking for Vampiric Embrace in the priest's buffs. Everything after this was generated live by the same model. It received the normal tool error without extra instructions.

* The preparation draft on turn four changed no decisions. The next combat draft checked Weakened Soul instead of the target's effect and used an illegal fallback. On turn seven it corrected the fallback from `done` to `wait` in direct response to the error. By turn nine it also checked Vampiric Embrace in the correct target effects set.
* On turn eleven it selected the [recovery draft](continuation.py.txt) from turn eight. Its submitted explanation said “Drinking between pulls restores HP”. It drank below 90% health and ate below 50% mana. The corrected combat changes belonged to separate drafts and were never applied to the live priest.

### Separating resource understanding from chance

All three submissions were replayed on the [same 20 recovery observations](cross-replay.csv) from the earlier failed revision. Twelve had full health, missing mana and a drink available. The retry chose drink in 12/12. Both other scripts chose done in 12/12, including at 34/2,011 mana. This only compares single decisions on real states. The retry had seen the records during review.

The mixed histories had no examples of food or drink consumption. The retry histories did contain examples of food restoring health while power was still low. The game also regenerates resources while waiting, so a small increase in the other resource does not establish the item's effect. The difference between sessions cannot establish which input caused the improvement. A useful next comparison would expose factual item effects alongside the commands, keeping thresholds and action selection entirely up to the reviewer.

An additional offline check used the same level 40 profile, Shadowform, both supplies, 2,011 maximum mana and the fixture's normal readiness calculation. Each cell is the first command returned on a synthetic state. No healing or future state was simulated.

| Health | Mana | Fresh | Retry | Continuation |
| ---: | ---: | --- | --- | --- |
| 100% | 100% | done | done | done |
| 25% | 100% | done | eat | done |
| 100% | 25% | done | drink | done |
| 25% | 25% | drink | eat | drink |

### Next experiments

* **Frost mage preparation.** The [earlier series](../../series/README.md) used three drinks before the first pull. The class fixture already works. Test whether reviewing successful but inefficient play cuts preparation time and waste while preserving survival. Vary supply counts and starting buffs.
* **Arms warrior.** Use the existing live class fixture to test whether resource management transfers to a build with rage and no drinks. Score consecutive kills, time, deaths and verified landed abilities. The reviewer currently assumes Shadow filenames, so adapt its input and output paths before changing builds.
* **Interrupt timing.** Add a caster opponent and record cast windows, interrupts and damage taken. Include opponents that do not cast. Save the enemy casting flag per decision so offline replay can reproduce it.
* **Repair or blocked reward.** Extend town skills with the missing inventory and merchant actions, then test held-out vendors or reward dialogues. Verify durability or the server reward and record item losses.

## Reproduction and limits

The model was Qwen3.8 27B Q4_K_M, digest prefix `aaee06c39dcf`, at xhigh effort and temperature zero on one RTX 4090. Each session allowed 24 calls with 16,384 context and up to 8,192 generated tokens per call. Trial results never entered another reviewer session. Each frozen submission was checked against its source digest and reproduced offline from the tool log. The JSON records preserve the API descriptions, tool requests and compiler responses. Timing totals exclude replayed requests.

| Review | New model calls | Seconds | Generated tokens | Calls hitting limit |
| --- | ---: | ---: | ---: | ---: |
| Fresh | 2 | 147.15 | 12,589 | 0 |
| Retry | 5 | 262.55 | 26,544 | 1 |
| Continuation | 9 | 457.12 | 47,325 | 3 |

For the exact prompt, use commit `195f957`. The food and drink documentation was clarified after inference. Run the [driver](../../../../scripts/interactive-review.py) with the archived original scripts, the same mixed histories and the earlier reasoning output directory as D. Use new output paths.

```bash
opts=(--model qwen3.8:27b --think xhigh --max-output 8192)
python scripts/interactive-review.py "$original" "$out/fresh" "$history_A" "$history_C" "${opts[@]}"
python scripts/interactive-review.py "$D/fresh" "$out/retry" \
  "$D"/{2559-A,2559-B,1150-C,1150-D,2248-E,2248-F}-fresh \
  --trial-profile "$history_A/profile.json" "${opts[@]}"
python scripts/interactive-review.py "$original" "$out/continuation" "$history_A" "$history_C" \
  --replay-until-error "$D/fresh" "${opts[@]}"
```

Use the [isolated series setup](../README.md#reproduction). Each site and script gets a new level 40 priest with two food, three drinks and no resets between fights. A/B use Highland Striders, C/D River Crocolisks, E/F Cave Yetis. The latter two enemy types were unseen in the mixed histories. All three were in the retry data. Kills require observing the selected target dead while the player survives. Count series time once per site and script, including preparation, recovery and opponent setup but excluding character creation and corpse runs. No candidate was deployed. This is a small controlled test with one generation per condition.

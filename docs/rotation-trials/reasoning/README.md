# Blind Shadow priest review with Qwen3.8 27B

## Live comparison

**Only the review with the earlier failed draft fixed the deaths.** Both sessions chose `recover` without a hint. The fresh review restored health and missed mana depletion. Its priest began every third fight at 1,137/1,137 health with just 26–108 of 2,011 mana, and died every time. The other review identified both problems. Its priest drank to full twice per series and sometimes spent mana on preparation before pulling.

| Script | Three-kill series | Kills | Deaths | Food / drinks | Third-pull mana | Recovery | Total | Kills/min |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Original | 0/6 | 12 | 6 | 0 / 0 | 34–153 | 0.00 s | 539.08 s | 1.34 |
| Fresh review | 0/6 | 12 | 6 | 8 / 0 | 26–108 | 38.01 s | 692.86 s | 1.04 |
| Review with failed draft | 6/6 | 18 | 0 | 6 / 12 | 2,011 | 197.09 s | 493.24 s | 2.19 |

Each priest started with three Moonberry Juices (item 1645) and two portions of Fine Aged Cheddar (3927). The isolated server lists level 35 for both and 45 for Morning Glory Dew (8766), the next standard drink. The successful script reached 2,011/2,011 mana after all 12 drinks. This test measures how well the scripts use available supplies. It does not test acquiring them.

The successful revision finished 2/2 Highland Strider series and 4/4 held-out series (two River Crocolisk and two Cave Yeti). Each other script finished 0/2 and 0/4. All opponents were levels 30–31. There were no timeouts. The 18 scored series passed setup, source digest, external damage and temporary account cleanup checks. One additional series at D with the failed-draft review had outside damage to a crocolisk. It was excluded and rerun unchanged.

After live testing, we replayed all three scripts against the same [62 recovery observations](recovery.csv). Each reproduced its own actions. On all 14 observations immediately after eating, the fresh revision stopped and the successful revision drank. The offline [cycle probes](../../../src/wowswarm/evaluation/rotation_trial.py) test only empty and full power between fights. Both versions agree at those endpoints. Intermediate values would expose the difference.

## What each reviewer found

The [precommitted plan](plan.md) repeats the [Qwen3-Coder 30B experiment](../interactive/README.md). Both configurations saw the same two [mixed histories](../mixed/README.md) and six editable functions. The initial messages matched the earlier run byte for byte within each arm. The instructions asked for the most significant opportunity to improve overall performance. We supplied no diagnosis, activity, resource, command or successful example. Every edit triggered replay on the recorded states and the first eligible submission was frozen. Both sessions submitted on turn six of 24. Neither requested a one-step outcome prediction.

* **[Fresh review](fresh.json)** inspected the deaths and two earlier events, tried a combat change involving Vampiric Embrace (37 of 120 decisions changed), then submitted a [recovery change](fresh.py.txt). It blamed cumulative health loss. It tested `s.hp < 1.0` for eating and `s.power < 1.0` for drinking. Health is a fraction and power is an integer number of mana points. This priest could have one of 2,011 mana left and still skip drinking.
* **[Review with a failed draft](prior.json)** also saw the earlier blind coder's Shadowform change and its replay showing zero of 120 decisions changed. There was no critique. It inspected both deaths, drafted recovery and combat changes, then submitted [its recovery function](prior.py.txt). It identified the unavailable healing spells and near-empty mana. It checked `s.power < s.max_power` to decide whether to drink. It had no access to the other reasoning session or to any live comparison.

Both edits changed **all four** recorded recovery calls from `done` to `eat`. Those calls were the only observations from recovery in the original histories. Once the character eats, the next state has no counterpart in those records. The [live fixture](../../../tests/server/rotation_series.py) calls the function again on fresh state, revealing the difference. A replay check on the first changed command alone would have accepted either fix. It would be useful to let reviewers probe subsequent decisions with explicitly synthetic inputs, then require live evidence before promotion.

The earlier 30B coder's fresh combat change finished 0/6 series with six deaths and its prior-draft session never qualified for live play. Those are historical comparisons. We ran the original again here. Only one review per condition was generated. This does not establish how often either model would find a fix, whether seeing the failed draft caused the difference, or how well the approach works without supplies or on a different class.

## Hardware and cost

I chose [Qwen3.8 27B](https://huggingface.co/Qwen/Qwen3.8-27B) for its reasoning and agentic coding results and full GPU residency on this machine. The [local Ollama build](https://ollama.com/library/qwen3.8%3A27b) was Q4_K_M, digest prefix `aaee06c39dcf`, 16,384 context, temperature zero and xhigh effort. Ollama reported 100% GPU. Across 85 samples on the RTX 4090 the whole GPU used 20,468 MiB including other applications. We raised the per-call output limit from 1,536 to 8,192 for reasoning and JSON, so the comparison includes the different compute budget.

| Review | Model seconds | Generated tokens | Calls hitting limit | Other empty calls |
| --- | ---: | ---: | ---: | ---: |
| Fresh | 233.97 | 23,992 | 2 | 0 |
| With failed draft | 201.33 | 22,827 | 1 | 1 |

The model continued after the empty responses using the ordinary tool error feedback. No operator repair or setting change was needed. The JSON files retain tool calls, replay summaries and timing. The driver strips private reasoning before recording responses.

## Reproduction

Use the archived original functions, two histories and earlier expanded draft from the mixed experiment. Give each review a new output directory.

```sh
python scripts/interactive-review.py "$original" "$fresh" "$history_A" "$history_C" --model qwen3.8:27b --think xhigh --max-output 8192
python scripts/interactive-review.py "$original" "$retry" "$history_A" "$history_C" --model qwen3.8:27b --think xhigh --max-output 8192 --prior "$expanded"
```

The [driver](../../../scripts/interactive-review.py) can also take `--resume-from` with a saved review. It checks the initial prompt and reruns recorded tool requests before asking for any missing turns. Both completed reviews reproduced byte-identical candidate scripts offline this way.

Use the [isolated series setup](../mixed/README.md#reproduction) with mixed-history collection disabled. At A, C and E run original, fresh, then failed-draft review. At B, D and F run the reverse order. Each series starts a new process and disposable level 40 Shadow priest with the same equipment, 31 talent points, two food and three drinks. Allow 90 seconds per fight and 40 seconds per preparation or recovery. The harness supplies targets and handles positioning. Resources and cooldowns carry across three pulls. Count a kill when the selected target dies while the priest lives. Sum `series_seconds` in [the fight log](fights.csv) once per site and arm. This includes placement and cleanup, excluding character creation and corpse runs. No script was promoted to the swarm.

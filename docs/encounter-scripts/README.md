# Whole encounter scripts on Vukarara's recorded fights

An offline experiment with the same hunter, two deaths, and three local models. The first attempt used one function that branched on the encounter phase. None of the three models handled every phase correctly after two retries. The second interface asked each model to write one file with three functions. One model call produced the entire file per draft. Only the local interpreter ran at decision time.

## Final scripts

| Model output | Declined pulls out of 11 | Chose retreat out of 20 contacts | Changed exit out of 4 | Illegal commands in 468 synthetic cases |
| --- | ---: | ---: | ---: | ---: |
| [Qwen3-Coder 30B](qwen3-coder-30b.py.txt) | 0 | 5 | 3 | 87 |
| [Qwen3 14B](qwen3-14b.py.txt) | 11 | 1 | 3 | 0 |
| [Qwen2.5-Coder 14B](qwen2.5-coder-14b.py.txt) | 1 | 0 | 2 | 0 |

[All 35 later decisions](decisions.csv) are independent probes, including multiple decisions in the same encounter. The XP and death columns describe the original dispatched skills. A missing value means there was no matching fight or retreat transition. Exit numbers identify alternatives within one decision only.

* Coder 30B retreated at 7/137 and 8/137 HP in two fatal fights. It still approached at 30/120 HP on decision 61, which ended in death. It kept fighting in all 17 transitions that awarded XP. It never read the fight or retreat death forecasts in its combat function.
* Qwen3 14B rejected healthy enemies and retreated when the opponent was nearly dead. On decision 103 the enemy had 1% HP, and the actual player stayed and earned 65 XP.
* Coder 14B wrote a route scorer but its combat function never requested a retreat.

The staged sequence began at 23 yards against a weaker opponent. After the first swing, two additional enemies joined and player HP fell to 26/120. Each exit had the same length and separation gain. The safer side changed between legs. Coder 30B produced `shot → attack → attack → retreat → right → left`. It skipped a ready Raptor Strike. Qwen3 14B declined the pull. Coder 14B queued Raptor Strike, activated melee and kept attacking through the danger.

## Method and limitations

The local models used temperature zero, 8,192 context tokens, thinking disabled and a 2,304-token output limit. Each received summaries of the two deaths, including initial player and enemy state and the time series of actions, health and threat counts. Each model wrote a draft, revised twice using interface probes, then saw representative mechanical failures from a synthetic state sweep for one final review. The files here are those fourth drafts with trailing whitespace trimmed. The interpreter parses a bounded Python subset. It never imports or executes generated Python.

The sweep varied HP, distance, attacker count, death forecasts, ability readiness and active attacks. It covered pull and combat commands. It held other values fixed, including target level, so zero errors is limited to these cases. Coder 30B improved from 117 errors to 87, comprising 60 unavailable shots and 27 out-of-range melee attacks. These were development cases shown to the models. The sequence and the later historical decisions were withheld from the author. Archived decisions include forecasts and path previews but lack the complete spell readiness and swing state. The replay marks specials and existing attacks unavailable. The sequence uses simulated readiness and scripted health changes. None of these measurements establishes an improvement in actual survival.

## Reproduce

From the repository root in the project environment, run the following command with the original private archive. Change the script filename and use a new output directory per run. To generate new drafts, replace the `--script` option with `--model qwen3-coder:30b` or another installed model. The runner sends the summaries to localhost and stores each draft in the output directory.

```bash
python scripts/encounter-script-trial.py \
  ~/.local/share/wowswarm/benchmarks/credit.tD3vfwH5/Vukarara /tmp/encounter-check \
  --episode 1798341491589200820-9fa671433c8a4a20864fb7ad0cefb617-starter_failed.json \
  --episode 1798341689076281866-ee6d54832366479db81078074eab2853-starter_failed.json \
  --script docs/encounter-scripts/qwen3-coder-30b.py.txt
```

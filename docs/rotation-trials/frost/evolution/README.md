# Evolving a Frost mage rotation

## Experiment

Can a few dozen variations on a local script outperform the [Frost mage used for the sleep trials](../second/Frost.py.txt) over six consecutive pulls? Can selection outperform the average variation in the same family?

A human chose the available decisions. The [generator](../../../../src/wowswarm/evaluation/frost_evolution.py) varies thresholds for food, ordinary drinks and the last drink, two shields, Frost Nova and a mana reserve. It switches Frost Armor and Cold Snap on or off and permutes the priority of four damage spells. The template shares consumable rules between prepare and recover. It keeps a fixed fallback to basic attacks. This gives every variant a way to conserve resources. Success would show that measurement can tune such a policy. It would leave open whether an agent can discover the useful inputs or invent the policy structure.

The [runner](../../../../scripts/frost-evolve.py) uses seed 217 and no model calls. Every program passes the sandbox compiler and mechanical probes. Each worker runs a disposable level 40 Frost mage with identical gear, 1,110 HP, 1,938 mana, two food and three drinks. A separate invisible disposable referee summons one opponent at a time. Health, mana, cooldowns, effects and inventory carry over within the series. Combat has a limit of 120 seconds per pull and each outside-combat phase has 40 seconds. A failed phase, death or unfinished fight ends the series. The mage cannot see the pull number or the score.

1. Sample 16 policies uniformly. Run each once against Highland Striders and once against River Crocolisks. Rank by completed series, then total kills while surviving the kill, fewer deaths and finally kills per minute. Supply use has no weight.
2. Retain the top four. For each of 12 new policies sample two parents from those four, choose each setting independently from either parent and redraw it uniformly with probability 0.25. Reevaluate all 16 on fresh characters with reshuffled fields. Freeze the highest-ranked second-generation script.
3. Hold Cave Yetis out of selection. At each of the 32 sites, run the original, the frozen winner and an unselected reference on separate fresh characters in shuffled, approximately balanced order. The reference includes every first-generation policy twice, including any that went on to win. It measures how well the template works before selection. It does not isolate crossover from best-of-many selection. Server rolls vary across runs.

Only the isolated realm is used. The initial load pilot was discarded after underwater positions and unreliable lines of sight were found. The new fields were screened for dry terrain, paths and sight in both directions. Two training fields required relocation after interference. Validation used the same sites for all three arms, with invalid attempts archived. At site 26 an interrupted worker left an additional opponent. Restarting the isolated world cleared temporary summons before repeating the interrupted assignment. Gameplay deaths, timeouts and slow fights count. Only an audited fixture can be scored. The runner checks the initial resources and replays the recorded decisions against each program.

## Reproduction

Use the isolated server environment with the matching database, SOAP, client data and navigation settings. Prepare the input directory and export the variables from the [sleep trial instructions](../sleep/README.md#running-a-new-experiment). Skip the sleep command and run the following from the repository root with the project environment active.

```bash
python scripts/frost-evolve.py "$RUN" "$OUTPUT" --seed 217
```

Use a fresh output directory. Reuse it only to resume the same experiment. Each generation records its programs, parameters, field logs and ranking. Validation records the order and program assignments in `design.json`, with per-field outcomes and aggregate rates in `scores.json`.

## December 27 results

All 160 scored series had identical recorded starting resources. All 20,206 recorded decisions replayed against the corresponding program. The isolated realm had zero characters left after teardown. Interrupted workers needed separate cleanup of their temporary accounts.

| Stage and policy | All six | Kills | Deaths | Stalls | Kills/min | Drinks before first pull | Total drinks |
|---|---:|---:|---:|---:|---:|---:|---:|
| Initial generation | 17/32 | 164 | 14 | 1 | 1.61 | 10 | 72 |
| Second generation | 25/32 | 181 | 7 | 0 | 2.02 | 0 | 89 |
| Held-out original | 3/32 | 132 | 29 | 0 | 1.40 | 96 | 96 |
| Held-out unselected | 15/32 | 162 | 17 | 0 | 1.61 | 10 | 72 |
| Held-out selected | 30/32 | 190 | 2 | 0 | 2.29 | 0 | 96 |

The [selected script](winner.py.txt) was an unchanged survivor of the initial population. It finished all six when the original failed at 27 sites, tied at five and lost at none. Against the unselected reference it won on completion at 15 sites and tied at 17. This supports testing and selecting among variants. The experiment cannot establish a benefit from mutation or crossover. It tested single opponents and excludes outside interference.

The script deferred drinking until after the first pull, yet consumed every drink in every held-out series. Its last-drink threshold was 100% mana. This leaves room to improve supply efficiency. [Per-series data](series.csv) lists the pull number and phase of each drink in `used_at` with p for prepare and r for recover. Throughput is total kills divided by total gameplay minutes across workers.

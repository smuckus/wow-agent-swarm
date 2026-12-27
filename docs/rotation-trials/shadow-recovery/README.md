# Shadow priest recovery after two recorded losses

The [trial plan](plan.md) was committed at `afd7790` before asking the coder for a revision. The primary endpoint is three consecutive live kills with the priest alive. Each site pairs a fresh run of the [original three-phase script](../series/Shadow.py.txt) with the [saved revision](Shadow.py.txt). The two prior losses shown to the author are excluded from the scores.

## Primary results

| Opponent | Original series finished | Revised series finished | Original kills / deaths / timeouts | Revised kills / deaths / timeouts | Total seconds, original → revised |
| --- | ---: | ---: | ---: | ---: | ---: |
| Highland Strider | 0/2 | 2/2 | 4 / 2 / 0 | 6 / 0 / 0 | 123.71 → 167.45 |
| River Crocolisk | 0/2 | 2/2 | 4 / 0 / 2 | 6 / 0 / 0 | 190.93 → 163.90 |
| Cave Yeti | 0/2 | 2/2 | 4 / 0 / 2 | 6 / 0 / 0 | 172.54 → 164.60 |

The revision met the planned endpoint. It consumed one food and two drinks per series. Recovery took 199.74 seconds across all six series. In every run it ate and drank after the first kill, then drank after the second. That restored all 2,011 mana before the third pull. The new low-power shield branch never executed during recovery. The unmodified preparation function could still apply a shield before the second fight.

In the [36 primary fights](fights.csv), count series_seconds once per opponent, site and arm. The last decision target HP is sampled before that action. Kills and deaths are subsequent observations. The two original Strider priests died with no recovery actions between fights. All four original transfer priests were alive at timeout. The revised priests finished the held-out third fights in 12.20–13.30 seconds and had 971–977 HP left out of 1,137. Total time across both held-out enemies was 328.50 seconds for 12 confirmed kills against 363.47 seconds for eight within the deadline.

Opponent levels varied within template. The revision faced six level 30 Striders and the original faced two at level 30 and four at level 31. On held-out third pulls, three of four site pairs matched levels exactly, including both level 31 Crocolisks. These trials cover three pulls with supplies against individual lower-level enemies. They do not separate the benefit of eating from drinking, establish long-term efficiency, or show that a reviewer would choose this function unaided.

## Does a longer fight change the conclusion?

The [supplemental runs](longer-limit.csv) gave the original 90 seconds per fight at all four transfer sites using `WOWSWARM_ROTATION_COMBAT_SECONDS=90`. All four priests died in the third fight, after 52.18–70.39 seconds. They started that fight with 885–978 HP and 5–42 mana. This makes slow but reliable success unlikely in this setup. These were fresh encounters. The four earlier timeouts remain timeouts.

All 16 live series passed the fixture and cleanup checks, including verification that no test accounts, characters, owned items, mail or auctions remained. A passing fixture can contain player deaths.

## What the model saw

Qwen3-Coder 30B received the original interface, its prior code, client-observed talents and spells, and a uniform summary of all six rounds. The [review record](review.json) includes the instructions, summaries and validation counts. The local character profile is excluded to avoid distributing client data. The task named the function to change. It supplied no diagnosis, specific spell, threshold or recommended resource. The standard interface still defined the meaning of each field and the legal actions.

The [review tool](../../../scripts/revise-recovery.py) used temperature zero, context 8,192 and an output limit of 2,048 tokens. The single response used 296 tokens after a 2,979-token prompt. The first draft passed all 312 mechanical checks and was frozen before live evaluation. The model identified low mana and also blamed insufficient healing. It left both healing branches intact and added a low-power shield check, then eating and drinking when available. The shield spends mana. The code never checks whether food or water should be saved for later. The model's comments and code are preserved verbatim.

## Repeating the experiment

Use the existing isolated [rotation fixture](../series/README.md). Generate a new review from a recorded priest profile and the two original series with the following command.

```sh
python scripts/revise-recovery.py "$profiles/Shadow.json" \
    docs/rotation-trials/series/Shadow.py.txt "$new_output" \
    "$prior_A/Shadow.cycle.json" "$prior_B/Shadow.cycle.json"
```

To repeat the comparison without regenerating, place each saved script in its own directory as `Shadow.candidate.txt`. Select `tests/server/test_rotation_profiles.py::test_rotation_profile[Shadow]` with the series set to `cycle`. Change `WOWSWARM_ROTATION_ENEMY` and `WOWSWARM_ROTATION_FIELD` according to the table. Use a fresh process and result directory per cell and arm.

| Enemy entry | Opponent | Original first | Revision first |
| ---: | --- | --- | --- |
| 2559 | Highland Strider | A | B |
| 1150 | River Crocolisk | A | B |
| 2248 | Cave Yeti | C | D |

Before transfer, all Strider test processes exited. New processes read the files from disk and recreated the interpreter with no conversation or further inference. Each series used a new disposable priest and referee. The game server stayed up. A and B use the Shadow fields, C and D the separate Fire locations with the same priest build. The script digests for the original and revision are respectively `7bed233fd01aa9fbd48e19b7a2b789a1d28e5650a0a65a4626afbb59b359cd4d` and `befa074623a1dda1ae5fccae80c1c664d53cdf661e167ef23492070111de29c1`.

Each opponent was summoned temporarily at approximately 18 yards. The harness selected the exact target and handled facing and movement. Kills require a dead target and living player in game updates. Damage from other attackers invalidates the fixture. The level 40 priest started each series with the same equipment, 31 talent points, two food and three drinks. Health, mana, active effects and cooldowns carried between fights. Recovery ran only between pulls with a 40-second limit. The combat limit was 48 seconds per opponent. Test time includes opponent setup and cleanup and excludes character creation and corpse runs. No loot was collected.

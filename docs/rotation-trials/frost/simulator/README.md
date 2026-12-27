# Blind Frost review with interactive VMaNGOS trials

**The reviewer corrected a spell price and won its own six-fight trial. It failed to repeat that win in six fresh series.** Keep the incumbent. The strongest result is that the model responded to missing experimental evidence by designing a longer test, then changed its approach after a death.

## Independent checks

Each row includes six new characters. Compare each draft to the controls immediately above it. All 24 characters eventually died, every series counted, and no outside hits or timeouts affected the scores. The two sets reproduced 1,916 and 2,267 decisions respectively. Temporary accounts, characters and item cleanup passed the fixture audit.

| Program | Kills | Deaths | Six kills | Kills/min | Mana lost/kill | Water saved past pull one |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First controls | 25 | 6 | 0/6 | 1.581 | 1,230 | 0/18 |
| Draft 2, restrict Ice Barrier | 24 | 6 | 0/6 | 1.390 | 1,349 | 0/18 |
| Second controls | 25 | 6 | 0/6 | 1.299 | 1,287 | 0/18 |
| Draft 3, restrict Arcane Missiles | 25 | 6 | 0/6 | 1.319 | 1,302 | 0/18 |

- Draft 2 changed one of 77 preparation commands. At site B the mage had 569 mana, cast Mana Shield instead of Ice Barrier, pulled with 489 and died on fight four. Its control survived four fights. See the first [fight](fights.csv) and [drink](drinks.csv) records.
- Draft 3 changed combat decisions at all six sites. It gained one kill at B, lost one at D and tied at four sites. Median mana before fight five was 35.5 across six revised mages and 80 across the five controls that made it that far. Evocation was on cooldown in every fight after the third. See the second [fight](after-feedback/fights.csv) and [drink](after-feedback/drinks.csv) records.

The model predicted a saving of about 300 mana per kill. In the opening 18 fights per arm, Arcane Missiles casts fell from 37 to 19, but Fireball went from zero to 15 and Frostbolt from four to 21. Listed base cost per kill fell by only 74 points (1,100 to 1,026). Observed loss actually rose by 35 points (1,126 to 1,160). Base prices omit other effects such as damage absorption. The observations do not assign every change to a specific cause. None of the runs saved a drink.

## What the model did

The [protocol](plan.md) repeats the fourth generation of the [persistent-memory experiment](../generations/plan.md). Its exact incumbent was [generation 1](../generations/g01.py.txt). The ordinary review with those inputs had asserted that Arcane Missiles, Frostbolt and Scorch cost 35, 40 and 0. The actual costs for this character were 410, 160 and 100. The initial history, previous hypotheses and code were identical. Only the tool instructions were appended. The reviewer requested its profile on its own. Both the profile and the simulation receipts included spellbook data, so we cannot attribute the correction solely to simulation.

1. **First submission.** The reviewer considered restricting Arcane Missiles to 600 mana or above, then chose a [different preparation rule](Frost.py.txt). It wanted to skip Ice Barrier at 600 mana or less and save the difference between a 305-point and an 80-point shield. It picked three Cave Yetis. It won all three, finishing at 545 mana. Preparation started at 1,938, 1,003 and 1,938. All ten decisions were identical to those of the incumbent on those states. The model submitted anyway. See the [first review](review.json).
2. **Generic feedback.** We preserved that result and added a coverage check. The driver replayed the stored session until turn 17, when the same submission was rejected because zero of ten decisions differed. The reviewer then chose six River Crocolisks. It won five and died in the sixth fight. It had predicted about 545 mana before the fourth fight but had 1,154. By the time it had less than 600, Ice Barrier was unavailable. Again the edited branch changed no commands.
3. **Second submission.** The reviewer switched to a [combat edit](after-feedback/Frost.py.txt), keeping the original preparation and recovery functions. It selected Arcane Missiles only at 1,500 mana or more, and tried six River Crocolisks again. The mage won all six with 59 health and 7 mana remaining. The [continued review](after-feedback/review.json) contains the predictions, measured phase outcomes and both submissions.

The reviewer explicitly used the correct 410-point cost. It did not establish that its other two mistaken spell prices were corrected. It predicted Arcane Missiles would be used only in the first fight, but it was also used in fight three after Evocation. It called trial two a control, although that trial ran the preparation draft. That draft happened to make the same choices as the incumbent. The model never asked for a fresh incumbent trial. Winning one six-fight series alone cannot measure a causal effect.

## Implementation and verification

The [review driver](../../../../scripts/interactive-review.py) enables this mode with `--simulate DIRECTORY` and a Frost field profile. The [simulation lab](../../../../src/wowswarm/evaluation/simulation.py) accepts a prediction, a checked draft or incumbent, one of three opponents, a 5–25 yard opening distance and one to six consecutive fights. The reviewer can run up to six experiments and page through individual actions with `inspect_trial`. Each experiment uses the [existing disposable-character fixture](../../../../tests/server/test_rotation_profiles.py) on the isolated VMaNGOS realm. The simulator owns setup, teardown, account auditing and the sandbox. The model gets no server credentials, shell, GM controls or production state. It sees structured results after each trial. This experiment did not include spectator images or arbitrary mid-fight state restoration.

A submission must change the cited historical decision and at least one command in its own live trials. The latter check compares the incumbent against recorded observations of the candidate. It establishes exposure to different behavior, not what the incumbent would have done in subsequent states. Independent validation uses fresh characters, matching sites and equipment, a six-fight ceiling, no refills within a series, and another copy of the incumbent at each site. The enemy types are familiar. Levels, damage rolls and stuns can vary.

The final session reproduced byte for byte using `--resume-from` and `--cached-only` with no inference or live actions. Its 22 calls took 2,352 seconds of model time and 231,948 generated tokens, including nine calls without a usable request. Three live simulations took 520 seconds of gameplay. The first 17 calls are shared by the two reports. The logs omit private reasoning and summarize large read-only lookups. In the CSVs, count series time once per arm and site. Resource loss sums downward updates, including losses on failed fights. Each drink was checked against both a successful item receipt and a stock decrease.

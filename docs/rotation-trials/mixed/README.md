# Can the coder choose what to fix?

**The blind review missed the problem.** Qwen3-Coder 30B identified the two fatal activities but never proposed a change to the earlier decisions that left the priest depleted. In the [earlier focused review](../shadow-recovery/README.md) the reviewer had been given the function name. The two experiments also differ in their histories and review procedure. They do not isolate the effect of one prompt phrase.

## Data and intervention

The [plan](plan.md) records the initial protocol and two later exploratory steps separately. Two disposable level 40 Shadow priests each used [three town functions](town.py.txt) and the [original field functions](../series/Shadow.py.txt). Each opened Brother Danil's six offers, visited Deputy Willem, accepted A Threat Within, reached Marshal McBride with the minimap helper and earned the reward. Each then walked to an outdoor site and took three consecutive pulls. Outcomes came from the live isolated realm. The fixture chose the itinerary and targets. The reviewer could edit the six decision functions, not the itinerary, positioning, minimap helper or server interface.

Both histories had 16 activities. Every enemy in the histories was a level 30 Highland Strider. The initial assignment gave no suspected cause, activity or resource to investigate. All rows had the same before and after fields. A new local conversation used temperature zero, 16,384 context, at most eight review turns, and an independent editing call conditioned on the proposal, selected code, API and observed ready sets. Only mechanical corrections were permitted. The model could inspect paged records, read any function, request the character profile, propose one edit or decline. The previous successful revision was never supplied.

| Stage | Model choice | Check |
| --- | --- | --- |
| [First review](first-review.json) | Prioritize Mind Blast and Shadow Word: Pain over Mind Flay | Already the first two branches. The returned program matched the original byte for byte. |
| [Reopened after no-change receipt](reopened.json) | Declined a revision and blamed encounter difficulty | The same type and level had already been beaten twice by each character. |
| [Independent expanded review](revision.json) | Change combat to exploit Shadowform | The [actual revision](Shadow.py.txt) adds a branch for missing Shadowform. It was active at all 120 recorded decisions. |

The expanded review received all sources, the first command and available alternatives on every activity, plus a generic request to compare decisions across the sequence. It still proposed actions that were unavailable. Neither recommended spell was ready on any of the 78 decisions in the fatal fights. In contrast, records 14 and 30 offered both eat and drink. The priest chose done with 5 and 120 mana respectively. No host rule or reviewer instruction selected these records.

The JSON files retain the instructions, index, model replies and token counts. The complete local review logs include tool payloads such as the client spell descriptions, omitted from this archive. Model statements are claims to check against the evidence.

## Live results

| Opponent | Original kills / deaths | Revision kills / deaths | Completed series per arm |
| --- | ---: | ---: | ---: |
| Highland Strider | 4 / 2 | 4 / 2 | 0/2 |
| River Crocolisk | 4 / 2 | 4 / 2 | 0/2 |
| Cave Yeti | 4 / 2 | 4 / 2 | 0/2 |

Every series ended in a third-pull death within the 90-second limit. Neither program ate or drank. In the [36 live fights](fights.csv), count series_seconds once per opponent, site and arm. The revision's shorter total time (487.75 vs 574.43 seconds) mostly came from dying sooner. Fatal fights took 252.10 vs 324.56 seconds. Replaying both scripts on the same client observations produced identical commands on all 515 decisions from the original arm and all 409 from the revised arm. These time differences cannot be attributed to the new branch. The two collection sessions and 12 comparison series passed fixture and account cleanup checks.

For a future trial, ask the reviewer to identify a concrete recorded decision and an available alternative. Check both against the trace. Replay a candidate on the cited state and return any mismatch to the reviewer before scheduling live tests. This can catch unsupported claims even when the new code is syntactically different. It cannot establish that a changed command would improve outcomes.

## Reproduction

Use the [isolated series fixture](../series/README.md) with the Shadow test case only. Put the original field program in `Shadow.candidate.txt` and the town program in `town.py.txt` in the same directory. Set `WOWSWARM_ROTATION_SERIES=cycle`, `WOWSWARM_ROTATION_COMBAT_SECONDS=90`, `WOWSWARM_ROTATION_ENEMY=2559` and `WOWSWARM_MIXED_HISTORY=1`. Collect fields A and C into separate result directories with the original scripts.

```sh
python scripts/review-gameplay.py "$original" "$first" "$history_A" "$history_C"
# An unchanged first draft is saved and stops before publication.
python scripts/review-gameplay.py "$original" "$reopened" "$history_A" "$history_C" --continue-unchanged "$first"
python scripts/review-gameplay.py "$original" "$expanded" "$history_A" "$history_C" --expanded
```

For the live comparison unset `WOWSWARM_MIXED_HISTORY` and use separate processes, accounts and results for each field and arm. Fields A/B used Striders (2559), C/D used River Crocolisks (1150) and E/F used Cave Yetis (2248). The original ran first at A, C and E. Preserve three consecutive fights per series with no resource resets. The harness counts kills from the target death while the player survives. Series time includes opponent placement, combat and cleanup, excluding character setup and corpse runs.

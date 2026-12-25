# Can a character use its own experience after a restart?

**Yes, in a narrow case.** Saved experience changed three matched cautious retreats into fights. Each earned 30 XP with no additional attacker or death. The [fleet launch criteria](encounter-transfer-protocol.md) were missed. One matched retreat in the experienced arm pulled two more enemies and the character died. A change of tactic did not cause that death. Both arms chose retreat.

## Memory enabled versus disabled

Level 6 warriors trained on Northshire Defias and restarted against level 3 Scorpid Workers in the Valley of Trials at about 60% health. Each character had four assigned fights and four assigned retreats. Both arms used the same safety limits, frozen updates and no exploration at evaluation. Only the experienced controller consulted its own saved history. The strategic call was held so a new strategic decision could not explain the result. These are disposable live characters on an isolated realm.

The six fixed-level pairs met the matching criteria. The first two were supplemental tests. The final four were the prespecified replication. Each row lists the memory-off arm first, with the memory-on arm second. Fight evidence is the weighted count of safe successes available to the experienced controller when it chose. Elapsed time stops on the fixture's completion condition or at 100 seconds. A death still counts when follow-up ends early.

| Pair | Fight evidence | Opening | XP | Deaths | Extra attackers | Seconds |
|---|---:|---|---:|---:|---:|---:|
| 1 | 2.66 | Retreat / fight | 0 / 30 | 0 / 0 | 0 / 0 | 16.7 / 13.9 |
| 2 | 0.82 | Retreat / retreat | 0 / 0 | 1 / 0 | 1 / 0 | 100 / 13.2 |
| 3 | 2.84 | Retreat / fight | 0 / 30 | 0 / 0 | 0 / 0 | 12.6 / 12.2 |
| 4 | 0.52 | Retreat / retreat | 0 / 0 | 0 / 1 | 0 / 2 | 13.2 / 100 |
| 5 | 2.96 | Retreat / fight | 0 / 30 | 0 / 0 | 0 / 0 | 13.2 / 12.2 |
| 6 | 0.75 | Retreat / retreat | 0 / 0 | 0 / 0 | 0 / 0 | 13.2 / 13.2 |
| **Total** | | | **0 / 90** | **1 / 1** | **1 / 2** | |

The winning starts were all odd-numbered. Those characters trained with fight first and ran the experienced arm second. On even starts the opposite order applied. Matched training counts did not imply matched evidence. Only the odd starts reached 1.5 weighted safe fight successes. Spawn, training order and arm order varied together. A subsequent experiment should cross both orders independently on each spawn. In pair 4 the second escape leg encountered two Den Grunts. One inflicted 153 damage. This is evidence to check route choice separately from deciding to flee.

### Other starts and failures

* In the original eight starts, six fixture runs passed. One cautious start failed around first contact and one recovery setup lost the selected spawn. Changes to approach and synchronization allowed both cautious starts and the failed recovery case to be rerun. Keep the first attempts in the record.
* The isolated and nominal pack starts opened with fights in both arms. Both recovery cases reclaimed. Different target levels, attacker exposure or incomplete training limit those comparisons. Neither set demonstrated a learned change.
* A repeated cautious start changed retreat to fight and earned 45 XP. Differences in level and training make that an excluded observation. The other repeated start retained retreat, with a death on the control side. A repeated test of a spawn does not count as another independent replication.

## Three local models

### Replay before observing the next outcome

Run `uv run python scripts/evaluate-local-models.py "$run_dir" --end "$end_epoch"` on a private archive. The replay scores the actual opening using only earlier encounters for that character. It cannot evaluate the outcome of an action that was never taken.

The first three hours of the earlier ten-agent run (`encounter-swarm.SDrzsBbd`) yielded 962 opening fights and no independent opening retreats. A forced rescue after an interrupted fight is not a retreat training example. Progress was known on 957 openings, with 812 positives. Survival was known on 818, all positive. Historical logs lacked pre-action loadouts and alternative exit paths.

| Controller | Progress Brier score | Survival Brier score | Median CPU-side decision | p95 decision |
|---|---:|---:|---:|---:|
| Similarity weighted | 0.057537 | 0.000325 | 0.067 ms | 0.205 ms |
| Three estimates | 0.057537 | 0.000325 | 0.311 ms | 1.085 ms |

These are elapsed times for scoring in one replay, excluding navigation, LLM inference and storage. With the recorded inputs the two probability forecasts scored equally. There was no evidence here about discrimination between safe and fatal fights or the comparative value of retreat.

### Real planner integration

With forecasts enabled, the real 9B planner accepted Kobold Camp Cleanup on the disposable realm and the server confirmed it. An initial run showed a weakly related trip to Marshal McBride could suggest going to White Stallion. The shortlist now requires verified success with the same target and at least one weighted observation. The rerun accepted on the first call with no prior evidence to show. This confirms the cold-start path only.

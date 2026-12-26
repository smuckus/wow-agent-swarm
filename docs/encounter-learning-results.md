# Encounter learning experiment

> Historical experiment. Use checkout `3fb09ee` for the original predictors and reproduction commands. See the [current controller](encounter-learning.md).

**No deaths were observed with the standing controller. The tests did not establish a benefit from private experience.** The first ten characters using it had fewer deaths, fewer quest rewards and less XP than the earlier cohort. They spent much of the saved time on rejected pulls and repeated inspections. The Phase 3 exit gate is still unmet.

See the [design review](swarm-learning-review.md) and [implementation and reproduction instructions](encounter-learning.md). Private run directories contain credentials and character histories. Keep those out of Git.

## What was compared

* The reference was `road-fix-live-compare.T8BIdR`. The new run was `encounter-swarm.SDrzsBbd`. Both started ten fresh characters across the same five race and class combinations on the main realm. Both used Qwen3.5 9B for planning, Qwen3 14B for learning and Qwen2.5-VL 3B for maps on one RTX 4090.
* Initial deployment `fb9a343` exposed two issues. The planner could keep an already satisfied dialog milestone and the route guard rejected safe detours. The same ten resumed on `8a29edf` during the first ten minutes. The measured runtime then stayed fixed. The comparison excludes minutes 0–10 for **both** cohorts and covers minutes 10–180. Earlier play still affects starting state.
* The comparison pairs characters by race, class and roster order. Different players, starting minute states and encounters can change outcomes. This is an observational comparison of integrated systems. The disposable pairs below isolate the use of encounter history.

## Fleet results

All ten pairs had complete coverage. Each column covers 1,700 agent-minutes. Counts refer to the matched interval unless specified.

| Measure | Reference | Standing controller and learning enabled |
|---|---:|---:|
| Deaths | 71 | 0 |
| Deaths with multiple damage sources in the preceding 15 seconds | 57 | 0 |
| Repeat deaths within 50 yards and 15 minutes | 32 | 0 |
| Deaths within 60 seconds after resurrection | 20 | 0 |
| Quests accepted | 26 | 15 |
| Quest rewards | 25 | 16 |
| Quest kill credits | 104 | 123 |
| XP in gain packets | 57,433 | 39,747 |
| Failed or rejected actions | 1,215 | 1,721 |
| Recurring failures | 805 | 1,284 |
| Refused pulls before dispatch | No controller | 677 |
| Minutes beyond 60 seconds without observable action | 21.9 | 254.3 |
| Planner calls | 4,224 | 5,235 |
| Admission p95 | 15.6 s | 12.2 s |
| Inference p95 | 8.4 s | 7.5 s |
| Planner call errors | 0 | 0 |
| Prompts containing a recalled episode | 0 | 5,154 |
| Reflection calls | 197 | 28 |
| Authoring calls | 361 | 32 |

After logout the character database matched all 24 reward receipts by character and quest. Eight were in the initial ten minutes. All sixteen receipts inside the matched window were confirmed. The ten characters reached levels 1–7. Quest acceptance can occur before the measurement starts. Use XP packets on their own to avoid double counting rewards. Recurring failures count the same action and status within five minutes, even when the target changes. The failure count excludes pre-dispatch safety refusals.

The mean paired differences per character, with 95% bootstrap intervals across ten pairs, were −7.1 deaths [−12.3, −3.0], −0.9 rewards [−1.8, +0.2] and −1,769 XP [−3,704, +380]. The progression intervals include zero. Different exposures and substantial inactivity limit causal interpretation of the death difference.

### Where the time went

* Tedamigo accounted for 596 of the 677 refused pulls. One repeated target was a level 4 Frostmane Troll Whelp while the character was level 2. Mimigora used 296 inspections and 211 waits and gained zero XP in the matched interval. Together those two characters accounted for 90% of observed inactivity.
* Gokamimi logged 186 unsuccessful loot steps. Late in the window the planner kept looking for Cactus Apples with no active quest. Recalled episodes reached the prompt but did not dislodge the assumption that collecting was possible.
* The busiest productive character, Dakagozo, gained 11,886 XP with 324 planner calls. Tedamigo used 741 calls for 1,015 XP. The whole fleet used about 1,848 calls per hour, well above the design target of 300–600 routine calls plus exceptional replans.
* The controller dispatched 507 fights and 181 retreats locally. The runtime superseded 74 planner replies. There were 42 verified intention receipts. Each is evidence for a selected predicate, which can be weaker than the objective.
* Peak device memory was 23,897 MiB of 24,564 MiB. Median utilization was 78% across 677 device samples roughly 15 seconds apart. The two latency percentiles measure separate stages and cannot be added to get an end-to-end percentile.

### Why there is no transfer claim

Across the entire three hours including warmup, the private stores recorded 1,223 completed encounters. Counting contact situations separately per character gave 58 distinct combinations of threat count, level gap, health, resource band and exit availability. Only 17 contained both fighting and retreating. Only one met the minimum sample counts for both. There were 861 observed fight progress outcomes and 26 retreat progress outcomes. Many retreats lacked follow-up. These populations face different risks and should not be compared as if the tactics had been randomly assigned. All 2,597 recorded choice events in the matched window used the baseline.

## Disposable live tests

The strategic call was deliberately held for 30 seconds in the survival test. The control was still in combat with 134 of 157 health before the response. With the controller on, the first local movement receipt came 91 ms after the attack started and the fight ended before the model returned. A separate live test used a real 9B planner with a contradicted premise about Kobold Camp Cleanup. It obtained server-confirmed acceptance before fighting. In a same-name retreat trial, both the starter and revision stayed clear for five seconds. The evaluator correctly rejected the claim of improvement.

The transfer tests use a held strategic call to isolate private tactic history. Each disposable warrior first received real combat opportunities in Northshire. Both arms collected their own experience. The control ignored its history and the experienced arm could use its own. Learning was frozen during held-out decisions. No quest route or equipment upgrade was supplied. Separate characters saw different spawn states.

| Held-out condition | History disabled | History enabled | Why this cannot establish transfer |
|---|---|---|---|
| Isolated enemy 1 | 65 XP, alive | 65 XP, alive | Starting rage bands differed |
| Isolated enemy 2 | 52 XP, alive | 52 XP, alive | Rage bands differed and control training was incomplete |
| Pack 2 | 0 XP, three attackers | 65 XP, one attacker | Threat exposure differed |
| Recovery 2 | Corpse, 171 s | Spirit Healer, 336 s | Threat exposure differed and neither had prior recovery samples |

These four pairs completed under the protocol requesting four training contacts per tactic. None changed tactics because of history. The other two full-protocol starts hit observation limits. A contact death could still be awaiting resurrection after 100 seconds. A Spirit Healer trip exceeded the original 160-second allowance. The fixture now retains observed deaths, marks unfinished follow-up and allows longer recovery.

Shorter runs with one training repetition exercised the fixture changes separately. The corrected short pack rerun passed with one attacker per arm and 65 XP each. It did not reproduce a pack attack. The original pack check looked at recovery instead of the first contact decision after a death. The recovery check began too late when a hostile attacked during initial visibility setup. The corrected measurement starts at the observed living arrival and compares seed attackers as well. Replaying the recorded journals confirmed one initial death and one Spirit Healer resurrection per arm. The shorter runs do not count toward the full protocol.

## Corrections after the measurement

* Damifevu's one apparent `fight` promotion used proximity to a still-living zombie as evidence. A later kill cannot establish that the candidate defeated it. The shared trial evaluator now requires attributable defeat of the bound opponent for a combat win and treats sustained escape as a separate outcome. Opening a library retires the earlier proximity-only promotion while retaining its source and trial evidence.
* A rejected approach now withholds only the exact refused target from the next pull choices while it remains unsafe. Threat changes reopen the choice. An incoming attacker remains available for defense. This does not choose another enemy or objective.
* An unchanged inspection followed by a passive wait no longer grants a fresh inspection budget. A change to an objective's proof or fallback preserves the number of unsuccessful attempts on that objective. A new proof starts a separate measurement.
* The details packet for Galgar's offer was still present long after the giver disappeared. The serialized case at Gokamimi decision 405 in run 2 had an empty active log and `auto_finish` on the cached offer. The replay places acceptance and source visibility next to both copies of the text. It fit in 5,968 of 6,000 tokens. This tests information delivery. The planner remains responsible for checking the premise.

These changes were tested separately. The fleet comparison above cannot establish their impact. On the integrated revision, 692 unit tests and the dashboard browser check passed. Three focused disposable server checks also passed. During the 30-second delay the controller's first movement receipt arrived 148 ms after contact and it ended at 157 of 157 health. The control was still fighting at 109. Both retreat attempts stayed clear for five seconds and the comparison rejected the claimed improvement. The real 9B planner accepted Kobold Camp Cleanup on decision four, verified by the character database.

## What to test next

Keep the survival policy fixed. Measure how many **eligible** decisions offer two safe alternatives with sufficiently different consequences before spending another three hours on a soak. Collect both alternatives within each character's training history, freeze it before evaluation and record why each held-out decision was or was not eligible. A forced emergency retreat cannot test a choice between fighting and retreating.

Repeat the stalled offer, inspection and refusal cases with the same planner. Score elapsed time until the next verified milestone, total calls and deaths together. Count a better survival rate alongside idle time and quest progress. Advancing to Phase 4 requires a demonstrated benefit on unseen tasks.

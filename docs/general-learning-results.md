# Generalized outcome learning experiments

December 25–26, 2026. See [design and reproduction steps](encounter-learning.md#generalized-outcome-learning).

## What transferred

Holding out one scenario at a time across five disposable navigation fixtures gave 40 measured movement legs. Training on the other scenarios reduced mean squared error on elapsed seconds from 32.74 to 18.76 and on displacement in yards from 1,445.61 to 851.34, relative to the training mean. These are pooled per-leg scores, so long runs contribute more examples. There were only two contacts. These data do not establish a survival benefit.

The live swarm started with a frozen numeric prior from 24 disposable movement examples, limited to seconds and displacement. No live character's journal, location knowledge, choices, or learned weights were imported into another. Policy updates and feature trials stay private. Static client files and a common inference server carry no shared gameplay experience.

## Paired exploration

The controlled search fixtures used fresh characters and the same local search driver. Shadow recorded predictions with the starter making decisions. Experienced loaded the matching disposable trial's history before acting. Each cell gives the end condition, elapsed seconds and distance traveled in yards. The decision count excludes exploration and requires dispatch.

| Fixture | Shadow | Experienced | Changed decisions |
| --- | --- | --- | ---: |
| Delivery | Death, 83 s, 314 yd | Death, 139 s, 708 yd | 2 |
| Friend | Death, 241 s, 804 yd | Timeout, 300 s, 1,163 yd | 3 |
| Mail | Reward, 49 s, 307 yd | Reward, 48 s, 307 yd | 0 |
| Report | Reward, 97 s, 633 yd | Found, no reward, 94 s, 624 yd | 0 |
| Village | Reward, 181 s, 1,216 yd | Death, 173 s, 793 yd | 0 |

Experience changed decisions. It has yet to demonstrate a net benefit to quest completion. Shadow earned three rewards and experienced earned one. Both recorded two deaths. The two lost rewards occurred in fixtures with no changed route decision. With one run per arm these differences are vulnerable to spawn, combat and interaction timing. Replicate on held-out objectives before promoting new features or extending the baseline to predict risk.

## Live operation

Ten fresh characters started in five race and class pairs on the main realm. All used the same level-20 adventuring goal, Qwen3.5 9B planning, Qwen3 14B background learning, local hierarchical search and active CPU predictions. Rollouts preserved the ten characters and their private records.

- The first ten minutes exposed a disconnect between a named minimap marker and valid travel targets. After correction both undead agents reached Sarvis and earned the Rude Awakening reward. All ten gained XP at the next check.
- The first hour after that check recorded 371 XP events and no deaths. The first three-hour window then exposed a repeated lethal recovery in Duskwood. One level-5 warrior accounted for 42 of the fleet's 65 cumulative deaths.
- Recovery now distinguishes ghost state from being alive, checks observed threats after the server delay, and compares reclaim risk with an immediate return home. During the next hour the controller dispatched the escape, the server teleported Mifezoka to Northshire at 02:49 Pacific, and he repaired five pieces of gear and earned another quest reward.
- From 03:47:58 to 06:47:58 Pacific the ten characters recorded 258 XP events, four rewards, 27 deaths and 46 changed decisions that reached execution. Mimirate completed two other quests after spending an hour searching for Grik'nir. Golodane stalled on full bags. Several characters had usable merchant sightings missing from the decision context.
- After exposing personal service contacts and matching service names in both searches, Sigotevu sold five Chipped Claws for 20 copper and earned the Scavenging Deathknell reward. Danerasi repaired four items. The planner chooses the vendor and the transaction. No test currency or gear was provided to the fleet.

Use timestamped XP, quest and zero-health events for window counts. The server's character table saves periodically and can lag the journal. Rewards and kills can also grant XP, so the counts overlap. A comparison of successive windows with different levels, inventories and software cannot isolate an effect of learning.

### Recovery and observation quality

A slow telemetry producer made healthy agents appear disconnected. A 60-second sample showed 46.6% stale agent polls with a 17.34-second p95 interval between reports. The main work was rebuilding the lifecycle and episode details and repeatedly resolving client catalogs. Running detail collection outside the heartbeat and caching versioned data cut the interval to 2.69 seconds p95 with 0.4% stale polls over 460 seconds. In a later 575-second sample it was 3.14 seconds and 0.7% stale. The five-second stale threshold is unchanged. Planned restarts are excluded.

Of the initial 77 attempts to recover from geometry, 69 had a recorded position more than 25 yards from the blockage within five minutes. This includes subsequent movement. A relocation acknowledgement alone can leave the player in place. Recovery now checks displacement, treats missing character state during transfers as transient, and accepts a verified exit on foot while retaining evidence that the onward route is blocked. At 08:42 and 08:49 Sisigora used that fallback, walked 18 yards clear each time and subsequently moved 30 and 63 yards respectively. The hour from 08:29:50 Pacific recorded XP events for all ten characters, 85 in total, six rewards and six deaths.

### Local services and interiors

Milosilo knew two merchants and no repairers. Replaying static visibility from 164 distinct logged movement positions within 130 yards of Rarc found no clear ray. At the closest recorded position the character was about 30 yards above the NPC, with a 475-yard navmesh path between them. The client recorded no area trigger along the walk from Duokna to Rarc. It now uses overhead sight lines and local world model bounds to distinguish open sky, partial cover and possible interiors. Model names and placements stay private. This approximation can confuse an overhang with a room.

The planner can choose to survey near a merchant or cluster of known services before equipment breaks. Each call evaluates routes near the observed street elevation and checks a single viewpoint. The survey uses the existing movement risk predictor. It favors previously unseen covered areas. No hidden spawn positions or remote NPC identities enter the proposal. In a static terrain replay starting at Duokna, the ordinary search missed Rarc for eight legs. Survey reached line of sight on leg three. Target position was used only for scoring. This replay omits moving threats and planner choices.

In live play Milosilo chose survey seven times between 09:49:30 and 10:49:30 Pacific. A survey revealed Mishiki and Zjolnir. He first spotted the repairer Trayexir during corpse recovery at 10:11:28, four seconds before resurrection. He later used the remembered position, approached by name and repaired six items in three batches. The repairer discovery cannot be attributed to survey. This hour had 91 XP events, two quest rewards and ten deaths across the fleet. Gofetete repeated a survey after running out of reachable viewpoints, so the planner now sees a location-specific cooldown. Repair estimates use the client durability tables and omit discounts. The server still determines what was actually repaired and charged.

### False recoveries

At Shadowglen, Golodane's short walks succeeded while all 16 longer routes sampled from the location ended on partial paths. This persisted from approximately 10:43 to 12:20 Pacific. The recovery check now probes eight outward routes before treating a short walk as an escape. At 12:19:58 the server confirmed a Hearthstone relocation of 247 yards. Subsequent walking covered another 176 yards. The probe is conservative and can miss narrow exits.

### A valid action can still serve a mistaken intention

From 08:00 until the 13:20:01 rollout, Mifezoka attempted 225 repairs. Of 875 planner inputs, 741 carried an intention mentioning repair, broken gear or pants. Of the 205 intention selection records matching those words, 176 specified quest completion or reward as proof. Across all ten characters the corresponding count was 308 of 387. These counts include renewals. They measure a mismatch in the evidence vocabulary, and some objectives may legitimately combine maintenance with earning a reward.

The repair affordability change stopped the immediate vendor retries. It did not solve the underlying planning failure. In run 22, call 20, Mifezoka wanted to accept The Fargodeep Mine, already in his quest log. His reply described talking to Marshal Dughan and selected use on Recruit's Pants. Call 23 proposed equipping boots to free the legs slot and selected completing the mine quest as proof. The prompt already identified the boots slot, a seven armor loss, a broken legs slot, four copper on hand and an estimated fifteen copper repair. Eight successful shoe swaps through call 34 left the damaged slot unchanged. Subsequent attempts to fight a Defias Cutpurse were deferred due to a second nearby hostile. The agent could move, accept a different quest and leave town.

The planner's evidence options omit durability and worn slots. The model can attach an unrelated proof to free text. The attempt counter follows the literal objective, and investigation or fallback can execute while that objective is flagged for reconsideration. The local outcome learner can score a route or avoid a pull but cannot correct this strategic error. A useful follow-up experiment would make an observable state change the primary milestone, present its current value and track repeated attempts against it across paraphrases. Measure net outcomes and allow a genuine fallback, including earning money before maintenance.

A 9B diagnostic replay of run 22, calls 25, 26, 29 and 32, used temperature zero and JSON mode without reconstructing each live action schema. The intact prompt reproduced equip or use on three calls and had one truncated reply. Removing the recalled episode or current intention separately produced no equip or use requests across those four calls. Adding an equipment explanation produced four. Some alternative actions repeated an already open conversation. This is evidence about prompt sensitivity, not live progress.

From 13:30:20 to 14:30:20 Pacific there were 51 XP events, three rewards, 23 deaths and 67 changed decisions dispatched. Mifezoka died five times with no XP. The diagnostic replay shared the planner backend for part of this window.

### Unintended travel and mismatched evidence

Mifezoka's call 73 mentioned traveling to The Fargodeep Mine and sent him to The Hushed Bank in Westfall. A previous rejection of the mine constrained the destination field to learned locations. In a temperature-zero replay restricted to the travel action on that recorded prompt, the old enum produced The Hushed Bank and a free text destination produced The Fargodeep Mine, with identical explanations. The runtime can reject the latter safely. A repeated rejection now pauses that movement action for one decision if the same evidence still applies. Live dispatch still checks identities and unsafe approaches.

The planner can now specify durability increases on the exact worn item and changes of item in a named slot. Only confirmed prerequisites and stopping conditions that have not fired are offered. The change also preserves the final digit of the fleet goal in the prompt. It does not guarantee an intention and its selected proof agree. A separate model probe for a legs repair selected XP until given the actual evidence labels, after which it chose the appropriate durability proof.

## Consequence experiment

### Replaying the previous fleet

`scripts/replay-consequences.py` reads a private transitions database in chronological order. It scores each request using only preceding samples. It reconstructs measurable outcomes from recorded client observations, without sending game actions. For the window 08:00:00–14:35:08 Pacific on December 26 (`--start 1798300800 --end 1798324508`), the repeated-state detector found the following candidates for review.

| Agent | Requests with two previous returns | Examples |
|---|---:|---|
| Mifezoka | 87 | 37 repairs, 11 approaches |
| Mimirate | 34 | 14 approaches, 6 conversations |
| Golodane | 126 | 92 approaches |
| Milosilo | 43 | 12 searches, 8 travel requests |

None had an immediate receipt for work, money, XP, durability, discovery, finding the named target or recovery. The totals include actions the runtime can exempt for safety. They do not quantify wasted time saved. A useful observation may go unmeasured and the agent may make a poor choice on reconsideration.

### Real-planner comparison

The disposable fixtures used Qwen3.5 9B at temperature zero, with eight decisions per arm and no suggested vendor or route. Both arms used the new policy. The second arm restored only its matched predecessor's numeric examples. The goal was to restore a broken main-hand weapon. Three runs per case used 16 copper or zero copper plus one item worth exactly the repair fee. Both repairs and balances were verified against the server. Normal temporary account teardown removed the characters.

| Case | Fresh repairs | Experienced repairs | Fresh calls | Experienced calls |
|---|---:|---:|---:|---:|
| Funded | 3/3 | 3/3 | 4 | 3 |
| Sale needed | 3/3 | 3/3 | 6 | 6 |

All six experienced first prompts contained estimates, zero fresh first prompts did. The only difference was one extra approach in a funded run. In all six unfunded runs the planner selected sale then repair. The initial pilot revealed a bug parsing a hexadecimal item GUID in sell. It was corrected before these runs. The pilot used a different inventory and is excluded. These are easy fixtures with a clear goal. They do not demonstrate spontaneous maintenance during leveling.

### Local search comparison

Same five objectives, same active policy in both arms. The local controller has no planner calls. Fresh began without prior examples. Experienced restored only the matched fresh fixture's examples. Each trial had a 300-second limit. Rewards were verified server-side.

| Fixture | Fresh | Experienced | Changed route choices in experienced |
|---|---|---|---:|
| Delivery | Death, 90 s | Death, 160 s | 2 |
| Friend | Death, 242 s | Death, 246 s | 6 |
| Mail | Reward, 56 s | Reward, 49 s | 0 |
| Report | Reward, 95 s | Reward, 96 s | 0 |
| Village | Reward, 132 s | Death, 188 s | 0 |

Distance across the five runs increased from 2,918 to 3,862 yards. Rescoring each experienced slate without its horizon contribution changed the winner on only one of 48 dispatched choices. This holds the observed trajectory fixed and cannot establish a different game outcome. The lost Village reward happened without any changed choice relative to the local reference on that trajectory. Shadow earned two rewards in a separate run. No repeatable improvement has been established.

### Runtime measurement of skill effects, December 26

The planner keeps the goal and chooses an action, inputs, optional reaction and standing stance. The response schema no longer requests an intention, a progress predicate or a fallback. The runtime ignores legacy proof labels when loading private training data. The separate goal check, slow skill trial hypothesis and longer-term outcome measurements still apply.

The library resolves observable effects with the exact skill revision. A replacement for a starter inherits its checks. A new authored skill can bind up to three checks to its own input names. For example, a wrapper with an integer argument named `assignment` can declare `"effects":[{"kind":"read","input":"assignment"}]`. The corresponding check requires a fresh quest information receipt for that assignment. A skill without an effect contract gets no inferred milestone. A child's result or a successful return cannot verify its parent.

The scheduler measures each attempt using the character, journal interval, bound inputs and client observations. It records each effect separately. Missing evidence stays unknown and an interruption alone supplies no negative training example. The planner sees the latest foreground observations and supported estimates such as `effect:approached` alongside independent work and survival estimates. A slot change can be verified even if its stat change is harmful.

**Recorded replays**

Use `scripts/replay-skill-effects.py PATH/TO/transitions.sqlite` with optional `--first`, `--last` and `--skill` filters. It reads the database without executing a skill. Old traces omitted some observation types, including dialogue packets.

* Tezomika, transitions 8–19. The first approach to Gornek closed from 65.6 to 0.2 yards. Both approaches verified movement and entry into range. Only the turn-in had the reward receipt for quest 4641, sequence 294. The previous “replace legs” selection supplied no evidence.
* Mifezoka, transitions 8733–8749. Eight swaps changed boots, alternating −7 and +7 armor. No legs repair or quest completion followed from a swap. Across the entire recording, 11 of 242 foreground repair attempts increased durability on 17 items. The exact item sets agreed with the recorded repair receipts on every attempt. Only one of those items was in the legs slot.
* A separate Qwen3.5 9B prompt probe used the recorded observations, removed the old milestone instructions and used the new general action schema. The exact per-turn constraints were unavailable. Tezomika chose Gornek again. Mifezoka proposed no shoe swaps on calls 23, 24, 25, 26, 29 and 32 of run 22, but twice proposed Marshal Dughan for repairs. Those proposals were never dispatched. The probe cannot establish a successful recovery.

**Disposable live trials**

A 9B planner accepted Kobold Camp Cleanup and the server confirmed the quest log update. A separately scheduled authored wrapper and its pinned starter read then cited the same new quest information packet. Unit tests also cover a replacement that reports success without moving.

Two runs of each repair case used temperature zero. The second run used the refined per-effect estimates. Each experienced arm inherited only the matching fresh arm's numeric examples. Each successful repair restored 20 main-hand durability and consumed the 16 copper fee. In unfunded runs the planner sold the supplied item first. One initial fixture timed out at login and was retried in isolation.

| Scenario | First run, fresh / experienced calls | Second run, fresh / experienced calls |
|---|---:|---:|
| Funded | 2 / 1 | 1 / 2 |
| Unfunded | 3 / 2 | 2 / 2 |

All eight repairs were server-confirmed. The extra calls were redundant approaches. These small trials verify attribution and show no consistent reduction in planner calls.

## Combat opening replay, December 26

Run from the project root with the private journals and extracted faction
tables available. The script opens the archives read-only. The modern replay
uses recorded pre-dispatch inputs, skill receipts and combat exits in the
journal. The older archive uses the single-opponent reconstruction from the
original pull replay. It lacks transition snapshots, so clearance resources
and encounter progress provide the outcome. A learned name transfers across
spawns. Only the original GUID earns XP or quest credit.

```sh
runs="$HOME/.local/share/wowswarm/benchmarks"
python scripts/replay-commitments.py "$runs/credit.tD3vfwH5/Tegokami" --end 1798341744 --freeze
python scripts/replay-commitments.py "$runs/three-local-loot.TmIOGONe/Goloravu" --end 1798238752.1261876 --freeze
python scripts/replay-breakoffs.py "$runs/credit.tD3vfwH5" --seconds 2700
```

With `--freeze` training stops at the first difference from recorded play.
Subsequent rows probe the same saved policy at historical states. Omitting
the flag lets the model keep learning from the actual recorded outcomes,
including outcomes of decisions it would have declined. Neither mode can
establish an alternate trajectory or measure deaths prevented.

| Character | Recorded evidence | Result |
| --- | --- | --- |
| Tegokami | Seven voluntary Whelp approaches in the first 45 minutes | Allowed the initial withdrawal and both wins at 55 and 71 HP. Deferred the four fatal pulls at 16, 84, 59 and 66 HP in both modes. |
| Goloravu | 18 Tunneler approaches and 69 other approaches in 79 encounters | After two costly escapes, the frozen policy deferred all 16 remaining Tunneler approaches across five spawns. It allowed all 69 others, including 57 distinct XP-winning encounters. |
| Other nine agents | First 45 minutes per character, updating from recorded outcomes | Allowed 331 of 333 XP wins. Deferred three of eight fatal pulls. Another 24 resolved without a kill or death and 46 lacked a linked result. |

Encounter 96 is a missed win. Goloravu started retreating, then a final hit
earned 68 XP on the same GUID. In chronological mode this evidence led to
proceeding on the three checks in encounter 104, followed by a costly escape.
The chronological replay deferred 13 of the 16 later Tunneler approaches.
Repeated checks within an encounter are correlated.

The independent mid-fight replay continued 375 of 377 fights with measured
progress and usable observations, including all three Tegokami Whelp wins.
Two more progress cases lacked a usable checkpoint. The pull and mid-fight
replays overlap and must not be added together.

## Eighteen-hour combat replay

I replayed the first 18 hours of `generalized.KVtQsxmC` with ten separate
private models. The archive continued well beyond the original three-hour
window. Each model started empty. The original frozen prior covered movement
only. I used balanced stance throughout and scored decisions before exposing
their results. I matched top-level `fight` and `engage` dispatches to the
recorded pre-contact decision. Of 2,202 linked dispatches, 12 lacked a
resolvable target and four already showed combat. Of the 2,186 scored,
421 had no recorded contact and 1,765 had a combat outcome.

### Did continued learning change the decision?

The first three hours had 897 scored approaches and no fatal openings.
The table covers the remaining 15 hours. Declining includes recommending
rest. All comparisons use the same 1,289 historical states.

| Experience available | Fatal openings declined (27) | Surviving XP wins accepted (749) | All declines |
| --- | ---: | ---: | ---: |
| Frozen after hour 3 | 0 | 748 | 1 |
| Updated after each observed result | 14 | 729 | 238 |
| Updated while withholding declined encounters | 14 | 728 | 239 |

Withholding drops both the opening and the skill observations during that
declined encounter. It addresses feedback from choices the model would skip.
Later states still come from the original run. Even the conservative replay
that stops all training per character after the first disagreement still
declines 6 of 27 fatal openings, while accepting 747 of 749 XP wins.

The chronological model declined 239 approaches over the full run including
one rest recommendation. It accepted 1,424 of 1,445 surviving XP wins.
The aggregate hides a late cost. It declined 11 of 91 XP wins in hours
15–18, alongside 9 of 16 fatal openings. Another 144 declines were in
survived encounters with the targeted GUID observed at zero HP but no
matching XP or quest kill. A zero-XP kill might still have loot value.

### Low-health sensitivity

The older controller restricted low-health openings. The lowest observed
HP fraction in the scored set was 54.6%. To isolate the effect of HP,
I changed only current HP and its fraction before each prediction. The
hypothetical inputs and decisions never became training examples. For the
749 surviving XP wins after hour 3, I compared the hypothetical reserve
against the recorded drop to the lowest sampled HP. The comparison can
miss damage between observations. Changing the starting HP could also
change how the fight unfolds.

| Starting reserve | Recorded cost at least this high | Declined with hour-3 experience | Declined with continued updates | Lower-cost fights accepted with updates |
| --- | ---: | ---: | ---: | ---: |
| 20% | 60 | 4 | 40 | 666/689 |
| 35% | 28 | 2 | 21 | 701/721 |

As a separate check, the shorter `predictive.mpNulDQ6` and `credit.tD3vfwH5`
runs through timestamp 1798342295 contained 12 real openings below 35% HP.
The replay declined 5 of 7 fatal openings, accepted all 4 surviving XP wins
and accepted one other fight. These include the Tegokami example used during
development. They are a small regression sample.

### Which deaths could the pull check affect?

The journals show 283 distinct zero-HP events for the player, counting the
first per life and resetting on observed resurrection. This is a lower
bound when receipts are missing. All 27 linked fatal openings matched such
events within two seconds. In 232 of 283 cases a top-level retreat was in
progress at death or had ended within half a second. These categories
overlap. A death during retreat does not establish that continuing combat
would have been better. Mifezoka accounted for 92 observed deaths and only
two linked fatal openings. Of those 92 deaths, 51 occurred within a minute
of a recorded resurrection.

A separate replay of mid-fight checkpoints would continue 1,919 of 1,920
evaluable fights with progress. It would also continue 282 of 302 fights
the old controller broke off. For these interrupted fights we cannot observe
the result of continuing. This is a large behavioral change worth testing
in matched live encounters before estimating a survival benefit.

### Reproduction

Set `run` to the archived run directory. Each line of output is a decision.
Use `actual.death` and, for survivors, positive `actual.xp` to identify the
two groups. The first three hours end at 1798273691.0484462. Use
`resolved_at` for outcome timing and `stamp` to group decisions.

```sh
run="$HOME/.local/share/wowswarm/benchmarks/generalized.KVtQsxmC"
out=$(mktemp -d)
for agent in "$run"/[A-Z]*/; do
    name=$(basename "$agent")
    replay=(python scripts/replay-commitments.py "$agent" --end 1798327691.0484462)
    "${replay[@]}" --probe-hp 20 35 > "$out/$name.updated.jsonl"
    "${replay[@]}" --probe-hp 20 35 --train-until 1798273691.0484462 > "$out/$name.fixed.jsonl"
    "${replay[@]}" --skip-deferred > "$out/$name.withheld.jsonl"
    "${replay[@]}" --freeze > "$out/$name.first-change.jsonl"
done
python scripts/replay-breakoffs.py "$run" --seconds 64800 > "$out/continuation.jsonl"
```

# Why the swarm stalls after the starting quests

The agents can execute individual skills. The system rarely turns the outcome of a dangerous encounter into a lasting change to the next encounter. The main gaps are in real-time control, the choice of what to learn from, and the evidence required to keep a revision. There is a separate failure in deciding when work is finished or its premise is false.

## How to use this review

This is a historical diagnosis and proposed work plan for Phase 3. The measurements predate the changes proposed below. Check [the development requirements](../REQUIREMENTS.md#phase-3-structured-memory-and-measured-learning) and the current implementation before starting work. The central test is whether an experienced agent changes its behavior on a held-out task and does better than a fresh agent with the same code.

The source links refer to the implementation at `e67a0d3`. Run names and journal line numbers identify local evidence under the operator's private benchmark directory. The tables below summarize the evidence for readers without that archive.

## Evidence and scope

The review covers the first seven hours of two ten-character runs, starting at their recorded window start. The previous run used the earlier road implementation. The current run used the live road worktree based on `b0c34b1`. Both used Qwen3.5 9B for planning, Qwen3 14B for learning and Qwen2.5-VL 3B for map search. The cohorts also differ in deployed changes, encounters and timing. The recurring patterns are more informative than the difference between cohorts. Previous run `learning-live-search-route.7wrisu94` · Current run `road-fix-live-compare.T8BIdR`

| First seven hours | Previous | Current |
|---|---:|---:|
| Quest reward packets, hour 1 | 23 | 21 |
| Quest reward packets, hours 2–7 combined | 21 | 19 |
| Deaths from player health updates | 284 | 221 |
| Damaged by at least two sources in the last 15 seconds | 224 | 166 |
| Death within 50 yards of a prior death in 15 minutes | 152 | 117 |
| Death within 60 seconds after resurrection | 59 | 57 |
| Death with no active planner skill recorded | 135 | 110 |
| Death during retreat | 81 | 64 |
| Fatal retreats begun at or below half health | 67 | 53 |
| Death during fight | 65 | 40 |
| Planner prompts | 9,911 | 10,458 |
| Prompts with recent death locations | 2,038 | 2,134 |
| Prompts with authored skill notices | 7,337 | 3,831 |
| Prompts with recalled episodes | 0 | 0 |
| Planner responses requesting episode memory | 0 | 0 |
| Temporary reactions armed / selected | 67 / 0 | 41 / 0 |
| Revisions published / trials started / accepted | 154 / 109 / 0 | 199 / 175 / 0 |
| Comparisons missing a suitable starter / all comparisons | 73 / 83 | 297 / 313 |

I counted the first player-specific zero-health update per life, resetting on resurrection, and paired it with the nearest death episode within five seconds. All 505 matched. I excluded 21 additional death episode records without a matching new zero-health transition. I counted distinct sources of positive melee or spell damage since the later of resurrection or 15 seconds before death. The radius check uses horizontal distance on the same map. The categories overlap. Damage sources do not establish who initiated a pull. The active attempt is a snapshot at death, and a missing attempt can include gaps between skills, inspections or recovery. It does not prove the GPU caused the death.

I counted planner inputs from the actual serialized messages, episode recall from `recalled_memory.episode`, requests from response text, and reaction selection from scheduler trace records. A publication makes code available for trial. A trial can have several attempts and some have no comparative assessment. Early publications can also expire or be superseded. A failed comparison is distinct from a failed maneuver.

## Where the previous approaches helped and where they stopped

| Approach | Evidence | Consequence |
|---|---|---|
| Whole policies and journal feedback | The policy-revision branch at `4f0a88e` had the model write sandboxed policies and reuse skills. The later phase introduced typed skills, versioning, replay and trials. | Reuse the current executor. Let the agent select a persistent policy for a whole encounter. Free-form program synthesis is expensive for changing one decision. |
| Recovery in the game API | Drafts `959146f` and `2d446e6` escaped attackers after revival. The earlier soak session recorded individual recoveries. Main kept recovery mechanics, including reclaim delays, safer positioning and the Spirit Healer choice. | A recovery can succeed and immediately feed the same failed plan. Measure safe exit and subsequent progress. Keep tactical preference in a replaceable agent policy. |
| Combat and travel controls | `4dbb307` removed forced retreat from fight. `bf03870` stopped search movement on combat. `3e5251d` gave mobs exact identities. | An interrupted search still needs a next local decision. Exact identity is necessary for dispatch and too restrictive for comparing similar encounters. |
| Authored safety behavior | A held-out precontact guard detected a higher-level pack and proposed northwest. The point was off mesh. The experienced planner had also lacked the skill description. | Give the agent feasible approaches and exits before asking it to choose. Check the entire route and invalidate it on new observations. Direct test `phase3-held-out-safe-route.NLiZGm/precontact-direct.json` |
| Lesson delivery | The held-out worktree has an experimental reserved lesson slot. In the broken-gear trials all three experienced agents replaced the weapon. All six characters survived. The broader suite often failed to retrieve the lesson. | Delivery, adoption and benefit need separate measurements. The production context still adds episode rows late. Experimental checkout `codex/phase-3-held-out-quest` (local changes in `runtime/context.py`) · [Live context](../src/wowswarm/runtime/context.py#L837) |
| Larger reviewers | In 24 held-out trials the fresh, 14B-advice and 32B-advice groups completed 7, 6 and 7 tasks out of eight. Every arm had zero deaths. The 32B swap moved live planner p95 from 19.8 to 43.2 seconds. | The tasks had little room for a survival improvement. The larger reviewer sometimes supplied better advice but gave no aggregate advantage here. Results `segment-reviewer-14b-32b.0SLznj/comparison.json` |
| First-person vision | The archived cave experiment at `44fe00c` gave both arms the same restrictions and goal. Vision had four accidental pulls and text seven. Both died before spotting Yarrog. Both could request a small displacement and get a long detour. | Use geometry and route cost directly in motion control. Keep vision for occasional ambiguity. One pair cannot estimate a general vision effect. Experiment `44fe00c`, `experiments/vision-planner/README.md` |
| Hourly 27B dreams | Five matched pairs. After waking, advice appeared in 2,440 prompts. The two subsequent windows produced four rewards versus three and 137 releases versus 152. The treatment excluded generated skill code. | The advice trial was small and the arms differed before treatment. It leaves open the value of offline review that produces tested policies. Dream study `dreaming-live-ab.3Dv9iy/readout.md` |

## Three failures worth reproducing before another long run

### An intended retreat arrives too late

In a later Kamisisi encounter, the planner saw full health and no combat. A fight response finished while engage was still working. The next recorded planner decision came about 42 seconds after that completion. At the next prompt the character had 28/128 health and four active attackers. The server reported zero health about 1.5 seconds later. That model call took 4.5 seconds. The retreat decision was processed about 12.7 seconds after death. The subsequent ghost decision also crossed a resurrection. Decisions `road-fix-live-compare.T8BIdR/Kamisisi/decisions.jsonl:6861` · Server update `road-fix-live-compare.T8BIdR/Kamisisi/client.jsonl:60511`

The wakeup worker can generate replies while a skill runs. The main loop requests another wakeup, waits for admission and then takes a queued reply, discarding its wakeup ID. The single-slot queue uses a nonblocking put. In the latest seven hours, 2,577 of 10,449 processed decisions had a newer admission after the most recent logged model completion. In 883 cases a step had also ended since the latest completion. These are ordering flags. They do not prove every affected decision was wrong. Add request IDs to both audit records to measure exact reply age, discarded outputs and state mismatches. [Consumer](../src/wowswarm/evaluation/quest_baseline.py#L3404) · [Producer](../src/wowswarm/evaluation/quest_baseline.py#L3060)

The live scheduler installs stops for search and map search. The optional callback fields take arbitrary strings and exact event matches. Of 108 armings across both cohorts, 66 named `combat_start`. The client exposes `attack_started` and `unit_changed`. Provide a typed condition backed by observed combat state, check it on activation and on changes, and allow binding the actual attacker at trigger time. Keep the policy in effect during inspection and inference. [Scheduler setup](../src/wowswarm/evaluation/quest_baseline.py#L2170) · [Client events](../src/wowswarm/client/gameplay.py#L560)

### A revision that cannot pass validation

Revising a shipped skill requires a hypothesis. All supported proof forms require the name of an input from the inherited public schema. Retreat has an empty schema. No same-name retreat revision can meet those requirements. The present proof language also lacks durable escape, avoiding an additional attacker or remaining alive after combat. [Revision rules](../src/wowswarm/runtime/learning.py#L766) · [Hypothesis validator](../src/wowswarm/runtime/hypothesis.py#L44) · [Retreat schema](../src/wowswarm/evaluation/quest_baseline.py#L364)

Even a valid revision needs a matching baseline with identical inputs. A fight can carry an exact creature GUID. Further checks include a start within six yards, similar health and resources, same level and combat state. All 262 current fight comparisons lacked a comparable baseline. Across skills, 75 assessments contained candidate evidence and all 75 lacked a baseline. The trial can be rejected after three unproven attempts. Keep strict entity binding for executing actions. Compare outcomes across appropriately matched situations and keep missing evidence distinct from a proven regression. [Lookup](../src/wowswarm/runtime/library.py#L841) · [Matching](../src/wowswarm/runtime/hypothesis.py#L144) · [Decision](../src/wowswarm/runtime/library.py#L917)

### A successful fight that validates the wrong objective

Vufevulo saw an empty log and an offer explicitly marked unaccepted. The planner called it active. Later a pending skill described several kills as part of that quest. Its notice mentioned Kobold Camp Cleanup in 909 of 944 prompts. The character registered 672 successful fight steps, zero quest kill credits and one reward from a different quest. The false premise preceded the notice, which repeated it. XP made continued farming partially productive under the level-20 goal. Initial decision `road-fix-live-compare.T8BIdR/Vufevulo/decisions.jsonl:52` · Pending notice `road-fix-live-compare.T8BIdR/Vufevulo/decisions.jsonl:194` · Empty log `road-fix-live-compare.T8BIdR/Vufevulo/client.jsonl:1135`

The live loop builds a durable plan containing one observed step. The episode detector looks for repetitions of exact actions and arguments and resets streaks on resurrection. In a death without an active attempt the learner can fall back to the last action. This is weak evidence about the decision that made the situation dangerous. [Plan](../src/wowswarm/evaluation/quest_baseline.py#L3817) · [Episode detection](../src/wowswarm/runtime/episodes.py#L60) · [Attribution](../src/wowswarm/runtime/learning.py#L164)

## Proposed division of responsibilities

```mermaid
flowchart TD
    P["Strategic planner"] -->|Chooses objective, policy and fallback| I["Durable intention"]
    I -->|Supplies conditions for progress and reconsideration| C["Local agent policy"]
    C -->|Issues actions| G["Game client"]
    G -->|Streams observations| C
    C -->|Reports completion, blockage or risk| P
    C -->|Records actions and consequences| E["Encounter history"]
    E -->|Supplies comparable encounters| L["Learning"]
    L -->|Updates tactic preferences| C
    L -->|Supplies relevant evidence| P
    L -->|Identifies missing behavior| A["Skill author"]
    A -->|Offers a sandboxed candidate for trial| C
```

### Example of a persistent intention

The following is an illustrative agent decision. The planner should choose the objective, assumptions, evidence and fallback from its own observations. The runtime can track their validity across decisions without parsing quest text or selecting objectives.

```yaml
intention: Obtain a Felstalker Hoof
assumptions:
  - Call of Earth appears in my active quest log.
  - Felstalkers may drop the required item.
approach:
  - Locate an isolated Felstalker.
  - Defeat it and inspect its loot.
expected_progress: My count of Felstalker Hooves increases.
reconsider_when:
  - Several kills produce no evidence of the item.
  - Approaches repeatedly cause death.
  - No safely reachable target exists.
fallback: Pursue another objective and return stronger.
```

Record which assumptions are confirmed, uncertain or contradicted, with links to current observations. A competing example would be a crafting intention that checks a recipe and inventory, tries a craft, then requires an output receipt. A kill, a successful cast or a movement receipt by itself says little about the intended outcome.

### What learning should change

A death during retreat can originate in a much earlier route choice. Compare successful and failed approaches, the initial pull, subsequent attackers, combat execution, escape, recovery and return to useful work. A character should be able to change its willingness to take a similar risk from its own recorded experience even when inference is unavailable.

A small Bayesian outcome model on CPU is a reasonable first experiment. For each available tactic and comparable situation, track opportunities, survival, useful progress and time spent. Include observed threat count, relative level, resource state and exit availability. Estimate uncertainty from sample counts and preserve the distinction between untried and ineffective tactics. For example, compare retreating toward recently traversed ground with retreating into unknown ground. Account for starting health and threat exposure before attributing any difference to the tactic. Use held-out live trials to check the choice.

## Proposed implementation order

| Priority | Change | Evidence to collect before proceeding |
|---|---|---|
| 1 | Repair reply ordering, reaction registration and episode delivery | Replay recorded failures. Verify that a relevant lesson reaches the serialized prompt, a valid callback actually fires and stale commands expire. |
| 2 | Allow input-independent outcome evidence and repair trial matching | Demonstrate a same-name retreat revision with sustained combat clearance and survival as proof. Exercise acceptance, rejection and insufficient evidence. |
| 3 | Introduce the standing survival policy | Verify local response to new attackers with a planner deliberately delayed by 30 seconds. |
| 4 | Update tactic preferences from whole encounters | Compare fresh and experienced agents in unseen dangerous areas with identical controllers. |
| 5 | Persist intentions, assumptions and reconsideration conditions | Replay the unaccepted quest and a non-quest example. Verify the agent changes course after contradictory evidence. |
| 6 | Return to ten-agent comparisons | Measure progression, recurring failures, death rates and inference cost over matched windows with frozen code. |

## Experimental design

1. **Repair observability and timing.** Replay a waypoint publication during an action, a death while an answer is pending and a resurrection with a queued ghost command. Correlate replies with plan version, life, selected entity and relevant preconditions. Consume a valid reply immediately. Supersede incompatible work. Test that invalid event names fail at authoring time and that local reactions execute during a deliberately delayed model call.
2. **Give the agent a replaceable local survival policy.** Have the planner select a standing policy before departing. An initial hand-authored policy is a disclosed baseline. The sandbox can expose path length, observed threats along the path, nearby exits and recent safe positions. Let the policy choose approach, commit, retreat or defer. Re-evaluate during movement and fights. Keep the existing API identities and player visibility rules. The host provides execution and observations. Tactical thresholds and preferences live in the agent policy.
3. **Carry a testable intention across calls.** Let the agent state its premise, expected observation, conditions for stopping and alternate activity. Bind the premise to a player-visible fact when available. If missing, let the agent investigate before committing. Track one intention across tagged targets, deaths and restarts. Measure its specific progress separately from side benefits such as incidental XP. Keep unverified advice out of current facts.
4. **Learn cheaply before synthesizing code.** Record route choice, first contact, additional attackers, resource state, exit and subsequent progress as one encounter. Update a small per-character table of outcomes for comparable encounters. Start with a few agent-selectable tactics and a conservative prior. Score safe progress per minute, death and new pulls separately. Give uncertainty its own state. Only ask a model to propose a new behavior after existing choices consistently fail. Use replay for preconditions and timing. Use matched live trials for counterfactual outcomes.
5. **Separate the tests.** First measure the new controller with learning off against the repaired baseline. Then freeze code and compare the same controller with and without its own prior experience on unseen layouts. Use paired starts, rotate the order and keep model, level, gear, ability set and elapsed time fixed. Test an isolated enemy, a tempting enemy behind a pack, corpse recovery with a dangerous approach and a quest offer with no active objective. Include both safe-to-continue and should-disengage cases. Measure credit, rewards, XP, additional attackers, repeat deaths, recovery to useful work, idle time and inference cost. Keep each agent’s memory private.

Start with one disposable pair and a delayed planner for control tests. Then use multiple paired starts per condition and report paired differences with uncertainty. Only claim learning if saved experience changes the choice in an eligible situation and improves held-out outcomes without hiding in safety. Keep the broad ten-agent soak as a final integration check. [Requirements and evaluation gate](../REQUIREMENTS.md#L186)

## Hardware allocation

Keep the same 9B planner for the first comparison. Aim for one strategic call per 60–120 seconds per agent plus exceptional replans. For ten agents that is 300–600 routine calls per hour versus about 1,494 inputs per hour in the current seven-hour trace. Run local decisions and outcome updates on CPU. Pause open-ended authoring during the initial tests, then admit the resident 14B learner only for selected recurring failures. Retain 3B vision for map questions when needed. Reserve a larger model for offline investigation. The earlier ten-agent 9B test reached 23,494 MiB on a 24,564 MiB card with median GPU utilization of 99%. Test a shared 14B planner separately once the request rate falls. Hardware measurements `planner-7b-vs-9b.Uhdf1q/report.json`

## Replaying pull decisions after the combat redesign

This section describes the retired predictors. Run the commands below from checkout `3fb09ee`. See the [current baseline](encounter-learning.md#baseline-for-outcome-learning) before planning another experiment.

The three local estimates now distinguish opponent difficulty, escape quality and verified work. A forced break from a fight is evidence against committing at comparable strength. A retreat can clear combat without another pull even when the next work result is unknown. Reaching safety alone supplies no quest, XP or item evidence. The controller checks a lone opponent before offering a pull, at dispatch and along an approach route. It still handles active attackers. The initial deferral threshold is 1.5 effective same-opponent observations and an estimated 60% chance of death or forced withdrawal. This is a policy setting to evaluate in live trials.

Run the replay from the project root with the private client data directory set in WOWSWARM_DATA_DIR.

```sh
run="$HOME/.local/share/wowswarm/benchmarks/three-local-loot.TmIOGONe"
.venv/bin/python scripts/replay-pull-decisions.py "$run/Goloravu" --end 1798238752.1261876
```

The first three hours contained 87 recorded decisions to proceed before contact. The replay reconstructs visible creatures from the client journal, carries the last earlier observed loadout forward, and uses the recorded escape-path status. It freezes learning at the first changed decision. Subsequent rows probe the saved policy at historical positions. They cannot establish which positions a live agent would have visited.

| Encounter | Previous Tunneler fights | Estimated risk | Without experience | With experience |
|---|---:|---:|---|---|
| 88 | 0 | 7.6% | Proceed | Proceed |
| 92 | 1 | 45.5% | Proceed | Proceed |
| 96 | 2 | 64.3% | Proceed | Defer movement 6.57 seconds before contact |
| 104 | 2 | 64.3% | Proceed | Defer the target 6.83 seconds before contact |

The two earlier fights were against one spawn. Encounter 96 involved a different spawn. The experienced controller deferred all 16 subsequent Tunneler approaches across five spawns, including repeated decisions within a single encounter. It allowed the other 69 approaches. Encounter 100 was a stationary attack after an already refused approach and had no voluntary pull to replay. Measure unsolicited contact and actual deaths separately in the next live run.

For new runs, use the private decisions journal for pull forecasts and escape rankings. Each ranked escape compares the same candidate routes with and without learned evidence. The encounter archive includes alternatives and the default decision for dispatched tactics. The launcher also enables outdoor terrain-water checks. These rely on installed map tiles and cannot classify missing tiles or water that exists only in building geometry.

### Reassessing a live exchange

The controller also uses incoming damage, damage per hit, hit cadence, outgoing damage and the enemy's remaining health. On this server an ordinary hostile can be reported with a maximum of 100 regardless of its real HP. For those bars, calibrate against observed damage and fractional depletion. Use an unmasked maximum directly. A gap over eight seconds restarts the rate window while retaining the encounter totals. Damage from another character invalidates the solo projection.

Before pulling, at least 1.5 effective observations of comparable exchanges can justify deferral if predicted finishing health falls below 30%. This is independent of the earlier intervention threshold. During combat, two successive damaging hits must support the warning before the controller can interrupt a fight early. The first projection needs at least three incoming hits and four seconds. Local defense checks for a direction without additional visible exposure and the retreat skill checks the path. A predicted withdrawal supplies partial damage evidence without treating the forecast as a confirmed death.

Use the replay command above with `--exchanges` to start each recorded fight without prior experience. The replay uses recorded packets and the opening view. It cannot reconstruct all moving hazards or prove that a retreat would succeed. Across the original ten characters, 332 of 438 fights supplied enough evidence for a projection. Six of 15 interrupted fights would have stopped earlier, including all five of Goloravu's Tunneler fights. Of 421 confirmed kills without a handoff, 322 supplied a projection and none triggered an early exit. These traces informed the reset fix, so validate on a fresh fleet before treating the results as general.

# Live swarm behavioral rule inventory

This records the changes from `6eaf62e` to `0c21555` for the December 26, 2026 fresh swarm. A row describes a decision rule or a related family of checks. Several rules had multiple enforcement points. The paths below are relative to [src/wowswarm](../src/wowswarm).

## Decisions delegated to private outcome predictions

| Former rule | Where it operated | Replacement |
|---|---|---|
| Force escape or reject an approach when the strongest enemy is at least two levels above the character. A skull counted as ten levels higher. | [Local defense](../src/wowswarm/evaluation/survival.py), `_must_escape` | Level difference and skull observations are features. A level 1 can try a level 3. |
| Force escape or reject an approach with more than one threat. A neighbor within 14 yards could count before contact. | Local defense, `_must_escape` and `_target_threats` | Observe pack size and actual attackers. Compare predicted consequences. |
| Force escape below 30% HP. | Local defense, `_must_escape` | Current and maximum HP and their ratio are inputs. |
| Retreat at or below 40% HP when balanced or 60% when cautious. Interrupt a running fight on the same test. | Local defense, `contact`, `disengage` | Recompute fight versus retreat without writing a dispatch for each event. |
| Defer pulls and exposed approaches below 50% HP when balanced or 75% when cautious. | Local defense, `_unsafe_approach` | Evaluate requested pulls even at low health. |
| Make `avoid_combat` an absolute veto. | Local defense, `_must_escape` | The planner's stance affects harm weighting and breaks ties. Evidence can outweigh it. |
| Force retreat for four seconds after a failed fight. | Local defense, `defend` | Recompare after the failed action. A half-second dispatch backoff applies to either failure. |
| Fight only the nearest attacker. | Local defense, `contact` | Score each attackable identity and retreat. Distance orders tied attackers. An ongoing fight retains its target. |
| Give the starter defense a fixed +0.16 bonus. Skip prediction altogether during an emergency. | [Predictive policy](../src/wowswarm/evaluation/outcome_policy.py), `defense`, and local defense | Compare predicted gains, losses and time. Update the damage estimate during combat. |
| Hide both combat skills and `goto` for a target after one risky pull. Reject a later approach by GUID. | Local defense and [planner schema and dispatch](../src/wowswarm/evaluation/quest_baseline.py) | Re-evaluate learned deferrals for the specific action and GUID. A deferred fight does not bar approaching, engaging or defending against that creature. |
| Preserve a blocked approach until the character or target moved five yards or exposure changed. | Local defense, `_blocked_approaches` | No cached hazard veto. Actual route failures remain observations. |
| Treat a hostile near any route segment as grounds for an approach veto. Reject an escape detour near any additional hostile. | Local defense, `route` | Only defer a voluntary leg when experience predicts poor contact outcomes beyond uncertainty. Escape stays available. The navigation service still verifies paths. |
| Discard previously traversed exits within 24 yards of a hostile. Rank exits by exposure, distance from attackers and a 12-yard bonus for familiar ground. | Local defense, `remember`, `retreat_points` | Include observed traversal history as candidate exits. |
| Preselect the safest exposure class and rank by a handwritten pull and clearance formula. Only eligible routes in the winning class reached prediction. | [Retreat skill](../src/wowswarm/evaluation/quest_skills.py), `_rank_escape_routes`, and [route features](../src/wowswarm/runtime/route_risk.py) | Compare all walkable previews within the route probe budget. Keep geometry and exposure features. |
| Penalize exploration by 180 equivalent yards times estimated pull risk and multiply town or regional gain by exp(−4 × risk). | [Local exploration](../src/wowswarm/runtime/exploration.py), `propose` | Rank coverage per distance, then use learned movement outcomes for costs, survival and progress. |
| Permit route exploration only above 80% HP, outside combat, with no attackers, pull pressure below 0.12 and predicted harm below 0.12. | Predictive policy, `routes` and `_choose` | Sample close alternatives using uncertainty. The search skill still handles combat interruptions. |
| Add +0.20 for a listed sale, +0.15 for repair, and −0.25 for a negative armor change. | [Planner opportunity ranking](../src/wowswarm/evaluation/action_choices.py), `rank` | Preserve prices, gear comparisons and service observations. Rank using predicted outcomes. |

## Resurrection and navigation

| Former rule | Where it operated | Replacement |
|---|---|---|
| Automatically recover the corpse until two deaths within 50 yards, then ask the planner. Delay failed automatic retries by 30 seconds. | Planner run loop, local defense and `_repeated_deaths_near_corpse` | Compare available recovery methods. The planner decides on a cold start, a tie, or a failed local attempt. Death history remains visible. |
| Permit a learned home escape only after three deaths within 100 yards and a bind outside that radius. Boost the score by up to one based on death count. | Predictive policy, `emergency_return` | Compare recovery, death, subsequent progress and duration for corpse, Hearthstone and Spirit Healer methods. No minimum death count or bind distance. |
| Hide Spirit Healer recovery after two deaths within 20 yards of each observed healer or graveyard. | Planner, `_resurrection_options` | Deaths are evidence. Visibility or an observed release location, costs and sickness remain relevant. |
| Treat 30 yards around hostiles or 45 around skulls as unsafe. Keep threats for 60 seconds and hints for 240. Add old death sites after two nearby deaths. Require a fixed clearance improvement. | [Recovery skills](../src/wowswarm/evaluation/scenario_skills.py), `_reclaim_threats` and `_safer_reclaim_position` | Measure actual reclaim location, visible clearance and delayed death. Reposition for an estimated improvement on reachable ground. |
| Prefer shore by hostile count. Reposition up to four times and refuse a chosen reclaim when any enemy remains inside its radius. | Recovery skills, `_dry_reclaim_position` and `recover_corpse` | Keep reachability, dry ground, reclaim distance, current corpse marker and server delay checks. No enemy veto. |
| Retry an unsafe reclaim up to seven times with six-second sleeps. Abort a requested home cast solely because combat began. | Recovery skills, `recover_and_hearth` | Make the requested attempt with a living caster and available item. Observe cast and teleport results. |
| Automatically swim to shore with 15 seconds of breath left or drowning damage in the last three seconds. | Local defense, `_leave_water` | Report breath and damage. The planner can request `leave_water`. |
| Automatically dispatch geometry recovery after repeated nearby navigation failures, infer a remembered destination within 250 yards, and schedule another attempt after 90 or 180 seconds. | Planner run loop and [navigation recovery](../src/wowswarm/runtime/navigation_recovery.py) | Report blocked routes. The planner can request an on-foot `recover_geometry` attempt. |
| Automatically spend a ready Hearthstone and then invoke realm Unstuck when an on-foot escape fails. | Navigation recovery, `recover_geometry` | Separate requests for walking, item use and `unstuck`. |
| Ban replay of a blocked route, including alternate approach skills for the same named target. | Planner dispatch and navigation recovery, `repeats_blocked_route` | Keep failure evidence and validate each actual route. |

## Repetition, revisions and interactions

| Former rule | Where it operated | Replacement |
|---|---|---|
| After three equivalent failures or unchanged results, hide the whole skill and reject dispatch until progress or a revision change. | Planner run loop, schema and dispatch | Keep stalled-skill telemetry and learning episodes. Repeating a legal request is possible. |
| Suppress skills with repeated failures during ten unproductive actions in at most four sampled areas, with skill-specific exemptions. | Planner, `_stalled_attempts` and schema | Supply recent failure counts and prior observations without a `try_other_skills` ban list. |
| Reject one decision for compulsory review after two returns to the same state with the same arguments. | Planner dispatch, `cycle_review` | Provide the return count as context. |
| Pause a skill for a turn after the same invalid selector is repeated. | Planner selector handling and schema | Validate actual selectors and report the error. Other valid targets remain available. |
| Remove `search` from the response schema whenever combat is detected. | Planner schema | Contact still interrupts movement and wakes local defense. Removing a schema restriction does not make a combat-interrupted search finish. |
| Exclude defense trials unless exactly one attacker is present, it is a creature of known level at most one level higher, and character health is at least 30%. | [Defense trial adapter](../src/wowswarm/runtime/defense_trials.py), `_eligible` and local defense | Permit comparable trials in difficult encounters. Require a matching starter observation, stable opening, valid target, bounded probe and measurable evidence. |
| Refuse walking, searching or traveling to a nearby exhausted trainer or previously checked shop. | [Profession skills](../src/wowswarm/evaluation/profession_skills.py) and planner selectors | Keep valid destinations even if the catalog has no new opportunities. |
| Hide or reject opening a trainer if already open or no affordable new training is known. | Profession skill schema and `open_trainer` | Allow refreshing observed trainers. Learning an offer still requires eligibility and funds. |
| Hide or reject opening a shop until newly affordable stock or missing reagents change. | Profession skill schema and `open_vendor` | Allow revisits while retaining remembered stock. Actual purchases require valid available stock and money. |
| End a requested rest at 80% HP. | Starter `rest` skill | Full health or the bounded skill duration ends the attempt. Combat can interrupt it. |
| Automatically repeat a supplied heal below 60% HP. | Legacy spell-enabled fight implementation | A requested heal can be attempted once when health is missing. The live planner's starter `fight` remains target-only. |

## Prompt instructions softened or removed

These came from the system prompt and descriptions in `evaluation/quest_baseline.py` and `evaluation/scenario_skills.py`. They influenced the language model without enforcing an execution constraint.

| Former instruction | What is supplied now |
|---|---|
| Prioritize markers or remembered offers over kills with an empty log and return to the remembered giver. | Current log, markers, previous offers and reward history. |
| Fight and loot named mobs for an item, or test plausible sources. | Quest text, required quantities and confirmed sources. |
| Equip a carried bag when full. | Available bag slots and the effect of equipping a bag. |
| Prefer road instructions over lessons, continue in bounded legs, skip junctions, then switch to goto or search. | Directions and the capabilities of each traversal skill. |
| Wait during relevant casts, interact immediately when in range, and change action after an unchanged result. | Cast interruption mechanics, interaction range and state-return evidence. |
| Heal at low health, respond to attackers before pursuing another target, or retreat based on level or HP. | Available spells and items, attacker identities, stance and predicted consequences. |
| Prefer safe reclaim or Hearthstone after repeated deaths and reserve Spirit Healer for danger. | Available methods, observed outcomes, costs, sickness and cooldown. |
| Switch to safer work after a deferral, avoid all state-return pairs, or survey a settlement proactively. | Reasons for deferrals, return counts, and survey capability. |

## What remains fixed

This is a hybrid planner and predictive controller. It still has human-defined objectives, utility weights, similarity scales, candidate generation, tie ordering and exploration parameters. The planner chooses goals and high-level skills. Ranked opportunities are suggestions. Learned pull deferrals and delegated tactical choices can affect execution directly. Unknown outcomes stay unknown.

Game mechanics, visibility, exact identity binding, cooldowns, resources, navigation feasibility, event interruption, trial evidence, action timeouts, sandbox limits and server confirmation remain enforced. The starter skills still implement their own actions. For example, retreat generates paths away from attackers and combat uses known attacks. The model does not synthesize every movement or rotation from scratch.

The comparison uses ten new characters with the same class and race mix, planner, learner, goal and frozen movement prior. The old run's journals and databases remain separate. Compare equal elapsed windows, and distinguish an attempted action, a model deferral, a changed dispatch and server-confirmed progress. A fresh run changes several decisions at once and cannot isolate the contribution of any single rule.

## Combat attribution and replay

The [shared valuation](../src/wowswarm/evaluation/utility.py) uses observed work, XP, loot, sightings, normalized resource changes, durability loss, survival, resurrection and elapsed time. Its weights are design choices. The agent estimates the outcomes from its own history. Completing a call, clearing combat and interrupting a skill carry no intrinsic reward or penalty. An interrupted fight remains in the journal with its partial observations, but it is excluded from training as a completed encounter.

Time windows start at dispatch. The 5, 30 and 120 second observations describe what happened under subsequent play. They overlap, so estimates are blended. A death ends the observation. Unknown intervals stay missing. A running skill can last beyond 120 seconds and contributes its final outcome when it ends. The starter fight returns control after 45 seconds. Immediate retries of the same revision against the same opponent can form one example if combat and journal identity persist across the handoff. The handoff expires after three seconds.

During combat a local comparison uses player and opponent health fractions, recent damage rates and additional attackers. The damage projection is an approximation. It assumes pressure declines as attackers die. It cannot guarantee that an escape route will work. A switch requires evidence beyond the model's uncertainty. Bounded random draws are made at eligible dispatches, never on individual combat events.

Run `python scripts/replay-breakoffs.py RUN_DIRECTORY --seconds 1800` against a recorded swarm. The replay reads the SQLite journals in read-only mode. It uses the balanced stance, recorded combat checkpoints and private direct outcomes from previous fights and retreats. Old runs have no timed labels or reliable history of recently traversed exits. The comparison measures decisions on the recorded trajectory. It cannot establish that continuing would have won, or that leaving would have saved the agent.

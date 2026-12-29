# Local planner skill audit

December 28, 2026 · 20-agent local run · 19:10:02–20:42:12 Pacific

The 20 saved skill libraries and the disposable Call of Earth character exposed the same 33 public names. The fleet sample includes 99,172 recorded foreground steps. The table covers those names. Profession scenarios, benchmark-only skills, sandbox primitives and planner tools are separate interfaces. Suggested names below are proposals. No public name was changed.

## What affected play

* **The local planner can lack a candidate even when the adviser knows the objective.** Vurafelo's adviser correctly identified the place and direction in Call of Earth. It read the quest, events, actions, tactics and manual. It did not read a skill contract. The initial brief lists skill names. It wrongly described incremental scouting as the only supported method. The CPU planner had a saved quest origin, but no proposal to explore for the place in the quest prose. Its other proposals and a one-shot move did not carry that intent forward. A clearer name alone cannot generate an option.
* **Most scouting calls never moved.** Of 61,138 calls, 60,637 failed endpoint projection. Of those, 60,579 repeated the same heading and distance from the same rounded position on the same character. Those repeats accounted for about 3.8 aggregate agent-hours from the latest local plan to its step record. This is a descriptive estimate across agents. A better measure of waste after changes is time per newly reached viewpoint. The updated planner excludes recent failed endpoints. It can still pick many different unreachable endpoints.
* **Seeing a name is weaker than finding a usable target.** Of 3,819 completed map searches, 307 verified a new sighting. Of 3,316 reports of an observed target with no verified effect, 3,293 followed a map search with identical arguments and rounded end position. A synthetic snapshot containing only a dead boar satisfied the map search stop check. Nearby search ignored it. The step logs alone cannot distinguish existing live contacts, corpses, stale observations and other cases for every report. Searching for a corpse can itself be legitimate. The caller needs to express the target it can use.
* **Dispatch counts overstate combat.** 17,019 of 28,110 fight steps returned a prediction-based deferral. The policy can also recommend rest or reject a route. Measure actual pulls with combat events and separate them from decisions, deferrals and kills.
* **Bag equips lost credit.** All 19 completed equip steps without a verified effect reported bag slots. The verifier compares equipment slots. The equipped-bag flag lives on inventory stacks. Check that flag and bag slot separately.
* **Death attribution is incomplete.** Four of 16 recorded spirit releases were within 45 seconds after a travel step explicitly interrupted by contact. That is an association. Travel can bring the player into danger earlier, and combat can already be underway at interruption. Compare the first hostile attack with movement start, path and local defense before judging causality.

## Names and behavior

Counts below are foreground `step` records in the fleet window. Local reactions can also act. A zero here does not establish absence of that behavior. The last column describes name changes worth considering or says keep. Related changes to evidence and candidate generation are separate.

### Movement

| Name | Calls | Actual behavior and limitations | Suggested name |
|---|---:|---|---|
| `scout` | 61,138 | One projected move of 10–70 yards on a compass bearing. No named target. A partial path now requires replanning. | `move_by_bearing` |
| `search` | 0 | Probes nearby ground, up to three candidate probes per call. A bearing narrows the pattern. Can approach a match or use a remembered position. Now checks exact zone and subzone labels too. | `search_nearby` |
| `map_search` | 3,926 | In local mode, tests a named target and normally plans one reachable viewpoint using saved coverage and possible search regions. May return done with the target still missing. An explicit heading biases the next leg relative to the current position. | `explore_for` |
| `goto` | 282 | Approaches a visible unit, last sighting, named minimap marker or learned pin. Cannot infer a position for arbitrary text. Arrival at a pin can differ from reaching a unit. | `approach_known_target` |
| `travel` | 1 | Routes to a discovered travel destination. Accepts a destination in the travel graph. | `travel_to_known_place` |
| `follow_road` | 0 | Follows a nearby road by initial heading for a requested 20–150 yards. Can stop early at a junction or end. | `follow_road_segment` |
| `survey` | 0 | Checks one viewpoint for services around a known settlement or service cluster. May find nothing. | `survey_services` |
| `recover_geometry` | 10 | Tries a local walkable escape on foot. | `walk_out_of_obstacle` |
| `unstuck` | 1 | Requests server relocation subject to eligibility and cooldown. | `request_unstuck` |
| `leave_water` | 0 | Searches for a reachable dry exit and moves there. | Keep |

### Interaction and inventory

| Name | Calls | Actual behavior and limitations | Suggested name |
|---|---:|---|---|
| `talk` | 374 | Approaches a visible NPC and opens a dialog. An offer preview does not prove eligibility. | `open_dialog` |
| `choose_dialog_option` | 0 | Selects a conversation menu entry. The combined UI also lists quest actions dispatched as separate skills. | `select_conversation_option` |
| `read` | 0 | Requests an observed quest's details. | `read_quest` |
| `accept` | 213 | Requires an open quest offer from the NPC. | `accept_quest` |
| `turn_in` | 124 | Approaches the recipient, requests completion and claims the reward. May pause for a reward choice. | `turn_in_quest` |
| `use` | 26 | Activates a carried item, optionally on a target. Does not approach a distant target automatically. Successful activation alone does not verify the objective. | `use_item` |
| `loot` | 3,505 | Approaches a corpse or ordinary container and collects one selected item or available loot. The description references gather, which this library lacks. | Keep |
| `equip` | 76 | Equips gear or installs a bag. Can choose the natural slot. | Keep |
| `repair` | 0 | Approaches a repair vendor and spends money on equipped items. With no slot, tries damaged equipment in weapon-first order. | `repair_equipment` |
| `open_vendor` | 0 | Approaches a visible vendor and retrieves stock and prices. | Keep |
| `buy` | 0 | Purchases one vendor bundle from open or previously observed stock. | `buy_bundle` |
| `sell` | 141 | Sells a requested count from a carried stack to a vendor. | Keep |
| `open_trainer` | 16 | Approaches a visible trainer and reads offers. | Keep |
| `train` | 24 | Purchases an available offer at the open trainer. | `learn_trainer_offer` |

### Combat, recovery and waiting

| Name | Calls | Actual behavior and limitations | Suggested name |
|---|---:|---|---|
| `fight` | 28,110 | Attempts a full fight with a selected enemy. The live revision uses learned ability choices even though the baseline skill description says starter strategy. | Keep |
| `engage` | 0 | Approaches, faces and starts melee, then returns. Damage is a separate event. | `start_melee` |
| `cast` | 0 | Requests a known ready spell. Cast start, launch and effect are distinct. | Keep |
| `retreat` | 0 | Stops attacking and attempts escape until clear or out of attempts. | Keep |
| `rest` | 1,198 | Waits for health by default. Can use one specified food or drink per invocation. A drink changes the resource checked to mana. | Keep |
| `recover_corpse` | 7 | Handles release if needed, corpse travel, position selection, delay and reclaim. | `resurrect_at_corpse` |
| `recover_and_hearth` | 0 | Requires a ghost and ready Hearthstone. Reclaims then attempts to hearth. Its effect contract verifies revival only. | `reclaim_then_hearth` |
| `spirit_heal` | 0 | Uses a Spirit Healer as a ghost, with durability loss and possible sickness. | `resurrect_at_healer` |
| `wait` | 0 | Sleeps for six seconds. No observation predicate. | `wait_six_seconds` |

## What the adviser misunderstood in the live trial

The first diagnosis said incremental southwest scouting was the only supported method. The next recommended searching for a path, then using `goto` if the search returned a position. The nearby search skill does not return a coordinate. It can already approach a unit or enter the named area. Its result does not grant a new named travel destination. These are different capabilities hidden behind similar verbs.

The second translation listed `search`, `goto`, and `use` in sequence. The skill arguments did not encode the condition in the prose that the item should be used only at the final destination. The runtime checks the preceding skill's verified effect before it offers the next action. That check alone cannot prove an arbitrary condition in prose. Retain the unmet objective for a fresh decision when a later action depends on additional evidence.

The shaman made one adviser-requested southwest attempt. Projection failed. Independent decisions then tried south and north. The second proposal was never selected before death. Over 402 seconds of recorded decisions, 103 of 138 scout calls failed projection. The shaman defeated a Felstalker, failed to disengage, defeated one Vile Familiar, then died retreating from another. The fixture stops on the first death. There was no recorded Spirit Rock discovery or Sapta use. Server reward count was zero. This trial used a disposable level 4 shaman, a focused active quest, a ten-second stall trigger, an eight-minute play limit and up to six minutes of inference per consultation. It supplied no route or target coordinates.

## Priorities

1. Make the CPU planner represent a named search objective and its reference point independently of the next motion. A fresh decision can still pursue the same destination after a detour. Keep the adviser's explicit action attempts finite.
2. Separate endpoint validity, route availability, movement, first sighting and interaction eligibility. Generate movement options from reachable ground. Record already visible, newly seen, interrupted and unsuccessful searches separately.
3. Match receipts to the actual operation, especially bag equips, melee start and arrival after hearthing. Separate pre-dispatch decisions from executed skills in metrics.
4. Give the adviser concise contracts with required observations, side effects and return meanings. Evaluate proposed names independently with recorded decisions before migrating stored skills, prompts or telemetry.

## Evidence sources

The local run identifier is `live20.JFz8m0`. Count records with `kind=step` from each character's `decisions.jsonl` before Unix time `1798519332`. Compare `status` to verified effects, and correlate by character with `spirit_released` events in `client.jsonl`. The separate Vurafelo trace is `earth.zv7w1q`. Raw records stay local.

[Registration and dispatch](../src/wowswarm/evaluation/quest_baseline.py) · [Candidate generation](../src/wowswarm/evaluation/local_tasks.py) · [Adviser context](../src/wowswarm/evaluation/consultation.py) · [Quest and combat](../src/wowswarm/evaluation/quest_skills.py) · [Conversation and recovery](../src/wowswarm/evaluation/scenario_skills.py) · [Vendors and trainers](../src/wowswarm/evaluation/profession_skills.py) · [Map exploration](../src/wowswarm/runtime/search_map.py) · [Survey](../src/wowswarm/runtime/survey.py) · [Movement recovery](../src/wowswarm/runtime/navigation_recovery.py) · [Verified effects](../src/wowswarm/runtime/skill_effects.py)

## Follow-up on December 28

The tables above describe the original fleet. The [local adviser interface](../src/wowswarm/evaluation/local_navigation.py) now separates destination, search intent and motion. Stored skills, model histories and step logs keep their implementation keys. The consultation log records the proposed public call and the grounded steps separately.

| Adviser call | What one decision authorizes |
|---|---|
| `approach_known_target` | Approach a current or remembered contact or marker. Arrival at a remembered point still needs a fresh sighting. |
| `travel_to_known_place` | Use the travel graph for a discovered destination. |
| `move_by_bearing` and `follow_road_segment` | Attempt one relative move or one connected road segment. |
| `search_nearby` | Probe nearby ground and approach an eligible match. |
| `explore_for` | Request one viewpoint or explicitly retain a named objective. A persistent objective competes for a new route each decision. |
| `survey_services`, `walk_out_of_obstacle` and `request_unstuck` | Inspect a settlement viewpoint, walk out locally, or request server relocation respectively. |

A persistent search saves its target, eligibility, origin, evidence and travel budget. It can yield to another action. Quest bearings stay anchored across detours. A verified move can advance the search. Only a matching observation can confirm the target. The distance threshold is checked after each leg, so the final leg can cross 950 yards. The consultation expires after 15 minutes and can ask for at most two follow-ups.

Use `corpse` to look for remains even when the unit has no loot left, `lootable` for a source that can be looted, and `attackable` for a potential pull. Interactable world objects are also searchable as `object`. Search uses the same [eligibility checks](../src/wowswarm/runtime/services.py) at selection, during movement and when checking results. A pending creature counter can coexist with an item action on a dead target.

The CPU planner now previews fallback routes and predicted pulls before dispatch. The client handles standing for loot. Dialogue labels include currently offered quest and reward choices. Bag equips use inventory evidence, melee starts use the player's attack-start event against the selected GUID, and a combined recovery and hearth requires both revival and a teleport to the bind destination.

### Call of Earth replay and live result

Reprojecting the 103 failed short moves from `earth.zv7w1q` against the navigation service excluded all 103 and returned alternatives from all 16 recorded positions. This measured route availability without replaying dynamic hazards.

In `earth.W8eyiB`, the 27B adviser proposed an area search for Spirit Rock southwest from the quest origin. All 39 short moves arrived. The shaman reached Hidden Path, crossed into The Merchant Coast and doubled back. The search stopped after 16 viewpoints and 1,008 yards of summed leg displacement. The follow-up was queued. At the eight-minute cutoff the client had no Spirit Rock discovery or Sapta use, and the server showed zero rewards. The remaining failure is finding a route through the narrow terrain. This trial does not establish a quest completion improvement.

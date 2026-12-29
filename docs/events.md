# Event vocabulary

This is the working catalogue for the layered observation model in
[REQUIREMENTS.md](../REQUIREMENTS.md) R25a and R25b. It describes the intended
event families and their consumers; the concrete payload schema belongs to the
runtime implementation. The current raw journal kinds are listed in
[headless-client.md](headless-client.md).

Every event comes from information available to the client (R4), evaluation of
that live client state, or the local controller's own decisions. The layers
have different owners and trigger rules:

1. **Client-observed facts** report what the server or a confirmed local action
   established.
2. **Derived conditions** combine facts with the live snapshot and parameters
   supplied by a skill or policy.
3. **Controller records** describe scheduling, execution and control outcomes.

Reaction triggers consume facts and derived conditions. Nested skills receive
the result of a child invocation directly. Controller records provide status
and evidence to fixed runtime components, inspection, replay, evaluation and
learning; arbitrary gameplay reactions do not subscribe to them.

Phase 1 implements the client-observed fact layer, ordered live delivery,
state-versioned snapshots and generic condition evaluation, then exercises
them through hand-written Tier 1 baselines. Phase 2 integrates the same events
with agent-authored reactions and adds the scheduler, action ownership,
preemption, nested skill results, planner wakeups and controller records.

## Live player API

Use `async with player.observe_events(kinds, after=cursor) as stream` to consume
ordered facts with `async for event in stream`. Omit `after` to start with the
next fact. A snapshot supplies `event_sequence` for resuming, and the retained
journal supports `player.events(after=cursor)` for retrospective queries.
Cursors belong to a client instance and continue across its reconnects.

`event.data` is a read-only mapping. `event.source` identifies the packet
or local client action that emitted the fact. Events produced by one packet
share a state version. A callback sees an already-applied observation and
may read a newer snapshot if additional packets have arrived. Snapshot state
versions represent observation revisions. Interpolated positions and countdowns
can advance between revisions.

`async with player.on_event(callback, kinds)` delivers the same facts
sequentially. Use an async callback to read or act through the live API.
Plain callbacks run in a worker thread and receive only the immutable event.
A callback failure stops that subscription and surfaces through its
`wait()` method or context exit. Streams use bounded queues. When a consumer
falls behind, `ObservationGap.after` identifies its last delivered cursor
so it can replay retained facts or resume from a fresh snapshot.

`player.on_condition(name, predicate, callback, kinds, mode="rising")` runs
the policy's predicate against each matching fact and the current snapshot.
Use `changed` for both edges and `level` to report each true evaluation.
A condition includes the triggering fact and the version of the snapshot
used to evaluate it. Callback actions and condition parameters belong to
the script. Live and historical player APIs expose local speech and direct whispers.
A received whisper carries the server sender GUID. A sent whisper records
the recipient. A send event alone does not confirm delivery.

Active auras are available in character and nearby-unit snapshots and through
`player.auras(guid)`. `aura_observed` reports an effect already present on a newly
visible unit. Applied, changed, refreshed and removed events describe updates
received while that unit is visible. Only the owner receives remaining
duration. Applications report the packed count from the server, which can
include proc charges. Stacks are separate when the spell metadata makes the
count unambiguous. `player.cancel_aura(spell)` waits for server-confirmed
removal of a cancelable buff.

## Common event properties

- An immutable payload with a kind, schema version and client-scoped sequence
  number.
- Ordering and timing information, plus the live-state version to which the
  event was applied.
- Subject, source and target identifiers where applicable, and a causal
  reference when one event produces another.
- Delivery isolated from packet processing so a slow or failing consumer
  cannot delay the protocol client.
- Snapshot backing for continuous state. Noisy updates may be coalesced into
  events, while the underlying journal evidence remains available.

## Client-observed facts

These names describe observations in normalized form. The journal and
protocol client may retain more detailed packet records behind them.

| Family | Event kinds |
|---|---|
| Session and world | `connected`, `entered_world`, `map_changed`, `teleported`, `zone_changed`, `area_discovered`, `logged_out`, `disconnected`, `reconnected`, `state_resynchronized` |
| Entity presence and identity | `entity_appeared`, `entity_identified`, `entity_changed`, `entity_moved`, `entity_disappeared`, `unit_target_changed`, `gameobject_seen`, `gameobject_state_changed` |
| Character and unit state | `health_changed`, `resource_changed`, `unit_flags_changed`, `level_changed`, `xp_gained`, `target_changed`, `inventory_changed`, `equipment_changed`, `money_changed`, `durability_changed` |
| Movement and transport | `position_sampled`, `movement_mode_changed`, `speed_changed`, `movement_forced`, `rooted`, `unrooted`, `transport_spotted`, `transport_docked`, `transport_departed`, `transport_boarded`, `transport_arrived`, `flight_started`, `flight_arrived`, `portal_entered` |
| Combat | `attack_started`, `attack_stopped`, `melee`, `ranged_attack`, `spell_damage`, `damage_received`, `healing_received`, `attack_missed`, `attack_dodged`, `attack_parried`, `attack_blocked`, `unit_died` |
| Abilities and effects | `spell_learned`, `spell_removed`, `cast_started`, `cast_launched`, `cast_failed`, `cast_interrupted`, `aura_applied`, `aura_removed`, `aura_refreshed`, `cooldown_started`, `cooldown_ready` |
| Loot and inventory | `loot_opened`, `loot_closed`, `loot_available`, `loot_removed`, `money_looted`, `item_gained`, `item_lost`, `item_used`, `item_use_failed`, `inventory_failure` |
| Interaction and dialogue | `talked_to`, `dialog_opened`, `dialog_updated`, `dialog_closed`, `gossip_selected`, `gameobject_interacted`, `page_opened`, `page_text_received` |
| Quests and progression | `quest_offered`, `quest_accepted`, `quest_objective_progress`, `quest_completed`, `quest_rewarded`, `quest_abandoned`, `quest_failed`, `questgiver_status_changed`, `recipe_learned`, `spell_trained`, `talent_changed` |
| Social and party | `chat_received`, `chat_sent`, `channel_joined`, `channel_left`, `inspect_result`, `party_invite_received`, `party_invite_declined`, `party_joined`, `party_updated`, `party_left`, `party_member_changed`, `party_leader_changed`, `raid_target_changed`, `loot_rule_changed` |
| Services and trade | `vendor_stock_received`, `item_bought`, `item_sold`, `repair_completed`, `trade_opened`, `trade_offer_changed`, `trade_completed`, `trade_failed`, `auction_opened`, `auction_result`, `bank_result` |
| Travel knowledge | `flight_map_received`, `flight_path_discovered`, `taxi_node_status_changed`, `hearthstone_bound`, `hearthstone_used`, `innkeeper_bound`, `travel_clue_observed` |
| Mail | `mail_arrived`, `mail_list_changed`, `mail_read`, `mail_sent`, `mail_failed`, `attachment_collected` |
| Death and recovery | `player_died`, `ghost_state_entered`, `spirit_released`, `resurrection_offered`, `corpse_location_received`, `corpse_reclaim_ready`, `spirit_healer_confirmed`, `resurrected` |
| Professions and gathering | `gather_started`, `gather_completed`, `gather_failed`, `craft_started`, `craft_completed`, `craft_failed`, `fishing_started`, `fish_caught` |
| Actions and errors | `action_sent`, `action_acknowledged`, `action_succeeded`, `action_failed`, `action_timed_out`, `client_error`, `unparsed_packet` |

## Derived conditions

Conditions are evaluated from facts and the current snapshot. Their thresholds,
debouncing and edge or continuous mode are supplied by the skill or policy
that declares the reaction. A condition name without a threshold describes a
momentary transition; persistent conditions take their threshold from the
reaction configuration.

| Family | Condition kinds |
|---|---|
| Combat | `player_attacked`, `combat_engagement_started`, `combat_engagement_ended`, `enemy_casting`, `multiple_hostiles_engaged`, `under_focus` |
| Survival | `low_health`, `low_resource`, `out_of_consumables`, `ready_to_rest`, `dangerous_damage_pattern` |
| Spatial awareness | `hostile_entered_range`, `known_ally_spotted`, `nearby_player_appeared`, `lootable_corpse_spotted`, `corpse_in_reach`, `gathering_node_spotted`, `gathering_node_in_reach`, `service_available`, `service_in_reach`, `transport_docked`, `portal_in_reach` |
| Progress | `quest_objectives_complete`, `quest_ready_at_giver`, `mail_waiting`, `party_invitation_pending`, `path_blocked`, `no_progress`, `movement_stalled` |
| Knowledge | `new_landmark_observed`, `travel_connection_discovered`, `previously_seen_entity_identified` |

Conditions are facts about the current situation. Deciding which condition is
worth acting on, what to do, and whether it should interrupt other work belongs
to the agent's reactions and skills (R27). Recognition of a gathering node, for
example, combines the visible object with classification supplied by the
agent's profession knowledge or the game manual; the client does not encode a
gathering strategy.

## Controller records

Controller records are the ordered causal trace of how observations became
work. They describe decisions and execution rather than new observations.

| Family | Record kinds | Consumers |
|---|---|---|
| Trigger and scheduling | `trigger_matched`, `reaction_suppressed`, `reaction_selected` | Inspection, dashboard, replay and tests; never gameplay reactions |
| Skill lifecycle | `skill_requested`, `skill_started`, `skill_progress`, `skill_suspended`, `skill_resumed`, `skill_completed`, `skill_needs_replan`, `skill_failed`, `skill_timed_out`, `skill_interrupted` | Scheduler bookkeeping, the parent invocation through its structured result, the wakeup coordinator for decision-worthy outcomes, and inspection |
| Control state | `controller_idle`, `controller_executing`, `blocked`, `safe_state_entered`, `safe_state_left`, `observation_stale`, `control_uncertain` | Scheduler safety logic, the wakeup coordinator where a decision is needed, operators and replay; never arbitrary reactions |
| Action outcomes | `action_requested`, `action_acknowledged`, `action_failed`, `action_timed_out`, `action_outcome_unknown`, `action_interrupted` | The calling skill receives the result directly; inspection and tests consume the trace |
| Planner handoff | `planner_wakeup_requested`, `planner_wakeup_coalesced`, `plan_step_changed` | Bounded planner queue worker and inspection |
| Learning handoff | `evidence_recorded`, `memory_updated`, `skill_created`, `skill_revised` | Memory, reflection and skill-authoring workers, plus inspection |

The distinction prevents reentrant control loops. For an attack, the causal
flow is `damage_received` as a client fact, `player_attacked` as a derived
condition, selection of a defensive reaction, interruption of lower-priority
work, and an action request. The resulting controller records explain the
decision. They do not start another defensive reaction.

## Reaction scheduler

`ReactionScheduler` consumes `PlayerAPI.observe_events()` while a foreground
skill runs. Each reaction supplies event kinds, a condition, a skill, a
priority, and an optional cooldown. The scheduler evaluates conditions with
the triggering fact and a fresh snapshot. A higher-priority reaction can
interrupt a skill that opts into interruption. Reactions of equal priority
are considered in registration order.

Give the scheduler the player actions that skills may call. The current skill
attempt calls them through `await context.action(...)` from its own coroutine.
The scheduler revokes ownership and waits for the interrupted action's cleanup
before handing control over. Use actions with cancellation behavior suited to
interruption. A successful reaction can restart a suspended skill from current
observations when that skill enables `restart_on_interrupt` and its precondition
still holds. The restart uses the same invocation ID and a new attempt number.
An observation gap cancels local work and returns `needs_replan`.

The bounded `scheduler.trace` links observation sequences, invocation IDs,
skill revisions, and action request sequences. The scheduler currently
accepts trusted async callables. The
[live combat scenario](../tests/server/test_m2_live_events.py) keeps a planner
stub pending while a defense skill stops travel and the travel skill resumes.

### Saved skill calls

`SkillLibrary` saves immutable `SkillRef(name, revision)` entries and their
default inputs in SQLite. Each entry points to a registered local skill
factory. Keep the factory's implementation ID stable for that implementation
and use a new ID when its code changes. The calling script can select a
different saved revision by changing its inputs.

Pass references to a foreground skill with `scheduler.run(skill, rotation=ref)`.
Inside the skill, `context.can_call(ref, target=guid)` checks the bound child
against a fresh snapshot. Use `await context.call(ref, target=guid)` to run
it with those arguments. The child can read merged inputs in `context.inputs`.
Its action ownership ends before the call returns. If an observation
invalidates its precondition, the child stops and the parent receives
`SkillResult("needs_replan", "precondition_invalidated")`. The parent can
issue a fallback action in the same invocation. Set `Skill.recheck_on` to the
relevant observation kinds or leave it unset to reevaluate on every player
observation during the child call.

Child trace records identify the selected revision and the parent invocation
and attempt. Cancelling the parent also drains an active child before the
scheduler hands ownership to another skill.

Save `expected_effects` as descriptions of what a revision should accomplish
and read them through `library.describe(ref)`. Effects are immutable revision
metadata. Catalogs created before this field get empty effect lists, and a
new revision can declare its effects alongside updated code or defaults.

The same catalog is planner-facing discovery metadata. A revision can include a
short description, an input schema and search tags. `library.card(ref)` returns
the exact revision plus outcome metrics; `library.latest(name)` returns the
newest revision; `library.list_skills()` and `library.find_skills(query)`
return compact cards for the latest revision of each skill. The planner context
shows a bounded set of these cards and accepts a `SkillRef` plus validated
inputs. It can issue `describe_skill` to request the full schema and defaults
before acting. The scheduler's player-action whitelist remains separate from
this catalog: trusted local skills call those actions through
`SkillContext.action`.

`library.metrics(ref)` counts outcomes for the exact saved revision.
`library.history(ref)` returns recent records with attempt IDs, reasons, and
durations. A started attempt that returns `done` counts as a success. A
started attempt that returns `needs_replan`, raises an error, or times out
counts as a failure. Interruptions and `progress` each have their own counts.
Rejected preconditions before dispatch leave the counts alone. Resuming
interrupted work starts a new attempt, so the interruption and the resumed
outcome remain visible separately. The attempt ID also appears in the
controller trace.

### Offline skill debugger

Register a `SkillSource` alongside trusted skill factories and save it as an
immutable revision with the normal library API. A source-backed skill is a
standalone Python module with `async def run(context)` and an optional
`precondition(snapshot, cause)`. The runtime supplies `SkillResult` and
`SkillRef`. Approve source before registering it for live execution. The
library pins the exact source for the revision and checks it against the
registered source before resolving it for live play.

For failures returned by a source-backed skill or exceptions raised during
its run, the runtime saves a bounded tape beside the outcome. The tape
includes inputs, the triggering observation, snapshots the skill read,
action requests and outcomes, nested call results, and `context.log` output.
The attempt ID in `library.history(ref)` also appears in the controller trace.
Factory-only revisions retain their ordinary trace and metrics. Replay
requires a source-backed revision with a complete failure recording.

```sh
wowswarm replay-skill /path/to/skills.sqlite ATTEMPT_ID
```

Replay runs the pinned source in a Linux Bubblewrap subprocess with a private
network namespace, an empty environment, a read-only filesystem view, and
resource limits. The worker uses libseccomp to restrict process creation and
socket syscalls. Its action interface consumes only recorded calls and
returns their recorded results. A different call, an unconsumed tape, or a
different terminal result reports divergence. Each nested skill with its own
failure recording can be replayed by its own attempt ID.

## Durable work plans

Install a `WorkPlan` with `WorkPlanStore.install(character_guid, plan)`. Keep
one store file per character and realm. Each step names an exact saved skill
revision, inputs, and a registered observation check. A step can also supply
fallback guidance for replanning and an attempt limit.

`WorkPlanRunner.advance()` restores the current step, refreshes observations
through the scheduler's logged-in client, and calls the step's check. The
check supplies the decision based on player-visible evidence.

- `satisfied` advances the checkpoint without dispatching the step again.
- `ready` authorizes an attempt. After an uncertain outcome, return this only
  when the current evidence establishes that retrying is safe.
- `unknown` or `blocked` returns `needs_replan` with the current step and its
  fallback guidance. An unavailable connection leaves the step on hold.

The store commits the step and attempt as outcome-unknown before executing
the skill. After execution, the runner refreshes observations and checks
the outcome again before advancing. Give each potentially irreversible game
operation its own step with a check that can reconcile that operation.
Movement evidence may require a separate confirmation because the server
processes movement in a separate queue.

Each checkpoint identifies the journal instance, observation sequence, and
step evaluated. After a restart, the runner uses the new client's
observations and keeps the previous checkpoint as evidence. A dispatch lock
serializes runners across processes and is released on process exit. To
replace a reconciled plan, pass the loaded checkpoint version as
`replace_after`. A pending unknown outcome keeps the current plan in place
until a check resolves it.

The [live restart tests](../tests/server/test_m3_work_plans.py) exercise quest
acceptance that reached the server before interruption and an attempt that
stopped before the request was sent.

## Planner wakeups

Run one `PlannerWakeups` coordinator per character as an async context.
Supply the model backend, a function that assembles messages from a wakeup,
and an async reply handler. The handler can apply a plan against the
checkpoint version in the wakeup evidence.

Pass the coordinator to `WorkPlanRunner` to submit blocked steps and finished
plans after checkpointing. Rechecking an unchanged block keeps the checkpoint
version stable and avoids duplicate wakeups. A standalone `ReactionScheduler`
can submit terminal skill outcomes through the same interface. Set
`observation_kinds` and a policy-supplied filter to select additional reasons
from the player's live observation stream. Each observation reason includes
the journal ID and sequence for looking up the original evidence.

The coordinator starts one planner call at a time. It batches the initial
burst over a short fixed window and collects arrivals during a call into one
follow-up batch. Each batch counts all requests and keeps a bounded set of
recent causes, with one entry per kind. Current work outcomes take precedence
over observation causes when the buffer fills. The default minimum spacing
between call starts is 30 seconds. Temporary inference outages retain pending
evidence for a delayed retry. The local scheduler can continue executing
skills throughout inference.

The [live wakeup test](../tests/server/test_m3_planner_wakeups.py) starts a
planner call from a blocked checkpoint, holds the backend response open
while the server verifies movement, and sends a burst of in-game speech to
exercise the follow-up batch.

### Planner context budget

Pass a `PlannerContext(player, plan_store, count_tokens)` as the coordinator's
message builder. It reads the current checkpoint and player observations for
each call. The prompt includes the goal and current step, character and
dialog state, and the reasons for the wakeup. Journal evidence resolves by
journal ID and sequence through the player API. Older or filtered entries
keep their references and have no expanded event payload.

The builder keeps relevant attackers, targets, quests, and inventory details
ahead of routine nearby observations. It counts each candidate as a rendered
chat prompt, preserves complete JSON, and fits what it can within a default
4,000 input tokens. The request reserves 350 output tokens and also respects
the configured context window. When the required content cannot fit, the
coordinator records a failure before calling the backend. It also checks
provider-reported usage before handing the reply to the planner.

For the reference Qwen 2.5 text model, supply
`QwenChatTokens("/path/to/tokenizer.json")` using the tokenizer for the
deployed model. This counter includes the system and user chat framing and
assistant generation prefix. When changing models or chat templates, supply
the counter for that deployment. The OpenAI-compatible backend passes the
completion cap as `max_tokens`. [Qwen tokenizer files](https://huggingface.co/Qwen/Qwen2.5-14B-Instruct/tree/main)
and [Ollama chat completion fields](https://docs.ollama.com/api/openai-compatibility).

### Authored skill programs

An authored skill is a JSON program that calls saved child skills. The library
pins those calls to exact revisions when it publishes the program. The planner
can then select the program as a skill.

```sh
wowswarm author-skill /path/to/skills.sqlite /path/to/episode.json \
  --goal 'Explore while reacting to attacks' --model qwen3.8:27b > draft.json
wowswarm publish-skill /path/to/skills.sqlite draft.json
```

Expressions can read the whole player snapshot and the current player-visible
event. The snapshot includes every currently observed nearby entity, with
distance, level, and position per entity. A watched child checks its condition
before starting and again on subscribed events. Omitting event kinds subscribes
to the full player-visible stream. After a match, the scheduler stops the child
before the authored continuation runs.

Programs read data and compose existing skills. The scheduler retains action
ownership, stream-gap handling, timeouts, and nesting limits.

The quest runner enables automatic learning with `--learning-model MODEL` or
`WOWSWARM_LEARNING_MODEL`. Use `--learning-url` to send reflection and authoring
to a separate inference endpoint. Episodes and their reflection results are
saved under the runner's state directory. The worker runs alongside gameplay
and can save a reflection even when it finds no executable change.

The author can propose up to four related skill-file edits per episode. The
worker writes the candidate snapshot to the local bare Git repository
`skill-workspace.git`. All authored calls within a release resolve against the
same commit SHA. Only the trial entry skill is initially selectable. A child
edit can be tested through its existing parent without editing the parent file.
The worker simulates child calls against recorded player state before offering
the candidate. The runtime accepts the commit on independently observed
progress and rejects it on death or three attempts without evidence of
progress. The previous release remains available for future calls and replay.

### Structured agent memory

The quest runner stores private observations in `memory.sqlite` under the
character's state directory. Entity sightings, quest details, vendor stock,
and trainer offers retain their source, observation time, and confidence.
Travel connections continue to live in the discovered travel graph. Read
historic stock and sightings as evidence about the past, and check fresh
observations before relying on a changing fact.

The planner receives a short selection of records related to the goal and
current step. Use `inspect_state` with `world_memory`, `episode_memory`,
or `social_memory` for a paged search. Episode records link to the saved
episode and any later reflection. Reflection also sees summaries of relevant
earlier episodes.

Social memory stores player sightings, /say, private whispers, observed mail and party history.
Use `remember_social` with the key from a conversation or mail result to
save a note or commitment tied to the exact original words. The runtime does
not infer who heard /say or treat a remembered statement as current state.

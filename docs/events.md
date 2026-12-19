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
the script. Both live and historical player APIs filter chat to /say.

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

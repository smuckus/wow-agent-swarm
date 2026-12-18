# Codebase Reset Plan

This document defines the keep, refactor and remove boundary for the repository
reset described in [REQUIREMENTS.md](../REQUIREMENTS.md). The objective is to
retain the proven game-server, client-protocol, viewer and evaluation
infrastructure while removing the old prompt-driven agent loop and policy API
without carrying their abstractions into the new architecture.

The old `src/wowswarm/agent/` and `src/wowswarm/policy/` packages are not
refactored in place. The legacy implementation is removed before any new
runtime code is written. Only standalone generic utilities survive, and they
are moved to neutral packages during the cut; the remaining files and their
dependents are deleted.

## Decision summary

- **Keep:** the VMaNGOS/navigation stack, the headless protocol client, the
  viewer, the character/map/telemetry dashboard foundation and the
  server-verified test harness.
- **Refactor and relocate:** high-level client actions, telemetry, the
  OpenAI-compatible model client, map rendering, evaluation utilities and
  deployment wiring.
- **Remove:** the old agent controller, memory schema, swarm supervisor, policy
  API/runtime, their tests and the documentation that describes them.
- **Order:** remove the legacy agent and policy stack before building the new
  runtime. New code must not be written alongside the old controller or
  `GameAPI`, because those files would keep feeding the wrong design into
  prompts, examples and tests.
- **Build new:** shared observation and event contracts, a real-time skill
  runtime, planner/reflection context assembly, a read-only version-locked 1.12.1
  game manual, structured memory and skill registry, and the Tier 2
  fresh-versus-experienced evaluation harness.

## Keep as-is

| Area | Files | Rationale |
|---|---|---|
| Game server and operations | `server/compose.yaml`, `server/config/`, `scripts/server`, `services/navigation/`, `src/wowswarm/navigation.py`, `src/wowswarm/gm/soap.py`, `src/wowswarm/server/console.py`, `src/wowswarm/config.py` | Independent of the agent loop and already validated against VMaNGOS. Keep `config.py` and add model-role and inference settings as needed. |
| Viewer | `src/wowswarm/viewer/`, `server/compose.viewer.yaml` | Imports only `HeadlessClient`, a few client constants and `ServerSettings`, and reads the dashboard roster. Keep it intact while preserving the small client interface it uses. |
| Client protocol foundation | `src/wowswarm/client/` (`auth.py`, `world.py`, `packets.py`, `objects.py`, `combat.py`, `loot.py`, `spells.py`, `journal.py`, `integrity.py`) | Pure protocol, packet, object and event handling. No dependency on `agent` or `policy`. |
| Dashboard foundation | `src/wowswarm/dashboard/areas.py`, map artwork and static assets, plus the HTTP server, store, character, bags, location, quests, map and viewer portions of `src/wowswarm/dashboard/server.py` | The dashboard imports no agent or policy modules. Only the old agent/inference payload validators and their UI panels need replacement. |
| Test harness and Tier 1 server tests | `tests/conftest.py`, `tests/server/test_m0_server.py`, `test_m1_client.py`, `test_m2_combat.py`, `test_m2_mail.py`, `test_m2_navigation.py`, `test_m2_quests.py`, `test_m2_item_use.py`, `test_m2_item_repair.py`, `test_m2_parties.py`, `test_viewer_server.py`, and most `tests/unit/client/*` | These use real server state, disposable accounts and the headless client directly. They are the basis for the new scripted Tier 1 baselines. A few tests import `GameAPI` and need their action snippets moved to the new runtime. |
| Infrastructure tests and docs | `tests/unit/test_config.py`, `test_soap.py`, `test_viewer_bridge.py`, `test_viewer_deployment.py`, `test_reproducible_images.py`, `test_fixture_cleanup.py`, `docs/server-setup.md`, `docs/headless-client.md`, `docs/viewer.md`, `docs/dashboard.md`, `docs/cloud-deployment.md` | Keep and update as interfaces evolve. Rewrite `docs/agent.md`, `docs/policy-api.md` and `docs/evaluations.md`, which describe the discarded architecture. |

## Keep, refactor or relocate

| Area | Files | Required change |
|---|---|---|
| Client lifecycle and telemetry | `src/wowswarm/client/client.py`, `src/wowswarm/client/telemetry.py` | Keep connection, packet dispatch, object tracking, movement/path following, sync, snapshot generation and the bounded telemetry transport. Remove `agent_status` and `inference_stream` from the client, move telemetry startup out of `enter_world`, and move `stop_on_attack` / incoming-attack movement interruption into the new runtime or movement controller. Telemetry should be an explicit subscriber/publisher, not a side effect of connecting. |
| Client actions and observations | `src/wowswarm/client/` (`gameplay.py`, `items.py`, `quests.py`, `mail.py`, `party.py`, `trainer.py`, `binding.py`, `talents.py`, `auction.py`, `flight.py`) | Keep protocol actions and client-observed state. Remove policy-facing conveniences that belong to the planner, and complete the R6 surface: trainers, talents and talent points, vendor stock/purchase/buyback, equipment, mailboxes, visible players and /say history, party invites and social events, auction house, flight paths, hearthstones and innkeepers, professions and recipes, gathering nodes, richer item and character stats, buffs/cooldowns, and fuller dialog/world-object interaction. |
| LLM backend | `src/wowswarm/agent/backend.py` | Keep the OpenAI-compatible client, streaming support, timeout handling and structured errors. Move it to a new `inference/` package and extend it for model roles, context budgets, batching and latency/token metrics. |
| Inference observability | `src/wowswarm/agent/inference_stream.py` | Keep the idea of streaming active/recent model calls to the dashboard. Move it to `inference/` or telemetry and remove its dependency on `client.agent_status` and old controller phase names. |
| Map rendering | `src/wowswarm/agent/map_views.py`, `src/wowswarm/agent/minimap.py` | Keep as an optional perception and dashboard feature. Move to `perception/` or `world/` and feed it the new observation snapshot rather than the old client-state dictionary. |
| Spatial indexing | `src/wowswarm/policy/spatial.py` | Keep the concept of journal-derived sightings and waypoints. Rewrite it into the new world/observation layer against the new event schema. |
| State archiving | `src/wowswarm/agent/archive.py` | Keep a generic archive/list/timeline utility only if the new runtime still persists a journal and state store. Replace the old episode-table reader. |
| Dashboard runtime schema and panels | `validate_agent_activity`, `validate_inference`, `AGENT_PHASES`, `policy_preview`, reasoning and strategy fields in `src/wowswarm/dashboard/server.py` and `src/wowswarm/dashboard/app.js` | Keep character, bags, location, quests, map and viewer functionality. Replace old strategy/decision/policy/reasoning payloads with new runtime events: active skill, planner/reflection call, queue and latency, token usage, safe/idle/blocked state, skill and memory changes. |
| Evaluation infrastructure | `src/wowswarm/evaluation.py` | Keep `MeteredBackend`, disposable account creation/deletion, database and SOAP helpers, anticheat checks, trial aggregation and report writing. Remove the `AgentRunner`/`AgentMemory` trial path and starting-quest scenario; extract the reusable helpers into a shared evaluation support module. |
| CLI and deployment | `src/wowswarm/cli.py`, `server/compose.agents.yaml`, `services/agent/Dockerfile`, `scripts/inference` | Keep `gm`, `bootstrap`, `inference`, `viewer`, the base runtime image and Compose service layout. Rewrite `agent run`, `swarm run` and `eval`; generalize `scripts/inference` for the new model-serving configuration. Preserve `wowswarm viewer run` because the viewer uses the same image. |
| Tests for retained modules | `tests/unit/test_agent_backend.py`, `test_agent_map_views.py`, `test_cli.py`, `test_dashboard.py`, `test_evaluation.py` | Adapt these to the relocated modules and new runtime/dashboard schemas. Preserve their useful protocol, lifecycle, validation and evaluation assertions. |

## Remove wholesale

| Area | Files | Reason |
|---|---|---|
| Old agent loop | `src/wowswarm/agent/controller.py` | The old prompt, parser, policy execution, plan reconciliation, death-zone guard, cleanup matcher, reflection and model-loop code. It assumes `GameAPI`, the old memory schema and the old model output contract. Do not port it line by line. |
| Old agent support | `src/wowswarm/agent/memory.py`, `src/wowswarm/agent/swarm.py`, `src/wowswarm/agent/quest_guidance.py`, `src/wowswarm/agent/activity.py`, `src/wowswarm/agent/__init__.py` | Old prose/reflection memory schema, old `AgentRunner` supervisor, hard-coded quest guidance, old dashboard activity formatter and old exports. Replace all of them. |
| Old policy stack | `src/wowswarm/policy/api.py`, `src/wowswarm/policy/runtime.py`, `src/wowswarm/policy/sandbox.py`, `src/wowswarm/policy/__init__.py` | `GameAPI` mixes player actions with decision briefs, work plans, quest helpers and old spatial behavior. The runtime and sandbox assume one long-running `policy(g)` process with per-action RPC. Remove the package and build the new runtime contract. |
| Old agent/policy tests and model evaluations | `tests/unit/test_agent_controller.py`, `test_agent_memory.py`, `test_agent_swarm.py`, `test_agent_activity.py`, `test_policy_api.py`, `test_policy_runtime.py`, `tests/server/test_m2_policy_api.py`, `test_m2_policy_runtime.py`, `test_m3_agent.py`, `test_m4_coordination.py`, `test_m5_group.py`, `test_m5_dungeon.py`, `tests/model/*` | They test the deleted contracts. Preserve the scenarios, not the test code: starting quest, party formation and dungeon clear should return as scripted Tier 1 baselines and new planner/runtime tests. |
| Old architecture docs | `docs/agent.md`, `docs/policy-api.md`, `docs/evaluations.md` | Rewrite around the new runtime, skills, context assembly, memory and evaluation harness. |

### Sandboxing note

`src/wowswarm/policy/sandbox.py` contains useful ideas for executing untrusted generated code:
AST allowlists, restricted imports and resource limits. The file and its
process-per-policy RPC contract are not retained as the live real-time runtime.
The new runtime needs a concrete contract for executing, interrupting,
observing, testing and revising skills at game speed. Isolation can be retained
or rebuilt for an offline skill-authoring and replay-testing tool, but the live
controller cannot depend on a per-action subprocess round trip.

## Decoupling required to complete the cut

The cut is the first implementation step. Preserve the retained contracts, move
only generic utilities that still have an owner, and delete the old architecture
before starting the new runtime.

1. **Preserve the keepable contracts.** Run and freeze the viewer and existing
   Tier 1 client/server tests first. Keep the small client surface used by
   `src/wowswarm/viewer/bridge.py` stable (`connect`, `enter_world`,
   `say`, `sync`, `join_channel`, `send_channel_message`, `objects`,
   `journal`, `closed`, `me`, `close`, `RACES`, `CLASSES` and
   `GENDERS`) and capture it in contract tests. No new runtime or
   architecture code is written in this step.
2. **Delete the old implementation first.** Remove `src/wowswarm/agent/` and
   `src/wowswarm/policy/` in full, together with their old tests, model
   evaluations, architecture docs, CLI commands and the old agent Compose
   service. Before deleting, relocate only standalone generic utilities that
   are still needed: the OpenAI-compatible backend into `inference/`, and
   optionally map rendering or state archiving if those features are retained.
   Do not port `controller.py`, `GameAPI`, the policy RPC runtime or the old
   memory schema into the new tree.
3. **Remove old agent hooks from retained modules.** Delete `agent_status`,
   `inference_stream` and automatic telemetry startup from
   `HeadlessClient`. Move `stop_on_attack` and incoming-attack movement
   interruption into the new runtime or movement controller. Keep the client
   focused on connection, protocol state, actions and events.
4. **Split dashboard schemas and panels.** Preserve character, bags, location,
   quests, map and viewer functionality. Replace the old `agent`, strategy,
   policy-preview and reasoning payloads with the new runtime/planner telemetry
   contract, and keep the dashboard validating only the new schema.
5. **Remove old evaluation and CLI coupling.** Delete the old trial runner and
   agent commands rather than building the new harness around them. Keep `gm`,
   `bootstrap`, `inference` and `viewer`; extract or rebuild only the
   generic GM/database/account/anticheat helpers when the new evaluation package
   is created.
6. **Define new contracts after the tree is clean.** Build the shared
   observation/event schema, observation snapshot, telemetry publisher,
   inference roles, the read-only game manual and the real-time skill execution
   model in the clean tree.
   Benchmark the live skill execution and isolation approach before
   implementing the runtime; the old per-action policy subprocess contract is
   not the starting point.

## Target package boundaries (illustrative)

~~~text
src/wowswarm/
  client/        # protocol, actions, observations, journal
  world/         # snapshots, event schema, spatial/world state
  runtime/       # real-time controllers and skill executor
  inference/     # model backends, context assembly, token/latency metrics
  planner/       # goal planning, reflection and skill authoring
  reference/     # read-only 1.12.1 game manual and mechanics lookup
  memory/        # structured world store and skill registry
  evaluation/    # Tier 1 baselines and Tier 2 learning trials
  dashboard/     # telemetry server and UI
  viewer/        # graphical GM viewer bridge
  gm/            # SOAP administration
  navigation.py
  config.py
~~~

The `agent/` and `policy/` packages are absent from the target layout by
design.

## Recommended sequence

1. Preserve the viewer and Tier 1 client/server contracts with tests. No new
   architecture code yet.
2. Cut the legacy implementation: relocate only standalone generic utilities
   needed immediately, then delete `src/wowswarm/agent/` and
   `src/wowswarm/policy/`, old tests, model evaluations, old CLI commands,
   the old agent Compose service and old architecture docs.
3. Make the retained foundation build and pass again: protocol client, server
   tests, viewer, and dashboard character/map telemetry. Remove remaining old
   agent hooks while doing so.
4. Define the new contracts from scratch: observation/event schema, telemetry
   publisher, inference package and skill execution model. Benchmark the
   serving and execution approach.
5. Build the new runtime, planner/context layer, structured memory and skill
   registry against scripted Tier 1 baselines.
6. Rewrite the broader scenarios (party, dungeon, learning) as Tier 1/Tier 2
   tests and begin Phase 1/2 implementation.

The reset is complete when the old `agent` and `policy` packages are gone
and no retained module imports or describes them, the viewer and existing
server/Tier 1 tests pass, and the new runtime, planner and memory code has been
built only on the new observation, inference and memory contracts.

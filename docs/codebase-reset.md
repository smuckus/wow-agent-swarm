# Codebase Reset Plan

This document defines the keep, refactor and remove boundary for the repository
reset described in [REQUIREMENTS.md](../REQUIREMENTS.md). The objective is to
retain the proven game-server, client-protocol, viewer and evaluation
infrastructure while removing the old prompt-driven agent loop and policy API
without carrying their abstractions into the new architecture.

The old `src/wowswarm/agent/` and `src/wowswarm/policy/` packages are not
refactored in place. A few independent utilities are moved to new packages
first; the remaining files are deleted.

## Decision summary

- **Keep:** the VMaNGOS/navigation stack, the headless protocol client, the
  viewer, the character/map/telemetry dashboard foundation and the
  server-verified test harness.
- **Refactor and relocate:** high-level client actions, telemetry, the
  OpenAI-compatible model client, map rendering, evaluation utilities and
  deployment wiring.
- **Remove:** the old agent controller, memory schema, swarm supervisor, policy
  API/runtime, their tests and the documentation that describes them.
- **Build new:** shared observation and event contracts, a real-time skill
  runtime, planner/reflection context assembly, structured memory and skill
  registry, and the Tier 2 fresh-versus-experienced evaluation harness.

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
| Client actions and observations | `src/wowswarm/client/` (`gameplay.py`, `items.py`, `quests.py`, `mail.py`, `party.py`) | Keep protocol actions and client-observed state. Remove policy-facing conveniences that belong to the planner, and complete the R6 surface: trainers, vendor stock/purchase/buyback, equip/unequip, richer item and character stats, buffs/cooldowns, and fuller dialog/world-object interaction. |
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

## Refactors needed before deletion

1. **Define shared observation and event contracts.** Extract the useful parts
   of the old `client_state`, `GameAPI` and controller formatting into a new
   `world` or `observation` package: canonical world snapshot, quest state,
   dialogue state, inventory/equipment state, entity records, journal events,
   runtime events and model-call events. Planner, runtime, dashboard, tests and
   map rendering should all consume these contracts.
2. **Decouple `HeadlessClient` from the agent layer.** Remove
   `agent_status`, `inference_stream` and automatic telemetry startup from
   `src/wowswarm/client/client.py`. Remove policy-specific `stop_on_attack` and
   attack-interruption logic from the client; expose movement and events so a
   runtime controller can decide when to stop, fight or retreat.
3. **Freeze the viewer and Tier 1 client contracts.** Keep the small client
   surface used by `src/wowswarm/viewer/bridge.py` stable or adapt the viewer during the
   client refactor. Add contract tests for `connect`, `enter_world`,
   `say`, `sync`, `join_channel`, `send_channel_message`, `objects`,
   `journal`, `closed`, `me`, `close`, `RACES`, `CLASSES` and `GENDERS`.
4. **Move reusable inference code into `inference/`.** Relocate the
   OpenAI-compatible backend and the streaming observer, then add role-specific
   configuration and metrics. Keep the controller and prompt-reconciliation
   logic out of this package.
5. **Split dashboard telemetry from controller telemetry.** Keep the character
   snapshot and viewer/map data stable while introducing the new runtime and
   planner telemetry schema. Update the dashboard validators and the Agent /
   Inference panels without disturbing the character, bags, location, quests or
   viewer flows.
6. **Decouple evaluation and CLI from the old loop.** Extract the GM, database,
   disposable-account and anticheat helpers from `src/wowswarm/evaluation.py` into a shared
   support module. Rewrite the trial runner for the new runtime, remove
   `AgentRunner` and `AgentMemory` imports from `src/wowswarm/evaluation.py` and
   `src/wowswarm/cli.py`, and keep the server-test fixtures intact.
7. **Decide and benchmark the new skill execution model.** This is a design
   gate, not cleanup. The new runtime must execute skills at game speed, make
   them interruptible and observable, and validate changes before they reach a
   live character. `src/wowswarm/policy/runtime.py` cannot be renamed into that role.

## Target package boundaries (illustrative)

~~~text
src/wowswarm/
  client/        # protocol, actions, observations, journal
  world/         # snapshots, event schema, spatial/world state
  runtime/       # real-time controllers and skill executor
  inference/     # model backends, context assembly, token/latency metrics
  planner/       # goal planning, reflection and skill authoring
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

1. Freeze the viewer and Tier 1 client contracts with tests.
2. Introduce the shared observation/event schema and telemetry adapters.
3. Decouple `HeadlessClient`, dashboard schemas, evaluation helpers and CLI
   commands from the old agent packages.
4. Build the new runtime, planner/context layer and structured memory using
   scripted Tier 1 baselines.
5. Rewrite the old server scenarios and model evaluations for the new
   architecture.
6. Delete `src/wowswarm/agent/` and `src/wowswarm/policy/`, their remaining
   tests and their old architecture docs; update the agent Compose service and
   container entrypoint.
7. Begin Phase 1/2 implementation against the new foundations.

The migration is complete when the old `agent` and `policy` packages are
gone, the viewer and existing server/Tier 1 tests still pass, and new runtime
and planner tests run entirely on the new observation, inference and memory
contracts.

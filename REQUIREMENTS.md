# WoW Classic Agent Swarm: Requirements

This document defines the target system, its constraints, and the roadmap for reaching it.

## 1. Goal

Run a private WoW Classic (1.12.1) server populated by a swarm of characters. Each character is controlled by an autonomous LLM agent with its own goals. The point is to observe whether agents that receive only a player's information can learn the game over time and cooperate through in-game communication alone.

A successful agent starts with only the controls and knowledge a new player has, improves from its own observations and outcomes, survives and completes nontrivial quests in dangerous areas, manages equipment, inventory, vendors, trainers and travel, and coordinates with other agents to clear group content.

## 2. Requirements

### 2.1 World and access

- **R1. Game server:** run a WoW Classic 1.12.1 private server. The implementation target is VMaNGOS in Docker.
- **R2. GM access:** GM access is available for setup, intervention and observation.

### 2.2 Agents, interface and communication

- **R3. Embodiment:** each agent controls exactly one game client and character and has its own goals.
- **R4. Information boundary:** An agent's runtime world knowledge comes only from what its own client receives from the server. It never sees server internals, other agents' state, or observer and dashboard data. The only runtime external lookup source is the version-locked, static game manual in R6a, which contains no live world state, other-agent state, observer data, or strategic recommendations; pretrained model knowledge remains an allowed prior (R6).
- **R5. Communication:** agents talk to each other through **/say**, **whispers** and **in-game mail**. Whispers are private, server-delivered messages. Agents can reply to incoming messages and contact players they have met. Guild chat, party chat and other channels are unavailable.
  - **R5a. Parties are a game mechanic, not a channel:** agents may form parties for group content, but only in person. An agent can invite only a player its client currently sees within /say range, never by name. Invitations from outside that range are automatically declined. Party members' health, position and zone are visible only within the client's visibility range, like any other unit. Raid target icons apply only to visible units. No server-side matchmaking exists.
  - **R5b. Social observation and coordination:** The client exposes visible players, /say messages and whispers as first-class observations (R6). Each agent keeps private social memory of players it has observed or communicated with, conversation notes, commitments, mail threads and party history. Social events such as /say heard, a visible player entering range, a party invite, mail arrival or a player interaction wake the agent promptly; waiting and meeting skills keep the character at a rendezvous while the planner responds. A scenario may provide pre-agreed names, rendezvous and shared goals as initial common knowledge; live positions, status and plans come only from the client's observations or in-game communication (R4, R5). No server roster, dashboard state, shared social graph or out-of-band agent channel may be exposed.
- **R6. Starting knowledge and player-equivalent interface:** agents start with roughly what a new player knows: how to use the controls and observe events. The headless client and policy API must expose the client-observed information and interaction primitives a player gets through the normal game UI:

  - character sheet, equipment, inventory, item use (including quest items) and item stats;
  - spellbook, costs, cooldowns and usable abilities;
  - active buffs and debuffs on the character and visible units (identity, remaining duration when known, stacks and removal);
  - quests, full dialog, offers, rewards and quest log;
  - vendors (stock, purchase, sale, buyback and repair);
  - trainers (offers, costs, requirements and training);
  - talents and talent points (available and spent points, class talent trees, prerequisites, ranks, current effects, spending points and class-trainer respec);
  - mailboxes (inbox, sending, attachments, money, COD, postage, return and delete);
  - auction houses (browse/search, bid, buyout, listing, cancellation, deposits and proceeds);
  - flight masters and known flight routes (route discovery, cost, travel and arrival);
  - boats, zeppelins and trams (observed docks, schedules, boarding, riding and arrival);
  - portals and instance entrances (visible entrances, activation, requirements and observed map transition or destination);
  - innkeepers and hearthstones (home binding, rest state, hearthstone use and cooldown);
  - professions and recipes (learning, requirements, crafting and skill-ups);
  - gathering (resource nodes, required profession/tool, gathering, looting, depletion and respawn);
  - nearby visible players and social units (name, level, class/race, faction, health/power, distance, position, target and combat state);
  - optional public /who directory results (name, level, class/race and zone only, with no coordinates or private state);
  - in-person social interactions such as inspect and trade where supported;
  - loot, world interaction and game objects, including readable travel signs and landmarks;
  - maps, navigation, nearby roads and junctions, discovered locations and client-observed travel clues;
  - party state within client visibility and /say;
  - structured server errors and observed action results.

  An agent must not fail a task because an ordinary UI affordance has no headless equivalent. Pretrained WoW knowledge is acceptable; game-specific strategy supplied by the host is not (R27).
- **R6a. Game manual:** The system provides a read-only, version-locked 1.12.1 game manual that the planner, reflector and skill author can query on demand. It documents controls and mechanics: how to use trainers, talents, vendors, the auction house, mailboxes, flight paths, boats, zeppelins and trams, portals, innkeepers and hearthstones, professions, gathering, parties, road signs, loot rules and quest dialogs; what observed state fields mean; and authoritative 1.12.1 costs, cooldowns, prerequisites and limitations. Entries are compact, include version and source metadata, and are retrieved through a search/get tool rather than included wholesale in every prompt. The manual contains no quest walkthroughs, specific travel connections or schedules, spawn coordinates, optimal routes, live world state, server or database internals, other-agent state, observer data, current prices, or recommended plans and actions. If a manual entry conflicts with a client observation, the client observation takes precedence and the discrepancy may be recorded.
- **R6b. Discovered travel knowledge:** The client exposes basic road visibility, local road following and mode-specific travel actions through the player-equivalent interface, so an agent can follow a road without knowing its destination, but agents start without a preloaded network of destinations and transport connections. Road signs, landmarks, NPC directions, flight masters, docks, transport sightings, portals and the outcomes of successful or failed travel attempts supply connections, destinations, costs, schedules and requirements. These observations are journal events so exploration and transit skills can react promptly. Learned travel facts retain their source, confidence and recency (R8) and are never filled in from server topology or hidden world data (R4, R27).
- **R7. Cooperation:** some goals can only be achieved by several agents working together, such as clearing a dungeon.

### 2.3 Memory and learning

- **R8. Structured persistent memory:** each agent has persistent long-term memory that survives restarts, including:

  - a client-grounded world model of discovered locations, NPCs and services, quests, creatures and hazards, with source, confidence and recency;
  - a travel graph of discovered road, flight, boat, zeppelin, tram, portal and personal teleport connections, including known or partially known endpoints, directionality, costs, schedules, requirements, evidence, confidence and recency;
  - social memory of players observed or communicated with, conversation notes, commitments, mail threads and party history;
  - parameterized skills with preconditions, expected effects, known failure modes and success/failure history;
  - queryable episodic evidence from the client journal and past policies.

  Storing only prose summaries or a raw event log does not satisfy this requirement.
- **R9. Learning from experience:** agents build knowledge over time from their own experience and from what other players tell them. Reflection and policy failures produce concrete updates to plans, structured knowledge or skills, and the next trial tests one measurable change. A reflection that is stored but never retrieved or acted on, or a failure that repeats unchanged, does not count as learning.
- **R10. Durable plans:** agents maintain goals, plans and work steps across individual model calls and restarts, with explicit success conditions, fallbacks and replanning when observations invalidate an assumption.
- **R11. Memory isolation:** agents' memories are isolated from each other. Knowledge moves between agents only through the channels in R5.

### 2.4 Observation and inspection

- **R12. Human observation:** a human can observe game state through a GM-logged-in game client and/or a viewer such as a web dashboard.
- **R13. Agent inspection:** it is possible to inspect what each agent is doing and why, including goals, plans, decisions, skills, chat, mail and client-observed state.

### 2.5 Platform and operations

- **R14. Independent operation:** development happens locally; the system runs on cloud infrastructure so it can operate independently of the developer's machine.
- **R15. Reproducible deployment:** bringing up the stack, or rebuilding it on a new host, takes minimal manual steps.
- **R16. Self-hosted open-weight inference:** LLM inference uses an open-weight model on a self-controlled inference server, primarily to keep token costs down.
- **R17. Swappable inference backend:** switching between backends (home GPU, rented or cloud GPU, others) is trivial and requires no changes to agent code. The home GPU can be freed up on demand.
- **R18. Graceful degradation:** when inference or the game server is unavailable, the system pauses safely and resumes without losing memory or journals.
- **R19. Low running cost:** running costs are kept low. The target budget and hosting provider remain open decisions.

### 2.6 Evaluation, testing and repository

- **R20. Automated test suite:** tests are easy to rerun locally and run in GitHub Actions.
- **R21. Server-verified truth:** tests and evaluations check real game state from authoritative sources such as the server database, GM console or observer client. They never rely on an LLM judging quality or on screenshots.
- **R22. Objective evaluation of capability and learning:** performance is measured by server-verified outcomes (quests completed, XP, time, deaths, trainer/vendor/repair use and recurring error rates), not subjective review.

  Every required capability has a scripted Tier 1 baseline on the same client and API. A capability without a passing baseline is an interface gap, not an agent benchmark. Tier 2 compares fresh and experienced agents on identical and held-out tasks with code and prompts frozen, and records any developer intervention so host-side changes are not mistaken for agent learning.
- **R23. Open repository:** a public repository is preferred, for free GitHub Actions minutes and community review.
- **R24. Private client data:** game client data (maps, DBCs, art, models, etc.) must never enter the repository, CI logs or public artifacts. It is stored and served from private infrastructure.

### 2.7 Control and execution

- **R25. Retrospective perception:** at each model call, an agent can review what its client observed since the previous call. It receives a summary and can query the underlying events in detail. The journal contains only data the client received (R4).
- **R25a. Layered observation events:** The client and runtime expose three distinct event layers: ordered client-observed facts such as entity visibility, damage, chat, inventory and action outcomes; derived conditions computed from those facts and the live snapshot, such as this character being attacked or a gathering target entering reach; and controller decisions and outcomes. Observation and condition events name facts rather than reactions, carry ordering and causal metadata plus the state version they describe, and contain only information available to the client (R4). Continuous state remains available in snapshots. Event delivery is decoupled from packet processing, and noisy updates may be coalesced without losing the journal evidence. Derived conditions have explicit edge-triggered or continuous semantics; debounce and thresholds are supplied by the skill or policy that uses them. See [docs/events.md](docs/events.md) for the working event vocabulary.
- **R25b. Observation-driven reactions and control records:** Agent-authored policies and skills define prioritized reactions from observation and derived-condition events to skill invocations, including preconditions, cooldown and interruption policy. The runtime supplies generic trigger evaluation, exclusive ownership of movement and actions, scheduling, preemption, cancellation and safety mechanics; deciding which conditions matter and what to do remains agent behaviour (R27). Nested skill calls receive structured results directly. A bounded wakeup coordinator converts terminal, blocked or decision-worthy skill outcomes and relevant observed conditions into coalesced planner wakeups with evidence. Controller events trace matched or suppressed triggers, scheduling and ownership decisions, skill lifecycle and action outcomes. They are a status and diagnostic channel: fixed runtime components such as the scheduler and wakeup coordinator may consume them as control signals, while inspection, replay, evaluation and learning consume them as evidence. Skills do not subscribe to controller events as a general reaction mechanism and cannot mutate scheduler state synchronously, so control flows from observations to decisions to skills without reentrant scheduling loops.
- **R26. Agent-written control with real-time execution:** the agent controls its character through policies and reusable skills it writes, selects or revises. Movement, road following, multi-modal transit, targeting, combat, looting, threat response, resting and recovery, and service interactions run continuously at game speed in local controllers and must not wait for an LLM call. LLM planning, reflection and skill synthesis run asynchronously and event-driven: normally about once every 1-2 minutes per agent during active play, with earlier replanning when a skill finishes, blocks or reports needs_replan, or when a social or travel event such as a /say message, party invite, mail arrival, visible player, travel clue, transport arrival or portal observation needs a response. Wakeups below 30 seconds are burst targets only when inference batching can sustain them. Inference latency must never leave a character idle in danger; local controllers continue executing or move to a safe state while the planner works. Plans and skills hand back a structured status: done, progress or needs_replan.
- **R27. Debuggable control and clean host boundary:** when a policy or skill ends, the agent learns why (finished, error, timeout or interrupted) and receives its own log output, every failed action with the server's reason, and the observed state change, so it can debug and improve its code. The host and runtime may provide generic mechanics (observation serialization, pathfinding, mode-specific transit execution, event handling, API validation, sandboxing and generic safety wake-ups), but must not encode game-specific strategy, undiscovered destinations or route connections, quest or NPC interpretation, or goal/plan reconciliation that would otherwise count as agent learning.

### 2.8 Economic constraints

- **R28. Economy-neutral testing and setup:** tests and development interventions must not leave artificial money, items or other value in the persistent economy. Small allowances consumed by normal game sinks, such as postage, are fine. Otherwise artificial value must remain on disposable test characters and be removed at teardown. Never transfer it to persistent characters or change their balances, global drop rates or prices for test convenience.

## 3. Target architecture

The system separates slow reasoning, fast execution, persistent learning and evaluation. Game-specific competence belongs in the agent, not in the runtime.

| Layer | Responsibility | Requirements |
|---|---|---|
| Game server and data | VMaNGOS, navigation mesh, private client data and GM tooling | R1-R2, R14-R19, R24 |
| Client and policy API | Player-equivalent observations, ordered live events, travel clues and controls, event journal and structured errors | R3-R6, R6b, R25-R25b |
| Game manual | Version-locked, read-only 1.12.1 controls and mechanics reference, queried on demand; no live state or strategic advice | R4, R6a |
| Real-time controller | Observation-driven reaction scheduling and local skills for movement, road following, multi-modal transit, targeting, combat, recovery, looting and services at game speed | R25b, R26 |
| Planner and reflector | Asynchronous general reasoning model sets goals, maintains plans, retrieves memory and selects or configures skills | R9-R10, R26-R27 |
| Skill author | Code model or planner model writes and revises reusable parameterized skills when no existing skill fits | R26-R27 |
| Memory and learning | Structured world model, skill library with outcome statistics, episodic evidence and reflection | R8-R11 |
| Evaluation and observability | Scripted Tier 1 baselines, fresh-versus-experienced trials, dashboard and GM tools | R12-R13, R20-R24 |

The real-time controller handles survival without waiting for inference. The planner handles strategy, prioritization and skill creation. The runtime supplies generic control and observation mechanics; all game-specific decisions and learned knowledge belong to the agent.

### Context assembly

R6 and R8 define the client interface and persistent store; they are not a per-call prompt payload. The runtime keeps the complete client state, journal and memory, and each inference receives a bounded, task-scoped projection plus query tools.

| Call | What the model receives | Target budget |
|---|---|---|
| Planner / replanner | Goal and current plan step; compact self, location, quest and relevant entity state; health, resources, immediate equipment or inventory issues and attackers; open service or dialog state; previous skill outcome and errors; top relevant memory facts and matching skills | ~4k input, 350 output |
| Skill author / debugger | API contract for the relevant primitives; one new or failing skill; exact error or trace; replay and test evidence; at most a few similar skills | ~3k input, 700 output |
| Reflection | Recent episode summaries; skill success and failure statistics; bounded world-model excerpt; quest and zone progress | ~6k input, 600 output, periodically |

The full entity list, world model, event journal, memory database and all saved skill source stay outside the prompt and are available through query and inspection tools. The real-time controller reads live state continuously without consuming LLM tokens. The game manual (R6a) is also a read-only query tool; only a few relevant compact entries enter a call, never the full manual.

### Model roles

- **Planner and reflector:** a general instruction-following reasoning model with reliable tool use and structured output. Model quality is decided by the frozen benchmark; a code-specialized model is not the default planner.
- **Skill author and debugger:** a code-specialized model when needed, such as an available 14B coder for small parameterized Python skills. It is optional if the planner model proves reliable at short skill edits.
- **Real-time controller:** no LLM. Local skills execute at game speed and keep the character safe while a planner call is in flight.
- **Visual perception (optional):** a vision-language model only if rendered screenshots or a visual UI become an input channel.

Models remain swappable (R16-R17) and are selected by benchmark results for each role.

### Inference budget on one RTX 4090

The reference deployment is one 24 GiB RTX 4090 serving at least five agents. The measured benchmark in [docs/inference-benchmark.md](docs/inference-benchmark.md) found that a 14B Q4_K_M model uses about 8.1 GiB of weights and 6 GiB of f16 KV cache for a 32k total context, with roughly 5,000 tok/s prefill and 73 tok/s single-stream decode. Four 8k slots fit in approximately 16.3 GiB of GPU memory, leaving 7.3 GiB free. A 350-token 14B decode takes about 5.3 seconds, so a full-budget planner call is roughly 6 seconds on one serialized stream.

At five agents, assume 2.5 planner calls per minute across the swarm (one per agent every two minutes), plus 0.5 reflections and 0.5 skill edits per minute. Estimating from the measured call times plus occasional skill edits gives about 20-25 GPU-seconds per minute (33-42% of one stream). Five planner calls per minute is workable with short outputs; ten planner calls per minute with full 350-token outputs reaches about 110% of one serialized stream, so a fixed 30-second cadence for every agent is not safe on one 14B GPU.

The inference server therefore uses continuous batching with four 8k slots, keeps the model loaded and targets 50-60% average GPU utilization with p95 planner latency below about 20 seconds. With Ollama, set OLLAMA_NUM_PARALLEL=4 and OLLAMA_CONTEXT_LENGTH=8192 together: Ollama treats context length per slot, and 32768 with four slots spilled KV cache to CPU. Set OLLAMA_MAX_LOADED_MODELS=1 for single-model service. The benchmark measured five-request planner burst p95 at about 12-14 seconds and five-request reflection burst p95 at about 20-21 seconds. A 32B Q4 model leaves too little VRAM for concurrent five-agent service, and a 70B Q4 model does not fit on one 4090. A 7B Q4 model uses about 8.3 GiB and is roughly twice as fast, but requires task-quality validation before becoming the default planner.

These are capacity measurements, not evidence that a 14B planner is smart enough. The Phase 2-3 benchmark must measure planner quality, skill-author quality, p50/p95 latency and GPU utilization on the target 4090. If 14B quality fails, the remedies are better task decomposition, memory and skills, or additional GPU capacity.

## 4. Roadmap

Advance only when a phase's exit gate passes. If a gate fails, fix the interface, control or memory layer; do not add task-specific rules to the host.

### Phase 1: Player-equivalent interface and scripted baselines

**Build:** the client and policy API surface required by R6, R6b, R5b and R25a, including services, dialogs, equipment, inventory, item use in and out of combat (including quest items), active buff and debuff observations, trainers, talents and talent points, vendors, repair, mailboxes, visible players and /say history, party invites, social events, auction house, road visibility and following, travel signs and NPC directions, flight paths, boats, zeppelins and trams, portals, hearthstones and innkeepers, professions and recipes, gathering, maps, navigation, discovered travel connections, ordered live observation events, state-versioned snapshots, generic condition evaluation, structured errors and the event journal. Include the read-only 1.12.1 game manual (R6a).

**Exit gate:** hand-written Tier 1 policies, with no LLM, reliably:

- travel between settlements and through dangerous areas;
- see and follow a visible road through junctions and zone transitions without prior knowledge of its destination, using it to reach and discover the next settlement;
- pull and fight single targets, retreat from bad pulls, rest and recover;
- use items in and out of combat, including consumables and quest items;
- apply and maintain a buff, observe its expiration or removal, and recognize and respond to an active hostile debuff;
- buy, sell, repair, manage inventory and equipment, train abilities, and spend a talent point;
- use mailboxes and the auction house end to end;
- discover road, flight, scheduled transport and portal connections from in-world signs, NPC directions, flight masters, docks, observed transports and portals, and record each connection with its source rather than using seeded route data;
- take a discovered flight path, wait for and ride a discovered boat, zeppelin or tram, and traverse a discovered portal;
- set and use a hearthstone at an innkeeper;
- learn and craft with a profession and gather a resource node;
- resolve a documented control or mechanics rule through the game manual without host-side task guidance;
- accept, complete and turn in a quest chain with dangerous objectives;
- discover a known ally at a pre-agreed landmark from nearby-player observations, exchange /say messages, and form a server-verified party in person without GM grouping or dashboard data.
- react promptly through the live event interface to attacks, /say messages, party invites, visible players, travel clues, transport arrivals and portal observations while local scripted work continues.

### Phase 2: Real-time skill runtime and single-agent baseline

**Build:** a real-time reaction scheduler that connects Phase 1 observations to agent-authored skills with priority, action ownership, cooldowns, preemption, interruption and continuation; direct structured results for nested skill calls and causal controller traces; local skill execution at game speed, including combat, threat assessment, pulling, fleeing, resting, recovery, route discovery, road following, multi-modal transit, service visits and looting; durable work plans with structured done, progress and needs_replan statuses; event-driven planner wake-ups; bounded context assembly and parallel inference serving for at least five agents; a skill library with preconditions, effects and metrics; and a sandboxed debugger with replayable diagnostics.

**Exit gate:** a single LLM agent clears the Phase 1 benchmark with no developer intervention, within an agreed death and time budget, and recovers from restarts without repeating the same failure indefinitely.

### Phase 3: Structured memory and measured learning

**Build:** persistent structured world models, reusable parameterized skills, skill revision and debugging, reflection that produces hypotheses and measurable next tests, and a fresh-versus-experienced evaluation harness with held-out tasks and frozen code.

**Exit gate:** with no host-side patches between trials, an experienced agent outperforms a fresh agent on held-out tasks by server-verified metrics (quests, XP, time, deaths and recurring errors), and its skills and knowledge transfer beyond exact quest text.

### Phase 4: Multi-agent cooperation

**Build:** in-person party formation, shared quest and loot behavior, role-aware real-time skills, coordination through /say, whispers and mail, and party visibility limited to client range.

**Exit gate:** five agents form a party in person, coordinate through allowed channels, and clear a low-level dungeon with server-verified progress while preserving the information and communication boundaries (R4, R5).

### Phase 5: Sustained swarm autonomy

**Build:** operational hardening for independent cloud operation, outage recovery, latency and cost tuning, dashboard diagnostics, and multi-day evaluation runs.

**Exit gate:** five agents sustain leveling and questing across dangerous zones for an extended run, continue to improve from their own experience, and stay within agreed death, error, intervention and cost budgets without host-side task patches.

## 5. Open questions

1. What exact tasks and numeric thresholds define the Phase 2 and Phase 3 gates: quest chain, levels reached, death cap, time or XP budget, and fresh-versus-experienced improvement?
2. How much of the game UI should be represented structurally in the headless client, and when would rendered imagery or a real client add enough value to justify the extra complexity?
3. What is the smallest reusable skill vocabulary that stays expressive without hiding game strategy in the host?
4. When should learning move beyond structured memory and skill revision to reinforcement learning or model fine-tuning?
5. Do agents keep their memory when their character is deleted and recreated ("reincarnation")?
6. What is the target maximum swarm size beyond five agents?
7. What monthly budget and hosting provider will satisfy R14-R19?
8. Which 14B-class general reasoning model and serving stack meet the five-agent quality, latency and VRAM targets on one 4090?
9. Should agents be allowed to use the normal /who command, which exposes public names, levels, classes and zones, or should discovery rely only on local visibility and pre-agreed rendezvous?
10. Which social responses need a fast local or small-model path rather than waiting for the full planner?
11. Should the game manual remain limited to controls and mechanics, or should an optional static quest/world reference mode also be exposed and evaluated as a separate variable?

## 6. Risks and constraints

- **Interface gaps masquerade as agent failure:** a headless agent cannot discover actions or information the client does not expose. Validate every capability with a Tier 1 baseline before evaluating an LLM (R6, R22).
- **Manual drift and spoilers:** a stale, server-specific or walkthrough-heavy manual can mislead agents or replace discovery. Version-lock it to 1.12.1, restrict it to controls and mechanics, cite sources, and let client observations override it (R6a).
- **Social isolation masquerades as model failure:** agents separated by geography and strict visibility rules cannot coordinate without a fair in-world rendezvous and a first-class social observation layer. Validate social scenarios with scripted Tier 1 tests before evaluating an LLM (R5b, R22).
- **Preloaded routes masquerade as discovery:** exposing a global travel oracle would erase exploration and route learning. Provide basic road visibility and local road following as navigation mechanics, but make named destinations and transport connections come from client-observed travel clues and keep discovered connections in per-agent memory with their evidence. Validate travel from a starting state with no route knowledge (R4, R6b, R8, R22, R27).
- **Model latency versus real-time play:** shared inference can take seconds to tens of seconds. Survival and service interactions must run locally, and planner responsiveness must not determine whether the character lives (R26).
- **Reactive control loops masquerade as autonomy:** treating controller telemetry as gameplay triggers creates feedback loops, hidden ordering and stale attribution. Keep reactions on client-observed facts and derived conditions, pass nested skill results directly, and make scheduler transitions a trace with fixed runtime consumers (R25a-R25b, R26-R27).
- **Small-model limitations:** open-weight models may struggle with long-horizon planning and code synthesis. On one 4090, a 14B Q4 model is the practical concurrent envelope for five agents; if it fails quality gates, improve decomposition, memory and skills or add GPU capacity rather than assuming a 32B or 70B model fits.
- **Confounded learning:** pretrained WoW knowledge and developer interventions can mimic learning. Compare fresh and experienced agents with frozen code, held-out tasks and recorded interventions (R22).
- **Memory volume is not learning:** large episode logs or prose reflections without retrieval, revision and observed behavior change do not produce learning (R8-R9).
- **Developer entanglement:** host-side game logic can quietly replace the capability being measured. Enforce the R27 boundary and treat domain strategy in the runtime as a design failure.
- **Generated code reliability:** small models will write failing policies. Sandboxing, precise diagnostics and replayable tests make debugging safe and fast (R20-R21, R27).
- **Infrastructure and legal constraints:** home GPU availability, cloud budgets (R14-R19) and private client data (R24) constrain deployment. The server stays private and non-commercial.

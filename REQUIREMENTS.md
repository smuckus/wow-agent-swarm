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
- **R4. Information boundary:** an agent knows only what its own client receives from the server. It never sees server internals, other agents' state, or observer and dashboard data.
- **R5. Communication:** agents talk to each other only through **/say** and **in-game mail**. Whisper, guild chat, party chat and other channels are unavailable.
  - **R5a. Parties are a game mechanic, not a channel:** agents may form parties for group content, but only in person. An agent can invite only a player its client currently sees within /say range, never by name. Invitations from outside that range are automatically declined. Party members' health, position and zone are visible only within the client's visibility range, like any other unit. Raid target icons apply only to visible units. No server-side matchmaking exists.
- **R6. Starting knowledge and player-equivalent interface:** agents start with roughly what a new player knows: how to use the controls and observe events. The headless client and policy API must expose the client-observed information and interaction primitives a player gets through the normal game UI:

  - character sheet, equipment, inventory and item stats;
  - spellbook, costs, cooldowns and usable abilities;
  - quests, full dialog, offers, rewards and quest log;
  - vendors (stock, purchase, sale, buyback and repair);
  - trainers (offers, costs, requirements and training);
  - loot, world interaction and game objects;
  - maps, navigation and discovered locations;
  - party state within client visibility, mail and /say;
  - structured server errors and observed action results.

  An agent must not fail a task because an ordinary UI affordance has no headless equivalent. Pretrained WoW knowledge is acceptable; game-specific strategy supplied by the host is not (R27).
- **R7. Cooperation:** some goals can only be achieved by several agents working together, such as clearing a dungeon.

### 2.3 Memory and learning

- **R8. Structured persistent memory:** each agent has persistent long-term memory that survives restarts, including:

  - a client-grounded world model of discovered locations, NPCs and services, quests, creatures, hazards and routes, with source, confidence and recency;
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
- **R26. Agent-written control with real-time execution:** the agent controls its character through policies and reusable skills it writes, selects or revises. Movement, targeting, combat, looting, threat response, resting and recovery, and service interactions run continuously at game speed in local controllers and must not wait for an LLM call. LLM planning, reflection and skill synthesis run asynchronously on a configurable cadence (nominally about 30 seconds when a new decision is needed) and must not leave a character idle in a dangerous area. Plans and skills hand back a structured status: done, progress or needs_replan.
- **R27. Debuggable control and clean host boundary:** when a policy or skill ends, the agent learns why (finished, error, timeout or interrupted) and receives its own log output, every failed action with the server's reason, and the observed state change, so it can debug and improve its code. The host and runtime may provide generic mechanics (observation serialization, pathfinding, event handling, API validation, sandboxing and generic safety wake-ups), but must not encode game-specific strategy, quest or NPC interpretation, or goal/plan reconciliation that would otherwise count as agent learning.

### 2.8 Economic constraints

- **R28. Economy-neutral testing and setup:** tests and development interventions must not leave artificial money, items or other value in the persistent economy. Small allowances consumed by normal game sinks, such as postage, are fine. Otherwise artificial value must remain on disposable test characters and be removed at teardown. Never transfer it to persistent characters or change their balances, global drop rates or prices for test convenience.

## 3. Target architecture

The system separates slow reasoning, fast execution, persistent learning and evaluation. Game-specific competence belongs in the agent, not in the runtime.

| Layer | Responsibility | Requirements |
|---|---|---|
| Game server and data | VMaNGOS, navigation mesh, private client data and GM tooling | R1-R2, R14-R19, R24 |
| Client and policy API | Player-equivalent observations and controls, event journal and structured errors | R3-R6, R25 |
| Real-time controller | Local skills for movement, targeting, combat, recovery, looting and services at game speed | R26 |
| Planner and skill author | Asynchronous LLM sets goals, maintains plans, selects or configures skills and writes or revises reusable skills | R9-R10, R26-R27 |
| Memory and learning | Structured world model, skill library with outcome statistics, episodic evidence and reflection | R8-R11 |
| Evaluation and observability | Scripted Tier 1 baselines, fresh-versus-experienced trials, dashboard and GM tools | R12-R13, R20-R24 |

The real-time controller handles survival without waiting for inference. The planner handles strategy, prioritization and skill creation. The runtime supplies generic control and observation mechanics; all game-specific decisions and learned knowledge belong to the agent.

## 4. Roadmap

Advance only when a phase's exit gate passes. If a gate fails, fix the interface, control or memory layer; do not add task-specific rules to the host.

### Phase 1: Player-equivalent interface and scripted baselines

**Build:** the client and policy API surface required by R6, including services, dialogs, equipment, inventory, trainers, vendors, repair, maps, navigation, structured errors and the event journal.

**Exit gate:** hand-written Tier 1 policies, with no LLM, reliably:

- travel between settlements and through dangerous areas;
- pull and fight single targets, retreat from bad pulls, rest and recover;
- buy, sell, repair, manage inventory and equipment, and train abilities;
- accept, complete and turn in a quest chain with dangerous objectives;
- form a party in person using /say.

### Phase 2: Real-time skill runtime and single-agent baseline

**Build:** local skill execution at game speed, including combat, threat assessment, pulling, fleeing, resting, recovery, path following, service visits and looting; durable work plans with structured done, progress and needs_replan statuses; event-driven planner wake-ups; a skill library with preconditions, effects and metrics; and a sandboxed debugger with replayable diagnostics.

**Exit gate:** a single LLM agent clears the Phase 1 benchmark with no developer intervention, within an agreed death and time budget, and recovers from restarts without repeating the same failure indefinitely.

### Phase 3: Structured memory and measured learning

**Build:** persistent structured world models, reusable parameterized skills, skill revision and debugging, reflection that produces hypotheses and measurable next tests, and a fresh-versus-experienced evaluation harness with held-out tasks and frozen code.

**Exit gate:** with no host-side patches between trials, an experienced agent outperforms a fresh agent on held-out tasks by server-verified metrics (quests, XP, time, deaths and recurring errors), and its skills and knowledge transfer beyond exact quest text.

### Phase 4: Multi-agent cooperation

**Build:** in-person party formation, shared quest and loot behavior, role-aware real-time skills, coordination through /say and mail, and party visibility limited to client range.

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

## 6. Risks and constraints

- **Interface gaps masquerade as agent failure:** a headless agent cannot discover actions or information the client does not expose. Validate every capability with a Tier 1 baseline before evaluating an LLM (R6, R22).
- **Model latency versus real-time play:** shared inference can take seconds to tens of seconds. Survival and service interactions must run locally, and planner responsiveness must not determine whether the character lives (R26).
- **Small-model limitations:** open-weight models may struggle with long-horizon planning and code synthesis. Keep contexts bounded, skills small and decisions auditable.
- **Confounded learning:** pretrained WoW knowledge and developer interventions can mimic learning. Compare fresh and experienced agents with frozen code, held-out tasks and recorded interventions (R22).
- **Memory volume is not learning:** large episode logs or prose reflections without retrieval, revision and observed behavior change do not produce learning (R8-R9).
- **Developer entanglement:** host-side game logic can quietly replace the capability being measured. Enforce the R27 boundary and treat domain strategy in the runtime as a design failure.
- **Generated code reliability:** small models will write failing policies. Sandboxing, precise diagnostics and replayable tests make debugging safe and fast (R20-R21, R27).
- **Infrastructure and legal constraints:** home GPU availability, cloud budgets (R14-R19) and private client data (R24) constrain deployment. The server stays private and non-commercial.

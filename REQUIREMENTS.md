# WoW Classic Agent Swarm: Requirements (Draft)

*Status: draft, 2026-12-15.* **Requirements** (sections 2–4) were stated by the project owner. **Proposals** (section 5) came up during early design discussion. They are starting points, not decisions.

## 1. Goal

Run a private WoW Classic (1.12.1) server populated by a swarm of characters. Each character is controlled by an autonomous LLM agent with its own goals. The point is to observe whether agents that only have a player's information can learn the game over time and cooperate using in-game communication alone.

## 2. Functional requirements

### 2.1 World
- **R1.** Run a WoW Classic 1.12.1 private server.
- **R2.** GM access is available for setup, intervention and observation.

### 2.2 Agents and clients
- **R3.** Each agent controls exactly one game client and character, and has its own goals.
- **R4. Information boundary:** an agent only knows what its own client receives from the server. Agents never see server internals, other agents' state, or observer/dashboard data.
- **R5. Communication:** agents talk to each other only through **/say** and **in-game mail**. Whisper, guild chat and other channels are not available. *(Party invites and party chat: open, see section 6.)*
- **R6. Starting knowledge:** agents start with roughly what a new player knows: how to use the controls and how to observe events around them. Knowledge the model already has about WoW from pretraining is acceptable.
- **R7. Cooperation:** some goals can only be achieved by several agents working together, e.g. clearing a dungeon.

### 2.3 Memory and learning
- **R8.** Each agent has persistent long-term memory that survives restarts.
- **R9.** Agents build up knowledge over time from their own experience and from what other players tell them.
- **R10.** Agents can reason and keep goals and plans across individual model calls, not only within one.
- **R11.** Agents' memories are isolated from each other. Knowledge moves between agents only through the channels in R5.

### 2.4 Observation
- **R12.** A human can observe the game state, through a GM-logged-in game client and/or a viewer such as a web dashboard.
- **R13.** It must be possible to inspect what each agent is doing and why: goals, decisions, chat and mail.

## 3. Platform and operations

- **R14.** Development happens locally; the system runs on cloud infrastructure so it can operate independently of the developer's machine.
- **R15.** Deployment is reproducible: bringing up the stack, or rebuilding it on a new host, takes minimal manual steps.
- **R16. LLM inference:** uses an **open-weight model on a self-controlled inference server**, primarily to keep token costs down.
- **R17. Swappable inference backend:** switching between backends (the home RTX 4090, rented or cloud GPUs, others) is trivial and needs no changes to agent code. The home GPU can be freed up on demand, e.g. for gaming.
- **R18.** The system degrades gracefully when inference or the game server is unavailable: agents pause safely and resume without losing memory.
- **R19.** Running costs are kept low. *(No budget set yet, see section 6.)*

## 4. Testing and repository

- **R20.** An automated test suite that is easy to rerun and can run in **GitHub Actions**.
- **R21.** Tests check **real game state** from authoritative sources such as the server database, GM console or an observer client. They never rely on an LLM judging quality or on screenshots.
- **R22.** Agent performance is measured by objective, server-verified outcomes (quests completed, deaths, time, etc.), not by subjective review.
- **R23.** A **public repository** is preferred, for free GitHub Actions minutes.
- **R24.** Data extracted from the game client (maps, etc.) must never be published: not in the repo, not in CI logs or artifacts. It is kept in private storage.

## 5. Proposed approach (not decided)

| Area | Proposal | Notes / alternatives |
|---|---|---|
| Server | VMaNGOS in Docker | CMaNGOS-Classic is an alternative. Needs map data extracted from a 1.12.1 client. |
| Clients | Custom headless protocol client instead of running real WoW.exe instances | Biggest engineering effort. Language open (Rust or Python). gtker's `wow_messages` crates may help. |
| Pathfinding | Recast/Detour queries against the server's mmaps | 1.12 servers trust client movement, so the client must path correctly. |
| Agent loop | Event-driven calls; structured tool calls with constrained JSON output; task-scoped context plus explicit intent, plan and expectation fields carried between calls | Reflexes in code kept to physical primitives, consistent with R6. |
| Memory | Episodic, semantic (beliefs with confidence and source), procedural (a learned skill library) and social memory; periodic reflection | Learning through memory first. Fine-tuning possible later, but must respect R11. |
| Inference | vLLM serving the model; an LLM gateway such as LiteLLM routing one logical model name to an ordered list of backends with failover | Backends: home 4090 → rented/spot GPU → optionally a pay-per-token open-weight API. |
| Hosting | One cloud VM running Docker Compose, one container per agent; Tailscale for private networking | Kubernetes judged unnecessary at this scale. |
| Testing | Tier 0: unit tests and replays of recorded sessions (every push). Tier 1: real server with scripted (no-LLM) policies (PRs). Tier 2: real model evals, reported as success rates (nightly, self-hosted runner) | Test setup via GM commands; assertions against the DB after `.saveall`. |
| CI / data | Public repo + private GHCR image holding the game data | PRs from forks cannot pull it and run Tier 0 only. |
| Dev environment | WSL2 (Ubuntu) + Docker Engine + NVIDIA Container Toolkit; mirrored networking | WoW client stays on Windows. |
| Observer | GM client plus a web dashboard (event log, agent reasoning, 2D map) | The map only shows positions reported to the observer. |

### Proposed milestones
- **M0:** Server running locally in Docker; GM login works; test fixtures for the server, GM console and DB.
- **M1:** Headless client logs in, sees nearby objects, moves and uses /say.
- **M2:** Pathing, combat, looting, quests and mail; Tier 1 scenarios for each.
- **M3:** One LLM agent with memory and reflection completes a starting-zone quest.
- **M4:** Several agents with different goals coordinate through /say and mail; skill library.
- **M5:** Five agents form a group and clear a low-level dungeon.

## 6. Open questions

1. Is a 1.12.1 (build 5875) client available for data extraction and GM viewing? **This blocks M0.**
2. Can agents send and accept party invites? If so, is party chat blocked?
3. Implementation language(s) for the client and harness.
4. Target number of agents running at once (≈5 vs 20+).
5. Monthly budget for the VM, GPU and any paid inference.
6. Does an agent keep its memory when its character is deleted and recreated ("reincarnation")?
7. Cloud provider for the VM.
8. Should humans ever play alongside the agents?

## 7. Risks and assumptions

- **Headless client complexity:** object-update parsing, movement and pathing may take longer than expected.
- **Model capability:** small open-weight models may struggle with long-horizon play, which would push more structure into code and pull against R6.
- **Confounded learning:** because pretrained WoW knowledge is allowed, measured "learning" mixes real learning with recall. Comparing a fresh agent with an experienced one on the same tasks helps separate the two.
- **Home GPU dependency:** relying on the home GPU partly works against R14. Fallback backends reduce this.
- **Legal:** private, non-commercial use only. Game data comes from a client the owner owns and is never distributed (R24).

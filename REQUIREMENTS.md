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
- **R5. Communication:** agents talk to each other only through **/say** and **in-game mail**. Whisper, guild chat, party chat and other channels are not available.
  - **R5a. Parties are a game mechanic, not a channel:** agents may form parties, since dungeons need them (R7), but only in person. An agent can invite only a player its client currently sees within /say range (never by name), and receives an invite only when the inviter is within that range; any other invite is declined automatically. Party chat is not available. Party members' health, position and zone are visible only while the member is within the client's visibility range, like any other unit. Raid target icons count only on visible units, and server-side matchmaking (meeting stones, group finder) is not available.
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

### 2.5 Control and perception
*(Added later, so numbered after R24 to keep existing references valid.)*
- **R25. Retrospective perception:** at each model call, the agent can review what its client observed since the previous call. It gets a summary and can query the underlying events in detail. This record holds only data the client received (R4).
- **R26. Agent-written control:** the agent controls its character by writing code (a *policy*) that runs on its own for an extended period between model calls. The target is about one model call every ~30 s, with earlier calls when something needs the agent's attention.
- **R27. Debuggable policies:** when a policy ends, the agent learns why (finished, error, timeout or interrupted) and gets the policy's own log output and every failed action with the reason the server gave. This lets it find and fix mistakes in its own logic.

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
- **R28. Economy-neutral testing and setup:** tests and development interventions must not leave artificial money, items or other value in the persistent economy. Small allowances consumed by normal game sinks, such as postage, are fine. Otherwise artificial value must remain on disposable test characters and be removed at teardown. Never transfer it to persistent characters or change their balances, global drop rates or prices for test convenience.

## 5. Proposed approach (not decided)

| Area | Proposal | Notes / alternatives |
|---|---|---|
| Server | VMaNGOS in Docker | CMaNGOS-Classic is an alternative. Needs map data extracted from a 1.12.1 client. |
| Clients | Custom headless protocol client instead of running real WoW.exe instances | Biggest engineering effort. Language open (Rust or Python). gtker's `wow_messages` crates may help. |
| Pathfinding | Recast/Detour queries against the server's mmaps | 1.12 servers trust client movement, so the client must path correctly. |
| Agent loop | Each model call returns structured JSON: reasoning and plan updates, a policy to run (new code, or a saved skill with parameters) and wake conditions. Task-scoped context plus explicit intent, plan and expectation fields carried between calls | The policy, not the model, handles moment-to-moment play (R26). |
| Event journal | The headless client records everything it receives: combat and cast results, chat, mail, units appearing and leaving, position, health/mana, loot, quest updates. Code (not the model) summarizes the period since the last call, e.g. "hit Kobold Vermin 6× for 54; it died at 0:14; looted 3c"; chat is kept word for word. A `query_journal` tool returns raw events for a time window | Implements R25. Summaries keep prompts small; drill-down covers the rest. |
| Policy API (`g`) | A small async Python API at the physical-primitive level: `me`, `nearest`, `move_to` (with pathfinding), `face`, `target`, `cast`, `use_item`, `attack`, `loot`, `talk_to`/gossip/quest options, `mailbox`, `say`, `journal`, `log`. Actions return structured results with the server's failure reason (out of range, no line of sight, not enough rage, inventory full …) | `g` is the only bridge from policy code to the client, so R4 holds by construction. Skills are built by agents from these primitives, not given to them (R6). Pathfinding in `move_to` is the one notable built-in ability. |
| Policy runtime | Policies run as coroutines in a separate sandboxed process per agent: no network or filesystem access, CPU/memory/time limits, a load-time allowlist (no imports beyond a safe set, no `open`/`exec`). When a policy ends, the runtime reports the exit reason, traceback, `g.log()` lines, failed actions and the journal summary | Implements R27. The main danger is accidental (runaway loops, memory), not malicious. Python chosen over a custom DSL because small models write Python far better. |
| Parties (R5a) | Enforced in the `g` API, the agents' only bridge to the client: `g.invite(unit)` takes a visible unit object, not a name; out-of-range invites are auto-declined before the agent sees them; the journal drops party-member stat updates (`SMSG_PARTY_MEMBER_STATS`) and raid icons for units outside visibility range; no party-chat or matchmaking calls exist | Formation becomes a face-to-face handshake negotiated over /say; the party then gives a shared instance, XP, loot rolls and quest sharing. Leaving a party is visible remotely, but carries about one bit and is ignored as a channel. |
| Wake triggers | The model is called again when: the policy returns or raises; a hard timeout (agent-chosen, 30–120 s) passes; health drops below a threshold or the character dies; a /say is heard nearby or mail arrives; the runtime detects something unhandled (attacked while idle, stuck with no movement progress, party invite from a nearby player) | A fixed timer alone would ignore conversation and surprises. Replies to /say still take a few seconds. |
| Memory | Episodic, semantic (beliefs with confidence and source), procedural (a skill library of working policies, saved as named, parameterized code) and social memory; periodic reflection | Learning through memory first. Fine-tuning possible later, but must respect R11. |
| Inference | vLLM serving the model; an LLM gateway such as LiteLLM routing one logical model name to an ordered list of backends with failover | Backends: home 4090 → rented/spot GPU → optionally a pay-per-token open-weight API. |
| Hosting | One cloud VM running Docker Compose, one container per agent; Tailscale for private networking | Kubernetes judged unnecessary at this scale. |
| Testing | Tier 0: unit tests and replays of recorded sessions (every push). Tier 1: real server with hand-written policies on the same `g` API and runtime the agents use, no LLM (PRs); these also serve as the scripted baseline for R22. Tier 2: real model evals, reported as success rates (nightly, self-hosted runner) | Test setup via GM commands; assertions against the DB after `.saveall`. Tier 1 covers R5a: invites to out-of-range players are impossible, out-of-range invites are auto-declined, out-of-range party-member updates never reach the journal, and an in-range invite plus acceptance yields a party in the DB. |
| CI / data | Public repo + private GHCR image holding the game data | PRs from forks cannot pull it and run Tier 0 only. |
| Dev environment | WSL2 (Ubuntu) + Docker Engine + NVIDIA Container Toolkit; mirrored networking | WoW client stays on Windows. |
| Observer | GM client plus a web dashboard (event log, agent reasoning, 2D map) | The map only shows positions reported to the observer. |

### Proposed milestones
- **M0:** Server running locally in Docker; GM login works; test fixtures for the server, GM console and DB.
- **M1:** Headless client logs in, sees nearby objects, moves and uses /say; event journal records what it receives.
- **M2:** Pathing, combat, looting, quests and mail exposed through the `g` API; sandboxed policy runtime with exit reports; Tier 1 scenarios for each as hand-written policies.
- **M3:** One LLM agent writes, runs and debugs its own policies, and with memory and reflection completes a starting-zone quest.
- **M4:** Several agents with different goals coordinate through /say and mail; skill library of saved policies.
- **M5:** Five agents form a group and clear a low-level dungeon.

## 6. Open questions

1. Implementation language(s) for the client and harness.
2. Target number of agents running at once (≈5 vs 20+).
3. Monthly budget for the VM, GPU and any paid inference.
4. Does an agent keep its memory when its character is deleted and recreated ("reincarnation")?
5. Cloud provider for the VM.
6. Should humans ever play alongside the agents?
7. Limits on policies: shortest and longest allowed run time, and whether the agent can set its own wake triggers beyond the built-in ones.

## 7. Risks and assumptions

- **Headless client complexity:** object-update parsing, movement and pathing may take longer than expected.
- **Model capability:** small open-weight models may struggle with long-horizon play, which would push more structure into code and pull against R6.
- **Confounded learning:** because pretrained WoW knowledge is allowed, measured "learning" mixes real learning with recall. Comparing a fresh agent with an experienced one on the same tasks helps separate the two.
- **Buggy policies:** small models will often write code that fails. This is expected, since the debug loop is how agents learn (R27), but the `g` API must stay small, be well documented in the prompt and return structured errors, or agents will stall on the same mistakes.
- **Home GPU dependency:** relying on the home GPU partly works against R14. Fallback backends reduce this.
- **Legal:** private, non-commercial use only. Game data comes from a client the owner owns and is never distributed (R24).

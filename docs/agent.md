# Player agent (M3)

`wowswarm agent run` connects one game account to one character and runs a loop
around a local, self-hosted model (REQUIREMENTS.md R3-R13, R16, R17, R25-R27).
The model only sees detached observations from that character's client. It
writes Python policies; the existing sandbox runs them through `GameAPI`, and
the resulting policy report and client journal go back into the next call.

```text
client journal + goal + persistent memory
              |
              v
       local model (4090)
              |  query_journal or run_policy
              v
 sandboxed policy process -> GameAPI -> this game client -> server
              |
              +-> exit report, logs, failed actions, new observations
```

## Local inference on the 4090

The default backend is Ollama's OpenAI-compatible API at
`http://127.0.0.1:11434/v1` with `qwen2.5-coder:14b`. That model is open-weight and
fits comfortably in a 24 GiB RTX 4090. The inference server sees context sent
by the agent, but it receives no game credentials, server connection, GM API or
database access.

The default local model is non-thinking, keeping each policy call bounded near
R26's roughly 30-second target instead of spending the token budget on hidden
reasoning. For a reasoning model, `WOWSWARM_MODEL_REASONING_EFFORT` is forwarded
as the OpenAI-compatible control when needed (for example `low` or `none`).
`scripts/inference start` also sets Ollama's context length to 32,768 tokens by
default; override it with `WOWSWARM_OLLAMA_CONTEXT_LENGTH` if the host has
different VRAM. Ollama can pre-truncate an oversized prompt to roughly half the
configured window when context shifting is active, which drops instructions and
state silently. The controller budgets every normal and periodic-reflection
prompt to `WOWSWARM_MODEL_INPUT_TOKENS` (28,000 tokens by default, leaving room
inside a 32k model) and trims redundant history before sending it. Override that
budget when using a model server with a different context window. Restart the
Ollama server after changing its context setting.

```bash
scripts/inference start
uv run wowswarm inference  # one real prompt; confirms the model answers
scripts/inference status
scripts/inference stop
```

`scripts/inference start` runs `ollama serve` on the host so Ollama can select
the local GPU. Its log reports the CUDA device and memory allocation. The model
is loaded lazily on the first request; the first response includes load time.

The provider is a setting rather than an agent-code assumption. vLLM and other
OpenAI-compatible servers use the same client:

```bash
WOWSWARM_INFERENCE_URL=http://127.0.0.1:8000/v1
WOWSWARM_MODEL=Qwen/Qwen2.5-Coder-7B-Instruct-AWQ
```

Set `WOWSWARM_INFERENCE_API_KEY` when the selected server requires it. Changing
backends requires no change to policies, memory, the client or the controller.

## Running one agent

Add these values to `.env` (or export them before running):

```dotenv
WOWSWARM_AGENT_ACCOUNT=AGENTONE
WOWSWARM_AGENT_PASSWORD=change-me
WOWSWARM_AGENT_CHARACTER=Kalore
WOWSWARM_AGENT_GOAL=Complete a quest in your starting zone.
WOWSWARM_AGENT_DATA_DIR=/home/you/wowswarm-agents
```

Then run:

```bash
uv run wowswarm agent run
```

The password is read from `WOWSWARM_AGENT_PASSWORD` (or the environment name
given by `--password-env`); it is never accepted as a command-line argument.
The client creates the character with `--race`, `--class` and `--gender` when
the account does not have it yet. Stop with Ctrl-C; closing the connection saves
the character, and the goal, plan, memories and journal remain on disk.

Use `--max-model-calls N` for a bounded local run. New output is appended to
`<data-dir>/<account>-<character>/journal.jsonl`; the goal and learned state are
in the adjacent `memory.sqlite3`.

## Archiving before character deletion

Stop the agent (or its swarm supervisor) before archiving, and keep it stopped
until the character has been deleted. Use the exact account and character names
from the run or roster:

```bash
uv run wowswarm agent archive --account SWARMLEADER --character Kalormi --retire
```

The command prints a unique, UTC-dated ZIP path containing `memory.sqlite3`
and `journal.jsonl`. With `--retire`, the command removes the live state after
saving the archive, so the next run under the same account and character names
creates fresh state. Omit `--retire` to keep the live state. Use
`--uncompressed` to save an archive directory.

The command uses the same `--data-dir` or `WOWSWARM_AGENT_DATA_DIR` as the runner.
Archives default to `<data-dir>/archives`. Use `--archive-dir` to choose another
location, such as separate backup storage. Retirement with `--uncompressed`
requires the archive to be on the same filesystem as the live directory. The
command works offline and only handles local agent files. Delete the WoW
character separately.

List archives newest first, with their sizes in bytes, and inspect one using
the path in the listing:

```bash
uv run wowswarm agent archives
uv run wowswarm agent timeline /path/from/the/listing
uv run wowswarm agent timeline /path/from/the/listing --jsonl | grep -Fi 'quest_accepted'
uv run wowswarm agent timeline /path/from/the/listing --jsonl > timeline.jsonl
```

Use `agent archives --archive-dir` for a custom archive location. The listing
shows file sizes in bytes for both ZIP files and archive directories. The
timeline reads either format directly and orders recorded journal events and
policy episodes by timestamp. Episodes appear at their recorded completion time and include the
turn, saved intent, policy source, observation summary, and outcome report.
Earlier plans and full model exchanges are only available if they were
recorded in the archived files.

## Running several agents

`wowswarm swarm run` starts a JSON roster concurrently. The file contains no
passwords; each agent names an environment variable that holds its password.

```json
{
  "agents": [
    {
      "account": "SWARMLEADER",
      "character": "Kalormi",
      "password_env": "SWARM_LEADER_PASSWORD",
      "goal": "Form a five-player party and lead the dungeon",
      "class": "warrior"
    },
    {
      "account": "SWARMHEALER",
      "character": "Loravune",
      "password_env": "SWARM_HEALER_PASSWORD",
      "goal": "Join the nearby party and heal its members",
      "class": "priest"
    }
  ]
}
```

```bash
uv run wowswarm swarm run --config agents.json
```

Each roster entry gets a separate account, client, append-only journal, SQLite
memory, skill library, backend instance and agent loop under
`<data-dir>/<account>-<character>/`. Accounts and character names must be
unique. The roster feeds one inference endpoint; a per-agent `model` field can
override it, and the inference protocol remains OpenAI-compatible.

The supervisor connects all agents concurrently, runs their loops together, and
cancels the remaining tasks if any task raises. It always closes every client
and memory database. An ordinary model `inference_error` is reported per agent;
temporary inference and game-server outages use each agent's normal R18 pause
and reconnect path.

`tests/server/test_m5_group.py` starts five real clients through this supervisor.
The leader can invite only player objects currently visible within 25 yards; the
four other agents wait through their own clients and accept. VMaNGOS then shows
one group containing all five characters and the configured leader.

`tests/server/test_m5_dungeon.py` uses the same supervisor for a party in
Ragefire Chasm. GM setup places the disposable, already-grouped characters in
the dungeon; navigation and combat still run through the normal client and
policy API. The policy stops its route when an attack reaches the character or
a visible party member, fights that pull, and then resumes travel. The test
captures the shared instance from saved server state while the characters are
connected and requires all five clients to remain alive, observe the same GUID
for every boss, and see each boss at zero health.

## What one model call sees

At the start of every call the controller builds a detached, client-only view:

- the invariant goal, current intent, plan and expectation;
- recent durable memories, distilled long-term memories and a few recent policy
  episodes from this agent's SQLite database;
- `decision_brief`, a compact summary of active quest objective text, remaining
  and completed objective targets, direction hints, visible quest givers and
  concrete next constraints. When the stored work plan, strategy, reflection,
  memories or skills mention creature targets from a completed quest, the host
  removes those stale items from active context and adds `stale_state_review`
  with the active quest truth and the completed quest ids whose stale guidance
  was removed. It also reports when live state satisfies a stored step, such as
  available bag slots after an inventory-cleanup step. The removed creature names
  are not repeated into the prompt;
- `stuck_analysis`, computed only from those episodes and this client's current
  observations;
- `me`, nearby objects, quests, inventory, party, mail and dialogue observed by
  this client;
- `quest_log_entries`: up to four canonical active-quest entries with the full
  client-received title, level, objective text, details, completion text,
  per-objective labels/progress, compass `direction_hints` extracted from the
  quest text, fixed and choice reward items, money, reward spell, chain link,
  source item, reputation and map point. The whole section is
  capped at 10,000 compact JSON characters. Vanilla 1.12's quest-info response
  does not include an XP reward; the client observes `experience_reward` only
  after a quest is completed and rewarded.
- `client_state.spatial`: the character's in-game map discoveries, recent
  waypoints, prior quest sightings and distinct recent creature sightings with
  their nearest position, observation count, `npc_flags` and faction. Grouping
  by creature type keeps a nearby crowd of the same friendly NPCs from hiding
  less common wild creatures. With `WOWSWARM_MODEL_MAP_IMAGE=1`, the controller
  also attaches the north-up minimap rendered from those same client
  observations and local map data;
- the previous policy's exit reason, result, logs, traceback and failed actions;
- a deterministic summary of journal events since the previous call, including
  all nearby `/say` messages word for word.

Every part of that input is bounded. Episodes carry compact reports and event
counts rather than their raw packet payloads, journal summaries keep scalar
event metadata and clip large texts, quest context contains accepted quests and
current offers with clipped descriptions, and memories and skills are limited
and deduplicated. The current client-observed state is serialized as JSON with
stable, self-describing keys: player state and spellbook, aggregated inventory
and equipment with bag capacity, quest status and full quest-log entries,
compact nearby entities, map/discoveries/sightings, party, mail and dialogue.
This lets the model reason from concrete numbers and names without dumping
duplicate raw packets or unbounded entity lists into the 32k-token window. An
invalid model reply advances the observation cursor so the
same large interval is not replayed on every retry. The OpenAI-compatible
backend requests JSON mode and keeps generation bounded; `/say` messages remain
verbatim.

Before building that context, the controller treats each accepted quest like a
normal quest log: it requests `quest_info` from this client, places the returned
objective text in the context and derives `quest_targets` (speak-with names,
kill creature ids, required item ids and their objective counts) only from those
received fields. Nearby objects are compacted to the fields relevant to a policy.
The controller also queries visible quest-giver candidates through the client's
normal `quest_status` request, bounded per model call, and lists them separately
with `quest_status` and `quest_marker` values such as `yellow_exclamation` for an
available quest. The prompt tells the agent to explore roads and settlements
when no available marker is visible. These values come only from this client's
server responses (R4). Item-objective counts in `quest_log` are reconciled from
the character's observed inventory as well, so reconnecting does not make a
character forget Tough Wolf Meat or other collected quest items it still holds.

After every policy run, the controller compares client observations from before
and after the run: map, meaningful position movement, quest log, XP/level and
inventory. It also counts qualifying client messages received during the run,
such as quest log changes, kill/item credit, quest rewards, XP gains and item
changes, so a fast action sequence is not missed if an update field arrives a
moment after the policy returns. Movement that returns to a recently visited
position is marked `oscillation` and treated as no progress. It stores that
`progress` summary with the episode and policy fingerprint. Three repetitions of the same no-progress policy, or four
consecutive no-progress runs, produce `stuck_analysis.stuck` in the next model
context with an instruction to change approach. The controller also repeats that
warning as host feedback in the system prompt and rejects an identical
no-progress policy fingerprint while stuck, returning the reason to the next
model call. A policy reporting `finished` therefore does not by itself prove that
the character made progress.

The reply is one JSON object. It can request a detailed journal query for the
same observation interval, run a new policy for 30 to 120 seconds, or report
that the goal is complete. Query results go through `GameAPI.journal`, so party,
guild and whisper chat never enter the model context. `finish` is only the
agent's claim; outcomes are measured by server state.

The model can add durable memories of four kinds: `episodic`, `semantic`,
`procedural` and `social`. Each agent has a separate directory and SQLite file.
There is no API that lists another agent's directory or memories (R11).

## Periodic long-term reasoning

Every five minutes (`AgentLimits.long_term_reasoning_interval = 300`), the
runner pauses normal play for a dedicated long-term reasoning turn. The purpose
is to step back from the latest policy result, inspect a wider history and break
out of repeated no-progress loops before writing the next policy.

The reflection context is broader than a normal turn while still kept compact
for the local model: up to 8 recent episodes (including the full policy source
for the last two), 6 recent memories, 10 distilled long-term memories, 6 skill
summaries, deterministic progress/failure statistics and a 30-minute client-only
journal summary. It also includes the current client observations, a compact
`situation` digest, and the map view. Current evidence comes first in the
payload; prior reflection text and the old strategy are not injected, so the
model cannot copy a stale diagnosis. Recent intents remain in `episode_history`
and durable lessons remain in long-term memory. The digest carries
active quest objective text, objective lines, quest directions and client-observed objective
counters, visible quest-giver markers, recent route bearings and the last
attempt's reconciled quest offers (new offers versus offers already accepted in
`g.quest_log`). Deterministic `observed_feedback` from the last policy report is
included alongside the compact map view, so the reflection starts from the same
client evidence as normal turns without duplicating every coordinate projection.
Long-term reasoning receives the same `decision_brief` and `stale_state_review`
as normal turns. If an older work plan, reflection or episode names targets from
a completed quest while the live quest log names different creatures, those
stale plan and strategy items are cleared and the live active quest text is
marked as the target authority.

The prompt asks the reflection to reconcile accepted quests and dialog offers
before choosing a fix, and to treat onward travel as a real objective when local
questing is complete or the quest text names another settlement, road, pass or
turn. A travel plan can span several turns and must be grounded only in client
observations, quest text and `map_view`; it cannot invent coordinates or use
server data. The reflection can still call `query_journal` on the historical
window or `inspect_skill` to read one saved skill, with up to four model calls by
default, and should save directly when the supplied context is sufficient. It
must finish with `save_reflection`, which contains a concise diagnosis, optional
`memory_updates`, an optional revised `strategy` (intent, plan and expectation)
and an optional `work_plan` update. Generic placeholder memories are discarded.
A reflection cannot run or finish a policy; after saving, the normal play loop
resumes immediately and uses the revised plan, strategy and memories.

To prevent repeated reflections from repeating the same advice, the context
includes a compact `previous_attempt` describing the last recorded `next_test`
and what happened since: `episodes_since`, `progress_since`, recent intents and
result codes. A reflection is postponed when no new policy episode has occurred
since the previous one. If the model proposes the same `next_test` again, the
controller rejects that reply inside the reflection exchange, sends a
correction request, and logs `long_term_reasoning_retry`; the model must restate
the test as a concrete direction, heading, waypoint, target or observation
precondition for the current state (and choose a materially different approach
when `progress_since` is false).

Long-term reasoning has access to the same map information as the dashboard and
normal agent turn, but with the broader historical view:

- the north-up local minimap, projected from the character's position, nearby
  objects, visited waypoints and quest sightings;
- the current zone map, using its `WorldMapArea.dbc` frame, discovered areas,
  known subzones, visited route and quest sightings;
- the world map, placing the character, route and sightings on the continent
  frame across both continents.

The structured `map_view` is always included, even for text-only models or when
local extracted map data is absent. In the reflection text it keeps the current
zone and world projections with capped visited routes, adds recent route bearings
through `situation.recent_route_waypoints`, and omits duplicate waypoint copies.
With `WOWSWARM_MODEL_MAP_IMAGE=1`, the
controller also attaches the minimap, zone map and world map images when they
can be rendered from local map data or client map art generated by
`scripts/server zone-art`. The containerized agent overlay mounts the extracted
map cells, `AreaTable.dbc`, `WorldMapArea.dbc` and optional zone art read-only
under `/map-data` for this purpose. These maps contain only this client's
observations plus local map metadata; no server or other-character data is used.

The resulting reflection is stored in the agent's `memory.sqlite3`
`reflections` table, and its lessons are upserted into `long_term_memories`.
Long-term memories survive restarts and archives, and a bounded selection is
included in every subsequent normal turn. A periodic reflection never advances
the journal observation cursor, so the next play turn still receives everything
the client observed since the last action. The dashboard shows the
`long_term_reasoning` phase while it runs, and the journal records a
`long_term_reasoning` event with the turn, model-call count and number of
memories saved. If a reflection reply is invalid, the controller logs
`long_term_reasoning_rejected`, keeps playing and waits for the next interval
instead of repeating the bad call immediately.

## Durable work plan and replanning

Each agent also keeps a structured `work_plan` in its SQLite state, separate
from the short `plan` list attached to one policy. It records a `phase`
(`travel`, `quest`, `grind`, `turn_in`, `gear`, `profession`, `reassess` or
`recovery`), an objective and `done_when` condition, ordered steps with their own
`done_when` and status (`pending`, `active`, `done` or `blocked`), the current
step, a fallback and client-grounded assumptions. The work plan survives
restarts and is included in every normal and long-term reasoning context.

The model may update the work plan through an optional `work_plan` object on
`run_policy`, `run_skill`, `revise_policy` or `save_reflection`. Updates are
partial and merge with the current plan, so a reflection or policy can advance
only the changed step or phase without rewriting the rest. Policies receive a
read-only `g.work_plan` snapshot, allowing reusable grinding, travel or turn-in
skills to follow the current step without hardcoding every parameter.

Execution is designed around repeated observation rather than one rigid
action. The model is instructed to write bounded loops that keep checking quest
counts, inventory, nearby objects and position until a step's `done_when` is
met. When observations contradict the plan and no in-policy branch resolves it,
the policy returns:

```json
{"result": "needs_replan", "reason": "inventory full", "observed": {"free_slots": 0}}
```

The controller records `replan_requested` and immediately performs a compact
tactical replanning exchange. Its context keeps the durable plan, current
client state and map but prunes long history, memories and skills; the host
injects a `PLAN REPAIR MODE` instruction that asks the model to preserve
unchanged parts of the plan, revise or switch the affected step to its fallback,
and run one concrete policy or skill. A policy error or timeout with no observed
progress enters the same tactical replan path. The controller also invokes a
tactical replan when a policy finishes without progress after a dialog only
re-offered accepted quests, or returns `quest_already_accepted` / `no_new_quest`,
and after two consecutive no-progress policies. In that path the host highlights
the stored plan step and asks the model to compare it with the current quest
log, mark already-satisfied steps done and revise stale objectives instead of
repeating them. Policy results marked `needs_replan`, `blocked` or
`target_not_observed` are not eligible to save a reusable skill even when the
character moved during the attempt. When a quest reward or stale turn-in leaves
no active quests, the host marks the current quest/turn-in step done, advances
to a later planned step if one exists, or clears the obsolete plan, and clears
the stale strategy so the next inference does not keep repeating the finished
turn-in. When the active quest log no longer requires a completed quest's
targets, a stale `quest`/`turn_in`/`grind` work plan or strategy naming those
targets is cleared and journaled as `plan_reset_stale_quest_targets`; memories
and saved skills tied only to the completed targets are omitted from active
context and counted in `stale_state_review`. If a reward attempt timed out after
being sent to an NPC other than the one named by the active quest text, the host
clears work-plan and strategy text naming that NPC, scrubs it from recent
guidance, and points the model back to the client-observed `speak_with` target.

Long-term planning and policy execution also receive client-observed
`inventory_details`: equipped items, aggregated bag items with item names,
quality/category and item levels, bag slot usage, and each observed stack's
primary `guid` plus all stack GUIDs. Visible vendors carry `is_vendor` from the
server's NPC flags and appear in `g.visible_vendors`, `client_state.visible_vendors`,
`situation.visible_vendors`, and `decision_brief.visible_vendors`. Previously
observed vendors remain queryable through `g.sightings(is_vendor=True)` and are
summarized in `situation.known_vendors` and `decision_brief.known_vendors`; `g.sell_item`
sells a bag stack to a visible vendor (or the nearest one when no vendor is
supplied), while `g.destroy_item` can clear a bag slot when no vendor is
available. Equipped and bag items also expose observed `durability`,
`max_durability` and `broken` flags. Repair-capable NPCs carry `can_repair` from
the server's repair flag and appear in `g.visible_repairers`,
`client_state.visible_repairers`, `situation.visible_repairers` and
`decision_brief.visible_repairers`; prior sightings are available through
`g.sightings(can_repair=True)` and `situation.known_repairers`. Policies can call
`g.repair_item(guid, vendor=...)` or `g.repair_items(vendor=...)` within 5 yards
of a repairer. Broken equipped gear is also summarized in
`situation.broken_equipment` and `decision_brief.broken_equipment`. Long-term
reasoning also sees the observed `spellbook`. These snapshots are derived only
from this client's update fields and normal item/spell query responses.

## Policies and early wake-ups

The model writes `async def policy(g): ...` source. It runs in the existing
sandboxed process, with only `GameAPI` and the safe imports available. The
controller interrupts a running policy when the client hears nearby `/say`,
receives mail, gets a nearby party invite, is attacked, sees a party member
within 25 yards attacked, falls below 35% health, dies, or disconnects. Combat
attention is debounced for 10 seconds so one pull does not repeatedly interrupt
the policy already responding to it. The next model call receives the interrupt
reason and the observations that caused it (R25-R27).

If the inference server is temporarily unavailable, the agent records a pause,
keeps the client and memory intact, backs off, and resumes when a model reply
succeeds (R18). A permanent configuration or model error stops the loop with an
explicit `inference_error` result.

If the game server drops the connection, the current policy is interrupted and
the controller backs off while relogging the same character. Before the new
login the client discards stale objects, quest/dialogue windows, loot, spells,
mail and party observations; they are rebuilt only from the new session. The
append-only journal, goal, plan and memories remain intact. After reconnecting,
the next model call receives the disconnect/reconnect events as part of its
retrospective summary (R18, R25). `HeadlessClient.reconnect()` implements the
relogin path and is covered by a live disconnect test.

## Saved skills (M4)

Each agent has its own persistent procedural skill library in `memory.sqlite3`.
A model can attach `save_skill` metadata to a parameterized `run_policy` request.
The host validates the skill name, description and parameter names. Skill
success requires a clean run and progress observed by the client, such as
movement, quest or inventory changes, combat effects, or a sent message.
A clean run without observed progress produces `no_observed_progress`.
Saving and updating a skill use the same success rule.
Invalid optional `save_skill` metadata never blocks execution of the policy
itself: the policy still runs, the save is skipped, and the model receives the
validation reason in its next context.

The next model context lists only that agent's skill names, descriptions,
declared parameters, success/failure counts and last result. It does not include
other agents' skills. The model can:

- call `inspect_skill` to retrieve the source of one of its own skills;
- call `run_skill` with that skill's name and exact parameter object;
- revise the source through `run_policy` with `save_skill.name` set to the
  existing name.

For the last executed policy, `inspect_policy` returns its persisted source,
arguments, and outcome, even if the run failed or the source was never saved.
`revise_policy` applies exact-text edits against that turn and executes the new
source in the same sandbox. Arguments and timeout carry over unless supplied
with the revision. A revision can also request `save_skill`. When a run saves a
skill, the next context reports it as `saved_skill` so the agent can switch to
`run_skill` instead of revising the working source again.

Saved skills run through the same sandboxed policy runtime as newly written
policies, so they receive only `g`, the same limits, and the same R27 exit
report. Each execution receives a fresh live `GameAPI`, so a skill can re-read
`g.quest_targets`, `g.quest_log`, `g.inventory`, `g.me` and nearby observations
inside its policy loop. Reusable hunt skills should accept a quest id and
recompute incomplete `objective_progress` targets rather than baking fixed
creature ids into their source. Successful and unsuccessful reuse updates the
skill's counters. The
live M4 coordination test saves a parameterized `/say` skill, reopens the same
agent's memory, uses the skill under a new message, and wakes a second agent
whose next model call receives that exact `/say` from its own journal.

The second live M4 scenario gives the agents different goals: one sends a
meeting token by in-game mail, while the other waits for new mail. `mail_arrived`
interrupts the waiting policy. Its next model call sees only that notification and
then writes a policy that opens the visible mailbox with `GameAPI`, reads the
letter body, and returns it. The test checks the sender/receiver/text row in
VMaNGOS and confirms the exact 30-copper postage allowance was consumed, with no
balance left on either disposable character (R5, R21, R28).

## Verification

Tier 0 tests replace the model with scripted OpenAI-compatible replies while
keeping the sqlite memory, journal boundary, policy sandbox and controller real.
`tests/server/test_m3_agent.py` uses the same controller with a scripted model
decision on the live server: its policy accepts and completes Northshire's
delivery quest, and the test checks the rewarded flag and XP in the character
database. Model claims never stand in for that evidence.

The real local-model path is checked separately with `uv run wowswarm inference`,
which sends a prompt through the configured backend and shows the model name
and reply. `wowswarm eval starting-quest` runs bounded, server-verified trials
and emits structured success, duration, behavior and token metrics; see
[evaluations.md](evaluations.md). `tests/model/test_m3_starting_quest.py` uses
that evaluator as its Tier 2 check. Enable it explicitly:

```bash
WOWSWARM_RUN_MODEL_EVALS=1 uv run pytest tests/model/test_m3_starting_quest.py -q -n 0
```

It uses the real local model, one client, the agent controller, sandboxed
policies and VMaNGOS. The test stops after its client journal observes the
rewarded quest, then independently checks the rewarded flag and XP in the
character database. On a 24 GiB RTX 4090 with `qwen2.5-coder:14b`, the verified
run completed in 36 seconds. The eval is opt-in because it uses the GPU and is
probabilistic; it does not gate the public GitHub Actions unit suite. Its call
budget can be changed with `WOWSWARM_MODEL_EVAL_CALLS` (default 30).

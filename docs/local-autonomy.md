# Forty headless players with occasional LLM help

Design proposal for the next experiment, based on main at `632747f`. The rates and budgets below are hypotheses to measure. This proposal changes the expected inference cadence in R26. It keeps private memory, player-visible evidence, economic neutrality and the separation of agent strategy from host mechanics in [the requirements](../REQUIREMENTS.md).

## What needs to change

An agent should still play when the GPU is switched off. The first missing piece is **who proposes the next few minutes of work**. In [QuestBaseline._run](../src/wowswarm/evaluation/quest_baseline.py), the runtime already handles some urgent actions and restart checks locally. Ordinary decisions still flow through `_decide`. [OutcomeModel](../src/wowswarm/runtime/prediction.py) can score a proposed move. It cannot invent a missing alternative or explain an unfamiliar quest.

Two results guide the design.

* In [paired exploration](general-learning-results.md), experience changed five decisions across five fixtures. It did not establish a quest completion benefit. A better estimate of travel time alone gives no assurance the destination is useful.
* In [Frost trials](rotation-trials/frost/evolution/README.md), a selected local controller completed six fights at 30 of 32 held-out sites, against 15 for unselected variants and three for the original. A human designed the search space. The winner already existed in the first population. This supports comparing alternatives and retaining winners. It leaves open whether agents can discover good alternatives themselves.

## One private loop per character

```mermaid
flowchart TD
    A[Headless client] -->|observations and events| B[Private facts and pending work]
    B -->|state or task changed| C[Propose feasible next tasks]
    C -->|candidate plans| D[Compare expected outcomes on CPU]
    D -->|selected task| E[Local skills and reactions]
    E -->|game inputs| A
    E -->|completed or interrupted attempt| F[Check effects and update estimates]
    F -->|results and unresolved needs| B
    C -->|specific missing fact| G[Ask a player in game]
    G -->|reply as an unverified lead| B
    D -->|unresolved blocker| H[Bounded LLM consultation]
    H -->|proposed explanation or experiment| B
```

**Start with a narrow, measurable goal.** Use normal adventuring toward level 20 as the first agent policy. Give the policy a measurable preference for sustained XP gain over active play time, including downtime and corpse runs. Evaluate quest completion separately so endless grinding cannot pass as quest competence. For a different goal, replace the agent's preference and progress measure. Free-form goal interpretation may need a one-time consultation.

1. **Propose work locally.** An editable starter policy enumerates opportunities from observed markers, dialogs, current objectives, remembered leads, equipment, threats, services and reachable unexplored areas. A bounded search chains declared skill effects to unmet prerequisites. Include alternative work and information gathering. Bind each step to an actual target or an explicit unknown. A marker can justify investigating its vicinity without revealing an unseen NPC. Keep quest-specific interpretations out of the host.
2. **Compare short plans.** Start with at most eight proposals and three steps per proposal. Reuse the private similarity estimator for measured effects, elapsed time, resource changes and risk. Also record one example per completed or interrupted task, including its total time, later progress and recovery cost. Use the same estimator with a separate task key. Avoid estimating the value of a long task by multiplying unreliable single-step probabilities. Prefer direct evidence from similar whole tasks where available. Record which alternatives were missing, untried or uncertain.
3. **Act and revise.** Keep the selected task across steps. Reconsider it when its premise changes, an expected effect fails, a better opportunity appears or a local reaction interrupts it. Existing [plans](../src/wowswarm/runtime/plans.py) and [scheduler](../src/wowswarm/runtime/scheduler.py) handle restart and interruption. Check the live snapshot before retrying an unknown outcome. Combat, movement and recovery never wait on another player or inference.
4. **Learn from receipts.** Use [skill effects](../src/wowswarm/runtime/skill_effects.py) to bind evidence to the executed target. A completed walk, finding the intended object and obtaining a reward are three different outcomes. Keep interrupted or unobserved endings distinct from failures. Attribute a death and recovery time once at task level. Measure a retreat by escaping and subsequent recovery, while retaining the cost of the original commitment.
5. **Explore deliberately.** Sample a plausible alternative when uncertainty could change the choice and the downside is tolerable under the agent's policy. Log the alternatives and selection probabilities. Cold agents need useful starter proposals and a frozen prior from disposable trials. Exclude locations, quest solutions, names and live-agent experience from that prior. Learn privately thereafter. Keep direct discoveries in durable memory even when the estimator forgets old examples.

The host validates mechanical legality, schedules work and records observations. The goal preferences, proposals, exploration policy and choice of intervention live in versioned agent policies. The starter must be inspectable and replaceable. A missing prerequisite and a skill that cannot execute a valid plan are different problems.

## Asking and teaching

Represent an unknown as a question with a subject, missing relation, context, previous attempts, expiration and possible test. Keep one outstanding question per unresolved need. Compare asking, investigating and switching tasks on expected time saved and risk. Ask where an answer would actually change the next decision. Don't wait idly for replies.

* Have the local LLM write the question and read the actual conversation before writing a reply. Use nearby `/say`, private whispers or in-game mail to a known contact. Respect language, mailbox access, postage and delivery. No global lookup, hidden payloads, shared embeddings or model updates.
* Answer from personal evidence. Identify the place, approximate time or direction and uncertainty. An agent can volunteer relevant evidence when it hears a matching question. Suppress duplicates, limit unsolicited speech and avoid propagating hearsay as independent confirmation.
* Store a reply with speaker, channel, original message and claim. A claim can propose an investigation. It cannot make a hidden target visible, authorize an action, install code or become an observed fact. Track usefulness by topic and source. A missing wandering NPC on one visit is weak counterevidence.
* Learn when to ask using attempted questions, relevant replies, cost, verified discoveries and time saved in paired tests. Give teaching a small explicit cooperation budget. Pure personal XP maximization can otherwise make answering irrational. Measure organic encounters separately from controlled rendezvous.

Example exchange, assuming the speaker really observed the service

> Does anyone here repair armor?
>
> I repaired mine at the smith inside the building across from the inn.

The listener may know the inn, ask which town, or investigate the building. Seeing a repair service confirms the lead. A successful repair requires an independent durability change. If funds are short, locating the smith still counts as a discovery.

### Asking another player about a persistent problem

With `WOWSWARM_SOCIAL_MODEL` enabled, the [mailbox](../src/wowswarm/evaluation/local_social.py)
can turn a [persistent stall](../src/wowswarm/runtime/blockers.py) into a
whisper. The player can have an empty quest log. The ledger retains current
obstacles, repeated actions and recent outcomes even if a private consultation
has already acknowledged the episode. The model writes a question based on
that evidence. A remembered player can be contacted out of sight. Both players
keep playing during generation and delivery.

The [helper](../src/wowswarm/evaluation/peer_help.py) reads the question,
personal sightings and a sample of actions with verified effects from its
own recent gameplay. The sample takes one representative success per skill
from the last 8 MiB of the private decision log, ranked by term overlap and
recency. Evidence stays local. Only the natural language message travels
through the realm. A reply must cite a record internally or abstain. An
in-range citation does not prove every claim in the reply. For directions,
the cited sighting must supply the name and coordinates in the message.
Only the verified loot path can affirm an item source. A kill alone
does not establish that the creature drops the item.

The listener interprets the reply against its current choices. An option
must still match the exact locally proposed action before dispatch. A
suggested route goes through the usual movement and skill checks. An
identified problem must still be present, and general stall advice expires
on progress or map change. The private adviser gives peer requests up to
three minutes before investigating in parallel. The normal mailbox budget
applies, with at most one general request per five minutes and one pending
at a time.

Use `blocker_question`, `blocker_answer` and `blocker_tip` to reconstruct
the conversation. Join the tip to `advice_selected` and `advice_result`
using the listener and incoming message sequence within that session.
Compare the action and arguments with `without_proposal`. A change proves
influence. Verify effects separately. Walking in a suggested direction
demonstrates movement, while solving the original problem requires its own
evidence.

### Quest items and directions

Sustained local play enables [item advice](../src/wowswarm/evaluation/local_social.py)
when `WOWSWARM_SOCIAL_MODEL` names a local Ollama model. Leave both this and
`WOWSWARM_CONSULT_MODEL` unset for CPU-only runs. The local planner never
waits for a reply.

1. For an unmet item counter, check the character's own verified sources,
   current leads and outstanding questions. Consider recent player sightings
   in private social memory. Prefer someone whose advice proved useful, then
   the same zone and more recent encounters. Ask via `/say` when there are
   nearby listeners and no proven helper. Otherwise whisper one remembered
   player. An offline response temporarily removes that contact from consideration.
   The agent does not assume delivery or automatically spend postage.
2. An independent model call writes the question. Recheck the item and the
   intended audience after inference. Chat travels through the game server.
   A recipient with firsthand loot evidence can answer privately even if
   the players have since moved apart. Its model reads the question and its
   own matching evidence. There is no template fallback.
3. A separate call interprets the actual reply. Match the sender GUID and
   item to the original question. Advice is tentative. A tip can supply a candidate
   for a fight or up to six search probes. Interrupted probes do not count.
   A matching loot window plus a personal inventory gain confirms the source
   and credits the speaker. Seeing or hearing a claim never qualifies the
   listener to teach it.
4. Each character saves its pending conversations, queued jobs, lead expiry
   and contact history alongside its own loot records. Waiting jobs and
   questions each expire after 45 minutes. A late reply to a resolved need
   stays in conversation history and cannot create work for a finished quest.
   The protocol has no server-side offline inbox. It can restore a message
   that the client already received, even if inference was interrupted.

A player can also [ask for directions](../src/wowswarm/evaluation/quest_directions.py).
Each unfinished kill, interaction or collection counter has its own question.
For items, ask about a source first. A known source or a tip that six search
probes failed to locate can become the subject of a location question.
When counters provide no target, use the objective text and quest title.
This includes deliveries, turn-ins, exploration and item use. The model
writes the entire question and reply. The helper can use its own recorded
positions for creatures, NPCs, objects and visited areas. An inaccurate
answer can go out over chat.

The listener uses one [interpretation schema](../src/wowswarm/evaluation/social_actions.py)
for item questions, quest directions and general blockers. A reply can propose
a local option, up to three ordered skill calls, or a named waypoint.
Signed XYZ must appear in the reply. When a local reply omits the map number,
the listener uses the map recorded when asking. An explicit different map
cannot be treated as local. The listener asks the model to seek clarification
when the destination is ambiguous.

A waypoint proposes `explore_for` and competes in local scoring with a
bounded information value that falls with unsuccessful probes. The planner
still declines a negative best score. A selected trip can span more than
six legs. A new closest approach by more than five yards preserves the
probe budget. Six unsuccessful probes or expiry retire the lead. Personal
sightings and minimap markers take priority.
The local navigator still checks routes. Reaching the point without seeing
the target retires the lead. Seeing the target within 45 yards of the tip
credits the speaker. A bearing alone can guide a search, but a later sighting
does not prove the accuracy of that bearing.

The planner considers one step at a time for a current quest or blocker
on the same map. It checks exploration arguments and resolves other suggestions
against a unique available action. A whisper cannot issue commands directly.
The planner logs what it would have picked without the proposal. A verified
effect is required to advance, with six attempts across the proposed steps.
Quest credit and loot require separate evidence. The listener never copies
a tip into its own sightings.

All three call sites (chat, consultation and translation) use the same
32,768-token context size to keep the same Ollama runner resident.
The model still receives only the evidence assembled for that request.
For general questions the responder searches its own observed locations,
partial matches and nearby service providers, including their observed
roles. It also scans up to 256 MiB of its own latest decision log off the
game loop for distinct verified outcomes, retaining multiple targets for
the same action. The numbered evidence list uses a 22,000-byte serialized
budget and only includes whole records. A location record can support
directions. Claims about personal actions need an action with a verified
effect. Checking the evidence type does not prove every claim in free text.

The mailbox holds at most 24 jobs and submits one at a time. Each character
can ask a new question every two minutes and spend up to six social model
calls per rolling five minutes across questions, answers, interpretations
and retries. The budget persists through reconnects. The mailbox waits for
budget before joining the GPU queue, and a question cooldown permits replies.

In a shared event loop, social requests use the background admission queue
with aging. In the process-per-character fleet a single [inference
broker](../src/wowswarm/inference/broker.py) owns the Ollama connection.
All workers for one GPU must use the same private admission directory. The
first caller starts the broker on demand over a local Unix socket. It exits
after five idle minutes. Requests made outside the fleet bypass its rotation.

Each character GUID has one FIFO for both social and blocker calls. After
one turn, the character moves behind all other waiting characters. Retries,
tool follow-ups and translations each need a new turn. The worker can
withdraw an obsolete request at admission before sending any prompt.
Disconnecting cancels queued or in-flight work. A broker outage fails the
call and the next request can start a new broker. CPU gameplay continues.
A slow turn still delays peers, with a 155-second limit after admission.
Round-robin balances turns. Generation times can vary substantially.

The broker publishes the current call to the OBS overlay when enabled.
Its bounded `.social-admission/turns.jsonl` log records the character GUID,
lane, job ID, queue, grant, dispatch, completion or withdrawal and timing.
It omits prompts and responses. Count completed calls by GUID and compare
grant waits with the character's `social_admitted` and
`consultation_admitted` events. The `social_request` wait also includes
mailbox delays, cooldowns and restarts.

The [live tests](../tests/server/test_local_social.py) use disposable
characters and normal quest acceptance and loot. The first exercises
public chat, whisper privacy and confirmation in inventory. The second
stages an in-person meeting, reconnects the players in separate areas,
reserves the inference slot for 185 seconds after the question and compares
the next live plan with a copy of the same planner without the lead.
It tracks the learner through combat and matches the claimed kill to the
loot window by creature GUID. The test also checks that the learner
confirmed the tip from personal loot and that the server saved the item.
The third test, `test_quest_directions`, stages a witness near the recipient
of Coldridge Valley Mail Delivery. The other player accepts normally and must
ask, receive a whisper, act on it, independently see the recipient and
receive the server reward. The default case tests a shared point. A second
case requests words alone and checks that the planner changes its chosen
action and moves along the suggested bearing. Both use normal model latency.
For the private viewer, set `WOWSWARM_SOCIAL_WATCH=1` to attach and
`WOWSWARM_SOCIAL_OVERLAY=1` to show the exchange.

```sh
WOWSWARM_SOCIAL_MODEL=qwen3.8:27b WOWSWARM_REQUIRE_SERVER=1 \
  uv run pytest -n 0 -s --long-scenarios tests/server/test_local_social.py
```

## LLM as a limited consultant

Escalate when the agent can name a consequential gap that its local alternatives and available social evidence have failed to resolve. Examples include a quest with no plausible source for a required item, repeated contradictory observations, or the lack of any usable skill. Use a signature of the unmet effect, relevant context and failed assumptions. Changes to facing or elapsed time alone do not create a new question. Ordinary skill completions, routine deaths and chat messages do not automatically request inference.

Send the relevant text, evidence, alternatives tried, uncertainties and available skills. Request one testable hypothesis, a reusable plan fragment or a proposed skill revision. Require a predicted observable change and a way to disprove it. Validate against current state on return. Trial revisions in the existing sandbox and keep the earlier revision until a measured comparison supports replacement. A suggestion that merely restates a failed action provides no new evidence. A successful consultation should reduce future demand for that kind of help.

## Capacity and evaluation

Begin with one shared inference worker and a fair queue. Charge every call, retry, inspection round and authoring job to the same GPU budget. Try **one consultation per agent-hour on average**, with unused capacity pooled and at most one outstanding request per agent. At 40 agents and 45 seconds of GPU service per consultation this consumes 1,800 seconds per hour. At 120 seconds it would demand 4,800. Cap the admitted rate at the lesser of 40 per hour and 1,800 divided by measured mean service seconds. Reserve extra room for variance. Expire stale requests and measure p95 wait, queue age and unmet demand. A simultaneous wave of 40 requests would still take 30 minutes at 45 seconds each. Every agent needs productive fallback work or safe rest.

Use asynchronous game I/O, bounded CPU workers, private stores and shared read-only static assets. Score alternatives at decision boundaries. Keep urgent reactions independent of slower ranking. Stagger maintenance and bound concurrent navmesh work. Measure CPU, memory, swap activity, navmesh queue, heartbeat gaps and event-to-reaction p95 at 5, 10, 20 and 40 clients with inference disabled first. The earlier 32-client combat trials did not measure full adventuring load.

| Test | What would convince us |
|---|---|
| Local control | With the LLM off, a fresh agent discovers, accepts, progresses and rewards a starter quest, survives interruption and resumes after restart. Record the first missing proposal for each failure. |
| Learning | On held-out tasks compare frozen, fresh-learning and restarted experienced agents under the same starter policy. Track changed decisions, server-confirmed rewards, XP/hour, deaths and time lost. |
| Advice | Randomize whether a nearby peer has personally discovered the resource. Compare with an uninformed peer and silence. Log question, delivery, answer, changed choice and independent verification. |
| LLM value | Compare local-only, social-only, consultant-only and both on matched cohorts. Reintroduce equivalent blockers with inference disabled after restart. Count repeated requests and unaided resolutions. |
| Sustained operation | Run 40 agents across compatible starting areas. Compare the median and bottom quartile in hours 2–6 against hour 1 and the frozen control. Report stalls, survival, interactions, CPU and GPU seconds per agent-hour. |

Use the evaluator alone for server verification. Randomize by group when characters can exchange advice. Count all agents, including dead, disconnected and stalled ones. Keep all test value on disposable characters and verify cleanup. The first implementation should instrument the alternatives at the existing decision boundary, then prove one ordinary quest loop and one socially resolved blocker before broadening the task library.

## First local milestone

The [bounded planner](../src/wowswarm/runtime/task_planner.py) works backward from unsatisfied facts to skill effects. A search considers up to 96 queue entries, three steps per plan and reports up to eight first moves. The [starter quest policy](../src/wowswarm/evaluation/local_tasks.py) supplies candidate bindings and prerequisites. Each goal and step has unit weight. The agent's private outcome model adjusts the rank of executable first moves. Each dispatch still uses the ordinary work plan, skill revision, action validation, survival reactions and receipt tracking.

A minimap marker can support an approach followed by a conversation. Only the first step executes. Losing sight, arriving without seeing a marker or receiving an unexpected menu all cause a fresh decision. Only an observed dialogue can supply an acceptance or reward action. The CPU exploration skill retains its historical name `map_search` and runs without a vision backend.

Local play requires the CPU environment and calibrated checkpoint described in [the ranker experiment](quest-ranker.md). Run a disposable character using the normal server configuration and `WOWSWARM_EVAL_PASSWORD`. Use a new state directory for each fresh character.

```sh
python -m wowswarm.evaluation.quest_baseline --local \
    --account "$ACCOUNT" --character "$CHARACTER" --state-dir "$STATE_DIR"
```

The default stopping condition is one confirmed reward. The local policy takes no free-form goal or hint. The report distinguishes local decisions from model calls. Each `local_plan` record in `decisions.jsonl` lists the ranked alternatives, score, intended effect and proposed sequence. Its elapsed time covers search observation and plan comparison. MiniLM scoring happens before that timer. The historical timings below predate the ranker.

The [live test](../tests/server/test_local_tasks.py) creates ordinary level 1 warriors on disposable accounts. It fails on attempted planner inference and checks the discovery event, acceptance, reward packet and server-side reward flag plus XP gain. It supplies no NPC, quest identifier, bearing, destination or route.

```sh
WOWSWARM_REQUIRE_SERVER=1 python -m pytest -n0 --long-scenarios -s tests/server/test_local_tasks.py
```

The first three-zone pass with objective leads enabled produced the following results.

| Start | Quest selected in game | Local decisions | Elapsed | Server XP gain |
|---|---|---:|---:|---:|
| Human | A Threat Within | 7 | 12.43 s | 40 |
| Undead | Rude Awakening | 10 | 63.21 s | 40 |
| Orc | Your Place In The World | 5 | 18.03 s | 40 |

All three finished with zero deaths and zero inference calls. The human lost sight after approaching, searched again and recovered. The undead agent searched three times using a name from the objective before the minimap supplied a lead. The orc found the next recipient in sight.

These are introductory conversations. They establish a first reward with hand-written, quest-independent priorities. They leave kill and collection quests, long-range navigation, peer advice and benefits from retained experience unproven on the live server.

A repeat with fresh accounts on the final code confirmed all three rewards again. The human, undead and orc took 12.42, 55.00 and 18.04 seconds respectively. Each gained 40 XP with zero deaths, invalid actions or model calls. The median time inside the local planning function was 1.70 ms across 21 decisions, with a maximum of 2.63 ms. This was a sequential test with cold private histories.

## Sustained local play

Add `--target-level 10 --max-decisions 100000` to the local command to keep planning after rewards. The level is a stopping condition. The [adventuring policy](../src/wowswarm/evaluation/local_adventuring.py) generates opportunities from observed quest needs, minimap markers, dialogue, remembered contacts, reachable targets, equipment, supplies and services. Private estimates of action outcomes influence the ranking. A decrease in the outstanding item count while looting that specific corpse can establish a source for that agent. Peer advice and automatic consultation are optional. See [investigating a sustained stall](#investigating-a-sustained-stall).

The `local_progress` records alongside `local_plan` and `step` show remaining requirements, unmet prerequisites, failed actions and time since a change in level, XP, active quests or objective counters. A repeated cycle is six or more decisions with at most three distinct actions in the last twelve since progress. A 90-second stall or two observed deaths in five minutes also gets flagged. These are diagnostics. An uninterrupted search can cover useful new ground while raising a stall flag. Conversely, a character grinding unrelated creatures can earn frequent XP while making no quest progress.

### Reproducing the hour

Run the [fleet test](../tests/server/test_local_fleet.py) separately. By default it starts two fresh characters in each of five starting areas, verifies their initial state, then releases all ten together. Each local agent has its own Python interpreter and event loop. The parent coordinates startup, measurement and disposal. No quest or destination is supplied. All accounts are disposable. It checks saved level, XP and rewarded quests every five minutes and once after stopping. Save the printed trial directory before pytest rotates its temporary files.

```sh
WOWSWARM_REQUIRE_SERVER=1 WOWSWARM_LOCAL_FLEET_SECONDS=3600 WOWSWARM_PHASE2_AUDIT=1 \
  python -m pytest -q -s -n0 --long-scenarios tests/server/test_local_fleet.py
python scripts/summarize-local-fleet.py "$TRIAL_DIRECTORY"
```

The report combines server checkpoints, ten-second player observations and the private decision journals. The longest progress gap includes time spent inside skills. Kill XP is matched by target GUID through one second after a planned fight ends. A completed fight can mean that another player defeated the target. Local defensive reactions can earn XP outside planned fights.

### Process scaling benchmark

Run one cohort at a time on Linux. These commands use the configured server
and create disposable level 1 characters. Enable the existing R28 teardown
audit. Keep the server's movement checks enabled. Each worker verifies that
it has an empty quest log before the parent sets a common monotonic start.
The local planner runs with no inference backend. Every worker must record a
local plan, and any model call fails the test.

```sh
for size in 10 20 40 80
do
  WOWSWARM_LOCAL_FLEET_SIZE="$size" WOWSWARM_LOCAL_FLEET_SECONDS=180 \
    WOWSWARM_REQUIRE_SERVER=1 WOWSWARM_PHASE2_AUDIT=1 \
    python -m pytest -q -s -n0 --long-scenarios tests/server/test_local_fleet.py
done
```

For each printed trial directory run the command below. The optional log
argument reads the UTC server log for these GUIDs and names through disconnect.
A missing log leaves server warning counts unreported. The fixture separately
checks account-specific verdicts, including during teardown.

```sh
python scripts/summarize-local-fleet.py "$TRIAL_DIRECTORY" \
  --server-log "$WOWSWARM_DATA_DIR/mangosd/logs/Anticheat.log"
```

* CPU is summed worker process time divided by the common gameplay duration.
  It includes local planning and agent telemetry. The parent, game server,
  navigation, viewer, database and dashboard run separately. The p95 uses
  ten-second intervals.
* Memory samples taken every two seconds sum the workers' resident sets (RSS)
  and proportional resident sets (PSS). PSS apportions shared pages among
  processes. Peaks are the largest simultaneous totals observed for each metric.
* Each worker measures elapsed time at the transport write using a monotonic
  clock. A heartbeat interval runs from the preceding moving update to an
  actual heartbeat. Turns reset the clock. Stops end it. Lateness is the
  excess above 500 ms, floored at zero. A second distribution includes turns
  and stops. The report also counts gaps exceeding 1,000 ms in the client
  timestamps on the wire. These samples measure send timing only. A server
  warning can group multiple late packets.
* Older single-process reports retain their original process CPU and high-water
  RSS measurements. They have no per-write timing records.

### One-hour live run on 2026-12-27

This earlier trial ran all ten agents on one event loop. All ten characters started at level 1 with zero XP. At ten minutes the server
showed 20 rewarded quests across the cohort. At thirty minutes it showed 39
and at sixty minutes it showed 50. Seven reached level 4 and three reached
level 3. None reached level 10. There were 4,001 local plans, zero invalid
actions and zero LLM calls. The table reports saved XP within each level,
client-recorded deaths and the longest gap between observed progress events.

| Character | Build | Level | XP | Rewards | Deaths | Longest gap (m:ss) |
|---|---|---:|---:|---:|---:|---:|
| Nelonesi | human warrior | 4 | 558 | 6 | 3 | 12:13 |
| Fevukara | dwarf hunter | 4 | 1142 | 7 | 0 | 3:48 |
| Vudazovu | night elf druid | 3 | 686 | 2 | 12 | 27:20 |
| Sifeteka | orc shaman | 4 | 947 | 6 | 2 | 18:12 |
| Lominesi | undead mage | 4 | 1285 | 5 | 2 | 8:17 |
| Daragozo | human warrior | 3 | 444 | 3 | 17 | 38:23 |
| Silogosi | dwarf hunter | 4 | 1286 | 7 | 0 | 13:40 |
| Dasizovu | night elf druid | 3 | 532 | 3 | 0 | 23:39 |
| Raloraka | orc shaman | 4 | 870 | 6 | 1 | 6:15 |
| Nezorago | undead mage | 4 | 1239 | 5 | 11 | 8:33 |

Ten clients appeared in all 360 samples. They used 2,907 CPU seconds,
averaging 0.81 cores with a p95 of 0.99 and peak RSS of 482 MiB. The gameplay
assertions passed and cleanup removed all ten characters. The server test
failed its teardown check with 127 skipped-heartbeat log entries during play.
A shared event loop near one core needs further investigation before scaling.
This was one cohort without a control arm.

* Daragozo spent the last 38 minutes without progress on Skirmish at Echo
  Ridge. Contact interrupted movement 92 times during that gap. Vudazovu
  lost 27 minutes to repeated search and movement interruptions. Those two
  and Nezorago accounted for 40 of the 48 deaths.
* Silogosi made 236 scout attempts during a 13-minute gap with no confirmed
  source for The Stolen Journal. Even 102 arrivals failed to establish one.
* Dasizovu approached Mardant Strongoak's marker 76 times without visual
  contact. At one sampled position the recipient was 8.2 yards away horizontally
  and 54.5 yards above the player. This run predates the marker elevation fix.
* Of 342 planned fights that returned done, 332 had matching kill XP. Eight
  of the ten without XP showed another player's claim. For example, Nelonesi
  and Daragozo fought the same Kobold Vermin. Only Nelonesi got kill XP.
  A target can acquire another player's tag during the approach.

The follow-up [elevation test](../tests/server/test_minimap_elevation.py)
started a disposable druid at the recorded position with Verdant Sigil in
the log. The local planner received a marker 10 yards south and 55 yards
above it. With a fresh sight check on arrival, one `goto` reached visual
contact within four yards of Mardant Strongoak in about 61 seconds. This
checks reaching the recipient only. The test supplies no quest item and
makes no reward claim.

### Process scaling results on 2026-12-27

One 180-second run per size on the same live realm with a 32-logical-CPU
host. Each cohort started fresh and split evenly across five starter areas.
All workers started within 2 ms of the scheduled time, remained connected
and recorded both plans and heartbeats. Server checks and temporary account
cleanup passed for all four cohorts. There were zero LLM calls.

| Agents | Heartbeats | Interval p50 / p95 / p99 (ms) | Longest gap (ms) | Movement warnings | CPU cores mean / p95 | Peak PSS / RSS (GiB) |
|---:|---:|---:|---:|---:|---:|---:|
| 10 | 1,264 | 501.0 / 505.9 / 511.3 | 558.0 | 0 | 0.65 / 0.80 | 1.32 / 1.52 |
| 20 | 2,947 | 501.0 / 506.0 / 511.8 | 562.8 | 0 | 1.45 / 1.80 | 2.62 / 3.04 |
| 40 | 7,226 | 501.0 / 506.8 / 514.9 | 589.8 | 0 | 3.52 / 4.14 | 5.33 / 6.19 |
| 80 | 17,201 | 501.4 / 512.1 / 537.9 | 673.9 | 0 | 10.95 / 13.79 | 11.06 / 12.80 |

The longest gap includes turns and stops. No client timestamp gap exceeded
one second while moving. At 80 agents the slowest individual's p95 was 532.8 ms.
CPU p95 is the largest of the 18 ten-second windows under nearest-rank
percentiles. CPU cost per agent increased from 6.5% to 13.7% of one core.

| Agents | Journal entries per agent | Other player movements per agent | Kill XP events per agent | Total server rewards |
|---:|---:|---:|---:|---:|
| 10 | 2,142 | 117 | 6.00 | 8 |
| 20 | 2,614 | 362 | 5.00 | 16 |
| 40 | 3,785 | 999 | 4.05 | 32 |
| 80 | 6,965 | 2,630 | 2.48 | 67 |

Other player movements count observed `entity_moved` events for other player
GUIDs. The rise in nearby activity and decline in kill XP events show how
crowding changed the work. These observations cannot isolate the CPU cost
of any particular subsystem. Short runs also cannot establish hour-long
stability. The earlier shared-loop trial had no movement warnings for the
first twenty minutes.

### How the local planner finds alternatives

During ordinary sustained play the planner reads the registered starter and
authored skills on each decision. A new skill can enter the shortlist when it
declares a measurable effect and its required inputs can be bound. Finite
choices, defaults and observed selectors work directly. An arbitrary string
such as a search phrase still needs a source. Quest bindings, transactions,
recovery and reachable compass moves keep their specific sources of evidence.
For example, a vendor and an item both appearing in memory cannot establish a
current offer for that item.

[Proposals](../src/wowswarm/evaluation/local_proposals.py) uses the character's
private outcome estimates and a diminishing allowance for uncertainty. It
shortlists up to eight skill names and four calls per name from rotating
pages. These bounds apply to catalog proposals. Existing task plans and
adviser calls also compete in the final ranking. A proposal never counts as
a training example. Dispatched skills record an argument fingerprint so
outcomes with different arguments can share evidence at reduced weight.
The final score still includes route exposure and can decline discretionary
work when every alternative scores below zero.

In the decision log, compare `local_progress.proposals.skills` with
`local_plan.options` and the dispatched `step`. The first is a shortlist,
the second is the final ranking, and only the last records execution.

Run [replay-local-proposals.py](../scripts/replay-local-proposals.py) with
the local MiniLM environment, client data and navigation service available.
Pass one or more character directories from the experiment as arguments.

```sh
PYTHONPATH=src python scripts/replay-local-proposals.py "$run"/[A-Z]*/
```

This read-only replay samples the latest alive, out-of-combat skill opening
and the latest such opening within reach of a road if different. It uses the
dispatch ID to seed the rotating page. It reconstructs the road view at the
recorded position, filters travel evidence by timestamp and only loads
training examples before the delayed outcome cutoff. Retired examples,
exact dialog state, transient advice and some nearby unit observations can
be missing. This measures candidate coverage and choices on reconstructed
states. A replay cannot verify that the agent arrived or gained XP.

### Investigating a sustained stall

The local planner writes raw diagnostics on every decision. Its per-character
[ledger](../src/wowswarm/runtime/blockers.py) groups unmet prerequisites by
reason, quest and subject within a goal. It retains the latest evidence and
emits one `local_stall` on crossing 90 seconds without XP or quest progress.
This is a trigger for review. Exploration, gear changes or other useful work
can occur while that counter runs. A new progress state closes the episode.

Replaying the ten-character hour gave 9,728 diagnostic flags. Of these,
5,337 quest prerequisite reports covered 98 distinct questions. Only 27 of
those questions occurred during a sustained stall. The ledger found 47
stall episodes across all causes. Several questions can coexist in one
episode and a question can recur across episodes.

### Automatic consultation

The [automatic runner](../src/wowswarm/evaluation/local_consultation.py)
uses `WOWSWARM_CONSULT_MODEL`, defaulting to `WOWSWARM_SOCIAL_MODEL`.
Set the former to an empty string to run social inference alone. Set only
the former for consultation alone. The CPU planner continues choosing
skills while a request waits or runs.

* The ledger ranks the current issues. A fresh peer question or proposed
  plan for that quest gets up to three minutes before escalation. The
  runner checks the same pending episode again at each decision.
* Each agent can have one outstanding investigation. A usable plan sets
  a randomized 12–18 minute cooldown for new cases. A failure, an empty
  proposal or cancellation after admission instead schedules another
  opportunity in 2–5 minutes. Consecutive failures in the same episode
  double this window up to 8–20 minutes. The deadline and failure count
  persist across reconnects. A cancelled wait before admission costs no
  budget. Existing plans and their bounded follow-ups keep their own
  lifetime. The agent checks relevance again before retrying. A case expires after
  15 minutes including queuing. After the cooldown a continuing stall can
  be reconsidered if the agent took more steps. The next review sees the
  previous proposal and last measured trial. Each model call rejoins the rotation. Model time
  across turns is bounded to 180 seconds per consultation. Two follow-ups
  are available within the same case, only for the same unresolved question
  with fresh evidence. A follow-up does not extend the case deadline.
* The adviser and action translator see current bag space independently of the
  three highest-ranked issues. Zero means full and null means unrecorded.
  The adviser sees carried items, vendor forecasts and the best declined plan,
  if any. A declined plan was never dispatched. The brief prioritizes the
  requested quest and includes remaining counters, up to 2,048 characters of
  objective text and 4,096 of description per quest. Longer records can be read
  with the quest tool.
* The model can make five reads against a frozen view of its own recent
  gameplay, full observed quest text, manual and skill contracts. At least
  one read must return gameplay evidence. A reasoning turn has a 2,048
  token generation budget. Truncation, excess tool calls and backend failures
  share one retry. With usable evidence, the retry requests a final answer
  without tools or extended reasoning. A final structured call translates
  the report into up to three concrete actions, or an empty list. The
  original blocker is retained separately. Each proposed step is eligible
  for one attempt. The next step requires verified effects from the previous
  step and fresh validation against the client's current observations.
  A partial path, failure or interruption ends the sequence. The local
  planner can choose its next action independently. An unresolved question
  can receive a new recommendation through a bounded follow-up.
* The agent saves the advice, cursor, measurements and cooldown in
  `consultation.json`. A change of map, dropping the quest or resolving
  the blocker retires the proposal. Active quest questions survive
  incidental XP. A sequence also stops after 950 yards of displacement
  or four decisions without selection. A follow-up receives the last
  proposal and its measured outcomes. After the last review, local play
  continues without more GPU work until the cooldown expires.
* Compare `consultation_selected.without_proposal` with the selected inputs
  and the `step` that followed it. A matching `consultation_result` shows
  the observed effects. Movement alone cannot establish quest completion.
  The per-character audit also records queuing, each admission, the model's
  advice, cancellations and failures. Proposals are temporary and do not
  replace skills or train a shared policy.

Run the disposable live check with a local Ollama server. It uses the
local search policy to reproduce a known stall on Report to Goldshire,
holds a competing social ticket through the first 18 seconds of the wait,
then compares actions and checks server-saved movement, the Goldshire
subzone, the server completion event, persisted reward and XP. The test supplies
the giver and prerequisite for setup. The model gets no destination
coordinates or prescribed route. Set `WOWSWARM_CONSULT_FAST=1` for a
shorter diagnostic run with a 10-second stall threshold and no artificial
queue delay. The model, movement speed and completion checks stay the same.

```sh
WOWSWARM_REQUIRE_SERVER=1 WOWSWARM_SOCIAL_MODEL=qwen3.8:27b \
  uv run pytest -n0 -s --long-scenarios tests/server/test_local_social.py::test_live_blocker_consultation
```

### Manual investigation

The [read-only consultant](../src/wowswarm/evaluation/consultation.py) can
also run independently.
With a fleet trial directory and an agent name, run one of the following.

```sh
python scripts/consult-blocker.py "$TRIAL" "$NAME" --live --dashboard http://127.0.0.1:8091
python scripts/consult-blocker.py "$TRIAL" "$NAME" --rank 1 --dashboard http://127.0.0.1:8091
```

The first requires a current stall reported within the last minute. The second
uses the last observation of the longest recorded stall. Use a higher rank for
shorter episodes. Both freeze the character's evidence at that observation.
Omit `--dashboard` to keep the investigation off the stream. The JSON result
includes tool pages, final advice and Ollama timings in nanoseconds.

The consultant receives a general MMORPG primer and the character's report.
It can page through actual skill attempts, local tactics, observed events,
active quest text, skill contracts and the game manual. Five reads, six model
turns and a three-minute session limit bound the work. No tool performs a
game action. The local planner does not automatically request or apply advice.

Combat events retain attacker and target GUIDs with visible names. Movement
interrupted by combat keeps the intended action arguments separate from incoming
attacks and observed attackers. For historical replays, resolve names only from
that character's sightings up to the event. An attack-start count includes both
directions. It does not measure kills, deaths, unique pulls or the cause of
every interruption.

### Reviewing an advisory diagnosis

Use `--deep` to compare an initial diagnosis with a second review of the same
frozen observations. The reviewer sees its own first answer and the pages it
read. It can make five further read-only calls to look for contradictory
evidence. The per-turn generation cap increases from 2,048 tokens to 4,096.
The first pass has a three-minute deadline and the review has six minutes.
The model, 32K context window, temperature and game evidence stay fixed.

For a replay batch, pass one stall per character. This command reproduces
the five cases from the ten-character hour.

```sh
python scripts/consult-blocker.py "$TRIAL" Nelonesi --rank 1 \
    --also Raloraka 4 --also Sifeteka 1 --also Nezorago 1 --also Vudazovu 3 \
    --deep > consultations.jsonl
```

The command processes one case at a time in input order and gives every
character a first pass before any second pass. An unsuccessful first pass
skips that character's review. Each JSON line contains the character, pass,
elapsed seconds and result. The process exits nonzero if a pass failed.
This order applies to one batch in one process. Separate invocations do not
share a queue. The manual command only reports advice. Its output never enters
the live planner.

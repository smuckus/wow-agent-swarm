# Phase 2 readiness

Reviewed against Phase 1 on `origin/main` at `d5d1aa1`. The Phase 2 runtime
can start from the existing player API and scripted scenarios. The exit gate
still needs a benchmark manifest and agreed budgets.

## What Phase 2 can reuse

| Foundation | Where to start |
| --- | --- |
| Player controls and observations | [PlayerAPI](../src/wowswarm/player.py), including detached snapshots, ordered live events, condition callbacks, and client-grounded travel knowledge |
| Live reaction examples | [Phase 1 event tests](../tests/server/test_m2_live_events.py) for attack interruption, /say, invitations, and an already visible player moving into range |
| Evaluation | [Server setup and scenario commands](server-setup.md), [disposable-account fixtures](../tests/conftest.py), and [evaluation helpers](../src/wowswarm/evaluation/support.py) |
| Model calls and reference | [OpenAI-compatible backend](../src/wowswarm/inference/backend.py), [game manual](game-manual.md), and [4090 serving measurements](inference-benchmark.md) |

Use [the event contract](events.md) for the split between client facts, derived
conditions, and controller records. Match actual Phase 1 event kinds at the
adapter, such as `chat` and `party_invite`. The event catalogue also names
future normalized kinds.

## First implementation slice

Exercise the Phase 1 combat-interrupts-travel scenario through a scheduler
while a stub planner call is pending. Use two trusted scripted skills and a
policy-supplied defense trigger. Verify on the server that travel yields, the
response runs locally, and travel can continue from the observed position.
Make the causal trace cover the triggering fact, the selected reaction,
action ownership handoff, action outcomes, and the resumed invocation.

1. Give each character one scheduler and a runtime-owned action dispatcher.
   Define who can issue actions, how ownership is revoked, and how an in-flight
   action settles on interruption. Check preconditions on a fresh snapshot
   before starting or resuming. Test competing triggers, priority, cooldowns,
   bounded queues, and event gaps. Controller records feed diagnostics and
   planner wakeups. Client facts and derived conditions feed gameplay reactions.
2. Define the invocation contract for `done`, `progress`, and
   `needs_replan`, alongside terminal reasons such as interruption, timeout,
   and error. Trace the actual skill revision, logs, server rejection reasons,
   and observed state changes. Benchmark the execution and isolation boundary
   before admitting generated skills. Measure event-to-action latency,
   interruption latency, and client progress under a slow or failed skill.
   Keep credentials, private files, and unrestricted I/O outside the skill
   interface.
3. Persist plans, revisioned skills, outcomes, and evidence. Use a durable
   journal identity with the cursor because a new client instance starts a new
   sequence. Exercise restart after a request with an unknown outcome, such
   as a quest reward or purchase. Reconcile against fresh client observations
   before attempting the action again. Keep causal traces and replay evidence
   sufficient to explain both the original decision and the recovery.
4. Add bounded planner context and coalesced wakeups once local execution
   works with stub inference. Reuse the backend and manual, and let local
   skills continue during inference outages. Measure planner and skill-author
   quality, queue latency, p50/p95 response time, GPU use, and world outcomes.
   Exercise five concurrent agent request streams separately from the
   single-agent gameplay gate.

Keep trigger thresholds, tactical choices, and quest interpretation in the
agent's policy or skills. Give skills a scoped interface to player
observations and actions. Keep GM, database, and observer access in the
evaluation process. Use disposable accounts and verify disposal of any
artificial test value under R28.

## Benchmark and requirements decisions

- **First gameplay trial.** Use the server-verified Sarkoth kill and quest
  turn-in as a candidate, with an explicit starting scenario and a process
  restart. Use the Phase 1 test as the comparator. Item use, travel, services,
  and social acceptance stay in the broader gate.
- **Full exit gate.** Freeze a manifest that maps each Phase 1 capability to
  a scripted comparator, starting state, and server assertion. Resolve
  whether the gate is one continuous run or a suite of single-agent
  scenarios. For the rendezvous case, a scripted disposable ally can provide
  the in-game counterpart while one LLM agent is under evaluation. Agree the
  allowed deaths, elapsed time, restart and recurring-failure criteria, and
  fixture allowances before scoring. Record setup, interventions, and any
  GM-assisted speed or gear used by comparator tests so the agent trial uses
  the agreed conditions.
- **Skill composition.** Main already requires direct structured child
  results in R25b. The local requirements draft also specifies passing a
  saved skill by reference and swapping its revision by input. Carry that
  acceptance case into the design review. Two parent scripts share a child
  skill and select a revised child through their inputs. A change in live
  preconditions interrupts the child. Verify that each parent can handle
  the result locally and the trace identifies the revision and outcome.

## Verification

At `d5d1aa1`, 360 unit tests and Ruff lint and format checks passed. The
three live event tests passed against the configured server using disposable
characters. They exercised /say and party invitation callbacks during local
work, combat interruption and travel resumption, and a visible player moving
into range. This review reran those focused live tests. The full Phase 1
live suite was outside this verification run.

## Current Phase 2 status

The reaction scheduler, direct child-skill composition, durable work plans,
event-driven planner wakeups, bounded planner context, shared parallel
inference, revisioned skill metrics, offline skill debugger and real-model
Sarkoth baseline now have unit and focused live coverage.

The first single-agent trial passed on 2026-12-20 with Qwen 2.5 14B. A forced
process exit after quest 790 acceptance recovered from a new client journal,
the agent completed both Sarkoth-chain rewards, and the server database
confirmed quests 790 and 804 rewarded. The trial took 155.922 seconds, caused
zero deaths, used 19 planner calls and made no invalid actions. The command and
report fields are documented in
[server setup](server-setup.md#phase-2-single-agent-baseline).

The [Phase 2 benchmark manifest](phase-2-benchmark.md) freezes the scenario
set, comparator sources and server checks, and proposes time and death
budgets. The full exit gate remains open pending budget approval, fixture
preflight and two real-planner sweeps. Fresh-versus-experienced trials are
part of the [Phase 3 exit gate](../REQUIREMENTS.md#phase-3-structured-memory-and-measured-learning).

## Run the live scripted preflight

From a checkout with the existing live-server test environment configured,
run the manifest’s comparators in order. Supply a new private directory for
each invocation.

```sh
run_dir=$(mktemp -d)
uv run --locked python -m wowswarm.evaluation.phase2 preflight --output "$run_dir/results"
```

The runner retains each test log, JUnit report and fixture journal. Its
aggregate report is written to `preflight.json`. A skipped test or a teardown
failure cannot pass a row. Pass `--isolated-realm` only on a realm where mail
and auctions cannot expose disposable funds or items to persistent accounts.
The two economic rows are blocked without an isolated realm.

The scoring command requires a complete passing preflight report for the
same code revision and manifest. It also checks for a real-planner adapter
for every row. Sarkoth and repair have adapters. The other rows still need real-planner
adapters that drive the same fixtures with the broader skill interface.

```sh
uv run --locked python -m wowswarm.evaluation.phase2 score --isolated-realm \
  --preflight-report "$run_dir/results/preflight.json" \
  --output "$run_dir/score"
```

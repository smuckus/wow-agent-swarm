# Frost mage sleep trials

## Independent confirmation

The third revision finished a six-kill series again, this time against River Crocolisks. It did not reproduce the gain in total kills. At sites A through F the changes were 0, 0, +2, −1, −1, 0. A single completion in six series is weak evidence for a survival benefit. The model still consumed all of its drinks before the first fight.

| Program | Kills | Deaths | Completions | Kills/min | Observed mana lost/kill |
|---|---:|---:|---:|---:|---:|
| Original | 25 | 6 | 0/6 | 1.40 | 1,272 |
| Third revision | 25 | 5 | 1/6 | 1.41 | 1,266 |
| Rejected second revision, exploratory | 24 | 6 | 0/6 | 1.41 | 1,315 |

The second revision's apparent five-kill gain disappeared in the additional batch. Those six runs used the same original validation controls, and always ran later. None of the validation evidence entered the dreamer. These runs use fresh rolls at familiar sites. They cannot establish transfer to unfamiliar tasks or separate memory effects from sampling variation.

## Supply API follow-up

A single extra offline review used the accepted program and the three recorded experiments. The reviewer could see named count changes, ask for the quantities around an individual action with `inspect_supplies`, and use `s.drink_count` or `s.food_count` in a draft. We did not ask it to investigate supplies. It drafted a restriction on drinking below 1,800 of 1,938 mana but never inspected supplies by tool or checked a count in code. It [submitted another combat edit](supply-review.json). This draft received replay only. It did not enter the live trial queue or affect any scores.

The reviewer claimed all five fatal fights started below 100 mana. The recorded starts were 266, 258, 48, 37 and 39. It priced Scorch at 64 mana, although the spellbook showed 100. It also read a full enemy bar as 100 absolute HP. Subsequent reviews omit the ambiguous raw target bar when the fraction is available. A separate one-pull live API check used a hand-written equivalent of the original with explicit item names and verified that one unit disappeared per successful use.

The experiment tests a narrow question. Can a reviewer improve repeated local decisions from their longer-term consequences? The fixture has no vendor access and no travel objectives. Inventory exists within each series. No skill observes how many encounters the test runner plans to start. The three scored reviews used the older supply interface.

## What ran

One agent maintained a private SQLite skill library across three sleeps. Six disposable level 40 replicas per window fought on an isolated VMaNGOS server. This used accelerated windows, with sleep at the end of each batch. The same character's inventory did not persist across windows. Each series carried all consequences through up to six consecutive pulls. See the [protocol and deviations](plan.md).

The [runtime bridge](../../../../src/wowswarm/runtime/dream_trials.py) connects the sleep supervisor to the trial library. The [Frost adapter](../../../../scripts/frost-sleep.py) waits for clean fixture teardown, runs an interactive review, unloads the reviewer, then takes the wake program from the library. Generated Python stays inert until parsed by the bounded encounter interpreter. One checked function can change per sleep. Each trial is judged across an entire batch, including interrupted and fatal fights. The dreamer chose the change and proposed an observable test. The host applied the same predeclared selection rule across all three proposals.

The reviewer saw the incumbent, its gameplay history and a cumulative journal of successful and failed changes. It could inspect past candidate histories by series and event. It never opened that optional tool during the three reviews. It explicitly referred to the first rejection during the second review. Replaying all saved requests reproduced the tool receipts and submissions without further inference. The model saw neither validation scores nor tactical coaching.

## Selection

| Active program | Changed decisions | Kills | Deaths | Timed out | Completed all six | Kills/min |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Original](../second/Frost.py.txt) | — | 23 | 5 | 1 | 0/6 | 1.44 |
| [Sleep 1](sleep-01.py.txt) | 26 | 22 | 6 | 0 | 0/6 | 1.17 |
| [Sleep 2](sleep-02.py.txt) | 6 | 28 | 6 | 0 | 0/6 | 1.30 |
| [Sleep 3](sleep-03.py.txt) | 12 | 29 | 5 | 0 | 1/6 | 1.44 |

Changes compare candidate commands with what the incumbent would have selected on those same observed states. Later consequences require separate live runs. The first two revisions rolled back, so the same original control batch applied to all three comparisons.

1. The first revision prioritized Ice Block below 40% health. At site A it launched at 416 HP and still died on fight four.
2. The second tried Ice Block below 100 mana to buy time for Evocation. At A, Evocation was already available. The server rejected six casts as stunned before one launched. The mage killed one extra enemy at five sites but died at every site. The selection rule counted the original timeout separately from a death.
3. The third reviewed preparation. It traced 537 mana falling to 232 after Ice Barrier. It reordered buffs, skipped Ice Barrier below 700 mana and Mana Shield below 300, and restricted eating. At A it started fight four with 545 mana, won fights four and five, and died on six. At E it finished six Cave Yetis with 136 HP. The library accepted the revision.

The reviewer also tried a preparation edit limiting drinking to below 400 mana during replay. It submitted another draft that still drank whenever possible. All 24 selection characters used every Moonberry Juice before the first pull. On the original first pull the three uses recovered 305, 60 and 80 mana, respectively. No resupply or travel objective was available.

## Evidence

[Aggregate scores](scores.csv) · [Series](series.csv) · [Per-pull receipts](pulls.csv) · [Trial memory](memory.json) · [Reviewer calls and submissions](reviews.json)

Counts in the water columns refer to Moonberry Juice. Mana lost sums observed downward changes, including failed fights. The measured rates use total series time and exclude review and setup. The adapter archives invalid setups and encounters with outside assistance, then retries only those fixtures.

## Running a new experiment

From the repository root, activate the project environment and load the isolated server fixture settings. Supply a directory containing the level 40 Frost profile JSON recorded by the rotation fixture. Use a new directory per experiment. Reusing a directory resumes its recorded reviews and audited series.

```bash
mkdir -p "$RUN/baseline"
cp "$PROFILE_DIR/Frost.json" "$RUN/Frost.json"
cp docs/rotation-trials/frost/second/Frost.py.txt "$RUN/baseline/Frost.candidate.txt"
export WOWSWARM_HOST=127.0.0.2 WOWSWARM_WORLD_HOST=127.0.0.2
export WOWSWARM_PHASE2_AUDIT=1 WOWSWARM_REQUIRE_SERVER=1
export WOWSWARM_ROTATION_EQUIPPED=1 WOWSWARM_ROTATION_SERIES=cycle
export WOWSWARM_ROTATION_COMBAT_SECONDS=120 WOWSWARM_ROTATION_PULLS=6
export WOWSWARM_ROTATION_ALLOW_STUNS=1
python scripts/frost-sleep.py "$RUN"
```

This requires the isolated realm's matching database, SOAP, navigation and client data settings. The reviewer uses local Ollama with Qwen3.8 27B. New runs use 16,384 output tokens throughout. The fixture supplies named quantities for its two supported items. The additional comparison of the second rejected candidate was specific to this study.

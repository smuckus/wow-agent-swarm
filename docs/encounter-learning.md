# Standing controller and encounter evidence

This is the implementation companion to the [swarm learning review](swarm-learning-review.md). The autonomous launcher enables `survival=True`. Existing experiments using `QuestBaseline` retain their controller settings unless they opt in. Reply correlation, observation fixes and trial matching also apply outside the new launcher.

The [first fleet results](encounter-learning-results.md) include the matched ten-character comparison, disposable trials and the corrections made after measurement.

## Two decisions at different speeds

```mermaid
flowchart TD
    game[Game client] -->|Observed state| planner[9B planner]
    planner -->|Milestone, action and stance| controller[Local controller]
    game -->|Live threats and health| controller
    controller -->|Dispatch or interrupt| skills[Skill scheduler]
    skills -->|Actions| game
    game -->|Events| history[Private encounter history]
    controller -->|Dispatched tactic| history
    history -->|Encounter summary| learner
    game -->|Episodes| learner[14B learner]
    learner -->|Lessons| planner
    learner -->|Revisions to trial| skills
    game -->|Terrain and observations| search[Local search]
    search -->|Reachable viewpoints| controller
    skills -->|Execution and outcomes| experience[Private transition history]
    experience -->|Observed examples| model[CPU outcome model]
    controller -->|Allowed alternatives| model
    model -->|Predictions and support| controller
    model -->|Estimates for the shortlist| planner
    learner -->|Proposed feature for shadow testing| model
```

The controller can respond while inference is queued. The starter policy
uses the character's stance and current observations. The background learner
can propose lessons and revised skills. The encounter recorder supplies
evidence to reflection and keeps the dashboard history.

## Ownership

* **Planner** chooses a milestone, observed prerequisites, evidence of progress, a fallback, stopping conditions and stance. The schema offers selectors from that character's observation. The runtime resolves their identities against the frozen request, including distinct quests with identical titles. The planner still chooses objectives and explicit targets. Its stance delegates local defense. Search and retreat delegate waypoint selection within their own scopes.
* **Intention store** records one private intention across steps, deaths and reconnects. A contradicted premise or observed stop calls for reconsideration. Missing evidence calls for investigation. Six unsuccessful pursuit attempts trigger review by default. The planner can set a different bound. A relevant receipt or observed change triggers renewal. Reaffirming the same milestone preserves the measurement history. A verified signal establishes only the chosen predicate. The model can still choose weak evidence for a broadly worded objective.
* **Standing policy** is a hand-written agent baseline. It runs during admission and inference, records observed threats along the actual movement path and rechecks while fighting. It dispatches locally through the skill scheduler. Its proximity estimate cannot guarantee aggro or line of sight. A long path alone is permitted. Emergency rules restrict which tactics are eligible. The planner chooses balanced, cautious or avoid-combat behavior. The shipped policy code and thresholds are separate from sandboxed skill revisions.
* **Encounter recorder** records approach, contact, resources, additional attackers, clearance, death, resurrection and subsequent useful work. On restart it reads a bounded history preview. The full archive remains in the character's private SQLite file.
* **Learner** can recall prior episodes, with advice marked as unverified. It normally waits for comparable failures within ten minutes before spending inference on a change. A failed trial is eligible directly. Same-name revisions can use an outcome such as sustained escape without a target argument. A trial can compare separate enemies with matching observed combat contexts while execution remains bound to the chosen GUID. A missing comparison cannot establish improvement.
* **Dashboard** shows the current intention, evidence, stance, local choices and recent encounters on the Agent page. Look at the chosen proof before interpreting a progress count. Local dispatch can occur without a new planner call. The audit correlates planner input, completion and consumption by character, run and decision ID.

## Baseline for outcome learning

The last version with weighted tactical selection and the separate combat,
escape and progress predictors is `3fb09ee`. Use that checkout to reproduce
the [transfer experiments](encounter-transfer-results.md). The launcher now defaults to `--prediction active`. Use
`--prediction off` for the starter controller, or `--prediction shadow` to log
predictions while leaving the controller and planner prompts unchanged by
the estimates. Both use the same movement, visibility and safety checks.
The old `--local-models` and `--local-exploration` switches are retired.

## Generalized outcome learning

See [paired trials and live swarm results](general-learning-results.md).

The scheduler records skill attempts, nested calls and individual actions in
each character's `transitions.sqlite`. A row starts before dispatch. Its
parent, journal window, before and after observations, revision, arguments
and intention are private. A reconnect marks abandoned rows unknown.
An interrupted approach retains its movement and first contact. A follow-up
records death or four seconds of sustained clearance. Unresolved combat
after three minutes stays censored. Follow-up is an association with a
sequence of decisions and cannot prove which action caused a death.

The model uses similarity-weighted regression for each observed output.
It compares normalized pre-action inputs within an action, retaining up to
192 recent examples per action in memory and using the 24 closest. The
restart replay loads at most 4,096 recent rows. Each label has its own
weighted mean, spread and support. A previous contact point increases
similarity for paths crossing the same spot. Missing labels contribute no
weight. A recent target sighting, a verified intention predicate, credit
and XP are separate from a skill's return status.

### Combat credit and voluntary pulls

A fight interrupted for retreat has an unknown outcome for continued fighting.
The separate `combat:commit` example in the same private model measures what
actually followed the opening, including the switch. The opening is anchored
to the first observed fight or engage attempt with contact evidence. It can
come from voluntary combat or a defense against an attacker. Only decisions
made before contact count as voluntary pull choices in the replay.

The `commitments` table links the original transition to one example through
death or the observed exit from combat, across timeouts and skill switches.
A lost session leaves an unresolved example out of training. Matching the
opening target GUID keeps unrelated XP and quest kills out of its return.
Escape still learns from the HP and other conditions at the time of retreat.

Similar examples with the same observed enemy name and relative level take
priority. For other opponents, weight each observation by similarity and
relative-level difference before bounding the pool. This keeps unrelated
encounters from using up the weight available to comparable ones. Each
history source can contribute up to one pooled observation, less as direct
support grows. For each outcome, pooled evidence fills part of the two
default observations used for smoothing. Only direct evidence adds to the
denominator. Wins and losses use the same calculation. For each
neighbor, compare the observed drop from opening HP to the lowest sampled HP
with the character's current reserve. A death when starting with fewer HP
cannot establish that the current reserve suffices. The score uses the larger
of the estimated death and depletion risks so they don't add up twice.

At dispatch the policy compares proceeding, deferring and, if injured with
prior observations of rest, resting. An uncertain tie favors the requested
action. Choosing rest returns a recommendation to the planner. There is no
automatic switch.

The local planner compares incidental encounters before choosing a first
leg. It previews up to eight distinct destinations on the navmesh and reuses
paths from bearing probes. It checks visible hostiles along each segment,
excluding the exact intended fight target. The largest predicted loss reduces
the candidate score. The forecast already accounts for sparse evidence,
so route scoring applies the full loss. The separate comparison for
voluntary pulls still favors the requested action on an uncertain tie. If all choices score
below zero after exposure, reachable exploration moves can compete too.
Search applies the same cost when comparing viewpoints. Plans without a
known first destination have no upfront route estimate.

The local plan trace includes `route_exposure` with the incidental GUIDs,
cost and path source. A `direct_estimate` uses a straight line when a preview
is missing or stale. The movement callback records exposure for diagnostics.
It no longer cancels a chosen path based on predicted contact. Actual contact
and navigation errors can still interrupt movement. After a client
`no_path` failure, a fresh failed path check from the same position rules
out repeating that exact action. A timeout leaves it eligible, as does a
newly walkable route.

The mid-fight choice compares the remaining exchange against retreat using
live rates and the escape's own estimated HP cost.

The `decisions` table records the alternatives, reference, model
proposal, selection, exploration flag and actual dispatch link. Deferring a
pull returns control to the planner without inventing a training example.
A changed selection can therefore have no associated dispatch. Check the
link before claiming the agent tried an alternative.

### One starting model, private experience

An optional frozen model trained offline on disposable trials can teach
general mechanics such as how distance and relative level affect a pull.
Exclude names, stable entity identifiers, absolute locations, route identities
and quest-specific answers from that training. Hold out entire areas and
tasks. Record the training sources and freeze the same model version for
every arm of a comparison.

Each agent learns its own corrections to the starting predictions and keeps
its examples, fitted parameters, feature statistics and discoveries private
across restarts. Never fold live agents' updates back into the common model.
Agents can pass information through `/say`, whispers and in-game mail (R4, R5, R11).
Keep a report's source and distinguish it from a firsthand observation.
Test isolation by updating one agent and checking that another agent's
prediction on the same fixed input stays unchanged.

### Retention for persistent local agents

The predictor uses the latest 192 eligible examples **per action**. The
`training` table in `transitions.sqlite` saves these private windows separately
from the verbose snapshots. Delayed results update the corresponding example.
Combat openings and individual abilities keep their own 192-example windows.
On first opening a legacy database, the agent imports the examples its previous
loader could restore. The import cannot recreate earlier evidence that loader
had already forgotten.

At startup and every 256 action completions, the agent keeps the most recent
1,024 transitions and decisions, plus rows needed by outstanding actions,
follow-ups, repeat checks, recent fight evidence and dispatch links. It drops
unreferenced gear snapshots and rolls retired counts into lifetime totals.
SQLite reuses the freed pages. The file can retain its previous peak size.

Older actions may no longer be replayable in full. The limit is a row budget,
not a byte quota. Client journals, audit logs, work plans and durable world
knowledge are separate from training and still consume disk. Use an uncapped
disposable trial for analyses that need an entire action trace.

### Delegated decisions

The planner sets an intention and can delegate a bounded choice to the
agent's local policy. Specify the permitted actions and targets, desired
evidence, constraints, stopping conditions and fallback. The policy compares
feasible alternatives on CPU, rechecks the chosen action against current
observations and runs through the existing scheduler without waiting for
inference. Record the delegation, alternatives, predictions, uncertainty,
choice and actual dispatch. Return control when the scope expires, the
premise changes or the policy needs a new objective.

For example, the planner can authorize searching a region for a named
target. The local policy can choose the next viewpoint, pause or withdraw
within that delegation. A pull interrupts the approach. Record the contact
against the approach and track the withdrawal separately, linked to the same
intention. A subsequent death is a delayed outcome of the sequence.

### Feature and outcome contract

Start with a maintained, versioned schema. Keep the original observed
evidence so new features can be evaluated by replay.

| Layer | Initial fields |
| --- | --- |
| Decision inputs | Health and resource amounts and fractions, equipment condition, usable abilities and items, relative levels, nearby threats, visibility, distances, path exposure, search coverage and recent progress |
| Candidate | Skill, revision, arguments, target features, proposed path and expected duration when available |
| Observed outcomes | Elapsed time, resource and inventory changes, displacement, discoveries, objective credit, XP, interruption, death and recovery |

Only information available at decision time may become an input. Mark
unknown values explicitly. Leave unchosen alternatives unlabeled. Keep
outcome prediction separate from how the agent values those outcomes for
its current intention. Measure long-term progress against the operator's
goal so the agent cannot improve its score by redefining success.

Allow new derived features through a versioned, bounded transformation of
the same private inputs. An agent can propose a feature for its own model.
Evaluate it on held-out decisions, then compare decisions and server results
in matched trials before adoption. Keep the previous version for rollback.

A reflector may propose a product or difference of two existing normalized
inputs. The agent runs up to three private shadow comparisons on subsequent
observations, up to 100 scored labels each. The `experiments` table records
the two squared error totals. A proposal cannot execute code, alter the
operator goal or promote itself to live use.

### Reproducing the search comparison

With the disposable server fixtures configured, point
`WOWSWARM_EXPLORATION_REPORT` at a new private directory. Select
`tests/server/test_exploration.py -k "remote and shadow"` first, then
`-k "remote and experienced"` with the same directory. The latter uses
only the corresponding previous disposable trial's examples. Character
progress and gear reset. Use `-k "remote and active"` for an active agent
starting cold. Each test reports discovery and server-confirmed reward
separately. Test completion alone does not establish success.

To evaluate a portable model, pass separate sets of disposable SQLite
files to `scripts/fit-outcomes.py --train ... --test ... --output FILE`.
Compare held-out squared error against the training mean, including the
counts and coverage for each output. Supply the frozen result with
`--foundation FILE`. Only whitelisted numerical mechanics and actions
are exported. No live history is eligible for this training path.

## Running the fleet

Use a private directory on the game host, outside the repository. The launcher creates ten ordinary persistent characters on the configured realm. It grants no gear, currency, XP or levels. Provisioning creates real accounts and retains their credentials in the private directory. Keep that directory out of source control. For disposable experiments use the temporary-account server fixtures.

```sh
umask 077
run_dir=$(mktemp -d "$HOME/.local/share/wowswarm/benchmarks/encounter-swarm.XXXXXXXX")
uv run python scripts/encounter-swarm.py provision "$run_dir"
uv run python scripts/encounter-swarm.py run "$run_dir" --tokenizer "$WOWSWARM_BENCHMARK_TOKENIZER"
```

Run from the configured checkout with the server, navigation service, inference endpoints and dashboard available. The defaults are Qwen3.5 9B at local port 11439 and Qwen3 14B at 11440. Search runs locally. Use `--hierarchical-search` to enable the [spatial hypotheses experiment](local-exploration.md#remote-search). The planner has three slots and the background queue shares one additional slot. The ten characters use the same level-20 goal in five race/class pairs. SIGTERM requests logout. Running again with the same directory resumes those characters. The three-hour window in `window.json` defines a measurement interval. The process continues until stopped.

## Measurement

Run unit tests and the browser check with `uv run pytest -q tests/unit` and `uv run --with playwright python scripts/check-dashboard-browser.py`. The focused live fixtures run on a separately configured test realm with `pytest -n0 --long-scenarios`. Run them serially to avoid interference between shared spawns.

| Fixture | Question |
|---|---|
| [Standing survival](../tests/server/test_standing_survival.py) | Does the controller respond during a 30-second planner hold? |
| [Retreat revision](../tests/server/test_retreat_revision.py) | Can the same-name revision be compared on five seconds of sustained survival after clearance? |
| [Live intention](../tests/server/test_live_intention.py) | Can the real planner correct a contradicted premise about an unaccepted quest? Requires the model endpoint and tokenizer. |

For two archived ten-agent runs, compare the same elapsed interval. For example, the command below excludes the first ten minutes in both runs.

```sh
uv run python scripts/compare-encounter-fleets.py "$reference_dir" "$run_dir" \
  --offset-minutes 10 --minutes 170 > "$run_dir/comparison.json"
```

The report pairs by race, class and roster order unless explicit pair IDs are available. Check coverage and the number of complete pairs. The report counts player zero-health transitions once per life and identifies repeats within 50 yards and 15 minutes. P95 admission, endpoint and reply-consumption delays are separate. Endpoint seconds can overlap across concurrent calls. Missing token usage is unknown. Quest reward, exploration and XP receipts can overlap and must not be added together.

A fleet comparison measures the integrated system. Elapsed time, class and models alone cannot control for different encounters, decisions or earlier progress. For transfer, require a changed decision due to saved experience and a better outcome on an eligible held-out pair. Separate introduced behavior, exploration and demonstrated improvement.

### Planning with consequences

Active agents select a measurable progress label as the milestone. Its observed path or receipt is the evidence. The planner's explanation stays separate. The agent ranks a bounded set of candidates using immediate outcomes and observed continuations of up to three outer skills or three movements. A journal change, missing sample or long gap censors a continuation. The estimates describe associations under the agent's own policy. They do not label unchosen alternatives. Tactical delegation remains local. The planner can choose other skills and targets.

A repeated-state review compares the same skill, revision and arguments against the last twelve outer requests. It checks nearby starting positions, life, health, money, inventory, worn item identities and durability, quest counters and free space. The review asks for another decision and permits a deliberate retry. Game eligibility, target identity checks and emergency response remain independent.

For the active-versus-active route experiment set `WOWSWARM_EXPLORATION_TRAINING=active` and run the active fixtures before experienced in a clean report directory. For real-planner comparisons set `WOWSWARM_ACTION_REPORT`, `WOWSWARM_BENCHMARK_TOKENIZER` and the inference settings, then run `pytest --long-scenarios tests/server/test_action_consequences.py`. Use a separate report directory per repetition. Check the verified field and the submitted estimates in each report. See [measured results](general-learning-results.md#consequence-experiment).

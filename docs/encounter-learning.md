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
    search -->|Reachable viewpoint| skills
```

The controller can respond while inference is queued. The starter policy
uses the character's stance and current observations. The background learner
can propose lessons and revised skills. The encounter recorder supplies
evidence to reflection and keeps the dashboard history.

## Ownership

* **Planner** chooses a milestone, observed prerequisites, evidence of progress, a fallback, stopping conditions and stance. The schema offers selectors from that character's observation. The runtime resolves their identities against the frozen request, including distinct quests with identical titles. The planner still chooses objectives, actions and targets.
* **Intention store** records one private intention across steps, deaths and reconnects. A contradicted premise or observed stop calls for reconsideration. Missing evidence calls for investigation. Six unsuccessful pursuit attempts trigger review by default. The planner can set a different bound. A relevant receipt or observed change triggers renewal. Reaffirming the same milestone preserves the measurement history. A verified signal establishes only the chosen predicate. The model can still choose weak evidence for a broadly worded objective.
* **Standing policy** is a hand-written agent baseline. It runs during admission and inference, checks observed threats along the actual movement path and rechecks while fighting. It dispatches locally through the skill scheduler. Its proximity estimate cannot guarantee aggro or line of sight. A long path alone is permitted. Emergency rules restrict which tactics are eligible. The planner chooses balanced, cautious or avoid-combat behavior. The shipped policy code and thresholds are separate from sandboxed skill revisions.
* **Encounter recorder** records approach, contact, resources, additional attackers, clearance, death, resurrection and subsequent useful work. On restart it reads a bounded history preview. The full archive remains in the character's private SQLite file.
* **Learner** can recall prior episodes, with advice marked as unverified. It normally waits for comparable failures within ten minutes before spending inference on a change. A failed trial is eligible directly. Same-name revisions can use an outcome such as sustained escape without a target argument. A trial can compare separate enemies with matching observed combat contexts while execution remains bound to the chosen GUID. A missing comparison cannot establish improvement.
* **Dashboard** shows the current intention, evidence, stance, local choices and recent encounters on the Agent page. Look at the chosen proof before interpreting a progress count. Local dispatch can occur without a new planner call. The audit correlates planner input, completion and consumption by character, run and decision ID.

## Baseline for outcome learning

The last version with weighted tactical selection and the separate combat,
escape and progress predictors is `3fb09ee`. Use that checkout to reproduce
the [transfer experiments](encounter-transfer-results.md). The current
controller uses no fitted predictors. Search and retreat retain their static
exposure heuristics as a reference policy. Existing model files on disk are
left untouched. Omit the former `--local-models` and `--local-exploration`
switches when resuming an existing fleet.

The next experiment should compare alternative actions using their observed
consequences. Capture the starting observation, proposed alternatives, chosen
skill and revision, actual execution and subsequent changes in health,
resources, position, knowledge and verified progress. Keep interruptions and
unknown outcomes distinct. In particular, an approach interrupted by a pull
should retain its own evidence even if retreat takes over. Log what the
reference policy would have done for the same observation.

Freeze the implementation and inference settings before a comparison.
Use matched fresh characters and separate private stores. Transfer the
experienced arm's evidence without transferring gear, XP or quest credit.
Measure changes in decisions, deaths, verified progress per hour, distance
and inference cost. Repeat in starting zones withheld from training. These
are proposed experiments. The current launcher does not run them.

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

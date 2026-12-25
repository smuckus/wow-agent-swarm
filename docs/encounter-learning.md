# Encounter learning and the standing controller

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
    controller -->|Eligible choices and actual decision| history
    history -->|Similar outcomes| controller
    game -->|Episodes| learner[14B learner]
    learner -->|Lessons| planner
    learner -->|Revisions to trial| skills
    game -->|Map and travel evidence| vision[3B map search]
    vision -->|Waypoint advice| planner
```

The controller can respond while inference is queued. It uses local estimates from previous encounters. The background learner instead reviews episodes and can propose a change to the skill itself. No model weights change during play.

```mermaid
flowchart TD
    contact[Incoming attack] --> safety{Forced escape?}
    safety -->|Yes| escape[Retreat]
    safety -->|No| evidence[Compare similar encounters]
    evidence -->|Supported advantage or repeated danger| learned[Use learned choice]
    evidence -->|Safe and due for a trial| trial[Try retreat]
    evidence -->|Otherwise| defaultChoice[Keep stance default]
    learned -->|Dispatch| result[Observe clearance, progress, pulls and deaths]
    trial -->|Dispatch| result
    defaultChoice -->|Dispatch| result
    escape -->|Record as forced| result
```

## Ownership

* **Planner** chooses a milestone, observed prerequisites, evidence of progress, a fallback, stopping conditions and stance. The schema offers selectors from that character's observation. The runtime resolves their identities against the frozen request, including distinct quests with identical titles. The planner still chooses objectives, actions and targets.
* **Intention store** records one private intention across steps, deaths and reconnects. A contradicted premise or observed stop calls for reconsideration. Missing evidence calls for investigation. Six unsuccessful pursuit attempts trigger review by default. The planner can set a different bound. A relevant receipt or observed change triggers renewal. Reaffirming the same milestone preserves the measurement history. A verified signal establishes only the chosen predicate. The model can still choose weak evidence for a broadly worded objective.
* **Standing policy** is a hand-written agent baseline. It runs during admission and inference, checks observed threats along the actual movement path and rechecks while fighting. It dispatches locally through the skill scheduler. Its proximity estimate cannot guarantee aggro or line of sight. A long path alone is permitted. Emergency rules restrict which tactics are eligible. The planner chooses balanced, cautious or avoid-combat behavior. The shipped policy code and thresholds are separate from sandboxed skill revisions.
* **Encounter model** records approach, contact, resources, additional attackers, clearance, death, resurrection and subsequent useful work. It scores one opening per phase per life. A fight that hands off to a forced retreat counts as interrupted. The rescue gets no credit as a deliberate opening retreat. Existing archives retain their raw records. Legacy retreats and deferrals lack evidence of eligibility and are excluded from learning.
* **Learner** can recall prior episodes, with advice marked as unverified. It normally waits for comparable failures within ten minutes before spending inference on a change. A failed trial is eligible directly. Same-name revisions can use an outcome such as sustained escape without a target argument. A trial can compare separate enemies with matching observed combat contexts while execution remains bound to the chosen GUID. A missing comparison cannot establish improvement.
* **Dashboard** shows the current intention, evidence, stance, local choices and recent encounters on the Agent page. Look at the chosen proof before interpreting a progress count. Local dispatch can occur without a new planner call. The audit correlates planner input, completion and consumption by character, run and decision ID.

## Choosing a tactic

Each character keeps the latest 512 eligible outcomes per phase and tactic in memory. The private database restores them after a restart. Within a phase, similarity falls with differences in attacker count, level gap, health, resources and known escape route. An extra attacker has more influence than a small difference in rage. Samples below 0.1 similarity have no influence. Dashboard bands are descriptive. Decisions use the underlying values.

The controller first restricts eligible tactics for safety. The learner estimates progress, deaths, extra pulls, interruption, damage and elapsed time. Promotion requires 1.5 weighted safe successes for the alternative, 1 weighted progress observation for the default and an advantage larger than their combined estimated uncertainty. Those are engineering thresholds. They do not establish statistical significance. Repeated deaths can independently justify retreat or deferral. The dashboard distinguishes that choice from evidence of an advantage.

While learning, a healthy character can occasionally try retreat instead of a default fight against one opponent at most one level higher. This requires at least 75% health, a previously traversed exit, enough comparable fight experience and little retreat evidence with no comparable retreat death. At least eight eligible openings must separate trials. Frozen evaluation disables exploration and learning. See the [transfer protocol](encounter-transfer-protocol.md) and [results](encounter-transfer-results.md).

## Three local estimates

Add `--local-models` to the launcher's `run` command to opt in. These are per-character estimates computed on CPU from similar observations. They add no LLM calls. The default remains the weighted controller. See the [design and open questions](classic-local-models.md) for possible extensions.

* **Route risk** estimates additional attackers and clearance along possible exits. The controller previews exit directions and the retreat skill scores actual navigable legs. Observed nearby units and the path matter even before there are enough outcomes to calibrate a probability. A route with no known hostile can still be unsafe.
* **Combat cost** estimates survival, kill time, health and resources left, and time to readiness. Death, interruption and incomplete follow-up have different meanings. While a current threat is known, supported gear comparisons can appear in the prompt. The planner chooses what to equip.
* **Progress** estimates probability and elapsed time to verified work. A planner suggestion requires prior verified success for the action and target and at least one weighted observation. A missing observation is not a verified failure. This model also supplies the contact progress term.

At eligible contacts the [scorer](../src/wowswarm/runtime/local_models.py) rewards progress per unit of time and penalizes mortality, damage, interruption, extra attackers and slow clearance. It leaves eligibility, minimum support, uncertainty checks and exploration in the controller. A forecast in the dashboard is an estimate made at dispatch. Check the evidence weight and actual outcome separately. Recovery choices still use the weighted controller.

## Running the fleet

Use a private directory on the game host, outside the repository. The launcher creates ten ordinary persistent characters on the configured realm. It grants no gear, currency, XP or levels. Provisioning creates real accounts and retains their credentials in the private directory. Keep that directory out of source control. For disposable experiments use the temporary-account server fixtures.

```sh
umask 077
run_dir=$(mktemp -d "$HOME/.local/share/wowswarm/benchmarks/encounter-swarm.XXXXXXXX")
uv run python scripts/encounter-swarm.py provision "$run_dir"
uv run python scripts/encounter-swarm.py run "$run_dir" --tokenizer "$WOWSWARM_BENCHMARK_TOKENIZER"
```

Run from the configured checkout with the server, navigation service, inference endpoints and dashboard available. The defaults are Qwen3.5 9B at local port 11439, Qwen3 14B at 11440 and Qwen2.5-VL 3B at 11434. The planner has three slots and the background queue shares one additional slot. The ten characters use the same level-20 goal in five race/class pairs. SIGTERM requests logout. Running again with the same directory resumes those characters. The three-hour window in `window.json` defines a measurement interval. The process continues until stopped.

## Measurement

Run unit tests and the browser check with `uv run pytest -q tests/unit` and `uv run --with playwright python scripts/check-dashboard-browser.py`. The focused live fixtures run on a separately configured test realm with `pytest -n0 --long-scenarios`. Run them serially to avoid interference between shared spawns.

| Fixture | Question |
|---|---|
| [Standing survival](../tests/server/test_standing_survival.py) | Does the controller respond during a 30-second planner hold? |
| [Retreat revision](../tests/server/test_retreat_revision.py) | Can the same-name revision be compared on five seconds of sustained survival after clearance? |
| [Live intention](../tests/server/test_live_intention.py) | Can the real planner correct a contradicted premise about an unaccepted quest? Requires the model endpoint and tokenizer. |
| [Transfer](../tests/server/test_encounter_transfer.py) | Does enabling private history change a choice and improve the held-out server outcome with the controller fixed? The strategic call is held by a test double to isolate local behavior. |

For two archived ten-agent runs, compare the same elapsed interval. For example, the command below excludes the first ten minutes in both runs.

```sh
uv run python scripts/compare-encounter-fleets.py "$reference_dir" "$run_dir" \
  --offset-minutes 10 --minutes 170 > "$run_dir/comparison.json"
```

The report pairs by race, class and roster order unless explicit pair IDs are available. Check coverage and the number of complete pairs. The report counts player zero-health transitions once per life and identifies repeats within 50 yards and 15 minutes. P95 admission, endpoint and reply-consumption delays are separate. Endpoint seconds can overlap across concurrent calls. Missing token usage is unknown. Quest reward, exploration and XP receipts can overlap and must not be added together.

A fleet comparison measures the integrated system. Elapsed time, class and models alone cannot control for different encounters, decisions or earlier progress. For transfer, require a changed decision due to saved experience and a better outcome on an eligible held-out pair. Separate introduced behavior, exploration and demonstrated improvement.

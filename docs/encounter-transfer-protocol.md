# Decision transfer protocol

> Historical experiment. Use checkout `3fb09ee` for the original predictors and reproduction commands. See the [current controller](encounter-learning.md).

Run the isolated live tests on disposable accounts. Keep the learner, controller, training dose and scoring fixed for the whole comparison. The strategic model call is held by a test double to isolate local choice. This test does not measure quest selection or LLM skill authoring.

* Use the existing six starts, two each for isolated contact, a nominal pack and recovery after a real death. Also use two predeclared cautious starts. These put both level 6 warriors in a real fight near 60% health, where the cautious default is to retreat and fighting remains available. Stage that condition in training too. Leave the six original level 4 starts unchanged.
* Each arm trains on up to four fights and four retreats against Northshire Defias, in alternating order. Record unfilled assignments. These are assigned training contacts, separate from spontaneous exploration. Both arms start with their own character's game experience. Restart with tactical memory disabled for the fresh policy and enabled for the experienced policy. Freeze updates and disable exploration on both. Reverse order between pairs. Hold out the Valley of Trials spawns.
* Score the first dispatched contact decision, or first recovery decision for the recovery cases. Check common level, starting health, gear, position, target, observed threats, available actions, default, level gap and exit availability. Allow at most 10 percentage points difference in health and 25 in resource at decision time. Also report the former exact band match. Record actual attacker exposure even if a nominal pack produces a single attacker.
* Require a dispatch different from both the control and the experienced character's own default, with recorded history behind the change. For a win require server-observed progress (XP or recovery), no extra deaths or pulls, no XP loss and a strict gain on at least one of those three measures. Retain deaths even with incomplete follow-up. Report censored pairs and unequal starts separately.
* For the conditional fleet launch require replicated wins on at least two matched starts with full training, no matched regression in deaths, pulls or XP, and passing runtime checks. A favorable case with different exposure, a successful scripted action or a changed decision alone does not qualify.

Use `pytest -n0 --long-scenarios -v tests/server/test_encounter_transfer.py` with isolated realm settings. Cases share training spawns and must run serially. The fixtures write private JSON records for inspection and delete the test accounts at teardown.

## Fixture corrections and supplemental controls

The first cautious start followed the right GUID far outside its roaming area. The second started one controller before attacker flags arrived. Retain both results and repeat both starts once after guarding the approach and waiting for the attacker's target flag.

The same Vile Familiar GUID can respawn at level 3 or 4. This affected both pack comparisons and one isolated comparison as well as the second cautious start. Before running the corrected pairs, add two separately reported level 6 cautious comparisons against the first two eligible isolated Scorpid Worker spawns. They always spawn at level 3. Hold the training, restart, model hold, observation window and win criteria fixed. These supplemental tests measure an isolated mid-fight decision against a new creature type. They cannot establish pack survival or better recovery.

Use `python scripts/compare-encounter-transfer.py <artifact-directory> ...` to compare the saved reports. Inspect the test log for failed setups without reports. Count each distinct start at most once.

## Replication block

Of the two fixed-level starts, one gave a matched win and the other had no change of action. For a final replication block use the next four isolated Scorpid Worker starts in the same deterministic order (pairs 3–6). Run all four regardless of intermediate results, alternating order, without adjusting training, the controller or the decision criteria. Report this extension separately. Keep the requirement of two distinct matched wins overall with no matched regression. End the experiment after this block.

## Separate three-model comparison

After the memory transfer block, run fixed-level pairs 3 and 4 again on disposable characters with `WOWSWARM_COMPARE_LOCAL_MODELS=1`. These are targeted follow-ups to one successful fight and one fatal retreat. They are excluded from the memory experiment. Both controllers now have their own saved training enabled after restart. The reference uses the weighted controller. The treatment uses the additional route, combat and verified progress estimates. Neither learns or explores during scoring. Both use the same starter skills during training. Compare actual XP, deaths, extra attackers, leg geometry and time with a 100-second horizon. Treat different exposure, incomplete training, or unfinished follow-up as descriptive only. An unchanged opening can still produce a different route. This is an engineering comparison on known starts, not a new held-out generalization claim.

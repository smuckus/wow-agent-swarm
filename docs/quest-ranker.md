# MiniLM action relevance experiment

The question here is whether MiniLM can rank a concrete action against alternatives when a quest is already known. The experiment does not select a quest, generate a route, plan a rotation or infer a drop table.

## What counts as a match?

The [builder](../src/wowswarm/evaluation/quest_actions.py) uses the immutable partitions of the [quest reader](quest-reader.md). It reads world tables offline and builds a synthetic choice of six actions per decision. One matches a specific mechanic, with five alternatives that fail that particular check. These are binding labels. Range, availability, timing, reputation, unrelated scripted side effects and final credit still need verification in play.

- Ready quests use the full NPC turn-in relation for the patch. Another valid recipient is never a negative. When a giver differs it can be a distractor.
- Direct creature credit follows the entry equality, remaining count, and no-required-spell conditions in VMaNGOS `Player::KilledMonsterCredit`. The incomplete examples assume unfilled counters. The exporter conservatively excludes supplied tools, spell, exploration and area objectives, unspawned entries, services, immune, unkillable, unselectable and trigger templates. A counter can represent scripted credit. The first export mislabeled the Beaten Corpse in *Lost in Battle*. We discarded that checkpoint and tightened the filter generically before repeating training and evaluation. Some scripts could bypass static checks. We have no evidence that every included fight can actually be started by every character.
- Mixed decisions for the same kill quest contain three turn-ins and three fights. In the pending phase the reward is unavailable. In the ready phase kills cannot increase the full counter. The input includes the phase.
- Supplied items require one on-use spell and compatible target modes. Explicit targets use `item_required_target` and the alive/dead check from `ItemRequiredTarget::IsFitToRequirements`. Nearby spell bindings use `spell_script_target` with matching targeting effects and no conditions or effect exclusions. The label says which creature fits a spell selection, even when the client sends no target GUID. If only one life state is valid, every candidate name appears twice with opposite life states. The generator skips unknown interactions. No sleeping-peon condition was invented.
- Other alternatives come from names in the text, giver relations and partition-local pools with preference for the same zone. They need not coexist in the world. An independent check re-evaluates the six shuffled options against all relevant relations. Two exports were byte-identical, SHA-256 `8a53a8dd15c40d29bab33dcbdb36a142a4cef5d3ed2ee5943b23db4358f388d2`.

The [ranker](../scripts/quest-ranker.py) encodes quest text and phase alongside action, candidate name, life state and optional supplied item and tooltip. The DBC description has the same 160-character limit as the client. Database IDs, family, generator evidence, coordinates and solution index are excluded. A scalar head scores each pair. Cross-entropy across six scores trains the model to prefer the matching option. The score is relative, with no calibrated probability of quest completion.

The 33,212,545-parameter model began with the same pinned MiniLM encoder as the previous reader. There were 2,931 training groups (779 families), 395 development groups (126 families) and 778 test groups (632 quests in 182 families). The training set has 2,931 positives and 14,655 negatives. The data cover only quests with a supported binding. Five epochs on the 4090 took about 66 seconds excluding loading. Training used BF16 autocast and repeated scarce tasks within the training set only. Epoch 2 won on development top-one accuracy (97.2%). No LLM produced labels or decisions.

## Comparison protocol

The regex adapter uses the actual recipient pattern, first two capitalized leads and supplied-item matcher with the observed tooltip. The extractor uses its existing recipient, creature and tool-target roles. Each adapter uses quest phase and name matching to bind the output to the same candidates. No name match means abstention. Neither baseline silently guesses. Ties retain candidate order. This tests text interpretation in isolation. The full planner can also use visible quest markers, known objective IDs and NPC memory. Top-three for an adapter can contain fewer than three choices.

Warm CPU inference used PyTorch 2.8.0 FP32, two intra-op threads and one inter-op thread on a Ryzen 9 7950X3D. Each method received the same ten warmups and then each shuffled test group once. Timing covers document construction, encoding, model, decoding and sorting as applicable. It excludes startup, candidate generation and game I/O. The ranker scores six pairs together. Live probes and calibration ran on the same host during measurement.

## Held-out results

| Method | Top one | Top three | Abstentions | Wrong first picks | CPU p50 | CPU p95 |
|---|---:|---:|---:|---:|---:|---:|
| Regex | 456/778 (58.6%) | 458 (58.9%) | 314 | 8 | 0.022 ms | 0.152 ms |
| Existing MiniLM extractor | 644/778 (82.8%) | 648 (83.3%) | 124 | 10 | 36.7 ms | 46.8 ms |
| MiniLM ranker | 749/778 (96.3%) | 760 (97.7%) | 0 | 29 | 207.1 ms | 314.3 ms |

Equal weighting by family gives 63.6%, 85.5% and 96.2% respectively. The result is dominated by 632 turn-in decisions. Some families contribute repeated templates. These are synthetic candidate sets, so getting a name right in this experiment does not imply the player can locate it or determine it from text alone. When several distinct candidates were mentioned, the ranker got 220/228 right, compared with 185 for the extractor and 136 for regex. Where the correct name never appeared as a training or development candidate, it got 408/422 right.

| First pick by task | Regex | Extractor | Ranker |
|---|---:|---:|---:|
| Turn-in NPC | 382/632 | 543/632 | 612/632 |
| Kill counter | 21/41 | 35/41 | 41/41 |
| Fight versus turn-in, both phases | 39/82 | 65/82 | 79/82 |
| Explicit item target | 13/13 | 1/13 | 12/13 |
| Scripted spell target | 1/10 | 0/10 | 5/10 |

**Failure with no valid choice.** Removing the correct option while retaining the scores makes the ungated ranker pick a wrong action on all 778 decisions by construction. Regex would attempt 17 and the extractor 18. An exploratory cutoff at the 95th percentile of the highest incorrect score per development group (-0.415) reduces wrong attempts to 21/778. With the answer present it gets 712 right, 6 wrong and abstains 60 times. This is a sensitivity test on scores, without re-executing a new scene. It uses relative logits whose scale can drift. Eight of the 21 wrong attempts were on only 23 tool cases. The cutoff was not applied live.

**Failure on life state.** When offered both the living and dead versions, the ranker chose living Rageclaw, Goraluk Anvilcrack and Bael'Gar where corpses were required. The live Rageclaw success below involved only the corpse. The ranker has learned useful associations, but the data do not establish that it understands item conditions.

## Server checks

[Opt-in trials](../tests/server/test_quest_ranker.py) use fresh temporary accounts and the existing server fixtures. Each arm receives naturally visible candidates, grouped by name and life state and bound to the nearest matching GUID. The fixture stages acceptance and the objective area. It chooses the action category and supplies the active quest's on-use item. It performs the setup kill for the corpse scenario and finishes turn-in after successful tool use. The policy must choose a target and the executor cannot switch to a different one. Abstentions are recorded as no progress, even though the measurement test itself exits normally.

| Quest | Decision | Regex | Extractor | Ranker |
|---|---|---|---|---|
| Rude Awakening | Recipient among nine names | Reward | Reward | Reward |
| Cutting Teeth | First creature credit | 1/10 | 1/10 | 1/10 |
| Druid of the Claw | Use charm on a corpse | Reward | Abstained | Reward |
| Gnogaine | Approach and activate near enemy | Reward | Abstained | Reward |
| Taming the Beast | Channel on one of five species | Reward | Abstained | Reward |
| The Tower of Althalaxx, exploratory | Find a named recipient | Abstained | Reward | Reward |

The five original cases show a tie with regex. Gnogaine had one distinct candidate. Corpse trials had three or four options as nearby spawns changed. The extra “Find” case was selected after seeing the regex miss offline. Both models got the 756 XP reward, which does not establish an unbiased win rate. There was one measured run per arm per quest. An initial login timeout and two overlapping pulls of the same boar were excluded. All three kill trials were repeated serially at a denser spawn. The final ranker repeated all six scenarios after the label correction. No persistent characters were modified and no server rates were changed.

## Live use

Local play loads the frozen MiniLM CPU model in each worker. Use the CPU environment from Reproduction and set `WOWSWARM_RANKER_ROOT` to the directory containing `quest-items/minilm` and `action-ranker/run`. Startup verifies the weights against SHA-256 `b37eb0f1f313b8e23872d4233c7b879014a9d70837110f97c6f2ac54d5ece198` and the matching calibration file. The development threshold for that checkpoint is `-0.4151460528373718`.

[Candidate generation](../src/wowswarm/evaluation/local_bindings.py) pairs client-visible text with eligible targets. The top score above the calibrated threshold proposes a fight, item use or recipient. For a fight, the planner also compares the other eligible creature names above threshold. Each proposed creature type is grounded to a current spawn. A remembered recipient can support travel. An actual turn-in still requires a dialogue. The ranker has no output for unseen names or loot sources. Below threshold it supplies no quest binding. The agent can still pick a fight for general experience.

[Local action binding](../src/wowswarm/evaluation/local_actions.py) fills missing required inputs on demand. Open inputs such as a search subject need a proposal. MiniLM gets up to 64 item bindings per open objective, starting with untargeted uses of carried items with a client-visible activation. The remaining pairs use nearby entities in distance order. Inventory category and quest source item IDs do not gate use.

The blocker adviser receives the registered skill signatures. A proposed step can fall outside both the sampled page and MiniLM's vocabulary. Each step is grounded when due, against current observations, then compared with local options using the same outcome estimates. Unavailable bindings are logged as `consultation_unavailable`. A valid binding can still fail on the server. Peer messages retain their separate restrictions.

A caller can set `focus_quest` to an active quest for a focused trial. Only that quest's status and counters reset the stall clock. Incidental XP and new quest offers remain visible. Default sustained adventuring still considers the full log and other opportunities.

An open server reward option is evidence for scoring that exact turn-in even when the quest log completion bit is unset. It does not mark the quest rewarded. MiniLM supplies proposals only. Its output contributes no outcome observations or score. While comparing quest plans, incidental XP has zero utility. General adventuring can still value XP when there is no grounded plan.

The private outcome model uses the same combat history for risk and cost across quests. It measures progress separately for each active quest, remaining counter or item, and creature type. A kill needs a matching kill XP or quest receipt. Only a matching quest and counter count as a success. Item evidence waits for the first observed loot window for that kill, with the item still needed. A failed loot call or unopened corpse supplies no drop trial. The drop rate measures offers, even when a full bag prevents collection. The quest log and inventory still determine actual completion.

The starter policy values information separately from observed progress. An untried source can earn the existing exploration allowance regardless of how it was proposed. A kill counter is directly observable. Random drops retain exploration value proportional to the gap between their empirical rate and the upper Wilson bound with z = 1. There is no miss-count cutoff. The model retains up to 192 recent samples per outcome type per agent. Saved trials reload with the transition history. Pending corpses do not survive a reconnect.

The worker caches scores by both text fields and grounds the result against fresh observations after inference. In `decisions.jsonl`, `quest_ranker` records the loaded checkpoint. In `local_plan.minilm`, `accepted` means the top binding passed calibration. The fight alternatives in `options` show per-objective trial counts, empirical rates and separate exploration values (up to 0.18). A null rate means no evidence. Check the first option, the executed `step` and the server receipt separately. A marker, dialogue or advice can also supply a plan. The historical regex comparator lives only under `scripts/`.

## Private learning cost

The timing probe uses 32 training decisions and never saves modified weights. Each decision has six alternatives. With an already loaded model, one full AdamW update on a decision took 632 ms on two CPU threads or 29 ms on the 4090. The GPU took 35 ms per eight-decision batch. These are warmed medians with tokenization excluded. They are independent of scoring latency. Peak allocated GPU memory during the update run was 756 MiB at batch one and 2,772 MiB at batch eight.

A private linear head uses 385 parameters (about 1.5 KiB in FP32, excluding optimizer state). With encoder outputs retained, three passes over eight decisions took 0.53 ms median on CPU. The six 384-dimensional vectors cost 9 KiB per decision. Computing those features from scratch for 32 decisions took 6.4 seconds on CPU. Cache them at scoring time and invalidate on encoder change. Per-agent heads and optimizer state stay private. This timing does not establish that a local update improves play.

The prior local fleet hour had 50 distinct character–quest rewards and 33 distinct character–quest–creature credit pairs from 289 credit events across ten agents. Counting those two kinds of evidence, the median player had eight distinct examples. None of these counts ensures a complete labeled decision with all alternatives. Repetition, selection bias and unknown reasons for failure matter more than optimizer throughput.

## Reproduction

Use the pinned base model and environments from [the quest reader experiment](quest-reader.md). Set the server environment including the local client data directory. The paths below reflect the benchmark machine. Each virtual environment needs the project's dependencies and source directory. Use the CPU environment for timing. The server tests require the normal local server credentials and temporary-account fixtures. Run the live sweep serially to avoid competing for a spawn.

```bash
root="$HOME/.local/share/wowswarm/benchmarks/local-tasks"
q="$root/objective-reader"
base="$root/quest-items/minilm"
r="$root/action-ranker"
cpu="$root/quest-items/bench-venv/bin/python"
mkdir -p "$r"
export TOKENIZERS_PARALLELISM=false HF_HUB_OFFLINE=1
python -m wowswarm.evaluation.quest_actions "$q/dataset.jsonl" "$r/groups.jsonl"
args=("$q/dataset.jsonl" "$r/groups.jsonl" "$base" "$r/run" --reader "$q/run")
"$q/venv/bin/python" scripts/quest-ranker.py train "${args[@]}"
for phase in evaluate calibrate diagnose; do
    "$cpu" scripts/quest-ranker.py "$phase" "${args[@]}"
done
"$cpu" scripts/quest-ranker.py update-cost "${args[@]}" --device cpu
"$q/venv/bin/python" scripts/quest-ranker.py update-cost "${args[@]}" --device cuda
WOWSWARM_REQUIRE_SERVER=1 WOWSWARM_RANKER_ROOT="$root" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  "$cpu" -m pytest -qs -o addopts='' --long-scenarios tests/server/test_quest_ranker.py
```

Join `decisions.json` to `groups.jsonl` by quest ID and proof field to inspect candidate sets and scores. The live tests print DECISION and OUTCOME records. The measured run's `live.json` combines these from the individual test logs.

# Can a small CPU model read quest objectives?

MiniLM helps find plausible names. Keep the planner's mechanical checks, live evidence and item-use matcher. The model often finds a correct name **and** one or more incorrect alternatives. This offline test measures reading accuracy. It does not measure quest completions or survival.

## Held-out results

We trained on 2,653 quests from 809 families, selected the checkpoint on 354 quests from 128 other families, and tested on 658 quests from 187 unseen families. No family or identical input document crossed partitions. There were no teacher-model calls. These scores compare the trained reader with the local planner's current lexical rules.

| Exact set of names | Current rules | MiniLM FP32 | Dynamic INT8 |
|---|---:|---:|---:|
| Recipient, known turn-in relation | 426/644 (66.1%) | 487/644 (75.6%) | 438/644 (68.0%) |
| Recipient, name present and unseen in train or dev text | 204/294 (69.4%) | 241/294 (82.0%) | 224/294 (76.2%) |
| Creature names, quests with creature counters | 8/67 (11.9%) | 34/67 (50.7%) | 31/67 (46.3%) |
| Supplied tool targets, synthetic candidate test | 16/21 (76.2%) | 2/21 (9.5%) | 0/21 (0%) |

For example, MiniLM found Argent Guard Thaelrid in *In Search of Thaelrid*. The objective starts with “Seek out” so the current “to/with” rule misses it. For *Cutting Teeth*, the rule suggested Mottled Boars and Gornek as creature leads. MiniLM returned only Mottled Boars and correctly assigned Gornek to the recipient role.

- **Recipient** uses the first match of `_RECIPIENT` in the objective. The comparison isolates the text fallback before adding giver memory or minimap cues. Of 567 quests where the recipient was named, the rule got 382 exactly right and MiniLM got 466. On the other 77, the rule correctly returned nothing 44 times versus 21 for MiniLM. Precision and recall for individual names were 84.3% and 67.4% for the rule, 71.4% and 96.8% for MiniLM.
- **Creature** compares the first two capitalized leads from the objective with the model's creature output. Both are scored on quests with a counter, independent of whether a name is already known in play. One correct lead plus an extra name fails exact match. Name F1 improved from 43.7% to 76.6%. A creature counter alone does not imply the player should kill it.
- **Tool targets** use the real `local_items.uses` with a synthetic supplied active item, empty tooltip, no counter shortcut and a candidate list containing the named targets and other named creatures in the quest relations. Both alive and dead variants are available. We match MiniLM's predicted tool-target text against the same names using `_mentions`. Only the scorer sees the candidate list. There were 18 cases with distractors and just eight families, including the Taming the Beast series. This measures name matching given candidates, separate from raw span extraction or successful use in play. Training contained only 16 quests from 11 families with literal tool-target mentions. MiniLM produced no exact raw tool-target sets on the 21 positive test quests.
- Paired bootstrap intervals from 2,000 resamples of whole families give a 95% interval of +4.6 to +14.3 percentage points on recipient accuracy and +27.4 to +51.7 on creature accuracy. Giving each family equal weight yields mean gains of 12.2 and 41.7 points. Intervals describe this split and fixed checkpoint. Seven previously discussed examples were deliberately reserved with their families.

**Exploratory fallback.** Keep the recipient regex when it matches. When it misses, accept a single distinct predicted recipient as a lead. That scored 495/644 (76.9%), with 83.8% precision and 82.0% recall. We tried this after looking at test results. Validate it on new families or live runs before using it by default.

## How much of an objective did it learn?

The FP32 reader matched all seven structural flags on 559/658 (85.0%), all scored name sets on 292/658 (44.4%), and both on 281/658 (42.7%). Name micro F1 was 75.6%. Exact name scoring compares case-folded sets of literal mentions, deduplicating repeated occurrences. It penalizes extra words, missing articles and extra aliases. Empty sets can match. The separate positive-only counts in `metrics.json` help interpret sparse roles.

| Structural prediction | Positive test quests | F1 |
|---|---:|---:|
| Required item | 431 | 96.8% |
| Creature counter | 67 | 80.0% |
| Game object counter | 5 | 33.3% |
| Supplied item | 141 | 86.7% |
| Supplied item has on-use spell | 41 | 77.1% |
| Area trigger relation | 9 | 61.5% |
| Required spell field | 8 | 22.2% |

A use verb alone identified 32/41 supplied activatable items, with 192 false positives. MiniLM also identified 32, with 10 false positives. This is a proxy. An item can be usable without being required, and instructions can refer to an item the quest never supplies. The live planner also checks inventory, item properties and nearby targets.

On *Lazy Peons* the model identified the Foreman's Blackjack, Lazy Peons and Foreman Thazz'ril, along with redundant short aliases. The supplied item's target condition is scripted. There is no direct database target link in this example and the reader has no supervision for “sleeping”. No result here establishes that a player knows which peon can be awakened. In *Taming the Beast* it misclassified Adult Plainstrider as ordinary creature credit and emitted fragments in the tool-target role. The reader also lacks labels for loot sources, ordering, quantities as predictions and navigational instructions.

## CPU cost

Warm batch size one on a Ryzen 9 7950X3D with CPU-only PyTorch 2.8.0, two intra-op threads and one inter-op thread. The reader processed ten warmups then all 658 test quests once in seeded random order. Timing includes tokenization, forward pass and decoding. It excludes loading, database access, document assembly, and scoring. Rule timing covers the three lexical cues together, excluding candidate matching.

| Method | p50 | p95 | p99 |
|---|---:|---:|---:|
| Current text cues | 0.012 ms | 0.020 ms | 0.028 ms |
| FP32 | 33.67 ms | 42.42 ms | 45.17 ms |
| Dynamic INT8 linear layers | 15.49 ms | 19.37 ms | 21.01 ms |

The FP32 weights are about 127 MiB. Peak RSS of the standalone evaluation process was 607 MiB including imports, dataset and loading. INT8 conversion reached 648 MiB peak in process and reduced overall name F1 to 71.7%. For a swarm, share one CPU reader and cache by visible text and checkpoint. A quest usually needs reading only when received or changed. These are single-request measurements. Queueing under concurrent load remains untested.

## Data and training

[Dataset builder](../src/wowswarm/evaluation/quest_dataset.py) reads VMaNGOS world tables with SELECT queries. It chooses the latest patch at or before 10 per entry, using build 5875 for spell-script target validity. Of 4,433 quest entries, 3,665 had a nonblank title plus objective or details. The dataset SHA-256 was `1feb8087d001daf7ba70d0d270798cee0468cececbe2460bb86e569a20b6257a`. Two independent exports were byte-identical.

Families are connected components of quest links, exclusive groups, equal normalized titles or objective strings, and equal normalized details of at least 60 characters. Links through empty rows still count. A hash of the component's minimum ID assigns the split. Related text can still occur in distinct families. Unseen recipient scoring additionally excludes literal name substrings present anywhere in training or validation documents.

Labels come from turn-in relations, required items, signed creature or object counters, supplied items, item-required targets, spell-script targets, area triggers and required spell fields. Unknown recipient relations and missing direct targets for supplied activatable items are masked for those roles. Exact names and simple plurals generate weak span labels. A name mentioned incidentally can be mislabeled, and paraphrases or unlisted aliases can go unlabeled.

The [reader](../scripts/quest-reader.py) receives title, objective, details and the four objective text lines only. No database IDs, hidden entity names, relations, coordinates, family keys or player history are input features. The six independent beginning/inside/outside taggers permit overlapping roles. A separate head predicts the seven flags. We replaced the QA head of [deepset/minilm-uncased-squad2](https://huggingface.co/deepset/minilm-uncased-squad2) and fine-tuned all 33,221,785 parameters with seed 4831, AdamW, batches of 32 and BF16 autocast on the 4090. The highest development name F1 was 73.9% at epoch 10 of 10. The dataset is deterministic. GPU training may vary slightly across runs.

## Reproduce locally

Run from this worktree with the existing world database container and project environment available. Keep the generated data and checkpoints outside the repository. The scripts require a local copy of the base model and work offline once dependencies and weights are present.

```bash
root="$HOME/.local/share/wowswarm/benchmarks/local-tasks"
q="$root/objective-reader"
base="$root/quest-items/minilm"
mkdir -p "$q"
export TOKENIZERS_PARALLELISM=false
# Only necessary if the pinned base is absent
uvx --from huggingface_hub hf download deepset/minilm-uncased-squad2 \
  --revision 934656cdda79824eabf503ed56e15c01ddbdbe3f --local-dir "$base" \
  --include config.json model.safetensors vocab.txt special_tokens_map.json tokenizer_config.json

uv run python -m wowswarm.evaluation.quest_dataset "$q/dataset.jsonl"
uv run --with torch==2.8.0 --with transformers==4.56.2 python scripts/quest-reader.py \
  train "$q/dataset.jsonl" "$base" "$q/run"
uv run --with torch==2.8.0+cpu --index https://download.pytorch.org/whl/cpu \
  --with transformers==4.56.2 python scripts/quest-reader.py evaluate "$q/dataset.jsonl" "$base" "$q/run"
uv run python scripts/score-quest-reader.py "$q/dataset.jsonl" "$q/run"
```

For the quantized comparison append `--int8` to the evaluation command and score `"$q/run/int8"`. The [scorer](../scripts/score-quest-reader.py) writes per-row labels, predictions, rules and timings in `review.json`, plus aggregate `metrics.json`. Training writes `manifest.json`, `history.json` and the best `reader.safetensors`. No runtime paths or agents were changed.

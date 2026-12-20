# RTX 4090 Inference Benchmark

This benchmark tests the single-GPU inference budget described in
[REQUIREMENTS.md](../REQUIREMENTS.md). It measures planner and reflection latency,
concurrent bursts, aggregate throughput and VRAM for models that fit on one
24 GiB RTX 4090.

## Test setup

- Measured: 2026-12-17
- GPU: NVIDIA RTX 4090, 24 GiB
- Runtime: Ollama 0.40.6 with the llama.cpp runner
- Models: `qwen2.5-coder:14b`, `qwen2.5:14b` and `qwen2.5-coder:7b`, all Q4_K_M
- Planner workload: ~4,037 input tokens, 350-token output cap; two sequential calls, one burst of four and one or two bursts of five
- Reflection workload: ~5,750 input tokens, 600-token output cap; one sequential call and, on 4-slot runs, one burst of five
- Decode probe: a 350-token generation with a minimal prompt to measure sustained decode speed
- Measurements: client wall time, Ollama server timing fields, aggregate output tokens per second, and sampled `nvidia-smi` memory and utilization

The synthetic planner and reflection prompts contained client-like game state,
retrieved facts, saved-skill summaries and a failed outcome. This benchmark measures
serving capacity and latency; it does not measure RPG decision quality.

## VRAM and context layout

| Configuration | KV cache | Total GPU used with idle baseline | Free VRAM |
|---|---:|---:|---:|
| 14B, 1 slot x 32k | 6,144 MiB | 17.7 GiB | 5.9 GiB |
| 14B, 4 slots x 8k | 6,144 MiB total (1,536 MiB per slot) | 16.3 GiB | 7.3 GiB |
| 7B, 4 slots x 8k | 1,792 MiB total (448 MiB per slot) | 8.3 GiB | 15.3 GiB |
| 14B, 4 slots x 32k (misconfigured) | 24,576 MiB, including 8.5 GiB CPU spill | 23.4 GiB | 0.14 GiB |

Ollama interprets `OLLAMA_CONTEXT_LENGTH` as the context length **per slot**.
Four 8k slots therefore require `OLLAMA_NUM_PARALLEL=4` and
`OLLAMA_CONTEXT_LENGTH=8192`. Combining four slots with
`OLLAMA_CONTEXT_LENGTH=32768` allocated 24 GiB of KV cache, spilled 8.5 GiB to CPU
and left only 143 MiB of free VRAM. The 4 x 8k configuration used the expected
6 GiB KV cache and left 7.3 GiB free.

Set `OLLAMA_MAX_LOADED_MODELS=1` for single-model serving. Without it, switching
from 14B to 7B left both models resident, using 23.4 GiB of VRAM and leaving only
774 MiB free.

## Planner results

Workload: ~4,037 input tokens, 350-token output cap.

| Model and serving | Sequential p50 | Burst of 4 wall / p95 | Burst of 5 wall / p95 | Burst-5 aggregate output |
|---|---:|---:|---:|---:|
| coder 14B, 1 slot x 32k | 3.39s | 14.92s / 14.27s | 17.85s / 17.34s | 44.8 tok/s |
| coder 14B, 4 slots x 8k | 3.34s | 9.43s / 9.37s | 12.4-12.6s / 12.0-12.4s | 71-76 tok/s |
| general 14B, 4 slots x 8k | 3.98s | 8.22s / 8.17s | 13.4-13.9s / 12.8-13.8s | 52-65 tok/s |
| coder 7B, 4 slots x 8k | 1.41s | 2.82s / 2.80s | 4.5-5.0s / 4.4-4.8s | 92-116 tok/s |

Measured single-stream decode throughput:

- coder 14B: 73.5-73.7 tok/s; the 350-token probe took 5.2-5.4 s
- general 14B: 73.9 tok/s; the 350-token probe took 5.3 s
- coder 7B: 146.1 tok/s; the 350-token probe took 2.7 s

Measured prefill throughput was about 5,000 tok/s for 14B and 9,000 tok/s for 7B.
Actual planner responses averaged 162 tokens for coder 14B, 201 tokens for general
14B and 118 tokens for coder 7B, all below the 350-token cap.

## Reflection results

Workload: ~5,750 input tokens, 600-token output cap.

| Model and serving | Sequential wall | Burst of 5 wall / p95 | Burst-5 aggregate output |
|---|---:|---:|---:|
| coder 14B, 1 slot x 32k | 10.06s | not run | - |
| coder 14B, 4 slots x 8k | 11.00s | 19.69s / 19.63s | 122.5 tok/s |
| general 14B, 4 slots x 8k | 11.58s | 22.04s / 21.41s | 119.5 tok/s |
| coder 7B, 4 slots x 8k | 3.75s | 9.36s / 8.91s | 155.2 tok/s |

## Interpretation

1. **Four 8k slots are a valid five-agent configuration.** They fit in 16.3 GiB
   with 7.3 GiB free and reduce coder-14B five-request planner burst p95 from
   about 17.3 s to about 12.4 s. A five-way reflection burst lands near the
   ~20 s p95 target.
2. **The 4090 has more headroom than the conservative estimate.** Isolated 14B
   decode is about 73 tok/s. A full 350-token decode takes about 5.3 s; with
   about 0.8 s of prefill, a full-budget planner call is roughly 6 s on one
   serialized stream.
3. **Event-driven 1-2 minute planning is comfortable.** At 2.5 planner calls per
   minute across five agents plus 0.5 reflections and 0.5 skill edits per minute,
   the measured call times plus an assumed 3k-input/700-output skill edit give
   roughly 20-25 GPU-seconds per minute (33-42% of one stream). Five planner calls per minute is workable with short
   outputs. Ten calls per minute with full 350-token outputs reaches roughly
   110% of one serialized stream, so sub-30-second planning for every 14B agent
   is not safe on one 4090.
4. **General 14B and coder 14B have the same serving cost.** They loaded at the
   same VRAM and near-identical speed. In the small smoke workload, both produced
   JSON-valid decisions and the general model produced fuller plans on average.
   This is not a quality verdict; Phase 2-3 tasks with skill parameter schemas
   and validation are still required.
5. **7B is a viable fast fallback, not an automatic default.** It uses 8.3 GiB
   and delivers roughly twice the decode throughput with much lower burst
   latency, but its responses were shorter and less consistent. Use it only
   after task-quality evaluation.

## Recommended serving baseline

- Planner/reflector: one 14B Q4_K_M general instruction/reasoning model, with
  the coder model retained as an optional skill-authoring model if needed.
- Serving: 4 parallel slots at 8k context each, with the model kept loaded.
- Ollama settings: `OLLAMA_NUM_PARALLEL=4`, `OLLAMA_CONTEXT_LENGTH=8192`
  and `OLLAMA_MAX_LOADED_MODELS=1`.
- Planning cadence: event-driven, normally one call per agent every 1-2 minutes,
  rather than a fixed 30-second call for every agent.
- A 32B Q4 model leaves too little VRAM for five-agent interactive service, and
  a 70B Q4 model does not fit on one 4090.
- This benchmark does not compare serving engines. A vLLM or other continuous
  batching backend should be measured against the same workload before final
  deployment.

## Limitations

- Small sample sizes: two sequential planner calls, one or two five-request
  planner bursts, and a five-request reflection burst on 4-slot runs only.
- Ollama/llama.cpp only; no vLLM comparison.
- Synthetic prompts and short model completions; actual outputs averaged
  162-201 tokens for 14B rather than the 350-token cap. The decode probe measures
  the full 350-token cost separately.
- No long-duration steady-state run. Queue behavior under sustained multi-minute
  load still needs validation once the new runtime exists.

## Five live agents on one 4090

Give each character its own planner wakeup coordinator and share a single
`ParallelBackend(OpenAICompatibleBackend(settings))` between them. The shared
backend admits five concurrent HTTP requests by default. Ollama batches four
8K slots and queues the fifth request until a slot opens. The client also
allows five additional queued requests. A full queue returns a temporary
inference outage so the wakeup coordinator can retain the evidence and retry.
Cancelling a caller leaves its admission slot occupied until the underlying
request ends.

The live benchmark uses five disposable game characters and eight bursts of
five planner requests. Each character assembles its own bounded planning
context and runs a short movement skill through its local scheduler. A
different character observes the server's movement packet before the moving
character's own planner reply. The benchmark also checks that all five HTTP
requests overlap in every burst.

Run the benchmark on the 4090 host with the game server reachable and Ollama
started with the four-slot settings above. The tokenizer must match the served
Qwen 2.5 model.

```sh
scripts/inference start
WOWSWARM_REQUIRE_SERVER=1 \
WOWSWARM_BENCHMARK_TOKENIZER=/path/to/tokenizer.json \
WOWSWARM_BENCHMARK_REPORT=/tmp/wowswarm-4090-serving.json \
uv run --locked pytest --long-scenarios -n 0 -s tests/server/test_m3_parallel_serving.py
```

The benchmark samples GPU 0 by default. Set `WOWSWARM_BENCHMARK_GPU` to
select another device. Planner latency runs from wakeup submission through
reply delivery and includes context assembly and queueing. Backend latency
runs from HTTP submission through response. The report uses the median for
p50, nearest rank for p95, and GPU-wide utilization and memory samples taken
while requests are outstanding. It includes the prompt and completion sizes
so the live measurements can be compared with the earlier synthetic workloads.

### Measured live run

On 2026-12-20, five agents shared Qwen 2.5 14B Q4_K_M on one RTX 4090
using Ollama 0.40.6. The runner reported four 8,192-token slots and all model
layers on the GPU. All 40 requests completed, all eight bursts had five
overlapping HTTP requests, and peer clients observed all 40 moves before
their respective planner replies.

| Measurement | p50 | p95 |
| --- | ---: | ---: |
| Wakeup to planner reply | 4.416 s | 6.122 s |
| Backend request to response | 4.330 s | 6.016 s |
| First dispatch to last response per burst | 5.614 s | 6.629 s |
| Backend dispatch to peer-observed movement | 0.846 s | 0.889 s |

Across 149 samples taken while requests were outstanding, GPU utilization
averaged 76.9% and peaked at 99%. Mean memory usage was 17,470 MiB and peak
usage was 17,516 MiB of 24,564 MiB. The pre-warmup samples showed 2,498 MiB
in use and 32.5% mean utilization, so the measurements include background
GPU activity.

The live prompts averaged 1,435 input and 89 completion tokens. These
measurements describe back-to-back bursts with this live workload. The
earlier synthetic benchmark covers prompts near the 4,000-token input
budget.

## Single-agent Sarkoth baseline

The gameplay baseline uses the same Qwen 2.5 14B Q4_K_M model as the sole
planner and local player-equivalent skills for movement, combat, looting and
quest interactions. The evaluation process forces a restart immediately after
quest 790 is accepted and starts a second agent process from the durable work
plan. It reconciles the interrupted acceptance against its fresh quest log
before issuing another action. The server database is the final authority for
both quest rewards.

Run `tests/server/test_m3_quest_baseline.py` with the command in
[server setup](server-setup.md#phase-2-single-agent-baseline). The benchmark
uses temperature zero unless `WOWSWARM_MODEL_TEMPERATURE` is set, and writes
the full report to `WOWSWARM_BENCHMARK_REPORT`.

On 2026-12-20, the clean run used Ollama 0.40.6 and Qwen 2.5 14B Q4_K_M on one
RTX 4090. The first worker accepted quest 790 and exited with status 75. The
resumed worker reconciled the acceptance against a different client journal,
killed and looted Sarkoth, completed both turn-ins, and stopped when the
two-reward success condition was confirmed. The server database showed quests
790 and 804 rewarded. The report contained:

| Measurement | Result |
| --- | ---: |
| Wall time across both processes | 155.922 s |
| Deaths | 0 |
| Planner calls | 19 |
| Total planner time | 29.936 s |
| Prompt tokens | 59,134 |
| Completion tokens | 720 |
| Invalid actions | 0 |
| Server-confirmed rewards | 790, 804 |

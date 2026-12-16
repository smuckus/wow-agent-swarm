# Local-model evaluations

`wowswarm eval` runs bounded trials of the real agent loop against VMaNGOS and
reports objective outcomes. It uses the configured OpenAI-compatible inference
backend, which defaults to the local RTX 4090 and `qwen2.5-coder:14b`.

```bash
scripts/inference start
uv run wowswarm eval starting-quest \
  --trials 3 \
  --max-model-calls 30 \
  --output eval-report.json
scripts/inference stop
```

Each trial creates a fresh disposable account and character, lets the real
controller and model work on quest 783 through client-visible observations,
and then verifies the result directly in the server database. A trial succeeds
only when `character_queststatus.rewarded` is 1 and `characters.xp` is positive;
the model's `finish` reply is not used as success evidence.

The runner records:

- server-verified success and experience;
- wall-clock run time, model calls and policy runs;
- failed policy actions, policy errors, client parse errors and character deaths;
- endpoint calls, endpoint time, and model-reported prompt, completion and total
  token usage when the inference server supplies it;
- movement and passive anticheat findings for the disposable account when the
  local server's `Anticheat.log` is available.

The JSON report includes every trial plus aggregate success rate, mean and
median duration, mean model calls, failures, deaths and total tokens. Use
`--min-success-rate` to make a scheduled check exit nonzero when the measured
rate is below a chosen threshold. The command still writes the complete report
when that threshold is missed.

By default, journals and agent memory are written to a temporary directory and
deleted after the trials. Pass `--data-dir` to keep them for inspection; the
report records the exact run directory. Account creation and deletion use the
configured SOAP administrator. Each account is deleted in a `finally` block even
when the model, policy or server verification fails, so trial state cannot
become part of the persistent economy (R28).

The opt-in Tier 2 pytest uses the same evaluator:

```bash
WOWSWARM_RUN_MODEL_EVALS=1 uv run pytest tests/model/test_m3_starting_quest.py -q -n 0
```

Real-model evaluations are probabilistic and use the GPU, so they are not part
of the public Tier 0 GitHub Actions job. They are the measurable Tier 2 layer
for R22 and the local-inference path for R16-R17.

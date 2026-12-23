# Dreaming pilot

The dreaming reviewer takes one recorded hour of a single agent's play. It
indexes repeated outcomes and representative evidence, then gives a reviewer
model up to three rounds of paged reads over client events, recorded planner
observations, and action receipts. The reviewer can propose several lessons or
skill changes, or return an empty set. It must describe the expected behavioral
change, identify an observable test, and cite both an inspected outcome and
another contextual record. The report
retains both the reads and rejected proposals.

Run against an agent state directory containing `client.jsonl` and
`decisions.jsonl`, with the hour's starting time as a Unix timestamp.

```sh
python -m wowswarm.evaluation.dreaming /path/to/agent-state /path/to/report.json \
  --start 1798016400 --ollama http://127.0.0.1:11440 --model qwen3:14b
```

A frozen evidence JSONL file can also be used directly. Each row carries
`id`, `second` within the hour, `source`, and the recorded `raw` event.
The reviewer only sees fields that were recorded, with client event visibility
filtering applied. A citation confirms that the reviewer saw the record.
Whether the record supports the claim is a separate question for validation.

The pilot runs offline against recorded gameplay and writes a proposal report.
The intended live cycle is to freeze the previous hour, review it during a
scheduled planning pause, and hand candidate lessons or changes to the existing
memory and skill trial paths when play resumes. Scheduling the pause, model
admission, and publishing candidates are outside this pilot.

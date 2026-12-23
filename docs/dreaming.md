# Fleet dreaming

Dreaming is an alternative to in-play reflection, skill authoring, and async
map search. In dreaming mode the planner continues to play, observe, and
record receipts with `WOWSWARM_DREAMING=1`. Its existing background learning
models stay off. Local skills and reactions remain available during play.

## Play, warn, sleep, review, wake

After 55 minutes of play, the supervisor sends every agent a five-minute
logout notice in its planner context. The notice asks it to find a safe spot
out of combat and wait there while continuing to respond to immediate danger.
The agent's normal goal is still in context. At the end of the warning, the
supervisor logs out the existing characters and releases the gameplay models.
Only then does it start the dream sessions. It unloads the reviewer before
reconnecting the same agents, including when a review errors or times out.

Use `python -m wowswarm.evaluation.dream_fleet CONFIG --hourly` to run the
cycle. `--start UNIX_TIMESTAMP` runs one cycle against the requested hour.
The configuration must supply `agents` as a name-to-state-directory map,
`ollama` as the reviewer server base URL, and `model` as the dedicated
reviewer. It also needs three supervisor commands supplied as argument arrays.

- `sleep_command` returns after all agents have logged out, queued inference
  has been cancelled or drained, and the gameplay models have released VRAM.
- `unload_command` releases the dream model and returns only when it is idle.
- `wake_command` reconnects the same agents using the same state directories.
  It receives `WOWSWARM_DREAMING=1`.

Each agent's completed proposal report is stored as `dream-report.json`.
On reconnect, lessons and waypoint suggestions are presented as tentative
planning advice. No waypoint is presumed walkable, and the agent keeps
control over its actions. Skill proposals remain available for a separate
sandboxed authoring trial.

## Reviewer session

The default model is the thinking-enabled Qwen3.6 27B. Each session allows a
32,768-token context, 8,192 generated tokens per turn, up to 24 rounds, and
65,536 cumulative generated tokens. The reviewer decides which records to
inspect, can change hypotheses after new evidence, and can finish early.
Old pages can leave the active context while the report keeps the inspected
evidence and the reviewer retains working notes.

The reviewer can request a coordinate map of client-recorded movement and
area discoveries and pan to another window. Area discoveries are marked at
the last recorded position, which is approximate. Unmarked terrain has no
recorded movement sample during that hour and can still be unreachable.
Travel is kept on the correct world map across teleports and sessions.
Suggestions include an exact map ID and world coordinates. The reviewer has
no access to undiscovered mob positions.

To use just the reviewer on an existing frozen hour:

```sh
python -m wowswarm.evaluation.dreaming /path/to/frozen.jsonl /path/to/report.json \
  --ollama http://127.0.0.1:11440 --model qwen3.6:27b-q4_K_M
```

It can also read a directory with `client.jsonl` and `decisions.jsonl` when
given `--start UNIX_TIMESTAMP`. A report citation records what the reviewer
examined. Its interpretation still needs validation before a lasting change.

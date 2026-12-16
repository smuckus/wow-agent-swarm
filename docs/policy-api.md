# Policy API

Trusted host code constructs `GameAPI(client)` from `wowswarm.policy` and passes
it to a handwritten async policy as `g`.

```python
async def policy(g):
    unit = g.nearest(name="Kobold Vermin", type="creature", radius=30)
    if unit:
        p = unit["position"]
        await g.move_to(p["x"], p["y"], p["z"])
        guid = int(unit["guid"], 16)
        await g.face(guid)
        result = await g.attack(guid)
        g.log(result)
```

`me`, `quest_log`, `quests`, `dialog` and `mails` are detached snapshots.
`nearby(radius)` and `nearest(name=..., type=..., radius=...)` observe visible
objects. `journal(kinds=None, since=None, until=None)` returns detached events;
chat is restricted to `/say`. `log(message)` journals policy output, and
`await sleep(seconds)` yields between observations.

Movement always uses pathfinding. Combat, loot, quest, gossip and mail controls
have the signatures and structured results documented in `headless-client.md`.
Only explicitly allowlisted actions are forwarded; connection management,
credentials, raw packets, GM tools and arbitrary client methods are not API
controls. Parties and item use are not implemented by this facade yet.

`GameAPI` itself is not a Python sandbox: agent-written policies run through the
policy runtime below, which never gives them the facade or the client object.

`inventory` provides observed item GUIDs and entries; `loot_window` is the current
server-provided loot window. These, too, are detached copies.

The trusted host can use `await g.dispatch(method, args, kwargs)` as an explicit
request entry point. Only `METHODS` and `SNAPSHOTS` from `wowswarm.policy.api`
are accepted. Private names, connection methods and the dispatcher itself are
rejected. This keeps method resolution separate from future runtime transport
code. It does not make unrestricted Python execution safe.

## Policy runtime

Agent-written policies run in their own process (REQUIREMENTS.md R26, R27):

```python
from wowswarm.policy import GameAPI, Limits, run_policy, start_policy

report = await run_policy(
    GameAPI(client), source, params={"npc": "Deputy Willem"}, limits=Limits(timeout=60)
)

run = await start_policy(GameAPI(client), source)  # or start it and keep control
run.interrupt("a /say was heard")  # e.g. on a wake trigger
report = await run.wait()
```

`source` defines `async def policy(g, **params)`. In the policy process `g` is a
proxy: each snapshot or call crosses the process boundary as a Python literal and
goes through `GameAPI.dispatch`, so only `METHODS` and `SNAPSHOTS` are reachable.
`g.sleep` and `g.log` work as above, `print(...)` is `g.log`, and a call the host
cannot carry out raises `GameError`. Return values must be plain data (dicts,
lists, numbers, strings); anything else is reported by its `repr`.

The `PolicyReport` says why the policy ended in `reason`: `finished`, `error`,
`timeout` (wall-clock or CPU limit, named in `detail`) or `interrupted` (with the
host's `detail`). It also carries `result` (the return value), `error` (a
traceback showing only the policy's own lines), `logs` (its `g.log`/`print`
lines, also journaled as `policy_log`), and `failed_actions`: every call whose
result was `failed` or `no_path`, with its arguments and the server's reason.
Logs and failed actions are capped (`Limits.max_log_lines`,
`max_failed_actions`) and the overflow counted. When a policy ends, host calls
still in progress are cancelled; a cancelled `move_to` stops the character where
it is.

The policy process (`src/wowswarm/policy/sandbox.py`) guards against accidents
such as runaway loops and stray file or network use. It is not meant to stop a
determined attacker:

- it starts as `python -I -S` with an empty environment, in `/`, and imports
  nothing from `wowswarm`: no credentials, connection or client exist in it;
- at load time it accepts imports only from `bisect`, `collections`,
  `functools`, `heapq`, `itertools`, `json`, `math`, `random`, `re` and
  `statistics` (given as proxies without their submodules), and rejects names or
  attributes starting with `_`, frame and code attributes (`gi_frame`, `f_back`
  …) and `open`, `eval`, `exec`, `getattr` and similar names; only a safe set of
  builtins exists;
- resource limits cap CPU time (`Limits.cpu_seconds`, default 15 s) and memory
  (`memory_mb`, default 256), and forbid file writes, new processes and any new
  file descriptor, so no file, socket or pipe can be opened once the policy loads;
- the host kills it at `Limits.timeout` (default 60 s) or on `interrupt()`, and
  bounds each message to 1 MiB.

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

`me`, `quest_log`, `quests`, `dialog`, `mails`, `party` and `raid_targets` are
detached snapshots.
`nearby(radius, **field_filters)` and
`nearest(name=..., type=..., radius=..., **field_filters)` observe visible
objects. For example, `g.nearby(npc_flags=2)` finds nearby visible quest givers.
`journal(kinds=None, since=None, until=None)` returns detached events;
chat is restricted to `/say`. `log(message)` journals policy output, and
`await sleep(seconds)` yields between observations.

Actions whose signatures take `guid`, `target`, `item` or `mailbox` accept an integer, an
observed `"0x..."` GUID string, or the detached observation dictionary itself.
For example, `await g.talk_to(npc)` and `await g.use_item(item)` work directly.
The client resolves the value only against its observed state and still enforces
all visibility, inventory and distance rules.

Movement always uses pathfinding. `move_to(..., stop_on_attack=True)` makes the
route return `interrupted` when an observed attack reaches this character or a
nearby party member, so a policy can handle a pull before continuing. Combat,
loot, quest, gossip and mail controls have the signatures and structured
results documented in `headless-client.md`.
Only explicitly allowlisted actions are forwarded; connection management,
credentials, raw packets, GM tools and arbitrary client methods are not API
controls.

Parties follow the in-person rule (REQUIREMENTS.md R5a):

```python
player = g.nearest(type="player", radius=25)
if player:
    await g.invite(player)  # an observed unit object, never a name

if g.party["invitation"]:
    await g.accept_invite()  # or g.decline_invite()

print(g.party)  # membership and the pending invitation
print(g.raid_targets)  # icons currently on visible units
```

`invite(unit)` accepts only a player object obtained from this client's own
observations. The client resolves its GUID again, requires a currently visible
player within 25 yards, and sends the ordinary group invite. A name string,
creature, unseen player or farther player returns `invalid_unit`,
`not_player`, `not_visible` or `out_of_say_range` without sending anything.

An incoming invitation is exposed only when its sender matches a visible player
within 25 yards. Any other invitation is declined automatically and never
enters the journal. `party` always has `group_type`, `leader`, `members` and
`invitation`. Members outside visibility retain only membership/status fields;
their `position`, `health` and `zone` are omitted until the client sees them
again. `raid_targets` likewise contains icons only for currently visible units.

Items are selected from `g.inventory`, which returns detached observations with
`guid`, `entry`, `type` and observed stack `count`. The client resolves an item
GUID to its current bag and slot from its own player and container update
fields; policies cannot supply a raw slot:

```python
item = next(item for item in g.inventory if item["entry"] == 117)
result = await g.use_item(int(item["guid"], 16))
print(result)  # launched/started, or failed with the server's reason

unit = g.nearest(type="player", radius=30)
if unit and item["count"]:
    await g.use_item(int(item["guid"], 16), target=int(unit["guid"], 16))
```

An explicit target must be a currently visible unit; unseen GUIDs return
`not_visible` without sending anything. `use_item` returns when the server
starts or launches the item spell, or when it reports an inventory or spell
failure. Item charges, cooldowns and spell effects may complete later. A timeout
is an unknown outcome; the next inventory and journal observations show what the
server actually did. `spell_index` defaults to zero and selects one of the item's
five on-use spell slots when needed.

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

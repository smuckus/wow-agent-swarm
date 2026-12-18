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

`me`, `quest_log`, `quests`, `dialog`, `mails`, `party`, `raid_targets`,
`inventory_details`, the read-only `work_plan` and the current `decision_brief`
are detached snapshots. `decision_brief` is the host's client-derived guidance
for the current model decision (for example `preferred_heading`,
`suggested_target_waypoint`, active quests and `required_next`); it contains no
server or another character's state.
When recent exploration actually hit a recorded death area or returned
`no_path`, `decision_brief` also lists `blocked_explore_headings` and offers
`safe_explore_heading` plus `safe_explore_headings` drawn from compass headings
outside that blocked set. These are derived only from this client's own recent
death, movement and navigation observations.
`nearby(radius, **field_filters)` and
`nearest(name=..., type=..., radius=..., **field_filters)` observe visible
objects. For example, `g.nearby(npc_flags=2)` finds nearby visible quest givers.
`sightings(name=..., entry=..., type=...)` reads prior client-observed positions
for a creature or object; omitting filters returns the nearest sightings of any
kind.
`quest_log` reconciles item-objective counts and completion from the character's
currently observed inventory, including after a reconnect.
`quest_log`, `quest_targets` and `quests` include `objective_progress` records with each
kill/item objective's label, target id, current/required/remaining count and
completion flag. These properties are evaluated against live client state on
every access, so a saved skill can accept a `quest_id` and recompute incomplete
targets inside its loop instead of hardcoding creature ids. When the client has
not yet identified a creature entry, the label falls back to the target name
paired with that count in the quest's own objective text (for example
`7 Mangy Nightsabers`), so active targets remain distinguishable from creatures
from an earlier quest. They also expose
`direction_hints` extracted from the quest text when a compass direction is
present, so a travel or turn-in skill can read the live heading and apply it
with `explore` when the target is not visible.
`journal(kinds=None, since=None, until=None)` returns detached events;
chat is restricted to `/say`. `log(message)` journals policy output, and
`await sleep(seconds)` yields between observations.

Actions whose signatures take `guid`, `target`, `item` or `mailbox` accept an integer, an
observed `"0x..."` GUID string, or the detached observation dictionary itself.
For example, `await g.talk_to(npc)` and `await g.use_item(item)` work directly.
The client resolves the value only against its observed state and still enforces
all visibility, inventory and distance rules.

Movement always uses pathfinding. Policy-facing `move_to(..., max_yards=120)`
caps each call to at most 120 yards of actual route travel and returns
`partial` with `position`, `planned_path_yards` and `remaining_yards` when the
destination is farther away, so a long detour cannot silently consume the whole
policy timeout. Treat `partial` as progress: keep calling `move_to` from the
new position until the route arrives or the policy approaches its time budget.
`move_to(target)` also accepts one observed target, sighting or position dict
with an `x`/`y`/`z` position (for example a non-`None` result from `g.nearest`);
the client unpacks only coordinates from that observation and still pathfinds
through the navigation service.
`g.time_remaining` reports the seconds left before the policy's wall-clock
timeout and decreases as the policy runs; use it to bound search and combat
loops. `move_to(..., stop_on_attack=True)` additionally makes the route
return `interrupted` when an observed attack reaches this character or a nearby
party member, so a policy can handle a pull before continuing. Combat, loot,
quest, gossip and mail controls have the signatures and structured results
documented in `headless-client.md`.
The controller respects that intent: a non-combat stationary policy is
interrupted on an unexpected attack, while movement with the default
`stop_on_attack=False` finishes its bounded movement chunk instead of pausing
the character for the next model inference. Combat-aware policies continue
through attacks when they include explicit attacker handling.

`g.nearby(...)` returns a list of observation dicts (possibly empty),
`g.nearest(...)` returns one observation dict or `None`, and `g.sightings(...)`
returns a list. When attacking or interacting with one `nearby` result, assign
`target = matches[0]` after checking the list is non-empty. The model-facing
`decision_brief` and `situation` may include `observed_creature_matches`:
previously observed creature types whose names share words with active quest
text. They are client-derived search clues, not hidden world data; verify them
with `g.nearby` and an inventory or quest-counter change after looting.
`g.me["attackers"]` lists visible units that recently attacked or damaged this
character. Check it after movement and before returning from a travel or search
policy so the character does not stand idle under attack during the next model
turn.

A productive travel or search policy may be replayed against fresh live state
within the same overall policy timeout while it continues moving and has no
quest, dialog, inventory, mail, chat, or recovery side effects. This keeps the
character active while the shared inference service serves the other agents;
the repeated run sees the new position and nearby observations each time.

`explore(bearing, yards=60, stop_on_discovery=True, stop_on_attack=False)` is the terrain-aware scouting
primitive. The policy chooses the compass heading from its observations or quest
text; the navigation service resolves a reachable walkable endpoint along that
heading using terrain heights and the navigation mesh, falling back to shorter
distances or nearby headings only when the requested ray is blocked. The client
moves in bounded chunks and returns the actual heading, movement, path status,
position and any newly discovered map areas. Policies should use this instead of
inventing x/y/z points or reusing a waypoint's elevation while exploring.
`move_heading` remains available for short steps over already known same-level
ground; it reuses the current elevation and is not a substitute for `explore`.
`cast(spell, target=None, timeout=15)` accepts an observed integer spell id, a
`g.me['spellbook']` entry with an `id`, or the exact case-insensitive name of a
spell in this character's observed spellbook. A name that is not observed or
matches multiple entries is rejected; the client never guesses an unlearned
spell.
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

Visible vendors are marked with `is_vendor: true` from the client's observed NPC
flags. Policies can discover them with `g.nearby(is_vendor=True)` or
`g.visible_vendors`; `g.visible_quest_givers` likewise exposes the current
quest-giver observations. A vendor this client saw earlier remains discoverable
through `g.sightings(is_vendor=True)`, which uses only the local observation
journal. The model context also lists current vendors under
`client_state.visible_vendors`, `situation.visible_vendors`, and
`decision_brief.visible_vendors`, and remembered vendors under
`situation.known_vendors` and `decision_brief.known_vendors`.

```python
vendor = g.nearest(is_vendor=True, radius=5)
if vendor:
    result = await g.sell_item(item, vendor=vendor)
    print(result)  # sold with observed money_received, or failed with server reason
```

`sell_item(item, vendor=None, count=None)` sells all or `count` of a bag item;
omitting `vendor` uses the nearest visible vendor within 5 yards. It waits for
the server's sell result or for the observed inventory/money update and reports
server rejections such as `cant_sell_item` or `vendor_not_visible`.
`destroy_item(item, count=None)` is available when a bag slot must be cleared
without a vendor. Neither action accepts equipped items.

Repairers are creatures marked with the server's repair NPC flag. Policies can
find them with `g.visible_repairers`, `g.nearby(can_repair=True)`,
`g.nearest(can_repair=True)`, or `g.sightings(can_repair=True)` for previously
observed positions. The model context also lists `visible_repairers` and
`known_repairers`, plus any broken equipped items under `broken_equipment`.
`g.inventory` and `g.inventory_details` expose `durability`, `max_durability`
and `broken` for owned items and equipment; a broken main-hand weapon can block
spells that require a weapon.
`inventory_details` also exposes the server-reported `sell_price_copper` for
loaded item metadata so agents can identify valuable vendor trash when funding
repairs.

```python
repairer = g.nearest(can_repair=True, radius=5)
if repairer:
    result = await g.repair_items(vendor=repairer)
    print(result["repaired"], result["remaining"], result["money_spent"])
```

`repair_items(vendor=None)` repairs all damaged owned items the character can
afford. `repair_item(item, vendor=None)` repairs one equipped or bag item and is
useful for prioritizing a broken weapon. Both require a visible repairer within
5 yards and wait for observed durability and coin updates. They return
`repaired` and `remaining` lists plus `money_spent`; `no_repair_update` means the
server did not confirm any repair, commonly because the character lacks money.

`GameAPI` itself is not a Python sandbox: agent-written policies run through the
policy runtime below, which never gives them the facade or the client object.

`inventory` provides observed item GUIDs, entries, counts, durability fields and
broken flags for calling `use_item`, `sell_item` and `repair_item`.
`inventory_details` summarizes this client's equipment, aggregated bag items
with item names/quality/category and item levels, and bag slot capacity. Item
names remain empty until the client's normal item query response arrives.
`work_plan` is a detached snapshot of the agent's own durable multi-step plan,
or `None`; policies cannot mutate it, but the model can update it through its
next decision. `loot_window` is the current server-provided loot window. These
are detached copies.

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

A policy that discovers an unexpected condition may return a result with
`"result"` or `"status"` set to `"needs_replan"` (or `"replan"` / `"blocked"`)
and a `reason`. The agent runner records that request and immediately enters a
compact tactical replanning exchange; it does not treat the result as a
completed step or save a skill from it.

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

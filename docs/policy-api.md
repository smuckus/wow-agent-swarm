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

This is an interface for trusted handwritten policies, not a Python security
sandbox. The separate process runtime is still required before running untrusted
agent code. That runtime must expose only approved methods and snapshots over
its transport; it must never expose the underlying client object.

`inventory` provides observed item GUIDs and entries; `loot_window` is the current
server-provided loot window. These, too, are detached copies.

The trusted host can use `await g.dispatch(method, args, kwargs)` as an explicit
request entry point. Only `METHODS` and `SNAPSHOTS` from `wowswarm.policy.api`
are accepted. Private names, connection methods and the dispatcher itself are
rejected. This keeps method resolution separate from future runtime transport
code. It does not make unrestricted Python execution safe.

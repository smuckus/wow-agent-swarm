"""Review a history through a small read-only interface. Never execute generated Python."""

import ast
from collections import Counter

from .encounter_script import EncounterScript
from .skill_types import FIELD_DOCS, SUPPLY_DOCS, TOWN_ACTIONS, action_docs, validate
from .supplies import counts

TOWN = tuple(TOWN_ACTIONS)


def functions(source, expected):
    nodes = ast.parse(source).body
    if any(not isinstance(n, ast.FunctionDef) or n.decorator_list for n in nodes):
        raise ValueError("Only function definitions are allowed")
    if len(nodes) != len(expected) or {n.name for n in nodes} != set(expected):
        raise ValueError(f"Expected {list(expected)}")
    return {n.name: ast.get_source_segment(source, n) for n in nodes}


def town_scripts(source, *, edited=None):
    # Reuse the bounded, ready-set checked single-function interpreter.
    scripts = {}
    for name, code in functions(source, TOWN).items():
        node = ast.parse(code).body[0]
        if any(
            isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name)
            and n.value.id == "s"
            and n.attr not in {"distance", "distance_yards", "ready"}
            for n in ast.walk(node)
        ):
            raise ValueError("Town functions have only s.distance_yards and s.ready")
        node.name = "rotation"
        scripts[name] = EncounterScript(ast.unparse(node), rotation=True)
        if name == edited:
            validate(name, node.body)
    return scripts


def session(town, field):
    """Flatten all activities, including no-op decisions, without ranking them."""
    rows = list(town)
    for r in field["rounds"]:
        for key in ("prepare", "combat", "recover"):
            if key not in r:
                continue
            step = r[key]
            if key == "combat":
                outcome = "died" if not step["alive"] else "kill" if step["dead"] else "unfinished"
                start, end = r["pull"], r["end"]
                actions = step["trace"]
            else:
                outcome = step["status"]
                actions = step["actions"]
                start, end = actions[0]["before"], step["end"]
            # Older captures logged only one timer. Missing entries are unknown.
            timers = r.get("cooldowns_at_pull_ms")
            if timers is None and r.get("evocation_at_pull"):
                timers = {"Evocation": r["evocation_at_pull"]["remaining_ms"]}
            rows.append(
                dict(
                    **({"cooldowns_at_start_ms": timers} if key == "combat" and timers else {}),
                    skill=key,
                    fight=r["number"],
                    level=r["combat"]["level"] if key == "combat" else None,
                    target=f"encounter {r['number']}",
                    start=start,
                    end=end,
                    result=outcome,
                    seconds=step["seconds"],
                    actions=actions,
                )
            )
    return rows


def observed_changes(event):
    """Separate gross changes between observations from confirmed inventory deltas."""
    start, end = event["start"], event["end"]
    previous = start.copy()
    changes = Counter()
    uses = Counter()

    def observe(state):
        for field in ("hp", "power", "money"):
            if field not in state:
                continue
            if field in previous:
                diff = state[field] - previous[field]
                if diff:
                    direction = "gained" if diff > 0 else "lost"
                    changes[f"{field}_{direction}"] += abs(diff)
            previous[field] = state[field]

    for action in event["actions"]:
        if not isinstance(action, dict):
            continue
        observe(action.get("before", action))
        receipt = action.get("receipt") or {}
        if receipt.get("item") and receipt.get("result") in {"started", "launched"}:
            uses[action["command"]] += 1
    observe(end)
    result = dict(changes)
    if uses:
        result["item_uses"] = dict(uses)
    if "inventory_counts" in start and "inventory_counts" in end:
        before, after = start["inventory_counts"], end["inventory_counts"]
        result["inventory_delta"] = {
            key: after.get(key, 0) - before.get(key, 0)
            for key in sorted(before.keys() | after.keys())
            if before.get(key, 0) != after.get(key, 0)
        }
    return result


def index(sessions, *, expanded=False, deltas=True):
    rows = []

    def state(s):
        return [s[k] for k in ("hp", "power")]

    for number, events in enumerate(sessions, 1):
        for event in events:
            rows.append(
                [
                    len(rows) + 1,
                    number,
                    event["skill"],
                    event["target"],
                    round(event["seconds"], 2),
                    len(event["actions"]),
                    state(event["start"]),
                    state(event["end"]),
                    event["result"],
                ]
            )
            if deltas:
                rows[-1].append(observed_changes(event))
            if expanded:
                first = event["actions"][0]
                rows[-1].extend([event.get("level"), first["command"], first["ready"]])
    extra = ["opponent level", "first command", "ready then"] if expanded else []
    return dict(
        columns=[
            "id",
            "session",
            "skill",
            "target",
            "seconds",
            "commands",
            "before [hp,power]",
            "after [hp,power]",
            "outcome",
        ]
        + (["observed changes"] if deltas else [])
        + extra,
        history=rows,
    )


CONTRACT = {
    "navigate": "Travel to a point. move follows the route, "
    "step follows up to 20 yards. done ends navigation.",
    "quest": "Interact at a quest objective. "
    "Commands include talk, details, accept, complete (request offer), "
    "claim. done ends the interaction.",
    "browse": "Inspect a vendor. list_stock opens its inventory. done ends browsing.",
    "prepare": "Invoked before a pull. done begins the pull.",
    "combat": "Invoked to open and continue until the target or player dies. "
    "basic starts melee, closing distance as needed.",
    "recover": "Invoked between pulls. done proceeds to the next activity.",
}


def interface(name, raw=None):
    from .rotation_trial import command_docs

    info = CONTRACT[name] + " Return one command from s.ready per call."
    if name in TOWN_ACTIONS:
        return info + " s.distance_yards is in yards. " + action_docs(name)
    info += " " + FIELD_DOCS
    if raw is not None:
        info += " " + command_docs(raw, name) + "."
    if name != "combat":
        info += " " + SUPPLY_DOCS
    return info


def inspect(ids, events, offset=0):
    if offset < 0 or not ids or len(ids) > 4 or any(not 1 <= i <= len(events) for i in ids):
        raise ValueError("Read 1-4 valid record IDs with nonnegative offset")
    records = []
    for i in ids:
        event = events[i - 1]
        actions = event["actions"]
        page = actions[offset : offset + 5]
        records.append(
            dict(
                id=i,
                **(
                    {"cooldowns_at_start_ms": event["cooldowns_at_start_ms"]}
                    if "cooldowns_at_start_ms" in event
                    else {}
                ),
                skill=event["skill"],
                start=event["start"],
                end=event["end"],
                actions=page,
                next=offset + 5 if offset + 5 < len(actions) else None,
            )
        )
    return records


def unchanged(original, draft):
    return ast.dump(ast.parse(original)) == ast.dump(ast.parse(draft))


def replace_skill(sources, name, draft, raw):
    """Accept exactly one definition, then check it in its original interpreter."""
    from .encounter_script import PHASES
    from .rotation_trial import check, probe

    functions(draft, (name,))
    if unchanged(sources[name], draft):
        raise ValueError("Same code as incumbent. No behavior can change.")
    updated = {**sources, name: draft.strip()}
    town = "\n\n".join(updated[n] for n in TOWN) + "\n" if any(n in updated for n in TOWN) else ""
    field = "\n\n".join(updated[n] for n in PHASES) + "\n"
    if town:
        town_scripts(town, edited=name)
    report = (
        probe(raw, field, cycle=True)
        if name in TOWN
        else check(raw, field, cycle=True, edited=name)
    )
    if report["errors"]:
        raise ValueError("\n".join(report["errors"]))
    return town, field


def compare_decisions(original, revision, sessions, name):
    """Replay identical observations. Never impute missing inputs or later outcomes."""

    def build(source):
        if name in TOWN:
            return town_scripts(source)[name]
        return EncounterScript(source, cycle=True)

    old, new = build(original), build(revision)
    rows = []
    for event_id, event in enumerate((e for s in sessions for e in s), 1):
        if event["skill"] != name:
            continue
        for action_id, action in enumerate(event["actions"], 1):
            state = dict(ready=set(action["ready"]))
            if name in TOWN:
                state.update(distance=action["distance"])
            elif name == "combat":
                state.update(counts(event["start"].get("inventory_counts")))
                state.update(
                    hp=action["hp"] / event["start"]["max_hp"],
                    power=action["power"],
                    max_power=event["start"]["max_power"],
                    distance=action["distance"],
                    buffs=set(action["buffs"]),
                    debuffs=set(action["debuffs"]),
                    **{
                        k: action[k]
                        for k in ("casting", "combat", "enemies", "enemy_hp")
                        if k in action
                    },
                )
            else:
                before = action["before"]
                state.update(counts(before.get("inventory_counts")))
                state.update(
                    hp=before["hp"] / before["max_hp"],
                    power=before["power"],
                    max_power=before["max_power"],
                    buffs=set(before["buffs"]),
                    debuffs=set(),
                    distance=0,
                    enemies=0,
                    enemy_hp=0,
                    casting=False,
                    combat=action.get("combat", False),
                )
            phase = "combat" if name in TOWN else name
            previous = old.decide(state, phase=phase)
            if previous != action["command"]:
                raise ValueError(f"Original action mismatch at {event_id}.{action_id}")
            proposed = new.decide(state, phase=phase)
            rows.append(dict(event=event_id, step=action_id, original=previous, revision=proposed))
    return rows

"""Bounded Python subset for encounter and class rotation experiments.

Interpret a small set of statements over inert records. There is no Python
execution, object access, or binding to a game client.
"""

import ast
import operator

from .skill_types import ALIASES, FIELDS, Action
from .supplies import ITEM_COMMANDS

STATE = {
    "combat",
    "escaping",
    "hp",
    "max_hp",
    "enemy_hp",
    "level_delta",
    "attackers",
    "nearby",
    "pack",
    "distance",
    "fight_death",
    "retreat_death",
    "strike_ready",
    "shot_ready",
    "stone_ready",
    "melee_on",
    "shot_on",
}
PHASES = ("prepare", "combat", "recover")
ROTATION = set(FIELDS)
ROUTE = {"id", "length", "gain", "pressure", "exit_pressure", "detour", "climb", "death"}

CONTRACT = """Write a complete autonomous Python encounter script for this hunter after two deaths.
Output ONLY three top-level functions in one file. Implement all three fully.
You decide strategy, thresholds, rotation, breakoff and exit scoring. Aim to kill
winnable targets and survive. Reconsider each decision after every action.
1. def pull(s): before contact. Decide whether to initiate the pull. Return
'defer' to decline or one legal attack or approach command below.
2. def combat(s): in combat. Return a legal attack, approach, defense, or
'retreat' to stop attacking and request exit previews. Never 'defer' in combat.
3. def escape(s, routes): after retreat. Loop over walkable exits using
for r in routes: and compare their safety. Store a best score and best ID in
local variables. Return the chosen r.id. Return 'blocked' ONLY for no routes.
Choose again on every leg until out of combat.
Observations available in every function:
s.hp, s.max_hp (points), s.enemy_hp (fraction 0..1), s.level_delta (enemy minus you),
s.attackers (count), s.nearby (visible hostile count), s.pack (additional hostiles
near target), s.distance (yards). s.fight_death and s.retreat_death are noisy private
death probability forecasts or None if unknown. Check for None before arithmetic.
Commands are strings. Only use each under its mechanical precondition:
'attack' if s.distance <= 5, basic melee. 'approach' if s.distance > 5.
'shot' ONLY if s.shot_ready, starts ranged Auto Shot (ammo and range checked).
'strike' ONLY if s.strike_ready, queues Raptor Strike on a melee swing.
'stone' ONLY if s.stone_ready, uses defensive Stoneform.
'wait' ONLY if s.melee_on or s.shot_on, lets active attacks continue.
In escape use ONLY these route attributes: r.id, r.length (yards), r.gain
(yards away from nearest attacker), r.pressure (hostile exposure along path),
r.exit_pressure (exposure at end), r.detour (fraction), r.climb (yards),
r.death (predicted death probability, possibly None). More pressure is riskier.
Python subset: assignment to local names, if/elif/else, comparisons, is None,
and/or/not, numeric + - * /, conditional expressions, for r in routes, return.
You may use continue in the loop and float('-inf') to initialize a score.
No other calls, imports, indexing, globals, break or while.
No other attributes, no docstrings, no extra text."""


_BINARY = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_COMPARE = {
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}
_ALLOWED = (
    ast.Call,
    ast.Continue,
    ast.Assign,
    ast.AugAssign,
    ast.Return,
    ast.If,
    ast.For,
    ast.Name,
    ast.Constant,
    ast.Attribute,
    ast.Load,
    ast.Store,
    ast.UnaryOp,
    ast.USub,
    ast.Not,
    ast.BinOp,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.IfExp,
    ast.Compare,
    *_BINARY,
    *_COMPARE,
)


def _number(x):
    if type(x) not in (int, float) or not -1e12 <= x <= 1e12:
        raise ValueError("expected bounded numeric value")
    return x


def _validate(node, fields):
    error = (
        f"line {node.lineno}: invalid {type(node).__name__}"
        if hasattr(node, "lineno")
        else "invalid operation"
    )
    if not isinstance(node, _ALLOWED):
        raise ValueError(error)
    if (
        fields is not STATE
        and isinstance(node, ast.Attribute)
        and (isinstance(node.value, ast.Name) and node.value.id == "Action")
    ):
        if node.attr not in Action.__members__:
            raise ValueError(f"line {node.lineno}: unknown Action.{node.attr}")
        return
    if fields is not STATE and (
        isinstance(node, (ast.Call, ast.Continue, ast.For))
        or (isinstance(node, ast.Name) and node.id == "routes")
        or (
            isinstance(node, ast.Attribute)
            and not (isinstance(node.value, ast.Name) and node.value.id == "s")
        )
    ):
        raise ValueError(error)
    if isinstance(node, ast.Call):
        # Recognize two literal sentinel spellings. No call is dispatched.
        match node:
            case ast.Call(
                func=ast.Name(id="float"), args=[ast.Constant(value="inf" | "-inf")], keywords=[]
            ):
                return
        raise ValueError(f"{error}: only float('inf') or float('-inf') allowed")
    if isinstance(node, ast.Constant):
        if type(node.value) not in (str, bool, type(None)):
            _number(node.value)
    elif isinstance(node, ast.Attribute):
        if not isinstance(node.value, ast.Name) or node.attr not in (
            fields if node.value.id == "s" else ROUTE
        ):
            raise ValueError(f"{error} {node.attr}")
    elif isinstance(node, ast.AugAssign):
        if not isinstance(node.target, ast.Name) or node.target.id in (
            "r",
            "s",
            "routes",
            "Action",
        ):
            raise ValueError(error)
    elif isinstance(node, ast.Assign):
        if (
            len(node.targets) != 1
            or not isinstance(node.targets[0], ast.Name)
            or node.targets[0].id in ("r", "s", "routes", "Action")
        ):
            raise ValueError(error)
    elif isinstance(node, ast.For):
        if not (
            isinstance(node.target, ast.Name)
            and node.target.id == "r"
            and isinstance(node.iter, ast.Name)
            and node.iter.id == "routes"
            and not node.orelse
        ):
            raise ValueError("only for r in routes is supported")
    elif isinstance(node, ast.Return) and node.value is None:
        raise ValueError("return a command")


class EncounterScript:
    def __init__(self, source, *, rotation=False, cycle=False):
        if len(source) > 8192:
            raise ValueError("source too long")
        try:
            tree = ast.parse(source)
        except (SyntaxError, RecursionError) as exc:
            raise ValueError(str(exc)) from exc
        if sum(1 for _ in ast.walk(tree)) > 1200:
            raise ValueError("too many syntax nodes")
        signatures = {"pull": "s", "combat": "s", "escape": "s, routes"}
        single = (
            len(tree.body) == 1
            and isinstance(tree.body[0], ast.FunctionDef)
            and tree.body[0].name == "decide"
        )
        if cycle and rotation:
            raise ValueError("choose one script interface")
        if cycle:
            signatures = dict.fromkeys(PHASES, "s")
        elif rotation:
            signatures = {"rotation": "s"}
        elif single:
            signatures = {"decide": "s, routes"}
        self.functions = {}
        self.function_lines = {}
        for fn in tree.body:
            if (
                not isinstance(fn, ast.FunctionDef)
                or fn.name not in signatures
                or fn.name in self.functions
            ):
                raise ValueError(f"expected one definition each of {list(signatures)}")
            args = signatures[fn.name]
            if (
                fn.decorator_list
                or fn.returns
                or fn.type_params
                or ast.dump(fn.args) != ast.dump(ast.parse(f"def f({args}): pass").body[0].args)
            ):
                raise ValueError(f"expected def {fn.name}({args}):")
            for statement in fn.body:
                for node in ast.walk(statement):
                    _validate(node, ROTATION if cycle or rotation else STATE)
                    if isinstance(node, ast.For) and fn.name not in ("escape", "decide"):
                        raise ValueError("route previews only available in escape")
            self.functions[fn.name] = fn.body
            self.function_lines[fn.name] = fn.lineno
        if self.functions.keys() != signatures.keys():
            raise ValueError(
                f"missing definitions: {sorted(signatures.keys() - self.functions.keys())}"
            )

    def decide(self, state, routes=(), *, phase="combat"):
        if len(routes) > 8:
            raise ValueError("more than eight route previews")
        if phase in {"prepare", "recover"}:
            named = {item for item, cmd in ITEM_COMMANDS.items() if cmd in state["ready"]}
            state = dict(state, ready=set(state["ready"]) | named)
        values = {"s": state, "routes": routes}
        fuel = 4096

        def spend():
            nonlocal fuel
            fuel -= 1
            if fuel < 0:
                raise ValueError("operation budget exhausted")

        skip = object()

        def expr(n):
            spend()
            match n:
                case ast.Call():
                    return float(n.args[0].value)
                case ast.Constant(value=v):
                    return v
                case ast.Name(id=k):
                    return values[k]
                case ast.Attribute(value=ast.Name(id=k), attr=a):
                    if k == "Action":
                        return Action[a].value
                    if k == "s" and ("rotation" in self.functions or "prepare" in self.functions):
                        if a == "power_fraction":
                            return state["power"] / state["max_power"]
                        a = ALIASES.get(a, a)
                    row = values[k]
                    if k != "s" and not any(row is route for route in routes):
                        raise ValueError("expected route reference")
                    return row[a]
                case ast.UnaryOp(op=ast.Not(), operand=a):
                    return not expr(a)
                case ast.UnaryOp(op=ast.USub(), operand=a):
                    if isinstance(a, ast.Call):
                        return -expr(a)
                    return -_number(expr(a))
                case ast.BinOp(left=a, op=op, right=b):
                    return _number(_BINARY[type(op)](_number(expr(a)), _number(expr(b))))
                case ast.Compare(left=a, ops=ops, comparators=rhs):
                    left = expr(a)
                    for op, b in zip(ops, rhs, strict=True):
                        right = expr(b)
                        if not _COMPARE[type(op)](left, right):
                            return False
                        left = right
                    return True
                case ast.BoolOp(op=op, values=parts):
                    for part in parts:
                        v = expr(part)
                        if bool(v) == isinstance(op, ast.Or):
                            break
                    return v
                case ast.IfExp(test=t, body=a, orelse=b):
                    return expr(a if expr(t) else b)
            raise ValueError("invalid expression")

        def run(body):
            for n in body:
                spend()
                if isinstance(n, ast.Continue):
                    return skip
                if isinstance(n, ast.Assign):
                    values[n.targets[0].id] = expr(n.value)
                elif isinstance(n, ast.AugAssign):
                    k = n.target.id
                    values[k] = _number(
                        _BINARY[type(n.op)](_number(values[k]), _number(expr(n.value)))
                    )
                elif isinstance(n, ast.Return):
                    cmd = expr(n.value)
                    if type(cmd) is not str:
                        raise ValueError("command must be a string")
                    return cmd
                elif isinstance(n, ast.If):
                    cmd = run(n.body if expr(n.test) else n.orelse)
                    if cmd is not None:
                        return cmd
                elif isinstance(n, ast.For):
                    for r in routes:
                        values["r"] = r
                        cmd = run(n.body)
                        if cmd is skip:
                            continue
                        if cmd is not None:
                            return cmd
            return None

        try:
            if "rotation" in self.functions or "prepare" in self.functions:
                if "rotation" in self.functions:
                    if phase != "combat":
                        raise ValueError("rotation only supports combat")
                    phase = "rotation"
                result = run(self.functions[phase])
                if result not in state["ready"]:
                    raise ValueError(f"unavailable command {result!r}")
                # Keep exact-item and shortcut spellings equivalent for replay.
                return ITEM_COMMANDS.get(result, result)
            phase = "escape" if state["escaping"] else "combat" if state["combat"] else "pull"
            result = run(self.functions["decide" if "decide" in self.functions else phase])
        except (KeyError, TypeError, ArithmeticError, RecursionError) as exc:
            raise ValueError(f"invalid decision: {exc}") from exc
        if state["escaping"]:
            legal = {r["id"] for r in routes} or {"blocked"}
        else:
            legal = {
                "retreat" if state["combat"] else "defer",
                "attack" if state["distance"] <= 5 else "approach",
            }
            if state["melee_on"] or state["shot_on"]:
                legal.add("wait")
            for command in ("shot", "strike", "stone"):
                if state[command + "_ready"]:
                    legal.add(command)
        if result is skip:
            raise ValueError("continue outside for loop")
        if result not in legal:
            raise ValueError(f"illegal command {result!r}, allowed {sorted(legal)}")
        return result


def probes():
    """Synthetic interface checks for author feedback. No historical outcomes."""
    state = dict(
        combat=False,
        escaping=False,
        hp=120,
        max_hp=120,
        enemy_hp=1.0,
        level_delta=0,
        attackers=0,
        nearby=1,
        pack=0,
        distance=20,
        fight_death=0.05,
        retreat_death=None,
        strike_ready=False,
        shot_ready=True,
        stone_ready=False,
        melee_on=False,
        shot_on=False,
    )
    yield "healthy ranged pull", state, []
    yield "low HP risky pull", dict(state, hp=16, pack=2, fight_death=0.89), []
    yield "no ammunition, unknown forecasts", dict(state, shot_ready=False, fight_death=None), []
    melee = dict(state, combat=True, distance=3, attackers=1, shot_ready=False, retreat_death=0.5)
    yield "start melee, spells unavailable", melee, []
    yield "melee active, strike ready", dict(melee, melee_on=True, strike_ready=True), []
    yield "melee active, strike on cooldown", dict(melee, melee_on=True, enemy_hp=0.1), []
    yield (
        "low HP, lethal adds, exit likely safer",
        dict(melee, hp=23, attackers=3, melee_on=True, fight_death=0.9, retreat_death=0.1),
        [],
    )
    yield "combat without forecasts", dict(melee, fight_death=None, retreat_death=None), []
    escaping = dict(melee, escaping=True)
    path = dict(
        id="A", length=15, gain=11, pressure=0.2, exit_pressure=0.1, detour=0, climb=0, death=0.05
    )
    other = dict(path, id="B", pressure=0.8, exit_pressure=0.9, death=0.8)
    yield "escape, no routes", escaping, []
    yield "escape, A safer than B", escaping, [path, other]
    yield "escape, reversed order", escaping, [other, path]
    yield "escape, unknown risk", escaping, [dict(other, death=None)]


def diagnose(source):
    """Report observable behavior. No host-written decisions are inserted."""
    try:
        script = EncounterScript(source)
    except ValueError as exc:
        return [str(exc)]
    report = []
    for name, state, routes in probes():
        try:
            action = script.decide(state, routes)
        except ValueError as exc:
            action = f"error: {exc}"
        report.append(f"{name}: {action}")
    return report


def sequence(script):
    """A held-out contract test, with each command affecting the next observation.

    No damage or counterfactual survival is simulated. The health loss and
    additional attackers are scripted, as are the two successive route previews.
    """
    state = dict(
        combat=False,
        escaping=False,
        hp=107,
        max_hp=120,
        enemy_hp=1.0,
        level_delta=-1,
        attackers=0,
        nearby=1,
        pack=0,
        distance=23,
        fight_death=0.03,
        retreat_death=None,
        strike_ready=False,
        shot_ready=True,
        stone_ready=True,
        melee_on=False,
        shot_on=False,
    )
    trace = []
    routes = []
    legs = 0
    ticks = 0
    queued = False
    for _ in range(12):
        try:
            action = script.decide(state, routes)
        except ValueError as exc:
            action = f"error: {exc}"
        trace.append(dict(state=state.copy(), routes=routes, command=action))
        if action.startswith("error") or action == "defer":
            break
        if state["escaping"]:
            legs += 1
            if legs == 2:
                break
        elif action == "retreat":
            state.update(
                escaping=True, melee_on=False, shot_on=False, shot_ready=False, strike_ready=False
            )
        elif action == "stone":
            state.update(stone_ready=False)
        elif action in ("approach", "shot"):
            state.update(
                combat=True,
                distance=3,
                shot_ready=False,
                strike_ready=True,
                attackers=1,
                retreat_death=0.45,
                enemy_hp=0.85 if action == "shot" else 1,
            )
        elif action == "strike":
            queued = True
            state.update(strike_ready=False)
        elif action in ("attack", "wait"):
            if state["melee_on"]:
                ticks += 1
                state.update(enemy_hp=state["enemy_hp"] - (0.25 if queued else 0.1))
                queued = False
                if ticks >= 1:
                    state.update(attackers=3, nearby=3, hp=26, fight_death=0.87, retreat_death=0.09)
                if ticks >= 4:
                    break
            else:
                state.update(melee_on=True)
        if state["escaping"]:
            # Same geometry, alternate threats. Reusing the same exit is unsafe.
            routes = []
            for i, key in enumerate(("left", "right")):
                danger = 0.85 if i == legs else 0.04
                routes.append(
                    dict(
                        id=key,
                        length=30,
                        gain=24,
                        pressure=danger,
                        exit_pressure=danger,
                        detour=0.05,
                        climb=1,
                        death=danger,
                    )
                )
    return trace


def stress(script):
    """Sweep legal availability combinations, independent of the holdout."""
    from collections import Counter
    from itertools import product

    _, base, _ = next(probes())
    errors = Counter()
    examples = {}
    total = 0
    for hp, distance, attackers, prediction, ready, stone in product(
        (12, 60, 108), (3, 6, 18), (0, 1, 3), (None, 0.08, 0.88), (False, True), (False, True)
    ):
        for active in (False, True) if attackers and distance != 6 else (False,):
            state = dict(
                base,
                hp=hp,
                distance=distance,
                attackers=attackers,
                combat=bool(attackers),
                nearby=max(1, attackers),
                pack=max(0, attackers - 1),
                strike_ready=ready and distance == 3,
                shot_ready=ready and distance == 18 and not active,
                stone_ready=stone,
                melee_on=active and distance == 3,
                shot_on=active and distance == 18,
                fight_death=prediction,
                retreat_death=0.2 if prediction is not None and attackers else None,
            )
            total += 1
            try:
                script.decide(state)
            except ValueError as exc:
                key = str(exc)
                errors[key] += 1
                examples.setdefault(key, state)
    return dict(cases=total, invalid=sum(errors.values()), counts=dict(errors), examples=examples)

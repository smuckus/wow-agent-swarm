"""Type and command contracts for the bounded rotation and town skill language."""

import ast
from enum import StrEnum, auto

from .supplies import ITEM_COMMANDS


class Action(StrEnum):
    BASIC = auto()
    WAIT = auto()
    DONE = auto()
    EAT = auto()
    DRINK = auto()
    MOVE = auto()
    STEP = auto()
    TALK = auto()
    DETAILS = auto()
    ACCEPT = auto()
    COMPLETE = auto()
    CLAIM = auto()
    LIST_STOCK = auto()


TOWN_ACTIONS = {
    "navigate": {Action.MOVE, Action.STEP, Action.DONE},
    "quest": {
        Action.TALK,
        Action.DETAILS,
        Action.ACCEPT,
        Action.COMPLETE,
        Action.CLAIM,
        Action.DONE,
    },
    "browse": {Action.LIST_STOCK, Action.DONE},
}
FIGHT = {Action.BASIC, Action.WAIT}
OUTSIDE = {Action.DONE, Action.EAT, Action.DRINK, Action.WAIT}


class Kind(StrEnum):
    BOOL = "boolean"
    FRACTION = "fraction (0..1)"
    POINTS = "power points"
    LEGACY_POWER = "power"
    COUNT = "count"
    YARDS = "yards"
    READY = "ready"
    SELF = "self_effects"
    TARGET = "target_effects"
    SCALAR = "number"


FIELDS = {
    "hp": Kind.FRACTION,
    "enemy_hp": Kind.FRACTION,
    "power": Kind.POINTS,
    "max_power": Kind.POINTS,
    "distance": Kind.YARDS,
    "enemies": Kind.COUNT,
    "food_count": Kind.COUNT,
    "drink_count": Kind.COUNT,
    "ready": Kind.READY,
    "buffs": Kind.SELF,
    "debuffs": Kind.TARGET,
    "casting": Kind.BOOL,
    "combat": Kind.BOOL,
}
# The interpreter reads existing trace fields without changing the stored format.
ALIASES = {
    "health_fraction": "hp",
    "enemy_health_fraction": "enemy_hp",
    "power_points": "power",
    "max_power_points": "max_power",
    "distance_yards": "distance",
    "self_effects": "buffs",
    "target_effects": "debuffs",
}
FIELDS.update({name: FIELDS[key] for name, key in ALIASES.items()})
FIELDS["power_fraction"] = Kind.FRACTION
FIELDS["power"] = Kind.LEGACY_POWER
SETS = {Kind.READY, Kind.SELF, Kind.TARGET}


def actions(name):
    if name in TOWN_ACTIONS:
        return TOWN_ACTIONS[name]
    return FIGHT if name in {"rotation", "combat"} else OUTSIDE


def command_spells(name, spells, self_spells):
    if name in TOWN_ACTIONS:
        return set()
    if name in {"rotation", "combat"}:
        return set(spells)
    return set(spells).intersection(self_spells)


def action_docs(name):
    return "Built-ins: " + ", ".join(f"Action.{a.name} ('{a}')" for a in sorted(actions(name)))


SUPPLY_DOCS = (
    "Action.EAT ('eat') consumes food to restore health (HP, s.health_fraction). "
    "Action.DRINK ('drink') consumes water or juice to restore mana "
    "(s.power_points, s.power_fraction). Drinks do not restore rage. "
    "Each is in s.ready only with a supply and the corresponding resource below maximum. "
    "After starting either, the runner waits up to 31 seconds within the 40-second phase, "
    "stopping early when that resource fills. Check fresh state for the actual gain. "
    "The other resource may regenerate naturally during the wait."
)


FIELD_DOCS = (
    "Use s.health_fraction, s.enemy_health_fraction and s.power_fraction (0..1), "
    "s.power_points and s.max_power_points (points), and s.distance_yards. "
    "s.enemies is a count. s.combat (engaged) and s.casting (enemy casting) are booleans. "
    "s.self_effects is on you, s.target_effects on the enemy. "
    "Use Action members or their string values, and exact spell name strings. "
    "Guard commands with s.ready. For literal thresholds use s.power_fraction or "
    "s.power_points (integer threshold). "
    "Older names hp, enemy_hp are fractions, power and max_power are points, "
    "buffs and debuffs are self and target effects respectively."
)


def validate(name, body, *, book=(), self_spells=(), area=(), line_offset=0):
    """Check every branch before probing. Spells extend the literal command enum per build."""
    spells = set(book)
    legal = actions(name) | command_spells(name, spells, self_spells)
    if name in {"prepare", "recover"}:
        legal.update(ITEM_COMMANDS)

    def fail(node, message):
        snippet = ast.unparse(node)[:120]
        raise ValueError(f"{name} line {node.lineno - line_offset} ({snippet}): {message}")

    def strings(node, value, container):
        # String expressions carry all possible literal values, including branches.
        if not isinstance(value, frozenset):
            fail(node, f"expected command or name for {container}, got {value}")
        for item in sorted(value):
            if container == Kind.READY:
                if item not in legal:
                    fail(
                        node,
                        f"{item!r} is not a {name} command. Allowed: {sorted(map(str, legal))}",
                    )
            elif item in Action:
                fail(node, f"{item!r} is a command, not an effect. Check s.ready")
            elif item in spells and item not in area:
                # Only classify known single-receiver spells. Other observed auras
                # can come from procs, an ally or an enemy outside this spellbook.
                owner = Kind.SELF if item in self_spells else Kind.TARGET
                if owner != container:
                    fail(node, f"{item!r} is cast on the other unit. Check s.{owner}")

    def numeric(node, value):
        if isinstance(value, frozenset) or value in SETS or value == Kind.BOOL:
            fail(node, f"expected a number, got {value}")
        if value == Kind.LEGACY_POWER:
            return Kind.POINTS
        return Kind.SCALAR if type(value) in (int, float) else value

    def compatible(node, a, b):
        x, y = numeric(node, a), numeric(node, b)
        if x != y and Kind.SCALAR not in (x, y):
            fail(node, f"incompatible units {x} and {y}")
        return y if x == Kind.SCALAR else x

    def arithmetic(node, a, op, b):
        x, y = numeric(node, a), numeric(node, b)
        if isinstance(op, (ast.Add, ast.Sub)):
            return compatible(node, a, b)
        if isinstance(op, ast.Div):
            if y == Kind.SCALAR:
                return x
            if x == y:
                return Kind.FRACTION
        elif x in (Kind.SCALAR, Kind.FRACTION) or y in (Kind.SCALAR, Kind.FRACTION):
            return y if x in (Kind.SCALAR, Kind.FRACTION) else x
        fail(node, f"invalid arithmetic on {x} and {y}")

    def compare(node, left, op, right):
        if isinstance(op, (ast.In, ast.NotIn)):
            if right not in SETS:
                fail(node, "membership requires s.ready, s.self_effects or s.target_effects")
            strings(node, left, right)
            return
        if isinstance(op, (ast.Is, ast.IsNot)):
            fail(node, "use == or != for values")
        if isinstance(op, (ast.Eq, ast.NotEq)) and (
            left == right or isinstance(left, frozenset) and isinstance(right, frozenset)
        ):
            return
        unit = compatible(node, left, right)
        for literal in (left, right):
            if type(literal) not in (int, float):
                continue
            if unit == Kind.FRACTION and not 0 <= literal <= 1:
                fail(node, "fractions must be compared with values in 0..1")
            if unit == Kind.POINTS and (
                type(literal) is float or Kind.LEGACY_POWER in (left, right)
            ):
                fail(
                    node,
                    "power is in points. Use s.power_fraction for a ratio or "
                    "s.power_points for an integer threshold",
                )

    def merge(node, a, b):
        if isinstance(a, frozenset) and isinstance(b, frozenset):
            return a | b
        if a == b:
            return a
        return compatible(node, a, b)

    def expr(n, env):
        match n:
            case ast.Attribute(value=ast.Name(id="Action"), attr=key):
                return frozenset([Action[key].value])
            case ast.Attribute(attr=key):
                return FIELDS[key]
            case ast.Constant(value=v):
                if type(v) is str:
                    return frozenset([v])
                if type(v) is bool:
                    return Kind.BOOL
                if type(v) in (int, float):
                    return v
            case ast.Name(id=k):
                if k not in env:
                    fail(n, "unknown or possibly unassigned local")
                return env[k]
            case ast.Compare(left=a, ops=ops, comparators=rhs):
                left = expr(a, env)
                for op, b in zip(ops, rhs, strict=True):
                    right = expr(b, env)
                    compare(n, left, op, right)
                    left = right
                return Kind.BOOL
            case ast.BinOp(left=a, op=op, right=b):
                return arithmetic(n, expr(a, env), op, expr(b, env))
            case ast.UnaryOp(op=ast.USub(), operand=a):
                value = expr(a, env)
                return -value if type(value) in (int, float) else numeric(n, value)
            case ast.UnaryOp(op=ast.Not(), operand=a):
                condition(a, env)
                return Kind.BOOL
            case ast.BoolOp(values=parts):
                for part in parts:
                    condition(part, env)
                return Kind.BOOL
            case ast.IfExp(test=test, body=a, orelse=b):
                condition(test, env)
                return merge(n, expr(a, env), expr(b, env))
        fail(n, "unsupported value")

    def condition(node, env):
        kind = expr(node, env)
        if kind != Kind.BOOL and kind not in SETS:
            fail(node, f"expected a boolean condition, got {kind}")

    def block(statements, env):
        returned = False
        for n in statements:
            if isinstance(n, ast.Return):
                strings(n, expr(n.value, env), Kind.READY)
                returned = True
            elif isinstance(n, ast.Assign):
                env[n.targets[0].id] = expr(n.value, env)
            elif isinstance(n, ast.AugAssign):
                env[n.target.id] = arithmetic(n, expr(n.target, env), n.op, expr(n.value, env))
            elif isinstance(n, ast.If):
                condition(n.test, env)
                a, b = block(n.body, env.copy()), block(n.orelse, env.copy())
                if a is None and b is None:
                    returned = True
                elif a is None or b is None:
                    env = b if a is None else a
                else:
                    env = {k: merge(n, a[k], b[k]) for k in a.keys() & b.keys()}
        return None if returned else env

    if block(body, {}) is not None:
        fail(body[-1], "a path ends without returning a command")

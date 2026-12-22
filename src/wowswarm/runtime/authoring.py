"""Bounded, data-only programs for composing saved skills and observing live state."""

from __future__ import annotations

import json
import math
import operator
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from wowswarm.inference import ModelBackend

from .replay_protocol import SkillRef, SkillResult

if TYPE_CHECKING:
    from .scheduler import Skill

IMPLEMENTATION = "@authored/v1"
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_ROOTS = {"snapshot", "event", "inputs", "item", "result"}
_BINARY = {
    "eq": operator.eq, "ne": operator.ne, "lt": operator.lt, "le": operator.le,
    "gt": operator.gt, "ge": operator.ge, "add": operator.add, "sub": operator.sub,
}
_SPECIAL = {"count", "get", "all", "any", "not"}
_CONTROL_NAMES = {"finish", "describe_skill", "inspect_state"}
_REPLY_FIELDS = {
    "action", "args", "inputs", "reason", "reaction", "revision", "reward_index", "skill",
}

AUTHOR_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "description": {"type": "string"},
        "input_schema": {"type": "object"},
        "body": {"type": "array", "minItems": 1, "items": {"type": "object"}},
    },
    "required": ["name", "description", "input_schema", "body"],
    "additionalProperties": False,
}
AUTHOR_CONTRACT = """
Return a skill as JSON with name, description, input_schema, and body.
Use a lowercase identifier. input_schema maps argument names to type, required,
enum, minimum, or maximum. A body is a sequence of instructions:
- {"call":{"skill":"saved_name","inputs":{"parameter":EXPR}}}
- A call may add "watch":{"events":["attack_started"],"when":EXPR,"then":[INSTRUCTION]}.
  A watch tests before invoking the child and on every subscribed observation. Omit
  events for all player-visible events. If the test is true the child stops first;
  then the then block runs and returns from the wrapper without resuming the child.
  A call may also add "on_failure":[INSTRUCTION,...] to handle a needs_replan result.
  That branch can inspect {"get":["result","reason"]} and ends the enclosing body.
- {"if":EXPR,"then":[INSTRUCTION],"else":[INSTRUCTION]}; else is optional.
- {"return":{"status":"done|progress|needs_replan","reason":"short description"}}.
A failed or incomplete child result ends the body unless a watch intercepted it.

An EXPR is a scalar literal or an object with one operator. {"get":["snapshot",
"character","level"]} reads a path. Other roots are inputs, event, and item.
Missing paths yield null. {"count":[LIST_EXPRESSION,PREDICATE]} counts elements
satisfying PREDICATE, with each element accessible as item. {"all":[EXPR,...]},
{"any":[EXPR,...]}, {"not":EXPR}, and {"eq":[A,B]}, {"ne":[A,B]},
{"gt":[A,B]}, {"ge":[A,B]}, {"lt":[A,B]}, {"le":[A,B]}, {"add":[A,B]},
{"sub":[A,B]} are supported. Compare numeric levels only when they are known.

The snapshot contains the complete player-observable view, including individual
nearby rows with guid, type, level, alive, position, distance, target,
in_combat, and faction_template. Do not assume every high-level creature is
hostile. Event is null before any event and otherwise contains kind, sequence,
state_version, source, t, journal_id, and data. The attack_started event carries
data.target and data.attacker. Child skills are the only way to act.
"""


async def author_skill(backend: ModelBackend, *, goal: str, evidence: dict, skills: list[dict]):
    """Ask a model to propose a program without executing or publishing it."""
    messages = [
        {"role": "system", "content": (
            "Author a reusable World of Warcraft skill. Use the goal and recorded observations "
            "as evidence. Keep locations and entities parameterized. " + AUTHOR_CONTRACT
        )},
        {"role": "user", "content": json.dumps({
            "goal": goal, "evidence": evidence, "available_children": skills,
        }, ensure_ascii=False)},
    ]
    for attempt in range(3):
        reply = await backend.complete(messages)
        try:
            return validate_definition(json.loads(reply.content))
        except ValueError as exc:
            if attempt == 2:
                raise
            messages.extend((
                {"role": "assistant", "content": reply.content},
                {"role": "user", "content": f"Revise the definition. Validation failed: {exc}"},
            ))



def _check_expression(value, depth=0):
    if depth > 16:
        raise ValueError("expression nesting exceeds 16")
    if type(value) in (str, int, float, bool, type(None)):
        return
    if not isinstance(value, dict) or len(value) != 1:
        raise ValueError("an expression needs one known operator")
    op, arguments = next(iter(value.items()))
    if op == "not":
        _check_expression(arguments, depth + 1)
        return
    if op not in _BINARY.keys() | _SPECIAL or not isinstance(arguments, list) or not arguments:
        raise ValueError(f"invalid expression: {op}")
    if op == "get":
        if (
            len(arguments) < 2 or len(arguments) > 16
            or not isinstance(arguments[0], str) or arguments[0] not in _ROOTS
            or any(type(key) not in (str, int) for key in arguments[1:])
        ):
            raise ValueError("get must name a supported root and a data path")
        return
    if op in _BINARY.keys() | {"count"} and len(arguments) != 2:
        raise ValueError(f"{op} requires two operands")
    for argument in arguments:
        _check_expression(argument, depth + 1)


def validate_definition(definition: dict) -> dict:
    """Reject unsupported programs before their definitions can enter the library."""
    if not isinstance(definition, dict) or definition.keys() != AUTHOR_SCHEMA["properties"].keys():
        raise ValueError("a skill requires name, description, input_schema, and body")
    name = definition["name"]
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name in _CONTROL_NAMES:
        raise ValueError("invalid authored skill name")
    if not isinstance(definition["description"], str) or not definition["description"].strip():
        raise ValueError("an authored skill needs a description")
    schema = definition["input_schema"]
    if not isinstance(schema, dict) or any(
        not isinstance(key, str) or key in _REPLY_FIELDS or not _NAME.fullmatch(key)
        or not isinstance(spec, dict)
        or not isinstance(spec.get("type"), str)
        or spec["type"] not in {"string", "integer", "number", "boolean"}
        or ("required" in spec and type(spec["required"]) is not bool)
        or set(spec) - {"type", "required", "enum", "minimum", "maximum", "description"}
        or ("enum" in spec and not isinstance(spec["enum"], list))
        or any(
            key in spec and type(spec[key]) not in (int, float) for key in ("minimum", "maximum")
        )
        for key, spec in schema.items()
    ):
        raise ValueError("invalid authored input schema")
    _validate_body(definition["body"])
    serialized = json.dumps(definition, allow_nan=False, sort_keys=True)
    if len(serialized.encode()) > 16384:
        raise ValueError("authored definition is too large")
    return json.loads(serialized)


def _validate_body(body, depth=0):
    if depth > 8 or not isinstance(body, list) or not 1 <= len(body) <= 16:
        raise ValueError("invalid authored instruction sequence")
    for instruction in body:
        if not isinstance(instruction, dict):
            raise ValueError("an authored instruction must be an object")
        match instruction:
            case {"call": child, **options} if not set(options) - {"watch", "on_failure"}:
                if (
                    not isinstance(child, dict)
                    or child.keys() not in ({"skill", "inputs"}, {"skill", "inputs", "revision"})
                    or not isinstance(child["skill"], str) or not _NAME.fullmatch(child["skill"])
                    or not isinstance(child["inputs"], dict)
                    or ("revision" in child and not isinstance(child["revision"], str))
                ):
                    raise ValueError("invalid saved child call")
                for expression in child["inputs"].values():
                    _check_expression(expression)
                if "on_failure" in options:
                    _validate_body(options["on_failure"], depth + 1)
                if "watch" in options:
                    watch = options["watch"]
                    if (
                        not isinstance(watch, dict)
                        or watch.keys() not in ({"when", "then"}, {"events", "when", "then"})
                    ):
                        raise ValueError("invalid child watch")
                    kinds = watch.get("events")
                    if "events" in watch and (
                        not isinstance(kinds, list) or not 1 <= len(kinds) <= 16
                        or any(not isinstance(kind, str) or not _NAME.fullmatch(kind)
                               for kind in kinds)
                    ):
                        raise ValueError("invalid watch event kinds")
                    _check_expression(watch["when"])
                    _validate_body(watch["then"], depth + 1)
            case {"if": condition, "then": yes, **options} if not set(options) - {"else"}:
                _check_expression(condition)
                _validate_body(yes, depth + 1)
                if "else" in options:
                    _validate_body(options["else"], depth + 1)
            case {"return": {"status": status, "reason": reason}} if (
                len(instruction) == 1 and len(instruction["return"]) == 2
                and isinstance(reason, str) and len(reason) <= 500
            ):
                SkillResult(status, reason)
            case _:
                raise ValueError("unknown authored instruction")


def child_calls(body):
    """Yield calls in all branches, for publication-time dependency pinning."""
    for instruction in body:
        if "call" in instruction:
            yield instruction["call"]
            if "watch" in instruction:
                yield from child_calls(instruction["watch"]["then"])
            yield from child_calls(instruction.get("on_failure", ()))
        elif "if" in instruction:
            yield from child_calls(instruction["then"])
            yield from child_calls(instruction.get("else", ()))


def evaluate(expression, scope):
    fuel = 20000

    def run(value, values):
        nonlocal fuel
        fuel -= 1
        if fuel < 0:
            raise ValueError("authored expression exceeded its operation budget")
        if not isinstance(value, dict):
            return value
        op, args = next(iter(value.items()))
        if op == "get":
            result = values.get(args[0])
            for key in args[1:]:
                if isinstance(result, Mapping):
                    result = result.get(key)
                elif (
                    isinstance(result, (list, tuple)) and type(key) is int
                    and 0 <= key < len(result)
                ):
                    result = result[key]
                else:
                    return None
            return result
        if op == "count":
            rows = run(args[0], values)
            return sum(run(args[1], {**values, "item": row}) is True for row in rows) if (
                isinstance(rows, (list, tuple))
            ) else 0
        if op == "not":
            return run(args, values) is False
        if op == "all":
            return all(run(arg, values) is True for arg in args)
        if op == "any":
            return any(run(arg, values) is True for arg in args)
        left, right = (run(arg, values) for arg in args)
        if op in {"eq", "ne"}:
            scalar = {str, bool, int, float, type(None)}
            if type(left) not in scalar or type(right) not in scalar:
                return False
            equal = left == right and type(left) is type(right)
            return equal if op == "eq" else not equal
        if type(left) not in (int, float) or type(right) not in (int, float):
            return None
        result = _BINARY[op](left, right)
        return None if type(result) is float and not math.isfinite(result) else result

    return run(expression, scope)


def _event_view(event):
    if event is None:
        return None
    return {
        key: getattr(event, key) for key in (
            "kind", "sequence", "state_version", "source", "t", "schema_version",
            "journal_id", "data",
        )
    }


def bind_authored(definition: dict) -> Skill:
    from .scheduler import Skill

    async def run(context):
        async def execute(body, event=None, failed_child=None):
            last_result = SkillResult("done")
            for instruction in body:
                if "return" in instruction:
                    return SkillResult(**instruction["return"]), True
                scope = {
                    "snapshot": context.snapshot(radius=None),
                    "inputs": context.inputs,
                    "event": _event_view(event),
                    "result": (
                        {"status": failed_child.status, "reason": failed_child.reason}
                        if failed_child is not None else None
                    ),
                }
                if "if" in instruction:
                    branch = "then" if evaluate(instruction["if"], scope) is True else "else"
                    last_result, stopped = await execute(
                        instruction.get(branch, ()), event, failed_child,
                    )
                    if stopped or last_result.status != "done":
                        return last_result, stopped
                    continue
                child = instruction["call"]
                ref = SkillRef(child["skill"], child["revision"])
                args = {key: evaluate(expr, scope) for key, expr in child["inputs"].items()}
                if watch := instruction.get("watch"):
                    def matches(snapshot, observed, original=scope, condition=watch["when"]):
                        live = {**original, "snapshot": snapshot, "event": _event_view(observed)}
                        return evaluate(condition, live) is True

                    result, triggered, observed = await context.watch_call(
                        ref, matches, watch.get("events"), args,
                    )
                    if triggered:
                        fallback, _ = await execute(watch["then"], observed)
                        return fallback, True
                else:
                    result, _, _ = await context.watch_call(ref, None, None, args)
                if result.status == "needs_replan" and "on_failure" in instruction:
                    fallback, _ = await execute(instruction["on_failure"], event, result)
                    return fallback, True
                if result.status != "done":
                    return result, True
                last_result = result
            return last_result, False

        result, _ = await execute(definition["body"], context.cause)
        return result

    return Skill(definition["name"], run, interruptible=True, timeout=120)

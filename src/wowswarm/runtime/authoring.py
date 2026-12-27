"""Bounded, data-only programs for composing saved skills and observing live state."""

from __future__ import annotations

import json
import math
import operator
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING

from wowswarm.client.events import OBSERVATION_KINDS
from wowswarm.inference import ModelBackend

from .hypothesis import EVENT_FIELDS, METRICS, validate_hypothesis
from .replay_protocol import SkillRef, SkillResult
from .skill_effects import EFFECT_SCHEMA, authored_effects

if TYPE_CHECKING:
    from .scheduler import Skill

IMPLEMENTATION = "@authored/v1"
_NAME_PATTERN = "[a-z][a-z0-9_]{0,63}"
_NAME = re.compile(_NAME_PATTERN)
_ROOTS = {"snapshot", "event", "inputs", "item", "result"}
_BINARY = {
    "eq": operator.eq,
    "ne": operator.ne,
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
    "add": operator.add,
    "sub": operator.sub,
}
_SPECIAL = {"count", "get", "all", "any", "not"}
_CONTROL_NAMES = {"finish", "describe_skill", "inspect_state", "remember_social"}
_REPLY_FIELDS = {
    "action",
    "intention",
    "intention_mode",
    "stance",
    "args",
    "inputs",
    "reason",
    "reaction",
    "revision",
    "reward_index",
    "skill",
}

_GUIDANCE_FIELDS = ("episode_observation", "when_to_use", "how_to_use")
_INPUT_TYPES = ("string", "integer", "number", "boolean")
_INPUT_FIELDS = {
    "type": {"enum": list(_INPUT_TYPES)},
    "required": {"type": "boolean"},
    "enum": {"type": "array"},
    "minimum": {"type": "number"},
    "maximum": {"type": "number"},
    "description": {"type": "string"},
}
_DRAFT_LIMIT = 16_384
_BODY_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "maxItems": 16,
    "items": {"$ref": "#/$defs/instruction"},
}
_EXPRESSION_SCHEMA = {"type": ["string", "number", "boolean", "null", "object"]}


def _closed_object(properties: dict, *required: str) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_INSTRUCTION_DEFS = {
    "instruction": {
        "oneOf": [
            _closed_object(
                {
                    "call": _closed_object(
                        {
                            "skill": {"type": "string"},
                            "inputs": {
                                "type": "object",
                                "additionalProperties": _EXPRESSION_SCHEMA,
                            },
                            "revision": {"type": "string"},
                        },
                        "skill",
                        "inputs",
                    ),
                    "watch": _closed_object(
                        {
                            "events": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 16,
                                "items": {"enum": sorted(OBSERVATION_KINDS)},
                            },
                            "when": _EXPRESSION_SCHEMA,
                            "then": _BODY_SCHEMA,
                        },
                        "when",
                        "then",
                    ),
                    "on_failure": _BODY_SCHEMA,
                },
                "call",
            ),
            _closed_object(
                {
                    "if": _EXPRESSION_SCHEMA,
                    "then": _BODY_SCHEMA,
                    "else": _BODY_SCHEMA,
                },
                "if",
                "then",
            ),
            _closed_object(
                {
                    "return": _closed_object(
                        {
                            "status": {"enum": ["done", "progress", "needs_replan"]},
                            "reason": {"type": "string", "maxLength": 500},
                        },
                        "status",
                        "reason",
                    )
                },
                "return",
            ),
        ]
    },
}

AUTHOR_SCHEMA = {
    "$defs": _INSTRUCTION_DEFS,
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "description": {"type": "string"},
        "input_schema": {
            "type": "object",
            "propertyNames": {
                "pattern": f"^{_NAME_PATTERN}$",
                "not": {"enum": sorted(_REPLY_FIELDS)},
            },
            "additionalProperties": {
                "type": "object",
                "properties": _INPUT_FIELDS,
                "required": ["type"],
                "additionalProperties": False,
            },
        },
        "body": _BODY_SCHEMA,
        "effects": EFFECT_SCHEMA,
        "hypothesis": _closed_object(
            {
                "claim": {"type": "string", "minLength": 1, "maxLength": 240},
                "evidence": {
                    "oneOf": [
                        _closed_object({"kind": {"const": "sustained_escape"}}, "kind"),
                        _closed_object(
                            {
                                "kind": {"const": "target_nearby"},
                                "input": {"type": "string"},
                                "within_yards": {
                                    "type": "number",
                                    "exclusiveMinimum": 0,
                                    "maximum": 130,
                                },
                            },
                            "kind",
                            "input",
                            "within_yards",
                        ),
                        _closed_object(
                            {
                                "kind": {"const": "event"},
                                "input": {"type": "string"},
                                "event": {"enum": list(EVENT_FIELDS)},
                                "field": {"type": "string"},
                            },
                            "kind",
                            "input",
                            "event",
                            "field",
                        ),
                    ]
                },
                "metric": {"enum": list(METRICS)},
                "minimum_improvement": {"type": "number", "exclusiveMinimum": 0, "maximum": 10000},
            },
            "claim",
            "evidence",
            "metric",
            "minimum_improvement",
        ),
        "guidance": {
            "type": "object",
            "properties": {
                field: {"type": "string", "minLength": 1, "maxLength": 160}
                for field in _GUIDANCE_FIELDS
            },
            "required": list(_GUIDANCE_FIELDS),
            "additionalProperties": False,
        },
    },
    "required": ["name", "description", "input_schema", "body", "guidance"],
    "additionalProperties": False,
}
WORKSPACE_SCHEMA = {
    "$defs": _INSTRUCTION_DEFS,
    "type": "object",
    "properties": {
        "entry_skill": {"type": "string"},
        "edits": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "items": {key: value for key, value in AUTHOR_SCHEMA.items() if key != "$defs"},
        },
    },
    "required": ["entry_skill", "edits"],
    "additionalProperties": False,
}

WORKSPACE_DRAFT_TOKENS = 1200


AUTHOR_CONTRACT = """
Return a skill as JSON with name, description, input_schema, body, and guidance.
For a new skill declare up to three observable effects, e.g.
"effects":[{"kind":"sighted","input":"enemy"}]
where enemy is a declared argument. For a starter revision omit effects to inherit them.
These immediate checks are separate from the improvement hypothesis.
Guidance is three short strings. episode_observation states what actually happened
in the supplied evidence. when_to_use describes comparable conditions the player
can observe now. how_to_use explains what inputs to supply and what the skill
attempts. Keep each under 160 characters. Do not imply this proposal was tested.
Prefer input names that can be exercised with the recorded action arguments.
Start with one skill and the simplest sequence of existing calls that changes
the failed behavior. Use the exact child names and arguments in available_children.
A successful child call already completes before the next instruction runs.
Use a watch only to interrupt a call while it is still running.
An if guard must evaluate to boolean true. A list is not a boolean test. Nearby
entities are at snapshot.nearby with name, guid, distance in yards and alive.
The character position has coordinates, no distance to a target. This expression
checks whether a nearby entity has the name supplied in the target input:
{"gt":[{"count":[{"get":["snapshot","nearby"]},{"eq":[{"get":["item","name"]},{"get":["inputs","target"]}]}]},0]}
Use return done when a read-only guard independently establishes the effect.
Otherwise call the relevant child or return needs_replan. Handle a failed child
with on_failure. A watch evaluates fresh observations while the child is running.
Use a lowercase identifier. input_schema is a flat argument map, for example
{"heading":{"type":"string","required":true},"yards":{"type":"number","minimum":1}}.
Use {} when there are no inputs. Each argument requires a type from string, integer,
number, or boolean. Optional fields are required (boolean), enum (array), numeric
minimum and maximum, and description (string). A body is a sequence of instructions:
- {"call":{"skill":"saved_name","inputs":{"target":{"get":["inputs","target"]}}}}
  This passes the wrapper's target argument to the child. "target" alone is a literal.
  Add a revision inside call to keep an exact child pin. Omit revision to pin the
  current saved revision on publication. Changing a child pin requires a new
  parent revision. Preserve unrelated behavior when revising a saved skill.
- A call may add "watch":{"events":["attack_started"],"when":EXPR,"then":[INSTRUCTION]}.
  Put watch next to call, at the instruction level. It tests before invoking the
  child and on every subscribed observation. Omit
  events for all player-visible events. If the test is true the child stops first;
  then the then block runs and returns from the wrapper without resuming the child.
  A call may also add a sibling "on_failure":[INSTRUCTION,...] for needs_replan.
  That branch can inspect {"get":["result","reason"]} and ends the enclosing body.
- {"if":EXPR,"then":[INSTRUCTION],"else":[INSTRUCTION]}; else is optional.
- {"return":{"status":"done|progress|needs_replan","reason":"literal short description"}}.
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
in_combat, faction_template, bearing, and static_faction_reaction when known.
Static reaction comes from client faction data and does not guarantee aggro.
When enabled, snapshot.control includes stance, recent_traversed_positions (x,y,z),
and route details during movement (remaining_yards, direct_yards, exposed_to
creature GUIDs). Check current observations before relying on a past exit.
Event is null before any event and otherwise contains kind, sequence,
state_version, source, t, journal_id, and data. The attack_started event carries
data.target and data.attacker. Child skills are the only way to act.
"""


async def author_skill(backend: ModelBackend, *, goal: str, evidence: dict, skills: list[dict]):
    """Ask a model to propose a program without executing or publishing it."""
    return await _propose(backend, goal, evidence, skills, workspace=False)


async def author_workspace(
    backend: ModelBackend,
    *,
    goal: str,
    evidence: dict,
    skills: list[dict],
    reserved_names: frozenset[str] = frozenset(),
    existing_entries: frozenset[str] = frozenset(),
    starter_inputs: dict[str, dict] | None = None,
    rejected_drafts: list[dict] | None = None,
    check_workspace: Callable[[dict], Awaitable[None]] | None = None,
) -> dict:
    """Ask for a group of related file edits and an entry skill for their trial."""
    return await _propose(
        backend,
        goal,
        evidence,
        skills,
        workspace=True,
        reserved_names=reserved_names,
        existing_entries=existing_entries,
        starter_inputs=starter_inputs,
        rejected_drafts=rejected_drafts,
        check_workspace=check_workspace,
    )


async def _propose(
    backend,
    goal,
    evidence,
    skills,
    *,
    workspace,
    reserved_names=frozenset(),
    existing_entries=frozenset(),
    starter_inputs=None,
    rejected_drafts=None,
    check_workspace=None,
):
    instructions = (
        "Author reusable World of Warcraft skills. Use the goal and recorded observations "
        "as evidence. Keep locations and entities parameterized. " + AUTHOR_CONTRACT
    )
    starter_inputs = starter_inputs or {}
    if workspace:
        instructions += (
            "\nReturn one object with entry_skill and edits. Include only changed skill "
            "definitions in edits, up to four. Prefer one small edit. Use compact JSON and "
            "omit optional fields you do not need. Set entry_skill to the name of one of those "
            "edits or a name in existing_authored_entries. Built-in skills are available as "
            "child calls. Use child names without per-call revisions. The trial resolves names "
            "in one Git commit. "
            "Choose an entry through which the recorded episode exercises every edit. "
            "A skill listed in starter_input_contracts may be revised under its own name. "
            "It inherits the listed input contract, so supply an empty input_schema for it. "
            "To call its shipped implementation from the same name, use a normal child call "
            "to that name. To call any shipped implementation directly, use revision starter. "
            "Other recursive calls are invalid. For a revision, put a hypothesis on the entry "
            "edit: claim, evidence, metric, and minimum_improvement. Use "
            "{kind: sustained_escape} when the skill should end combat alive and stay clear "
            "for five seconds after return. It needs no public inputs. Other forms are "
            "{kind: target_nearby, input: ARG, within_yards: N} and "
            "{kind: event, event: KIND, field: FIELD, input: ARG}. ARG names a public input. "
            "For fight, use {kind: event, event: target_defeated, field: target, input: target}. "
            "Proximity cannot prove a fight. Finish the opponent using a call to the shipped "
            "fight if needed. Spell damage alone also requires the same opponent's defeat. "
            "Metric completion requires a one-point gain, "
            "meaning only the candidate met the evidence. For elapsed_seconds, "
            "displacement_yards or health_lost both runs must meet the evidence, and a lower "
            "value is better. Use the live observations, not the skill's return text."
        )
    messages = [
        {"role": "system", "content": instructions},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "goal": goal,
                    "evidence": evidence,
                    "available_children": skills,
                    **(
                        {"reserved_built_in_names": sorted(reserved_names)}
                        if reserved_names
                        else {}
                    ),
                    **(
                        {"existing_authored_entries": sorted(existing_entries)[:64]}
                        if workspace
                        else {}
                    ),
                    **({"starter_input_contracts": starter_inputs} if starter_inputs else {}),
                    **({"hypothesis_event_fields": EVENT_FIELDS} if workspace else {}),
                },
                ensure_ascii=False,
            ),
        },
    ]
    for attempt in range(3):
        reply = (
            await backend.complete(messages, max_tokens=WORKSPACE_DRAFT_TOKENS)
            if workspace
            else await backend.complete(messages)
        )
        try:
            if reply.finish_reason == "length":
                raise ValueError("Draft hit the output limit. Use compact JSON and fewer edits.")
            proposal = json.loads(reply.content)
            if workspace:
                if (
                    not isinstance(proposal, dict)
                    or proposal.keys() != {"entry_skill", "edits"}
                    or not isinstance(proposal["entry_skill"], str)
                    or not _NAME.fullmatch(proposal["entry_skill"])
                    or not isinstance(proposal["edits"], list)
                    or not 1 <= len(proposal["edits"]) <= 4
                ):
                    raise ValueError("a workspace proposal needs an entry and up to four edits")
                edits = [
                    validate_definition(
                        edit,
                        path=f"edits[{index}].",
                        inherited_inputs=starter_inputs.get(edit.get("name"))
                        if isinstance(edit, dict) and isinstance(edit.get("name"), str)
                        else None,
                    )
                    for index, edit in enumerate(proposal["edits"])
                ]
                for index, edit in enumerate(edits):
                    _check_proposed_bindings(edit, f"edits[{index}].body")
                edited_names = {edit["name"] for edit in edits}
                if len(edited_names) != len(edits):
                    raise ValueError("each edited skill must have a unique name")
                shadowed = edited_names & reserved_names
                if shadowed:
                    names = ", ".join(sorted(shadowed))
                    raise ValueError(f"Use new names for wrappers around built-in skills: {names}")
                entry = proposal["entry_skill"]
                if entry not in edited_names | existing_entries:
                    choices = ", ".join(sorted(edited_names))
                    raise ValueError(
                        f"entry_skill {entry!r} is not in the authored workspace. "
                        f"Choose one of these edited skills: {choices}, or supply an authored "
                        "definition for the entry skill."
                    )
            else:
                edits = [validate_definition(proposal)]
            if any("guidance" not in edit for edit in edits):
                raise ValueError("include the three guidance fields for the planner")
            if workspace:
                checked = {"entry_skill": proposal["entry_skill"], "edits": edits}
                if check_workspace is not None:
                    await check_workspace(checked)
                return checked
            return edits[0]
        except ValueError as exc:
            if rejected_drafts is not None:
                rejected_drafts.append(
                    {
                        "attempt": attempt + 1,
                        "error": str(exc)[:1024],
                        "content": reply.content[:_DRAFT_LIMIT],
                        "truncated": len(reply.content) > _DRAFT_LIMIT,
                    }
                )
            if attempt == 2:
                raise
            if reply.finish_reason != "length":
                messages.append({"role": "assistant", "content": reply.content})
            messages.append(
                {
                    "role": "user",
                    "content": f"Revise the definition. Validation failed: {exc}",
                }
            )


def _check_proposed_bindings(edit: dict, path: str) -> None:
    schema = edit["input_schema"]
    used = set()

    def check(value, location):
        if isinstance(value, list):
            for index, member in enumerate(value):
                check(member, f"{location}[{index}]")
        elif isinstance(value, dict):
            getter = value.get("get")
            if value.keys() == {"get"} and isinstance(getter, list) and getter[:1] == ["inputs"]:
                name = getter[1]
                if name not in schema:
                    raise ValueError(f"{location}.get refers to undeclared input {name!r}")
                used.add(name)
            for key, member in value.items():
                if key != "return":
                    check(member, f"{location}.{key}")
        elif isinstance(value, str) and value.startswith("inputs.") and value[7:] in schema:
            name = value[7:]
            raise ValueError(
                f'{location} passes literal {value!r}. Use {{"get":["inputs","{name}"]}} '
                "to read the argument."
            )

    check(edit["body"], path)
    for name, spec in schema.items():
        if spec.get("required") and name not in used:
            raise ValueError(
                f'{path} does not read required input {name!r}. Use {{"get":["inputs","{name}"]}} '
                "where needed, or remove the unused input."
            )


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
            len(arguments) < 2
            or len(arguments) > 16
            or not isinstance(arguments[0], str)
            or arguments[0] not in _ROOTS
            or any(type(key) not in (str, int) for key in arguments[1:])
        ):
            raise ValueError("get must name a supported root and a data path")
        return
    if op in _BINARY.keys() | {"count"} and len(arguments) != 2:
        raise ValueError(f"{op} requires two operands")
    for argument in arguments:
        _check_expression(argument, depth + 1)


def _validate_input_schema(schema, path: str) -> None:
    if not isinstance(schema, dict):
        raise ValueError(f"{path} must be an object mapping argument names to specs")
    for name, spec in schema.items():
        field = f"{path}[{str(name)[:64]!r}]"
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(f"{field} must use a lowercase argument identifier")
        if name in _REPLY_FIELDS:
            raise ValueError(f"{field} is reserved by the planner response")
        if not isinstance(spec, dict):
            raise ValueError(f"{field} must be an object with a type")
        if spec.get("type") not in _INPUT_TYPES:
            raise ValueError(f"{field}.type must be one of {', '.join(_INPUT_TYPES)}")
        if unknown := spec.keys() - _INPUT_FIELDS.keys():
            raise ValueError(f"{field}[{str(min(unknown, key=str))[:64]!r}] is unsupported")
        for key, types, label in (
            ("required", (bool,), "a boolean"),
            ("enum", (list,), "an array"),
            ("minimum", (int, float), "a number"),
            ("maximum", (int, float), "a number"),
            ("description", (str,), "a string"),
        ):
            if key in spec and type(spec[key]) not in types:
                raise ValueError(f"{field}.{key} must be {label}")


def validate_definition(
    definition: dict,
    *,
    path: str = "",
    inherited_inputs: dict | None = None,
) -> dict:
    """Reject unsupported programs before their definitions can enter the library."""
    required = {"name", "description", "body"}
    if (
        not isinstance(definition, dict)
        or not required <= definition.keys() <= AUTHOR_SCHEMA["properties"].keys()
    ):
        raise ValueError("a skill requires name, description, input_schema, and body")
    name = definition["name"]
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name in _CONTROL_NAMES:
        raise ValueError("invalid authored skill name")
    if not isinstance(definition["description"], str) or not definition["description"].strip():
        raise ValueError("an authored skill needs a description")
    if "input_schema" not in definition:
        raise ValueError(f"{path}input_schema is required")
    if inherited_inputs is None:
        _validate_input_schema(definition["input_schema"], f"{path}input_schema")
    else:
        if not isinstance(definition["input_schema"], dict):
            raise ValueError(f"{path}input_schema must be an object")
        definition = {**definition, "input_schema": inherited_inputs}
    if "guidance" in definition:
        guidance = definition["guidance"]
        if (
            not isinstance(guidance, dict)
            or guidance.keys() != set(_GUIDANCE_FIELDS)
            or any(
                not isinstance(value, str) or not value.strip() or len(value) > 160
                for value in guidance.values()
            )
        ):
            raise ValueError("invalid authored skill guidance")
    _validate_body(definition["body"], path=f"{path}body")
    authored_effects(definition)
    if "hypothesis" in definition:
        validate_hypothesis(definition["hypothesis"], definition["input_schema"])
    serialized = json.dumps(definition, allow_nan=False, sort_keys=True)
    if len(serialized.encode()) > 16384:
        raise ValueError("authored definition is too large")
    return json.loads(serialized)


def _validate_body(body, depth=0, *, path):
    if depth > 8 or not isinstance(body, list) or not 1 <= len(body) <= 16:
        raise ValueError(f"{path} must contain 1–16 instructions within the nesting limit")
    for index, instruction in enumerate(body):
        location = f"{path}[{index}]"
        if not isinstance(instruction, dict):
            raise ValueError(f"{location} must be an instruction object")
        match instruction:
            case {"call": child, **options} if not set(options) - {"watch", "on_failure"}:
                if (
                    not isinstance(child, dict)
                    or child.keys() not in ({"skill", "inputs"}, {"skill", "inputs", "revision"})
                    or not isinstance(child["skill"], str)
                    or not _NAME.fullmatch(child["skill"])
                    or not isinstance(child["inputs"], dict)
                    or ("revision" in child and not isinstance(child["revision"], str))
                ):
                    raise ValueError(f"{location}.call requires a skill name and inputs object")
                for expression in child["inputs"].values():
                    _check_expression(expression)
                if "on_failure" in options:
                    _validate_body(options["on_failure"], depth + 1, path=f"{location}.on_failure")
                if "watch" in options:
                    watch = options["watch"]
                    if not isinstance(watch, dict) or watch.keys() not in (
                        {"when", "then"},
                        {"events", "when", "then"},
                    ):
                        raise ValueError(f"{location}.watch must include when and then")
                    kinds = watch.get("events")
                    if "events" in watch and (
                        not isinstance(kinds, list)
                        or not 1 <= len(kinds) <= 16
                        or any(
                            not isinstance(kind, str) or not _NAME.fullmatch(kind) for kind in kinds
                        )
                    ):
                        raise ValueError(f"{location}.watch.events requires a nonempty event list")
                    if unknown := sorted(set(kinds or ()) - OBSERVATION_KINDS):
                        raise ValueError(
                            f"{location}.watch.events contains unknown events {unknown}"
                        )
                    _check_expression(watch["when"])
                    _validate_body(watch["then"], depth + 1, path=f"{location}.watch.then")
            case {"if": condition, "then": yes, **options} if not set(options) - {"else"}:
                _check_expression(condition)
                _validate_body(yes, depth + 1, path=f"{location}.then")
                if "else" in options:
                    _validate_body(options["else"], depth + 1, path=f"{location}.else")
            case {"return": {"status": status, "reason": reason}} if (
                len(instruction) == 1
                and len(instruction["return"]) == 2
                and isinstance(reason, str)
                and len(reason) <= 500
            ):
                SkillResult(status, reason)
            case _:
                if "watch" in instruction and "call" not in instruction:
                    raise ValueError(f"{location}.watch must be next to call in the same object")
                keys = ", ".join(sorted(instruction))
                raise ValueError(f"{location} must contain call, if, or return. Found: {keys}")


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
                    isinstance(result, (list, tuple))
                    and type(key) is int
                    and 0 <= key < len(result)
                ):
                    result = result[key]
                else:
                    return None
            return result
        if op == "count":
            rows = run(args[0], values)
            return (
                sum(run(args[1], {**values, "item": row}) is True for row in rows)
                if (isinstance(rows, (list, tuple)))
                else 0
            )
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
        key: getattr(event, key)
        for key in (
            "kind",
            "sequence",
            "state_version",
            "source",
            "t",
            "schema_version",
            "journal_id",
            "data",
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
                        if failed_child is not None
                        else None
                    ),
                }
                if "if" in instruction:
                    branch = "then" if evaluate(instruction["if"], scope) is True else "else"
                    last_result, stopped = await execute(
                        instruction.get(branch, ()),
                        event,
                        failed_child,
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
                        ref,
                        matches,
                        watch.get("events"),
                        args,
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

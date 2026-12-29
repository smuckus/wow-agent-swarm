"""Lazy bindings for the CPU planner and direct grounding of adviser calls."""

from itertools import islice

from wowswarm.reference.matching import numeric_reference, ranked_name_matches
from wowswarm.runtime.context import quest_labels
from wowswarm.runtime.library import validate_skill_inputs

from .planner_targets import ENTITY_ACTIONS, OPTIONAL_ENTITY_ACTIONS, resolve_target, target_options
from .quest_skills import carried_item, equipment_slot, self_target


# Keep the built-in signatures available even when full cards exceed the context budget.
def skill_signatures(specs) -> str:
    return ", ".join(
        f"{name}("
        + ", ".join(
            key if schema.get("required") else f"{key}?"
            for key, schema in spec["input_schema"].items()
        )
        + ")"
        for name, spec in specs.items()
    )


def adviser_fields(spec):
    # Resolve titles against the live quest log when that step becomes current.
    fields = spec["input_schema"].copy()
    if "quest" in fields:
        fields["quest"] = dict(fields["quest"], type=["integer", "string"])
    return fields


def item_bindings(state, *, limit=64):
    """One round per target, including untargeted activations before entity pairs."""
    tools = {i["entry"]: i for i in state.get("inventory", ()) if i.get("activation")}
    if not tools:
        return

    def pairs():
        for item in tools.values():
            yield item, None
        for unit in sorted(state["nearby"], key=lambda u: u.get("distance", 0)):
            if unit.get("type") not in ("gameobject", "creature", "player") or not unit.get("name"):
                continue
            if unit["type"] == "gameobject" and unit.get("interactable") is False:
                continue
            for item in tools.values():
                a = item["activation"]
                if not a.get("implicit") or a.get("proximity"):
                    yield item, unit

    yield from islice(pairs(), limit)


def _choice(value, choices):
    number = numeric_reference(value)
    if number is not None:
        for choice in choices:
            if numeric_reference(choice) == number:
                return choice
    elif isinstance(value, str):
        names = [c for c in choices if isinstance(c, str)]
        if value.lower().startswith("0x"):
            names = [n for n in names if n.lower() == value.lower()]
        matches = ranked_name_matches(value, ((n,) for n in names))
        if len(matches) == 1:
            return names[matches[0]]
    raise ValueError("missing or ambiguous observed choice")


class LocalActions:
    """Resolve one binding against one observation, independently of ranking and sampling."""

    def __init__(self, state, specs, selectors, entries, blocked=()):
        self.state, self.specs = state, specs
        self.selectors, self.entries, self.blocked = selectors, entries, blocked

    def calls(self, skill, *, limit=64, **bound):
        """Fill only missing required arguments. Open domains need a caller's seed.

        Every individual call can also be checked directly with ground(), including
        optional arguments or values beyond this page. No cross product is stored.
        """
        if skill not in self.specs or skill in self.blocked:
            return
        fields = self.specs[skill]["input_schema"]
        selector, choices = self.selectors.get(skill, (None, ()))

        def domain(field):
            schema = fields[field]
            if field == "target" and skill in ENTITY_ACTIONS:
                yield from target_options(skill, self.state, choices)
            elif field == selector:
                yield from choices
            elif field == "quest":
                yield from self.state["quest_log"]
            elif field == "target" and skill == "sell":
                yield from self.selectors.get("open_vendor", ("", ()))[1]
            elif field == "item" and skill == "sell":
                yield from (r["guid"] for r in self.state["inventory"])
            elif "enum" in schema:
                yield from schema["enum"]
            elif schema["type"] == "integer" and "maximum" in schema:
                yield from range(schema.get("minimum", 1), schema["maximum"] + 1)

        missing = [k for k, f in fields.items() if f.get("required") and k not in bound]

        def expand(index, args):
            if index == len(missing):
                yield args
                return
            key = missing[index]
            for value in domain(key):
                yield from expand(index + 1, {**args, key: value})

        seen = set()
        for args in islice(expand(0, bound), limit):
            try:
                _, inputs = self.ground(dict(skill=skill, args=args))
            except ValueError:
                continue
            key = tuple(sorted(inputs.items()))
            if key not in seen:
                seen.add(key)
                yield inputs

    def ground(self, step):
        skill = step["skill"]
        if skill not in self.specs or skill in self.blocked:
            raise ValueError("skill unavailable")
        spec = self.specs[skill]
        args = validate_skill_inputs(skill, adviser_fields(spec), step["args"], {})
        state = self.state
        field, choices = self.selectors.get(skill, (None, ()))
        if "quest" in args:
            ids = choices if field == "quest" else state["quest_log"]
            q = numeric_reference(args["quest"])
            if q is None:
                titles = {k: v for k, v in quest_labels(state).items() if k in ids}
                title = _choice(args["quest"], titles.values())
                q = next(k for k, v in titles.items() if v == title)
            if q not in ids:
                raise ValueError("quest unavailable")
            args["quest"] = q
        if skill in {"use", "rest", "equip", "sell"} and "item" in args:
            inventory = state.get("inventory", ())
            ref = args["item"]
            stack = next((i for i in inventory if ref == i.get("guid")), None)
            if isinstance(ref, str) and ref.lower().startswith("0x") and not stack:
                raise ValueError("stack no longer carried")
            item = stack or carried_item(inventory, ref)
            if not item or (skill == "use" and not item.get("activation")):
                raise ValueError("item unavailable")
            args["item"] = ref if stack and skill == "sell" else item["entry"]
            if skill == "sell" and args["count"] > item.get("count", 1):
                raise ValueError("insufficient stack")
        if "slot" in args and equipment_slot(args["slot"]) is None:
            raise ValueError("unknown equipment slot")
        if skill in OPTIONAL_ENTITY_ACTIONS and self_target(state, args.get("target")):
            args.pop("target", None)
        if skill == "use" and "target" in args and item["activation"].get("implicit"):
            raise ValueError("item requires implicit target")
        if "target" in args and skill in ENTITY_ACTIONS | OPTIONAL_ENTITY_ACTIONS:
            options = target_options(skill, state, choices if field == "target" else ())
            target = resolve_target(args["target"], options).target
            if not target:
                raise ValueError("missing or ambiguous target")
            args["target"] = target
        elif skill == "sell":
            args["target"] = _choice(args["target"], self.selectors.get("open_vendor", ("", ()))[1])
        if skill == "buy" and "vendor" in args:
            args["vendor"] = _choice(args["vendor"], self.selectors.get("open_vendor", ("", ()))[1])
        if field in args and not (field == "target" and skill in ENTITY_ACTIONS):
            try:
                args[field] = _choice(args[field], choices)
            except ValueError as exc:
                raise ValueError(
                    f"{skill}.{field} unavailable or ambiguous in current observations"
                ) from exc
        # The normal reward resolver checks the index, item ID or name at dispatch.
        if (
            skill == "turn_in"
            and "choice" in args
            and not any(
                e.get("action") == skill and e.get("quest") == args["quest"] and "choice" in e
                for e in self.entries
            )
        ):
            raise ValueError("no current reward offer")
        return skill, validate_skill_inputs(skill, spec["input_schema"], args, {})

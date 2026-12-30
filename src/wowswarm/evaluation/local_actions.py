"""Lazy bindings for the CPU planner and direct grounding of adviser calls."""

from itertools import islice
from math import gcd, prod

from wowswarm.reference.matching import numeric_reference, ranked_name_matches
from wowswarm.runtime.context import quest_labels
from wowswarm.runtime.library import validate_skill_inputs
from wowswarm.runtime.prediction import binding_key

from .planner_targets import ENTITY_ACTIONS, OPTIONAL_ENTITY_ACTIONS, resolve_target, target_options
from .quest_skills import QuestSkills, carried_item, equipment_slot, self_target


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
        self._targets = None

    def targets(self, skill):
        if self._targets is not None and skill in self._targets:
            return self._targets[skill]
        field, values = self.selectors.get(skill, (None, ()))
        options = target_options(skill, self.state, values if field == "target" else ())
        if self._targets is not None:
            self._targets[skill] = options
        return options

    def calls(self, skill, *, limit=64, page=None, **bound):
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
            if field == "heading" and skill == "follow_road_segment":
                return [
                    h
                    for h in QuestSkills._road_headings(self.state)
                    if not selector or h in choices
                ]
            if field == "target" and skill in ENTITY_ACTIONS:
                options = self.targets(skill)
                if skill in {"fight", "engage", "loot"}:
                    return [
                        u["guid"]
                        for u in self.state["nearby"]
                        if u.get("guid") in options
                        and (
                            skill == "loot"
                            or (u.get("claim") != "other" and u.get("type") == "creature")
                        )
                    ]
                return list(options)
            if field == selector:
                if field == "destination" and page is not None:
                    here = self.state["character"].get("location") or {}
                    return [v for v in choices if v not in (here.get("subzone"), here.get("zone"))]
                return choices
            if "enum" in schema:
                return schema["enum"]
            if field == "destination":
                return self.selectors.get("travel_to_known_place", ("", ()))[1]
            if (
                field == "target"
                and skill not in ("sell", "search_nearby", "explore_for")
                and schema["type"] == "string"
            ):
                return [u["guid"] for u in self.state["nearby"] if u.get("guid")]
            if field == "quest":
                return list(self.state["quest_log"])
            if field == "target" and skill == "sell":
                return self.selectors.get("open_vendor", ("", ()))[1]
            if field == "item" and skill == "sell":
                return [r["guid"] for r in self.state["inventory"]]
            if schema["type"] == "integer" and "maximum" in schema:
                return range(schema.get("minimum", 1), schema["maximum"] + 1)
            if schema["type"] == "boolean":
                return (False, True)
            return ()

        missing = [
            k
            for k, f in fields.items()
            if f.get("required")
            and k not in bound
            and k not in self.specs[skill].get("defaults", {})
        ]
        domains = [(key, domain(key)) for key in missing]
        total = prod(len(values) for _, values in domains)
        # Mixed-radix indexing: sample across all finite domains without creating
        # their product or spending the entire page on adjacent yard counts.
        seen = set()
        size = min(total, limit)
        stride = 1
        if page is not None and size:
            stride = max(1, total // size)
            while gcd(stride, total) != 1:
                stride += 1
        for i in range(size):
            index = i if page is None else (page + i * stride) % total
            args = {**self.specs[skill].get("defaults", {}), **bound}
            for field, values in reversed(domains) if page is None else domains:
                index, offset = divmod(index, len(values))
                args[field] = values[offset]
            try:
                _, inputs = self.ground(dict(skill=skill, args=args))
            except ValueError:
                continue
            key = binding_key(inputs)
            if key not in seen:
                seen.add(key)
                yield inputs

    def streams(self, page):
        """Enumerate independent arguments. Never take the product of correlated
        options (item/slot, vendor/stack, quest/reward or emergency exits).
        Those arrive as exact calls from the corresponding live provider.
        """
        state = self.state
        char = state["character"]
        if not char.get("alive"):
            return {}
        # Cache only within this observation. Direct adviser grounding must
        # re-check targets after any intervening state changes.
        batch = LocalActions(state, self.specs, self.selectors, self.entries, self.blocked)
        batch._targets = {}
        streams = {}
        for name, spec in self.specs.items():
            if name in self.blocked:
                continue
            # Do not independently permute arguments supplied by quest bindings,
            # live dialogues, equipment/commerce comparisons or route probes.
            if name in {
                "accept",
                "turn_in",
                "read",
                "talk",
                "approach_known_target",
                "move_by_bearing",
                "equip",
                "rest",
                "use",
                "buy",
                "sell",
                "discard",
                "repair",
                "walk_out_of_obstacle",
                "leave_water",
                "request_unstuck",
            }:
                continue  # existing structured proposals or reaction-only skills
            if name in ("retreat", "engage", "cast") and not (
                char.get("in_combat") and state["nearby"]
            ):
                continue
            if (char.get("in_combat") or state.get("transport")) and "movement" in spec.get(
                "tags", ()
            ):
                continue
            streams[name] = batch.calls(name, page=page, limit=12)
        return streams

    def ground(self, step):
        skill = step["skill"]
        if skill not in self.specs or skill in self.blocked:
            raise ValueError("skill unavailable")
        spec = self.specs[skill]
        args = validate_skill_inputs(
            skill, adviser_fields(spec), step["args"], spec.get("defaults", {})
        )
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
        if skill == "discard" and not any(
            row.get("guid") == args.get("item")
            and row.get("count") == args.get("count")
            and not row.get("equipped_bag")
            for row in state.get("inventory", ())
        ):
            raise ValueError("stack missing or changed")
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
            options = self.targets(skill)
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
        return skill, validate_skill_inputs(
            skill, spec["input_schema"], args, spec.get("defaults", {})
        )

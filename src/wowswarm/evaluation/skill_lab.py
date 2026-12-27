"""Private, offline skill workshop. Candidates never control a client during review."""

from collections import Counter
from dataclasses import dataclass
from itertools import chain

from wowswarm.runtime.prediction import Example, OutcomeModel

from .encounter_script import PHASES
from .rotation_trial import profile
from .skill_review import (
    TOWN,
    compare_decisions,
    index,
    inspect,
    interface,
    replace_skill,
    unchanged,
)
from .supplies import ITEM_COMMANDS, SUPPLY_INTERFACE, stock


@dataclass(frozen=True)
class Draft:
    skill: str
    source: str
    town: str
    field: str
    rows: list


def observation(event, action):
    # Only pre-decision features go into the kernel distance.
    start = event["start"]
    before = action.get("before", action)
    hp = before.get("hp", start["hp"])
    power = before.get("power", start["power"])
    return dict(
        health=hp,
        max_health=start["max_hp"],
        health_fraction=hp / start["max_hp"],
        power_fraction=power / start["max_power"],
        distance=action.get("distance", 0),
    )


def predict(events, event_id, step, command):
    """Next observation under similar recorded commands, never a simulated future."""
    event = events[event_id - 1]
    current = event["actions"][step - 1]
    command = ITEM_COMMANDS.get(command, command)
    if command not in current["ready"]:
        raise ValueError(f"Unavailable command. Ready: {current['ready']}")
    model = OutcomeModel()
    examples = 0
    for number, other in enumerate(events, 1):
        if number == event_id or other["skill"] != event["skill"]:
            continue
        steps = other["actions"]
        for i, a in enumerate(steps):
            if a["command"] != command:
                continue
            # Intermediate town actions have no per-step resource observations.
            if other["skill"] in TOWN and len(steps) > 1:
                continue
            after = (
                observation(other, steps[i + 1])
                if i + 1 < len(steps)
                else observation(other, other["end"])
            )
            before = observation(other, a)
            outcomes = dict(
                health_delta=after["health"] - before["health"],
                power_delta=(after["power_fraction"] - before["power_fraction"])
                * other["start"]["max_power"],
            )
            model.learn(Example(command, before, outcomes))
            examples += 1
    forecast = model.predict(command, observation(event, current))
    support = forecast.support.get("health_delta", 0)
    info = dict(command=command, other_examples=examples, weighted_support=round(support, 2))
    if support < 1:
        return dict(info, estimate="unknown: insufficient similar observations")
    return dict(
        info,
        horizon="next observation only, observational association",
        mean={k: round(forecast.mean[k], 2) for k in ("health_delta", "power_delta")},
        stddev={k: round(forecast.deviation[k], 2) for k in ("health_delta", "power_delta")},
    )


class SkillLab:
    def __init__(self, sources, raw, sessions):
        self.sources = sources
        self.raw = raw
        self.sessions = sessions
        self.past = {}
        self.events = list(chain.from_iterable(sessions))
        self.drafts = {}
        self.selected = None

    def overview(self, *, deltas=True, supplies=True):
        view = dict(
            index(self.sessions, expanded=True, deltas=deltas),
            implementations={n: self.read_skill(n) for n in sorted(self.sources)},
        )

        if supplies:
            view["supply_changes"] = [
                dict(event=i, items=stock(event["start"], event["end"]))
                for i, event in enumerate(self.events, 1)
                if event["start"].get("inventory_counts") != event["end"].get("inventory_counts")
            ]
            view["supply_api"] = SUPPLY_INTERFACE.strip() + (
                " Tool inspect_supplies(event: ID, step: command number) shows named quantities "
                "before and after an action and observed resource changes. "
                "Combat counts cover the encounter."
            )
        return view

    def read_skill(self, skill):
        return dict(source=self.sources[skill], api=interface(skill, self.raw))

    def inspect_supplies(self, event, step):
        action = self._action(event, step)
        record = self.events[event - 1]
        actions = record["actions"]
        if record["skill"] not in PHASES:
            raise ValueError("Supply observations are available for field skills")
        if record["skill"] == "combat":
            # During combat, the field kit is locked. Avoid claiming a per-step
            # observation when only encounter boundaries were captured.
            return dict(scope="encounter", items=stock(record["start"], record["end"]))
        before = action["before"]
        after = actions[step]["before"] if step < len(actions) else record["end"]
        return dict(
            scope="action",
            command=action["command"],
            receipt=action.get("receipt"),
            items=stock(before, after),
            changes={key: after[key] - before[key] for key in ("hp", "power")},
        )

    def edit_skill(self, skill, source):
        """Keep separate drafts against the same original, even for failed hypotheses."""
        if not isinstance(source, str) or len(source) > 8192:
            raise ValueError("Expected one function up to 8192 characters")
        original = self.sources[skill]
        source = (
            source.strip().removeprefix("```python").removeprefix("```").removesuffix("```").strip()
        )
        names = TOWN if skill in TOWN else PHASES
        base = "\n\n".join(self.sources[n] for n in names)
        identical = unchanged(original, source)
        if identical:
            town = "\n\n".join(self.sources[n] for n in TOWN if n in self.sources)
            field = "\n\n".join(self.sources[n] for n in PHASES)
        else:
            town, field = replace_skill(self.sources, skill, source, self.raw)
        rows = compare_decisions(base, town if skill in TOWN else field, self.sessions, skill)
        number = len(self.drafts) + 1
        self.drafts[number] = Draft(skill, source, town, field, rows)
        return dict(self.replay_revision(number), identical_code=identical)

    def _draft(self, number):
        if type(number) is not int or number not in self.drafts:
            raise ValueError(f"Unknown draft {number}. Available drafts: {list(self.drafts)}")
        return self.drafts[number]

    def replay_revision(self, draft, ids=None, offset=0):
        d = self._draft(draft)
        rows = [r for r in d.rows if ids is None or r["event"] in ids]
        if not rows or type(offset) is not int or offset < 0:
            raise ValueError("Choose records for this skill and a nonnegative offset")
        changes = [r for r in rows if r["original"] != r["revision"]]
        availability = Counter()
        for r in rows:
            action = self.events[r["event"] - 1]["actions"][r["step"] - 1]
            availability.update(action["ready"])
        return dict(
            draft=draft,
            skill=d.skill,
            decisions=len(rows),
            changed=len(changes),
            changes=changes[offset : offset + 8],
            ready_counts=dict(availability),
            next=offset + 8 if offset + 8 < len(changes) else None,
        )

    def compare_revisions(self, left, right):
        a, b = self._draft(left), self._draft(right)
        result = dict(left=self.replay_revision(left), right=self.replay_revision(right))
        if a.skill == b.skill:
            result["different_commands"] = sum(
                x["revision"] != y["revision"] for x, y in zip(a.rows, b.rows, strict=True)
            )
        return result

    def predict_outcome(self, event, step, command):
        self._action(event, step)
        return predict(self.events, event, step, command)

    def _action(self, event, step):
        if type(event) is not int or not 1 <= event <= len(self.events):
            raise ValueError("Invalid event ID")
        actions = self.events[event - 1]["actions"]
        if type(step) is not int or not 1 <= step <= len(actions):
            raise ValueError("Step must be a one-based command number within the event")
        return actions[step - 1]

    def submit_for_trial(self, draft, event, step, command, hypothesis, measure):
        d = self._draft(draft)
        action = self._action(event, step)
        if not all(isinstance(v, str) and v.strip() for v in (hypothesis, measure)):
            raise ValueError("State a hypothesis and observable test")
        if self.events[event - 1]["skill"] != d.skill:
            raise ValueError("Cite a decision for the edited skill")
        command = ITEM_COMMANDS.get(command, command)
        if command not in action["ready"]:
            raise ValueError(f"Unavailable at that decision. Ready: {action['ready']}")
        row = next(r for r in d.rows if (r["event"], r["step"]) == (event, step))
        if row["revision"] != command or row["original"] == command:
            raise ValueError(f"Replay does not show the claimed change: {row}")
        self.selected = d
        return dict(accepted=True, decision=row)

    def inspect_experiment(self, trial, session, event=None, offset=0):
        if type(trial) is not int or trial not in self.past:
            raise ValueError("Expected a previous trial number")
        series = self.past[trial]
        if type(session) is not int or not 1 <= session <= len(series):
            raise ValueError(f"Expected a session from 1 to {len(series)}")
        rows = series[session - 1]
        if event is None:
            return index([rows])
        return inspect([event], rows, offset)

    def call(self, request):
        if self.selected:
            raise ValueError("Submission already frozen")
        tools = dict(
            inspect_experiment=self.inspect_experiment,
            inspect_supplies=self.inspect_supplies,
            inspect_history=lambda ids, offset=0: inspect(ids, self.events, offset),
            read_skill=self.read_skill,
            profile=lambda: profile(self.raw),
            edit_skill=self.edit_skill,
            replay_revision=self.replay_revision,
            compare_revisions=self.compare_revisions,
            predict_outcome=self.predict_outcome,
            submit_for_trial=self.submit_for_trial,
        )
        args = dict(request)
        return tools[args.pop("tool")](**args)

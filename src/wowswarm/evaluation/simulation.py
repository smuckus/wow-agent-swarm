"""Optional, bounded experiments for the field skill workshop."""

from collections import Counter

from .encounter_script import PHASES
from .rotation_trial import abilities
from .skill_lab import SkillLab
from .skill_review import compare_decisions, observed_changes, session

OPPONENTS = {"Highland Strider": 2559, "River Crocolisk": 1150, "Cave Yeti": 2248}
LIMIT = 6
INSTRUCTIONS = """
You can design experiments on an isolated game server before submitting.
run_trial(draft: 0 for incumbent or a draft number, opponent: name, fights: 1..6,
          prediction: what you expect to observe, distance: optional opening yards 5..25)
inspect_trial(trial: number, fight: number, phase: prepare/combat/recover, offset: 0-based)
Each trial starts with a fresh copy of this build and the standard kit. Choose Highland
Strider, River Crocolisk or Cave Yeti. Distance defaults to 18. Fights are consecutive
with no resets. Trials end on death, failure, or completion. Up to six trials total.
Use results to check your assumptions and revise as needed. You must run the submitted
draft in at least one trial. Cite an original history decision in submit_for_trial.
"""


def _state(state):
    return [state["hp"], state["power"], state["inventory_counts"]]


def summarize_trial(report, raw):
    book = abilities(raw["spellbook"])
    rows = []
    used = {}
    for event in session([], report):
        counts = Counter()
        for a in event["actions"]:
            name = a["command"]
            counts[name] += 1
            if name in book:
                spell = book[name]
                used[name] = [spell["rank"], spell["power_cost"]]
        rows.append(
            [
                event["fight"],
                event["skill"],
                event["result"],
                round(event["seconds"], 2),
                _state(event["end"])[:2],
                dict(counts),
                observed_changes(event),
            ]
        )
    return dict(
        start_hp_power_items=_state(report["rounds"][0]["start"]),
        elapsed=report["seconds"],
        columns=[
            "fight",
            "phase",
            "outcome",
            "seconds",
            "end [hp,power]",
            "commands",
            "observed changes",
        ],
        rows=rows,
        spellbook_rank_and_base_cost=used,
    )


class SimulationLab(SkillLab):
    """Only validated field drafts can be sent to a trusted scenario executor."""

    def __init__(self, sources, raw, sessions, execute):
        super().__init__(sources, raw, sessions)
        if set(sources) != set(PHASES):
            raise ValueError("Simulation requires field skills only")
        self.execute = execute
        self.trials = []
        self.incumbent = "\n\n".join(sources[k] for k in PHASES)

    def run_trial(self, draft, opponent, fights, prediction, distance=18):
        if len(self.trials) >= LIMIT:
            raise ValueError("Trial budget exhausted. Choose a tested draft or decline.")
        if type(draft) is not int or draft < 0:
            raise ValueError("Use 0 for the incumbent or a positive draft number")
        source = self._draft(draft).field if draft else self.incumbent
        if (
            type(fights) is not int
            or not 1 <= fights <= 6
            or type(distance) is not int
            or not 5 <= distance <= 25
        ):
            raise ValueError("Expected 1..6 fights and 5..25 whole yards")
        if opponent not in OPPONENTS:
            raise ValueError(f"Choose one of {list(OPPONENTS)}")
        if not isinstance(prediction, str) or not 1 <= len(prediction.strip()) <= 1500:
            raise ValueError("Provide a prediction of up to 1500 characters")
        number = len(self.trials) + 1
        scenario = dict(entry=OPPONENTS[opponent], fights=fights, distance=distance)
        report = self.execute(number, source, scenario)
        events = session([], report)
        for phase in PHASES:
            compare_decisions(source, source, [events], phase)
        summary = summarize_trial(report, self.raw)
        self.trials.append((draft, report))
        return dict(trial=number, draft=draft, trials_left=LIMIT - number, **summary)

    def inspect_trial(self, trial, fight, phase, offset=0):
        if type(trial) is not int or not 1 <= trial <= len(self.trials):
            raise ValueError("Unknown trial")
        _, report = self.trials[trial - 1]
        if type(fight) is not int or not 1 <= fight <= len(report["rounds"]):
            raise ValueError("Fight was not reached")
        row = report["rounds"][fight - 1]
        if phase not in PHASES or phase not in row:
            raise ValueError("Choose a phase that ran in that fight")
        step = row[phase]
        actions = step["trace" if phase == "combat" else "actions"]
        if type(offset) is not int or not 0 <= offset < len(actions):
            raise ValueError(f"Expected 0 <= offset < {len(actions)}")
        end = row["end"] if phase == "combat" else step["end"]
        return dict(
            actions=actions[offset : offset + 5],
            next=offset + 5 if offset + 5 < len(actions) else None,
            phase_end=end,
        )

    def submit_for_trial(self, draft, event, step, command, hypothesis, measure):
        if type(draft) is not int or not any(d == draft for d, _ in self.trials):
            raise ValueError("Run this draft with run_trial before submission")
        # A successful trial can be identical to the incumbent on every live state.
        candidate = self._draft(draft)
        observed = [session([], report) for d, report in self.trials if d == draft]
        rows = compare_decisions(candidate.field, self.incumbent, observed, candidate.skill)
        if not any(row["original"] != row["revision"] for row in rows):
            raise ValueError(
                f"No changed decision exercised. Draft {draft} differed from the incumbent "
                f"on 0 of {len(rows)} observed {candidate.skill} decisions in {len(observed)} "
                "trial(s). Test a changed decision or revise the draft."
            )
        return super().submit_for_trial(draft, event, step, command, hypothesis, measure)

    def call(self, request):
        args = dict(request)
        tool = args.pop("tool", None)
        if tool in ("run_trial", "inspect_trial"):
            if self.selected:
                raise ValueError("Submission already frozen")
            return getattr(self, tool)(**args)
        return super().call(request)

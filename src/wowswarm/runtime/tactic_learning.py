"""Private, bounded experience for decisions made under similar observed risks."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .encounters import EncounterContext

# Limit work in the combat loop independently of the replay archive.
_HISTORY = 512


def similarity(a: EncounterContext, b: EncounterContext) -> float:
    """Continuous observations can straddle the display bands. Never mix phases."""
    if a.phase != b.phase:
        return 0.0

    def distance(x, y, width):
        if x is None or y is None:
            return 0 if x is y else 1
        return ((x - y) / width) ** 2

    # An extra attacker is a much larger risk change than a different rage bar.
    cost = (
        distance(a.threat_count, b.threat_count, 0.55)
        + distance(a.level_delta, b.level_delta, 1.6)
        + distance(a.health_fraction, b.health_fraction, 0.22)
        + distance(a.resource_fraction, b.resource_fraction, 0.8)
        + (0.85 if a.exit_kind != b.exit_kind else 0)
    )
    return math.exp(-0.5 * cost)


@dataclass(frozen=True, slots=True)
class Outcome:
    context: EncounterContext
    survived: bool | None
    progress: bool | None
    additional_pull: bool
    interrupted: bool
    seconds: float
    damage_fraction: float | None
    escape: bool | None = None
    escape_seconds: float | None = None


def attributed_choices(record):
    """One opening per phase per life. A rescue cannot win or lose the opening twice."""
    choices = record["choices"]
    seen = set()
    for i, choice in enumerate(choices):
        phase = choice["context"]["phase"]
        life = choice["preceding_deaths"]
        if (phase, life) in seen:
            continue
        seen.add((phase, life))
        if choice["basis"] in {"forced_safety", "failed_fight", "continuation"}:
            continue
        # V1 did not log eligibility. A retreat might be the forced fallback
        # from a fight just before the boundary. Keep its trace for replay only.
        if record.get("schema_version", 1) == 1 and choice["tactic"] in {"retreat", "defer"}:
            continue
        start = choice["at"]
        death = record["deaths"][life]["at"] if life < len(record["deaths"]) else None
        end = record["duration_seconds"] if death is None else death
        handoff = next(
            (
                c
                for c in choices[i + 1 :]
                if c["preceding_deaths"] == life
                and c["context"]["phase"] == phase
                and c["tactic"] != choice["tactic"]
            ),
            None,
        )
        # Treat detector-triggered retreat as a failed commitment, never as
        # evidence that choosing retreat initially would have been superior.
        interrupted = handoff is not None and phase == "contact"
        if interrupted:
            end = handoff["at"]
        survived = (
            None
            if interrupted
            else False
            if death is not None
            else True
            if record["survived_clearance"]
            else None
        )
        progress = next((r["at"] for r in record["progress"] if start <= r["at"] <= end), None)
        useful = None
        if interrupted or survived is False:
            useful = False
        elif survived and (progress is not None or record["progress_known"]):
            useful = progress is not None
        extra = any(
            start <= at <= end and guid not in choice["known_attackers"]
            for guid, at in record["additional_attackers"].items()
        )
        damage = None
        if "damage_taken" in choice and choice.get("max_health"):
            damage = min(1.0, choice["damage_taken"] / choice["max_health"])
        escape = escape_seconds = None
        if phase == "contact" and choice["tactic"] == "retreat":
            clearance = record.get("clearance_at")
            if interrupted or extra or survived is False:
                escape = False
            elif survived and clearance is not None and start <= clearance <= end:
                escape = True
                escape_seconds = clearance - start
        yield (
            choice,
            dict(
                survived=survived,
                escape=escape,
                escape_seconds=escape_seconds,
                progress=useful,
                additional_pull=extra,
                interrupted=interrupted,
                seconds=max(0, (progress if useful else end) - start),
                damage_fraction=damage,
            ),
        )


def _posterior(hits, trials, prior):
    """Fractional Bernoulli counts with a small prior, including for an untried tactic."""
    n = trials + 2
    mean = (hits + 2 * prior) / n
    return mean, mean * (1 - mean) / (n + 1)


def _estimate(samples, context):
    opportunities = resolved = deaths = pulls = progress = successes = interrupted = 0
    weight = survival_mass = death_mass = pull_mass = attempts = wins = failures = 0.0
    seconds = damage = damage_mass = 0.0
    escapes = escape_trials = elapsed = 0.0
    for sample in samples:
        w = similarity(sample.context, context)
        if w < 0.1:
            continue
        opportunities += 1
        weight += w
        if sample.survived is not None:
            resolved += 1
            deaths += not sample.survived
            survival_mass += w
            death_mass += w * (not sample.survived)
        if sample.escape is not None:
            escape_trials += w
            if sample.escape:
                escapes += w
                elapsed += w * sample.escape_seconds
        interrupted += sample.interrupted
        failures += w * sample.interrupted
        pulls += sample.additional_pull
        pull_mass += w * sample.additional_pull
        if sample.damage_fraction is not None:
            damage += w * sample.damage_fraction
            damage_mass += w
        if sample.progress is not None:
            progress += 1
            successes += sample.progress
            attempts += w
            wins += w * sample.progress
            seconds += w * sample.seconds

    success, vs = _posterior(wins, attempts, 0.25)
    mortality, vm = _posterior(death_mass, survival_mass, 0.10)
    pull, vp = _posterior(pull_mass, weight, 0.10)
    abort, va = _posterior(failures, weight, 0.10)
    harm = (damage + 0.4) / (damage_mass + 2)
    scale = min(1.0, 30 * (2 + attempts) / (60 + seconds))
    utility = success * scale - mortality - 0.25 * pull - 0.25 * abort - 0.2 * harm
    uncertainty = math.sqrt(vs * scale**2 + vm + (vp + va) / 16)
    return dict(
        opportunities=opportunities,
        escape_weight=round(escapes, 3),
        escape_probability=round(_posterior(escapes, escape_trials, 0.5)[0], 3),
        escape_seconds=round(elapsed / escapes, 2) if escapes else None,
        resolved=resolved,
        deaths=deaths,
        new_pulls=pulls,
        interrupted=interrupted,
        progress_observations=progress,
        safe_progress=successes,
        weight=round(weight, 3),
        progress_weight=round(attempts, 3),
        death_weight=round(death_mass, 3),
        success_weight=round(wins, 3),
        evidence="untried" if not opportunities else "limited" if attempts < 2 else "sampled",
        seconds=round(seconds, 2),
        safe_progress_per_minute=round(60 * wins / max(1, seconds), 3) if attempts else None,
        expected_damage_fraction=round(harm, 3),
        death_probability=round(mortality, 3),
        progress_probability=round(success, 3),
        utility=round(utility, 4),
        uncertainty=round(uncertainty, 4),
    )


class TacticHistory:
    def __init__(self):
        self.samples = defaultdict(lambda: deque(maxlen=_HISTORY))
        self.contexts = set()
        self.openings = 0
        self.last_trial = 0

    def add(self, context, choice, outcome):
        self.samples[context.phase, choice["tactic"]].append(Outcome(context, **outcome))
        self.contexts.add(context.bucket())
        if context.phase == "contact":
            self.openings += 1
            if choice["basis"] == "exploratory_trial":
                self.last_trial = self.openings

    def estimates(self, context, options):
        return {
            name: _estimate(self.samples.get((context.phase, name), ()), context)
            for name in options
        }

    def select(self, context, estimates, default, *, explore):
        base = estimates[default]
        for name, candidate in estimates.items():
            if name == default:
                continue
            # Unilateral evidence of danger is enough to back away. Never
            # interpret missing data as evidence that taking a risk is safe.
            if name == "retreat" and candidate.get("route", {}).get("exposed_hostiles"):
                continue
            if name == "retreat" and base.get("forecast", {}).get("avoid"):
                return name, "risk_avoidance"
            if (
                name in {"retreat", "defer"}
                and candidate["success_weight"] < 1.5
                and base["death_weight"] >= 1.5
                and base["death_probability"] > max(0.45, candidate["death_probability"] + 0.2)
            ):
                return name, "risk_avoidance"
            if name == "fight" and (
                (context.health_fraction or 0) <= 0.4 or candidate.get("forecast", {}).get("avoid")
            ):
                continue
            margin = math.hypot(candidate["uncertainty"], base["uncertainty"])
            if (
                max(
                    candidate["success_weight"],
                    candidate.get("escape_weight", 0)
                    if name == "retreat" and "forecast" in candidate
                    else 0,
                )
                >= 1.5
                and base["progress_weight"] >= 1
                and candidate["utility"] - base["utility"] > margin
            ):
                return name, "estimated_advantage"
        # At most one voluntary escape trial per eight contact openings.
        # No experimentation with forced actions, marginal health or unsafe exits.
        exit_trial = estimates.get("retreat")
        if (
            explore
            and context.phase == "contact"
            and default == "fight"
            and exit_trial
            and context.threat_count == 1
            and context.exit_kind == "traversed"
            and context.level_delta is not None
            and context.level_delta <= 1
            and (context.health_fraction or 0) >= 0.75
            and self.openings - self.last_trial >= 8
            and base["weight"] >= 3
            and exit_trial["weight"] < 2
            and exit_trial["deaths"] == 0
        ):
            return "retreat", "exploratory_trial"
        return default, "baseline"

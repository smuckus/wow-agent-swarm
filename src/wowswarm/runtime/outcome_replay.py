"""Fit a portable set of mechanics examples and score on separate observations."""

import json
import math
from collections import defaultdict
from statistics import fmean

from .prediction import OUTCOMES, SCALES, VERSION, Example, OutcomeModel, censored

# Never transfer authored action names, stable keys, routes, quests or social facts.
PORTABLE = frozenset(
    ("skill:fight", "skill:retreat", "action:move_to", "action:cast", "action:attack")
)
MECHANICS = frozenset(
    (
        "contact",
        "interrupted",
        "death",
        "delayed_death",
        "cleared",
        "arrived",
        "health",
        "power",
        "health_delta",
        "power_delta",
        "displacement",
        "seconds",
    )
)
SHARED_INPUTS = SCALES.keys() - {"coverage"}


def pack(rows):
    samples = defaultdict(list)
    for ex in rows:
        if ex.action in PORTABLE and not censored(ex.action, ex.outcomes):
            x = {k: v for k, v in ex.inputs.items() if k in SHARED_INPUTS}
            y = {k: v for k, v in ex.outcomes.items() if k in MECHANICS}
            if x and y:
                samples[ex.action].append([x, y])
    return {"version": VERSION, "samples": {k: values[-128:] for k, values in samples.items()}}


def unpack(data):
    if data.keys() != {"version", "samples"} or data["version"] != VERSION:
        raise ValueError("Invalid mechanics version")
    rows = []
    for action, items in data["samples"].items():
        if action not in PORTABLE or len(items) > 128:
            raise ValueError("Invalid mechanics action")
        for x, y in items:
            if (
                not x
                or not y
                or x.keys() - SHARED_INPUTS
                or y.keys() - MECHANICS
                or any(
                    type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 1e7
                    for v in (*x.values(), *y.values())
                )
            ):
                raise ValueError("Invalid mechanics sample")
            rows.append(Example(action, x, y))
    return tuple(rows)


def load_foundation(path):
    return unpack(json.loads(path.read_text())) if path else ()


def compare(train, held_out, *, extensions=(), portable=False):
    """Compare a fixed kernel with the per-action mean on the same labels."""
    train = tuple(train)
    model = OutcomeModel(train if portable else (), extensions)
    prior = defaultdict(list)
    for ex in train:
        if not portable:
            model.learn(ex)
        for label, y in ex.outcomes.items():
            prior[(ex.action, label)].append(y)
    means = {k: fmean(v) for k, v in prior.items()}
    errors = defaultdict(list)
    for ex in held_out:
        forecast = model.predict(ex.action, ex.inputs, ex.revision, ex.location)
        for label, y in ex.outcomes.items():
            if label not in OUTCOMES or (ex.action, label) not in means:
                continue
            mu = means[(ex.action, label)]
            estimate = forecast.adjusted(label, mu)
            errors[label].append(((y - mu) ** 2, (y - estimate) ** 2, label in forecast.mean))
    return {
        key: dict(
            count=len(vals),
            mean_mse=fmean(v[0] for v in vals),
            kernel_mse=fmean(v[1] for v in vals),
            supported=sum(v[2] for v in vals),
        )
        for key, vals in sorted(errors.items())
    }

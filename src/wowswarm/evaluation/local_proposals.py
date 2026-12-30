"""Bounded CPU shortlist over a character's own observed skill outcomes."""

import math
from collections import Counter

from wowswarm.runtime.consequences import context
from wowswarm.runtime.prediction import binding_key, features

from .starter_tactics import MAX_EXPLORATION, value

SKILLS = 8
BINDINGS = 4


def _optimism(support):
    return MAX_EXPLORATION / math.sqrt(1 + support)


def _shortlist(rows, limit, cursor):
    # Stable over route previews. One rotating slot even if the best-known
    # alternatives completely dominate the optimistic score.
    ordered = sorted(rows, key=lambda pair: -pair[0])
    if len(rows) <= limit:
        return ordered
    extra = rows[cursor % len(rows)]
    best = ordered[:limit]
    if extra not in best:
        best[-1] = extra
    return best


class Proposals:
    """First choose skill families, then concrete calls. No separate training store.

    Nominations use the existing model's private, delayed outcomes. A nomination
    does not itself teach anything. Only dispatches update the model.
    """

    def __init__(self):
        self.cursor = 0
        self.trace = {}

    def sample(self, state, model, streams, contract=None):
        self.trace = {}
        base = features(state) if model else {}
        pages = {}
        scores = []
        for skill, calls in streams.items():
            first = next(calls, None)
            if first is None or (contract and not contract(skill)):
                continue
            pages[skill] = first, calls
            key = "skill:" + skill
            if model:
                prediction = model.predict(key, base | context(state, key, {}))
                support = prediction.support.get("seconds", 0)
                score = value(prediction) + _optimism(support)
            else:
                score = 0
            scores.append((score, skill))
        chosen = _shortlist(scores, SKILLS, self.cursor)
        self.trace = dict(available=len(scores), skills={})
        for score, skill in chosen:
            first, rest = pages[skill]
            key = "skill:" + skill
            # Use exact arguments for uncertainty. Experience with one target
            # doesn't exhaust the information value of a different one.
            outcomes = (
                Counter(sample.binding for sample in model.private.get(key, ()) if sample.binding)
                if model
                else {}
            )
            candidates = []
            for args in (first, *rest):
                binding = binding_key(args)
                trials = outcomes.get(binding, 0)
                merit = _optimism(trials) if model else 0
                if trials:
                    estimate = model.predict(key, base | context(state, key, args), binding=binding)
                    merit += value(estimate)
                candidates.append((merit, args))
            shortlist = _shortlist(candidates, BINDINGS, self.cursor)
            self.trace["skills"][skill] = dict(
                index=round(score, 4), calls=[args for _, args in shortlist]
            )
            for _, args in shortlist:
                yield skill, args

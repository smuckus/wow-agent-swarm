"""Bounded backward search over grounded, observable skill effects."""

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count


@dataclass(frozen=True)
class Fact:
    kind: str
    subject: str | int | None = None


@dataclass(frozen=True)
class Operator:
    skill: str
    inputs: dict
    requires: frozenset[Fact]
    produces: frozenset[Fact]
    cost: float = 1.0


@dataclass(frozen=True)
class Candidate:
    goal: Fact
    steps: tuple[Operator, ...]
    score: float


def alternatives(
    known: set[Fact],
    goals: dict[Fact, float],
    actions: Iterable[Operator],
    *,
    estimate: Callable[[Operator], float] = lambda _: 0.0,
    depth: int = 3,
    expansions: int = 96,
    limit: int = 8,
) -> list[Candidate]:
    """Regress unmet facts through possible producers. Only the first step is executable.

    Scores for later steps use nominal costs. Forecasts at the current state are
    meaningful only for actions we can execute now. Replan on fresh evidence.
    """
    producers = defaultdict(list)
    for action in actions:
        for effect in action.produces:
            producers[effect].append(action)
    queue = []
    serial = count()
    for goal, utility in goals.items():
        if goal not in known:
            heappush(queue, (-utility, next(serial), goal, {goal}, ()))
    choices = []
    for _ in range(expansions):
        if not queue or len(choices) >= limit:
            break
        cost, _, goal, needs, suffix = heappop(queue)
        if not needs:
            first = suffix[0]
            # Different predicted futures with the same immediate action only
            # need one estimate. The cheapest path to that action was popped first.
            if any(
                c.steps[0].skill == first.skill and c.steps[0].inputs == first.inputs
                for c in choices
            ):
                continue
            choices.append(Candidate(goal, suffix, estimate(first) - cost))
            continue
        if len(suffix) >= depth:
            continue
        for action in producers[min(needs, key=lambda f: (f.kind, str(f.subject)))]:
            if action in suffix:
                continue
            before = (needs - action.produces) | (action.requires - known)
            heappush(
                queue,
                (cost + action.cost, next(serial), goal, before, (action, *suffix)),
            )
    return sorted(choices, key=lambda c: c.score, reverse=True)

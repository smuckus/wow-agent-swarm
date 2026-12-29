"""Private, read-only forecasts and the currently executing skill revision."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .commitment import forecast
from .prediction import features, target_unit

# A rule scores existing candidates. It cannot add a target or destination.
HOOKS = {
    "fight": ("approach", "defense", "continuation"),
    "engage": ("approach",),
    "retreat": ("escape",),
    "explore_for": ("search",),
    "survey_services": ("search",),
    "search_nearby": ("search",),
    "recover_corpse": ("recovery", "reclaim"),
}
HOOK_NAMES = {"exposure"}.union(*HOOKS.values())
STATS = {"mean", "support", "deviation"}


@dataclass(frozen=True)
class Tactics:
    name: str
    revision: str
    scores: dict


# Context is local to the executing asyncio task. A same-name child is the
# shipped implementation of its wrapper and uses the wrapper's scores.
current: ContextVar[Tactics | None] = ContextVar("skill_tactics", default=None)


@contextmanager
def executing(name, revision, scores=None):
    outer = current.get()
    if outer and outer.name == name and scores is None:
        yield
        return
    token = current.set(Tactics(name, revision, scores or {}))
    try:
        yield
    finally:
        current.reset(token)


class Forecasts:
    """One attempt. Bound even across nested count expressions and noisy watches."""

    def __init__(self, model, inputs):
        self.model = model
        self.target = inputs.get("target")
        self.remaining = 64
        self.state = None
        self.cache = {}

    def read(self, snapshot, skill, stat, metric):
        if self.model is None or not snapshot.get("character"):
            return None
        identity = (
            snapshot.get("journal_id"),
            snapshot.get("state_version"),
            snapshot.get("event_sequence"),
        )
        if identity != self.state:
            self.state = identity
            self.cache.clear()
        if skill not in self.cache:
            if not self.remaining or len(self.cache) >= 4:
                return None
            self.remaining -= 1
            unit = target_unit(snapshot, self.target)
            if skill in ("fight", "engage") and not unit:
                if self.target:
                    return None
                char = snapshot["character"]
                unit = next(
                    (
                        u
                        for u in snapshot.get("nearby", ())
                        if u.get("alive")
                        and u.get("target") == char.get("guid")
                        and (u.get("in_combat") or char.get("in_combat"))
                    ),
                    None,
                )
                if not unit:
                    return None
            target = unit["guid"] if unit and skill in ("fight", "engage", "retreat") else None
            x = features(snapshot, target=target)
            key = "skill:" + skill
            if skill in ("fight", "engage") and not x["combat"]:
                estimate = forecast(self.model, snapshot, target, x, key)
            else:
                estimate = self.model.predict(key, x)
            self.cache[skill] = estimate
        estimate = self.cache[skill]
        return getattr(estimate, stat).get(metric)


def specialize(starter, ref, rules):
    """A pure score patch executes the starter once, under the patch's identity.

    A second nested skill transition would train twice on the same fight, and
    credit an authored escape to both the starter and its challenger.
    """
    from dataclasses import replace

    def scoped(callback):
        def invoke(*args):
            with executing(ref.name, ref.revision, rules):
                return callback(*args)

        return invoke

    async def run(context):
        with executing(ref.name, ref.revision, rules):
            return await starter.run(context)

    return replace(
        starter,
        run=run,
        before_dispatch=scoped(starter.before_dispatch) if starter.before_dispatch else None,
        stop=replace(starter.stop, condition=scoped(starter.stop.condition))
        if starter.stop
        else None,
    )

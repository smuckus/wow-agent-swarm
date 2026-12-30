"""Shipped decision rules for skill alternatives. An authored score replaces
both the default utility and its uncertainty/exploration tie breaking.
"""

import math

from wowswarm.runtime.authoring import compile_score, evaluate
from wowswarm.runtime.prediction import WINDOWS
from wowswarm.runtime.tactics import current

MAX_EXPLORATION = 0.18


def xp_value(xp):
    return 0.38 * math.tanh(xp / 20)


def attributable(sample, _inputs):
    """Keep raw observations for learning. Score a failed, effectless call
    on its own receipts and costs, without credit for passive regeneration
    or for another action's later gains.
    """
    y = sample.outcomes
    if y.get("completed") != 0 or y.get("effect") != 0:
        return y
    return {
        key: min(0, v)
        if key.startswith(("health_change", "power_change", "work_", "loot_", "xp_"))
        else v
        for key, v in y.items()
    }


def value(
    est, stance="balanced", *, reserve=False, pursuing=False, progress_value=None, shrink=True
):
    # For paired counterfactuals, compare conditional means. Shrinking the
    # less common loadout toward zero would make a sparse history look safer.
    def observed(key, default=0.0):
        return est.adjusted(key, default) if shrink else est.mean.get(key, default)

    # These cumulative observations overlap. Blend them, don't award a kill
    # four times or assign the next skill's work as direct credit.
    def metric(name):
        total = weight = 0
        for suffix, w in zip(("", *(f"_{n}s" for n in WINDOWS)), (1, 0.5, 0.3, 0.12), strict=True):
            key = name + suffix
            if est.support.get(key):
                total += w * observed(key)
                weight += w
        return total / weight if weight else 0

    death = max(observed("death"), metric("death"), 0.65 * observed("delayed_death"))
    if reserve:
        # Death and exhausting the current HP reserve overlap.
        death = max(death, observed("depleted"))
    work = 0.6 * metric("work") if progress_value is None else progress_value
    return (
        work
        + (0 if pursuing else xp_value(metric("xp")))
        - observed("capacity_denied")
        + 0.08 * metric("loot")
        + 0.35 * metric("health_change")
        + 0.1 * metric("power_change")
        - 0.12 * math.tanh(metric("durability_loss") / 10)
        + observed("recovery", 0.5)
        - 0.5
        - 2.4 * death * (1 if stance == "balanced" else 1.5)
        - 0.12 * min(1, observed("seconds") / 45)
    )


def exploration_value(row):
    """Separate the empirical rate from the value of retrying a noisy drop."""
    p, n = row["rate"], row["trials"]
    # Trying an unknown source has information value, never observed credit.
    # Use the starter's existing exploration budget, independent of proposal origin.
    if not n:
        return MAX_EXPLORATION
    bonus = 0
    if row["kind"] == "item":
        # A single roll cannot settle a stochastic objective. Scale exploration
        # by the remaining one-standard-error Wilson interval above the mean.
        upper = (n * p + 0.5 + math.sqrt(n * p * (1 - p) + 0.25)) / (n + 1)
        bonus = MAX_EXPLORATION * (upper - p)
    return bonus


def objective_value(rows):
    # Keep estimates and exploration separate in the decision trace.
    return max((0.6 * (r["rate"] or 0) + r["exploration"] for r in rows), default=0)


def uncertainty(est):
    # Approximate standard error, with a weak floor for sparse observations.
    spread = math.hypot(
        *(
            scale * est.deviation.get(k, 0)
            for k, scale in (("death", 2.4), ("work", 0.6), ("health_change", 0.35))
        )
    )
    support = max(
        (est.support.get(k, 0) for k in ("death", "work", "health_change", "xp")), default=0
    )
    return min(MAX_EXPLORATION, math.hypot(0.085, spread) / math.sqrt(1 + support))


def score(hook, snapshot, options):
    """Evaluate a pinned revision on exactly the candidates the client supplied."""
    owner = current.get()
    if not owner or hook not in owner.scores:
        return False
    combat = (
        {o["name"]: o["prediction"]["mean"].get("death") for o in options}
        if hook == "continuation"
        else {}
    )
    scores = []
    for option in options:
        candidate = dict(
            name=option["name"].split("@")[0],
            target=option.get("bind"),
            inputs=option.get("inputs", {}),
            starter=option["value"],
            base=option.get("base", 0),
            risk=option.get("projected_risk", 0),
            uncertainty=option.get("uncertainty", 0),
        )
        result = evaluate(
            compile_score(owner.scores[hook]["score"]),
            dict(
                combat=combat,
                snapshot=snapshot,
                candidate=candidate,
                prediction=option.get("prediction", {}),
            ),
        )
        if type(result) not in (int, float) or not -1e12 <= result <= 1e12:
            # Never compare different units on partial data.
            for item in options:
                item["fallback"] = "missing_or_invalid_score"
            return False
        scores.append(result)
    if len(options) > 1 and len(set(scores)) == 1:
        for item in options:
            item["fallback"] = "tied_scores"
        return False
    for option, result in zip(options, scores, strict=True):
        option["starter"] = option["value"]
        option["value"] = result
        option["scored_by"] = owner.revision
    return True


def contact_value(est, stance, risk, *, fleeing):
    # Only charge incremental risk beyond losses already observed.
    return value(est, stance, reserve=fleeing) - 2.4 * max(0, risk - est.adjusted("death"))


def preferred(options):
    first = options[0]
    best = max(options, key=lambda o: o["value"])
    if "scored_by" in first:
        return best
    margin = math.hypot(best["uncertainty"], first["uncertainty"])
    return best if best["value"] - first["value"] > margin else first


def select(hook, options, rng, *, explore=False):
    best = max(options, key=lambda o: o["value"])
    if "scored_by" in options[0]:
        return best, False
    if hook in ("approach", "continuation", "exposure"):
        return preferred(options), False
    if explore and len(options) > 1 and rng.random() < 0.12:
        for o in options:
            o["draw"] = o["value"] + o["uncertainty"] * max(-1, min(1, rng.gauss(0, 1)))
        return max(options, key=lambda o: o["draw"]), True
    if (
        hook == "defense"
        and best["action"] != options[0]["action"]
        and not any(o.get("projected_risk") for o in options)
    ):
        return preferred(options), False
    return best, False

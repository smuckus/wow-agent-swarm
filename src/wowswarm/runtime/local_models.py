"""Compose private forecasts. Safety gates, exploration and dispatch live in the controller."""

from __future__ import annotations

import math

from .combat_cost import ESCAPE_RESERVE, CombatCost
from .progress_model import ProgressModel
from .route_risk import RouteRisk


def _compact(row, keys):
    return {key: round(row[key], 3) for key in keys if row.get(key) is not None}


class LocalModels:
    def __init__(self, directory=None):
        self.route = RouteRisk()
        self.combat = CombatCost()
        self.progress = ProgressModel(directory)

    def update(self, record):
        self.route.update(record)
        self.combat.update(record)
        self.progress.update(record)

    def pull(self, context, snapshot, target):
        """A lone opponent must have repeatedly overmatched this character."""
        features = self.combat.features(snapshot, target)
        risk = self.combat.enemy_difficulty(context, features)
        return {
            **_compact(
                risk,
                (
                    "enemy_support",
                    "enemy_observations",
                    "unsustainable_probability",
                    "damage_fraction",
                    "enemy_damage_fraction",
                    "handoff_health_left",
                    "damage_taken_per_second",
                    "damage_dealt_per_second",
                    "seconds_between_hits",
                    "damage_per_hit",
                    "damage_per_bar",
                    "rate_support",
                    "incoming_dps",
                    "remaining_seconds",
                    "projected_health_left",
                ),
            ),
            "avoid": (risk["enemy_support"] >= 1.5 and risk["unsustainable_probability"] >= 0.60)
            or (
                risk["rate_support"] >= 1.5
                and risk.get("projected_health_left", 1) < ESCAPE_RESERVE
            ),
        }

    def score(self, stats, context, snapshot, target, exits):
        """Estimate utility for an eligible contact. Keep the existing support and safety checks.

        Exit rays are optimistic previews. The skill checks the actual terrain before moving.
        Success already requires survival, so avoid multiplying it by survival a second time.
        """
        position = snapshot["character"].get("position")
        candidates = []
        if position:
            start = tuple(position[k] for k in "xyz")
            for point in exits[:8]:
                candidates.append(self.route.estimate(snapshot, (start, point)))
        best = min(
            candidates,
            key=lambda r: (r["exposed_hostiles"], r["extra_pull"] - r["clearance"]),
            default={},
        )
        features = self.combat.features(snapshot, target)
        opponent = self.pull(context, snapshot, target)
        for tactic, row in stats.items():
            cost = self.combat.estimate(context, tactic, features)
            work = self.progress.estimate(context, tactic)
            risk = best if tactic == "retreat" else {}
            # Shrink small samples toward the same weak mortality prior as the baseline.
            support = cost["support"]
            death = (support * (cost["death_probability"] or 0) + 0.2) / (support + 2)
            ready_support = cost["metric_support"]["ready_seconds"]
            ready = cost["ready_seconds"] if ready_support >= 2 else 0
            seconds = max(work["seconds"], ready or 0, 1)
            pace = min(1.0, 30 / seconds)
            harm = row["expected_damage_fraction"]
            if cost["health_left"] is not None and context.health_fraction is not None:
                harm = max(0, context.health_fraction - cost["health_left"])
            if tactic == "fight" and opponent["enemy_support"]:
                harm = max(harm, opponent.get("damage_fraction", 0))
            if (
                tactic == "fight"
                and context.health_fraction
                and "projected_health_left" in opponent
            ):
                harm = max(harm, context.health_fraction - opponent["projected_health_left"])
            pull = risk.get("extra_pull", (row["new_pulls"] + 0.2) / (row["opportunities"] + 2))
            abort = (row["interrupted"] + 0.2) / (row["opportunities"] + 2)
            # Clearance covers disengagement within a leg. It is separate from death.
            delayed = 1 - risk.get("clearance", 1)
            utility = (
                work["progress"] * pace
                - death
                - 0.25 * (pull + abort)
                - 0.20 * harm
                - 0.1 * delayed
            )
            # A clean escape preserves an opportunity to work elsewhere. Value
            # that option in proportion to the risk of committing here. It is
            # never counted as XP, a kill or a verified work outcome.
            hazard = opponent["unsustainable_probability"] if opponent["enemy_support"] else abort
            if tactic == "retreat":
                escape_pace = min(1, 30 / max(row["escape_seconds"] or 0, ready or 0, 1))
                utility += hazard * row["escape_probability"] * escape_pace * (1 - harm)
            elif opponent["enemy_support"]:
                utility -= max(0, hazard - abort) * work["progress"] * pace
            uncertainty = math.sqrt(
                (work["uncertainty"] * pace) ** 2
                + death * (1 - death) / (support + 3)
                + (
                    pull * (1 - pull) / (risk.get("extra_support", row["weight"]) + 3)
                    + abort * (1 - abort) / (row["weight"] + 3)
                )
                / 16
            )
            row.update(
                forecast={
                    **_compact(
                        cost,
                        (
                            "kill_seconds",
                            "health_left",
                            "resource_left",
                            "ready_seconds",
                            "ready_probability",
                            "support",
                        ),
                    ),
                    **(
                        opponent
                        if tactic == "fight"
                        else _compact(
                            row, ("escape_weight", "escape_probability", "escape_seconds")
                        )
                    ),
                    **_compact(work, ("progress", "seconds")),
                    **_compact(risk, ("clearance", "extra_pull", "extra_support")),
                    "survival": round(1 - death, 3),
                    "ready_support": ready_support,
                },
                route=_compact(risk, ("extra_pull", "clearance", "exposed_hostiles", "support")),
                utility=round(utility, 4),
                uncertainty=round(uncertainty, 4),
                death_probability=round(death, 3),
                progress_probability=round(work["progress"], 3),
                success_weight=round(work["success_weight"], 3),
                progress_weight=round(work["progress_weight"], 3),
            )

    def advice(self, snapshot, intention, candidates, *, context=None, target=None):
        advice = {}
        if intention:
            estimates = self.progress.shortlist(snapshot, intention, candidates)
            if estimates:
                advice["similar_attempts"] = estimates
        if snapshot.get("equipment_options") and context:
            keys = ("kill_seconds", "health_left", "ready_seconds", "support")
            gear = [
                {
                    "item": row["name"],
                    "slot": row["slot"],
                    "equipped": _compact(row["current_estimate"], keys),
                    "candidate": _compact(row["estimate"], keys),
                }
                for row in self.combat.gear_options(snapshot, context, target)
                if "estimate" in row
            ]
            if gear:
                advice["gear_against_current_threat"] = gear[:2]
        return advice

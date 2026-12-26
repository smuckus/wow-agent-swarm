"""Replay recorded pre-contact choices against private experience, without a live client.

Only client events up to the evaluated instant are visible. Old recordings lack
equipment at approach, so carry forward the last *previous* combat loadout.
Omit mismatched exposure geometry. Never fit outcomes after the first new veto.
"""

import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from wowswarm.client.factions import faction_catalog
from wowswarm.evaluation.survival import SurvivalPolicy, _exposures
from wowswarm.runtime.combat_cost import CombatCost
from wowswarm.runtime.encounters import EncounterLearning, record_hit


class Journal:
    def __init__(self, directory, dbc):
        self.catalog = faction_catalog(dbc)
        if not self.catalog.templates:
            raise ValueError("Provide --data-dir with the client's extracted faction tables")
        self.me = json.loads((directory / "control.json").read_text())["character"]
        self.units = {}
        self.character = {"guid": self.me}
        self.events = self.read(directory / "client.jsonl")
        self.next = next(self.events, None)

    @staticmethod
    def read(path):
        with path.open() as stream:
            for line in stream:
                if line.endswith("\n"):
                    yield json.loads(line)

    def advance(self, until, hits=None, start=0):
        while self.next and self.next["t"] <= until:
            self.advance_one(hits, start)

    def advance_one(self, hits=None, start=0):
        event = self.next
        self.next = next(self.events, None)
        kind = event["kind"]
        guid = event.get("guid")
        if kind in ("connected", "disconnected"):
            self.units.clear()
        elif guid == self.me:
            self.character.update(event)
        elif kind == "disappeared":
            self.units.pop(guid, None)
        elif kind in {"appeared", "identified", "entity_moved"} and event.get("type") == "creature":
            self.units[guid] = event
        elif guid in self.units and kind in {"unit_changed", "unit_target_changed"}:
            self.units[guid].update(event)
            if event.get("health") == 0:
                self.units[guid]["alive"] = False
        if hits is not None:
            if kind in ("melee", "spell_damage"):
                record_hit(hits, self.me, event, event["t"] - start)
            if kind == "unit_changed" and guid == hits["target"] and "health" in event:
                hits["last_target_health"] = event["health"]

    def view(self, record, choice):
        ctx = choice["context"]
        char = {**self.character, **record["origin"], "alive": True, "in_combat": False}
        char["health"] = round(ctx["health_fraction"] * char["max_health"])
        if ctx.get("resource_fraction") is not None and (power := char.get("power_type")):
            char[power] = round(ctx["resource_fraction"] * char["max_" + power])
        if choice["route"]:
            char["position"] = dict(zip("xyz", choice["route"][0], strict=True))
        units = [
            {
                **u,
                "static_faction_reaction": self.catalog.reaction(
                    u.get("faction_template"), char.get("faction_template")
                ),
            }
            for u in self.units.values()
        ]
        return {"character": char, "nearby": units}

    def enrich(self, record, start):
        """Upgrade a legacy contact only after evaluating every pre-contact approach."""
        contacts = [
            c
            for c in record["choices"]
            if c["context"]["phase"] == "contact" and not c["preceding_deaths"]
        ]
        if not contacts:
            return {}
        choice = contacts[0]
        self.advance(start + choice["at"])
        features = choice.setdefault("combat_features", {})
        observed = self.units.get(choice.get("target"), {})
        if observed.get("entry"):
            features.setdefault("target_entry", observed["entry"])
        if observed.get("name"):
            features.setdefault("target_name", observed["name"].casefold())
        if observed.get("max_health"):
            features.setdefault("target_max_health", observed["max_health"])
        if observed.get("level"):
            features.setdefault("target_level", observed["level"])
        features.setdefault("max_health", choice.get("max_health"))
        handoff = next((c for c in contacts[1:] if c["tactic"] != choice["tactic"]), None)
        stop = record["duration_seconds"]
        if handoff:
            stop = handoff["at"]
            choice.setdefault(
                "health_at_handoff",
                round(handoff["context"]["health_fraction"] * choice["max_health"]),
            )
        if record["deaths"]:
            stop = min(stop, record["deaths"][0]["at"])
        exchange = dict(
            target=choice.get("target"),
            at=choice["at"],
            hits_taken=0,
            hits_dealt=0,
            enemy_damage=0,
            damage_dealt=0,
        )
        self.advance(start + stop, exchange, start)
        for k, v in exchange.items():
            choice.setdefault(k, v)
        return {k: v for k, v in features.items() if not k.startswith("target_") and k != "style"}


class ReplayCost(CombatCost):
    loadout = None

    def features(self, snapshot, target=None):
        return {**(self.loadout or {}), **super().features(snapshot, target)}


class Probe(SurvivalPolicy):
    """Run dispatch guards without actually recording or executing a decision."""

    def snapshot(self, **kwargs):
        return self.view

    def _record(self, context, tactic, reason, **kwargs):
        pass

    def _context(self, snapshot, phase, threats):
        return replace(super()._context(snapshot, phase, threats), exit_kind=self.exit_kind)

    def evaluate(self, view, choice):
        self.view = view
        self.exit_kind = choice["context"]["exit_kind"]
        if choice["route"]:
            return self.route(choice["route"])
        return self.check_target(view, "fight", {"target": choice["target"]})


def replay_exchanges(records, journal, temp):
    """Cold-start each fight and stop at the recorded handoff. Never use later events as input."""
    results = []
    for index, record in enumerate(records, 1):
        contacts = [
            c
            for c in record["choices"]
            if c["context"]["phase"] == "contact" and not c["preceding_deaths"]
        ]
        if not contacts or contacts[0]["tactic"] != "fight":
            continue
        choice = contacts[0]
        start = record["recorded_at"] - record["duration_seconds"]
        clock = start + choice["at"]
        journal.advance(clock)
        target = choice["target"]
        if target not in journal.units:
            continue
        view = journal.view(record, choice)
        char = view["character"]
        char.update(in_combat=True)
        char["position"] = (record.get("contact_position_and_resources") or {}).get(
            "position"
        ) or char["position"]
        opponent = next(u for u in view["nearby"] if u["guid"] == target)
        opponent.update(target=journal.me, in_combat=True)
        handoff = next((c for c in contacts[1:] if c["tactic"] != "fight"), None)
        stop = (
            handoff["at"] if handoff else record.get("clearance_at") or record["duration_seconds"]
        )
        learner = EncounterLearning(temp, local_models=True, learn=False)
        policy = SurvivalPolicy(None, learner, lambda *a, **kw: None)
        with patch("time.monotonic", return_value=clock) as timer:
            learner.observe(view)
            if policy.disengage(view) or not (opening := learner.opening("contact")):
                continue
            while journal.next and journal.next["t"] < start + stop:
                clock = journal.next["t"]
                timer.return_value = clock
                group = []
                while journal.next and journal.next["t"] == clock:
                    group.append(journal.next)
                    journal.advance_one()
                if target not in journal.units or not journal.units[target].get("alive"):
                    break
                if not any(e["kind"] in ("unit_changed", "melee", "spell_damage") for e in group):
                    continue
                char["health"] = journal.character.get("health", char["health"])
                opponent.update(journal.units[target])
                learner.observe(view, group, now=clock)
                if not char["health"] or policy.disengage(view):
                    break
            updates = opening.get("reassessments", [])
            results.append(
                dict(
                    encounter=index,
                    enemy=opponent.get("name"),
                    historical_handoff=bool(handoff),
                    max_health=char["max_health"],
                    historical_seconds=round(stop - choice["at"], 2),
                    historical_kill=any(
                        e["kind"] in ("xp_gained", "quest_kill")
                        and e["evidence"].get("target", e["evidence"].get("guid"))
                        in (target, int(target, 16))
                        and e["at"] <= stop
                        for e in record["progress"]
                    ),
                    earlier=bool(opening.get("early_retreat")),
                    checks=len(updates),
                    last=updates[-1] if updates else None,
                )
            )
    return dict(exchanges=results)


def replay(directory, data_dir, end, temp, *, exchanges=False):
    journal = Journal(directory, data_dir)
    with closing(
        sqlite3.connect((directory / "encounters.sqlite").as_uri() + "?mode=ro", uri=True)
    ) as db:
        records = [
            json.loads(p) for (p,) in db.execute("SELECT payload FROM encounters ORDER BY rowid")
        ]
    if exchanges:
        return replay_exchanges([r for r in records if r["recorded_at"] <= end], journal, temp)
    experienced = EncounterLearning(temp, local_models=True, learn=False)
    experienced.models.combat = ReplayCost()
    fresh = EncounterLearning(temp, local_models=True, learn=False, use_experience=False)
    arms = [Probe(None, h, lambda *a, **kw: None) for h in (fresh, experienced)]
    for arm in arms:
        arm.player = arm
    frozen = None
    skipped = 0
    results = []
    for index, record in enumerate(records, 1):
        if record["recorded_at"] > end:
            break
        start = record["recorded_at"] - record["duration_seconds"]
        for choice in record["choices"]:
            if choice["tactic"] != "proceed" or (
                record["contact_at"] is not None and choice["at"] >= record["contact_at"]
            ):
                continue
            journal.advance(start + choice["at"])
            view = journal.view(record, choice)
            if choice["route"]:
                threats = _exposures(view, choice["route"])
            else:
                target = journal.units.get(choice["target"])
                threats = (
                    arms[0]._target_threats(view, target) if target and target.get("alive") else []
                )
            if (
                len(threats) != 1
                or threats[0].get("level", 0) - view["character"]["level"]
                != choice["context"]["level_delta"]
            ):
                skipped += 1
                continue
            unit = threats[0]
            a, b = [arm.evaluate(view, choice) for arm in arms]
            estimate = arms[1]._forecast(view, threats)
            excluded = unit["guid"] in arms[1].deferred_targets(view)
            if not a and b and not frozen:
                frozen = index
            results.append(
                dict(
                    encounter=index,
                    kind="route" if choice["route"] else "target",
                    prior_records=experienced.summary()["completed"],
                    excluded_before_planning=excluded,
                    enemy=unit.get("name"),
                    entry=unit.get("entry"),
                    guid=unit["guid"],
                    seconds_before_contact=round(record["contact_at"] - choice["at"], 2)
                    if record["contact_at"] is not None
                    else None,
                    fresh=a or "proceed",
                    experienced=b or "proceed",
                    forecast=estimate,
                )
            )
        if not frozen:
            loadout = journal.enrich(record, start)
            if loadout:
                experienced.models.combat.loadout = loadout
            experienced._include(record)
    return dict(first_changed=frozen, unmatched=skipped, choices=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--data-dir", default=os.getenv("WOWSWARM_DATA_DIR"))
    parser.add_argument("--end", type=float, default=float("inf"))
    parser.add_argument(
        "--exchanges",
        action="store_true",
        help="Independently replay each recorded fight with no previous experience",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as scratch:
        print(
            json.dumps(
                replay(
                    args.directory.resolve(),
                    args.data_dir,
                    args.end,
                    Path(scratch),
                    exchanges=args.exchanges,
                ),
                indent=2,
            )
        )

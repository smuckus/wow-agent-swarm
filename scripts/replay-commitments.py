"""Chronological, read-only replay. Scores are probes on the recorded trajectory.

Use --freeze to stop training at the first changed decision. Later positions in
either mode are historical observations, not a simulated alternate playthrough.
"""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from wowswarm.client.factions import faction_catalog
from wowswarm.client.objects import UNIT_FLAG_IN_COMBAT
from wowswarm.evaluation.outcome_policy import PredictivePolicy
from wowswarm.evaluation.survival import SurvivalPolicy, _exposures
from wowswarm.runtime.commitment import Commitment
from wowswarm.runtime.prediction import Example, OutcomeModel, target_unit


def score(policy, snapshot, target, route=False, inputs=None):
    options = policy._approaches(snapshot, "fight", target, "balanced", inputs=inputs)
    choice = policy._preferred(options)["name"]
    if route:
        choice = "defer" if policy.exposed(snapshot, target, "balanced") else "proceed"
    est = options[0]["prediction"]
    return dict(
        choice=choice,
        score=round(options[0]["value"], 4),
        evidence=round(est["support"].get("death", 0), 3),
        depletion=est["mean"].get("depleted"),
        hp_spent=est["mean"].get("hp_spent"),
    )


def observed(directory, until):
    with (directory / "client.jsonl").open() as f:
        for line in f:
            if line.endswith("\n"):
                event = json.loads(line)
                if event["t"] > until:
                    break
                yield event


def modern(db, directory, until, policy, freeze):
    """Play top-level skills and observed server combat exits, in timestamp order."""
    frozen = False
    model = policy.history.model
    events = observed(directory, until)
    event = next(events, None)
    trace = row = None
    results = []
    for i, t, raw, args, action, data, x, labels, scope in db.execute(
        """
        SELECT t.id,t.stamp,t.before,t.args,t.action,t.details,t.inputs,t.labels,d.scope
        FROM transitions t LEFT JOIN decisions d ON d.id=t.decision
        WHERE t.action IN ('skill:fight','skill:engage','skill:retreat','skill:rest')
        AND t.labels IS NOT NULL AND t.stamp<? ORDER BY t.stamp""",
        (until,),
    ):
        before, detail, inputs, y = map(json.loads, (raw, data, x, labels))
        finish = t + y["seconds"]
        if finish > until:
            break
        char = before["character"]
        # The compact view omits spellbook and consumables. Their observed
        # counts are part of the recorded pre-dispatch features.
        target = json.loads(args).get("target")
        unit = target_unit(before, target)
        if trace and trace.journal != before["journal_id"]:
            trace = row = None
        # The previous skill can finish while the combat flag is still set.
        # Only consume server events up to this decision, never its outcome.
        while event and event["t"] <= t:
            if (
                trace
                and event.get("journal_id") == trace.journal
                and event["sequence"] > trace.cursor
            ):
                if event["kind"] in ("disconnected", "resurrected"):
                    trace = row = None
                elif (
                    event["kind"] == "unit_changed"
                    and event["guid"] == char["guid"]
                    and "flags" in event
                    and event.get("health") is not None
                    and (not event["health"] or not event["flags"] & UNIT_FLAG_IN_COMBAT)
                ):
                    sample = trace.result(
                        dict(alive=bool(event["health"]), health=event["health"]), event["t"]
                    )
                    if row:
                        row.update(actual=sample.outcomes)
                    if not frozen:
                        model.learn(sample)
                    trace = row = None
                elif event["kind"] in ("xp_gained", "quest_kill"):
                    trace.observe({"character": {}, "event_sequence": event["sequence"]}, [event])
            event = next(events, None)
        if trace and not char.get("in_combat"):
            # No precise observed end in the gap. Don't use later regenerated HP.
            trace = row = None
        if scope == "approach" and unit:
            row = dict(
                id=i,
                enemy=unit.get("name"),
                hp=char["health"],
                maximum=char["max_health"],
                delta=inputs.get("target_delta"),
                **score(policy, before, target, inputs=inputs),
            )
            results.append(row)
            frozen |= freeze and row["choice"] != "proceed"
        if not trace:
            trace = Commitment.from_attempt(action, y, i, t, before, target, inputs)
        if trace:
            trace.withdrew |= action == "skill:retreat"
            after = detail["after"]
            if not trace.observe(after, detail["events"]):
                trace = row = None
            elif not after["character"]["alive"] or not after["character"].get("in_combat"):
                sample = trace.result(after["character"], finish)
                if row:
                    row.update(actual=sample.outcomes)
                if not frozen:
                    model.learn(sample)
                trace = row = None
        else:
            row = None
        if not frozen:
            model.learn(Example(action, inputs, y))
    return results


# Legacy encounter archives predate transitions. Reconstruct client views
# from the journal as in the original replay-pull-decisions.py (3fb09ee).
class Journal:
    def __init__(self, directory, dbc):
        self.catalog = faction_catalog(dbc)
        if not self.catalog.templates:
            raise ValueError("Provide --data-dir with the client's extracted faction tables")
        self.me = json.loads((directory / "control.json").read_text())["character"]
        self.units = {}
        self.character = {"guid": self.me}
        self.events = observed(directory, float("inf"))
        self.next = next(self.events, None)

    def advance(self, until):
        while self.next and self.next["t"] <= until:
            self.advance_one()

    def advance_one(self):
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
        return {"character": char, "nearby": units, "journal_id": "legacy", "event_sequence": 0}


def legacy(db, directory, until, policy, freeze, data):
    journal = Journal(directory, data)
    frozen = False
    results = []
    for i, payload in db.execute("SELECT rowid,payload FROM encounters ORDER BY rowid"):
        r = json.loads(payload)
        if r["recorded_at"] > until:
            break
        start = r["recorded_at"] - r["duration_seconds"]
        rows = []
        for c in r["choices"]:
            if c["tactic"] != "proceed" or (
                r["contact_at"] is not None and c["at"] >= r["contact_at"]
            ):
                continue
            journal.advance(start + c["at"])
            view = journal.view(r, c)
            target = target_unit(view, c["target"])
            if c["route"]:
                threats = _exposures(view, c["route"])
            else:
                threats = (
                    SurvivalPolicy._target_threats(view, target)
                    if target and target.get("alive")
                    else []
                )
            if (
                len(threats) != 1
                or threats[0].get("level", 0) - view["character"]["level"]
                != c["context"]["level_delta"]
            ):
                continue
            enemy = threats[0]
            result = dict(
                id=i,
                enemy=enemy.get("name"),
                guid=enemy["guid"],
                route=bool(c["route"]),
                hp=view["character"]["health"],
                **score(policy, view, enemy["guid"], bool(c["route"])),
            )
            rows.append(result)
            results.append(result)
            frozen |= freeze and result["choice"] != "proceed"
        contacts = [
            c
            for c in r["choices"]
            if c["context"]["phase"] == "contact" and not c["preceding_deaths"]
        ]
        if not contacts or contacts[0]["tactic"] != "fight" or not r["survival_known"]:
            continue
        first = contacts[0]
        journal.advance(start + first["at"])
        view = journal.view(r, first)
        trace = Commitment.begin(i, start + first["at"], view, first["target"])
        if not trace:
            continue
        died = bool(r["deaths"])
        stop = r["deaths"][0]["at"] if died else r["clearance_at"]
        if stop is None or stop < first["at"]:
            continue
        end = dict(r["deaths"][0] if died else r["combat_clearance_state"], alive=not died)
        trace.withdrew = any(c["tactic"] == "retreat" for c in contacts)
        receipts = [
            dict(e["evidence"], kind=e["kind"])
            for e in r["progress"]
            if first["at"] <= e["at"] <= stop
        ]
        trace.observe(dict(character=end, event_sequence=1), receipts)
        sample = trace.result(end, start + stop)
        for row in rows:
            if row["guid"] == trace.target:
                row.update(actual=sample.outcomes)
        if not frozen:
            policy.history.model.learn(sample)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--end", type=float, required=True)
    parser.add_argument("--freeze", action="store_true")
    parser.add_argument("--data-dir", default=os.getenv("WOWSWARM_DATA_DIR"))
    args = parser.parse_args()
    directory = args.directory.resolve()
    path = directory / "transitions.sqlite"
    current = path.exists()
    if not current:
        path = directory / "encounters.sqlite"
    with (
        closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db,
        closing(sqlite3.connect(":memory:")) as scratch,
    ):
        scratch.execute("CREATE TABLE decisions (reference TEXT, chosen TEXT)")
        policy = PredictivePolicy(SimpleNamespace(model=OutcomeModel(), db=scratch), "active")
        call = (db, directory, args.end, policy, args.freeze)
        rows = modern(*call) if current else legacy(*call, args.data_dir)
        for row in rows:
            print(json.dumps(row))


if __name__ == "__main__":
    main()

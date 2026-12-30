"""Bounded private training examples, independent of the verbose replay window."""

import json
from dataclasses import asdict, replace

from .consequences import equip_context
from .prediction import PRIVATE_LIMIT, VERSION, Example, binding_key

REPLAY_ROWS = 1024
SWEEP_INTERVAL = 256


class TrainingHistory:
    def __init__(self, db, model, legacy):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS training (
                seq INTEGER PRIMARY KEY, action TEXT NOT NULL, source INTEGER UNIQUE,
                sample TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS training_action ON training(action, seq);
            CREATE TABLE IF NOT EXISTS history_totals (
                singleton INTEGER PRIMARY KEY, version INTEGER, examples INTEGER,
                choices INTEGER, changed INTEGER);
        """)
        version = db.execute("SELECT version FROM history_totals").fetchone()
        if version is None:
            # First open of an old character. Import exactly the evidence that
            # the old loader would have used, before discarding any snapshots.
            db.execute("BEGIN IMMEDIATE")
            with db:
                for sample in legacy:
                    model.learn(sample)
                for window in model.private.values():
                    for sample in window:
                        self.remember(sample)
                db.execute("INSERT INTO history_totals VALUES(1,?,0,0,0)", (VERSION,))
        else:
            if version != (VERSION,):
                raise ValueError("Unsupported training history version")
            for payload, args in db.execute("""
                SELECT t.sample, r.args FROM training t
                LEFT JOIN transition_records r ON t.action LIKE 'skill:%'
                    AND r.id=t.source AND t.action=r.action
                ORDER BY t.seq
            """):
                sample = Example.from_record(json.loads(payload))
                if args and not sample.binding:
                    sample = replace(sample, binding=binding_key(json.loads(args)))
                if args and sample.action == "skill:equip" and "equip_entry" not in sample.inputs:
                    # Recover identity only from the original dispatch, never
                    # from whichever item the agent happens to be holding now.
                    sample.inputs.update(equip_context(json.loads(args)))
                    if "free_slots" in sample.inputs:
                        sample.inputs["bag_full"] = int(sample.inputs["free_slots"] == 0)
                model.learn(sample)

    def remember(self, sample, source=None):
        self.db.execute(
            "INSERT INTO training(action,source,sample) VALUES (?,?,?)",
            (sample.action, source, json.dumps(asdict(sample), separators=(",", ":"))),
        )
        self.db.execute(
            """DELETE FROM training WHERE action=? AND seq <= (
                SELECT seq FROM training WHERE action=? ORDER BY seq DESC LIMIT 1 OFFSET ?
            )""",
            (sample.action, sample.action, PRIVATE_LIMIT),
        )

    def followup(self, source, update):
        self.db.execute(
            "UPDATE training SET sample=json_patch(sample,?) WHERE source=?",
            (json.dumps({"outcomes": update}), source),
        )

    def sweep(self, protected):
        # The caller holds a transaction. Keep recent evidence used directly by
        # repeat detection and quest progress, even during long movement loops.
        db = self.db
        removed = db.execute(
            """DELETE FROM transition_records WHERE status IS NOT NULL
               AND id <= (SELECT id FROM transition_records ORDER BY id DESC LIMIT 1 OFFSET ?)
               AND id NOT IN (SELECT value FROM json_each(?))
               AND id NOT IN (SELECT id FROM transition_records
                  WHERE parent IS NULL AND action LIKE 'skill:%' ORDER BY id DESC LIMIT 12)
               AND id NOT IN (SELECT id FROM transition_records
                  WHERE action='skill:fight' AND status='skill_completed'
                  ORDER BY id DESC LIMIT 24)
               RETURNING labels IS NOT NULL""",
            (REPLAY_ROWS, json.dumps(list(protected))),
        ).fetchall()
        # Lifetime metrics include retired rows. Keep decision IDs referenced
        # by retained snapshots, plus a tail of proposals that never dispatched.
        retired = db.execute(
            """DELETE FROM decisions WHERE id <= (
                SELECT id FROM decisions ORDER BY id DESC LIMIT 1 OFFSET ?)
                AND id NOT IN (SELECT decision FROM transition_records WHERE decision IS NOT NULL)
                RETURNING reference != chosen""",
            (REPLAY_ROWS,),
        ).fetchall()
        db.execute(
            """UPDATE history_totals SET
               examples=examples+?, choices=choices+?, changed=changed+?""",
            (sum(r[0] for r in removed), len(retired), sum(bool(r[0]) for r in retired)),
        )
        db.execute(
            """DELETE FROM loadouts WHERE id NOT IN (
                SELECT before_loadout FROM transition_records WHERE before_loadout IS NOT NULL
                UNION SELECT after_loadout FROM transition_records
                WHERE after_loadout IS NOT NULL)"""
        )
        db.execute(
            """DELETE FROM commitments WHERE opening <= (
                SELECT opening FROM commitments ORDER BY opening DESC LIMIT 1 OFFSET ?)""",
            (PRIVATE_LIMIT,),
        )

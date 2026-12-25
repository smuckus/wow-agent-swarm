import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "compare-encounter-fleets.py"


def write_records(path, start, entries):
    path.write_text(
        "".join(json.dumps({"t": start + elapsed, **row}) + "\n" for elapsed, row in entries)
    )


def fleet(root, start, *, reference):
    root.mkdir()
    (root / "window.json").write_text(json.dumps({"start": start, "end": start + 120}))
    roster = [
        {"name": "Priest", "guid": "2", "race": "human", "class": "priest", "pair_id": "def"},
        {"name": "Warrior", "guid": "1", "race": "orc", "class": "warrior", "pair_id": "abc"},
    ]
    if reference:
        (root / "roster.json").write_text(json.dumps(roster))
    else:
        (root / "run.json").write_text(json.dumps({"characters": roster[::-1], "model": "demo"}))
    for agent in roster:
        (root / agent["name"]).mkdir()
    warrior = root / "Warrior"
    journal = [
        (-1, {"kind": "entered_world", "map": 1, "position": {"x": 1, "y": 2}}),
        (0, {"kind": "unit_changed", "guid": "0x01", "health": 100}),
        (1, {"kind": "xp_gained", "total_exp": 25 if reference else 35}),
        (2, {"kind": "melee", "attacker": "0x07", "target": "0x01", "damage": 8}),
        (3, {"kind": "spell_damage", "attacker": "0x08", "target": "0x01", "damage": 9}),
        (4, {"kind": "quest_kill", "quest_id": 1}),
        (5, {"kind": "xp_gained", "total_exp": 10}),
        (6, {"kind": "quest_rewarded", "quest_id": 1, "experience_reward": 10}),
    ]
    if reference:
        journal.extend(
            [
                (7, {"kind": "unit_changed", "guid": "0x01", "health": 0}),
                (8, {"kind": "unit_changed", "guid": "0x01", "health": 0}),
                (9, {"kind": "unit_changed", "guid": "0x01", "health": 1}),
                (10, {"kind": "unit_changed", "guid": "0x01", "health": 0}),
                (15, {"kind": "resurrected"}),
                (20, {"kind": "unit_changed", "guid": "0x01", "health": 0}),
            ]
        )
    journal.append((120, {"kind": "xp_gained", "total_exp": 1000}))
    write_records(warrior / "client.jsonl", start, journal)
    audit = [
        (-1, {"kind": "step", "status": "failed", "action": "fight", "result": "private"}),
        (1, {"kind": "step", "status": "failed", "action": "fight"}),
        (2, {"kind": "model_call", "duration_seconds": 0.21, "usage": {"prompt_tokens": 11}}),
        (5, {"kind": "model_call", "duration_seconds": 2.01 if reference else 1.01}),
    ]
    if not reference:
        audit.extend(
            [
                (
                    6,
                    {
                        "kind": "planner_input",
                        "messages": [
                            {"role": "system", "content": "private"},
                            {
                                "role": "user",
                                "content": json.dumps(
                                    {
                                        "recalled_memory": {"episode": [{"excerpt": "private"}]},
                                        "task_observations": {
                                            "standing_policy": {"stance": "cautious"}
                                        },
                                    }
                                ),
                            },
                        ],
                    },
                ),
                (7, {"kind": "local_tactic", "action": "retreat"}),
                (8, {"kind": "tactic", "tactic": "retreat", "basis": "exploratory_trial"}),
                (9, {"kind": "skill_trial", "status": "accepted"}),
                (10, {"kind": "deferred", "action": "fight"}),
                (11, {"kind": "tactic", "tactic": "retreat", "basis": "risk_avoidance"}),
                (12, {"kind": "tactic", "tactic": "retreat", "basis": "failed_fight"}),
            ]
        )
    audit.append((120, {"kind": "planner"}))
    write_records(warrior / "decisions.jsonl", start, audit)
    priest = root / "Priest"
    write_records(
        priest / "client.jsonl",
        start,
        [
            (0, {"kind": "entered_world"}),
            (120, {"kind": "entered_world"}),
        ],
    )
    if reference:
        write_records(priest / "decisions.jsonl", start, audit)


def test_paired_report_uses_elapsed_windows_and_excludes_incomplete_pairs(tmp_path):
    reference, comparison = tmp_path / "ref", tmp_path / "cmp"
    fleet(reference, 200, reference=True)
    fleet(comparison, 1300, reference=False)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(reference), str(comparison), "--minutes", "2"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "private" not in result.stdout
    report = json.loads(result.stdout)
    assert report["paired_complete"] == 1
    partial, complete = report["pairs"]
    assert not partial["included"]
    assert partial["comparison"]["coverage"]["audit"]["missing"]
    assert complete["included"]
    assert complete["pairing"] == "explicit"
    baseline = complete["reference"]["metrics"]
    treatment = complete["comparison"]["metrics"]
    assert baseline["deaths"] == 2
    assert baseline["multiattacker_deaths"] == baseline["rapid_repeat_deaths"] == 1
    assert baseline["rapid_post_resurrection_deaths"] == baseline["recurring_failures"] == 1
    assert baseline["xp_log_awarded"] == 35
    assert baseline["quest_reward_xp"] == 10
    assert baseline["local_actions"] is baseline["prompts_with_episode"] is None
    assert baseline["planner_response_p95_seconds"] == 2.1
    assert treatment["local_actions"] == treatment["prompts_with_episode"] == 1
    assert treatment["changed_tactics"] == 2
    assert treatment["tactic_basis.failed_fight"] == treatment["stance_prompts.cautious"] == 1
    assert treatment["skill_trial_accepted"] == 1
    assert treatment["deferred_pulls"] == 1 and baseline["deferred_pulls"] == 0
    assert treatment["failed_actions"] == baseline["failed_actions"]
    assert treatment["planner_response_p95_seconds"] == 1.1
    assert complete["delta"]["xp_log_awarded"] == 10
    assert report["by_race_class"]["orc/warrior"]["deaths"] == {
        "pairs": 1,
        "mean_delta": -2,
        "bootstrap_95": None,
    }

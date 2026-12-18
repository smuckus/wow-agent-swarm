import json
import sqlite3
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from wowswarm.agent import AgentMemory
from wowswarm.cli import main
from wowswarm.client.journal import Journal


def test_agent_run_rejects_a_zero_model_call_limit_before_connecting():
    assert main(["agent", "run", "--max-model-calls", "0"]) == 2


def test_agent_archive_preserves_history_across_name_reuse(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        "wowswarm.cli.load_env",
        lambda: {
            "WOWSWARM_AGENT_ACCOUNT": "TEST",
            "WOWSWARM_AGENT_CHARACTER": "Retired",
            "WOWSWARM_AGENT_DATA_DIR": str(tmp_path),
        },
    )
    live = tmp_path / "TEST-Retired"
    memory = AgentMemory(tmp_path, agent_id=live.name)
    memory.ensure_goal("First character's goal")
    journal = Journal(live / "journal.jsonl")
    monkeypatch.setattr("wowswarm.client.journal.time.time", lambda: 100.0)
    event = journal.record("character_created", name="Retired")
    monkeypatch.setattr("wowswarm.agent.memory.time.time", lambda: 101.0)
    memory.save_strategy(intent="Find an inn", plan=[], expectation="", cursor=100.0)
    memory.record_episode(
        summary={"event_count": 1},
        report={"reason": "finished", "logs": ["Reached the inn"]},
        policy="async def policy(g): pass",
        intent="Find an inn",
    )
    memory.close()
    monkeypatch.setattr("wowswarm.client.journal.time.time", lambda: 102.0)
    journal.record("agent_turn", turn=1, intent="Find an inn", policy_reason="finished")
    journal.close()

    args = ["agent", "archive"]
    assert main([*args, "--uncompressed"]) == 0
    legacy = Path(capsys.readouterr().out.strip())
    assert main(args) == 0
    copied = Path(capsys.readouterr().out.strip())
    assert live.is_dir()
    assert main([*args, "--retire"]) == 0
    retired = Path(capsys.readouterr().out.strip())
    assert not live.exists()
    assert copied != retired

    replacement = AgentMemory(tmp_path, agent_id=live.name)
    assert replacement.goal == ""
    replacement.close()

    assert Journal.load(legacy / "journal.jsonl")[0] == event
    for archive in (copied, retired):
        assert archive.suffix == ".zip"
        with ZipFile(archive) as compressed:
            assert compressed.getinfo("journal.jsonl").compress_type == ZIP_DEFLATED
            assert json.loads(compressed.read("journal.jsonl").splitlines()[0]) == event
            with sqlite3.connect(":memory:") as db:
                db.deserialize(compressed.read("memory.sqlite3"))
                (goal,) = db.execute("SELECT value FROM state WHERE key='goal'").fetchone()
                assert json.loads(goal) == "First character's goal"
            db.close()

    assert main(["agent", "archives"]) == 0
    listing = capsys.readouterr().out
    for archive in (legacy, copied, retired):
        assert archive.parent == tmp_path / "archives"
        size = (
            sum(file.stat().st_size for file in legacy.iterdir())
            if archive.is_dir()
            else (archive.stat().st_size)
        )
        assert f"{size:,} bytes  {archive}" in listing
    assert listing.index(str(retired)) < listing.index(str(copied))

    before = retired.read_bytes()
    assert main(["agent", "timeline", str(retired), "--jsonl"]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [entry["kind"] for entry in events] == [
        "character_created",
        "policy_episode",
        "agent_turn",
    ]
    assert [entry["t"] for entry in events] == [100.0, 101.0, 102.0]
    episode = events[1]["data"]
    assert episode["turn"] == 1
    assert episode["intent"] == "Find an inn"
    assert episode["report"] == {"reason": "finished", "logs": ["Reached the inn"]}
    assert episode["policy"] == "async def policy(g): pass"
    assert retired.read_bytes() == before

    for archive in (legacy, retired):
        assert main(["agent", "timeline", str(archive)]) == 0
        output = capsys.readouterr().out
        assert "1970-01-01T00:01:41.000+00:00  policy_episode" in output
        assert "Reached the inn" in output


def test_agent_archive_rejects_missing_state_without_creating_an_archive(tmp_path, capsys):
    assert (
        main(
            [
                "agent",
                "archive",
                "--account",
                "TEST",
                "--character",
                "Missing",
                "--data-dir",
                str(tmp_path),
                "--retire",
            ]
        )
        == 2
    )
    assert "Agent state directory not found" in capsys.readouterr().err
    assert not (tmp_path / "archives").exists()


def test_compression_failure_keeps_live_state(tmp_path, capsys):
    memory = AgentMemory(tmp_path, agent_id="TEST-Retired")
    memory.close()
    live = memory.directory
    (live / "journal.jsonl").touch()
    (live / "unsupported").symlink_to(live / "journal.jsonl")

    assert (
        main(
            [
                "agent",
                "archive",
                "--account",
                "TEST",
                "--character",
                "Retired",
                "--data-dir",
                str(tmp_path),
                "--retire",
            ]
        )
        == 2
    )
    assert "unsupported state entry" in capsys.readouterr().err
    assert (live / "memory.sqlite3").is_file()
    assert (live / "journal.jsonl").is_file()
    assert list((tmp_path / "archives").iterdir()) == []


def test_swarm_run_rejects_a_zero_model_call_limit_before_reading_accounts():
    assert main(["swarm", "run", "--config", "missing.json", "--max-model-calls", "0"]) == 2


def test_eval_rejects_invalid_trial_and_threshold_settings_before_connecting():
    assert main(["eval", "starting-quest", "--trials", "0"]) == 2
    assert main(["eval", "starting-quest", "--min-success-rate", "1.1"]) == 2


def test_eval_writes_the_report_and_applies_the_success_threshold(tmp_path, monkeypatch):
    report = {"schema_version": 1, "summary": {"success_rate": 0.5}, "trials": []}

    async def evaluate(*args, **kwargs):
        return report

    monkeypatch.setattr("wowswarm.cli.evaluate_starting_quest", evaluate)
    output = tmp_path / "report.json"

    assert main(["eval", "starting-quest", "--output", str(output)]) == 0
    assert json.loads(output.read_text()) == report
    assert main(["eval", "starting-quest", "--min-success-rate", "0.51"]) == 1


def test_viewer_run_rejects_missing_credentials_before_connecting(monkeypatch, capsys):
    monkeypatch.setattr("wowswarm.cli.load_env", lambda: {})

    assert main(["viewer", "run"]) == 2
    assert "viewer configuration error" in capsys.readouterr().err

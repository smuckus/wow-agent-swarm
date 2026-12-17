import json

from wowswarm.cli import main


def test_agent_run_rejects_a_zero_model_call_limit_before_connecting():
    assert main(["agent", "run", "--max-model-calls", "0"]) == 2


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

from wowswarm.cli import main


def test_agent_run_rejects_a_zero_model_call_limit_before_connecting():
    assert main(["agent", "run", "--max-model-calls", "0"]) == 2


def test_swarm_run_rejects_a_zero_model_call_limit_before_reading_accounts():
    assert main(["swarm", "run", "--config", "missing.json", "--max-model-calls", "0"]) == 2

from wowswarm.cli import main


def test_agent_run_rejects_a_zero_model_call_limit_before_connecting():
    assert main(["agent", "run", "--max-model-calls", "0"]) == 2

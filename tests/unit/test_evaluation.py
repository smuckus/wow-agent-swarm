import asyncio
import json

import pytest

from wowswarm.agent import InferenceError, InferenceUnavailable, ModelReply
from wowswarm.evaluation import (
    MeteredBackend,
    _delete_account,
    aggregate_trials,
    write_report,
)
from wowswarm.gm import GMCommandError


class FakeBackend:
    def __init__(self, outcome):
        self.outcome = outcome

    async def complete(self, messages):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def test_metered_backend_records_usage_and_endpoint_latency():
    backend = MeteredBackend(
        FakeBackend(
            ModelReply(
                content="ok",
                model="local-model",
                usage={"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
            )
        )
    )

    reply = asyncio.run(backend.complete([{"role": "user", "content": "test"}]))

    assert reply.model == "local-model"
    metrics = backend.usage_metrics()
    assert metrics["endpoint_calls"] == 1
    assert metrics["endpoint_seconds"] >= 0
    assert metrics["prompt_tokens"] == 12
    assert metrics["completion_tokens"] == 3
    assert metrics["total_tokens"] == 15
    assert metrics["usage_reported_calls"] == 1


def test_metered_backend_fails_fast_instead_of_entering_agent_retry_loop():
    backend = MeteredBackend(FakeBackend(InferenceUnavailable("offline")))

    with pytest.raises(InferenceError, match="offline"):
        asyncio.run(backend.complete([]))

    assert backend.calls == 0
    assert backend.usage_metrics()["endpoint_calls"] == 0


def test_trial_summary_reports_server_verified_success_and_cost_metrics():
    trials = [
        {
            "success": True,
            "duration_seconds": 20.0,
            "model_calls": 4,
            "failed_policy_actions": 1,
            "policy_errors": 0,
            "client_errors": 0,
            "died": False,
            "inference": {"total_tokens": 100},
        },
        {
            "success": False,
            "duration_seconds": 40.0,
            "model_calls": 6,
            "failed_policy_actions": 2,
            "policy_errors": 1,
            "client_errors": 1,
            "died": True,
            "inference": {"total_tokens": 150},
        },
    ]

    summary = aggregate_trials(trials)

    assert summary == {
        "trials": 2,
        "successes": 1,
        "success_rate": 0.5,
        "mean_duration_seconds": 30.0,
        "median_duration_seconds": 30.0,
        "mean_model_calls": 5.0,
        "failed_policy_actions": 3,
        "policy_errors": 1,
        "client_errors": 1,
        "deaths": 1,
        "total_tokens": 250,
    }


def test_write_report_creates_parent_directory_and_preserves_unicode(tmp_path):
    destination = tmp_path / "nested" / "report.json"
    write_report({"summary": {"note": "café"}}, destination)

    assert json.loads(destination.read_text()) == {"summary": {"note": "café"}}


def test_disposable_account_cleanup_retries_while_the_character_disconnects(monkeypatch):
    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr("wowswarm.evaluation.asyncio.sleep", no_sleep)
    commands = []

    class GM:
        def execute(self, command):
            commands.append(command)
            if len(commands) == 1:
                raise GMCommandError(command, "character is still online")
            return "account deleted"

    asyncio.run(_delete_account(GM(), "EVTEMP", timeout=1.0))

    assert commands == ["account delete EVTEMP", "account delete EVTEMP"]

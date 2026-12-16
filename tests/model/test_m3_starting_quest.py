"""Tier 2: a real local model passes the server-verified quest evaluation."""

import asyncio
import os

import pytest

from wowswarm.agent import (
    InferenceSettings,
)
from wowswarm.evaluation import EvaluationConfig, evaluate_starting_quest

pytestmark = [pytest.mark.server, pytest.mark.model]


@pytest.mark.skipif(
    os.environ.get("WOWSWARM_RUN_MODEL_EVALS") != "1",
    reason="real-model evals are disabled; set WOWSWARM_RUN_MODEL_EVALS=1",
)
def test_local_model_completes_a_starting_zone_quest(settings, tmp_path):
    calls = int(os.environ.get("WOWSWARM_MODEL_EVAL_CALLS", "30"))
    report = asyncio.run(
        evaluate_starting_quest(
            settings,
            InferenceSettings.from_env(),
            EvaluationConfig(
                trials=1,
                max_model_calls=calls,
                data_dir=tmp_path,
            ),
        )
    )

    assert report["summary"]["success_rate"] == 1.0
    trial = report["trials"][0]
    assert trial["success"] is True
    assert trial["quest_rewarded"] is True and trial["experience"] > 0
    assert trial["duration_seconds"] > 0
    assert trial["model_calls"] > 0
    assert trial["inference"]["endpoint_calls"] >= trial["model_calls"]
    assert trial["client_errors"] == 0
    assert not trial["anticheat_findings"]

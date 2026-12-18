import pytest

from wowswarm.cli import main
from wowswarm.inference import InferenceSettings, ModelReply


@pytest.mark.parametrize(
    "argv",
    [
        ["agent", "run"],
        ["agent", "archive"],
        ["swarm", "run"],
        ["eval", "starting-quest"],
    ],
)
def test_removed_legacy_commands_are_not_registered(argv):
    with pytest.raises(SystemExit) as exited:
        main(argv)

    assert exited.value.code == 2


def test_inference_check_uses_the_configured_backend(monkeypatch, capsys):
    class Backend:
        def __init__(self, settings):
            assert settings.base_url == "http://gpu-box:11434/v1"
            assert settings.model == "planner-model"

        async def complete(self, messages):
            assert messages[0]["role"] == "user"
            return ModelReply("ready", model="served-model")

    monkeypatch.setattr(
        InferenceSettings,
        "from_env",
        classmethod(
            lambda cls: cls(
                base_url="http://127.0.0.1:11434/v1",
                model="default-model",
            )
        ),
    )
    monkeypatch.setattr("wowswarm.cli.OpenAICompatibleBackend", Backend)

    assert main(["inference", "--url", "http://gpu-box:11434/v1", "--model", "planner-model"]) == 0
    assert capsys.readouterr().out == "model: served-model\nready\n"


def test_viewer_run_rejects_missing_credentials_before_connecting(monkeypatch, capsys):
    monkeypatch.setattr("wowswarm.cli.load_env", lambda: {})

    assert main(["viewer", "run"]) == 2
    assert "viewer configuration error" in capsys.readouterr().err

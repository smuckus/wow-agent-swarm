from wowswarm.client.client import CLASSES, GENDERS, RACES, HeadlessClient
from wowswarm.config import ServerSettings


def test_headless_client_preserves_the_viewer_contract():
    client = HeadlessClient(ServerSettings(), "ACCOUNT", "password")

    for name in (
        "connect",
        "enter_world",
        "say",
        "sync",
        "join_channel",
        "send_channel_message",
        "close",
    ):
        assert callable(getattr(client, name))
    for name in ("objects", "journal", "closed", "me"):
        assert hasattr(client, name)
    assert RACES["human"] == 1
    assert CLASSES["warrior"] == 1
    assert GENDERS == {"male": 0, "female": 1}


def test_headless_client_has_no_legacy_runtime_state():
    client = HeadlessClient(ServerSettings(), "ACCOUNT", "password")

    assert not hasattr(client, "agent_status")
    assert not hasattr(client, "inference_stream")

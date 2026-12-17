import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from wowswarm.agent.backend import (
    InferenceError,
    InferenceSettings,
    InferenceUnavailable,
    OpenAICompatibleBackend,
)


class Handler(BaseHTTPRequestHandler):
    requests = []
    status = 200
    response = {}

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.__class__.requests.append(
            {"path": self.path, "body": body, "authorization": self.headers.get("Authorization")}
        )
        payload = json.dumps(self.__class__.response).encode()
        self.send_response(self.__class__.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def inference_server():
    Handler.requests = []
    Handler.status = 200
    Handler.response = {
        "model": "served-model",
        "choices": [{"message": {"content": '{"action":"finish"}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3},
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_openai_compatible_backend_posts_messages_and_returns_content(inference_server):
    backend = OpenAICompatibleBackend(
        InferenceSettings(
            base_url=inference_server,
            model="local-player-model",
            api_key="private-token",
            temperature=0.1,
            max_tokens=777,
            reasoning_effort="none",
        )
    )
    reply = asyncio.run(
        backend.complete(
            [
                {"role": "system", "content": "rules"},
                {"role": "user", "content": "state"},
            ]
        )
    )
    assert reply.content == '{"action":"finish"}' and reply.model == "served-model"
    assert reply.usage == {"prompt_tokens": 12, "completion_tokens": 3}
    assert reply.finish_reason == "stop"
    request = Handler.requests[0]
    assert request["path"] == "/v1/chat/completions"
    assert request["authorization"] == "Bearer private-token"
    assert request["body"]["model"] == "local-player-model"
    assert request["body"]["messages"][0] == {"role": "system", "content": "rules"}
    assert request["body"]["max_tokens"] == 777 and request["body"]["stream"] is False
    assert request["body"]["reasoning_effort"] == "none"
    assert request["body"]["response_format"] == {"type": "json_object"}


def test_backend_accepts_text_parts_and_classifies_http_failures(inference_server):
    Handler.response["choices"][0]["message"]["content"] = [
        {"type": "text", "text": "part one "},
        {"type": "text", "text": "part two"},
    ]
    settings = InferenceSettings(base_url=inference_server, model="local")
    backend = OpenAICompatibleBackend(settings)
    assert asyncio.run(backend.complete([])).content == "part one part two"

    Handler.status = 503
    with pytest.raises(InferenceUnavailable, match="HTTP 503"):
        asyncio.run(backend.complete([]))
    Handler.status = 400
    with pytest.raises(InferenceError, match="HTTP 400") as caught:
        asyncio.run(backend.complete([]))
    assert not isinstance(caught.value, InferenceUnavailable)


def test_inference_settings_are_environment_swappable():
    settings = InferenceSettings.from_env(
        {
            "WOWSWARM_INFERENCE_URL": "http://gpu-box:9000/v1/",
            "WOWSWARM_MODEL": "another-open-model",
            "WOWSWARM_INFERENCE_API_KEY": "secret",
            "WOWSWARM_INFERENCE_TIMEOUT": "42",
            "WOWSWARM_MODEL_TEMPERATURE": "0.3",
            "WOWSWARM_MODEL_MAX_TOKENS": "2048",
            "WOWSWARM_MODEL_JSON_MODE": "false",
            "WOWSWARM_MODEL_REASONING_EFFORT": "low",
        }
    )
    assert settings.base_url == "http://gpu-box:9000/v1"
    assert settings.model == "another-open-model" and settings.api_key == "secret"
    assert settings.timeout == 42 and settings.temperature == 0.3
    assert settings.max_tokens == 2048
    assert settings.json_mode is False
    assert settings.reasoning_effort == "low"
